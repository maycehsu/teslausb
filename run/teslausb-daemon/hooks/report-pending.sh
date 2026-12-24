#!/bin/bash
# TeslaUSB hook: report-pending.sh (explicit pending-file count -> Server)
# Called by archiveloop right after it has built the list of files to archive.
#   report-pending.sh 0            -> the scan finished and found 0 files to archive: post an empty
#                                     upload plan (0 pending) so the Server can confirm "0 待傳".
#   report-pending.sh <n>          -> n > 0: nothing to do here; archive-clips.sh runs plan.sh, which
#                                     posts the pending list (rsync --dry-run) before the real rsync.
# Best effort: always exits 0 and never changes archiveloop behaviour. Temp files only in /tmp.
set -u

COUNT="${1:-}"
SRC="${2:-}"
LIST="${3:-}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

case "$COUNT" in ''|*[!0-9]*) exit 0 ;; esac

[ "$COUNT" -eq 0 ] || exit 0

# ---- 0 pending files: post an explicit empty plan ----
if [ -z "${DAEMON_PY:-}" ]; then
  if [ -f "$SCRIPT_DIR/../daemon.py" ]; then
    DAEMON_PY="$SCRIPT_DIR/../daemon.py"
  else
    DAEMON_PY="/root/bin/teslausb-daemon/daemon.py"
  fi
fi
[ -f "$DAEMON_PY" ] || exit 0
TMP="$(mktemp /tmp/teslausb-plan0.XXXXXX 2>/dev/null)" || exit 0
trap 'rm -f "$TMP"' EXIT
printf '{"v":1,"created":%d,"files":[],"pending":0}\n' "$(date +%s)" > "$TMP" 2>/dev/null || exit 0
python3 "$DAEMON_PY" --post-plan "$TMP" >/dev/null 2>&1 || true
exit 0
