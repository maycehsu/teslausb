#!/bin/bash
# TeslaUSB Server (Option B) container entrypoint.
# - Aligns container user/group (teslausb) with PUID/PGID for Synology ACL compatibility
# - Persists SSH host keys in ${STATE_DIR}/ssh_host_keys
# - Auto-wraps Pi public keys from /config/pi_authorized_keys.pub or /config/authorized_keys
# - Starts sshd (rsync receiver) + Python Web/API server cleanly with signal forwarding

set -euo pipefail

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
SSH_PORT="${SSH_PORT:-2223}"
WEB_PORT="${WEB_PORT:-8897}"
WEB_BIND="${WEB_BIND:-0.0.0.0}"
STATE_DIR="${STATE_DIR:-/data/state}"
TESLACAM_DIR="${TESLACAM_DIR:-/data/teslacam}"
PARTIAL_DIR="${PARTIAL_DIR:-/data/partial}"
CHIME_DIR="${CHIME_DIR:-/data/chimes}"
TRASH_DIR="${TRASH_DIR:-$STATE_DIR/trash}"
CONFIG_DIR="${CONFIG_DIR:-/config}"

if ! getent group teslausb >/dev/null 2>&1; then
  if getent group "$PGID" >/dev/null 2>&1; then
    groupadd -o -g "$PGID" teslausb
  else
    groupadd -g "$PGID" teslausb
  fi
else
  groupmod -o -g "$PGID" teslausb 2>/dev/null || true
fi

if ! id -u teslausb >/dev/null 2>&1; then
  useradd -o -u "$PUID" -g "$PGID" -d /home/teslausb -m -s /bin/bash teslausb
else
  usermod -o -u "$PUID" -g "$PGID" -s /bin/bash teslausb 2>/dev/null || true
fi
usermod -p '*' teslausb 2>/dev/null || true

mkdir -p "$STATE_DIR" "$STATE_DIR/rsynclogs" "$STATE_DIR/plans" "$STATE_DIR/chime" \
         "$STATE_DIR/run" "$STATE_DIR/telemetry" "$STATE_DIR/export" "$STATE_DIR/ssh_host_keys" \
         "$TRASH_DIR" "$TESLACAM_DIR" "$PARTIAL_DIR" "$CHIME_DIR" \
         /run/sshd /run/teslausb

chown "$PUID:$PGID" "$STATE_DIR" "$STATE_DIR/rsynclogs" "$STATE_DIR/plans" "$STATE_DIR/chime" \
      "$STATE_DIR/run" "$STATE_DIR/telemetry" "$STATE_DIR/export" "$TRASH_DIR" /run/teslausb 2>/dev/null || true

cat <<EOF > /etc/teslausb-server.env
STATE_DIR=$STATE_DIR
TESLACAM_DIR=$TESLACAM_DIR
PARTIAL_DIR=$PARTIAL_DIR
CHIME_DIR=$CHIME_DIR
CHIME_STATE_DIR=$STATE_DIR/chime
TRASH_DIR=$TRASH_DIR
EOF
chmod 0644 /etc/teslausb-server.env

# Compatibility aliases for the Pi-side defaults:
# - setup sample uses RSYNC_PATH=/data/TeslaCam (container mount is /data/teslacam; Linux is case-sensitive)
# - Pi hooks default --partial-dir to $(dirname RSYNC_PATH)/.teslausb-partial
# Symlinks resolve via realpath, so rsync-wrap.sh's allowed-root check still applies.
make_alias() {
  local alias_path="$1" target="$2"
  [ "$alias_path" = "$target" ] && return 0
  if [ -L "$alias_path" ]; then
    [ "$(readlink "$alias_path")" = "$target" ] || ln -sfn "$target" "$alias_path"
  elif [ -e "$alias_path" ]; then
    echo "WARNING: $alias_path exists and is not a symlink; alias to $target not created" >&2
  else
    mkdir -p "$(dirname "$alias_path")"
    ln -s "$target" "$alias_path"
  fi
}
make_alias /data/TeslaCam "$TESLACAM_DIR"
make_alias "$(dirname "$TESLACAM_DIR")/.teslausb-partial" "$PARTIAL_DIR"

