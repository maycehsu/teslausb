#!/bin/bash -eu
# Configure multi-AP Wi-Fi (WPA2-PSK and Open Wi-Fi) with priority ordering.
# Supports NetworkManager (.nmconnection) and wpa_supplicant.conf fallback.
# Read-only rootfs safe when used with make-root-fs-readonly.sh.

ROOT="${TESLAUSB_ROOT:-}"
DRY_RUN="${TESLAUSB_DRY_RUN:-0}"

function log_progress () {
  if declare -F setup_progress > /dev/null
  then
    setup_progress "configure-wifi: $1"
    return
  fi
  echo "configure-wifi: $1"
}

function deterministic_uuid () {
  local seed="$1"
  if command -v python3 >/dev/null 2>&1
  then
    python3 -c 'import sys, uuid; print(uuid.uuid5(uuid.NAMESPACE_DNS, "teslausb-wifi:" + sys.argv[1]))' "$seed"
  elif command -v uuidgen >/dev/null 2>&1
  then
    uuidgen
  elif [ -r /proc/sys/kernel/random/uuid ]
  then
    cat /proc/sys/kernel/random/uuid
  else
    echo "00000000-0000-4000-8000-000000000001"
  fi
}

function slugify () {
  printf "%s" "$1" | tr "[:upper:]" "[:lower:]" | sed -E "s/[^a-z0-9]+/-/g; s/^-+//; s/-+$//" | cut -c1-32
}

# Collect configured networks into parallel arrays:
# Primary: SSID / WIFIPASS / WIFI_PRIORITY (default 100)
# Additional: WIFI_SSID_N / WIFI_PASS_N / WIFI_PRIORITY_N (N=1..10, default 100 - 10*(N-1))
# Also supports WIFI_EXTRA_NETWORKS newline-separated "ssid|pass|priority" entries.
declare -a NET_SSIDS=()
declare -a NET_PASSES=()
declare -a NET_PRIOS=()

if [ -n "${SSID:-}" ] && [ "${SSID}" != "your_ssid" ]
then
  NET_SSIDS+=("${SSID}")
  NET_PASSES+=("${WIFIPASS:-}")
  NET_PRIOS+=("${WIFI_PRIORITY:-100}")
fi

for idx in 1 2 3 4 5 6 7 8 9 10
do
  ssid_var="WIFI_SSID_${idx}"
  pass_var="WIFI_PASS_${idx}"
  prio_var="WIFI_PRIORITY_${idx}"
  s_val="${!ssid_var:-}"
  if [ -n "$s_val" ]
  then
    p_val="${!pass_var:-}"
    default_prio=$((100 - (idx - 1) * 10))
    if [ "$default_prio" -lt 10 ]; then default_prio=10; fi
    pr_val="${!prio_var:-$default_prio}"
    NET_SSIDS+=("$s_val")
    NET_PASSES+=("$p_val")
    NET_PRIOS+=("$pr_val")
  fi
done

if [ -n "${WIFI_EXTRA_NETWORKS:-}" ]
then
  while IFS= read -r entry
  do
    [ -z "$entry" ] && continue
    IFS="|" read -r e_ssid e_pass e_prio <<< "$entry"
    [ -z "$e_ssid" ] && continue
    NET_SSIDS+=("$e_ssid")
    NET_PASSES+=("${e_pass:-}")
    NET_PRIOS+=("${e_prio:-50}")
  done <<< "${WIFI_EXTRA_NETWORKS}"
fi

if [ "${#NET_SSIDS[@]}" -eq 0 ]
then
  log_progress "No Wi-Fi networks configured; skipping."
  exit 0
fi

WIFI_COUNTRY="${WIFI_COUNTRY:-US}"
WIFI_BACKEND="${WIFI_BACKEND:-auto}"

