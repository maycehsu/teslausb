#!/bin/bash
# TeslaUSB hook: archive-clips.sh (Option B SSH_PORT + plan.sh + uploading.lock + rsync.pid tracking)
# Records rsync (SSH) start/ok/fail (exit code + short error) into the daemon connectivity log
# (/mutable/teslausb-daemon) so failures reach the server on the next upload. Logging never changes
# the exit status seen by archiveloop.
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

# Connectivity log state dir (writable /mutable partition; rootfs is read-only).
STATE_DIR_VAL="${STATE_DIR:-}"
if [ -z "$STATE_DIR_VAL" ] && [ -f "$ENV_FILE" ]; then
  STATE_DIR_VAL="$(awk -F= '/^[[:space:]]*STATE_DIR=/{sub(/^[^=]*=/,""); gsub(/^["\047]|["\047]$/,""); print; exit}' "$ENV_FILE" 2>/dev/null || true)"
fi
STATE_DIR_VAL="${STATE_DIR_VAL:-/mutable/teslausb-daemon}"

record_rsync() {
  # record_rsync <start|ok|fail> <rc> <logfile> <duration>
  # Prefer the daemon CLI (assigns sequence numbers under a lock); if it fails, append a JSON line
  # to the spool file that the daemon ingests later. Never fails the caller.
  local res="$1" rc="$2" logf="$3" dur="$4"
  if python3 "$DAEMON_PY" --record-rsync "$res" --rsync-rc "$rc" --rsync-log "$logf" --rsync-duration "$dur" >/dev/null 2>&1; then
    return 0
  fi
  mkdir -p "$STATE_DIR_VAL" 2>/dev/null || true
  local ts_now ev_id rc_clean dur_clean line spool_file lock_file
  ts_now="$(date +%s)"
  ev_id="rsync-${ts_now}-$$-${RANDOM:-0}"
  rc_clean="${rc//[!0-9-]/}"
  rc_clean="${rc_clean:-0}"
  dur_clean="${dur//[!0-9]/}"
  dur_clean="${dur_clean:-0}"
  line="$(printf '{"event_id":"%s","result":"%s","rc":%s,"ts_epoch":%s,"duration_sec":%s,"log":""}' "$ev_id" "$res" "$rc_clean" "$ts_now" "$dur_clean")"
  spool_file="$STATE_DIR_VAL/rsync_events.jsonl"
  lock_file="$STATE_DIR_VAL/rsync_events.lock"
  if command -v flock >/dev/null 2>&1; then
    (
      flock -x 9
      printf '%s\n' "$line" >> "$spool_file"
    ) 9>"$lock_file" 2>/dev/null || true
  else
    python3 -c '
import fcntl, os, sys
lock_p, spool_p, payload = sys.argv[1], sys.argv[2], sys.argv[3]
fd = os.open(lock_p, os.O_RDWR | os.O_CREAT, 0o644)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    with open(spool_p, "a", encoding="utf-8") as f:
        f.write(payload + "\n")
        f.flush()
        os.fsync(f.fileno())
finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
' "$lock_file" "$spool_file" "$line" 2>/dev/null || printf '%s\n' "$line" >> "$spool_file" 2>/dev/null || true
  fi
  return 0
}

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

  T_START=$(date +%s)
  record_rsync start 0 /dev/null 0 || true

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
  DUR=$(( $(date +%s) - T_START ))

  if [ "$RC" -ne 0 ] && [ "$RC" -ne 24 ]; then
    cat "$RSYNC_CMD_LOG" "$RSYNC_LOG" > "$ERR_LOG" 2>/dev/null || true
    record_rsync fail "$RC" "$ERR_LOG" "$DUR" || true
    exit 1
  fi
  record_rsync ok "$RC" "$RSYNC_LOG" "$DUR" || true
  shift 2
done
