"""Full one-click Windows/Linux deployer for Teopard (Backend + Mini App Frontend + Smoke Check).

Double-click `deploy_vps.bat` (at repo root or `scripts/deploy_vps.bat`) or run:
    python scripts/deploy_vps.py              # default: all (be -> fe -> check)
    python scripts/deploy_vps.py be           # backend only
    python scripts/deploy_vps.py fe           # build miniapp locally + upload .output
    python scripts/deploy_vps.py check        # read-only 8-point smoke check table
    python scripts/deploy_vps.py --dry-run    # print all steps without touching VPS

Why Frontend is built locally:
    The 1 GB RAM VPS must never run `vite build`. `fe` builds `miniapp/.output` on this
    machine, verifies `/assets/index-<hash>.js` manifest consistency, uploads a single
    `.tgz`, keeps `.output.prev` for instant rollback, and restarts `teopard-bot-ui`.

Secrets & Git safety:
    - `.env`, `*.db`, and private keys are NEVER packed into source archives.
    - Existing `/opt/teopard_bot/.env` and `/etc/teopard_bot/data_encryption_key` on the
      VPS are left untouched unless `--sync-env` is explicitly passed.
    - Does NOT auto-commit or push Git unless `--push` is explicitly passed.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_VPS_HOST = "174.138.24.111"
DEFAULT_VPS_USER = "root"
DEFAULT_SSH_PORT = "22"
DEFAULT_BE_DIR = "/opt/teopard_bot"
DEFAULT_FE_DIR = "/opt/teopard-bot-ui"
DEFAULT_SERVICE_BE = "teopard-bot"
DEFAULT_SERVICE_FE = "teopard-bot-ui"
DEFAULT_APP_USER = "teopard"
DEFAULT_BE_PORT = "8787"
DEFAULT_FE_PORT = "3000"

BE_INCLUDE_PATHS = (
    "bot.py",
    "requirements.txt",
    "api",
    "core",
    "credentials",
    "execution",
    "scheduler",
    "storage",
    "streams",
    "trading",
    "prompts",
    "ops",
    "systemd",
    "scripts",
)

FORBIDDEN_ARCHIVE_PATTERNS = re.compile(
    r"(^|/)\.env(\.[^/]*)?$|(^|/).*\.(db|db-wal|db-shm|sqlite|sqlite3|pem|key|p12|ppk)$",
    re.IGNORECASE,
)
EXCLUDED_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "htmlcov",
    ".commandcode",
    "node_modules",
}


def parse_kv_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def default_ssh_key() -> str:
    candidates = [
        Path.home() / ".ssh" / "teopard_do",
        Path(r"C:\Users\admin\.ssh\teopard_do"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return ""


def domain_from_url(raw_url: str) -> str:
    text = (raw_url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlparse(text)
    return (parsed.hostname or "").strip()


def load_config() -> dict[str, str]:
    deploy_env = parse_kv_file(ROOT / ".deploy.env")
    # Read ONLY public host hints (MINI_APP_URL / BOT_STATIC_IP) from local .env if needed.
    local_env = parse_kv_file(ROOT / ".env")

    def pick(key: str, fallback: str = "") -> str:
        val = os.environ.get(key, "").strip()
        if val:
            return val
        val = deploy_env.get(key, "").strip()
        if val:
            return val
        return fallback

    vps_host = pick("VPS_HOST", local_env.get("BOT_STATIC_IP", "").strip() or DEFAULT_VPS_HOST)
    domain = pick("DOMAIN", domain_from_url(local_env.get("MINI_APP_URL", "")))
    ssh_key = pick("SSH_KEY", default_ssh_key())

    return {
        "VPS_HOST": vps_host,
        "VPS_USER": pick("VPS_USER", DEFAULT_VPS_USER),
        "SSH_KEY": ssh_key,
        "SSH_PORT": pick("SSH_PORT", DEFAULT_SSH_PORT),
        "BE_DIR": pick("BE_DIR", DEFAULT_BE_DIR),
        "FE_DIR": pick("FE_DIR", DEFAULT_FE_DIR),
        "SERVICE_BE": pick("SERVICE_BE", DEFAULT_SERVICE_BE),
        "SERVICE_FE": pick("SERVICE_FE", DEFAULT_SERVICE_FE),
        "APP_USER": pick("APP_USER", DEFAULT_APP_USER),
        "BE_PORT": pick("BE_PORT", DEFAULT_BE_PORT),
        "FE_PORT": pick("FE_PORT", DEFAULT_FE_PORT),
        "DOMAIN": domain,
        "INSTALL_BE_DEPS": pick("INSTALL_BE_DEPS", "0"),
    }


class Deployer:
    def __init__(self, cfg: dict[str, str], *, dry_run: bool = False) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self.ssh_key = cfg["SSH_KEY"]
        if self.ssh_key and not self.dry_run and not Path(self.ssh_key).is_file():
            raise SystemExit(f"[fail] SSH key not found: {self.ssh_key}")

    @property
    def target(self) -> str:
        return f"{self.cfg['VPS_USER']}@{self.cfg['VPS_HOST']}"

    def _ssh_base(self) -> list[str]:
        cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=20",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-p", self.cfg["SSH_PORT"],
        ]
        if self.ssh_key:
            cmd.extend(["-i", self.ssh_key])
        cmd.append(self.target)
        return cmd

    def _scp_base(self) -> list[str]:
        cmd = [
            "scp",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=20",
            "-P", self.cfg["SSH_PORT"],
        ]
        if self.ssh_key:
            cmd.extend(["-i", self.ssh_key])
        return cmd

    def run_local(self, command: list[str], *, cwd: Path = ROOT, capture: bool = False) -> str:
        print("+", " ".join(str(x) for x in command), flush=True)
        if self.dry_run:
            return ""
        res = subprocess.run(command, cwd=cwd, text=True, capture_output=capture)
        if res.returncode != 0:
            if capture and res.stdout:
                print(res.stdout)
            if capture and res.stderr:
                print(res.stderr, file=sys.stderr)
            raise SystemExit(res.returncode)
        return res.stdout if capture else ""

    def ssh_script(self, script: str, *, capture: bool = False) -> str:
        lf_script = script.replace("\r\n", "\n").replace("\r", "\n")
        print(f"+ ssh {self.target} bash -s <<'REMOTE'\n{lf_script.strip()}\nREMOTE", flush=True)
        if self.dry_run:
            return ""
        # Binary stdin (`text=False`) is critical on Windows: `text=True` converts `\n` to `\r\n`
        # over the pipe, causing remote Linux `bash -s` to fail with `pipefail\r: invalid option`.
        res = subprocess.run(
            [*self._ssh_base(), "bash", "-s"],
            input=lf_script.encode("utf-8"),
            capture_output=capture,
        )
        stdout_text = (res.stdout or b"").decode("utf-8", errors="replace") if capture else ""
        stderr_text = (res.stderr or b"").decode("utf-8", errors="replace") if capture else ""
        if res.returncode != 0:
            if capture and stdout_text:
                print(stdout_text)
            if capture and stderr_text:
                print(stderr_text, file=sys.stderr)
            raise SystemExit(res.returncode)
        return stdout_text

    def scp_put(self, local_path: Path, remote_path: str) -> None:
        cmd = [*self._scp_base(), str(local_path), f"{self.target}:{remote_path}"]
        print("+", " ".join(cmd), flush=True)
        if self.dry_run:
            return
        res = subprocess.run(cmd, text=True)
        if res.returncode != 0:
            raise SystemExit(res.returncode)


def verify_archive_clean(archive_path: Path) -> int:
    with tarfile.open(archive_path, "r:gz") as tf:
        names = tf.getnames()
    if not names:
        raise SystemExit(f"[fail] Archive is empty: {archive_path}")
    for name in names:
        norm = name.replace("\\", "/").lstrip("./")
        if norm == ".env.example" or norm.endswith("/.env.example"):
            continue
        if FORBIDDEN_ARCHIVE_PATTERNS.search(norm):
            raise SystemExit(f"[fail] Refusing archive containing secret/state file: {norm}")
    return len(names)


TEXT_LF_EXTENSIONS = {
    ".py", ".sh", ".service", ".nginx", ".conf", ".txt", ".md", ".json", ".toml", ".yml", ".yaml",
}


def _add_file_lf(tf: tarfile.TarFile, src: Path, arcname: str) -> None:
    if src.suffix.lower() in TEXT_LF_EXTENSIONS or src.name == ".env.example":
        raw = src.read_bytes().replace(b"\r\n", b"\n")
        info = tf.gettarinfo(str(src), arcname=arcname)
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
    else:
        tf.add(src, arcname=arcname)


def build_backend_tarball(archive_path: Path) -> int:
    with tarfile.open(archive_path, "w:gz") as tf:
        for rel_root in BE_INCLUDE_PATHS:
            src = ROOT / rel_root
            if not src.exists():
                continue
            if src.is_file():
                _add_file_lf(tf, src, rel_root)
                continue
            for item in sorted(src.rglob("*")):
                rel_parts = item.relative_to(ROOT).parts
                if any(part in EXCLUDED_DIR_NAMES for part in rel_parts):
                    continue
                if item.name.endswith((".pyc", ".pyo", ".db", ".pem", ".key", ".ppk")):
                    continue
                if item.name == ".env" or (
                    item.name.startswith(".env.") and item.name != ".env.example"
                ):
                    continue
                if item.is_file():
                    _add_file_lf(tf, item, item.relative_to(ROOT).as_posix())
    return verify_archive_clean(archive_path)


def assert_fe_consistency(output_dir: Path) -> list[str]:
    assets_dir = output_dir / "public" / "assets"
    server_dir = output_dir / "server"
    if not assets_dir.is_dir() or not (server_dir / "index.mjs").is_file():
        raise SystemExit(
            "[fail] miniapp/.output is incomplete (missing public/assets or server/index.mjs)."
        )
    pattern = re.compile(r"/assets/(index-[A-Za-z0-9_.-]+\.js)")
    referenced: set[str] = set()
    for js_file in server_dir.rglob("*"):
        if not js_file.is_file():
            continue
        try:
            content = js_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        referenced.update(pattern.findall(content))
    available = {p.name for p in assets_dir.glob("index-*.js") if p.is_file()}
    if not referenced:
        raise SystemExit("[fail] Asset-hash check failed: no /assets/index-*.js found in .output/server.")
    missing = sorted(referenced - available)
    if missing:
        raise SystemExit(
            f"[fail] Asset-hash MISMATCH! Server references {missing}, available: {sorted(available)}."
        )
    return sorted(referenced)


def build_frontend_tarball(output_dir: Path, archive_path: Path) -> int:
    with tarfile.open(archive_path, "w:gz") as tf:
        for item in sorted(output_dir.rglob("*")):
            if item.is_file():
                arcname = ".output/" + item.relative_to(output_dir).as_posix()
                tf.add(item, arcname=arcname)
    return verify_archive_clean(archive_path)


def run_local_checks(dep: Deployer, *, skip_tests: bool) -> None:
    print("\n==> 1. Local verification", flush=True)
    dep.run_local([sys.executable, "-m", "compileall", "-q", "."])
    if not skip_tests and importlib.util.find_spec("pytest") is not None:
        dep.run_local([sys.executable, "-m", "pytest", "-q"])
    elif not skip_tests:
        print("  [info] pytest not installed in current Python; compileall passed.", flush=True)


def deploy_backend(dep: Deployer, work_dir: Path, *, install_deps: bool, sync_env: bool) -> None:
    cfg = dep.cfg
    be_dir = cfg["BE_DIR"]
    service_be = cfg["SERVICE_BE"]
    app_user = cfg["APP_USER"]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = work_dir / f"teopard-be-{stamp}.tgz"
    remote_archive = f"/tmp/teopard-be-{stamp}.tgz"

    print(f"\n==> 2. Backend deploy -> {dep.target}:{be_dir}", flush=True)
    if dep.dry_run:
        print(f"+ pack backend archive -> {archive.name}", flush=True)
    else:
        count = build_backend_tarball(archive)
        print(f"  ok backend archive verified secret-free ({count} files)", flush=True)

    dep.scp_put(archive, remote_archive)

    pip_step = (
        f"'{be_dir}/.venv/bin/pip' install --disable-pip-version-check -r '{be_dir}/requirements.txt'"
        if (install_deps or cfg["INSTALL_BE_DEPS"] == "1")
        else "true"
    )

    dep.ssh_script(
        f"""