if [ "$WIFI_BACKEND" = "auto" ]
then
  if [ -d "${ROOT}/etc/NetworkManager/system-connections" ] || \
     ( [ "$DRY_RUN" = "0" ] && command -v systemctl >/dev/null 2>&1 && systemctl -q is-enabled NetworkManager.service 2>/dev/null )
  then
    WIFI_BACKEND="nm"
  else
    WIFI_BACKEND="wpa"
  fi
fi

log_progress "Configuring ${#NET_SSIDS[@]} Wi-Fi network(s) using backend: ${WIFI_BACKEND}"

if [ "$WIFI_BACKEND" = "nm" ]
then
  NM_DIR="${ROOT}/etc/NetworkManager/system-connections"
  mkdir -p "$NM_DIR"
  chmod 755 "$NM_DIR"

  # Remove previously generated teslausb multi-AP profiles to keep idempotent
  rm -f "${NM_DIR}"/teslausb-wifi-*.nmconnection

  for ((i=0; i<${#NET_SSIDS[@]}; i++))
  do
    s="${NET_SSIDS[$i]}"
    p="${NET_PASSES[$i]}"
    pr="${NET_PRIOS[$i]}"
    num=$(printf "%02d" $((i + 1)))
    slug="$(slugify "$s")"
    [ -z "$slug" ] && slug="net-${num}"
    conn_id="teslausb-wifi-${num}-${slug}"
    conn_file="${NM_DIR}/${conn_id}.nmconnection"
    conn_uuid="$(deterministic_uuid "${conn_id}:${s}")"

    if [ -n "$p" ]
    then
      cat <<NM_EOF > "$conn_file"
[connection]
id=${conn_id}
uuid=${conn_uuid}
type=wifi
interface-name=${WIFI_IFACE:-wlan0}
autoconnect=true
autoconnect-priority=${pr}
permissions=

[wifi]
mode=infrastructure
ssid=${s}

[wifi-security]
key-mgmt=wpa-psk
psk=${p}

[ipv4]
method=auto

[ipv6]
addr-gen-mode=default
method=auto
NM_EOF
      log_progress "Added NM WPA2 profile ${conn_id} (SSID=${s}, priority=${pr})"
    else
      cat <<NM_EOF > "$conn_file"
[connection]
id=${conn_id}
uuid=${conn_uuid}
type=wifi
interface-name=${WIFI_IFACE:-wlan0}
autoconnect=true
autoconnect-priority=${pr}
permissions=

[wifi]
mode=infrastructure
ssid=${s}

[ipv4]
method=auto

[ipv6]
addr-gen-mode=default
method=auto
NM_EOF
      log_progress "Added NM Open Wi-Fi profile ${conn_id} (SSID=${s}, priority=${pr})"
    fi
    chmod 600 "$conn_file"
  done

  if [ "$DRY_RUN" = "0" ] && [ -z "$ROOT" ] && command -v nmcli >/dev/null 2>&1
  then
    nmcli connection reload || true
  fi
else
  WPA_DIR="${ROOT}/etc/wpa_supplicant"
  WPA_CONF="${WPA_DIR}/wpa_supplicant.conf"
  mkdir -p "$WPA_DIR"

  {
    echo "ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev"
    echo "update_config=1"
    echo "country=${WIFI_COUNTRY}"
    echo ""
    for ((i=0; i<${#NET_SSIDS[@]}; i++))
    do
      s="${NET_SSIDS[$i]}"
      p="${NET_PASSES[$i]}"
      pr="${NET_PRIOS[$i]}"
      echo "network={"
      echo "  ssid=\"${s}\""
      if [ -n "$p" ]
      then
        echo "  psk=\"${p}\""
        echo "  key_mgmt=WPA-PSK"
      else
        echo "  key_mgmt=NONE"
      fi
      echo "  priority=${pr}"
      echo "}"
      echo ""
    done
  } > "$WPA_CONF"
  chmod 600 "$WPA_CONF"
  log_progress "Wrote ${#NET_SSIDS[@]} network(s) to ${WPA_CONF} (country=${WIFI_COUNTRY})"
fi

log_progress "done"
