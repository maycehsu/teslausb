#!/bin/bash -eu
# Configure Option B SSH & rsync settings (custom port, RO-rootfs safe keys & known_hosts).
# Backward-compatible with upstream rsync when Option B variables are unset.

ROOT="${TESLAUSB_ROOT:-}"
DRY_RUN="${TESLAUSB_DRY_RUN:-0}"

function log_progress () {
  if declare -F setup_progress > /dev/null
  then
    setup_progress "configure-rsync-ssh: $1"
    return
  fi
  echo "configure-rsync-ssh: $1"
}

if [ "${ARCHIVE_SYSTEM:-none}" != "rsync" ]
then
  log_progress "ARCHIVE_SYSTEM is not rsync; skipping."
  exit 0
fi

RSYNC_SERVER="${RSYNC_SERVER:-}"
RSYNC_USER="${RSYNC_USER:-}"
RSYNC_PORT="${RSYNC_PORT:-}"
RSYNC_SSH_KEY_PATH="${RSYNC_SSH_KEY_PATH:-/mutable/ssh/id_ed25519}"

if [ -z "$RSYNC_SERVER" ] || [ -z "$RSYNC_USER" ]
then
  log_progress "RSYNC_SERVER or RSYNC_USER not set; skipping SSH setup."
  exit 0
fi

log_progress "Configuring RO-rootfs safe SSH for ${RSYNC_USER}@${RSYNC_SERVER}${RSYNC_PORT:+:${RSYNC_PORT}}..."

MUTABLE_SSH="${ROOT}/mutable/ssh"
ROOT_SSH="${ROOT}/root/.ssh"
mkdir -p "${MUTABLE_SSH}" "${ROOT_SSH}"
chmod 700 "${MUTABLE_SSH}" "${ROOT_SSH}"

KEY_FILE="${ROOT}${RSYNC_SSH_KEY_PATH}"
mkdir -p "$(dirname "${KEY_FILE}")"

# 1. Install user-supplied private key file or generate a new ed25519 keypair
#
# Zero-touch first boot: if RSYNC_SSH_PRIVATE_KEY is unset, look for a private key
# dropped onto the FAT32 boot partition (bootfs) as "teslausb_ssh_key".
# Resolve a configured path: prefer it as given (may already include ${ROOT}),
# otherwise try ${ROOT}<path> when ROOT is set (tests / chroots).
function resolve_key_path () {
  local p="$1"
  if [ -f "$p" ]
  then
    printf '%s\n' "$p"
    return 0
  fi
  if [ -n "${ROOT}" ] && [ "${p#/}" != "$p" ] && [ -f "${ROOT}${p}" ]
  then
    printf '%s\n' "${ROOT}${p}"
    return 0
  fi
  return 1
}

# True if the file lives on a FAT32 boot location (/boot/firmware, /boot, /teslausb).
function is_fat_boot_location () {
  local f="$1"
  case "$f" in
    "${ROOT}/boot/firmware/"*|"${ROOT}/boot/"*|"${ROOT}/teslausb/"*) return 0 ;;
  esac
  return 1
}

SRC_KEY=""
SRC_KEY_ORIGIN=""
if [ -n "${RSYNC_SSH_PRIVATE_KEY:-}" ]
then
  if SRC_KEY="$(resolve_key_path "${RSYNC_SSH_PRIVATE_KEY}")"
  then
    SRC_KEY_ORIGIN="RSYNC_SSH_PRIVATE_KEY=${RSYNC_SSH_PRIVATE_KEY}"
  else
    log_progress "WARNING: RSYNC_SSH_PRIVATE_KEY=${RSYNC_SSH_PRIVATE_KEY} not found"
  fi
else
  for cand in "${ROOT}/boot/firmware/teslausb_ssh_key" "${ROOT}/boot/teslausb_ssh_key" "${ROOT}/teslausb/teslausb_ssh_key"
  do
    if [ -f "$cand" ]
    then
      SRC_KEY="$cand"
      SRC_KEY_ORIGIN="bootfs auto-detect"
      break
    fi
  done
fi

if [ -n "${SRC_KEY}" ]
then
  cp "${SRC_KEY}" "${KEY_FILE}"
  chmod 600 "${KEY_FILE}"
  if [ -f "${SRC_KEY}.pub" ]
  then
    cp "${SRC_KEY}.pub" "${KEY_FILE}.pub"
    chmod 644 "${KEY_FILE}.pub"
  elif command -v ssh-keygen >/dev/null 2>&1
  then
    ssh-keygen -y -P "" -f "${KEY_FILE}" > "${KEY_FILE}.pub" 2>/dev/null || rm -f "${KEY_FILE}.pub"
    if [ -s "${KEY_FILE}.pub" ]; then chmod 644 "${KEY_FILE}.pub"; fi
  fi
  log_progress "Installed SSH private key from ${SRC_KEY} (${SRC_KEY_ORIGIN})"
  # Never leave a plain private key on the unprotected FAT32 boot partition.
  if [ "${SRC_KEY}" != "${KEY_FILE}" ] && is_fat_boot_location "${SRC_KEY}"
  then
    rm -f "${SRC_KEY}"
    if [ -e "${SRC_KEY}" ]
    then
      log_progress "WARNING: could not remove ${SRC_KEY} from boot partition; delete it manually"
    else
      log_progress "Removed private key ${SRC_KEY} from boot partition"
    fi
  fi