set -euo pipefail
# 1) Pre-deploy DB backup + active plan snapshot (if /data/bot.db exists)
if [ -s /data/bot.db ] && [ -x '{be_dir}/.venv/bin/python' ]; then
  mkdir -p -m 700 /root/teopard_db_backups
  '{be_dir}/.venv/bin/python' -c 'import sqlite3, time
s = sqlite3.connect("file:/data/bot.db?mode=ro", uri=True)
d = sqlite3.connect("/root/teopard_db_backups/predeploy-" + time.strftime("%Y%m%d-%H%M%S") + ".db")
s.backup(d); d.close(); s.close()'
  chmod 600 /root/teopard_db_backups/predeploy-*.db
  SNAP="/root/teopard_db_backups/agent_state-{stamp}.json"
  '{be_dir}/.venv/bin/python' -c 'import sqlite3, json
c = sqlite3.connect("/data/bot.db")
try:
    cur = c.execute("SELECT id FROM auto_scan_signals WHERE intent_status IS NULL OR intent_status NOT IN (?,?,?,?,?)", ("closed","canceled","expired","failed","manual_canceled"))
    ids = [r[0] for r in cur.fetchall()]
except Exception:
    ids = []
print(json.dumps({{"ids": ids}}))' > "$SNAP"
  chmod 600 "$SNAP"
