"""Change the planner model / OpenRouter provider list on the VPS.

Usage (from the repo root):
    set_model.bat
    set_model.bat "deepseek/deepseek-v4.1-flash-1017" "deepinfra,wafer,streamlake,relace"
    python scripts/set_model.py --dry-run
    python scripts/set_model.py --from-env

Only PLANNER_MODEL and PLANNER_SUPPLIER are read from the local .env (or from the command
line) and written to /opt/teopard_bot/.env on the VPS; every other variable on the VPS is
left untouched. Then teopard-bot is restarted and its status is printed.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SSH_KEY = Path(r"C:\Users\admin\.ssh\teopard_do")
DEFAULT_VPS_HOST = "174.138.24.111"
DEFAULT_VPS_USER = "root"
DEFAULT_PORT = "22"
DEFAULT_BE_DIR = "/opt/teopard_bot"
DEFAULT_SERVICE = "teopard-bot"


def load_deploy_config() -> dict[str, str]:
    """Read optional .deploy.env (KEY=value) without overriding real env vars."""
    cfg = dict(os.environ)
    path = ROOT / ".deploy.env"
    if path.exists():
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in cfg:
                cfg[key] = value
    return cfg


def read_local_env() -> dict[str, str]:
    """Return PLANNER_MODEL / PLANNER_SUPPLIER from the local .env (if present)."""
    values: dict[str, str] = {}
    path = ROOT / ".env"
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key in {"PLANNER_MODEL", "PLANNER_SUPPLIER"}:
            values[key] = value.strip().strip('"').strip("'")
    return values


def run(command: list[str], *, capture: bool = False) -> str:
    print("+", " ".join(command))
    result = subprocess.run(command, text=True, capture_output=capture)
    if result.returncode != 0:
        if capture:
            if result.stdout:
                print(result.stdout)
            if result.stderr:
                print(result.stderr, file=sys.stderr)
        raise SystemExit(result.returncode)
    return result.stdout if capture else ""


def build_remote_updater(model: str, supplier: str, be_dir: str) -> str:
    payload = base64.b64encode(
        json.dumps({"model": model, "supplier": supplier, "env_path": f"{be_dir}/.env"}).encode("utf-8")
    ).decode("ascii")
    remote_py = f"""
import base64, datetime, json, os, pathlib, pwd, grp, shutil
cfg = json.loads(base64.b64decode("{payload}").decode("utf-8"))
path = pathlib.Path(cfg["env_path"])
if path.exists():
    backup = path.with_name(".env.bak." + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(path, backup)
    os.chmod(backup, 0o600)
    text = path.read_text(encoding="utf-8")
else:
    text = ""
lines = text.splitlines()

def upsert(lines, key, value):
    rendered = key + '="' + value.replace('"', "") + '"'
    out, found = [], False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(key + "=") or stripped.startswith("export " + key + "="):
            if not found:
                out.append(rendered)
                found = True
            continue
        out.append(line)
    if not found:
        out.append(rendered)
    return out

lines = upsert(lines, "PLANNER_MODEL", cfg["model"])
lines = upsert(lines, "PLANNER_SUPPLIER", cfg["supplier"])
tmp = path.with_name(".env.tmp")
tmp.write_text("\\n".join(lines) + "\\n", encoding="utf-8")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
try:
    os.chown(path, pwd.getpwnam("teopard").pw_uid, grp.getgrnam("teopard").gr_gid)
except Exception:
    pass
print("PLANNER_MODEL=" + cfg["model"])
print("PLANNER_SUPPLIER=" + cfg["supplier"])
"""
    encoded = base64.b64encode(remote_py.encode("utf-8")).decode("ascii")
    return (
        f"{be_dir}/.venv/bin/python -c "
        f"'import base64;exec(base64.b64decode(\"{encoded}\"))'"
    )


def main() -> None:
    args = [arg for arg in sys.argv[1:] if arg.strip()]
    dry_run = "--dry-run" in args
    from_env = "--from-env" in args
    args = [arg for arg in args if arg not in {"--dry-run", "--from-env"}]

    local = read_local_env()
    default_model = local.get("PLANNER_MODEL", "")
    default_supplier = local.get("PLANNER_SUPPLIER", "")

    if args:
        model = args[0].strip()
        supplier = args[1].strip() if len(args) > 1 else default_supplier
    else:
        model, supplier = default_model, default_supplier
        if not from_env and sys.stdin.isatty():
            entered = input(f"Model [{model or 'deepseek/deepseek-v4.1-flash-1017'}]: ").strip()
            model = entered or (model or "deepseek/deepseek-v4.1-flash-1017")
            entered = input(
                f"Nhà cung cấp (cách nhau dấu phẩy, '-' để trống = OpenRouter tự chọn) [{supplier}]: "
            ).strip()
            if entered == "-":
                supplier = ""
            elif entered:
                supplier = entered

    model = model.strip()
    supplier = supplier.strip()
    if not model:
        raise SystemExit("Thiếu PLANNER_MODEL (ví dụ: deepseek/deepseek-v4.1-flash-1017).")

    cfg = load_deploy_config()
    host = cfg.get("VPS_HOST", DEFAULT_VPS_HOST)
    user = cfg.get("VPS_USER", DEFAULT_VPS_USER)
    ssh_key = Path(cfg.get("SSH_KEY", str(DEFAULT_SSH_KEY)))
    port = str(cfg.get("SSH_PORT", DEFAULT_PORT))
    be_dir = cfg.get("BE_DIR", DEFAULT_BE_DIR)
    service = cfg.get("SERVICE_BE", DEFAULT_SERVICE)
    target = f"{user}@{host}"

    print(f"VPS: {target}")
    print(f"PLANNER_MODEL={model}")
    print(f"PLANNER_SUPPLIER={supplier}")
    if dry_run:
        print("(dry-run: không ghi gì lên VPS)")
        return
    if not ssh_key.exists():
        raise SystemExit(f"Không tìm thấy SSH key: {ssh_key}")

    ssh_base = ["ssh", "-i", str(ssh_key), "-p", port, "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=accept-new", target]
    run(ssh_base + [build_remote_updater(model, supplier, be_dir)])
    run(ssh_base + [
        f"systemctl restart {service}; "
        f"for i in 1 2 3 4 5 6 7 8 9 10; do sleep 1; "
        f"systemctl is-active --quiet {service} && break; done; "
        f"systemctl is-active {service}; "
        f"grep -E '^PLANNER_(MODEL|SUPPLIER)=' {be_dir}/.env"
    ])
    print("Đã đổi model/provider và restart bot xong.")


if __name__ == "__main__":
    main()
