# HANDOFF — teslausb-fork

- **Updated**: 2026-12-20 21:50 (Asia/Taipei, UTC+8)
- **Repo / Branch**: `/Volumes/buildcode/project/teslausb-fork` on `rsync-tailscale-nas` (local commits only; not pushed)
- **Status**: Milestone 1 (M1) completed and verified locally; NAS live deployment untouched.

## Completed (M1 — NAS Option B Docker Compose Server)
- Added `server/` all-in-one Option B container (`sshd + rsync` receiver + Web Dashboard + REST/SSE/Long-Poll API v1):
  - `server/Dockerfile`, `server/docker-compose.yml`, `server/.env.example`, `server/entrypoint.sh`, `server/README.md`
  - `server/bin/rsync-wrap.sh`: env-driven forced-command wrapper validating rsync paths stay inside `TESLACAM_DIR` / `PARTIAL_DIR`, rejecting shell metacharacters & unknown commands, and supporting legacy `teslausb-mark`, `teslausb-plan`, `teslausb-wifi`, `teslausb-chime`.
  - `server/app/`: ported dashboard modules (`/cam`, LockChime, Wi-Fi 24h chart, storage, live progress) with zero hardcoded NAS paths/IPs, plus new `config.py`, `control.py` (SQLite persistent pause switch, daemon presence, command queue with Condition wakeup, exclude list, hook event log), and `api_v1.py` (Bearer auth with `API_TOKEN` / `DAEMON_TOKEN`, OpenAPI 3.0 spec, iOS/Web/Daemon/Hook endpoints).
  - Main dashboard (`/`) updated with 「上傳控制 & Pi 連線」 panel (daemon status, persistent pause switch, immediate interrupt/resume, collapsible command & exclude lists).

## Verification
- `python3 -m unittest discover -s server/tests -v`: 7/7 passed (auth split, pause persistence across restart, long-poll wakeup & ack/cancel, excludes + path-traversal rejection + NAS/Pi event delete, push-message & lifecycle hooks, Web UI control + CSRF, `rsync-wrap.sh` & `entrypoint.sh`).
- `docker compose --env-file .env.example config`: valid.
- `docker build` + live container smoke test on Mac mini (OrbStack): `/api/v1/health` 200, `/api/v1/status` 401/200, real SSH key login via container `sshd` on port 2223 -> forced-command `rsync-wrap.sh` logged `mark:connect` to `events.tsv` and persisted host keys in `/data/state/ssh_host_keys`.

## Next Steps (M2 / M3 / M4)
- **M2**: Implement Pi-side daemon (active Tailscale long-poll to `/api/v1/daemon/poll`, heartbeat, Wi-Fi & chime sync, pause-switch enforcement in `connect-archive.sh`, `archive-filter` exclude hook + two-stage safe deletion on `cam_disk.bin`, and `send-push-message` -> `/api/v1/hooks/push-message`).
- **M3**: Integrate multi-AP (including Open SSID), Tailscale auto-setup, Option B SSH/rsync config, and daemon/hooks into `setup/pi/` and `teslausb_setup_variables.conf`.
- **M4**: End-to-end deployment test on DS918+ (side-by-side port 8897 / 2223) and Pi.
