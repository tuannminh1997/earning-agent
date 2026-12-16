#!/usr/bin/env bash
# =============================================================================
# Teopard — one-shot VPS bootstrap (Ubuntu 22.04 / 24.04)
#
# RUNS ON THE VPS, AS ROOT. You normally never call it directly:
# scripts/provision.sh (dev machine) uploads it, uploads this commit's tracked
# tree, and runs it over ssh. Manual use on the box:
#
#     sudo bash bootstrap_vps.sh --domain <domain> --env-file /root/seed.env
#     sudo bash bootstrap_vps.sh --dry-run          # print the plan, change nothing
#
# WHAT IT DOES (idempotent — a re-run without --force is a no-op)
#    1  preconditions: root/sudo, Ubuntu 22.04/24.04, internet, domain
#    2  apt packages, swap file when RAM < 2 GB, ufw 22/80/443
#    3  service user `teopard`, /opt dirs, /data, /etc/teopard_bot
#    4  code at /opt/teopard_bot (uploaded tarball, else git clone)
#    5  python3.12 venv at /opt/teopard_bot/.venv + pip -r requirements.txt
#    6  Fernet key -> /etc/teopard_bot/data_encryption_key (640 root:teopard)
#    7  .env from the repo's .env.example, secrets filled (600 teopard)
#    8  systemd units installed, daemon-reload, enabled, started
#    9  nginx site from ops/teopard-miniapp.nginx + certbot TLS
#   10  frontend: only with --build-on-vps, otherwise the deploy.sh fe command
#   11  /etc/teopard/provision.json stamp (the idempotency marker)
#
# SECRETS — read this before adding an option
#   * Values are never echoed, never logged, never put in argv. They come from
#     --env-file, from the environment (--secrets-from-env) or from a hidden
#     prompt, and go straight into /opt/teopard_bot/.env (mode 600).
#   * Output prints NAMES only (`BOT_TOKEN   set`), never a value.
#   * The Fernet key is generated on the box and written straight to its file;
#     it is never printed and never regenerated once it exists (rotating it
#     makes every stored user API key permanently undecryptable).
#   * BINANCE USER API KEYS ARE NOT IN .env. Users type them into the Mini App
#     and they are stored Fernet-encrypted in bot.db. Nothing here asks for them.
#
# CONFIG / PATHS (fixed, they match ops/*.nginx and systemd/*.service)
#   /opt/teopard_bot  /opt/teopard-bot-ui  /data/bot.db
#   /etc/teopard_bot/data_encryption_key  /etc/teopard/provision.json
#   127.0.0.1:8787 bot+API, 127.0.0.1:3000 UI
# =============================================================================
if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi
set -euo pipefail

SCRIPT_NAME=${0##*/}
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"

ORIG_ARGS=("$@")

# ──────────────────────────────── defaults ───────────────────────────────────
DOMAIN=''
REPO_URL='https://github.com/tuannminh1997/earning-agent'
BRANCH='main'
ENV_FILE=''
SECRETS_FROM_ENV=0
EMAIL=''
PROVIDER='panel-vps'
COMMIT=''
REPO_TARBALL=''
KEEP_ENV=0
FORCE=0
BUILD_ON_VPS=0
DRY_RUN=0

APP_USER='teopard'
BE_DIR='/opt/teopard_bot'
FE_DIR='/opt/teopard-bot-ui'
DATA_DIR='/data'
DB_FILE="$DATA_DIR/bot.db"
KEY_DIR='/etc/teopard_bot'
KEY_FILE="$KEY_DIR/data_encryption_key"
STAMP_DIR='/etc/teopard'
STAMP="$STAMP_DIR/provision.json"
BOT_PORT='8787'
FE_PORT='3000'

PY312=''
VENV_PY="$BE_DIR/.venv/bin/python"
BUN_BIN=''
PUBLIC_IP=''
os_id=''
os_version=''
os_pretty=''
BOT_TOKEN_V=''
OPENROUTER_API_KEY_V=''
ADMIN_USER_IDS_V=''
BOOT_WARN=0

# ──────────────────────────────── usage ──────────────────────────────────────
usage() {
  cat <<'USAGE'
Usage: sudo bash bootstrap_vps.sh [options]

Runs ON the VPS (Ubuntu 22.04 / 24.04) and installs everything Teopard needs.
Normally invoked by scripts/provision.sh from the dev machine.

Options
  --domain <name>        Public HTTPS host. Default: <public-ip-with-dashes>.nip.io
                         (nip.io needs no DNS setup and still gets a valid cert).
  --email <addr>         Let's Encrypt account email. Default: admin@<domain>.
  --repo <git-url>       Repo to clone when no --repo-tarball is supplied.
  --branch <name>        Branch for the clone. Default: master.
  --repo-tarball <file>  Local tarball of the tracked tree (what provision.sh
                         uploads). Preferred over the clone: exact commit, no
                         git credentials needed on the box.
  --commit <sha>         Commit to record in the stamp (informational).
  --provider <name>      Free-form provider label for the stamp. Default: panel-vps.
  --env-file <file>      Seed the secrets from this KEY=value file
                         (BOT_TOKEN, OPENROUTER_API_KEY, ADMIN_USER_IDS).
  --secrets-from-env     Take the same three from the environment instead.
  --keep-env             Never rewrite an existing /opt/teopard_bot/.env.
  --force                Re-install units/nginx/.env even if already provisioned.
                         Never touches bot.db or the encryption key.
  --build-on-vps         Also build the Mini App ON the VPS (needs >= 2 GB + swap;
                         the normal path is `./scripts/deploy.sh fe` from the dev
                         machine).
  --dry-run              Print every command of the plan and change nothing.
  -h, --help             This text.

Without --env-file / --secrets-from-env and with a TTY, the three secrets are
prompted for with hidden input. Values are never printed — only their names.
USAGE
}

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --domain)          DOMAIN=${2:-}; shift 2 ;;
      --email)           EMAIL=${2:-}; shift 2 ;;
      --repo)            REPO_URL=${2:-}; shift 2 ;;
      --branch)          BRANCH=${2:-}; shift 2 ;;
      --repo-tarball)    REPO_TARBALL=${2:-}; shift 2 ;;
      --commit)          COMMIT=${2:-}; shift 2 ;;
      --provider)        PROVIDER=${2:-}; shift 2 ;;
      --env-file)        ENV_FILE=${2:-}; shift 2 ;;
      --secrets-from-env) SECRETS_FROM_ENV=1; shift ;;
      --keep-env)        KEEP_ENV=1; shift ;;
      --force)           FORCE=1; shift ;;
      --build-on-vps)    BUILD_ON_VPS=1; shift ;;
      --dry-run)         DRY_RUN=1; shift ;;
      -h|--help)         usage; exit 0 ;;
      *) usage >&2; die "unknown argument: $1" ;;
    esac
  done
}