fi

# 2) Extract backend source
install -d -m 750 '{be_dir}'
tar -xzf '{remote_archive}' -C '{be_dir}'
rm -f '{remote_archive}'

# 3) Update systemd unit if shipped in repo
if [ -f '{be_dir}/systemd/{service_be}.service' ]; then
  install -o root -g root -m 644 '{be_dir}/systemd/{service_be}.service' '/etc/systemd/system/{service_be}.service'
  systemctl daemon-reload
fi

# 4) Ownership & permissions
if id -u '{app_user}' >/dev/null 2>&1; then
  find '{be_dir}' -path '{be_dir}/.venv' -prune -o -type d -exec chown '{app_user}:{app_user}' {{}} + -exec chmod 750 {{}} +
  find '{be_dir}' -path '{be_dir}/.venv' -prune -o -type f -exec chown '{app_user}:{app_user}' {{}} + -exec chmod 640 {{}} +
  if [ -f '{be_dir}/.env' ]; then chown '{app_user}:{app_user}' '{be_dir}/.env'; chmod 600 '{be_dir}/.env'; fi
fi

{pip_step}

# 5) Run state migration if present & DB exists
if [ -s /data/bot.db ] && [ -f '{be_dir}/ops/migrate_agent_state.py' ] && [ -x '{be_dir}/.venv/bin/python' ]; then
  '{be_dir}/.venv/bin/python' '{be_dir}/ops/migrate_agent_state.py' /data/bot.db
