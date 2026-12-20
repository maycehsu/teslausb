# TeslaUSB Server (Docker Compose — Option B)

All-in-one NAS container providing:
- **SSH + rsync receiver** (`sshd` + forced-command `bin/rsync-wrap.sh`) on a dedicated port (default `2223`)
- **Web Dashboard** (`/`, `/cam` multi-camera player, LockChime manager, Wi-Fi 24h chart, upload control panel)
- **REST / SSE / Long-Poll API v1** (`/api/v1/*`) for **iOS App**, **Web UI**, **Pi Daemon**, and **TeslaUSB hooks**, with Bearer token auth and OpenAPI 3.0 spec (`/api/v1/openapi.json`)

Running `sshd` and the Web/API server inside the same container allows live upload progress (`live.py`) to inspect active `rsync` processes directly via `/proc` without requiring `pid: host`.

## Quick Start

1. Copy `.env.example` to `.env` and edit all placeholder values:
   ```bash
   cp .env.example .env
   openssl rand -hex 32   # generate API_TOKEN
   openssl rand -hex 32   # generate DAEMON_TOKEN (optional; defaults to API_TOKEN)
   ```
2. Place your Pi's SSH public key in `${CONFIG_HOST_PATH}/pi_authorized_keys.pub` (raw `ssh-ed25519 ...` line).
   On container startup, `entrypoint.sh` automatically wraps every key with:
   ```
   command="/app/bin/rsync-wrap.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty
   ```
3. Start the container:
   ```bash
   docker compose up -d --build
   ```
4. Verify health:
   ```bash
   curl -s http://127.0.0.1:${WEB_PORT:-8897}/api/v1/health
   ```

## Synology DSM 7.2.2 Notes

- **ACL / Permissions**: Set `PUID` and `PGID` in `.env` to match the owner of your TeslaCam shared folder (run `id` on the NAS).
- **Persistent SSH Host Keys**: Automatically generated on first boot and persisted under `${STATE_HOST_PATH}/ssh_host_keys`, so recreating the container will not trigger SSH host-key warnings on the Pi.
- **Tailscale Userspace Networking**: By default, `docker-compose.yml` binds ports explicitly to `${BIND_IP}`. If DSM runs Tailscale in userspace mode and Docker bridge cannot bind the Tailscale IP directly, comment out `ports:` and uncomment `network_mode: host` in `docker-compose.yml`.
- **Container Manager**: Deploy via DSM Container Manager (Projects) or root shell.

## Pi SSH Configuration (Option B)

Point the Pi's `~/.ssh/config` at your NAS Tailscale address using the container's `SSH_PORT`:

```sshconfig
Host teslausb-nas
  HostName 100.x.y.z
  Port 2223
  User teslausb
  IdentityFile /root/.ssh/id_ed25519
```

## API v1 Overview

- **Public**: `GET /api/v1/health`, `GET /api/v1/openapi.json`
- **User / iOS App** (`Authorization: Bearer <API_TOKEN>`):
  - `GET /api/v1/status`, `GET /api/v1/stream` (SSE)
  - `GET|PUT /api/v1/control/pause`
  - `GET|POST /api/v1/commands`, `GET|DELETE /api/v1/commands/{id}`
  - `GET|POST /api/v1/excludes`, `DELETE /api/v1/excludes/{category}/{event_id}`
  - `GET /api/v1/events`, `GET /api/v1/events/{category}/{event_id}`, `POST /api/v1/events/{category}/{event_id}/delete`
- **Pi Daemon & Hooks** (`Authorization: Bearer <DAEMON_TOKEN>`):
  - `GET /api/v1/daemon/poll?timeout=25` (HTTP Long-Poll)
  - `POST /api/v1/daemon/ack`, `POST /api/v1/daemon/heartbeat`
  - `POST /api/v1/hooks/push-message` (structured JSON or generic `{value1, value2}`)
  - `POST /api/v1/hooks/lifecycle` (`connect`, `disconnect`, `plan`, `wifi`)