# ───────────────────────────── host detection ────────────────────────────────
detect_os() {
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    os_id=$(. /etc/os-release && printf '%s' "${ID:-}")
    os_version=$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")
    os_pretty=$(. /etc/os-release && printf '%s' "${PRETTY_NAME:-}")
  fi
}

mem_total_mb() {
  awk '/^MemTotal:/ { printf "%d", $2 / 1024 }' /proc/meminfo 2>/dev/null || printf '0'
}

detect_public_ip() {
  local url ip=''
  for url in https://api.ipify.org https://ipv4.icanhazip.com https://ifconfig.me/ip; do
    ip=$(curl -fsS --max-time 8 "$url" 2>/dev/null | tr -d '[:space:]') || ip=''
    if is_ipv4 "$ip"; then
      printf '%s' "$ip"
      return 0
    fi
  done
  return 1
}

# ─────────────────────────── 1. preconditions ────────────────────────────────
phase_preconditions() {
  step "1/11 preconditions (root, OS, network, domain)"

  local mem
  mem=$(mem_total_mb)
  if [ "$DRY_RUN" -eq 1 ]; then
    note "(dry run: the root / OS / network checks below are printed, not run)"
    print_cmd id -u
    print_cmd bash -c '. /etc/os-release && echo "$PRETTY_NAME"'
    print_cmd curl -fsS --max-time 10 -o /dev/null https://github.com
  else
    # Root: this script installs packages, units and keys. Re-exec under sudo
    # once if the caller is not root, so `bash bootstrap_vps.sh` just works.
    if [ "$(id -u)" -ne 0 ]; then
      log "not root — re-executing under sudo"
      exec sudo -E -- bash "${BASH_SOURCE[0]}" "${ORIG_ARGS[@]}"
    fi
    ok "running as root"

    detect_os
    if [ "${os_id:-}" != 'ubuntu' ]; then
      die "this script targets Ubuntu 22.04/24.04, found '${os_pretty:-unknown}'. Provision by hand: specifications/AD/vps_setup.md"
    fi
    case "${os_version:-}" in
      22.04|24.04) ok "Ubuntu ${os_version} (${os_pretty})" ;;
      *) warn "tested on Ubuntu 22.04/24.04, this is ${os_version:-unknown} — continuing, expect surprises" ;;
    esac

    if ! curl -fsS --max-time 10 -o /dev/null https://github.com 2>/dev/null; then
      die "no outbound HTTPS (https://github.com unreachable) — check the network / provider firewall and re-run"
    fi
    ok "internet reachable"
  fi

  detect_os
  if [ -z "${os_version:-}" ]; then
    os_version='<os-version>'
    os_pretty='<os>'
  fi

  # Public IP → default domain. nip.io maps <ip-with-dashes>.nip.io to <ip>, so
  # the box gets a real hostname (and a real cert) with zero DNS work.
  if [ -z "$PUBLIC_IP" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      PUBLIC_IP='<public-ip>'
      note "(dry run: the public IP is detected on the box, not here)"
    else
      PUBLIC_IP=$(detect_public_ip 2>/dev/null) || PUBLIC_IP=''
      [ -n "$PUBLIC_IP" ] \
        || die "could not detect the public IPv4 (api.ipify.org / icanhazip / ifconfig.me all failed) — pass --domain explicitly"
    fi
  fi

  if [ -z "$DOMAIN" ]; then
    DOMAIN="$(ip_to_nip_label "$PUBLIC_IP").nip.io"
    log "no --domain given → default ${DOMAIN} (nip.io: no DNS setup, valid Let's Encrypt cert)"
  fi
  if ! is_domain_name "$DOMAIN"; then
    if [ "$DRY_RUN" -eq 1 ]; then
      note "(dry run: '$DOMAIN' is a placeholder — pass --domain to see the real one)"
    else
      die "--domain '$DOMAIN' does not look like a hostname (no scheme, no port, e.g. teopard.example.com)"
    fi
  fi

  if [ -z "$EMAIL" ]; then
    # Safe placeholder, chosen deliberately: Let's Encrypt does not verify the
    # address, it only uses it for expiry notices. admin@<domain> is a valid
    # mailbox syntax for every hostname this script can produce (nip.io too).
    EMAIL="admin@$DOMAIN"
    log "no --email given → using placeholder ${EMAIL} (set --email <addr> for expiry notices)"
  fi

  log "  domain    : $DOMAIN"
  log "  public IP : $PUBLIC_IP"
  log "  provider  : $PROVIDER"
}

# ─────────────────────── 2. packages, swap, firewall ─────────────────────────
phase_system() {
  step "2/11 packages, swap, firewall"

  run env DEBIAN_FRONTEND=noninteractive apt-get update
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y \
    ca-certificates curl git rsync sqlite3 unzip build-essential ufw \
    nginx certbot python3-certbot-nginx software-properties-common

  ensure_python312
  ensure_swap
  ensure_firewall
  ensure_bun
}