elif [ ! -f "${KEY_FILE}" ]
then
  if command -v ssh-keygen >/dev/null 2>&1
  then
    ssh-keygen -t ed25519 -N "" -C "teslausb@${TESLAUSB_HOSTNAME:-teslausb}" -f "${KEY_FILE}" >/dev/null
    chmod 600 "${KEY_FILE}"
    chmod 644 "${KEY_FILE}.pub"
    log_progress "Generated new ed25519 keypair at ${RSYNC_SSH_KEY_PATH}"
  else
    log_progress "WARNING: ssh-keygen not found; could not generate keypair"
  fi
else
  chmod 600 "${KEY_FILE}"
  log_progress "Preserving existing SSH key at ${RSYNC_SSH_KEY_PATH}"
fi

# Symlink into /root/.ssh/id_ed25519 if not already present
if [ "${RSYNC_SSH_KEY_PATH}" != "/root/.ssh/id_ed25519" ] && [ ! -e "${ROOT_SSH}/id_ed25519" ]
then
  ln -s "${RSYNC_SSH_KEY_PATH}" "${ROOT_SSH}/id_ed25519"
  if [ -f "${KEY_FILE}.pub" ]
  then
    ln -s "${RSYNC_SSH_KEY_PATH}.pub" "${ROOT_SSH}/id_ed25519.pub"
  fi
fi

# Export public key to /teslausb boot partition for convenience if writable
if [ -f "${KEY_FILE}.pub" ] && [ -d "${ROOT}/teslausb" ] && [ -w "${ROOT}/teslausb" ]
then
  cp "${KEY_FILE}.pub" "${ROOT}/teslausb/teslausb_ssh_key.pub"
  log_progress "Copied public key to /teslausb/teslausb_ssh_key.pub"
fi

# 2. Prepare RO-rootfs safe known_hosts on /mutable/ssh/known_hosts
KNOWN_HOSTS="${MUTABLE_SSH}/known_hosts"
touch "${KNOWN_HOSTS}"
chmod 644 "${KNOWN_HOSTS}"
if [ -n "${RSYNC_SSH_HOST_KEY:-}" ]
then
  if ! grep -Fqx "${RSYNC_SSH_HOST_KEY}" "${KNOWN_HOSTS}"
  then
    printf "%s\n" "${RSYNC_SSH_HOST_KEY}" >> "${KNOWN_HOSTS}"
    log_progress "Pinned RSYNC_SSH_HOST_KEY in /mutable/ssh/known_hosts"
  fi
fi

# 3. Write idempotent managed Host block in /root/.ssh/config
SSH_CONFIG="${ROOT_SSH}/config"
touch "${SSH_CONFIG}"
BEGIN_MARK="# BEGIN TESLAUSB OPTION B RSYNC"
END_MARK="# END TESLAUSB OPTION B RSYNC"

TMP_CFG="${SSH_CONFIG}.tmp.$$"
awk -v b="$BEGIN_MARK" -v e="$END_MARK" '
  $0 == b { skip = 1; next }
  $0 == e { skip = 0; next }
  !skip { print }
' "${SSH_CONFIG}" > "${TMP_CFG}"

{
  cat "${TMP_CFG}"
  echo "${BEGIN_MARK}"
  echo "Host ${RSYNC_SERVER}"
  echo "  HostName ${RSYNC_SERVER}"
  echo "  User ${RSYNC_USER}"
  if [ -n "${RSYNC_PORT}" ]; then
    echo "  Port ${RSYNC_PORT}"
  fi
  echo "  IdentityFile ${RSYNC_SSH_KEY_PATH}"
  echo "  IdentitiesOnly yes"
  echo "  UserKnownHostsFile /mutable/ssh/known_hosts"
  if [ -n "${RSYNC_SSH_HOST_KEY:-}" ]; then
    echo "  StrictHostKeyChecking yes"
  else
    echo "  StrictHostKeyChecking accept-new"
  fi
  echo "  BatchMode yes"
  echo "  ConnectTimeout 5"
  echo "  ServerAliveInterval 15"
  echo "  ServerAliveCountMax 3"
  echo "${END_MARK}"
} > "${SSH_CONFIG}"
rm -f "${TMP_CFG}"
chmod 600 "${SSH_CONFIG}"

log_progress "done"
