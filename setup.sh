#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_DIR="${WORKSPACE_DIR:-$(dirname "$PROJECT_DIR")}"
DASHBOARD_PORT="${DASHBOARD_PORT:-80}"
LABEL="com.localhost-control"
PLIST_TEMPLATE="$PROJECT_DIR/${LABEL}.plist.template"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_DST="$LAUNCH_AGENTS_DIR/${LABEL}.plist"
GUI_DOMAIN="gui/$(id -u)"

if [[ "${1:-}" == "--uninstall" ]]; then
  echo "Stopping and removing $LABEL..."
  launchctl bootout "$GUI_DOMAIN" "$PLIST_DST" 2>/dev/null || true
  rm -f "$PLIST_DST"
  echo "Removed $PLIST_DST."
  exit 0
fi

# Detect Python 3 (prefer Homebrew /usr/local or /opt/homebrew over Apple Xcode Python)
if [[ -z "${PYTHON_BIN:-}" ]]; then
  for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 || true)"; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi

if [[ -z "${PYTHON_BIN:-}" || ! -x "$PYTHON_BIN" ]]; then
  echo "Error: python3 not found. Please install Python 3 and re-run." >&2
  exit 1
fi

mkdir -p "$PROJECT_DIR/logs" "$LAUNCH_AGENTS_DIR"

# Create local servers.conf from example if missing (never overwrite existing config)
if [[ ! -f "$PROJECT_DIR/servers.conf" ]]; then
  "$PYTHON_BIN" - "$PROJECT_DIR/servers.conf.example" "$PROJECT_DIR/servers.conf" "$PYTHON_BIN" "$DASHBOARD_PORT" <<'PY'
import sys
src, dst, py_bin, port = sys.argv[1:5]
text = open(src, encoding="utf-8").read()
text = text.replace("/usr/local/bin/python3 server_control.py", f"{py_bin} server_control.py")
if port != "80":
    text = text.replace("| 80   | http://localhost ", f"| {port:<4} | http://localhost:{port} ")
open(dst, "w", encoding="utf-8").write(text)
PY
  echo "Created $PROJECT_DIR/servers.conf from servers.conf.example"
else
  echo "Keeping existing $PROJECT_DIR/servers.conf"
fi

# Render LaunchAgent plist for this machine
"$PYTHON_BIN" - "$PLIST_TEMPLATE" "$PLIST_DST" "$PYTHON_BIN" "$PROJECT_DIR" "$WORKSPACE_DIR" "$HOME" "$DASHBOARD_PORT" <<'PY'
import sys
tpl, dst, py_bin, proj_dir, ws_dir, home, port = sys.argv[1:8]
text = open(tpl, encoding="utf-8").read()
for key, val in {
    "__PYTHON_BIN__": py_bin,
    "__PROJECT_DIR__": proj_dir,
    "__WORKSPACE_DIR__": ws_dir,
    "__HOME__": home,
    "__DASHBOARD_PORT__": port,
}.items():
    text = text.replace(key, val)
open(dst, "w", encoding="utf-8").write(text)
PY

echo "Installed LaunchAgent: $PLIST_DST"

# Reload LaunchAgent
launchctl bootout "$GUI_DOMAIN" "$PLIST_DST" 2>/dev/null || true
launchctl bootstrap "$GUI_DOMAIN" "$PLIST_DST"
launchctl kickstart -k "${GUI_DOMAIN}/${LABEL}" 2>/dev/null || true

URL="http://localhost"
if [[ "$DASHBOARD_PORT" != "80" ]]; then
  URL="http://localhost:${DASHBOARD_PORT}"
fi

echo ""
echo "localhost-control is running at: $URL"
echo "  Workspace : $WORKSPACE_DIR"
echo "  Config    : $PROJECT_DIR/servers.conf"
echo "  Logs      : $PROJECT_DIR/logs/localhost-control.log"
echo "  Uninstall : $PROJECT_DIR/setup.sh --uninstall"
