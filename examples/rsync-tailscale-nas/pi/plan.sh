#!/bin/bash
# teslausb-monitor: pre-upload plan (manifest), v1 (2026-12-14).
# Called from /root/bin/archive-clips.sh right before every rsync of one (source, file list) pair:
#   plan.sh <source-root> <files-from-list>
# 1. Runs the SAME rsync as archive-clips.sh but with --dry-run: nothing is transferred, nothing is removed,
#    it only asks the NAS (quick check: size + time stamp) what a real run would send.
# 2. Turns the itemized result into a manifest  {"v":1,"created":<epoch>,"files":[[name,size,kind],...]}
#      kind N = not on the NAS yet            (needs its data)
#           U = on the NAS but size differs   (needs its data)
#           T = on the NAS, same size, only the time stamp differs (with --size-only these are skipped and no longer appear;
#               kept for plans made by older versions of this script)
# 3. Pushes it to the NAS (ssh "teslausb-plan push"), where the monitor compares it with what rsync completed.
# Best effort: never fails, never blocks long (everything is time limited), and a failed plan never stops the upload.
# A copy of the last manifest stays in /mutable/teslausb-monitor/plans/ (small; not pruned by this script).
SRC=${1:-}; LIST=${2:-}
[ -n "$SRC" ] && [ -f "$LIST" ] || exit 0
[ -n "${RSYNC_USER:-}" ] && [ -n "${RSYNC_SERVER:-}" ] && [ -n "${RSYNC_PATH:-}" ] || exit 0
D=${PLAN_COPY_DIR:-/mutable/teslausb-monitor/plans}
mkdir -p "$D" 2>/dev/null
TMP=$(mktemp /tmp/plan.XXXXXX 2>/dev/null) || exit 0
trap 'rm -f "$TMP" "$TMP.json"' EXIT

# Same options as archive-clips.sh (incl. --size-only and --partial-dir, so the plan lists exactly what a real run would send)
# minus the ones that only matter for a real run (--remove-source-files, --stats, --log-file).
PARTIAL_DIR=${RSYNC_PARTIAL_DIR:-$(dirname "$RSYNC_PATH")/.teslausb-partial}
timeout 90 rsync -avRL --timeout=30 --no-perms --omit-dir-times --size-only --partial-dir="$PARTIAL_DIR" --ignore-missing-args \
  --files-from="$LIST" --dry-run --out-format='PLAN|%i|%l|%n' "$SRC" "$RSYNC_USER@$RSYNC_SERVER:$RSYNC_PATH" > "$TMP" 2>/dev/null
RC=$?
# 0 = nothing to send or a plan; 24 = some source files vanished. Anything else (no connection, timeout): no plan.
case "$RC" in 0|24) ;; *) exit 0 ;; esac

# Sender side itemizes as "<f..." (the NAS log shows ">f..."), so accept both. Names may contain "|": re-join the rest.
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
[ "$(wc -c < "$TMP.json")" -le 520000 ] || exit 0       # the NAS refuses > 512 KB
cp "$TMP.json" "$D/plan-$(date +%Y%m%d-%H%M%S).json" 2>/dev/null || true
timeout 30 ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new \
  "${RSYNC_USER}@${RSYNC_SERVER}" "teslausb-plan push" < "$TMP.json" >/dev/null 2>&1 || true
exit 0
