#!/bin/bash -eu

RSYNC_EXTRA_ARGS=()
if [ -n "${RSYNC_PORT:-}" ]
then
  RSYNC_EXTRA_ARGS+=(-e "ssh -p ${RSYNC_PORT} -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new")
fi
if [ -n "${RSYNC_BWLIMIT:-}" ] && [[ "${RSYNC_BWLIMIT}" =~ ^[0-9]+$ ]] && [ "${RSYNC_BWLIMIT}" -gt 0 ]
then
  RSYNC_EXTRA_ARGS+=(--bwlimit="${RSYNC_BWLIMIT}")
fi

while [ -n "${1+x}" ]
do
  if ! (rsync -avhRL --timeout=60 --remove-source-files --no-perms --omit-dir-times \
        --stats --log-file=/tmp/archive-rsync-cmd.log --ignore-missing-args \
        --files-from="$2" "${RSYNC_EXTRA_ARGS[@]}" "$1" "$RSYNC_USER@$RSYNC_SERVER:$RSYNC_PATH" &> /tmp/rsynclog || [[ "$?" = "24" ]] )
  then
    cat /tmp/archive-rsync-cmd.log /tmp/rsynclog > /tmp/archive-error.log
    exit 1
  fi
  shift 2
done
