#!/bin/bash
# teslausb-monitor: lock-chime sync for the Pi.   Lives in /mutable/teslausb-monitor/chime.sh
#
#   chime.sh fetch                 on connect: ask the NAS which chime is selected; if it differs from the one
#                                  installed, download it to /mutable (verified size, sha256, WAV header).
#   chime.sh install [--reconnect] at the END of an archive run (gadget is normally already released by
#                                  archiveloop): put the downloaded file on the cam disk as /LockChime.wav,
#                                  using teslausb's own disable_gadget / mount /mnt/cam / umount flow.
#                                  archiveloop re-presents the drive to the car right after the hook returns;
#                                  --reconnect (manual runs only) re-enables the gadget itself.
#
# Best effort only: never exits non-zero, never touches /root (read-only fs), logs to /mutable/archiveloop.log.
D=/mutable/teslausb-monitor/chime
LOGF=/mutable/archiveloop.log
GADGET=/sys/kernel/config/usb_gadget/teslausb
MNT=/mnt/cam
IMG=/backingfiles/cam_disk.bin
MAXB=1048576

log() { echo "$(date): chime: $*" >> "$LOGF" 2>/dev/null; }
mkdir -p "$D/backup" 2>/dev/null || exit 0

exec 9> "$D/.lock"
flock -n 9 || { log "another chime job is running, skipping"; exit 0; }

if [ -z "${RSYNC_SERVER:-}" ] || [ -z "${RSYNC_USER:-}" ]; then
  # shellcheck disable=SC1091
  source /root/bin/envsetup.sh > /dev/null 2>&1 || true
fi
[ -n "${RSYNC_SERVER:-}" ] && [ -n "${RSYNC_USER:-}" ] || { log "no RSYNC_SERVER/RSYNC_USER"; exit 0; }
NAS="${RSYNC_USER}@${RSYNC_SERVER}"
nas() { timeout "${2:-15}" ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new "$NAS" "$1"; }

is_hex64() { [[ "$1" =~ ^[0-9a-f]{64}$ ]]; }

send_ack() {
  # report installs the NAS has not been told about yet (retried on every fetch)
  [ -f "$D/ack.pending" ] || return 0
  local sha; sha=$(cat "$D/ack.pending")
  is_hex64 "$sha" || { rm -f "$D/ack.pending"; return 0; }
  if nas "teslausb-chime ack $sha" 10 > /dev/null 2>&1; then rm -f "$D/ack.pending"; log "reported install to NAS"; fi
}

fetch() {
  send_ack
  local info sha size name installed
  info=$(nas "teslausb-chime info" 15 2> /dev/null) || { log "fetch: NAS not answering"; return 0; }
  [ "$info" = "none" ] && return 0
  IFS=$'\t' read -r sha size name <<< "$info"
  is_hex64 "$sha" && [[ "$size" =~ ^[0-9]+$ ]] && [ "$size" -gt 44 ] && [ "$size" -le "$MAXB" ] || { log "fetch: bad info from NAS"; return 0; }
  installed=$(cat "$D/installed.sha" 2> /dev/null)
  if [ "$sha" = "$installed" ]; then rm -f "$D/pending.wav" "$D/pending.sha" "$D/pending.name"; return 0; fi
  if [ -f "$D/pending.wav" ] && [ "$(cat "$D/pending.sha" 2> /dev/null)" = "$sha" ]; then return 0; fi   # already downloaded
  rm -f "$D/pending.wav.part"
  nas "teslausb-chime get" 40 > "$D/pending.wav.part" 2> /dev/null || { log "fetch: download failed"; rm -f "$D/pending.wav.part"; return 0; }
  local got; got=$(sha256sum "$D/pending.wav.part" | awk '{print $1}')
  if [ "$got" != "$sha" ] || [ "$(stat -c %s "$D/pending.wav.part")" != "$size" ] \
     || [ "$(head -c 4 "$D/pending.wav.part")" != "RIFF" ] || [ "$(dd if="$D/pending.wav.part" bs=1 skip=8 count=4 2> /dev/null)" != "WAVE" ]; then
    log "fetch: downloaded file failed verification, discarded"; rm -f "$D/pending.wav.part"; return 0
  fi
  mv -f "$D/pending.wav.part" "$D/pending.wav"
  echo "$sha" > "$D/pending.sha"; echo "$name" > "$D/pending.name"
  log "downloaded '$name' ($size bytes, sha256 ${sha:0:12}); will install at the end of this archive run"
}

