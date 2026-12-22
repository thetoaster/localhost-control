#!/usr/bin/env python3
import base64
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "1.1.0"
GITHUB_REPO = os.environ.get("LOCALHOST_CONTROL_REPO", "thetoaster/localhost-control")
UPDATE_CHECK_INTERVAL = 86400  # Check GitHub releases once every 24h
STATE_FILE = "/tmp/localhost-control-state.json"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv(path: str):
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception:
        pass


_load_dotenv(os.path.join(PROJECT_DIR, ".env"))

WORKSPACE_DIR = os.path.expanduser(
    os.environ.get("WORKSPACE_DIR", os.path.dirname(PROJECT_DIR))
)
CONF_FILE = os.path.join(PROJECT_DIR, "servers.conf")
LOG_DIR = os.path.join(PROJECT_DIR, "logs")
CLOUDFLARED_LOG = "/Library/Logs/com.cloudflare.cloudflared.err.log"
CLOUDFLARED_CERT = os.path.expanduser("~/.cloudflared/cert.pem")
TUNNEL_ID = os.environ.get("CLOUDFLARE_TUNNEL_ID", "")
DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "80"))

# Memory thresholds in MB
MEM_WARN_MB = 1024.0   # 1.0 GB (amber warning)
MEM_ALERT_MB = 1536.0  # 1.5 GB (red alert)

ENV_PATH = (
    "/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/opt/node/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:"
    f"{os.path.expanduser('~/.local/bin')}:{os.path.expanduser('~/.yarn/bin')}"
)

os.makedirs(LOG_DIR, exist_ok=True)

MANUALLY_STOPPED = set()
LOCK = threading.Lock()
_SELF_UPDATE = {
    "current_version": VERSION,
    "latest_version": None,
    "tag": None,
    "release_url": None,
    "update_available": False,
    "urgent": False,
    "checked_at": 0.0,
}


def load_state():
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("manually_stopped", [])
        if isinstance(items, list):
            with LOCK:
                MANUALLY_STOPPED.update(str(x) for x in items)
    except Exception:
        pass


def save_state():
    try:
        with LOCK:
            items = sorted(MANUALLY_STOPPED)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"manually_stopped": items}, f)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def _curl_fetch(url: str, headers=None, method: str = "GET", data: bytes = None, timeout: int = 5, max_bytes: int = 0) -> str:
    cmd = ["/usr/bin/curl", "-fsSL", "--max-time", str(timeout)]
    if method != "GET":
        cmd += ["-X", method]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if data is not None:
        cmd += ["--data-binary", "@-"]
    cmd.append(url)
    out = subprocess.check_output(cmd, input=data, stderr=subprocess.DEVNULL, timeout=timeout + 2)
    if max_bytes > 0:
        out = out[:max_bytes]
    return out.decode("utf-8", errors="ignore")


def check_self_update():
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    try:
        raw = _curl_fetch(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"localhost-control/{VERSION}",
            },
            timeout=5,
        )
        data = json.loads(raw)
        tag = (data.get("tag_name") or "").strip()
        latest_ver = tag.lstrip("vV")
        release_url = data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases"
        available = bool(latest_ver and ver_lt(VERSION, latest_ver))
        release_text = f"{data.get('name') or ''}\n{data.get('body') or ''}"
        urgent = bool(
            available
            and re.search(r"\b(security|cve-\d{4}-\d+|urgent|critical)\b", release_text, re.I)
        )
        with LOCK:
            _SELF_UPDATE.update(
                {
                    "current_version": VERSION,
                    "latest_version": latest_ver or None,
                    "tag": tag or None,
                    "release_url": release_url,
                    "update_available": available,
                    "urgent": urgent,
                    "checked_at": time.time(),
                }
            )
    except Exception:
        with LOCK:
            _SELF_UPDATE["checked_at"] = time.time()


def get_self_update_info():
    with LOCK:
        return dict(_SELF_UPDATE)


def update_check_loop():
    time.sleep(3)
    while True:
        try:
            check_self_update()
        except Exception:
            pass
        try:
            check_library_updates()
        except Exception:
            pass
        try:
            check_security_advisories()
        except Exception:
            pass
        time.sleep(UPDATE_CHECK_INTERVAL)


