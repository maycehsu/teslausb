#!/bin/bash
# TeslaUSB hook helper: plan.sh
# Runs rsync --dry-run with --size-only --partial-dir and posts the manifest to
# POST /api/v1/hooks/lifecycle (event: "plan") via daemon.py. Best effort: always exits 0.
set -u

SRC="${1:-}"
LIST="${2:-}"
[ -n "$SRC" ] && [ -f "$LIST" ] || exit 0
[ -n "${RSYNC_USER:-}" ] && [ -n "${RSYNC_SERVER:-}" ] && [ -n "${RSYNC_PATH:-}" ] || exit 0

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -z "${DAEMON_PY:-}" ]; then
  if [ -f "$SCRIPT_DIR/../daemon.py" ]; then
    DAEMON_PY="$SCRIPT_DIR/../daemon.py"
  else
    DAEMON_PY="/root/bin/teslausb-daemon/daemon.py"
  fi
fi

RSYNC_CMD="${RSYNC_BIN:-rsync}"
PARTIAL_DIR="${RSYNC_PARTIAL_DIR:-$(dirname "$RSYNC_PATH")/.teslausb-partial}"
TMP="$(mktemp /tmp/teslausb-plan.XXXXXX 2>/dev/null)" || exit 0
trap 'rm -f "$TMP" "$TMP.json"' EXIT

SSH_ARGS=()
if [ -n "${SSH_PORT:-}" ]; then
  SSH_ARGS=(-e "ssh -p ${SSH_PORT} -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new")
fi

"$RSYNC_CMD" -avRL --timeout=30 --no-perms --omit-dir-times --size-only --partial-dir="$PARTIAL_DIR" \
  --ignore-missing-args --files-from="$LIST" --dry-run --out-format='PLAN|%i|%l|%n' \
  "${SSH_ARGS[@]}" "$SRC" "${RSYNC_USER}@${RSYNC_SERVER}:${RSYNC_PATH}" > "$TMP" 2>/dev/null
RC=$?
case "$RC" in 0|24) ;; *) exit 0 ;; esac

awk -F'|' -v now="$(date +%s)" '
  BEGIN { printf "{\"v\":1,\"created\":%d,\"files\":[", now; first = 1 }
  $1 == "PLAN" && $2 ~ /^[<>]f/ {
    it = $2; size = $3; name = $4
    for (i = 5; i <= NF; i++) name = name "|" $i
    if (it ~ /\+\+\+\+\+/) k = "N"
    else if (substr(it, 3, 1) != "." || substr(it, 4, 1) != ".") k = "U"
    else k = "T"
    gsub(/\\/, "\\\\", name); gsub(/"/, "\\\"", name)
    printf "%s[\"%s\",%d,\"%s\"]", (first ? "" : ","), name, size, k; first = 0
  }
  END { printf "]}\n" }' "$TMP" > "$TMP.json" 2>/dev/null || exit 0

[ -s "$TMP.json" ] || exit 0
[ "$(wc -c < "$TMP.json")" -le 520000 ] || exit 0

python3 "$DAEMON_PY" --post-plan "$TMP.json" || true
exit 0
