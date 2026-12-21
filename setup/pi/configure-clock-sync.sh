#!/bin/bash -eu
# Configure RO-rootfs safe clock persistence and HTTP Date: fallback timesync.
# Prevents no-RTC clock regression and breaks the Tailscale TLS chicken-and-egg deadlock.

ROOT="${TESLAUSB_ROOT:-}"
DRY_RUN="${TESLAUSB_DRY_RUN:-0}"
WIFI_IFACE="${WIFI_IFACE:-wlan0}"

function log_progress () {
  if declare -F setup_progress > /dev/null
  then
    setup_progress "configure-clock-sync: $1"
    return
  fi
  echo "configure-clock-sync: $1"
}

log_progress "Configuring fake-hwclock persistence and HTTP timesync..."

mkdir -p "${ROOT}/mutable" "${ROOT}/etc" "${ROOT}/root/bin" "${ROOT}/etc/systemd/system"

# 1. Persist fake-hwclock data at /mutable/fake-hwclock.data
MUTABLE_CLOCK="${ROOT}/mutable/fake-hwclock.data"
ETC_CLOCK="${ROOT}/etc/fake-hwclock.data"
LEGACY_MUTABLE_CLOCK="${ROOT}/mutable/etc/fake-hwclock.data"

if [ ! -s "${MUTABLE_CLOCK}" ]
then
  if [ -f "${LEGACY_MUTABLE_CLOCK}" ] && [ -s "${LEGACY_MUTABLE_CLOCK}" ]
  then
    cp "${LEGACY_MUTABLE_CLOCK}" "${MUTABLE_CLOCK}"
  elif [ -f "${ETC_CLOCK}" ] && [ ! -L "${ETC_CLOCK}" ] && [ -s "${ETC_CLOCK}" ]
  then
    cp "${ETC_CLOCK}" "${MUTABLE_CLOCK}"
  else
    date -u "+%Y-%m-%d %H:%M:%S" > "${MUTABLE_CLOCK}"
  fi
fi
chmod 644 "${MUTABLE_CLOCK}"

rm -f "${ETC_CLOCK}"
ln -s /mutable/fake-hwclock.data "${ETC_CLOCK}"

# Ensure fake-hwclock.service waits for mutable.mount
mkdir -p "${ROOT}/etc/systemd/system/fake-hwclock.service.d"
cat <<EOF > "${ROOT}/etc/systemd/system/fake-hwclock.service.d/10-teslausb-mutable.conf"
[Unit]
After=mutable.mount
Requires=mutable.mount
EOF
chmod 644 "${ROOT}/etc/systemd/system/fake-hwclock.service.d/10-teslausb-mutable.conf"

# 2. Install monotonic forward-only saver script /root/bin/clock-save.sh
cat <<'CLOCK_EOF' > "${ROOT}/root/bin/clock-save.sh"
#!/bin/bash -eu
# Monotonic forward-only fake-hwclock saver for RO-rootfs Raspberry Pi.
# Never regresses the saved timestamp and rejects pre-2024 epochs.

CLOCK_FILE="${FAKE_HWCLOCK_FILE:-/mutable/fake-hwclock.data}"
MIN_VALID_EPOCH="${CLOCK_SAVE_MIN_EPOCH:-1704067200}" # 2024-01-01T00:00:00Z

now_epoch="${CLOCK_SAVE_NOW_EPOCH:-$(date -u +%s)}"
if ! [[ "$now_epoch" =~ ^[0-9]+$ ]] || [ "$now_epoch" -lt "$MIN_VALID_EPOCH" ]
then
  exit 0
fi

parse_utc_epoch () {
  local ts="$1"
  if command -v python3 >/dev/null 2>&1
  then
    python3 -c 'import datetime, sys; print(int(datetime.datetime.strptime(sys.argv[1].strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp()))' "$ts" 2>/dev/null || echo 0
  else
    date -u -d "$ts" +%s 2>/dev/null || echo 0
  fi
}