def perform_self_update():
    if not os.path.isdir(os.path.join(PROJECT_DIR, ".git")):
        return False, "Self-update requires a git clone of localhost-control."

    try:
        dirty = subprocess.check_output(
            ["git", "-C", PROJECT_DIR, "status", "--porcelain", "--untracked-files=no"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
        ).strip()
        if dirty:
            return False, "Local tracked files have uncommitted changes. Commit or stash them first."
    except Exception as e:
        return False, f"Git status check failed: {e}"

    try:
        subprocess.check_output(
            ["git", "-C", PROJECT_DIR, "fetch", "origin", "--tags"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=20,
        )
    except Exception as e:
        return False, f"git fetch failed: {e}"

    info = get_self_update_info()
    if not info.get("tag"):
        check_self_update()
        info = get_self_update_info()

    target_ref = info.get("tag") or "origin/main"
    try:
        subprocess.check_output(
            ["git", "-C", PROJECT_DIR, "merge", "--ff-only", target_ref],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        )
    except subprocess.CalledProcessError as e:
        out = (e.output or "").strip()
        return False, f"Fast-forward to {target_ref} failed: {out or e}"
    except Exception as e:
        return False, f"Update failed: {e}"

    return True, f"Updated to {target_ref}. Restarting dashboard (other services stay running)..."

# Baseline latest versions (refreshed daily from npm & PyPI)
NPM_TRACKED_PACKAGES = ("next", "react", "express", "typescript", "wrangler", "prisma", "playwright")
PYPI_TRACKED_PACKAGES = ("fastapi", "uvicorn", "pydantic")

LATEST_VERSIONS = {
    "node": "26.7.0",
    "node_lts": "22.23.2",
    "python": "3.14.6",
    "next": "16.4.6",
    "react": "19.3.1",
    "express": "5.3.0",
    "typescript": "5.9.3",
    "wrangler": "4.164.0",
    "prisma": "6.0.0",
    "playwright": "1.65.1",
    "fastapi": "0.163.1",
    "uvicorn": "0.54.0",
    "pydantic": "2.14.3",
}

PYTHON_MIN_SUPPORTED = "3.11.0"

_STACK_CACHE = {}  # folder -> {"ts": float, "data": dict}
_VULN_CACHE = {}  # (ecosystem, pkg, version) -> list[str]
_VULN_PENDING = set()
_VULN_CHECK_ACTIVE = False
_VULN_NEXT_RETRY = 0.0


def _is_exact_ver(v: str) -> bool:
    return bool(v and re.fullmatch(r"\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.-]+)?", v.strip()))


def _format_security_note(vulns) -> str:
    if not vulns:
        return ""
    if len(vulns) == 1:
        return f"security: {vulns[0]}"
    return f"security: {vulns[0]} +{len(vulns) - 1}"


def _query_osv_batch(keys):
    if not keys:
        return {}
    payload = json.dumps(
        {
            "queries": [
                {"package": {"name": pkg, "ecosystem": eco}, "version": ver}
                for eco, pkg, ver in keys
            ]
        }
    ).encode("utf-8")
    raw = _curl_fetch(
        "https://api.osv.dev/v1/querybatch",
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"localhost-control/{VERSION}",
        },
        method="POST",
        data=payload,
        timeout=8,
    )
    results = json.loads(raw).get("results", [])
    out = {}
    for key, item in zip(keys, results):
        vulns = []
        for v in (item.get("vulns") or []):
            vid = v.get("id") if isinstance(v, dict) else None
            if isinstance(vid, str) and re.fullmatch(r"[A-Za-z0-9._-]+", vid):
                vulns.append(vid)
        out[key] = vulns
    return out


def _run_pending_vuln_checks():
    global _VULN_CHECK_ACTIVE, _VULN_NEXT_RETRY
    try:
        time.sleep(0.2)
        while True:
            with LOCK:
                batch = sorted(_VULN_PENDING)
                _VULN_PENDING.clear()
            if not batch:
                return
            try:
                res = _query_osv_batch(batch)
            except Exception:
                with LOCK:
                    _VULN_PENDING.update(batch)
                    _VULN_NEXT_RETRY = time.time() + 300
                return
            with LOCK:
                _VULN_CACHE.update(res)
                _STACK_CACHE.clear()
    finally:
        with LOCK:
            _VULN_CHECK_ACTIVE = False


def _queue_vuln_check(ecosystem: str, pkg: str, version: str):
    global _VULN_CHECK_ACTIVE
    ver = (version or "").strip()
    if not _is_exact_ver(ver):
        return []
    key = (ecosystem, pkg, ver)
    start_worker = False
    with LOCK:
        if key in _VULN_CACHE:
            return list(_VULN_CACHE[key])
        _VULN_PENDING.add(key)
        if not _VULN_CHECK_ACTIVE and time.time() >= _VULN_NEXT_RETRY:
            _VULN_CHECK_ACTIVE = True
            start_worker = True
    if start_worker:
        threading.Thread(target=_run_pending_vuln_checks, daemon=True).start()
    return []


def check_security_advisories():
    global _VULN_CHECK_ACTIVE
    with LOCK:
        _VULN_CHECK_ACTIVE = True
    try:
        for e in parse_conf():
            try:
                evaluate_project_stack(e)
            except Exception:
                pass
        with LOCK:
            keys = sorted(set(_VULN_CACHE.keys()) | _VULN_PENDING)
            _VULN_PENDING.clear()
        if not keys:
            return
        res = _query_osv_batch(keys)
        with LOCK:
            _VULN_CACHE.update(res)
            _STACK_CACHE.clear()
    except Exception:
        pass
    finally:
        with LOCK:
            _VULN_CHECK_ACTIVE = False


def _fetch_latest_pkg_version(source: str, pkg: str):
    try:
        if source == "npm":
            raw = _curl_fetch(
                f"https://registry.npmjs.org/{pkg}/latest",
                headers={"Accept": "application/json", "User-Agent": f"localhost-control/{VERSION}"},
                timeout=5,
            )
            ver = json.loads(raw).get("version")
            if isinstance(ver, str) and re.fullmatch(r"\d+(?:\.\d+)+", ver.strip()):
                return ver.strip()
        else:
            xml = _curl_fetch(
                f"https://pypi.org/rss/project/{pkg}/releases.xml",
                headers={"Accept": "application/rss+xml, application/xml", "User-Agent": f"localhost-control/{VERSION}"},
                timeout=5,
                max_bytes=8192,
            )
            for ver in re.findall(r"<item>\s*<title>([^<]+)</title>", xml):
                v = ver.strip()
                if re.fullmatch(r"\d+(?:\.\d+)+", v):
                    return v
        return None
    except Exception:
        return None


def check_library_updates():
    global SYS_NODE_VER, SYS_BREW_PY_VER
    SYS_NODE_VER = get_binary_version([shutil.which("node", path=ENV_PATH) or "node", "-v"]) or SYS_NODE_VER
    SYS_BREW_PY_VER = get_binary_version([shutil.which("python3", path=ENV_PATH) or "python3", "--version"]) or SYS_BREW_PY_VER

    updated = {}
    for source, pkgs in (("npm", NPM_TRACKED_PACKAGES), ("pypi", PYPI_TRACKED_PACKAGES)):
        for pkg in pkgs:
            ver = _fetch_latest_pkg_version(source, pkg)
            if ver:
                updated[pkg] = ver

    if updated:
        LATEST_VERSIONS.update(updated)
        _STACK_CACHE.clear()


def parse_ver(v: str):
    if not v:
        return ()
    clean = re.sub(r"^[^0-9]*", "", str(v)).split("-")[0]
    parts = []
    for p in clean.split("."):
        m = re.match(r"^(\d+)", p)
        if m:
            parts.append(int(m.group(1)))
    return tuple(parts)


def ver_lt(installed: str, target: str) -> bool:
    vi = parse_ver(installed)
    vt = parse_ver(target)
    if not vi or not vt:
        return False
    return vi < vt


def get_binary_version(cmd_list, pattern=r"(\d+\.\d+\.\d+)"):
    try:
        out = subprocess.check_output(
            cmd_list, stderr=subprocess.STDOUT, text=True, timeout=2
        ).strip()
        m = re.search(pattern, out)
        return m.group(1) if m else out
    except Exception:
        return None


SYS_NODE_VER = get_binary_version([shutil.which("node", path=ENV_PATH) or "node", "-v"]) or "26.7.0"
SYS_BREW_PY_VER = get_binary_version([shutil.which("python3", path=ENV_PATH) or "python3", "--version"]) or "3.14.6"
SYS_APPLE_PY_VER = get_binary_version(["/usr/bin/python3", "--version"]) or "3.9.6"


def detect_mode(cmd: str) -> str:
    """Detects whether a command is 'dev' or 'prod'."""
    if "next dev" in cmd or "--reload" in cmd or "NODE_ENV=development" in cmd:
        return "dev"
    return "prod"


def convert_command_for_mode(folder: str, cmd: str, target_mode: str) -> str:
    """Converts a service's startup command between dev and prod modes."""
    target = target_mode.lower()
    # 1. Next.js projects
    if "next " in cmd:
        if target == "prod":
            # Replace `next dev (--turbopack)` with auto-build if needed + `next start`
            return "([ -f .next/BUILD_ID ] || ./node_modules/.bin/next build) && ./node_modules/.bin/next start -p $PORT"
        else:
            return "./node_modules/.bin/next dev -p $PORT"

    # 2. Uvicorn projects
    if "uvicorn" in cmd:
        if target == "prod":
            return re.sub(r"\s+--reload\b", "", cmd)
        else:
            if "--reload" not in cmd:
                return re.sub(r"(uvicorn\s+\S+)", r"\1 --reload", cmd, count=1)
            return cmd

    # 3. Generic Node / Python projects (toggle NODE_ENV prefix)
    clean_cmd = re.sub(r"^NODE_ENV=(development|production)\s+", "", cmd)
    if target == "dev":
        if "scripts/dev.mjs" in clean_cmd:
            return clean_cmd
        return f"NODE_ENV=development {clean_cmd}"
    return clean_cmd


def evaluate_project_stack(entry, running_proc=None):
    """Evaluates the tech stack of a workspace project and separates urgent (security) vs optional updates."""
    folder = entry["folder"]
    abs_path = entry["abs_path"]
    cmd = entry["command"]
    now = time.time()

    cached = _STACK_CACHE.get(folder)
    if cached and (now - cached["ts"] < 60):
        base = cached["data"]
    else:
        stack_items = []
        urgent_updates = []
        optional_updates = []

        pkg_json_path = os.path.join(abs_path, "package.json")
        venv_dir = os.path.join(abs_path, ".venv")

        if os.path.exists(pkg_json_path):
            try:
                with open(pkg_json_path, "r", encoding="utf-8") as f:
                    pkg = json.load(f)
                deps = {
                    **pkg.get("dependencies", {}),
                    **pkg.get("devDependencies", {}),
                }
            except Exception:
                deps = {}

            uses_node = any(
                k in cmd for k in ("npm", "npx", "node", "next", "tsx", "ts-node")
            ) or bool(deps)
            if uses_node:
                stack_items.append(f"Node {SYS_NODE_VER}")

            tracked_npm = [
                ("next", "Next"),
                ("react", "React"),
                ("express", "Express"),
                ("typescript", "TS"),
                ("prisma", "Prisma"),
                ("wrangler", "Wrangler"),
                ("playwright", "Playwright"),
            ]
            for pkg_key, label in tracked_npm:
                if pkg_key not in deps:
                    continue
                nm_pkg = os.path.join(abs_path, "node_modules", pkg_key, "package.json")
                inst_ver = None
                if os.path.exists(nm_pkg):
                    try:
                        with open(nm_pkg, "r", encoding="utf-8") as nf:
                            inst_ver = json.load(nf).get("version")
                    except Exception:
                        pass
                if not inst_ver:
                    inst_ver = re.sub(r"^[\^~>=<]+", "", str(deps[pkg_key]))

                stack_items.append(f"{label} {inst_ver}")
                latest = LATEST_VERSIONS.get(pkg_key)
                vulns = _queue_vuln_check("npm", pkg_key, inst_ver)
                if vulns:
                    note = _format_security_note(vulns)
                    if latest and ver_lt(inst_ver, latest):
                        urgent_updates.append(f"{label} {inst_ver} → {latest} ({note})")
                    else:
                        urgent_updates.append(f"{label} {inst_ver} ({note})")
                elif latest and ver_lt(inst_ver, latest):
                    optional_updates.append(f"{label} {inst_ver} → {latest}")

            if "--openssl-legacy-provider" in cmd:
                urgent_updates.append("Legacy flag --openssl-legacy-provider (security)")

        if os.path.isdir(venv_dir):
            venv_py = os.path.join(venv_dir, "bin", "python")
            py_ver = get_binary_version([venv_py, "--version"]) or "3.x"
            stack_items.append(f"Python {py_ver}")
            if ver_lt(py_ver, PYTHON_MIN_SUPPORTED):
                urgent_updates.append(f"Python {py_ver} (EOL) → {SYS_BREW_PY_VER}")
            elif ver_lt(py_ver, "3.14.0"):
                optional_updates.append(f"Python {py_ver} → {SYS_BREW_PY_VER}")

            dist_infos = glob.glob(
                os.path.join(venv_dir, "lib", "python*", "site-packages", "*.dist-info")
            )
            py_pkgs = {}
            for d in dist_infos:
                m = re.match(
                    r"([a-zA-Z0-9_.-]+)-(\d+.*)\.dist-info", os.path.basename(d)
                )
                if m:
                    py_pkgs[m.group(1).lower()] = m.group(2)

            for py_key, label in [
                ("fastapi", "FastAPI"),
                ("uvicorn", "Uvicorn"),
                ("pydantic", "Pydantic"),
                ("playwright", "Playwright"),
            ]:
                if py_key in py_pkgs:
                    iver = py_pkgs[py_key]
                    stack_items.append(f"{label} {iver}")
                    latest = LATEST_VERSIONS.get(py_key)
                    vulns = _queue_vuln_check("PyPI", py_key, iver)
                    if vulns:
                        note = _format_security_note(vulns)
                        if latest and ver_lt(iver, latest):
                            urgent_updates.append(f"{label} {iver} → {latest} ({note})")
                        else:
                            urgent_updates.append(f"{label} {iver} ({note})")
                    elif latest and ver_lt(iver, latest):
                        optional_updates.append(f"{label} {iver} → {latest}")

        elif "python" in cmd:
            if "/usr/bin/python3" in cmd:
                stack_items.insert(0, f"Python {SYS_APPLE_PY_VER} (Xcode)")
                urgent_updates.append(f"Python {SYS_APPLE_PY_VER} (EOL) → {SYS_BREW_PY_VER}")
            else:
                stack_items.insert(0, f"Python {SYS_BREW_PY_VER}")

        base = {
            "stack": stack_items,
            "urgent_updates": urgent_updates,
            "optional_updates": optional_updates,
        }
        _STACK_CACHE[folder] = {"ts": now, "data": base}

    urgent_out = list(base["urgent_updates"])
    optional_out = list(base["optional_updates"])
    if running_proc:
        p_args = running_proc.get("args", "")
        m = re.search(r"next-server\s+\(v([0-9.]+)\)", p_args)
        if m:
            running_next = m.group(1)
            for s in base["stack"]:
                if s.startswith("Next "):
                    disk_next = s.split(" ", 1)[1]
                    if ver_lt(running_next, disk_next):
                        vulns = _queue_vuln_check("npm", "next", running_next)
                        if vulns:
                            urgent_out.insert(
                                0,
                                f"Running v{running_next} in RAM ({_format_security_note(vulns)}; restart for v{disk_next})",
                            )
                        else:
                            optional_out.insert(
                                0,
                                f"Running v{running_next} in RAM (Restart for v{disk_next})",
                            )

    return {
        "stack": base["stack"],
        "urgent_updates": urgent_out,
        "optional_updates": optional_out,
        "updates": urgent_out + optional_out,
        "update_needed": len(urgent_out) > 0,
        "update_available": len(optional_out) > 0,
    }


def slugify(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_").lower()


def get_cf_credentials():
    if not os.path.exists(CLOUDFLARED_CERT):
        return None, None
    try:
        with open(CLOUDFLARED_CERT, "r", encoding="utf-8") as f:
            pem = f.read()
        body = "".join(line.strip() for line in pem.splitlines() if not line.startswith("---"))
        data = json.loads(base64.b64decode(body).decode("utf-8"))
        return data.get("accountID"), data.get("apiToken")
    except Exception:
        return None, None


def fetch_cf_tunnel_config():
    if not TUNNEL_ID:
        return None
    acc_id, token = get_cf_credentials()
    if not acc_id or not token:
        return None
    url = f"https://api.cloudflare.com/client/v4/accounts/{acc_id}/cfd_tunnel/{TUNNEL_ID}/configurations"
    try:
        raw = _curl_fetch(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=5,
        )
        resp = json.loads(raw)
        if resp.get("success"):
            return resp.get("result")
    except Exception:
        pass
    return None


def update_cf_tunnel_ports(hostnames_to_update, new_port: int):
    if not hostnames_to_update:
        return False, "No tunnel hostnames to update"
    if not TUNNEL_ID:
        return False, "CLOUDFLARE_TUNNEL_ID is not configured"
    acc_id, token = get_cf_credentials()
    if not acc_id or not token:
        return False, "Cloudflare credentials not found in ~/.cloudflared/cert.pem"

    current = fetch_cf_tunnel_config()
    if not current or "config" not in current:
        return False, "Could not fetch current Cloudflare tunnel config"

    cfg = current["config"]
    ingress = cfg.get("ingress", [])
    updated_hosts = []
    target_set = {h.lower() for h in hostnames_to_update}

    for rule in ingress:
        h = (rule.get("hostname") or "").lower()
        if h in target_set:
            old_svc = rule.get("service", "http://localhost:80")
            new_svc = re.sub(r":\d+$", f":{new_port}", old_svc)
            if new_svc == old_svc and not re.search(r":\d+$", old_svc):
                new_svc = f"http://localhost:{new_port}"
            rule["service"] = new_svc
            updated_hosts.append(h)

    if not updated_hosts:
        return False, "No matching hostnames in active Cloudflare tunnel config"

    url = f"https://api.cloudflare.com/client/v4/accounts/{acc_id}/cfd_tunnel/{TUNNEL_ID}/configurations"
    payload = json.dumps({"config": cfg}).encode("utf-8")
    try:
        raw = _curl_fetch(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="PUT",
            data=payload,
            timeout=6,
        )
        resp = json.loads(raw)
        if resp.get("success"):
            ver = resp.get("result", {}).get("version", "?")
            return True, f"Cloudflare Tunnel updated ({', '.join(updated_hosts)} → :{new_port}, v{ver})"
    except Exception as e:
        return False, f"Cloudflare API error: {e}"
    return False, "Cloudflare API update failed"


def extract_entry_hostnames(entry):
    hosts = []
    for u in entry.get("urls", []):
        if "worker" in u.lower():
            continue
        clean = re.sub(r"\s*\(.*?\)\s*", "", u).strip()
        parsed = urlparse(clean if "://" in clean else f"https://{clean}")
        h = (parsed.hostname or "").lower()
        if h and h not in ("localhost", "127.0.0.1"):
            hosts.append(h)
    return hosts


def parse_conf():
    entries = []
    if not os.path.exists(CONF_FILE):
        return entries
    with open(CONF_FILE, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 5:
                continue
            autostart_str, folder, port_str, reachable, command = (
                parts[0],
                parts[1],
                parts[2],
                parts[3],
                "|".join(parts[4:]).strip(),
            )
            try:
                port = int(port_str)
            except ValueError:
                continue
            urls = [u.strip() for u in reachable.split(",") if u.strip()]
            mode = detect_mode(command)
            entries.append(
                {
                    "id": f"{slugify(folder)}_{port}",
                    "autostart": autostart_str.lower() in ("on", "true", "yes", "1"),
                    "folder": folder,
                    "abs_path": os.path.join(WORKSPACE_DIR, folder),
                    "port": port,
                    "reachable": reachable,
                    "urls": urls,
                    "command": command,
                    "mode": mode,
                    "log_file": os.path.join(LOG_DIR, f"{slugify(folder)}.log"),
                    "is_self": (port == DASHBOARD_PORT or folder == "localhost-control"),
                }
            )
    return entries


def set_autostart_in_conf(folder: str, port: int, enabled: bool):
    if not os.path.exists(CONF_FILE):
        return False
    with open(CONF_FILE, "r", encoding="utf-8") as f:
        lines = f.readlines()

    new_lines = []
    updated = False
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            new_lines.append(raw_line)
            continue
        parts = [p.strip() for p in stripped.split("|")]
        if len(parts) >= 5 and parts[1] == folder and parts[2] == str(port):
            parts[0] = "on " if enabled else "off"
            new_lines.append(
                f"{parts[0]} | {parts[1]:<27} | {parts[2]:<4} | {parts[3]:<76} | {'|'.join(parts[4:])}\n"
            )
            updated = True
        else:
            new_lines.append(raw_line)

    if updated:
        with open(CONF_FILE, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
    return updated


def set_mode_in_conf(folder: str, port: int, target_mode: str):
    if not os.path.exists(CONF_FILE):
        return False, ""
    with open(CONF_FILE, "r", encoding="utf-8") as f:
        lines = f.readlines()

    new_lines = []
    updated = False
    new_cmd = ""
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            new_lines.append(raw_line)
            continue
        parts = [p.strip() for p in stripped.split("|")]
        if len(parts) >= 5 and parts[1] == folder and parts[2] == str(port):
            old_cmd = "|".join(parts[4:]).strip()
            new_cmd = convert_command_for_mode(folder, old_cmd, target_mode)
            a_str = f"{parts[0]:<3}"
            new_lines.append(
                f"{a_str} | {parts[1]:<27} | {parts[2]:<4} | {parts[3]:<76} | {new_cmd}\n"
            )
            updated = True
        else:
            new_lines.append(raw_line)

    if updated:
        with open(CONF_FILE, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
        _STACK_CACHE.pop(folder, None)
    return updated, new_cmd


def set_port_in_conf(folder: str, old_port: int, new_port: int):
    if not os.path.exists(CONF_FILE):
        return False
    with open(CONF_FILE, "r", encoding="utf-8") as f:
        lines = f.readlines()

    new_lines = []
    updated = False
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            new_lines.append(raw_line)
            continue
        parts = [p.strip() for p in stripped.split("|")]
        if len(parts) >= 5 and parts[1] == folder and parts[2] == str(old_port):
            parts[2] = str(new_port)
            parts[3] = re.sub(
                rf"(localhost|127\.0\.0\.1):{old_port}\b",
                rf"\1:{new_port}",
                parts[3],
            )
            cmd = "|".join(parts[4:])
            cmd = re.sub(rf"\b{old_port}\b", str(new_port), cmd)
            a_str = f"{parts[0]:<3}"
            new_lines.append(
                f"{a_str} | {parts[1]:<27} | {parts[2]:<4} | {parts[3]:<76} | {cmd}\n"
            )
            updated = True
        else:
            new_lines.append(raw_line)

    if updated:
        with open(CONF_FILE, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
    return updated


def get_all_process_table():
    procs = {}
    try:
        ps_out = subprocess.check_output(
            ["ps", "-ax", "-o", "pid=,ppid=,pgid=,rss=,etime=,args="],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        for line in ps_out.splitlines():
            m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(.*)$", line)
            if m:
                p = int(m.group(1))
                procs[p] = {
                    "pid": p,
                    "ppid": int(m.group(2)),
                    "pgid": int(m.group(3)),
                    "rss_kb": int(m.group(4)),
                    "uptime": m.group(5),
                    "args": m.group(6).strip(),
                }
    except Exception:
        pass
    return procs


def compute_tree_memory_mb(target_pid: int, target_pgid: int, all_procs: dict, is_self: bool = False):
    if is_self:
        info = all_procs.get(target_pid)
        rss_kb = info["rss_kb"] if info else 0
        return round(rss_kb / 1024.0, 1), 1

    my_pid = os.getpid()
    root_pid = target_pid
    visited = set()
    while root_pid in all_procs and root_pid not in visited:
        visited.add(root_pid)
        parent_pid = all_procs[root_pid]["ppid"]
        if parent_pid <= 1 or parent_pid == my_pid:
            break
        p_info = all_procs.get(parent_pid)
        if not p_info:
            break
        p_args = p_info["args"]
        if (
            p_args in ("-zsh", "/bin/zsh", "/bin/zsh -l", "-bash", "/bin/bash")
            or any(
                h in p_args
                for h in (
                    "language_server",
                    "Antigravity",
                    "Electron",
                    "claude",
                    "codex",
                    "Terminal.app",
                    "shell-snapshot",
                )
            )
        ):
            break
        root_pid = parent_pid

    children_map = {}
    for pid, info in all_procs.items():
        children_map.setdefault(info["ppid"], []).append(pid)

    tree_pids = set()
    stack = [root_pid]
    while stack:
        curr = stack.pop()
        if curr in tree_pids:
            continue
        tree_pids.add(curr)
        for ch in children_map.get(curr, []):
            stack.append(ch)

    if target_pgid > 1 and target_pgid != my_pid:
        for pid, info in all_procs.items():
            if info["pgid"] == target_pgid:
                tree_pids.add(pid)
                sub_stack = [pid]
                while sub_stack:
                    c = sub_stack.pop()
                    for ch in children_map.get(c, []):
                        if ch not in tree_pids:
                            tree_pids.add(ch)
                            sub_stack.append(ch)

    total_kb = sum(all_procs[p]["rss_kb"] for p in tree_pids if p in all_procs)
    return round(total_kb / 1024.0, 1), len(tree_pids)


def get_listening_ports(all_procs=None):
    result = {}
    if all_procs is None:
        all_procs = get_all_process_table()

    try:
        out = subprocess.check_output(
            ["lsof", "-iTCP", "-sTCP:LISTEN", "-P", "-n", "-Fpcn"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except Exception:
        return result

    pid_ports = {}
    cur_pid = None
    cur_cmd = ""
    for line in out.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            cur_pid = int(val)
        elif tag == "c":
            cur_cmd = val
        elif tag == "n" and cur_pid is not None:
            m = re.search(r":(\d+)$", val)
            if m:
                port = int(m.group(1))
                pid_ports.setdefault(cur_pid, {"cmd": cur_cmd, "ports": set()})["ports"].add(port)

    if not pid_ports:
        return result

    pids_str = ",".join(str(p) for p in pid_ports.keys())
    cwds = {}
    try:
        cwd_out = subprocess.check_output(
            ["lsof", "-a", "-p", pids_str, "-d", "cwd", "-Fn"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        cpid = None
        for line in cwd_out.splitlines():
            if line.startswith("p"):
                cpid = int(line[1:])
            elif line.startswith("n") and cpid is not None:
                cwds[cpid] = line[1:]
    except Exception:
        pass

    my_pid = os.getpid()
    for pid, data in pid_ports.items():
        info = all_procs.get(pid, {})
        pgid = info.get("pgid", pid)
        mem_mb, proc_count = compute_tree_memory_mb(
            pid, pgid, all_procs, is_self=(pid == my_pid)
        )
        proc = {
            "pid": pid,
            "ppid": info.get("ppid", 0),
            "pgid": pgid,
            "uptime": info.get("uptime", ""),
            "cmd": data["cmd"],
            "cwd": cwds.get(pid, ""),
            "args": info.get("args", data["cmd"]),
            "mem_mb": mem_mb,
            "proc_count": proc_count,
        }
        for port in data["ports"]:
            result.setdefault(port, []).append(proc)

    return result


_CF_CONFIG_CACHE = {"ts": 0.0, "version": None, "ingress": []}


def get_cloudflared_status():
    status = {
        "running": False,
        "pid": None,
        "uptime": "",
        "version": None,
        "ingress": [],
        "port_map": {},
    }
    try:
        ps_out = subprocess.check_output(
            ["pgrep", "-fl", "cloudflared.*tunnel"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        ).strip()
        if ps_out:
            first = ps_out.splitlines()[0]
            pid = int(first.split()[0])
            status["running"] = True
            status["pid"] = pid
            et = subprocess.check_output(
                ["ps", "-p", str(pid), "-o", "etime="],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            ).strip()
            status["uptime"] = et
    except Exception:
        pass

    cfg = None
    ver = None

    if os.path.exists(CLOUDFLARED_LOG):
        try:
            last_line = subprocess.check_output(
                ["/usr/bin/grep", "Updated to new configuration", CLOUDFLARED_LOG],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).splitlines()[-1]
            m = re.search(r'Updated to new configuration config="(.*?)" version=(\d+)', last_line)
            if m:
                raw_cfg, ver_str = m.group(1), m.group(2)
                ver = int(ver_str)
                unescaped = raw_cfg.encode("utf-8").decode("unicode_escape")
                cfg = json.loads(unescaped)
        except Exception:
            pass

    now = time.time()
    if not cfg:
        if now - _CF_CONFIG_CACHE["ts"] < 60 and _CF_CONFIG_CACHE["ingress"]:
            cfg = {"ingress": _CF_CONFIG_CACHE["ingress"]}
            ver = _CF_CONFIG_CACHE["version"]
        else:
            api_res = fetch_cf_tunnel_config()
            if api_res and "config" in api_res:
                cfg = api_res["config"]
                ver = api_res.get("version")
                _CF_CONFIG_CACHE["ts"] = now
                _CF_CONFIG_CACHE["version"] = ver
                _CF_CONFIG_CACHE["ingress"] = cfg.get("ingress", [])

    if cfg:
        status["version"] = ver
        for rule in cfg.get("ingress", []):
            hostname = rule.get("hostname")
            service = rule.get("service", "")
            if not hostname:
                continue
            m = re.search(r":(\d+)$", service)
            port = int(m.group(1)) if m else None
            status["ingress"].append(
                {"hostname": hostname, "service": service, "port": port}
            )
            if port:
                status["port_map"].setdefault(port, []).append(hostname)

    return status


def match_process_for_entry(entry, port_procs):
    if not port_procs:
        return None
    if entry.get("is_self"):
        for p in port_procs:
            if p["pid"] == os.getpid():
                return p
        return port_procs[0]
    abs_path = os.path.normpath(entry["abs_path"])
    for p in port_procs:
        cwd = os.path.normpath(p.get("cwd") or "")
        args = p.get("args") or ""
        if cwd == abs_path or cwd.startswith(abs_path + "/") or abs_path in args:
            return p
    return None


def start_service(entry):
    if entry.get("is_self"):
        return True, "localhost-control is already running"
    folder_path = entry["abs_path"]
    if not os.path.isdir(folder_path):
        return False, f"Directory not found: {folder_path}"

    with LOCK:
        MANUALLY_STOPPED.discard(entry["id"])
    save_state()

    env = os.environ.copy()
    env["PATH"] = ENV_PATH + ":" + env.get("PATH", "")
    env["PORT"] = str(entry["port"])
    env["NODE_ENV"] = "production" if entry.get("mode") == "prod" else "development"

    log_path = entry["log_file"]
    with open(log_path, "a", encoding="utf-8") as lf:
        lf.write(
            f"\n--- [{time.strftime('%Y-%m-%d %H:%M:%S')}] Starting ({entry.get('mode', 'dev').upper()}): {entry['command']} (port {entry['port']}) ---\n"
        )
        lf.flush()
        subprocess.Popen(
            entry["command"],
            cwd=folder_path,
            env=env,
            shell=True,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return True, f"Started {entry['folder']} ({entry.get('mode', 'dev').upper()}) on :{entry['port']}"


def stop_port(port: int, entry_id: str = None):
    if entry_id:
        with LOCK:
            MANUALLY_STOPPED.add(entry_id)
        save_state()

    listening = get_listening_ports()
    procs = listening.get(port, [])
    if not procs:
        return True, f"No process listening on port {port}"

    my_pid = os.getpid()
    my_pgid = os.getpgid(0)
    pids_to_kill = set()
    pgids_to_kill = set()
    for p in procs:
        pid = p["pid"]
        ppid = p["ppid"]
        pgid = p["pgid"]
        if pid != my_pid:
            pids_to_kill.add(pid)
        if ppid > 1 and ppid != my_pid:
            try:
                p_args = subprocess.check_output(
                    ["ps", "-p", str(ppid), "-o", "args="],
                    stderr=subprocess.DEVNULL,
                    text=True,
                ).strip()
                if any(k in p_args for k in ("npm", "node", "next", "uvicorn", "python", "tsx", "sh -c")):
                    pids_to_kill.add(ppid)
            except Exception:
                pass
        if pgid > 1 and pgid != my_pgid:
            pgids_to_kill.add(pgid)

    pids_to_kill.discard(my_pid)

    for pgid in pgids_to_kill:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except Exception:
            pass

    for pid in pids_to_kill:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass

    for _ in range(10):
        time.sleep(0.25)
        if port not in get_listening_ports():
            return True, f"Stopped port {port}"

    survivors = get_listening_ports().get(port, [])
    for p in survivors:
        if p["pid"] == my_pid:
            continue
        try:
            os.kill(p["pid"], signal.SIGKILL)
        except Exception:
            pass
    time.sleep(0.2)
    return True, f"Killed processes on port {port}"


def build_status_payload():
    entries = parse_conf()
    all_procs = get_all_process_table()
    listening = get_listening_ports(all_procs)
    cf = get_cloudflared_status()

    port_counts = {}
    for e in entries:
        port_counts[e["port"]] = port_counts.get(e["port"], 0) + 1

    services = []
    total_mem_mb = 0.0
    claimed_ports = set()

    for e in entries:
        port = e["port"]
        port_procs = listening.get(port, [])
        proc = match_process_for_entry(e, port_procs)
        if not proc and port_counts.get(port, 0) == 1 and port_procs:
            proc = port_procs[0]

        conflict_proc = None
        if not proc and port_procs:
            conflict_proc = port_procs[0]

        mem_mb = proc["mem_mb"] if proc else 0.0
        proc_count = proc["proc_count"] if proc else 0
        if proc:
            total_mem_mb += mem_mb
            claimed_ports.add(port)

        mem_status = "normal"
        if mem_mb >= MEM_ALERT_MB:
            mem_status = "alert"
        elif mem_mb >= MEM_WARN_MB:
            mem_status = "warn"

        stack_eval = evaluate_project_stack(e, running_proc=proc)
        urgent_updates = list(stack_eval["urgent_updates"])
        optional_updates = list(stack_eval["optional_updates"])
        self_update_info = get_self_update_info() if e["is_self"] else None
        if e["is_self"] and self_update_info and self_update_info.get("update_available"):
            if self_update_info.get("urgent"):
                urgent_updates.insert(
                    0,
                    f"localhost-control v{VERSION} → v{self_update_info['latest_version']} (security release)",
                )
            else:
                optional_updates.insert(
                    0,
                    f"localhost-control v{VERSION} → v{self_update_info['latest_version']}",
                )
        updates = urgent_updates + optional_updates
        update_needed = len(urgent_updates) > 0
        update_available = len(optional_updates) > 0

        cf_hosts = cf["port_map"].get(port, [])
        services.append(
            {
                "id": e["id"],
                "folder": e["folder"],
                "port": port,
                "autostart": e["autostart"],
                "mode": e["mode"],
                "is_self": e["is_self"],
                "self_update": self_update_info,
                "unregistered": False,
                "manually_stopped": e["id"] in MANUALLY_STOPPED,
                "command": e["command"],
                "urls": e["urls"],
                "reachable": e["reachable"],
                "running": proc is not None,
                "pid": proc["pid"] if proc else None,
                "uptime": proc["uptime"] if proc else "",
                "mem_mb": mem_mb,
                "proc_count": proc_count,
                "mem_status": mem_status,
                "stack": stack_eval["stack"],
                "urgent_updates": urgent_updates,
                "optional_updates": optional_updates,
                "updates": updates,
                "update_needed": update_needed,
                "update_available": update_available,
                "proc_args": proc["args"] if proc else "",
                "conflict": (
                    {
                        "pid": conflict_proc["pid"],
                        "cwd": conflict_proc["cwd"],
                        "args": conflict_proc["args"],
                    }
                    if conflict_proc
                    else None
                ),
                "cloudflare_tunnel_hosts": cf_hosts,
            }
        )

    # Auto-detect any running server inside WORKSPACE_DIR/<project> not yet in servers.conf
    configured_folders = {e["folder"] for e in entries}
    for port, procs in sorted(listening.items()):
        if port in claimed_ports or port == DASHBOARD_PORT or port >= 49152:
            continue
        for p in procs:
            cwd = os.path.normpath(p.get("cwd") or "")
            args = p.get("args") or ""
            cmd_name = (p.get("cmd") or "").lower()
            if not cwd.startswith(WORKSPACE_DIR + "/"):
                continue
            if cmd_name in ("claude", "agy", "codex", "language_", "electron") or any(
                k in args.lower()
                for k in ("agy ", "language_server", "codex", "claude.app", "claude-code", "antigravity")
            ):
                continue
            rel_parts = os.path.relpath(cwd, WORKSPACE_DIR).split(os.sep)
            folder = rel_parts[0]
            if folder in configured_folders or folder.startswith("."):
                continue
            mem_mb = p.get("mem_mb", 0.0)
            total_mem_mb += mem_mb
            mem_status = "alert" if mem_mb >= MEM_ALERT_MB else ("warn" if mem_mb >= MEM_WARN_MB else "normal")
            temp_entry = {
                "folder": folder,
                "abs_path": os.path.join(WORKSPACE_DIR, folder),
                "command": args,
            }
            stack_eval = evaluate_project_stack(temp_entry, running_proc=p)
            services.append(
                {
                    "id": f"auto_{slugify(folder)}_{port}",
                    "folder": folder,
                    "port": port,
                    "autostart": False,
                    "mode": detect_mode(args),
                    "is_self": False,
                    "unregistered": True,
                    "manually_stopped": False,
                    "command": args,
                    "urls": [f"http://localhost:{port}"],
                    "reachable": f"http://localhost:{port}",
                    "running": True,
                    "pid": p["pid"],
                    "uptime": p["uptime"],
                    "mem_mb": mem_mb,
                    "proc_count": p.get("proc_count", 1),
                    "mem_status": mem_status,
                    "stack": stack_eval["stack"],
                    "urgent_updates": stack_eval["urgent_updates"],
                    "optional_updates": stack_eval["optional_updates"],
                    "updates": stack_eval["updates"],
                    "update_needed": stack_eval["update_needed"],
                    "update_available": stack_eval["update_available"],
                    "proc_args": args,
                    "conflict": None,
                    "cloudflare_tunnel_hosts": cf["port_map"].get(port, []),
                }
            )
            break

    for rule in cf["ingress"]:
        rport = rule.get("port")
        rule["origin_up"] = bool(rport and rport in listening)
        if rport and rport in listening:
            p0 = listening[rport][0]
            rule["origin_cwd"] = (
                os.path.relpath(p0["cwd"], WORKSPACE_DIR)
                if p0.get("cwd", "").startswith(WORKSPACE_DIR)
                else p0.get("cmd", "")
            )
            rule["origin_pid"] = p0["pid"]
        else:
            rule["origin_cwd"] = None
            rule["origin_pid"] = None

    return {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "version": VERSION,
        "self_update": get_self_update_info(),
        "conf_file": CONF_FILE,
        "mem_warn_mb": MEM_WARN_MB,
        "mem_alert_mb": MEM_ALERT_MB,
        "total_mem_mb": round(total_mem_mb, 1),
        "services": services,
        "cloudflare": cf,
    }


def supervisor_loop():
    while True:
        try:
            entries = parse_conf()
            listening = get_listening_ports()
            for e in entries:
                if e.get("is_self") or not e["autostart"]:
                    continue
                with LOCK:
                    if e["id"] in MANUALLY_STOPPED:
                        continue
                port = e["port"]
                if port not in listening:
                    start_service(e)
                    time.sleep(1.5)
        except Exception:
            pass
        time.sleep(15)


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Local Server Control — localhost</title>
<style>
  :root {
    --bg: #0b0f17;
    --card: #131a26;
    --card-hover: #182130;
    --border: #232f42;
    --text: #e6edf3;
    --muted: #8b949e;
    --green: #2ea043;
    --green-bg: rgba(46, 160, 67, 0.14);
    --red: #f85149;
    --red-bg: rgba(248, 81, 73, 0.16);
    --amber: #d29922;
    --amber-bg: rgba(210, 153, 34, 0.16);
    --blue: #58a6ff;
    --blue-bg: rgba(88, 166, 255, 0.14);
    --cf: #f6821f;
    --cf-bg: rgba(246, 130, 31, 0.14);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 24px 32px;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  .header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 18px;
    padding-bottom: 16px;
    border-bottom: 1px solid var(--border);
    flex-wrap: wrap;
    gap: 12px;
  }
  .title-wrap h1 {
    margin: 0;
    font-size: 20px;
    font-weight: 600;
    letter-spacing: -0.02em;
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .title-wrap .sub {
    font-size: 12px;
    color: var(--muted);
    margin-top: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .top-badges {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 500;
    border: 1px solid var(--border);
    background: var(--card);
  }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    display: inline-block;
  }
  .dot.green { background: #3fb950; box-shadow: 0 0 8px #3fb950; }
  .dot.red { background: var(--red); box-shadow: 0 0 8px var(--red); }
  .dot.amber { background: var(--amber); }

  .alert-banner {
    display: none;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 12px 16px;
    margin-bottom: 16px;
    border-radius: 8px;
    background: rgba(248, 81, 73, 0.14);
    border: 1px solid rgba(248, 81, 73, 0.45);
    color: #ffa198;
    font-size: 13.5px;
    font-weight: 500;
  }
  .alert-banner.visible { display: flex; }

  .section-title {
    font-size: 13px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    margin: 22px 0 10px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
  }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 13.5px;
  }
  th {
    text-align: left;
    padding: 10px 14px;
    font-size: 11.5px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
    background: rgba(255,255,255,0.02);
    border-bottom: 1px solid var(--border);
  }
  td {
    padding: 12px 14px;
    border-bottom: 1px solid rgba(35, 47, 66, 0.6);
    vertical-align: middle;
  }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: var(--card-hover); }
  tr.row-alert td { background: rgba(248, 81, 73, 0.06); }

  .proj-header {
    display: flex;
    align-items: center;
    gap: 6px;
    cursor: pointer;
    user-select: none;
  }
  .chevron {
    font-size: 11px;
    color: var(--muted);
    width: 12px;
    display: inline-block;
    transition: transform 0.15s ease;
  }
  .chevron.open {
    transform: rotate(90deg);
    color: var(--blue);
  }
  .proj-name {
    font-weight: 600;
    color: var(--text);
    font-size: 14px;
  }
  .proj-header:hover .proj-name {
    color: var(--blue);
  }
  .self-tag {
    font-size: 10px;
    padding: 1px 6px;
    border-radius: 4px;
    background: rgba(88, 166, 255, 0.16);
    color: var(--blue);
    border: 1px solid rgba(88, 166, 255, 0.35);
    text-transform: uppercase;
  }
  .proj-stack {
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
    margin-top: 6px;
    padding-left: 18px;
  }
  .stack-chip {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 10.5px;
    padding: 1px 6px;
    border-radius: 4px;
    background: rgba(255, 255, 255, 0.04);
    color: #a5b4fc;
    border: 1px solid rgba(165, 180, 252, 0.2);
  }
  .proj-cmd {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11px;
    color: var(--muted);
    margin-top: 4px;
    padding-left: 18px;
    max-width: 340px;
    word-break: break-all;
    white-space: normal;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 8px;
    border-radius: 6px;
    font-size: 11.5px;
    font-weight: 600;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .badge.up { background: var(--green-bg); color: #56d364; border: 1px solid rgba(46,160,67,0.35); }
  .badge.down { background: rgba(139,148,158,0.12); color: var(--muted); border: 1px solid rgba(139,148,158,0.2); }
  .badge.conflict { background: var(--amber-bg); color: #e3b341; border: 1px solid rgba(210,153,34,0.35); }
  .update-badges {
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
    margin-top: 5px;
  }
  .badge.update-needed {
    background: var(--red-bg);
    color: #ff7b72;
    border: 1px solid rgba(248, 81, 73, 0.55);
    font-size: 10.5px;
    padding: 2px 7px;
    cursor: pointer;
  }
  .badge.update-needed:hover {
    background: rgba(248, 81, 73, 0.28);
  }
  .badge.update-available {
    background: var(--blue-bg);
    color: #79c0ff;
    border: 1px solid rgba(88, 166, 255, 0.4);
    font-size: 10.5px;
    padding: 2px 7px;
    cursor: pointer;
  }
  .badge.update-available:hover {
    background: rgba(88, 166, 255, 0.25);
  }
  .update-details {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 10.5px;
    margin-top: 5px;
    line-height: 1.35;
  }
  .update-details.urgent {
    color: #ff7b72;
  }
  .update-details.optional {
    color: #79c0ff;
  }
  .update-group-label {
    font-size: 9.5px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    opacity: 0.85;
    margin-bottom: 1px;
  }
  .badge.mem-ok { background: rgba(255,255,255,0.04); color: #c9d1d9; border: 1px solid var(--border); }
  .badge.mem-warn { background: var(--amber-bg); color: #e3b341; border: 1px solid rgba(210,153,34,0.45); }
  .badge.mem-alert {
    background: var(--red-bg);
    color: #ff7b72;
    border: 1px solid rgba(248, 81, 73, 0.6);
    animation: pulseAlert 1.6s infinite ease-in-out;
  }
  @keyframes pulseAlert {
    0%, 100% { box-shadow: 0 0 0 0 rgba(248, 81, 73, 0.35); }
    50% { box-shadow: 0 0 10px 2px rgba(248, 81, 73, 0.45); }
  }
  .badge.cf { background: var(--cf-bg); color: #ffa657; border: 1px solid rgba(246,130,31,0.35); text-decoration: none; margin: 2px 4px 2px 0; }
  .badge.cf:hover { background: rgba(246, 130, 31, 0.25); }
  .badge.url { background: var(--blue-bg); color: var(--blue); border: 1px solid rgba(88,166,255,0.3); text-decoration: none; margin: 2px 4px 2px 0; }
  .badge.url:hover { background: rgba(88, 166, 255, 0.25); }
  .badge.worker { background: rgba(163, 113, 247, 0.14); color: #d2a8ff; border: 1px solid rgba(163, 113, 247, 0.35); text-decoration: none; margin: 2px 4px 2px 0; }

  .port-cell {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .port-link {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-weight: 600;
    color: var(--blue);
    text-decoration: none;
  }
  .port-link:hover { text-decoration: underline; }
  .port-edit-btn {
    padding: 2px 5px;
    font-size: 11px;
    color: var(--muted);
    background: transparent;
    border: 1px solid transparent;
    border-radius: 4px;
  }
  .port-edit-btn:hover {
    color: var(--text);
    background: #1c2536;
    border-color: var(--border);
  }
  .port-input {
    width: 68px;
    padding: 3px 6px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    color: var(--text);
    background: #0b0f17;
    border: 1px solid var(--blue);
    border-radius: 5px;
    outline: none;
  }
  .meta-small {
    font-size: 11px;
    color: var(--muted);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    margin-top: 2px;
  }

  .actions-wrap {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .mode-switch {
    display: inline-flex;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: #0d131f;
    overflow: hidden;
  }
  .mode-btn {
    padding: 4px 8px;
    font-size: 10.5px;
    font-weight: 600;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    border: none;
    border-radius: 0;
    background: transparent;
    color: var(--muted);
    cursor: pointer;
  }
  .mode-btn:hover {
    color: var(--text);
    background: rgba(255,255,255,0.04);
  }
  .mode-btn.active-dev {
    background: rgba(88, 166, 255, 0.22);
    color: #79c0ff;
  }
  .mode-btn.active-prod {
    background: rgba(46, 160, 67, 0.25);
    color: #7ee787;
  }

  .btn-group {
    display: flex;
    gap: 6px;
    flex-wrap: wrap;
  }
  button {
    cursor: pointer;
    font-family: inherit;
    font-size: 12px;
    font-weight: 500;
    padding: 5px 10px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: #1c2536;
    color: var(--text);
    transition: all 0.12s ease;
  }
  button:hover { background: #263248; border-color: #384863; }
  button:disabled { opacity: 0.45; cursor: wait; }
  button.primary { background: rgba(46, 160, 67, 0.2); border-color: rgba(46, 160, 67, 0.5); color: #7ee787; }
  button.primary:hover { background: rgba(46, 160, 67, 0.32); }
  button.danger { background: rgba(248, 81, 73, 0.15); border-color: rgba(248, 81, 73, 0.4); color: #ff7b72; }
  button.danger:hover { background: rgba(248, 81, 73, 0.28); }
  button.warn { background: rgba(210, 153, 34, 0.16); border-color: rgba(210, 153, 34, 0.45); color: #e3b341; }
  button.warn:hover { background: rgba(210, 153, 34, 0.28); }

  .toggle {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    cursor: pointer;
    font-size: 12px;
    user-select: none;
  }
  .toggle input { accent-color: #3fb950; width: 15px; height: 15px; cursor: pointer; }

  .cf-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
    gap: 10px;
    padding: 14px;
  }
  .cf-item {
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: rgba(255,255,255,0.015);
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
  }
  .cf-host {
    font-weight: 600;
    font-size: 13px;
    color: #ffa657;
    text-decoration: none;
  }
  .cf-host:hover { text-decoration: underline; }
  .cf-target {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11.5px;
    color: var(--muted);
    margin-top: 2px;
    display: flex;
    align-items: center;
    gap: 5px;
  }

  .modal-backdrop {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.7);
    z-index: 100;
    align-items: center;
    justify-content: center;
    padding: 24px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    width: 100%;
    max-width: 920px;
    max-height: 82vh;
    display: flex;
    flex-direction: column;
  }
  .modal-header {
    padding: 12px 16px;
    border-bottom: 1px solid var(--border);
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-weight: 600;
  }
  .modal-body {
    padding: 14px 16px;
    overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    white-space: pre-wrap;
    background: #090d14;
    color: #c9d1d9;
    flex: 1;
  }
  .toast {
    position: fixed;
    bottom: 20px;
    right: 24px;
    background: #1f293d;
    border: 1px solid #3b4e70;
    color: var(--text);
    padding: 10px 16px;
    border-radius: 8px;
    font-size: 13px;
    display: none;
    z-index: 200;
    box-shadow: 0 8px 24px rgba(0,0,0,0.4);
  }
</style>
</head>
<body>

<div class="header">
  <div class="title-wrap">
    <h1>
      <span>Workspace Server Control</span>
    </h1>
    <div class="sub" id="confPath">servers.conf</div>
  </div>
  <div class="top-badges">
    <label class="pill toggle" title="Toggle tech stack, startup commands, and update paths for all rows">
      <input type="checkbox" id="fullDetailsToggle" onchange="toggleFullDetails(this.checked)">
      <span>Full Details</span>
    </label>
    <div class="pill" id="totalMemPill">
      <span>RAM: —</span>
    </div>
    <div class="pill" id="cfDaemonPill">
      <span class="dot amber"></span>
      <span>Cloudflare Tunnel: checking...</span>
    </div>
    <div class="pill">
      <span id="lastUpdated">Updating...</span>
    </div>
    <button onclick="fetchStatus()">Refresh</button>
  </div>
</div>

<div class="alert-banner" id="memAlertBanner"></div>

<div class="section-title">
  <span>Configured Workspace Projects (click any project to expand details)</span>
  <span id="runningSummary"></span>
</div>

<div class="card">
  <table>
    <thead>
      <tr>
        <th>Project</th>
        <th>Status</th>
        <th>Memory (Tree RSS)</th>
        <th>Local Port</th>
        <th>Reachable At (Local & Online)</th>
        <th>Cloudflare Tunnel Match</th>
        <th>Auto-Start</th>
        <th>Mode & Actions</th>
      </tr>
    </thead>
    <tbody id="servicesBody">
      <tr><td colspan="8" style="color:var(--muted)">Loading services...</td></tr>
    </tbody>
  </table>
</div>

<div class="section-title">
  <span>Active Cloudflare Tunnel Ingress Routes (Synced with Cloudflare Zero Trust API)</span>
  <span id="cfVersion"></span>
</div>

<div class="card">
  <div class="cf-grid" id="cfGrid">
    <div style="color:var(--muted)">Loading tunnel routes...</div>
  </div>
</div>

<div class="modal-backdrop" id="logModal" onclick="if(event.target===this)closeLogs()">
  <div class="modal">
    <div class="modal-header">
      <span id="logModalTitle">Logs</span>
      <button onclick="closeLogs()">Close</button>
    </div>
    <div class="modal-body" id="logModalContent">Loading...</div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
let editingPortId = null;
let showFullDetails = localStorage.getItem('lc_full_details') === '1';
let expandedRows = new Set();
let lastData = null;

document.getElementById('fullDetailsToggle').checked = showFullDetails;

function toggleFullDetails(checked) {
  showFullDetails = checked;
  localStorage.setItem('lc_full_details', checked ? '1' : '0');
  if (lastData) render(lastData);
}

function toggleRowExpand(id) {
  if (expandedRows.has(id)) {
    expandedRows.delete(id);
  } else {
    expandedRows.add(id);
  }
  if (lastData) render(lastData);
}

function showToast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.display = 'block';
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { t.style.display = 'none'; }, 4000);
}

function formatMem(mb) {
  if (!mb || mb <= 0) return '—';
  if (mb >= 1024) return (mb / 1024).toFixed(2) + ' GB';
  return Math.round(mb) + ' MB';
}

function formatUrlBadge(u) {
  const isWorker = u.toLowerCase().includes('worker');
  const cleanUrl = u.replace(/\\s*\\(.*?\\)\\s*/g, '').trim();
  const label = u.replace(/^https?:\\/\\//, '');
  const cls = isWorker ? 'badge worker' : 'badge url';
  return `<a class="${cls}" href="${cleanUrl}" target="_blank" rel="noopener">${label} ↗</a>`;
}

async function fetchStatus() {
  if (editingPortId) return;
  try {
    const res = await fetch('/api/status');
    const data = await res.json();
    lastData = data;
    render(data);
  } catch (e) {
    console.error(e);
  }
}

function startEditPort(id, folder, currentPort) {
  editingPortId = id;
  const cell = document.getElementById('port-cell-' + id);
  if (!cell) return;
  cell.innerHTML = `
    <input type="number" min="1" max="65535" class="port-input" id="port-input-${id}" value="${currentPort}"
      onkeydown="if(event.key==='Enter')savePort('${id}','${folder}',${currentPort}); if(event.key==='Escape')cancelEditPort();" />
    <button class="primary" style="padding:3px 7px;font-size:11px" onclick="savePort('${id}','${folder}',${currentPort})">Save</button>
    <button style="padding:3px 6px;font-size:11px" onclick="cancelEditPort()">✕</button>
  `;
  const inp = document.getElementById('port-input-' + id);
  if (inp) { inp.focus(); inp.select(); }
}

function startEditCfPort(hostname, currentPort) {
  const safeId = hostname.replace(/[^a-zA-Z0-9]/g, '_');
  editingPortId = 'cf_' + safeId;
  const el = document.getElementById('cf-target-' + safeId);
  if (!el) return;
  el.innerHTML = `
    <span>localhost:</span>
    <input type="number" min="1" max="65535" class="port-input" id="cf-input-${safeId}" value="${currentPort}"
      onkeydown="if(event.key==='Enter')saveCfPort('${hostname}','${safeId}',${currentPort}); if(event.key==='Escape')cancelEditPort();" />
    <button class="primary" style="padding:2px 6px;font-size:11px" onclick="saveCfPort('${hostname}','${safeId}',${currentPort})">Save</button>
    <button style="padding:2px 5px;font-size:11px" onclick="cancelEditPort()">✕</button>
  `;
  const inp = document.getElementById('cf-input-' + safeId);
  if (inp) { inp.focus(); inp.select(); }
}

function cancelEditPort() {
  editingPortId = null;
  fetchStatus();
}

async function savePort(id, folder, oldPort) {
  const inp = document.getElementById('port-input-' + id);
  if (!inp) return;
  const newPort = parseInt(inp.value, 10);
  editingPortId = null;
  if (!newPort || newPort < 1 || newPort > 65535 || newPort === oldPort) {
    fetchStatus();
    return;
  }
  showToast(`Updating ${folder} (:${oldPort} → :${newPort}) + syncing Cloudflare...`);
  try {
    const res = await fetch('/api/port', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({folder, old_port: oldPort, new_port: newPort})
    });
    const out = await res.json();
    showToast(out.message || 'Port updated');
    setTimeout(fetchStatus, 1200);
  } catch (e) {
    showToast('Error: ' + e.message);
    fetchStatus();
  }
}

async function saveCfPort(hostname, safeId, oldPort) {
  const inp = document.getElementById('cf-input-' + safeId);
  if (!inp) return;
  const newPort = parseInt(inp.value, 10);
  editingPortId = null;
  if (!newPort || newPort < 1 || newPort > 65535 || newPort === oldPort) {
    fetchStatus();
    return;
  }
  showToast(`Updating Cloudflare Tunnel ${hostname} → :${newPort}...`);
  try {
    const res = await fetch('/api/cf-port', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({hostname, new_port: newPort})
    });
    const out = await res.json();
    showToast(out.message || 'Cloudflare Tunnel updated');
    setTimeout(fetchStatus, 1500);
  } catch (e) {
    showToast('Error: ' + e.message);
    fetchStatus();
  }
}

async function setServiceMode(folder, port, mode) {
  showToast(`Switching ${folder} to ${mode.toUpperCase()} mode...`);
  try {
    const res = await fetch('/api/mode', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({folder, port, mode})
    });
    const out = await res.json();
    showToast(out.message || `Switched to ${mode.toUpperCase()}`);
    setTimeout(fetchStatus, 1200);
  } catch (e) {
    showToast('Error: ' + e.message);
  }
}

function render(data) {
  document.getElementById('lastUpdated').textContent = 'Updated ' + data.timestamp.split(' ')[1];
  document.getElementById('confPath').textContent = data.conf_file;

  const highMemServices = data.services.filter(s => s.running && s.mem_status === 'alert');
  const warnMemServices = data.services.filter(s => s.running && s.mem_status === 'warn');

  const memPill = document.getElementById('totalMemPill');
  const dotCls = highMemServices.length ? 'red' : (warnMemServices.length ? 'amber' : 'green');
  memPill.innerHTML = `<span class="dot ${dotCls}"></span><span>Total Server RAM: ${formatMem(data.total_mem_mb)}</span>`;

  const banner = document.getElementById('memAlertBanner');
  if (highMemServices.length) {
    const names = highMemServices.map(s => `<strong>${s.folder}</strong> (${formatMem(s.mem_mb)})`).join(', ');
    banner.innerHTML = `<div>🚨 <strong>High Memory Footprint (&gt; 1.5 GB):</strong> ${names}</div>
                        <div style="font-size:12px;color:#ffdcd7">Switch to PROD mode or click Restart to reclaim memory</div>`;
    banner.classList.add('visible');
  } else {
    banner.classList.remove('visible');
  }

  const cf = data.cloudflare;
  const cfPill = document.getElementById('cfDaemonPill');
  if (cf.running) {
    cfPill.innerHTML = `<span class="dot green"></span><span>cloudflared Tunnel UP (PID ${cf.pid} · ${cf.uptime})</span>`;
  } else {
    cfPill.innerHTML = `<span class="dot red"></span><span>cloudflared Tunnel DOWN</span>`;
  }
  document.getElementById('cfVersion').textContent = cf.version ? `Tunnel Config v${cf.version}` : '';

  const runningCount = data.services.filter(s => s.running).length;
  const urgentCount = data.services.filter(s => s.update_needed).length;
  const optionalCount = data.services.filter(s => s.update_available).length;
  const summaryParts = [`${runningCount} of ${data.services.length} running`];
  if (urgentCount > 0) summaryParts.push(`${urgentCount} update${urgentCount === 1 ? '' : 's'} needed (security)`);
  if (optionalCount > 0) summaryParts.push(`${optionalCount} update${optionalCount === 1 ? '' : 's'} available`);
  if (urgentCount === 0 && optionalCount === 0) summaryParts.push('all up to date');
  document.getElementById('runningSummary').textContent = summaryParts.join(' · ');

  const tbody = document.getElementById('servicesBody');
  tbody.innerHTML = data.services.map(s => {
    const isExpanded = showFullDetails || expandedRows.has(s.id);

    let statusHtml = '';
    if (s.running) {
      statusHtml = `<div><span class="badge up"><span class="dot green"></span>RUNNING</span></div>
                    <div class="meta-small">PID ${s.pid} · up ${s.uptime}</div>`;
    } else if (s.conflict) {
      statusHtml = `<div><span class="badge conflict">PORT USED</span></div>
                    <div class="meta-small">by PID ${s.conflict.pid}</div>`;
    } else {
      statusHtml = `<div><span class="badge down">STOPPED</span></div>`;
    }

    const urgentUpdates = s.urgent_updates || [];
    const optionalUpdates = s.optional_updates || [];
    if (urgentUpdates.length || optionalUpdates.length) {
      let badges = '';
      if (urgentUpdates.length) {
        const label = urgentUpdates.length > 1 ? `🛡️ UPDATE NEEDED (${urgentUpdates.length})` : '🛡️ UPDATE NEEDED';
        badges += `<span class="badge update-needed" title="Urgent security update needed - click to toggle details" onclick="toggleRowExpand('${s.id}')">${label}</span>`;
      }
      if (optionalUpdates.length) {
        const label = optionalUpdates.length > 1 ? `⬆️ UPDATE AVAILABLE (${optionalUpdates.length})` : '⬆️ UPDATE AVAILABLE';
        badges += `<span class="badge update-available" title="Optional update available - click to toggle details" onclick="toggleRowExpand('${s.id}')">${label}</span>`;
      }
      statusHtml += `<div class="update-badges">${badges}</div>`;
      if (isExpanded) {
        if (urgentUpdates.length) {
          statusHtml += `<div class="update-details urgent"><div class="update-group-label">Urgent (security)</div>${urgentUpdates.join('<br>')}</div>`;
        }
        if (optionalUpdates.length) {
          statusHtml += `<div class="update-details optional"><div class="update-group-label">Optional</div>${optionalUpdates.join('<br>')}</div>`;
        }
      }
    }

    const stackChips = (isExpanded && s.stack && s.stack.length)
      ? `<div class="proj-stack">${s.stack.map(st => `<span class="stack-chip">${st}</span>`).join('')}</div>`
      : '';
    const cmdHtml = isExpanded
      ? `<div class="proj-cmd" title="${s.command}">${s.command}</div>`
      : '';

    let memHtml = '<span style="color:var(--muted);font-size:12px">—</span>';
    if (s.running) {
      if (s.mem_status === 'alert') {
        memHtml = `<span class="badge mem-alert">🚨 ${formatMem(s.mem_mb)} HIGH</span>
                   <div class="meta-small">${s.proc_count} proc${s.proc_count > 1 ? 's' : ''} (&gt;1.5 GB)</div>`;
      } else if (s.mem_status === 'warn') {
        memHtml = `<span class="badge mem-warn">⚠️ ${formatMem(s.mem_mb)}</span>
                   <div class="meta-small">${s.proc_count} proc${s.proc_count > 1 ? 's' : ''} (&gt;1.0 GB)</div>`;
      } else {
        memHtml = `<span class="badge mem-ok">${formatMem(s.mem_mb)}</span>
                   <div class="meta-small">${s.proc_count} proc${s.proc_count > 1 ? 's' : ''}</div>`;
      }
    }

    const urlsHtml = s.urls.map(formatUrlBadge).join('');

    const cfHtml = (s.cloudflare_tunnel_hosts && s.cloudflare_tunnel_hosts.length)
      ? s.cloudflare_tunnel_hosts.map(h =>
          `<a class="badge cf" href="https://${h}" target="_blank" rel="noopener">⚡ ${h} → :${s.port}</a>`
        ).join('')
      : `<span style="color:var(--muted);font-size:12px">—</span>`;

    const modeSwitchHtml = s.is_self
      ? ''
      : `<div class="mode-switch" title="DEV = hot reload for fast changes · PROD = low RAM for regular use">
           <button class="mode-btn ${s.mode === 'dev' ? 'active-dev' : ''}" onclick="setServiceMode('${s.folder}', ${s.port}, 'dev')">DEV</button>
           <button class="mode-btn ${s.mode === 'prod' ? 'active-prod' : ''}" onclick="setServiceMode('${s.folder}', ${s.port}, 'prod')">PROD</button>
         </div>`;

    let actionBtns = '';
    if (s.is_self) {
      const su = s.self_update;
      const updateBtn = (su && su.update_available)
        ? `<button class="primary" title="Fast-forward to ${su.tag} and restart dashboard (other services stay running)" onclick="doSelfUpdate(this)">Update ${su.tag}</button>`
        : '';
      actionBtns = `${updateBtn}<button class="warn" onclick="doAction('restart', '${s.folder}', ${s.port}, this)">Restart</button>`;
    } else if (s.running) {
      actionBtns = `<button class="warn" onclick="doAction('restart', '${s.folder}', ${s.port}, this)">Restart</button>
                    <button class="danger" onclick="doAction('stop', '${s.folder}', ${s.port}, this)">Stop</button>`;
    } else {
      actionBtns = `<button class="primary" onclick="doAction('start', '${s.folder}', ${s.port}, this)">Start</button>`;
    }

    const portHref = s.port === 80 ? 'http://localhost' : `http://localhost:${s.port}`;
    const selfVerTag = (s.is_self && s.self_update && s.self_update.current_version)
      ? `<span class="self-tag">v${s.self_update.current_version}</span>`
      : '';
    const selfRelCls = (s.self_update && s.self_update.urgent) ? 'update-needed' : 'update-available';
    const selfRelIcon = (s.self_update && s.self_update.urgent) ? '🛡️' : '⬆️';
    const selfRelLink = (s.is_self && s.self_update && s.self_update.update_available && s.self_update.release_url)
      ? `<a class="badge ${selfRelCls}" style="margin-left:4px;text-decoration:none" href="${s.self_update.release_url}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${selfRelIcon} ${s.self_update.tag} ↗</a>`
      : '';
    const selfTag = s.is_self ? `<span class="self-tag">Dashboard</span>${selfVerTag}${selfRelLink}` : '';
    const editPortBtn = s.is_self
      ? ''
      : `<button class="port-edit-btn" title="Change local & Cloudflare port" onclick="startEditPort('${s.id}', '${s.folder}', ${s.port})">✎</button>`;
    const rowCls = (s.running && s.mem_status === 'alert') ? 'row-alert' : '';

    return `<tr class="${rowCls}">
      <td>
        <div class="proj-header" onclick="toggleRowExpand('${s.id}')" title="Click to toggle tech stack, command, and update details">
          <span class="chevron ${isExpanded ? 'open' : ''}">▸</span>
          <span class="proj-name">${s.folder}</span>
          ${selfTag}
        </div>
        ${stackChips}
        ${cmdHtml}
      </td>
      <td>${statusHtml}</td>
      <td>${memHtml}</td>
      <td>
        <div class="port-cell" id="port-cell-${s.id}">
          <a class="port-link" href="${portHref}" target="_blank">:${s.port}</a>
          ${editPortBtn}
        </div>
      </td>
      <td>${urlsHtml}</td>
      <td>${cfHtml}</td>
      <td>
        <label class="toggle">
          <input type="checkbox" ${s.autostart ? 'checked' : ''} ${s.is_self ? 'disabled' : ''} onchange="toggleAutostart('${s.folder}', ${s.port}, this.checked)">
          <span>${s.autostart ? (s.is_self ? 'LaunchAgent' : 'On boot') : 'Off'}</span>
        </label>
      </td>
      <td>
        <div class="actions-wrap">
          ${modeSwitchHtml}
          <div class="btn-group">
            ${actionBtns}
            <button onclick="openLogs('${s.folder}', ${s.port})">Logs</button>
          </div>
        </div>
      </td>
    </tr>`;
  }).join('');

  const cfGrid = document.getElementById('cfGrid');
  if (!cf.ingress || !cf.ingress.length) {
    cfGrid.innerHTML = `<div style="color:var(--muted)">No ingress rules found.</div>`;
  } else {
    cfGrid.innerHTML = cf.ingress.map(r => {
      const safeId = r.hostname.replace(/[^a-zA-Z0-9]/g, '_');
      const badge = r.origin_up
        ? `<span class="badge up">LIVE (${r.origin_cwd || 'PID ' + r.origin_pid})</span>`
        : `<span class="badge down">ORIGIN OFF</span>`;
      return `<div class="cf-item">
        <div>
          <a class="cf-host" href="https://${r.hostname}" target="_blank" rel="noopener">https://${r.hostname} ↗</a>
          <div class="cf-target" id="cf-target-${safeId}">
            <span>${r.service}</span>
            <button class="port-edit-btn" title="Change Cloudflare Tunnel target port" onclick="startEditCfPort('${r.hostname}', ${r.port || 80})">✎</button>
          </div>
        </div>
        <div>${badge}</div>
      </div>`;
    }).join('');
  }
}

async function doSelfUpdate(btn) {
  if (btn) btn.disabled = true;
  showToast('Updating localhost-control to latest release...');
  try {
    const res = await fetch('/api/self-update', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
    const out = await res.json();
    showToast(out.message || (out.ok ? 'Updated, restarting...' : 'Update failed'));
    if (out.ok) {
      setTimeout(() => location.reload(), 2500);
    } else if (btn) {
      btn.disabled = false;
    }
  } catch (e) {
    showToast('Error: ' + e.message);
    if (btn) btn.disabled = false;
  }
}

async function doAction(action, folder, port, btn) {
  if (btn) btn.disabled = true;
  showToast(`${action.toUpperCase()}: ${folder} (:${port})...`);
  try {
    const res = await fetch('/api/action', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action, folder, port})
    });
    const out = await res.json();
    showToast(out.message || 'Done');
    setTimeout(fetchStatus, 1000);
  } catch (e) {
    showToast('Error: ' + e.message);
  } finally {
    if (btn) setTimeout(() => { btn.disabled = false; }, 1000);
  }
}

async function toggleAutostart(folder, port, enabled) {
  try {
    const res = await fetch('/api/autostart', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({folder, port, enabled})
    });
    const out = await res.json();
    showToast(out.message || 'Updated servers.conf');
    fetchStatus();
  } catch (e) {
    showToast('Error: ' + e.message);
  }
}

async function openLogs(folder, port) {
  document.getElementById('logModalTitle').textContent = `Logs — ${folder} (:${port})`;
  document.getElementById('logModalContent').textContent = 'Loading...';
  document.getElementById('logModal').classList.add('open');
  try {
    const res = await fetch(`/api/logs?folder=${encodeURIComponent(folder)}&port=${port}`);
    const out = await res.json();
    const box = document.getElementById('logModalContent');
    box.textContent = out.logs || '(No log output yet)';
    box.scrollTop = box.scrollHeight;
  } catch (e) {
    document.getElementById('logModalContent').textContent = 'Error loading logs: ' + e.message;
  }
}

function closeLogs() {
  document.getElementById('logModal').classList.remove('open');
}

fetchStatus();
setInterval(fetchStatus, 5000);
</script>
</body>
</html>
"""


class ReusableHTTPServer(HTTPServer):
    allow_reuse_address = True
    request_queue_size = 16


class ControlHandler(BaseHTTPRequestHandler):
    timeout = 5
    def log_message(self, format, *args):
        pass

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_str, status=200):
        body = html_str.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            return self._send_html(DASHBOARD_HTML)

        if parsed.path == "/api/status":
            return self._send_json(build_status_payload())

        if parsed.path == "/api/logs":
            qs = parse_qs(parsed.query)
            folder = (qs.get("folder") or [""])[0]
            log_file = os.path.join(LOG_DIR, f"{slugify(folder)}.log")
            if os.path.exists(log_file):
                try:
                    out = subprocess.check_output(
                        ["tail", "-n", "120", log_file],
                        stderr=subprocess.DEVNULL,
                        text=True,
                    )
                except Exception as e:
                    out = str(e)
            else:
                out = f"Log file {log_file} does not exist yet.\n(This process was started before server_control or hasn't been restarted via the dashboard yet.)"
            return self._send_json({"logs": out})

        self._send_json({"error": "Not found"}, status=404)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            body = json.loads(raw)
        except Exception:
            body = {}

        if parsed.path == "/api/action":
            action = body.get("action")
            folder = body.get("folder")
            port = int(body.get("port", 0))
            entries = parse_conf()
            entry = next(
                (
                    e
                    for e in entries
                    if (folder and e["folder"] == folder and (not port or e["port"] == port))
                    or (not folder and port and e["port"] == port)
                ),
                None,
            )
            if not entry:
                return self._send_json(
                    {"ok": False, "message": f"Entry {folder}:{port} not found"},
                    status=404,
                )

            port = entry["port"]
            if entry.get("is_self"):
                if action == "restart":
                    self._send_json(
                        {"ok": True, "message": "Restarting localhost-control via launchd..."}
                    )
                    threading.Timer(0.2, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
                    return
                return self._send_json(
                    {"ok": False, "message": "Cannot stop dashboard from itself"},
                    status=400,
                )

            if action == "stop":
                ok, msg = stop_port(port, entry["id"])
                return self._send_json({"ok": ok, "message": msg})
            elif action == "start":
                if port in get_listening_ports():
                    stop_port(port)
                ok, msg = start_service(entry)
                return self._send_json({"ok": ok, "message": msg})
            elif action == "restart":
                stop_port(port, entry["id"])
                ok, msg = start_service(entry)
                return self._send_json({"ok": ok, "message": f"Restarted {entry['folder']} (:{port})"})

        if parsed.path == "/api/mode":
            folder = body.get("folder")
            port = int(body.get("port", 0))
            target_mode = (body.get("mode") or "dev").lower()
            if target_mode not in ("dev", "prod"):
                return self._send_json({"ok": False, "message": "Invalid mode"}, status=400)

            entries = parse_conf()
            entry = next(
                (e for e in entries if e["folder"] == folder and e["port"] == port),
                None,
            )
            if not entry:
                return self._send_json(
                    {"ok": False, "message": f"Entry {folder}:{port} not found"},
                    status=404,
                )

            listening = get_listening_ports()
            was_running = match_process_for_entry(entry, listening.get(port, [])) is not None

            ok, _ = set_mode_in_conf(folder, port, target_mode)
            if not ok:
                return self._send_json(
                    {"ok": False, "message": "Failed to update mode in servers.conf"},
                    status=500,
                )

            if was_running:
                stop_port(port, entry["id"])
                updated_entries = parse_conf()
                new_entry = next(
                    (e for e in updated_entries if e["folder"] == folder and e["port"] == port),
                    None,
                )
                if new_entry:
                    start_service(new_entry)
                return self._send_json(
                    {
                        "ok": True,
                        "message": f"Switched {folder} to {target_mode.upper()} mode and restarted",
                    }
                )

            return self._send_json(
                {
                    "ok": True,
                    "message": f"Switched {folder} to {target_mode.upper()} mode in servers.conf",
                }
            )

        if parsed.path == "/api/autostart":
            folder = body.get("folder")
            port = int(body.get("port", 0))
            enabled = bool(body.get("enabled"))
            ok = set_autostart_in_conf(folder, port, enabled)
            state_str = "enabled" if enabled else "disabled"
            return self._send_json(
                {
                    "ok": ok,
                    "message": f"Auto-start {state_str} for {folder} in servers.conf",
                }
            )

        if parsed.path == "/api/port":
            folder = body.get("folder")
            old_port = int(body.get("old_port", 0))
            new_port = int(body.get("new_port", 0))
            if not (1 <= new_port <= 65535):
                return self._send_json(
                    {"ok": False, "message": "Invalid port number"}, status=400
                )

            entries = parse_conf()
            old_entry = next(
                (e for e in entries if e["folder"] == folder and e["port"] == old_port),
                None,
            )
            if not old_entry:
                return self._send_json(
                    {"ok": False, "message": f"Entry {folder}:{old_port} not found"},
                    status=404,
                )

            listening = get_listening_ports()
            was_running = match_process_for_entry(old_entry, listening.get(old_port, [])) is not None

            ok = set_port_in_conf(folder, old_port, new_port)
            if not ok:
                return self._send_json(
                    {"ok": False, "message": "Failed to update servers.conf"}, status=500
                )

            entry_hosts = extract_entry_hostnames(old_entry)
            cf_ok, cf_msg = False, ""
            if entry_hosts:
                cf_ok, cf_msg = update_cf_tunnel_ports(entry_hosts, new_port)

            if was_running:
                stop_port(old_port, old_entry["id"])
                updated_entries = parse_conf()
                new_entry = next(
                    (e for e in updated_entries if e["folder"] == folder and e["port"] == new_port),
                    None,
                )
                if new_entry:
                    start_service(new_entry)

            msg_parts = [f"Updated {folder} to :{new_port}"]
            if was_running:
                msg_parts.append("restarted service")
            if cf_ok:
                msg_parts.append(cf_msg)
            return self._send_json({"ok": True, "message": " · ".join(msg_parts)})

        if parsed.path == "/api/self-update":
            ok, msg = perform_self_update()
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
            if ok:
                threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
            return

        if parsed.path == "/api/cf-port":
            hostname = (body.get("hostname") or "").strip()
            new_port = int(body.get("new_port", 0))
            if not hostname or not (1 <= new_port <= 65535):
                return self._send_json(
                    {"ok": False, "message": "Invalid hostname or port"}, status=400
                )
            cf_ok, cf_msg = update_cf_tunnel_ports([hostname], new_port)
            return self._send_json(
                {"ok": cf_ok, "message": cf_msg}, status=200 if cf_ok else 500
            )

        self._send_json({"error": "Unknown endpoint"}, status=404)


def main():
    load_state()
    t = threading.Thread(target=supervisor_loop, daemon=True)
    t.start()
    u = threading.Thread(target=update_check_loop, daemon=True)
    u.start()

    server = ReusableHTTPServer(("", DASHBOARD_PORT), ControlHandler)
    print(
        f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Workspace Server Control v{VERSION} listening on http://localhost (port {DASHBOARD_PORT})",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