install_chime() {
  local reconnect=0; [ "${1:-}" = "--reconnect" ] && reconnect=1
  [ -f "$D/pending.wav" ] && [ -f "$D/pending.sha" ] || { send_ack; return 0; }
  local sha name; sha=$(cat "$D/pending.sha"); name=$(cat "$D/pending.name" 2> /dev/null)
  [ "$(sha256sum "$D/pending.wav" | awk '{print $1}')" = "$sha" ] || { log "install: pending file corrupt, dropped"; rm -f "$D/pending.wav" "$D/pending.sha" "$D/pending.name"; return 0; }
  [ "$sha" = "$(cat "$D/installed.sha" 2> /dev/null)" ] && { rm -f "$D/pending.wav" "$D/pending.sha" "$D/pending.name"; return 0; }
  [ -f "$IMG" ] || { log "install: no cam disk image"; return 0; }
  if findmnt -n --mountpoint "$MNT" > /dev/null 2>&1; then log "install: $MNT already mounted by someone else, will retry next time"; return 0; fi

  log "installing '$name' as /LockChime.wav on the cam disk"
  local disabled=0
  if [ -d "$GADGET" ]; then
    # still presented to the car: release it the same way archiveloop does, then fsck the image like archiveloop does
    log "install: releasing USB gadget"
    /root/bin/disable_gadget.sh >> "$LOGF" 2>&1
    if [ -d "$GADGET" ]; then log "install: could not release the gadget, aborting"; return 0; fi
    disabled=1
    if declare -F losetup_find_show > /dev/null; then
      local loop; loop=$(losetup_find_show -P "$IMG") && { /sbin/fsck "${loop}p1" -- -p >> "$LOGF" 2>&1; losetup -d "$loop"; }
    fi
  fi

  local ok=0 i
  for i in 1 2 3 4 5; do
    if timeout 20 mount "$MNT" >> "$LOGF" 2>&1; then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" = 1 ]; then
    local dest="$MNT/LockChime.wav" tmp="$MNT/.LockChime.wav.new"
    # keep the owner's own pre-existing LockChime.wav once (never a file we installed ourselves)
    if [ -f "$dest" ] && [ ! -f "$D/backup/LockChime.wav.orig" ] && [ "$(stat -c %s "$dest")" -le 5242880 ] \
       && ! grep -qF "$(sha256sum "$dest" | awk '{print $1}')" "$D/installed.tsv" 2> /dev/null; then
      cp -p "$dest" "$D/backup/LockChime.wav.orig" && log "backed up the pre-existing LockChime.wav"
    fi
    if cp "$D/pending.wav" "$tmp" && sync && mv -f "$tmp" "$dest" && sync && cmp -s "$D/pending.wav" "$dest" \
       && ls "$MNT" | grep -qx 'LockChime.wav'; then
      echo "$sha" > "$D/installed.sha"
      printf '%s\t%s\t%s\n' "$(date +%s)" "$sha" "$name" >> "$D/installed.tsv"
      echo "$sha" > "$D/ack.pending"
      rm -f "$D/pending.wav" "$D/pending.sha" "$D/pending.name"
      log "installed '$name' as LockChime.wav (verified byte-for-byte on the cam disk)"
    else
      log "install: copy to $MNT failed"; rm -f "$tmp"
    fi
    sync
    umount "$MNT" >> "$LOGF" 2>&1 || umount -l "$MNT" >> "$LOGF" 2>&1
  else
    log "install: could not mount $MNT"
  fi

  if [ "$reconnect" = 1 ] && [ "$disabled" = 1 ]; then
    log "install: re-presenting the USB gadget"; /root/bin/enable_gadget.sh >> "$LOGF" 2>&1
  fi
  send_ack
}

case "${1:-}" in
  fetch)   fetch ;;
  install) shift; install_chime "$@" ;;
  *) echo "usage: $0 fetch | install [--reconnect]" ;;
esac
exit 0