ensure_python312() {
  if command -v python3.12 >/dev/null 2>&1; then
    ok "python3.12 present ($(python3.12 -V 2>&1))"
    PY312=$(command -v python3.12)
    return 0
  fi
  case "${os_version:-}" in
    22.04)
      # 22.04 ships python3.10; the app targets 3.12 (requirements.txt, bot.py).
      log "Ubuntu 22.04: python3.12 comes from the deadsnakes PPA"
      run add-apt-repository -y ppa:deadsnakes/ppa
      run env DEBIAN_FRONTEND=noninteractive apt-get update
      run env DEBIAN_FRONTEND=noninteractive apt-get install -y \
        python3.12 python3.12-venv python3.12-dev python3-pip
      ;;
    *)
      log "Ubuntu ${os_version:-?}: python3.12 is in the archive"
      run env DEBIAN_FRONTEND=noninteractive apt-get install -y \
        python3.12 python3.12-venv python3.12-dev python3-pip
      ;;
  esac
  if [ "$DRY_RUN" -eq 0 ] && ! command -v python3.12 >/dev/null 2>&1; then
    die "python3.12 is still missing after the install — add the deadsnakes PPA by hand (specifications/AD/vps_setup.md §5) and re-run"
  fi
  PY312=$(command -v python3.12 || printf '/usr/bin/python3.12')
  [ "$DRY_RUN" -eq 1 ] || ok "python3.12 installed at $PY312"
}

ensure_swap() {
  local mem_mb active
  mem_mb=$(mem_total_mb)
  active=$(swapon --show=NAME --noheadings 2>/dev/null | tr -d '[:space:]' || true)
  if [ -n "$active" ]; then
    ok "swap already active ($(swapon --show=NAME,SIZE --noheadings 2>/dev/null | tr '\n' ' '))"
    return 0
  fi
  if [ "${mem_mb:-0}" -ge 2048 ]; then
    ok "RAM ${mem_mb} MB >= 2048 MB — swap not required, skipped"
    return 0
  fi
  warn "RAM ${mem_mb:-unknown} MB < 2048 MB — adding a 2 GB swap file (sqlite + autoscan bursts + certbot need the headroom)"
  run fallocate -l 2G /swapfile
  run chmod 600 /swapfile
  run mkswap /swapfile
  run swapon /swapfile
  run_shell "grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab"
  run sysctl -w vm.swappiness=10
  run_shell "grep -q '^vm.swappiness' /etc/sysctl.conf || echo 'vm.swappiness=10' >> /etc/sysctl.conf"
  run free -h
}

