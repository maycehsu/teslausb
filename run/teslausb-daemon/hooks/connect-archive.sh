#!/bin/bash
# TeslaUSB hook: connect-archive.sh (M2 Daemon & Control integration)
# Checks the cross-connection pause switch (quick 3s server sync + local fallback).
# If paused, exits 1 so archiveloop cleanly skips archive_clips without touching ledger or USB.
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

log_msg() {
  printf '%s [connect-archive] %s\n' "$(date '+%F %T')" "$*" >&2
}

if ! python3 "$DAEMON_PY" --check-pause; then
  log_msg "Upload paused by switch; skipping archive_clips"
  exit 1
fi

python3 "$DAEMON_PY" --post-lifecycle connect || true
python3 "$DAEMON_PY" --push-wifi || true

# Optional chime fetch (read CHIME_CMD from env or daemon.env without overriding existing env)
CHIME_BIN="${CHIME_CMD:-}"
if [ -z "$CHIME_BIN" ] && [ -f "$ENV_FILE" ]; then
  CHIME_BIN="$(awk -F= '/^[[:space:]]*CHIME_CMD=/{sub(/^[^=]*=/,""); gsub(/^["\047]|["\047]$/,""); print; exit}' "$ENV_FILE" 2>/dev/null || true)"
fi
if [ -n "$CHIME_BIN" ] && [ -x "$CHIME_BIN" ]; then
  "$CHIME_BIN" fetch || true
fi

exit 0
