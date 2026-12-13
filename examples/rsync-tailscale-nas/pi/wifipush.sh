#!/bin/bash
# teslausb-monitor: push the Pi's Wi-Fi log to the NAS.  Lives in /mutable/teslausb-monitor/wifipush.sh
# Called by mark.sh on connect (before the chime fetch). Best effort: always exits 0, time-limited by the caller.
#
# Sends the lines of wifi.log.1 + wifi.log that were not sent yet. Progress is kept in wifi.sent as
#   "<inode> <byte offset>"  = the file (current wifi.log or the rotated wifi.log.1) and the offset up to which
#   everything was acknowledged by the NAS. Rotation (wifi.log -> wifi.log.1) is followed by inode.
# If the saved inode is gone (e.g. two rotations while offline), everything still on the Pi is re-sent;
# the NAS drops duplicates.
# The NAS command is the forced-command verb "teslausb-wifi push" (rsync-wrap.sh); at most 512 KB per push.
export LC_ALL=C
D=/mutable/teslausb-monitor
LOG=$D/wifi.log
OLD=$D/wifi.log.1
SENT=$D/wifi.sent
LOGF=/mutable/archiveloop.log
MAXB=500000
log() { echo "$(date): wifipush: $*" >> "$LOGF" 2>/dev/null; }

if [ -z "${RSYNC_SERVER:-}" ] || [ -z "${RSYNC_USER:-}" ]; then
  # shellcheck disable=SC1091
  source /root/bin/envsetup.sh > /dev/null 2>&1 || true
fi
[ -n "${RSYNC_SERVER:-}" ] && [ -n "${RSYNC_USER:-}" ] || { log "no RSYNC_SERVER/RSYNC_USER"; exit 0; }

exec 8> "$D/.wifipush.lock"
flock -n 8 || exit 0

inode() { stat -c %i "$1" 2>/dev/null; }
fsize() { stat -c %s "$1" 2>/dev/null || echo 0; }

s_ino=""; s_off=0
[ -f "$SENT" ] && read -r s_ino s_off < "$SENT"
[[ "$s_ino" =~ ^[0-9]+$ ]] || s_ino=""
[[ "$s_off" =~ ^[0-9]+$ ]] || s_off=0

cur_ino=$(inode "$LOG"); old_ino=$(inode "$OLD")
# parts: list of "file:offset" to send, in order
parts=()
if [ -n "$s_ino" ] && [ "$s_ino" = "$cur_ino" ]; then
  [ "$s_off" -gt "$(fsize "$LOG")" ] && s_off=0
  parts=("$LOG:$s_off")
elif [ -n "$s_ino" ] && [ "$s_ino" = "$old_ino" ]; then
  [ "$s_off" -gt "$(fsize "$OLD")" ] && s_off=0
  parts=("$OLD:$s_off"); [ -f "$LOG" ] && parts+=("$LOG:0")
else
  [ -f "$OLD" ] && parts+=("$OLD:0"); [ -f "$LOG" ] && parts+=("$LOG:0")
fi
[ ${#parts[@]} -gt 0 ] || exit 0

# build the payload (complete lines only, <= MAXB), remembering where it ends
TMP=$(mktemp "$D/.wifipush.XXXXXX") || exit 0
trap 'rm -f "$TMP" "$TMP.raw" "$TMP.chunk"' EXIT
end_ino=""; end_off=0; total=0
for p in "${parts[@]}"; do
  f=${p%%:*}; off=${p##*:}
  sz=$(fsize "$f")
  [ "$off" -ge "$sz" ] && { end_ino=$(inode "$f"); end_off=$sz; continue; }
  room=$((MAXB - total))
  [ "$room" -le 0 ] && break
  # bytes up to and including the last newline within the room
  tail -c +$((off + 1)) "$f" | head -c "$room" > "$TMP.raw"
  # keep only complete lines (drop an unfinished last line); print the byte count including newlines
  ends_nl=0; [ -s "$TMP.raw" ] && [ -z "$(tail -c 1 "$TMP.raw" | tr -d '\n')" ] && ends_nl=1
  awk -v ends_nl=$ends_nl 'BEGIN{RS="\n"} { if (NR>1) printf "%s\n", prev; prev=$0 } END { if (ends_nl && NR > 0) printf "%s\n", prev }' "$TMP.raw" > "$TMP.chunk"
  n=$(wc -c < "$TMP.chunk")
  n=$((n + 0))
  if [ "$n" -gt 0 ]; then cat "$TMP.chunk" >> "$TMP"; total=$((total + n)); fi
  end_ino=$(inode "$f"); end_off=$((off + n))
  [ $((sz - off)) -gt "$room" ] && break      # hit the size cap inside this file
done

if [ "$total" -eq 0 ]; then
  # nothing new (or only an unfinished last line): still remember the position if it moved forward
  [ -n "$end_ino" ] && printf '%s %s\n' "$end_ino" "$end_off" > "$SENT.new" && mv -f "$SENT.new" "$SENT"
  exit 0
fi

out=$(timeout 20 ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new \
        "${RSYNC_USER}@${RSYNC_SERVER}" "teslausb-wifi push" < "$TMP" 2>/dev/null)
rc=$?
case "$out" in
  ok\ accepted=*)
    printf '%s %s\n' "$end_ino" "$end_off" > "$SENT.new" && mv -f "$SENT.new" "$SENT"
    log "sent $total bytes: $out" ;;
  *)
    log "push failed (rc=$rc): ${out:-no reply}" ;;
esac
exit 0