ensure_firewall() {
  local ssh_port conn_port
  ssh_port=$(sshd -T 2>/dev/null | awk 'tolower($1) == "port" { print $2; exit }' || true)
  ssh_port=${ssh_port:-22}
  if [ "$ssh_port" != '22' ]; then
    warn "sshd is configured for port ${ssh_port}, not 22 — allowing both"
  fi

  run ufw --force default deny incoming
  run ufw --force default allow outgoing
  run ufw allow 22/tcp
  if [ "$ssh_port" != '22' ]; then
    run ufw allow "$ssh_port/tcp"
  fi
  run ufw allow 80/tcp
  run ufw allow 443/tcp

  if ufw status 2>/dev/null | grep -q 'Status: active'; then
    ok "ufw already active"
    run ufw status verbose
    return 0
  fi

  # Do not enable it blind: enabling while your own session's port is not
  # allowed is how you lose ssh access to a box you cannot reach by console.
  if [ -n "${SSH_CONNECTION:-}" ]; then
    conn_port=${SSH_CONNECTION##* }
    if [ "$conn_port" != '22' ] && [ "$conn_port" != "$ssh_port" ]; then
      warn "ufw NOT enabled: this ssh session is on port ${conn_port}, which the rules above do not allow."
      warn "  add it first (ufw allow ${conn_port}/tcp), then: ufw --force enable"
      return 0
    fi
    ok "ssh session port ${conn_port} is allowed — safe to enable ufw"
  else
    note "(not an ssh session — enabling ufw directly)"
  fi
  run ufw --force enable
  run ufw status verbose
}

ensure_bun() {
  local candidate
  candidate=$(command -v bun 2>/dev/null || true)
  if [ -n "$candidate" ]; then
    ok "bun present at $candidate ($("$candidate" --version 2>/dev/null || printf '?'))"
    BUN_BIN=$candidate
    return 0
  fi

  log "installing bun with the official installer (BUN_INSTALL=/usr/local, so systemd can exec it)"
  if [ "$DRY_RUN" -eq 1 ]; then
    print_cmd curl -fsSL -o /tmp/bun-install.sh https://bun.sh/install
    print_cmd env BUN_INSTALL=/usr/local bash /tmp/bun-install.sh
    print_cmd /usr/local/bin/bun --version
    BUN_BIN='/usr/local/bin/bun'
    return 0
  fi

  if curl -fsSL -o /tmp/bun-install.sh https://bun.sh/install; then
    env BUN_INSTALL=/usr/local bash /tmp/bun-install.sh || warn "bun installer exited non-zero"
    rm -f /tmp/bun-install.sh
  else
    warn "could not download the bun installer from bun.sh"
  fi

  if [ -x /usr/local/bin/bun ]; then
    BUN_BIN='/usr/local/bin/bun'
  elif command -v bun >/dev/null 2>&1; then
    BUN_BIN=$(command -v bun)
  else
    warn "no bun binary after the installer — falling back to 'npm i -g bun'"
    if command -v npm >/dev/null 2>&1; then
      npm i -g bun || true
    else
      warn "npm is not installed either (it is only needed for this fallback)"
    fi
    BUN_BIN=$(command -v bun 2>/dev/null || true)
  fi

  [ -n "$BUN_BIN" ] \
    || die "bun install failed — the UI cannot run without it. Install it by hand (specifications/AD/vps_setup.md §6) and re-run."
  ok "bun installed at $BUN_BIN ($("$BUN_BIN" --version 2>/dev/null || printf '?'))"
}

# ───────────────────────── 3. user + directories ─────────────────────────────
phase_layout() {
  step "3/11 service user and directories"

  if id -u "$APP_USER" >/dev/null 2>&1; then
    ok "user $APP_USER already exists"
  else
    # System account: no password (locked), no sudo, not in sshd's AllowUsers.
    # It KEEPS /bin/bash on purpose — systemd does not need a shell, but
    # `sudo -u teopard bash` is how you debug a service account, and a
    # /usr/sbin/nologin shell makes those sessions painful. Password login is
    # still impossible: the account is created locked and sshd has no key for it.
    run useradd --system --user-group --home-dir "$BE_DIR" --shell /bin/bash \
      --comment 'Teopard service account' "$APP_USER"
    ok "created system user $APP_USER (locked, shell /bin/bash for debugging)"
  fi

  run install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$BE_DIR"
  run install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$FE_DIR"
  run install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$DATA_DIR"
  # The key DIRECTORY is 750 root:teopard, not 700: the key file is 640
  # root:teopard and the bot (uid teopard) must traverse this directory to read
  # it. 700 root would make the 640 key unreadable for the service. Neither mode
  # has a world bit, which is what credentials/key_store.py enforces.
  run install -d -o root -g "$APP_USER" -m 750 "$KEY_DIR"
  run install -d -o root -g root -m 755 "$STAMP_DIR"
  run install -d -o root -g root -m 755 /var/www/html
}

# ──────────────────────────── 4. code on the box ─────────────────────────────
assert_tarball_is_clean() {
  local tarball=$1 listing bad
  [ -f "$tarball" ] || die "repo tarball not found: $tarball"
  listing=$(tar -tzf "$tarball")
  [ -n "$listing" ] || die "repo tarball is empty: $tarball"
  bad=$(printf '%s\n' "$listing" | grep -E '(^|/)\.env(\.[^/]*)?$' | grep -vE '\.env\.example$' || true)
  [ -z "$bad" ] || { printf '%s\n' "$bad" >&2; die "refusing to extract: the tarball carries .env-style files (above)"; }
  bad=$(printf '%s\n' "$listing" | grep -E '\.(db|db-wal|db-shm|sqlite3|pem|key)$' || true)
  [ -z "$bad" ] || { printf '%s\n' "$bad" >&2; die "refusing to extract: the tarball carries database or key files (above)"; }
  ok "tarball is secret-free ($(printf '%s\n' "$listing" | wc -l | tr -d ' ') members)"
}

phase_code() {
  step "4/11 code at $BE_DIR"

  if [ -f "$BE_DIR/bot.py" ] && [ "$FORCE" -eq 0 ]; then
    ok "backend tree already present — kept (normal updates: ./scripts/deploy.sh be)"
    return 0
  fi

  if [ -n "$REPO_TARBALL" ]; then
    log "extracting the uploaded tracked tree (exact commit, no git credentials needed)"
    if [ "$DRY_RUN" -eq 1 ]; then
      print_cmd tar -xzf "$REPO_TARBALL" -C "$BE_DIR"
    else
      assert_tarball_is_clean "$REPO_TARBALL"
      tar -xzf "$REPO_TARBALL" -C "$BE_DIR"
    fi
  else
    log "cloning $REPO_URL ($BRANCH) as $APP_USER"
    if [ -n "$(ls -A "$BE_DIR" 2>/dev/null || true)" ] && [ "$FORCE" -eq 1 ]; then
      # --force + a non-empty tree: keep the tree, just update it in place so
      # that .venv and .env (untracked) survive.
      run git -C "$BE_DIR" fetch --depth 1 origin "$BRANCH"
      run git -C "$BE_DIR" reset --hard FETCH_HEAD
    else
      run_as "$APP_USER" git clone --branch "$BRANCH" --depth 1 "$REPO_URL" "$BE_DIR" \
        || die "git clone failed. A private repo needs read access on the box (deploy key),
       or use ./scripts/provision.sh from the dev machine — it ships the tracked tree and
       needs no git credentials here."
    fi
  fi

  run chown -R "$APP_USER:$APP_USER" "$BE_DIR"
  run_shell "find '$BE_DIR' -path '$BE_DIR/.venv' -prune -o -type d -exec chmod 750 {} +"
  run_shell "find '$BE_DIR' -path '$BE_DIR/.venv' -prune -o -type f -exec chmod 640 {} +"
  [ "$DRY_RUN" -eq 1 ] || [ -f "$BE_DIR/bot.py" ] || die "no bot.py under $BE_DIR after the extract — wrong tarball or repo?"
  ok "code in place"
}

# ───────────────────────────── 5. python venv ────────────────────────────────
phase_venv() {
  step "5/11 python virtualenv + requirements"

  if [ -x "$VENV_PY" ]; then
    ok "venv already present ($("$VENV_PY" -V 2>&1))"
  else
    run_as "$APP_USER" "${PY312:-python3.12}" -m venv "$BE_DIR/.venv"
  fi
  run_as "$APP_USER" "$VENV_PY" -m pip install --quiet --upgrade pip
  run_as "$APP_USER" "$VENV_PY" -m pip install --disable-pip-version-check \
    -r "$BE_DIR/requirements.txt"
  if [ "$DRY_RUN" -eq 0 ]; then
    ok "dependencies installed ($("$VENV_PY" -V 2>&1))"
  fi
}

# ─────────────────────────── 6. encryption key ───────────────────────────────
phase_key() {
  step "6/11 Fernet key for the user API keys"

  if [ -f "$KEY_FILE" ]; then
    ok "key already present at $KEY_FILE — kept"
    note "never regenerated: rotating it makes every stored user API key undecryptable"
    # Re-assert the contract instead (idempotent, harmless).
    run chown root:"$APP_USER" "$KEY_FILE"
    run chmod 640 "$KEY_FILE"
    return 0
  fi

  # Generated ON the box, with the venv that already carries `cryptography`,
  # and piped straight into `install`: the value is never printed and never in
  # argv. mode 640 root:teopard = readable by the service, invisible to others.
  local gen_cmd="'$VENV_PY' -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
  if [ "$DRY_RUN" -eq 1 ]; then
    print_cmd bash -c "$gen_cmd | install -o root -g $APP_USER -m 640 /dev/stdin $KEY_FILE"
    print_cmd stat -c '%a %U %G %n' "$KEY_FILE"
    return 0
  fi

  local key
  key=$("$VENV_PY" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')
  [ "${#key}" -eq 44 ] || die "generated key does not look like a Fernet key (expected 44 chars, got ${#key})"
  printf '%s' "$key" | install -o root -g "$APP_USER" -m 640 /dev/stdin "$KEY_FILE"
  unset key

  # The service must be able to read it and nobody else: no world bits at all
  # (key_store.py raises on `mode & 0o007`).
  local mode
  mode=$(stat -c '%a' "$KEY_FILE")
  case "$mode" in
    *[1-7]) die "key file ended up world-accessible (mode $mode) — fix with: chmod 640 $KEY_FILE" ;;
  esac
  ok "key written to $KEY_FILE ($(stat -c '%a %U:%G' "$KEY_FILE"))"
  note "back it up offline now: without it the stored user API keys cannot be decrypted"
}

# ─────────────────────────────── 7. .env ─────────────────────────────────────
collect_secrets() {
  if [ -n "$ENV_FILE" ]; then
    [ -f "$ENV_FILE" ] || die "--env-file not found: $ENV_FILE"
    BOT_TOKEN_V=$(env_get "$ENV_FILE" BOT_TOKEN)
    OPENROUTER_API_KEY_V=$(env_get "$ENV_FILE" OPENROUTER_API_KEY)
    ADMIN_USER_IDS_V=$(env_get "$ENV_FILE" ADMIN_USER_IDS)
    note "secrets source: --env-file $ENV_FILE (values read, never shown)"
  elif [ "$SECRETS_FROM_ENV" -eq 1 ]; then
    BOT_TOKEN_V=${BOT_TOKEN:-}
    OPENROUTER_API_KEY_V=${OPENROUTER_API_KEY:-}
    ADMIN_USER_IDS_V=${ADMIN_USER_IDS:-}
    note "secrets source: environment (--secrets-from-env)"
  elif [ -t 0 ]; then
    note "secrets source: interactive prompt (input is hidden, values are not echoed)"
    prompt_secret BOT_TOKEN_V 'BOT_TOKEN (Telegram, @BotFather)'
    prompt_secret OPENROUTER_API_KEY_V 'OPENROUTER_API_KEY'
    prompt_secret ADMIN_USER_IDS_V 'ADMIN_USER_IDS (comma separated telegram ids)'
  elif [ "$DRY_RUN" -eq 1 ]; then
    note "no secret source given (dry run: that is fine, nothing is written)"
    return 0
  else
    die "no secret source: pass --env-file <file>, or --secrets-from-env with BOT_TOKEN / OPENROUTER_API_KEY / ADMIN_USER_IDS exported, or run on a TTY to be prompted"
  fi

  if [ "$DRY_RUN" -eq 0 ]; then
    [ -n "$BOT_TOKEN_V" ] \
      || die "BOT_TOKEN is empty — refusing to write a .env the bot cannot start with"
    [ -n "$OPENROUTER_API_KEY_V" ] \
      || die "OPENROUTER_API_KEY is empty — every analysis/plan would fail"
    [ -n "$ADMIN_USER_IDS_V" ] \
      || warn "ADMIN_USER_IDS is empty — nobody will be able to use the bot"
  fi
}

phase_env() {
  step "7/11 /opt/teopard_bot/.env"

  local template="$BE_DIR/.env.example"
  local target="$BE_DIR/.env"
  if [ ! -f "$template" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      note "(dry run: $template is not here — on a real run it comes from the repo)"
    else
      die "missing $template — is the repo really on the box?"
    fi
  fi

  if [ -f "$target" ] && { [ "$KEEP_ENV" -eq 1 ] || [ "$FORCE" -eq 0 ]; }; then
    ok ".env already present — kept (--keep-env / no --force)"
    env_report "$target" BOT_TOKEN OPENROUTER_API_KEY ADMIN_USER_IDS \
      DATA_ENCRYPTION_KEY_FILE DB_PATH MINIAPP_PORT MINI_APP_URL
    return 0
  fi

  collect_secrets

  # Values are written with env_set (awk + ENVIRON): no shell echo, no argv.
  if [ "$DRY_RUN" -eq 1 ]; then
    print_cmd install -o "$APP_USER" -g "$APP_USER" -m 600 "$template" "$target"
    note "then rewrite these keys in place (values from the secret source, never printed):"
    note "  DATA_ENCRYPTION_KEY_FILE=$KEY_FILE   DB_PATH=$DB_FILE"
    note "  MINIAPP_PORT=$BOT_PORT            MINI_APP_URL=https://$DOMAIN"
    note "  BOT_TOKEN=…  OPENROUTER_API_KEY=…  ADMIN_USER_IDS=…   (names only)"
    note "chown $APP_USER:$APP_USER + chmod 600 $target afterwards"
    return 0
  fi

  install -o "$APP_USER" -g "$APP_USER" -m 600 "$template" "$target"
  env_set "$target" DATA_ENCRYPTION_KEY_FILE "$KEY_FILE"
  env_set "$target" DB_PATH "$DB_FILE"
  env_set "$target" MINIAPP_PORT "$BOT_PORT"
  env_set "$target" MINI_APP_URL "https://$DOMAIN"
  env_set "$target" BOT_TOKEN "${BOT_TOKEN_V:-}"
  env_set "$target" OPENROUTER_API_KEY "${OPENROUTER_API_KEY_V:-}"
  env_set "$target" ADMIN_USER_IDS "${ADMIN_USER_IDS_V:-}"
  chown "$APP_USER:$APP_USER" "$target"
  chmod 600 "$target"

  # The secrets are now only in the file; drop them from this process so no
  # child (npm, certbot, journalctl…) can accidentally inherit them.
  unset BOT_TOKEN_V OPENROUTER_API_KEY_V ADMIN_USER_IDS_V

  if [ -n "$(env_get "$target" DATA_ENCRYPTION_KEY)" ]; then
    warn "DATA_ENCRYPTION_KEY is set inline in .env — the file variant wins, keep the inline copy empty"
  fi
  ok ".env written ($(stat -c '%a %U:%G' "$target")) — variables that got a value (names only):"
  env_report "$target" BOT_TOKEN OPENROUTER_API_KEY ADMIN_USER_IDS \
    DATA_ENCRYPTION_KEY_FILE DB_PATH MINIAPP_PORT MINI_APP_URL
  note "Binance user API keys are NOT here: users add them in the Mini App and they"
  note "are stored Fernet-encrypted in $DB_FILE"
}

# ─────────────────────────── 8. systemd units ────────────────────────────────
phase_units() {
  step "8/11 systemd units"

  local unit src
  for unit in teopard-bot.service teopard-bot-ui.service; do
    src="$BE_DIR/systemd/$unit"
    if [ ! -f "$src" ]; then
      if [ "$DRY_RUN" -eq 1 ]; then
        note "(dry run: $src is not here — on a real run it comes from the repo)"
        src="$BE_DIR/systemd/$unit"
      else
        die "unit missing from the repo: $src"
      fi
    fi
    run install -m 644 "$src" "/etc/systemd/system/$unit"
  done

  # The bot unit hard-codes the key path; keep it in sync if it ever moves.
  if [ "$DRY_RUN" -eq 0 ]; then
    if ! grep -q "DATA_ENCRYPTION_KEY_FILE=$KEY_FILE" /etc/systemd/system/teopard-bot.service; then
      warn "patching DATA_ENCRYPTION_KEY_FILE in teopard-bot.service to $KEY_FILE"
      sed -i "s#^Environment=\"DATA_ENCRYPTION_KEY_FILE=.*\"#Environment=\"DATA_ENCRYPTION_KEY_FILE=$KEY_FILE\"#" \
        /etc/systemd/system/teopard-bot.service
    fi
    # The UI unit execs /usr/local/bin/bun; rewrite just that path if bun landed
    # elsewhere (npm -g, ~/.bun). systemd does not read shell profiles.
    if [ -n "$BUN_BIN" ] && [ "$BUN_BIN" != '/usr/local/bin/bun' ]; then
      warn "bun is at $BUN_BIN, not /usr/local/bin/bun — rewriting the UI ExecStart"
      sed -i "s#^ExecStart=/usr/local/bin/bun #ExecStart=$BUN_BIN #" \
        /etc/systemd/system/teopard-bot-ui.service
    fi
  fi

  run systemctl daemon-reload
  run systemctl enable teopard-bot.service teopard-bot-ui.service
  # A failed restart here is reported, not fatal: nginx/TLS below are independent
  # of it and the summary will flag the broken service at the end.
  if ! run systemctl restart teopard-bot.service; then
    BOOT_WARN=1
    warn "systemctl restart teopard-bot.service failed — see: journalctl -u teopard-bot -n 50"
  fi

  # The UI will serve nothing until .output is on the box, so do not turn a
  # missing upload into a failed provisioning run.
  if [ -f "$FE_DIR/.output/server/index.mjs" ]; then
    run systemctl restart teopard-bot-ui.service
  else
    warn "no $FE_DIR/.output yet — teopard-bot-ui is enabled but idle until './scripts/deploy.sh fe' runs from the dev machine"
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    print_cmd systemctl is-active teopard-bot.service teopard-bot-ui.service
    return 0
  fi

  local i code
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if systemctl is-active --quiet teopard-bot.service; then
      break
    fi
    sleep 1
  done
  if systemctl is-active --quiet teopard-bot.service; then
    ok "teopard-bot active"
  else
    BOOT_WARN=1
    warn "teopard-bot is NOT active — last journal lines:"
    journalctl -u teopard-bot.service -n 30 --no-pager 2>&1 | sed 's/^/     /' >&2 || true
  fi
  if [ -f "$FE_DIR/.output/server/index.mjs" ]; then
    code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:$FE_PORT/" 2>/dev/null || true)
    [ "$code" = '200' ] && ok "UI answers on http://127.0.0.1:$FE_PORT/ (200)" \
      || { BOOT_WARN=1; warn "UI on 127.0.0.1:$FE_PORT answered '${code:-000}'"; }
  fi
}

# ────────────────────────── 9. nginx + TLS ───────────────────────────────────
phase_nginx() {
  step "9/11 nginx site + Let's Encrypt TLS"

  local src="$BE_DIR/ops/teopard-miniapp.nginx"
  local live='/etc/nginx/sites-available/teopard-miniapp'
  local enabled='/etc/nginx/sites-enabled/teopard-miniapp'
  local acme_site='/etc/nginx/sites-available/teopard-acme-bootstrap'
  local acme_enabled='/etc/nginx/sites-enabled/teopard-acme-bootstrap'
  if [ ! -f "$src" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      note "(dry run: $src is not here — on a real run it comes from the repo)"
    else
      die "missing $src — the nginx site comes from the repo"
    fi
  fi

  # The repo file hard-codes one hostname (currently 174-138-24-111.nip.io).
  # Read it out of the file instead of assuming, so substituting --domain keeps
  # working when that hostname changes.
  local old_host='' escaped=''
  if [ -f "$src" ]; then
    # $2 is `174-138-24-111.nip.io;` — the trailing ';' must go, or the sed
    # below would only match the server_name line and leave the ssl_certificate
    # paths pointing at the old host (nginx -t then fails after certbot).
    old_host=$(awk '/^[[:space:]]*server_name[[:space:]]/ { print $2; exit }' "$src" 2>/dev/null | tr -d ';' || true)
  fi
  old_host=${old_host:-}
  escaped=$(printf '%s' "$old_host" | sed 's/[][\.^$*/]/\\&/g')

  # ORDER MATTERS. The 443 block references /etc/letsencrypt/live/$DOMAIN/*.pem,
  # which does not exist yet, so `nginx -t` would fail on the real site file and
  # certbot's nginx plugin would refuse to run. Therefore:
  #   (a) install a temporary HTTP-only vhost for the domain  → nginx -t, reload
  #   (b) certbot --nginx issues the certificate
  #   (c) replace it with the real site file                  → nginx -t, reload
  if [ -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]; then
    ok "certificate for $DOMAIN already present — skipping certbot"
  else
    log "temporary HTTP-only vhost so certbot can solve the challenge"
    write_text_file "$acme_site" 644 "server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN;

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/html;
        default_type \"text/plain\";
    }

    location / {
        return 301 https://\$host\$request_uri;
    }
}"
    run ln -sf "$acme_site" "$acme_enabled"
    run nginx -t
    run systemctl reload nginx
    if ! run certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos -m "$EMAIL"; then
      run rm -f "$acme_enabled" "$acme_site"
      die "certbot could not issue a certificate for $DOMAIN — Telegram Mini Apps are
       HTTPS-only, so this is a hard stop. Usual causes:
         * $DOMAIN does not resolve to this box:  dig +short $DOMAIN
         * port 80 blocked (ufw, or the provider's own firewall)
         * the Let's Encrypt rate limit for this domain is exhausted
       Fix the cause and re-run with --force."
    fi
    run nginx -t
    if [ "$DRY_RUN" -eq 0 ] && [ ! -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]; then
      warn "certbot finished but /etc/letsencrypt/live/$DOMAIN/fullchain.pem is missing"
      warn "  usual cause: $DOMAIN does not resolve to this box, or port 80 is blocked"
    fi
    run rm -f "$acme_enabled" "$acme_site"
  fi

  if [ -n "$old_host" ] && [ "$old_host" != "$DOMAIN" ]; then
    log "installing the real site (hard-coded host '$old_host' → $DOMAIN)"
    if [ "$DRY_RUN" -eq 1 ]; then
      print_cmd bash -c "sed 's#$escaped#$DOMAIN#g' '$src' > '$live'"
    else
      sed "s#$escaped#$DOMAIN#g" "$src" > "$live"
      chmod 644 "$live"
    fi
  else
    if [ "$old_host" = "$DOMAIN" ]; then
      note "the site file already names $DOMAIN — installed verbatim"
    fi
    run cp "$src" "$live"
    [ "$DRY_RUN" -eq 1 ] || chmod 644 "$live"
  fi

  run ln -sf "$live" "$enabled"
  run rm -f /etc/nginx/sites-enabled/default
  run nginx -t
  run systemctl reload nginx
  # Second pass on purpose: this is the "after TLS" syntax+certificate check.
  run nginx -t
  run systemctl enable nginx

  if [ "$DRY_RUN" -eq 0 ]; then
    ok "nginx serves $DOMAIN (/ → 127.0.0.1:$FE_PORT, /api/ → 127.0.0.1:$BOT_PORT)"
    nginx -T 2>/dev/null | grep -A2 'location /api/' | sed 's/^/     /' || true
  fi
}

# ───────────────────────── 10. frontend (optional) ───────────────────────────
phase_frontend() {
  step "10/11 frontend"

  if [ "$BUILD_ON_VPS" -eq 0 ]; then
    log "the Mini App is built on the DEV machine; the box only receives .output"
    note "next command, from the repo root on your machine:"
    note "  VPS_HOST=$PUBLIC_IP VPS_USER=<ssh-user> DOMAIN=$DOMAIN ./scripts/deploy.sh fe"
    note "(or ./scripts/provision.sh manual --ip $PUBLIC_IP — it runs deploy.sh all for you)"
    return 0
  fi

  warn "--build-on-vps: vite/nitro wants ~1-1.5 GB RSS; on this box that only works with >= 2 GB RAM + swap"
  if ! command -v npm >/dev/null 2>&1 && [ "$DRY_RUN" -eq 0 ]; then
    die "npm/node are not installed on the box — build locally instead (./scripts/deploy.sh fe) or apt install nodejs npm"
  fi

  run_as "$APP_USER" bash -c "cd '$BE_DIR/miniapp' && npm i && npm run build" \
    || die "the UI build failed on the box — nothing was installed, the previous .output (if any) is untouched.
       Build locally instead: ( cd miniapp && npm i && npm run build ) && ./scripts/deploy.sh fe"
  if [ "$DRY_RUN" -eq 0 ] && [ ! -f "$BE_DIR/miniapp/.output/server/index.mjs" ]; then
    die "the build produced no .output/server/index.mjs — nothing was installed, the UI is unchanged"
  fi
  run rm -rf "$FE_DIR/.output.prev"
  run_shell "if [ -d '$FE_DIR/.output' ]; then mv '$FE_DIR/.output' '$FE_DIR/.output.prev'; fi"
  run rm -rf "$FE_DIR/.output"
  run cp -a "$BE_DIR/miniapp/.output" "$FE_DIR/.output"
  run chown -R "$APP_USER:$APP_USER" "$FE_DIR/.output"
  run systemctl restart teopard-bot-ui.service
}

# ─────────────────────────── 11. idempotency stamp ───────────────────────────
read_stamped_domain() {
  [ -f "$STAMP" ] || return 0
  grep -o '"domain"[[:space:]]*:[[:space:]]*"[^"]*"' "$STAMP" 2>/dev/null \
    | head -n 1 | sed 's/.*"\([^"]*\)"$/\1/' || true
}

check_existing_stamp() {
  if [ ! -f "$STAMP" ]; then
    return 0
  fi
  local stamped
  stamped=$(read_stamped_domain)
  stamped=${stamped:-unknown}

  if [ "$stamped" != "$DOMAIN" ] && [ "$FORCE" -eq 0 ]; then
    die "this box is already provisioned for '$stamped', not '$DOMAIN' ($STAMP).
       Re-run with --domain $stamped, or --force to re-provision for $DOMAIN."
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    note "existing stamp: domain=$stamped — a real run would be a no-op"
    return 0
  fi

  if [ "$FORCE" -eq 0 ]; then
    ok "already provisioned for '$stamped' on $(grep -o '"provisioned_at"[^,]*' "$STAMP" 2>/dev/null | head -1 | cut -d'"' -f4) — nothing to do"
    note "re-run with --force to re-install units / nginx site / .env"
    note "routine updates: ./scripts/deploy.sh be|fe|all from the dev machine"
    exit 0
  fi
  warn "--force: re-installing units, nginx site and .env (bot.db and the encryption key are never touched)"
}

phase_stamp() {
  step "11/11 provisioning stamp"

  local sha=$COMMIT
  if [ -z "$sha" ] && [ -d "$BE_DIR/.git" ]; then
    sha=$(git -C "$BE_DIR" rev-parse --short HEAD 2>/dev/null || true)
  fi
  sha=$(json_escape "${sha:-unknown}")

  local py_ver='unknown' bun_ver='unknown' nginx_ver='unknown' certbot_ver='unknown'
  if [ "$DRY_RUN" -eq 1 ]; then
    py_ver='<venv python>'
    bun_ver='<bun>'
    nginx_ver='<nginx>'
    certbot_ver='<certbot>'
  else
    py_ver=$("$VENV_PY" -V 2>/dev/null | awk '{ print $2 }') || py_ver='unknown'
    [ -n "$BUN_BIN" ] && bun_ver=$("$BUN_BIN" --version 2>/dev/null || printf 'unknown')
    nginx_ver=$(nginx -v 2>&1 | sed 's#.*nginx/##') || nginx_ver='unknown'
    certbot_ver=$(certbot --version 2>&1 | awk '{ print $2 }') || certbot_ver='unknown'
  fi

  local stamp_json
  stamp_json=$(cat <<EOF
{
  "bootstrap_version": 1,
  "provider": "$(json_escape "$PROVIDER")",
  "domain": "$(json_escape "$DOMAIN")",
  "email": "$(json_escape "$EMAIL")",
  "repo": "$(json_escape "$REPO_URL")",
  "branch": "$(json_escape "$BRANCH")",
  "commit": "$sha",
  "provisioned_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "host": {
    "public_ip": "$(json_escape "$PUBLIC_IP")",
    "os": "$(json_escape "$os_pretty")",
    "hostname": "$(hostname 2>/dev/null || printf 'unknown')"
  },
  "paths": {
    "backend": "$BE_DIR",
    "frontend": "$FE_DIR",
    "db": "$DB_FILE",
    "encryption_key": "$KEY_FILE"
  },
  "ports": { "api": $BOT_PORT, "ui": $FE_PORT },
  "versions": {
    "python": "$py_ver",
    "bun": "$bun_ver",
    "nginx": "$nginx_ver",
    "certbot": "$certbot_ver"
  }
}
EOF
)
  write_text_file "$STAMP" 644 "$stamp_json"
  [ "$DRY_RUN" -eq 1 ] || ok "stamp written to $STAMP"
}

# ──────────────────────────────── summary ────────────────────────────────────
print_summary() {
  printf '\n%s════ provisioning summary ════%s\n' "$C_INFO" "$C_OFF"
  printf '  domain        : %s\n' "$DOMAIN"
  printf '  public IP     : %s\n' "$PUBLIC_IP"
  printf '  backend       : %s (bot + API on 127.0.0.1:%s)\n' "$BE_DIR" "$BOT_PORT"
  printf '  frontend      : %s (bun on 127.0.0.1:%s)\n' "$FE_DIR" "$FE_PORT"
  printf '  database      : %s\n' "$DB_FILE"
  printf '  encryption key: %s (640 root:%s)\n' "$KEY_FILE" "$APP_USER"
  printf '  stamp         : %s\n' "$STAMP"
  printf '  HTTPS         : https://%s\n' "$DOMAIN"
  printf '\n  Next\n'
  printf '   1. upload the UI (dev machine): VPS_HOST=%s DOMAIN=%s ./scripts/deploy.sh fe\n' "$PUBLIC_IP" "$DOMAIN"
  printf '   2. BotFather → /setdomain %s  (and /setmenubutton https://%s)\n' "$DOMAIN" "$DOMAIN"
  printf '   3. smoke: VPS_HOST=%s DOMAIN=%s ./scripts/deploy.sh check\n' "$PUBLIC_IP" "$DOMAIN"
  printf '   4. back up %s offline — losing it makes stored user API keys undecryptable\n' "$KEY_FILE"
  printf '\n'
  if [ "$BOOT_WARN" -eq 1 ]; then
    warn "some services did not come up cleanly — see the warnings above before handing this box over"
  fi
}

# ───────────────────────────────── main ──────────────────────────────────────
main() {
  parse_args "$@"

  [ "$DRY_RUN" -eq 1 ] && warn "DRY RUN — printing the plan, executing nothing"

  phase_preconditions

  if [ -z "$PY312" ]; then
    PY312=$(command -v python3.12 2>/dev/null || printf '/usr/bin/python3.12')
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    printf '\n%sPLAN%s (nothing below is executed)\n' "$C_INFO" "$C_OFF"
    printf '  1  preconditions: root, Ubuntu 22.04/24.04, internet, domain\n'
    printf '  2  apt: python3.12(+venv,dev), nginx, certbot+nginx plugin, git,\n'
    printf '          curl, build-essential, ufw, rsync, sqlite3; swap if RAM < 2 GB; ufw 22/80/443\n'
    printf '     bun: official installer (BUN_INSTALL=/usr/local), npm fallback\n'
    printf '  3  user %s (system, locked, shell /bin/bash); %s, %s, %s, %s\n' \
      "$APP_USER" "$BE_DIR" "$FE_DIR" "$DATA_DIR" "$KEY_DIR"
    printf '  4  code: %s\n' "${REPO_TARBALL:-git clone $REPO_URL ($BRANCH)}"
    printf '  5  venv %s + pip install -r requirements.txt\n' "$VENV_PY"
    printf '  6  Fernet key → %s (640 root:%s, generated on the box, never printed)\n' "$KEY_FILE" "$APP_USER"
    printf '  7  .env from .env.example (600 %s): DATA_ENCRYPTION_KEY_FILE, DB_PATH,\n' "$APP_USER"
    printf '     MINIAPP_PORT, MINI_APP_URL + BOT_TOKEN, OPENROUTER_API_KEY, ADMIN_USER_IDS\n'
    printf '  8  units: teopard-bot.service, teopard-bot-ui.service → daemon-reload, enable, start\n'
    printf '  9  nginx: ops/teopard-miniapp.nginx → /etc/nginx/sites-available/teopard-miniapp,\n'
    printf '     HTTP bootstrap → certbot --nginx -d %s → nginx -t → reload\n' "$DOMAIN"
    printf ' 10  frontend: %s\n' \
      "$([ "$BUILD_ON_VPS" -eq 1 ] && printf 'build on the VPS (--build-on-vps)' || printf 'left to deploy.sh fe on the dev machine')"
    printf ' 11  stamp %s\n\n' "$STAMP"
  fi

  check_existing_stamp
  phase_system
  phase_layout
  phase_code
  phase_venv
  phase_key
  phase_env
  phase_units
  phase_nginx
  phase_frontend
  phase_stamp

  if [ "$DRY_RUN" -eq 1 ]; then
    warn "DRY RUN finished — nothing on this box was changed"
    return 0
  fi
  print_summary
}

main "$@"