fi

# 6) Restart backend service & verify active plans survived
systemctl restart '{service_be}'
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if systemctl is-active --quiet '{service_be}'; then break; fi
  sleep 1
done
systemctl is-active --quiet '{service_be}'
echo "[be] {service_be} active, NRestarts=$(systemctl show -p NRestarts --value '{service_be}')"

if [ -f "/root/teopard_db_backups/agent_state-{stamp}.json" ] && [ -x '{be_dir}/.venv/bin/python' ]; then
  '{be_dir}/.venv/bin/python' -c 'import sqlite3, json, sys
ids = json.load(open(sys.argv[1])).get("ids", [])
c = sqlite3.connect("/data/bot.db")
missing = [i for i in ids if c.execute("SELECT 1 FROM auto_scan_signals WHERE id=?", (i,)).fetchone() is None]
if missing:
    print("Missing active signal rows after restart:", missing, file=sys.stderr)
    sys.exit(1)
print(f"[be] verified {{len(ids)}} active signal row(s) intact")' "/root/teopard_db_backups/agent_state-{stamp}.json"
fi
"""
    )

    if sync_env:
        env_file = ROOT / ".env"
        if not env_file.is_file():
            raise SystemExit("[fail] --sync-env passed, but local .env does not exist.")
        print("==> Syncing local .env to VPS (--sync-env)", flush=True)
        dep.scp_put(env_file, "/tmp/teopard_bot.env.new")
        dep.ssh_script(
            f"""