format_utc_epoch () {
  local ep="$1"
  if command -v python3 >/dev/null 2>&1
  then
    python3 -c 'import datetime, sys; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))' "$ep"
  else
    date -u -d "@$ep" "+%Y-%m-%d %H:%M:%S"
  fi
}

saved_epoch=0
if [ -s "$CLOCK_FILE" ]
then
  saved_str="$(head -n 1 "$CLOCK_FILE" | tr -d "\r\n")"
  if [ -n "$saved_str" ]
  then
    saved_epoch="$(parse_utc_epoch "$saved_str")"
  fi
fi

if [ "$now_epoch" -le "$saved_epoch" ]
then
  exit 0
fi

mkdir -p "$(dirname "$CLOCK_FILE")"
tmp_file="${CLOCK_FILE}.tmp.$$"
format_utc_epoch "$now_epoch" > "$tmp_file"
chmod 644 "$tmp_file"
mv -f "$tmp_file" "$CLOCK_FILE"
CLOCK_EOF
chmod 755 "${ROOT}/root/bin/clock-save.sh"

# 3. Install systemd timer (3m after boot, every 15m), shutdown saver, and hourly cron hook
cat <<EOF > "${ROOT}/etc/systemd/system/teslausb-clock-save.service"
[Unit]
Description=TeslaUSB Monotonic Clock Saver
After=mutable.mount
Requires=mutable.mount

[Service]
Type=oneshot
ExecStart=/root/bin/clock-save.sh
EOF
chmod 644 "${ROOT}/etc/systemd/system/teslausb-clock-save.service"

cat <<EOF > "${ROOT}/etc/systemd/system/teslausb-clock-save.timer"
[Unit]
Description=Save monotonic fake-hwclock 3m after boot and every 15m

[Timer]
OnBootSec=3min
OnUnitActiveSec=15min
Unit=teslausb-clock-save.service

[Install]
WantedBy=timers.target
EOF
chmod 644 "${ROOT}/etc/systemd/system/teslausb-clock-save.timer"

cat <<EOF > "${ROOT}/etc/systemd/system/teslausb-clock-save-shutdown.service"
[Unit]
Description=TeslaUSB Save Monotonic Clock on Shutdown
After=mutable.mount
Requires=mutable.mount

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/true
ExecStop=/root/bin/clock-save.sh

[Install]
WantedBy=multi-user.target
EOF
chmod 644 "${ROOT}/etc/systemd/system/teslausb-clock-save-shutdown.service"

if [ -d "${ROOT}/etc/cron.hourly" ]
then
  cat <<EOF > "${ROOT}/etc/cron.hourly/teslausb-clock-save"
#!/bin/sh
[ -x /root/bin/clock-save.sh ] && /root/bin/clock-save.sh || true
EOF
  chmod 755 "${ROOT}/etc/cron.hourly/teslausb-clock-save"
fi

# 4. Install plain HTTP HEAD Date: fallback timesync script /root/bin/timesync.sh
cat <<'TS_EOF' > "${ROOT}/root/bin/timesync.sh"
#!/bin/bash -eu
# Plain HTTP HEAD Date: header fallback timesync for no-RTC Raspberry Pi.
# Adjusts system clock if drift > 30s; restarts tailscaled if drift > 60s.

URLS="${TIMESYNC_URLS:-http://connectivitycheck.gstatic.com/generate_204 http://clients3.google.com/generate_204 http://www.cloudflare.com/}"
CLOCK_SAVE="${CLOCK_SAVE_BIN:-/root/bin/clock-save.sh}"
MIN_VALID_EPOCH="${TIMESYNC_MIN_EPOCH:-1704067200}" # 2024-01-01T00:00:00Z

parse_http_date () {
  local hdr="$1"
  if command -v python3 >/dev/null 2>&1
  then
    python3 -c 'import email.utils, sys; dt = email.utils.parsedate_to_datetime(sys.argv[1].strip()); print(int(dt.timestamp()))' "$hdr" 2>/dev/null || echo 0
  else
    date -u -d "$hdr" +%s 2>/dev/null || echo 0
  fi
}

