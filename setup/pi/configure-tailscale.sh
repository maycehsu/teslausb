#!/bin/bash -eu
# Install and configure Tailscale with read-only rootfs persistence.
# Bind-mounts /mutable/tailscale onto /var/lib/tailscale so state survives RO rootfs & reboots.
# (A symlink is rejected by systemd StateDirectory=tailscale with status 238/STATE_DIRECTORY.)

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

# 2. Persist /var/lib/tailscale on /mutable/tailscale via a bind mount.
# NOTE: a symlink (/var/lib/tailscale -> /mutable/tailscale) does NOT work:
# tailscaled.service has StateDirectory=tailscale, and systemd refuses to set up
# a StateDirectory that is a symlink ("Failed to set up special execution
# directory in /var/lib: Not a directory", status 238/STATE_DIRECTORY).
# A bind mount keeps /var/lib/tailscale a real directory while the data lives on
# the writable /mutable partition, so it survives read-only rootfs reboots.
MUTABLE_TS="${ROOT}/mutable/tailscale"
VAR_LIB_TS="${ROOT}/var/lib/tailscale"
FSTAB="${ROOT}/etc/fstab"
BIND_LINE="/mutable/tailscale /var/lib/tailscale none bind,x-systemd.requires=mutable.mount 0 0"

function is_live () {
  [ "$DRY_RUN" = "0" ] && [ -z "$ROOT" ]
}

function is_bind_mounted () {
  is_live && command -v findmnt >/dev/null 2>&1 && findmnt -n --mountpoint "$1" >/dev/null 2>&1
}

mkdir -p "${MUTABLE_TS}"
chmod 700 "${MUTABLE_TS}"
mkdir -p "${ROOT}/var/lib"

if is_live && command -v systemctl >/dev/null 2>&1
then
  systemctl stop tailscaled >/dev/null 2>&1 || true
fi

if [ -L "${VAR_LIB_TS}" ]
then
  # Legacy broken symlink layout: the data already lives in /mutable/tailscale.
  rm -f "${VAR_LIB_TS}"
elif [ -d "${VAR_LIB_TS}" ] && ! is_bind_mounted "${VAR_LIB_TS}"
then
  # Real directory on the rootfs: move any existing state to /mutable.
  cp -a "${VAR_LIB_TS}/." "${MUTABLE_TS}/" 2>/dev/null || true
  rm -rf "${VAR_LIB_TS}"
fi
mkdir -p "${VAR_LIB_TS}"
chmod 700 "${MUTABLE_TS}"

mkdir -p "${ROOT}/etc"
touch "${FSTAB}"
if ! grep -Eq '^[[:space:]]*/mutable/tailscale[[:space:]]+/var/lib/tailscale[[:space:]]' "${FSTAB}"
then
  printf '%s\n' "${BIND_LINE}" >> "${FSTAB}"
fi

if is_live && ! is_bind_mounted "${VAR_LIB_TS}"
then
  mount --bind /mutable/tailscale /var/lib/tailscale
fi
log_progress "Bind-mounted /mutable/tailscale onto /var/lib/tailscale"

# 3. Ensure tailscaled waits for /mutable and the bind mount on boot
DROPIN_DIR="${ROOT}/etc/systemd/system/tailscaled.service.d"
mkdir -p "${DROPIN_DIR}"
cat <<EOF > "${DROPIN_DIR}/10-teslausb-mutable.conf"
[Unit]
After=mutable.mount var-lib-tailscale.mount
Requires=mutable.mount var-lib-tailscale.mount
RequiresMountsFor=/mutable/tailscale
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
