# localhost-control

A lightweight, zero-dependency local workspace server supervisor and web control dashboard for macOS (`http://localhost`).

Manage all your local dev/prod servers from one place: start/stop/restart services, auto-start on boot via `launchd`, monitor process-tree RAM usage, switch between `DEV` and `PROD` modes, inspect live logs, auto-detect unlisted workspace servers, and optionally sync port changes with a Cloudflare Zero Trust Tunnel.

## Quick Setup (One-Liner)

Run this inside your workspace directory (e.g. `~/workspace`):

```bash
git clone https://github.com/thetoaster/localhost-control.git && ./localhost-control/setup.sh
```

Then open **http://localhost** in your browser.

### What `setup.sh` does
1. Auto-detects your `python3` binary, repository path, and parent workspace directory.
2. Copies `servers.conf.example` to `servers.conf` (gitignored; won't overwrite an existing file).
3. Renders `com.localhost-control.plist.template` with your local paths into `~/Library/LaunchAgents/com.localhost-control.plist`.
4. Loads and starts the LaunchAgent (`RunAtLoad` + `KeepAlive`).

### Custom Port or Workspace
```bash
DASHBOARD_PORT=8080 WORKSPACE_DIR=~/projects ./localhost-control/setup.sh
```

### Uninstall
```bash
./localhost-control/setup.sh --uninstall
```

### Run Manually (Without LaunchAgent)
```bash
cp servers.conf.example servers.conf
python3 server_control.py
```

## Configuration

### `servers.conf`
Pipe-delimited list of services inside your workspace (`WORKSPACE_DIR/<Project Folder>`):

```text
# Autostart | Project Folder    | Port | Reachable At                                     | Command
on          | localhost-control | 80   | http://localhost                                 | /usr/local/bin/python3 server_control.py
on          | running-planer    | 8765 | http://localhost:8765, https://running.example.com | /usr/local/bin/python3 server.py
on          | cardclub          | 4173 | http://localhost:4173                            | node --env-file=.env.local scripts/dev.mjs
off         | kids_budget       | 3004 | http://localhost:3004                            | ./node_modules/.bin/next dev -p $PORT
```

- **Autostart (`on` / `off`)**: Services marked `on` are automatically started on login and kept running unless manually stopped from the dashboard.
- **`$PORT` & `NODE_ENV`**: Injected automatically into each service's environment.
- **Unlisted servers**: Any process listening on a port whose working directory is inside `WORKSPACE_DIR` is automatically detected and shown in the dashboard.

### Optional Cloudflare Tunnel Sync
To display live Cloudflare Tunnel ingress status and automatically update tunnel ports when changing a service's port in the UI, set `CLOUDFLARE_TUNNEL_ID` in a local `.env` file (gitignored):

```bash
echo 'CLOUDFLARE_TUNNEL_ID=your-tunnel-uuid' > .env
```

Credentials are read locally from `~/.cloudflared/cert.pem` (if present).

## Features
- **Zero Python dependencies** — uses only the Python 3 standard library (`http.server`, `subprocess`, `threading`, `urllib`).
- **Self-update via GitHub Releases** — checks once every 24h for new releases and shows a 1-click **Update** button in the `localhost-control` row (fast-forwards to the release tag and restarts only the dashboard; running services stay untouched and manually stopped services stay stopped).
- **Process-tree memory monitor** — aggregates RSS across child processes with amber (1.0 GB) and red (1.5 GB) alerts.
- **DEV / PROD toggle** — switches Next.js, Uvicorn, and Node/Python commands between dev and prod modes and restarts cleanly.
- **Live log viewer** — inspect the last 120 lines of each service's log directly in the browser (`logs/<project>.log`).
- **Port editor** — updates `servers.conf`, restarts the service, and syncs matching Cloudflare Tunnel hostnames.

## Files
- `server_control.py` — HTTP dashboard, process supervisor, memory monitor, and Cloudflare Tunnel API client.
- `servers.conf.example` — Example service table (copy to `servers.conf`).
- `com.localhost-control.plist.template` — macOS LaunchAgent template rendered by `setup.sh`.
- `setup.sh` — Idempotent local installer and uninstaller (`--uninstall`).

## Security Note
`localhost-control` is designed strictly for **local use** (`http://localhost`). It has no authentication and can start/stop local processes and read service logs — do not expose the dashboard port to the public internet.
