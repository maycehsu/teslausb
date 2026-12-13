#!/bin/bash -eu
# Example user hook (replaces the upstream "Nothing to do." stub): called by archiveloop when the upload has
# finished and the USB drive was released. Best effort: never fails.
[ -x /mutable/teslausb-monitor/mark.sh ] && /mutable/teslausb-monitor/mark.sh disconnect || true
