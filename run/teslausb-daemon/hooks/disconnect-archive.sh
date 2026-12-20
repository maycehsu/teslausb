#!/bin/bash
# TeslaUSB hook: disconnect-archive.sh
# Posts lifecycle disconnect, flushes deferred USB-safe deletes now that overlay is unmounted,
# and runs optional chime install.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${DAEMON_ENV_FILE:-/mutable/teslausb-daemon/daemon.env}"
if [ -z "${DAEMON_PY:-}" ]; then
  if [ -f "$SCRIPT_DIR/../daemon.py" ]; then
    DAEMON_PY="$SCRIPT_DIR/../daemon.py"
  else
    DAEMON_PY="/root/bin/teslausb-daemon/daemon.py"
  fi
fi

python3 "$DAEMON_PY" --post-lifecycle disconnect || true
python3 "$DAEMON_PY" --flush-deletes >/dev/null 2>&1 || true

CHIME_BIN="${CHIME_CMD:-}"
if [ -z "$CHIME_BIN" ] && [ -f "$ENV_FILE" ]; then
  CHIME_BIN="$(awk -F= '/^[[:space:]]*CHIME_CMD=/{sub(/^[^=]*=/,""); gsub(/^["\047]|["\047]$/,""); print; exit}' "$ENV_FILE" 2>/dev/null || true)"
fi
if [ -n "$CHIME_BIN" ] && [ -x "$CHIME_BIN" ]; then
  "$CHIME_BIN" install || true
fi

exit 0
