# HANDOFF — teslausb-fork

- **Updated**: 2026-12-20 22:43 (Asia/Taipei, UTC+8)
- **Repo / Branch**: `/Volumes/buildcode/project/teslausb-fork` on `rsync-tailscale-nas` (local commits only; not pushed)
- **Status**: Milestones 1 (M1) and 2 (M2) completed and verified locally; DS918+ and Pi live environments untouched.

## Completed (M1 — NAS Option B Docker Compose Server)
- Added `server/` all-in-one Option B container (`sshd + rsync` receiver + Web Dashboard + REST/SSE/Long-Poll API v1):
  - `server/Dockerfile`, `server/docker-compose.yml`, `server/.env.example`, `server/entrypoint.sh`, `server/README.md`
  - `server/bin/rsync-wrap.sh`: env-driven forced-command wrapper validating rsync paths stay inside `TESLACAM_DIR` / `PARTIAL_DIR`, rejecting shell metacharacters & unknown commands, and supporting legacy `teslausb-mark`, `teslausb-plan`, `teslausb-wifi`, `teslausb-chime`.
  - `server/app/`: ported dashboard modules (`/cam`, LockChime, Wi-Fi 24h chart, storage, live progress) with zero hardcoded NAS paths/IPs, plus `config.py`, `control.py` (SQLite persistent pause switch, daemon presence, command queue with Condition wakeup, exclude list, hook event log), and `api_v1.py` (Bearer auth with `API_TOKEN` / `DAEMON_TOKEN`, OpenAPI 3.0 spec, iOS/Web/Daemon/Hook endpoints).

## Completed (M2 — Pi Daemon & Hooks)
- Added `run/teslausb-daemon/` (Python 3 stdlib only, zero pip deps, read-only rootfs compatible with state in `STATE_DIR=/mutable/teslausb-daemon` and ephemeral locks/PIDs in `RUN_DIR=/run/teslausb-daemon`):
  - `run/teslausb-daemon/daemon.py`: active Tailscale Long-Poll client (`/api/v1/daemon/poll`, exponential backoff 2s->30s) + heartbeat/Wi-Fi telemetry thread (`iw dev wlan0 link`, change + 5-min beat, incremental push to `/api/v1/hooks/lifecycle`). Handles `interrupt_upload` (sets pause switch, kills active `rsync.pid` with zombie-aware liveness check), `resume_upload` (clears pause, restarts `teslausb.service`), `exclude_event`, two-stage USB-safe `delete_event` (immediate `excludes.txt` + deferred `disable_gadget -> mount -> delete -> umount -> finally: enable_gadget`), `sync_chime`, plus hook CLI subcommands (`--check-pause`, `--flush-deletes`, `--push-wifi`, `--post-lifecycle`, `--post-plan`, `--post-push-message`, `--with-upload-lock`).
  - `run/teslausb-daemon/hooks/`: `connect-archive.sh` (pause-switch enforcement with 3s quick sync + local fallback; exits `1` when paused so `archiveloop` skips cleanly), `archive-filter` (atomic in-place filtering of `SavedClips`/`SentryClips` from `excludes.txt`), `archive-clips.sh` + `plan.sh` (`uploading.lock`, `rsync.pid` tracking, Option B `SSH_PORT`, `--size-only --partial-dir`, pre-upload dry-run manifest), `disconnect-archive.sh` (lifecycle disconnect + deferred `--flush-deletes` + optional chime install), and `push-message-hook.sh` (`NOTIFICATION_COMMAND_START`/`_FINISH` -> `/api/v1/hooks/push-message`, always exits `0`).
  - `run/teslausb-daemon/teslausb-daemon.service`, `run/teslausb-daemon/daemon.env.example`, `run/teslausb-daemon/README.md`.
  - `run/teslausb-daemon/tests/test_e2e_daemon.py`: 5 end-to-end integration tests running real `daemon.py` + real hook scripts against M1's real `server/app` HTTP server.

## Verification
- `bash -n run/teslausb-daemon/hooks/*`: all 6 hook scripts passed.
- `python3 -m unittest discover -s run/teslausb-daemon/tests -v`: 5/5 passed (offline pause & offline clear, real-time `interrupt_upload` & `resume_upload`, `exclude_event` + `archive-filter`, two-stage USB-safe `delete_event` + path traversal rejection, hooks -> M1 ingestion + Option B `SSH_PORT`).
- `python3 -m unittest discover -s server/tests -v`: 7/7 passed (zero regressions).

## Next Steps (M3 / M4)
- **M3**: Integrate multi-AP (including Open SSID), Tailscale auto-setup (`/var/lib/tailscale` on `/mutable`), Option B SSH/rsync config, and `run/teslausb-daemon/` service + hooks deployment into `setup/pi/` and `teslausb_setup_variables.conf`.
- **M4**: End-to-end deployment test on DS918+ (side-by-side port 8897 / 2223) and Pi.
