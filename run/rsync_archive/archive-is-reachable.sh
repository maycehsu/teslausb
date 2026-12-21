#!/bin/bash -eu

ARCHIVE_HOST_NAME="$1"

SSH_OPTS=(-q -o BatchMode=yes -o ConnectTimeout=2)
if [ -n "${RSYNC_PORT:-}" ]
then
  SSH_OPTS+=(-p "$RSYNC_PORT")
fi

ping -q -w 1 -c 1 "$ARCHIVE_HOST_NAME" &> /dev/null || ssh "${SSH_OPTS[@]}" "$RSYNC_USER"@"$ARCHIVE_HOST_NAME" exit
