#!/bin/bash -eu
# Install and configure Tailscale with read-only rootfs persistence.
# Persists /var/lib/tailscale on /mutable/tailscale so state survives RO rootfs & reboots.

ROOT="${TESLAUSB_ROOT:-}"
DRY_RUN="${TESLAUSB_DRY_RUN:-0}"

function log_progress () {
  if declare -F setup_progress > /dev/null
  then
    setup_progress "configure-tailscale: $1"
    return
  fi
  echo "configure-tailscale: $1"
}

# Enable if TAILSCALE_ENABLED=true OR TAILSCALE_AUTHKEY is provided (unless explicitly false)
TS_ENABLED="${TAILSCALE_ENABLED:-}"
if [ -z "$TS_ENABLED" ]
then
  if [ -n "${TAILSCALE_AUTHKEY:-}" ]
  then
    TS_ENABLED="true"
  else
    TS_ENABLED="false"
  fi
fi

if [ "$TS_ENABLED" != "true" ]
then
  log_progress "Tailscale not enabled; skipping."
  exit 0
fi

log_progress "Configuring Tailscale (RO-rootfs safe)..."

# 1. Install Tailscale if missing (skipped in dry-run / temp-root test mode)
if [ "$DRY_RUN" = "0" ] && [ -z "$ROOT" ] && [ "${TAILSCALE_SKIP_INSTALL:-false}" != "true" ]
then
  if ! command -v tailscale >/dev/null 2>&1
  then
    log_progress "Installing Tailscale via official installer..."
    curl -fsSL https://tailscale.com/install.sh | sh
  else
    log_progress "Tailscale is already installed."
  fi
fi

# 2. Persist /var/lib/tailscale under /mutable/tailscale
MUTABLE_TS="${ROOT}/mutable/tailscale"
VAR_LIB_TS="${ROOT}/var/lib/tailscale"
mkdir -p "${MUTABLE_TS}"
chmod 700 "${MUTABLE_TS}"
mkdir -p "${ROOT}/var/lib"

if [ -L "${VAR_LIB_TS}" ]
then
  current_target="$(readlink "${VAR_LIB_TS}")"
  if [ "$current_target" != "/mutable/tailscale" ]
  then
    rm -f "${VAR_LIB_TS}"
    ln -s /mutable/tailscale "${VAR_LIB_TS}"
  fi
else
  if [ -d "${VAR_LIB_TS}" ]
  then
    if [ "$DRY_RUN" = "0" ] && [ -z "$ROOT" ] && command -v systemctl >/dev/null 2>&1
    then
      systemctl stop tailscaled || true
    fi
    cp -a "${VAR_LIB_TS}/." "${MUTABLE_TS}/" 2>/dev/null || true
    chmod 700 "${MUTABLE_TS}"
    rm -rf "${VAR_LIB_TS}"
  fi
  ln -s /mutable/tailscale "${VAR_LIB_TS}"
fi
log_progress "Linked /var/lib/tailscale -> /mutable/tailscale"

# 3. Ensure tailscaled waits for /mutable to be mounted on boot
DROPIN_DIR="${ROOT}/etc/systemd/system/tailscaled.service.d"
mkdir -p "${DROPIN_DIR}"
cat <<EOF > "${DROPIN_DIR}/10-teslausb-mutable.conf"
[Unit]
After=mutable.mount
Requires=mutable.mount
EOF
chmod 644 "${DROPIN_DIR}/10-teslausb-mutable.conf"

# 4. Build tailscale up arguments
TS_HOSTNAME="${TAILSCALE_HOSTNAME:-${TESLAUSB_HOSTNAME:-}}"
declare -a TS_UP_ARGS=()
if [ -n "$TS_HOSTNAME" ]
then
  TS_UP_ARGS+=("--hostname=${TS_HOSTNAME}")
fi
if [ -n "${TAILSCALE_EXTRA_ARGS:-}" ]
then
  read -r -a EXTRA_ARR <<< "${TAILSCALE_EXTRA_ARGS}"
  TS_UP_ARGS+=("${EXTRA_ARR[@]}")
fi

if [ "$DRY_RUN" = "0" ] && [ -z "$ROOT" ]
then
  systemctl daemon-reload || true
  systemctl enable --now tailscaled || true
  if [ -n "${TAILSCALE_AUTHKEY:-}" ]
  then
    log_progress "Bringing up Tailscale with provided auth key..."
    tailscale up --authkey="${TAILSCALE_AUTHKEY}" "${TS_UP_ARGS[@]}"
  else
    log_progress "TAILSCALE_AUTHKEY not set; tailscaled enabled. Run sudo tailscale up after boot to authenticate."
  fi
else
  if [ -n "${TAILSCALE_AUTHKEY:-}" ]
  then
    log_progress "Dry-run: would enable tailscaled and run tailscale up with authkey (${TS_UP_ARGS[*]:-no extra args})"
  else
    log_progress "Dry-run: would enable tailscaled (interactive auth fallback)"
  fi
fi

log_progress "done"
