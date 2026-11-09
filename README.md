# localhost-control

Local workspace server supervisor and control dashboard running on `http://localhost` (port `80`).

## Files
- `servers.conf` — Workspace projects, ports, reachable URLs, and boot settings (`on`/`off`).
- `server_control.py` — Process supervisor, live memory monitor (process-tree RSS with 1.5 GB alert), port manager, and Cloudflare Zero Trust Tunnel API sync.
- `com.roman.workspace-servers.plist` — macOS LaunchAgent (`~/Library/LaunchAgents/com.roman.workspace-servers.plist`).