set -euo pipefail
chmod 600 /tmp/teopard_bot.env.new
sed -e '/^[[:space:]]*DATA_ENCRYPTION_KEY[[:space:]]*=/d' \\
    -e '/^[[:space:]]*KEY_API[[:space:]]*=/d' \\
    -e '/^[[:space:]]*SECRET_API[[:space:]]*=/d' \\
    /tmp/teopard_bot.env.new > /tmp/teopard_bot.env.safe
install -o '{app_user}' -g '{app_user}' -m 600 /tmp/teopard_bot.env.safe '{be_dir}/.env'
rm -f /tmp/teopard_bot.env.new /tmp/teopard_bot.env.safe
systemctl restart '{service_be}'
systemctl is-active --quiet '{service_be}'
"""
        )


def deploy_frontend(dep: Deployer, work_dir: Path) -> None:
    cfg = dep.cfg
    fe_dir = cfg["FE_DIR"]
    fe_port = cfg["FE_PORT"]
    service_fe = cfg["SERVICE_FE"]
    app_user = cfg["APP_USER"]
    miniapp_dir = ROOT / "miniapp"
    if not miniapp_dir.is_dir():
        raise SystemExit(f"[fail] miniapp/ directory not found under {ROOT}")

    bun_bin = shutil.which("bun.exe") or shutil.which("bun")
    npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
    if not bun_bin and not npm_bin and not dep.dry_run:
        raise SystemExit(
            "[fail] Neither `bun` nor `npm` found on PATH. Install Bun or Node.js to build miniapp/ locally."
        )

    print(f"\n==> 3. Frontend local build (miniapp/) & deploy -> {dep.target}:{fe_dir}", flush=True)
    output_dir = miniapp_dir / ".output"
    if not dep.dry_run and output_dir.exists():
        shutil.rmtree(output_dir)

    if bun_bin:
        dep.run_local([bun_bin, "install"], cwd=miniapp_dir)
        dep.run_local([bun_bin, "run", "build"], cwd=miniapp_dir)
    else:
        npm_cmd = npm_bin or "npm"
        dep.run_local([npm_cmd, "install", "--legacy-peer-deps"], cwd=miniapp_dir)
        dep.run_local([npm_cmd, "run", "build"], cwd=miniapp_dir)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = work_dir / f"teopard-fe-{stamp}.tgz"
    remote_archive = f"/tmp/teopard-fe-{stamp}.tgz"

    if dep.dry_run:
        print(f"+ assert_fe_consistency & pack miniapp/.output -> {archive.name}", flush=True)
    else:
        refs = assert_fe_consistency(output_dir)
        count = build_frontend_tarball(output_dir, archive)
        print(f"  ok FE asset hash verified ({', '.join(refs)}), packed {count} files", flush=True)

    dep.scp_put(archive, remote_archive)

    dep.ssh_script(
        f"""
set -euo pipefail
install -d -m 750 '{fe_dir}'
rm -rf '{fe_dir}/.output.prev'
if [ -d '{fe_dir}/.output' ]; then mv '{fe_dir}/.output' '{fe_dir}/.output.prev'; fi
rm -rf '{fe_dir}/.output'
tar -xzf '{remote_archive}' -C '{fe_dir}'
rm -f '{remote_archive}'
if id -u '{app_user}' >/dev/null 2>&1; then
  chown -R '{app_user}:{app_user}' '{fe_dir}/.output'
fi
systemctl restart '{service_fe}'
code=''
for _ in 1 2 3 4 5 6 7 8 9 10; do
  code=$(curl -sS -o /dev/null -w '%{{http_code}}' "http://127.0.0.1:{fe_port}/" 2>/dev/null || true)
  if [ "$code" = '200' ]; then break; fi
  sleep 1
done
echo "[fe] http://127.0.0.1:{fe_port}/ -> $code"
if [ "$code" != '200' ]; then
  journalctl -u '{service_fe}' -n 30 --no-pager || true
  exit 1