HOST_KEY_DIR="$STATE_DIR/ssh_host_keys"
if [ ! -f "$HOST_KEY_DIR/ssh_host_ed25519_key" ]; then
  ssh-keygen -t ed25519 -N "" -f "$HOST_KEY_DIR/ssh_host_ed25519_key" >/dev/null
fi
if [ ! -f "$HOST_KEY_DIR/ssh_host_rsa_key" ]; then
  ssh-keygen -t rsa -b 3072 -N "" -f "$HOST_KEY_DIR/ssh_host_rsa_key" >/dev/null
fi
chmod 0600 "$HOST_KEY_DIR"/ssh_host_*_key
chmod 0644 "$HOST_KEY_DIR"/ssh_host_*_key.pub

AUTH_OUT="/run/teslausb/authorized_keys"
: > "$AUTH_OUT"
FORCED_OPTS='command="/app/bin/rsync-wrap.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty'

append_keys() {
  local src="$1"
  [ -f "$src" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in
      ""|\#*) continue ;;
      ssh-*|ecdsa-*|sk-*)
        printf '%s %s\n' "$FORCED_OPTS" "$line" >> "$AUTH_OUT"
        ;;
      *command=*)
        printf '%s\n' "$line" >> "$AUTH_OUT"
        ;;
      *)
        printf '%s %s\n' "$FORCED_OPTS" "$line" >> "$AUTH_OUT"
        ;;
    esac
  done < "$src"
}

append_keys "$CONFIG_DIR/pi_authorized_keys.pub"
append_keys "$CONFIG_DIR/authorized_keys"
append_keys "$STATE_DIR/authorized_keys"

chown "$PUID:$PGID" "$AUTH_OUT"
chmod 0600 "$AUTH_OUT"

KEY_COUNT=$(wc -l < "$AUTH_OUT" | tr -d ' ')
if [ "$KEY_COUNT" = "0" ]; then
  echo "WARNING: No Pi SSH public keys found in $CONFIG_DIR/pi_authorized_keys.pub or $CONFIG_DIR/authorized_keys" >&2
else
  echo "Loaded $KEY_COUNT Pi SSH public key(s) with forced command /app/bin/rsync-wrap.sh"
fi

cat <<EOF > /etc/ssh/sshd_config.teslausb
Port $SSH_PORT
ListenAddress 0.0.0.0
HostKey $HOST_KEY_DIR/ssh_host_ed25519_key
HostKey $HOST_KEY_DIR/ssh_host_rsa_key
AuthorizedKeysFile $AUTH_OUT
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
ChallengeResponseAuthentication no
PubkeyAuthentication yes
AllowUsers teslausb
UsePAM no
PrintMotd no
AllowTcpForwarding no
X11Forwarding no
Subsystem sftp /bin/false
LogLevel INFO
EOF

SSHD_PID=""
WEB_PID=""

shutdown() {
  echo "Shutting down TeslaUSB server..."
  [ -n "$WEB_PID" ] && kill -TERM "$WEB_PID" 2>/dev/null || true
  [ -n "$SSHD_PID" ] && kill -TERM "$SSHD_PID" 2>/dev/null || true
  wait "$WEB_PID" 2>/dev/null || true
  wait "$SSHD_PID" 2>/dev/null || true
  exit 0
}
trap shutdown SIGTERM SIGINT

/usr/sbin/sshd -D -e -f /etc/ssh/sshd_config.teslausb &
SSHD_PID=$!

gosu "$PUID:$PGID" python3 /app/app/teslausb_web.py \
  --bind "$WEB_BIND" \
  --port "$WEB_PORT" \
  --state-dir "$STATE_DIR" \
  --cam-root "$TESLACAM_DIR" \
  --partial-dir "$PARTIAL_DIR" \
  --chime-dir "$CHIME_DIR" \
  --trash-dir "$TRASH_DIR" &
WEB_PID=$!

echo "TeslaUSB server started (sshd pid=$SSHD_PID port=$SSH_PORT, web pid=$WEB_PID port=$WEB_PORT, uid=$PUID gid=$PGID)"

wait -n "$SSHD_PID" "$WEB_PID"
RC=$?
shutdown
exit $RC
