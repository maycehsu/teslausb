# TeslaUSB Pi Daemon & Hooks (Milestone 2)

Zero-dependency (Python 3 stdlib only), read-only rootfs compatible daemon and hook suite for connecting TeslaUSB on Raspberry Pi to the Option B Docker Compose server (`server/`).

## Architecture

- **Persistent state** (`STATE_DIR=/mutable/teslausb-daemon`):
  - `daemon.env`: Server URL, `DAEMON_TOKEN`, Option B `SSH_PORT`, and command overrides.
  - `pause_state.json`: Cross-connection upload pause switch (synced from server; works offline).
  - `excludes.txt`: Validated `SavedClips/<event>` and `SentryClips/<event>` lines read by `archive-filter`.
  - `pending_deletes.json`: Two-stage USB-safe deletion queue.
  - `wifi.log` + `wifi.sent`: Local `iw dev wlan0 link` signal log + incremental push cursor.
- **Ephemeral runtime** (`RUN_DIR=/run/teslausb-daemon`):
  - `uploading.lock`: Exclusive `flock` held by `archive-clips.sh` during uploads.
  - `cam_op.lock`: Exclusive `flock` serializing USB gadget / `cam_disk.bin` operations.
  - `rsync.pid`: Active `rsync` PID for immediate `interrupt_upload`.

## Hooks (`hooks/`)

| Hook | Upstream Contract | Behavior |
| --- | --- | --- |
| `connect-archive.sh` | Called at start of `archive_clips`; non-zero skips archiving | Quick 3s server sync (`--check-pause`) + local fallback. Exits `1` if paused (no ledger or USB changes). Otherwise posts `lifecycle:connect`, pushes `wifi.log`, and runs optional chime fetch. |
| `archive-filter` | `filterfile "$sentrylist"` (`archiveloop`) | Strips excluded `SavedClips/<event>/*` and `SentryClips/<event>/*` entries from `$1` in place atomically. |
| `archive-clips.sh` | Called per `(src, list)` pair | Holds `uploading.lock`, runs `plan.sh` (dry-run manifest -> `lifecycle:plan`), runs `rsync` with `--size-only --partial-dir` and Option B `SSH_PORT`, tracks `rsync.pid`, preserves exit codes `0` / `24`. |
| `disconnect-archive.sh` | Called at end of `archive_clips` | Posts `lifecycle:disconnect`, calls `--flush-deletes` to execute deferred USB-safe deletions safely after overlay unmount, and runs optional chime install. |
| `push-message-hook.sh` | `NOTIFICATION_COMMAND_START` / `_FINISH` | Posts structured `{type, title, message}` to `/api/v1/hooks/push-message`. Always exits `0`. |

## Running Tests

```bash
python3 -m unittest discover -s run/teslausb-daemon/tests -v
python3 -m unittest discover -s server/tests -v
```