remote_epoch=0
used_url=""
for url in $URLS
do
  date_hdr="$(curl -fsSI --max-time 5 "$url" 2>/dev/null | awk 'tolower($0) ~ /^date:/{sub(/^[^:]*:[[:space:]]*/, ""); gsub(/\r$/, ""); print; exit}' || true)"
  if [ -n "$date_hdr" ]
  then
    ep="$(parse_http_date "$date_hdr")"
    if [[ "$ep" =~ ^[0-9]+$ ]] && [ "$ep" -ge "$MIN_VALID_EPOCH" ]
    then
      remote_epoch="$ep"
      used_url="$url"
      break
    fi
  fi
done

if [ "$remote_epoch" -eq 0 ]
then
  exit 0
fi

local_epoch="${TIMESYNC_LOCAL_EPOCH:-$(date -u +%s)}"
drift=$((remote_epoch - local_epoch))
if [ "$drift" -lt 0 ]
then
  drift=$((-drift))
fi

if [ "$drift" -gt 30 ]
then
  echo "timesync: drift=${drift}s (source=${used_url}), adjusting clock to @${remote_epoch}" >&2
  if [ -n "${TIMESYNC_SET_CMD:-}" ]
  then
    eval "${TIMESYNC_SET_CMD} ${remote_epoch}"
  else
    date -u -s "@${remote_epoch}" >/dev/null
  fi
  if [ -x "$CLOCK_SAVE" ]
  then
    CLOCK_SAVE_NOW_EPOCH="$remote_epoch" "$CLOCK_SAVE" || true
  fi
fi

if [ "$drift" -gt 60 ]
then
  echo "timesync: drift=${drift}s > 60s, restarting tailscaled" >&2
  if [ -n "${TIMESYNC_RESTART_TAILSCALED_CMD:-}" ]
  then
    eval "${TIMESYNC_RESTART_TAILSCALED_CMD}" || true
  elif command -v systemctl >/dev/null 2>&1
  then
    systemctl try-restart tailscaled || true
  fi
fi
TS_EOF
chmod 755 "${ROOT}/root/bin/timesync.sh"

# 5. Wire into NetworkManager dispatcher, non-NM if-up.d, and boot service
NM_DISP_DIR="${ROOT}/etc/NetworkManager/dispatcher.d"
mkdir -p "${NM_DISP_DIR}"
cat <<EOF > "${NM_DISP_DIR}/90-teslausb-timesync"
#!/bin/bash
IFACE="\${1:-}"
ACTION="\${2:-}"
if [ "\$IFACE" = "${WIFI_IFACE}" ] && { [ "\$ACTION" = "up" ] || [ "\$ACTION" = "dhcp4-change" ]; }; then
  /root/bin/timesync.sh &
fi
exit 0
EOF
chmod 755 "${NM_DISP_DIR}/90-teslausb-timesync"

if [ -d "${ROOT}/etc/network/if-up.d" ]
then
  cat <<EOF > "${ROOT}/etc/network/if-up.d/90-teslausb-timesync"
#!/bin/sh
[ "\${IFACE:-}" = "${WIFI_IFACE}" ] && [ -x /root/bin/timesync.sh ] && /root/bin/timesync.sh &
exit 0
EOF
  chmod 755 "${ROOT}/etc/network/if-up.d/90-teslausb-timesync"
fi

cat <<EOF > "${ROOT}/etc/systemd/system/teslausb-timesync.service"
[Unit]
Description=TeslaUSB HTTP Date Fallback Timesync
After=network-online.target mutable.mount
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/root/bin/timesync.sh

[Install]
WantedBy=multi-user.target
EOF
chmod 644 "${ROOT}/etc/systemd/system/teslausb-timesync.service"

if [ "$DRY_RUN" = "0" ] && [ -z "$ROOT" ] && command -v systemctl >/dev/null 2>&1
then
  systemctl daemon-reload || true
  systemctl enable --now teslausb-clock-save.timer || true
  systemctl enable teslausb-clock-save-shutdown.service || true
  systemctl enable teslausb-timesync.service || true
fi

log_progress "done"
