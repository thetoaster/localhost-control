# localhost-control

Local workspace server supervisor and control dashboard running on `http://localhost` (port `80`).

## Files
- `servers.conf.example` — Example configuration. Copy to `servers.conf` (gitignored) and customize workspace projects, ports, reachable URLs, and boot settings (`on`/`off`).
- `server_control.py` — Process supervisor, live memory monitor (process-tree RSS with 1.5 GB alert), port manager, and Cloudflare Zero Trust Tunnel API sync.
- `com.roman.workspace-servers.plist` — macOS LaunchAgent (`~/Library/LaunchAgents/com.roman.workspace-servers.plist`).

## Optional Cloudflare Tunnel Sync
Set `CLOUDFLARE_TUNNEL_ID` in your environment or in a local `.env` file (gitignored) to enable Cloudflare Zero Trust Tunnel config sync.
