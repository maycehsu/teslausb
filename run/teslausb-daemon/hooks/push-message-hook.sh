#!/bin/bash
# TeslaUSB hook: push-message-hook.sh
# For NOTIFICATION_COMMAND_START / NOTIFICATION_COMMAND_FINISH in send-push-message.
# Usage: push-message-hook.sh <type> <title> <message>
# Always exits 0 so notification errors never break archiving.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -z "${DAEMON_PY:-}" ]; then
  if [ -f "$SCRIPT_DIR/../daemon.py" ]; then
    DAEMON_PY="$SCRIPT_DIR/../daemon.py"
  else
    DAEMON_PY="/root/bin/teslausb-daemon/daemon.py"
  fi
fi

EV_TYPE="${1:-${PUSH_TYPE:-${type:-generic}}}"
TITLE="${2:-${NOTIFICATION_TITLE:-${title:-TeslaUSB}}}"
MSG="${3:-${PUSH_MESSAGE:-${message:-}}}"

python3 "$DAEMON_PY" --post-push-message "$EV_TYPE" "$TITLE" "$MSG" || true
exit 0
