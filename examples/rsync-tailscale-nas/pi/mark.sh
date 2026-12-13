#!/bin/bash
# teslausb-monitor: tell the NAS-side wrapper that archiving is starting/ending, and run the lock-chime sync.
# Best effort: never fails; each part is time-limited.
# v2 (2026-12-11): install a newly selected chime right on connect (before rsync), re-presenting the USB
# drive to the car immediately, so it no longer depends on the upload finishing. Disconnect still retries.
# usage: mark.sh connect|disconnect
label="${1:-mark}"
timeout 10 ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new \
  "${RSYNC_USER}@${RSYNC_SERVER}" "teslausb-mark ${label}" >/dev/null 2>&1 || true
C=/mutable/teslausb-monitor/chime.sh
case "$label" in
  connect)
    # v3 (2026-12-11): push new Wi-Fi log lines to the NAS first (best effort, <= 20 s), then chime sync.
    [ -x /mutable/teslausb-monitor/wifipush.sh ] && timeout 25 /mutable/teslausb-monitor/wifipush.sh >/dev/null 2>&1 || true
    [ -x $C ] && timeout 90 $C fetch >/dev/null 2>&1 || true
    if [ -x $C ] && [ -f /mutable/teslausb-monitor/chime/pending.wav ]; then
      timeout 150 $C install --reconnect >/dev/null 2>&1 || true
      # safety net: never leave the drive detached from the car
      [ -d /sys/kernel/config/usb_gadget/teslausb ] || /root/bin/enable_gadget.sh >/dev/null 2>&1 || true
    fi ;;
  disconnect) [ -x $C ] && timeout 150 $C install >/dev/null 2>&1 || true ;;
esac
exit 0
