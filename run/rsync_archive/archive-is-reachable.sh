#!/bin/bash -eu

ARCHIVE_HOST_NAME="$1"

# archiveloop sources envsetup.sh (which exports RSYNC_USER / RSYNC_PORT), but when this
# script is run directly from a shell where they are not exported, fall back to the
# setup variables file. Values already present in the environment always win.
if [ -z "${RSYNC_USER:-}" ] || [ -z "${RSYNC_PORT:-}" ]
then
  TESLAUSB_CONF="${TESLAUSB_SETUP_VARIABLES:-/root/teslausb_setup_variables.conf}"
  if [ -r "$TESLAUSB_CONF" ]
  then
    _saved_user="${RSYNC_USER:-}"
    _saved_port="${RSYNC_PORT:-}"
    # shellcheck disable=SC1090
    source "$TESLAUSB_CONF" > /dev/null 2>&1 || true
    if [ -n "$_saved_user" ]; then RSYNC_USER="$_saved_user"; fi
    if [ -n "$_saved_port" ]; then RSYNC_PORT="$_saved_port"; fi
    unset _saved_user _saved_port
  fi
fi

# Weak Wi-Fi / Tailscale relay paths can take several seconds to answer.
SSH_OPTS=(-q -o BatchMode=yes -o ConnectTimeout=10)
if [ -n "${RSYNC_PORT:-}" ]
then
  SSH_OPTS+=(-p "$RSYNC_PORT")
fi

if ping -q -w 2 -c 1 "$ARCHIVE_HOST_NAME" &> /dev/null
then
  exit 0
fi

if [ -z "${RSYNC_USER:-}" ]
then
  echo "archive-is-reachable: ping failed and RSYNC_USER is not set" >&2
  exit 1
fi

if ssh "${SSH_OPTS[@]}" "$RSYNC_USER"@"$ARCHIVE_HOST_NAME" exit < /dev/null
then
  exit 0
fi

# Option B teslausb-server runs a forced-command wrapper that rejects 'exit'
# ("command not permitted") but accepts 'teslausb-mark <label>'. Use it as a
# reachability probe so a failed ping does not make a reachable NAS look offline.
ssh "${SSH_OPTS[@]}" "$RSYNC_USER"@"$ARCHIVE_HOST_NAME" teslausb-mark reachable < /dev/null
