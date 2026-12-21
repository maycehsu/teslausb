#!/bin/bash
# TeslaUSB hook: archive-clips.sh (Option B SSH_PORT + plan.sh + uploading.lock + rsync.pid tracking)
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${DAEMON_ENV_FILE:-/mutable/teslausb-daemon/daemon.env}"
if [ -z "${DAEMON_PY:-}" ]; then
  if [ -f "$SCRIPT_DIR/../daemon.py" ]; then
    DAEMON_PY="$SCRIPT_DIR/../daemon.py"
  else
    DAEMON_PY="/root/bin/teslausb-daemon/daemon.py"
  fi
fi

# Acquire RUN_DIR/uploading.lock exclusively for the full duration of archive-clips.sh
if [ "${TESLAUSB_UPLOAD_LOCK_HELD:-0}" != "1" ]; then
  export TESLAUSB_UPLOAD_LOCK_HELD=1
  exec python3 "$DAEMON_PY" --with-upload-lock -- "$0" "$@"
fi

RUN_DIR_VAL="${RUN_DIR:-}"
if [ -z "$RUN_DIR_VAL" ] && [ -f "$ENV_FILE" ]; then
  RUN_DIR_VAL="$(awk -F= '/^[[:space:]]*RUN_DIR=/{sub(/^[^=]*=/,""); gsub(/^["\047]|["\047]$/,""); print; exit}' "$ENV_FILE" 2>/dev/null || true)"
fi
RUN_DIR_VAL="${RUN_DIR_VAL:-/run/teslausb-daemon}"
mkdir -p "$RUN_DIR_VAL"
PID_FILE="$RUN_DIR_VAL/rsync.pid"

SSH_PORT_VAL="${SSH_PORT:-}"
if [ -z "$SSH_PORT_VAL" ] && [ -f "$ENV_FILE" ]; then
  SSH_PORT_VAL="$(awk -F= '/^[[:space:]]*SSH_PORT=/{sub(/^[^=]*=/,""); gsub(/^["\047]|["\047]$/,""); print; exit}' "$ENV_FILE" 2>/dev/null || true)"
fi
export SSH_PORT="$SSH_PORT_VAL"

RSYNC_CMD="${RSYNC_BIN:-rsync}"
PARTIAL_DIR="${RSYNC_PARTIAL_DIR:-$(dirname "$RSYNC_PATH")/.teslausb-partial}"
RSYNC_CMD_LOG="${ARCHIVE_RSYNC_CMD_LOG:-/tmp/archive-rsync-cmd.log}"
RSYNC_LOG="${ARCHIVE_RSYNC_LOG:-/tmp/rsynclog}"
ERR_LOG="${ARCHIVE_ERROR_LOG:-/tmp/archive-error.log}"

RSYNC_PID=""
cleanup() {
  rm -f "$PID_FILE"
}
trap cleanup EXIT

BWLIMIT_VAL="${RSYNC_BWLIMIT:-}"
if [ -z "$BWLIMIT_VAL" ] && [ -f "$ENV_FILE" ]; then
  BWLIMIT_VAL="$(awk -F= '/^[[:space:]]*RSYNC_BWLIMIT=/{sub(/^[^=]*=/,""); gsub(/^["\047]|["\047]$/,""); print; exit}' "$ENV_FILE" 2>/dev/null || true)"
fi

SSH_ARGS=()
if [ -n "$SSH_PORT_VAL" ]; then
  SSH_ARGS=(-e "ssh -p ${SSH_PORT_VAL} -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new")
fi
if [ -n "$BWLIMIT_VAL" ] && [[ "$BWLIMIT_VAL" =~ ^[0-9]+$ ]] && [ "$BWLIMIT_VAL" -gt 0 ]; then
  SSH_ARGS+=(--bwlimit="${BWLIMIT_VAL}")
fi

while [ -n "${1+x}" ]
do
  if [ -x "$SCRIPT_DIR/plan.sh" ]; then
    "$SCRIPT_DIR/plan.sh" "$1" "$2" || true
  fi

  "$RSYNC_CMD" -avhRL --timeout=60 --remove-source-files --no-perms --omit-dir-times \
    --size-only --partial-dir="$PARTIAL_DIR" --stats --log-file="$RSYNC_CMD_LOG" \
    --ignore-missing-args --files-from="$2" "${SSH_ARGS[@]}" \
    "$1" "${RSYNC_USER}@${RSYNC_SERVER}:${RSYNC_PATH}" > "$RSYNC_LOG" 2>&1 &
  RSYNC_PID=$!
  printf '%s\n' "$RSYNC_PID" > "$PID_FILE"

  set +e
  wait "$RSYNC_PID"
  RC=$?
  set -e
  rm -f "$PID_FILE"

  if [ "$RC" -ne 0 ] && [ "$RC" -ne 24 ]; then
    cat "$RSYNC_CMD_LOG" "$RSYNC_LOG" > "$ERR_LOG" 2>/dev/null || true
    exit 1
  fi
  shift 2
done