fi
asset=$(curl -sS "http://127.0.0.1:{fe_port}/" 2>/dev/null | grep -oE '/assets/index-[A-Za-z0-9_.-]+\\.js' | head -n 1 || true)
if [ -n "$asset" ]; then
  acode=$(curl -sS -o /dev/null -w '%{{http_code}}' "http://127.0.0.1:{fe_port}$asset" 2>/dev/null || true)
  echo "[fe] $asset -> $acode"
  if [ "$acode" != '200' ]; then
    echo "[fe] asset-hash MISMATCH on server for $asset" >&2
    exit 1
  fi
fi
"""
    )


def http_status_and_body(url: str) -> tuple[str, str]:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": "teopard-deploy-check/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            body = resp.read(65536).decode("utf-8", errors="ignore")
            return str(resp.status), body
    except urllib.error.HTTPError as exc:
        return str(exc.code), ""
    except Exception:
        return "000", ""


def resolve_remote_domain(dep: Deployer) -> str:
    if dep.cfg["DOMAIN"]:
        return dep.cfg["DOMAIN"]
    if dep.dry_run:
        return f"{dep.cfg['VPS_HOST'].replace('.', '-')}.nip.io"
    out = dep.ssh_script(
        f"""
if [ -f '{dep.cfg["BE_DIR"]}/.env' ]; then
  awk -F= '$1 ~ /^[[:space:]]*MINI_APP_URL[[:space:]]*$/ {{sub(/^[^=]*=/,""); gsub(/^"|"$|^'"'"'|'"'"'$/,""); print; exit}}' '{dep.cfg["BE_DIR"]}/.env'
fi
""",
        capture=True,
    ).strip()
    return domain_from_url(out)


def run_smoke_checks(dep: Deployer) -> None:
    cfg = dep.cfg
    service_be = cfg["SERVICE_BE"]
    service_fe = cfg["SERVICE_FE"]
    domain = resolve_remote_domain(dep)
    print("\n==> 4. Smoke checks", flush=True)

    if dep.dry_run:
        base = f"https://{domain or '<DOMAIN>'}"
        print(f"+ check {base}/ -> 200", flush=True)
        print(f"+ check {base}/spot -> 200", flush=True)
        print(f"+ check {base}/api/market?market=futures -> 401", flush=True)
        print(f"+ check {base}/.env -> 403", flush=True)
        print(f"+ check systemctl is-active {service_be} {service_fe} nginx", flush=True)
        return

    rows: list[tuple[str, str, str, str]] = []
    if domain:
        base = f"https://{domain}"
        home_code, home_html = http_status_and_body(f"{base}/")
        spot_code, _ = http_status_and_body(f"{base}/spot")
        api_code, _ = http_status_and_body(f"{base}/api/market?market=futures")
        env_code, _ = http_status_and_body(f"{base}/.env")
        rows.extend([
            ("home", f"GET {base}/", "200", home_code),
            ("spot", f"GET {base}/spot", "200", spot_code),
            ("api", f"GET {base}/api/market?market=futures", "401", api_code),
            ("secrets", f"GET {base}/.env", "403", env_code),
        ])
        m = re.search(r"(/assets/index-[A-Za-z0-9_.-]+\.js)", home_html)
        if m:
            asset_path = m.group(1)
            asset_code, _ = http_status_and_body(f"{base}{asset_path}")
            rows.append(("asset", f"GET {base}{asset_path}", "200", asset_code))
        else:
            rows.append(("asset", f"GET {base}/ (entry bundle)", "present", "missing"))
    else:
        # Fallback to loopback checks directly on the VPS when no public domain is configured.
        probe = dep.ssh_script(
            f"""
