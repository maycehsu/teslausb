#!/bin/bash -eu
# Example user hook for rsync archiving over Tailscale (replaces run/rsync_archive/archive-clips.sh on the Pi).
# Identical to upstream except for the one "plan.sh" line: before each rsync it runs a dry run of the very same
# transfer and sends the planned file list (count and bytes, new vs. already present) to the NAS monitor, so the
# monitor can show how complete an upload was if the connection drops. plan.sh is best effort and never fails.

while [ -n "${1+x}" ]
do
  [ -x /mutable/teslausb-monitor/plan.sh ] && /mutable/teslausb-monitor/plan.sh "$1" "$2" || true
  if ! (rsync -avhRL --timeout=60 --remove-source-files --no-perms --omit-dir-times \
        --stats --log-file=/tmp/archive-rsync-cmd.log --ignore-missing-args \
        --files-from="$2" "$1" "$RSYNC_USER@$RSYNC_SERVER:$RSYNC_PATH" &> /tmp/rsynclog || [[ "$?" = "24" ]] )
  then
    cat /tmp/archive-rsync-cmd.log /tmp/rsynclog > /tmp/archive-error.log
    exit 1
  fi
  shift 2
done
