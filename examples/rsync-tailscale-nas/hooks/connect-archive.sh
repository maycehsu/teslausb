#!/bin/bash -eu
# Example user hook (replaces the upstream "Nothing to do." stub): called by archiveloop when the archive
# server became reachable, before the upload starts. Best effort: never fails.
[ -x /mutable/teslausb-monitor/mark.sh ] && /mutable/teslausb-monitor/mark.sh connect || true