c_home=$(curl -sS -o /dev/null -w '%{{http_code}}' "http://127.0.0.1:{cfg['FE_PORT']}/" || echo 000)
c_spot=$(curl -sS -o /dev/null -w '%{{http_code}}' "http://127.0.0.1:{cfg['FE_PORT']}/spot" || echo 000)
c_api=$(curl -sS -o /dev/null -w '%{{http_code}}' "http://127.0.0.1:{cfg['BE_PORT']}/api/market?market=futures" || echo 000)
printf '%s|%s|%s\\n' "$c_home" "$c_spot" "$c_api"
""",
            capture=True,
        ).strip()
        parts = (probe.split("|") + ["000", "000", "000"])[:3]
        rows.extend([
            ("home(local)", f"127.0.0.1:{cfg['FE_PORT']}/", "200", parts[0]),
            ("spot(local)", f"127.0.0.1:{cfg['FE_PORT']}/spot", "200", parts[1]),
            ("api(local)", f"127.0.0.1:{cfg['BE_PORT']}/api/market", "401", parts[2]),
        ])

    svc_out = dep.ssh_script(
        f"systemctl is-active '{service_be}' '{service_fe}' nginx 2>/dev/null || true",
        capture=True,
    )
    svc_lines = [line.strip() for line in svc_out.splitlines()]
    while len(svc_lines) < 3:
        svc_lines.append("unknown")
    rows.extend([
        (f"svc:{service_be}", f"systemctl is-active {service_be}", "active", svc_lines[0] or "unknown"),
        (f"svc:{service_fe}", f"systemctl is-active {service_fe}", "active", svc_lines[1] or "unknown"),
        ("svc:nginx", "systemctl is-active nginx", "active", svc_lines[2] or "unknown"),
    ])

    print(f"\n{'CHECK':<16} {'TARGET':<56} {'EXPECT':<8} {'GOT':<8} RESULT")
    print("-" * 98)
    fails = 0
    for name, target, expect, got in rows:
        ok = expect == got
        if not ok:
            fails += 1
        print(f"{name:<16} {target[:56]:<56} {expect:<8} {got:<8} {'PASS' if ok else 'FAIL'}")
    print()
    if fails:
        raise SystemExit(f"[fail] {fails} smoke check(s) FAILED.")
    print("  ok all smoke checks PASSED.", flush=True)


def commit_and_push(dep: Deployer) -> None:
    print("\n==> 5. Git commit & push (--push)", flush=True)
    status = dep.run_local(["git", "status", "--porcelain"], capture=True)
    if not status.strip() and not dep.dry_run:
        print("  [info] Working tree clean; nothing to commit.", flush=True)
    else:
        dep.run_local(["git", "add", "-A"])
        staged = dep.run_local(["git", "diff", "--cached", "--name-only"], capture=True)
        for line in staged.splitlines():
            item = line.strip()
            if item == ".env" or item.endswith("/.env"):
                raise SystemExit("[fail] Refusing to commit .env!")
        msg = f"deploy: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %z')}"
        dep.run_local(["git", "commit", "-m", msg])
    branch = dep.run_local(["git", "branch", "--show-current"], capture=True).strip() or "main"
    dep.run_local(["git", "push", "origin", branch])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Deploy Teopard Backend + Mini App Frontend + Smoke Checks to VPS."
    )
    parser.add_argument(
        "verb",
        nargs="?",
        default="all",
        choices=("all", "be", "fe", "check"),
        help="Deployment target (default: all = be + fe + check).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    parser.add_argument("--skip-tests", action="store_true", help="Skip local pytest run.")
    parser.add_argument("--install-deps", action="store_true", help="Run pip install -r requirements.txt on VPS.")
    parser.add_argument("--sync-env", action="store_true", help="Also upload sanitized local .env to VPS.")
    parser.add_argument("--push", action="store_true", help="Commit & push current branch to GitHub after deploy.")
    args = parser.parse_args()

    cfg = load_config()
    if not cfg["VPS_HOST"]:
        raise SystemExit("[fail] VPS_HOST is empty. Set it in .deploy.env or environment.")

    dep = Deployer(cfg, dry_run=args.dry_run)
    print(
        f"=== Teopard Full Deploy [{args.verb.upper()}] -> {dep.target}"
        + (" (DRY RUN)" if args.dry_run else "")
        + " ===",
        flush=True,
    )

    with tempfile.TemporaryDirectory(prefix="teopard-deploy-") as tmp:
        work_dir = Path(tmp)
        if args.verb in ("all", "be"):
            run_local_checks(dep, skip_tests=args.skip_tests)
            deploy_backend(
                dep,
                work_dir,
                install_deps=args.install_deps,
                sync_env=args.sync_env,
            )
        if args.verb in ("all", "fe"):
            deploy_frontend(dep, work_dir)
        if args.verb in ("all", "check"):
            run_smoke_checks(dep)
        if args.push:
            commit_and_push(dep)


if __name__ == "__main__":
    main()
