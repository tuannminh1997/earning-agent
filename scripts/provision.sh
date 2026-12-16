#!/usr/bin/env bash
# =============================================================================
# Teopard — ONE command to provision a VPS you created by hand
#
#   ./scripts/provision.sh manual --ip <VPS_IP> [options]
#
# PROVIDER MODEL: any panel-based VPS (OceanDigital, DigitalOcean, Vietnix, …).
# You create the instance by hand in the provider's panel (Ubuntu 22.04/24.04,
# your ssh key or a root password you change, a public IPv4) and then run this
# one command from the dev machine. No provider API, no terraform, no tokens.
#
# WHAT IT DOES, IN ORDER
#   1  validates ssh to the box works without a prompt (BatchMode=yes)
#   2  refuses to continue if /etc/teopard/provision.json on the box belongs to
#      a different domain (unless --force)
#   3  packages scripts/bootstrap_vps.sh + this commit's tracked tree
#      (git archive HEAD — no .env, no *.db, no node_modules, no .output)
#   4  runs bootstrap_vps.sh on the box as root with the secrets in its
#      ENVIRONMENT (read from --env-file here, or prompted here with hidden
#      input); the seed file is shredded afterwards
#   5  runs ./scripts/deploy.sh all from here — backend source + FE .output +
#      the PASS/FAIL smoke table
#
# WHAT IT NEVER DOES
#   * never prints, logs or scp's a secret value (the seed file is 600 and goes
#     to the box over stdin, not argv; only NAMES are printed)
#   * never uploads .env / *.db / private keys (git archive tracks none of them,
#     and the tarball is re-checked member by member before it is sent)
#   * never git commit / push, and never builds the UI on the box
#     (unless you explicitly pass --build-on-vps)
#   * --dry-run prints every command and touches nothing anywhere
#
# See specifications/AD/vps_setup.md → "One command" for the operator version.
# =============================================================================
if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi
set -euo pipefail

SCRIPT_NAME=${0##*/}
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
# shellcheck source=lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"

FLOW=''
IP=''
DOMAIN=''
EMAIL=''
REPO_URL=''
BRANCH=''
ENV_FILE=''
SSH_USER='root'
SSH_KEY=''
SSH_PORT='22'
PROVIDER='panel-vps'
KEEP_ENV=0
FORCE=0
BUILD_ON_VPS=0
SKIP_DEPLOY=0
DRY_RUN=0

SSH_OPTS=()
SCP_OPTS=()
PAYLOAD_DIR=''
SRC_TAR=''
COMMIT=''
SEED_INSTALLED=0

BOT_TOKEN_V=''
OPENROUTER_API_KEY_V=''
ADMIN_USER_IDS_V=''

usage() {
  cat <<'USAGE'
Usage: ./scripts/provision.sh manual --ip <VPS_IP> [options]

Provisions a VPS you created by hand in the provider's panel, then deploys.

Flow
  manual      The only flow: ssh to an existing box and install everything on it.

Required
  --ip <addr>            Public IPv4 of the VPS you created.

Options
  --domain <name>        Public HTTPS host. Default: <ip-with-dashes>.nip.io
                         (no DNS setup, still a valid Let's Encrypt certificate).
  --email <addr>         Let's Encrypt account email. Default: admin@<domain>.
  --repo <git-url>       Repo to record/clone. Default: this checkout's origin.
  --branch <name>        Branch (and commit) to ship. Default: current branch.
  --env-file <file>      Read BOT_TOKEN / OPENROUTER_API_KEY / ADMIN_USER_IDS
                         from this local KEY=value file (e.g. .env.local).
                         Without it: the shell environment is used when those
                         three are exported, otherwise you are prompted (hidden).
  --user <name>          ssh user. Default: root. A non-root user needs
                         passwordless sudo (bootstrap re-runs itself under sudo).
  --ssh-key <path>       Private key for ssh/scp.
  --ssh-port <n>         sshd port. Default: 22.
  --provider <label>     Free-form provider label, recorded in the stamp.
  --keep-env             Keep an existing /opt/teopard_bot/.env on the box.
  --force                Re-provision even if the box was stamped for another
                         domain / is already provisioned. Never touches bot.db
                         or the encryption key.
  --build-on-vps         Let the bootstrap build the Mini App on the box
                         (needs >= 2 GB + swap; the default builds here).
  --skip-deploy          Stop after provisioning; do not run deploy.sh all.
  --dry-run              Print every command (local and remote), change nothing.
  -h, --help             This text.

Examples
  ./scripts/provision.sh manual --ip 203.0.113.10
  ./scripts/provision.sh manual --ip 203.0.113.10 --domain teopard.example.com \
      --email ops@example.com --env-file .env.local
  ./scripts/provision.sh manual --ip 203.0.113.10 --dry-run

Secrets are never printed; the output lists variable NAMES only. Binance user
API keys are never part of this: users add them in the Mini App (encrypted in
the DB), so do not put them in any env file.
USAGE
}

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      manual)            FLOW='manual'; shift ;;
      --ip)              IP=${2:-}; shift 2 ;;
      --domain)          DOMAIN=${2:-}; shift 2 ;;
      --email)           EMAIL=${2:-}; shift 2 ;;
      --repo)            REPO_URL=${2:-}; shift 2 ;;
      --branch)          BRANCH=${2:-}; shift 2 ;;
      --env-file)        ENV_FILE=${2:-}; shift 2 ;;
      --user|--ssh-user) SSH_USER=${2:-}; shift 2 ;;
      --ssh-key)         SSH_KEY=${2:-}; shift 2 ;;
      --ssh-port)        SSH_PORT=${2:-}; shift 2 ;;
      --provider)        PROVIDER=${2:-}; shift 2 ;;
      --keep-env)        KEEP_ENV=1; shift ;;
      --force)           FORCE=1; shift ;;
      --build-on-vps)    BUILD_ON_VPS=1; shift ;;
      --skip-deploy)     SKIP_DEPLOY=1; shift ;;
      --dry-run)         DRY_RUN=1; shift ;;
      -h|--help)         usage; exit 0 ;;
      *) usage >&2; die "unknown argument: $1" ;;
    esac
  done

  [ -n "$FLOW" ] || { usage >&2; die "missing flow — usage: $SCRIPT_NAME manual --ip <VPS_IP>"; }
  [ "$FLOW" = 'manual' ] || die "unsupported flow '$FLOW' (only 'manual' exists: you create the box, this script fills it)"
}

# ─────────────────────────────── config ──────────────────────────────────────
load_config() {
  [ -n "$IP" ] || die "--ip <VPS_IP> is required (the public IPv4 of the box you created by hand)"
  is_ipv4 "$IP" || warn "--ip '$IP' does not look like an IPv4 address — continuing, but expect this to fail"

  [ -n "$SSH_PORT" ] || SSH_PORT=22

  if [ -z "$DOMAIN" ]; then
    DOMAIN="$(ip_to_nip_label "$IP").nip.io"
    log "no --domain given → default ${DOMAIN} (nip.io: no DNS setup, valid cert)"
  fi
  is_domain_name "$DOMAIN" || die "--domain '$DOMAIN' is not a hostname"

  if [ -z "$EMAIL" ]; then
    EMAIL="admin@$DOMAIN"
    log "no --email given → placeholder ${EMAIL} (Let's Encrypt does not verify it; set --email for expiry notices)"
  fi

  if [ -z "$REPO_URL" ]; then
    if git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
      REPO_URL=$(git -C "$REPO_ROOT" remote get-url origin 2>/dev/null || true)
    fi
    [ -n "$REPO_URL" ] || REPO_URL='https://github.com/tuannminh1997/earning-agent'
  fi

  if [ -z "$BRANCH" ]; then
    if git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
      BRANCH=$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || true)
    fi
    [ -n "$BRANCH" ] && [ "$BRANCH" != 'HEAD' ] || BRANCH='main'
  fi

  [ -z "$SSH_KEY" ] || [ -f "$SSH_KEY" ] || die "--ssh-key points to a file that does not exist: $SSH_KEY"

  build_ssh_opts
}

build_ssh_opts() {
  SSH_OPTS=(
    -o BatchMode=yes
    -o StrictHostKeyChecking=accept-new
    -o ConnectTimeout=20
    -o ServerAliveInterval=15
    -o ServerAliveCountMax=3
    -p "$SSH_PORT"
  )
  SCP_OPTS=(
    -o BatchMode=yes
    -o StrictHostKeyChecking=accept-new
    -o ConnectTimeout=20
    -P "$SSH_PORT"
  )
  if [ -n "$SSH_KEY" ]; then
    SSH_OPTS+=(-i "$SSH_KEY")
    SCP_OPTS+=(-i "$SSH_KEY")
  fi
}

ssh_target() { printf '%s@%s' "$SSH_USER" "$IP"; }

ssh_run() {
  # ssh_run "<remote command>"
  print_cmd ssh "${SSH_OPTS[@]}" "$(ssh_target)" "$1"
  [ "$DRY_RUN" -eq 1 ] && return 0
  ssh "${SSH_OPTS[@]}" "$(ssh_target)" "$1"
}

ssh_capture() {
  # ssh_capture "<remote command>" → stdout (empty on failure, never fatal here)
  [ "$DRY_RUN" -eq 1 ] && { print_cmd ssh "${SSH_OPTS[@]}" "$(ssh_target)" "$1"; return 0; }
  ssh "${SSH_OPTS[@]}" "$(ssh_target)" "$1" 2>/dev/null || true
}

scp_put() {
  # scp_put <local-file> <remote-path>
  print_cmd scp "${SCP_OPTS[@]}" "$1" "$(ssh_target):$2"
  [ "$DRY_RUN" -eq 1 ] && return 0
  scp "${SCP_OPTS[@]}" "$1" "$(ssh_target):$2"
}

# ───────────────────────── 1. ssh reachability ───────────────────────────────
validate_ssh() {
  step "1/6 ssh reachability"
  log "target: $(ssh_target):$SSH_PORT (BatchMode=yes: a password prompt is a failure, not a wait)"
  if [ "$DRY_RUN" -eq 1 ]; then
    print_cmd ssh "${SSH_OPTS[@]}" "$(ssh_target)" true
    return 0
  fi
  if ! ssh "${SSH_OPTS[@]}" "$(ssh_target)" true; then
    die "cannot ssh to $(ssh_target) without a prompt.
       Check: the ip, --user, --ssh-port, your key in ~/.ssh (or --ssh-key) and
       that the key is in the box's authorized_keys. Password-only root login
       (what some VN panels email you) has to be converted to a key login first
       — see specifications/AD/vps_setup.md §2."
  fi
  local remote
  remote=$(ssh_capture 'printf "%s|%s" "$(id -un)" "$(. /etc/os-release && printf %s "$PRETTY_NAME")"')
  ok "ssh ok — remote: ${remote:-unknown}"

  if [ "$SSH_USER" != 'root' ] && [ "$DRY_RUN" -eq 0 ]; then
    if ! ssh "${SSH_OPTS[@]}" "$(ssh_target)" 'sudo -n true' 2>/dev/null; then
      die "$SSH_USER has no passwordless sudo — the bootstrap needs root.
       Fix: add '$SSH_USER ALL=(ALL) NOPASSWD:ALL' to /etc/sudoers.d/, or re-run with --user root."
    fi
    ok "passwordless sudo works for $SSH_USER"
  fi
}

# ───────────────────── 2. existing stamp / domain guard ──────────────────────
guard_existing_provision() {
  step "2/6 existing provisioning stamp"
  local stamp_json stamped
  if [ "$DRY_RUN" -eq 1 ]; then
    print_cmd ssh "${SSH_OPTS[@]}" "$(ssh_target)" 'cat /etc/teopard/provision.json'
    note "(dry run: a real run compares its \"domain\" with $DOMAIN and refuses on a mismatch unless --force)"
    return 0
  fi
  stamp_json=$(ssh_capture 'cat /etc/teopard/provision.json 2>/dev/null || true')
  stamped=$(printf '%s' "$stamp_json" \
    | grep -o '"domain"[[:space:]]*:[[:space:]]*"[^"]*"' | head -n 1 | sed 's/.*"\([^"]*\)"$/\1/' || true)

  if [ -z "$stamped" ]; then
    ok "no /etc/teopard/provision.json yet — first-time provisioning"
    return 0
  fi

  if [ "$stamped" != "$DOMAIN" ]; then
    if [ "$FORCE" -eq 0 ]; then
      die "this box is already provisioned for domain '$stamped', not '$DOMAIN'.
       Refusing to continue. Either:
         ./scripts/provision.sh manual --ip $IP --domain $stamped     # same box, right domain
         ./scripts/provision.sh manual --ip $IP --domain $DOMAIN --force   # re-provision for $DOMAIN"
    fi
    warn "box was stamped for '$stamped' — --force overrides, re-provisioning for '$DOMAIN'"
  else
    ok "box already provisioned for '$stamped' — the bootstrap will be a no-op unless --force"
    if [ "$FORCE" -eq 1 ]; then
      warn "--force: units / nginx site / .env will be re-installed (bot.db and the key are safe)"
    fi
  fi
  return 0
}

# ───────────────────────── 3. payload on disk ────────────────────────────────
assert_tarball_is_clean() {
  local tarball=$1 listing bad
  [ -f "$tarball" ] || die "payload tarball was not created: $tarball"
  listing=$(tar -tzf "$tarball")
  [ -n "$listing" ] || die "payload tarball is empty: $tarball"
  bad=$(printf '%s\n' "$listing" | grep -E '(^|/)\.env(\.[^/]*)?$' | grep -vE '\.env\.example$' || true)
  [ -z "$bad" ] || { printf '%s\n' "$bad" >&2; die "refusing to upload: .env-style files in the payload (above)"; }
  bad=$(printf '%s\n' "$listing" | grep -E '\.(db|db-wal|db-shm|sqlite3|pem|key|p12|ppk)$' || true)
  [ -z "$bad" ] || { printf '%s\n' "$bad" >&2; die "refusing to upload: database or key files in the payload (above)"; }
  ok "payload is secret-free ($(basename "$tarball"), $(printf '%s\n' "$listing" | wc -l | tr -d ' ') members)"
}

build_payload() {
  step "3/6 payload (bootstrap script + this commit's tracked tree)"

  PAYLOAD_DIR=$(mktemp -d "${TMPDIR:-/tmp}/teopard-provision.XXXXXX")
  chmod 700 "$PAYLOAD_DIR"
  SRC_TAR="$PAYLOAD_DIR/teopard-src.tgz"

  if git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    COMMIT=$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || true)
    if [ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null || true)" ]; then
      warn "working tree has uncommitted changes — 'git archive HEAD' ships the last commit, not your edits"
    fi
    log "packing HEAD ($COMMIT) — tracked files only: no .env, no *.db, no node_modules/.output"
    run git -C "$REPO_ROOT" archive --format=tar.gz -o "$SRC_TAR" HEAD
  else
    warn "not a git checkout — packing the working tree with explicit excludes instead"
    run tar -czf "$SRC_TAR" \
      --exclude='.env' --exclude='.env.*' --exclude='*.db' --exclude='*.db-wal' \
      --exclude='*.db-shm' --exclude='*.sqlite3' --exclude='*.pem' --exclude='*.key' \
      --exclude='.git' --exclude='node_modules' --exclude='.output' --exclude='.venv' \
      --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' \
      --exclude='.commandcode' -C "$REPO_ROOT" .
  fi

  [ "$DRY_RUN" -eq 1 ] || assert_tarball_is_clean "$SRC_TAR"
}

# ───────────────────────── 4. secrets (never echoed) ─────────────────────────
collect_secrets() {
  step "4/6 secrets (values are read, never printed)"

  if [ -n "$ENV_FILE" ]; then
    [ -f "$ENV_FILE" ] || die "--env-file not found: $ENV_FILE"
    BOT_TOKEN_V=$(env_get "$ENV_FILE" BOT_TOKEN)
    OPENROUTER_API_KEY_V=$(env_get "$ENV_FILE" OPENROUTER_API_KEY)
    ADMIN_USER_IDS_V=$(env_get "$ENV_FILE" ADMIN_USER_IDS)
    note "source: --env-file $ENV_FILE"
  elif [ -n "${BOT_TOKEN:-}" ] || [ -n "${OPENROUTER_API_KEY:-}" ]; then
    BOT_TOKEN_V=${BOT_TOKEN:-}
    OPENROUTER_API_KEY_V=${OPENROUTER_API_KEY:-}
    ADMIN_USER_IDS_V=${ADMIN_USER_IDS:-}
    note "source: variables already exported in this shell"
  elif [ -t 0 ] && [ "$DRY_RUN" -eq 0 ]; then
    note "source: interactive prompt (input hidden, values stay in memory)"
    prompt_secret BOT_TOKEN_V 'BOT_TOKEN (Telegram, @BotFather)'
    prompt_secret OPENROUTER_API_KEY_V 'OPENROUTER_API_KEY'
    prompt_secret ADMIN_USER_IDS_V 'ADMIN_USER_IDS (comma separated telegram ids)'
  elif [ "$DRY_RUN" -eq 1 ]; then
    note "source: none given (dry run — nothing is written, so none is needed)"
    return 0
  else
    die "no secret source: pass --env-file <file>, export BOT_TOKEN + OPENROUTER_API_KEY (+ ADMIN_USER_IDS), or run on a TTY to be prompted"
  fi

  if [ "$DRY_RUN" -eq 0 ]; then
    [ -n "$BOT_TOKEN_V" ] || die "BOT_TOKEN is empty — the bot cannot start without it"
    [ -n "$OPENROUTER_API_KEY_V" ] || die "OPENROUTER_API_KEY is empty — every analysis would fail"
    [ -n "$ADMIN_USER_IDS_V" ] || warn "ADMIN_USER_IDS is empty — nobody will be able to use the bot"
  fi
  # Names only. These printf lines are the extent of what a log of this run can
  # ever reveal about the secrets: whether they are there, never what they are.
  local name
  for name in BOT_TOKEN OPENROUTER_API_KEY ADMIN_USER_IDS; do
    case "$name" in
      BOT_TOKEN)          [ -n "$BOT_TOKEN_V" ] && printf '     %-26s set\n' "$name" || printf '     %-26s (empty)\n' "$name" ;;
      OPENROUTER_API_KEY) [ -n "$OPENROUTER_API_KEY_V" ] && printf '     %-26s set\n' "$name" || printf '     %-26s (empty)\n' "$name" ;;
      ADMIN_USER_IDS)     [ -n "$ADMIN_USER_IDS_V" ] && printf '     %-26s set\n' "$name" || printf '     %-26s (empty)\n' "$name" ;;
    esac
  done
}

# ───────────────────── 5. upload + run the bootstrap ─────────────────────────
run_bootstrap() {
  step "5/6 bootstrap on the box"

  local remote_bootstrap='/tmp/teopard-bootstrap.sh'
  local remote_lib='/tmp/teopard-common.sh'
  local remote_src='/tmp/teopard-src.tgz'

  scp_put "$SCRIPT_DIR/bootstrap_vps.sh" "$remote_bootstrap"
  scp_put "$SCRIPT_DIR/lib/common.sh" "$remote_lib"
  scp_put "$SRC_TAR" "$remote_src"

  # The bootstrap sources "$SCRIPT_DIR/lib/common.sh", so lay both files out on
  # the box exactly the way the repo has them (/tmp/teopard-bootstrap/lib/…).
  ssh_run "mkdir -p /tmp/teopard-bootstrap/lib \
    && cp $remote_bootstrap /tmp/teopard-bootstrap/bootstrap_vps.sh \
    && cp $remote_lib /tmp/teopard-bootstrap/lib/common.sh \
    && chmod 700 /tmp/teopard-bootstrap"

  # Seed file: written to the box over stdin (never argv), mode 600, sourced into
  # the environment for the bootstrap run, shredded afterwards.
  if [ "$DRY_RUN" -eq 1 ]; then
    print_cmd bash -c "printf 'BOT_TOKEN=<secret>\nOPENROUTER_API_KEY=<secret>\nADMIN_USER_IDS=<secret>\n' | ssh $(ssh_target) 'umask 077 && cat > \$HOME/.teopard-seed.env'"
  else
    printf 'BOT_TOKEN=%q\nOPENROUTER_API_KEY=%q\nADMIN_USER_IDS=%q\n' \
      "$BOT_TOKEN_V" "$OPENROUTER_API_KEY_V" "$ADMIN_USER_IDS_V" \
      | ssh "${SSH_OPTS[@]}" "$(ssh_target)" 'umask 077 && cat > "$HOME/.teopard-seed.env"'
    SEED_INSTALLED=1
    ok "seed file staged on the box (0600, three names, no values shown)"
  fi

  local bootstrap_args
  bootstrap_args="--secrets-from-env --domain $(printf '%q' "$DOMAIN") --email $(printf '%q' "$EMAIL")"
  bootstrap_args+=" --repo $(printf '%q' "$REPO_URL") --branch $(printf '%q' "$BRANCH")"
  bootstrap_args+=" --provider $(printf '%q' "$PROVIDER")"
  bootstrap_args+=" --repo-tarball $remote_src"
  [ -z "$COMMIT" ] || bootstrap_args+=" --commit $(printf '%q' "$COMMIT")"
  [ "$KEEP_ENV" -eq 1 ] && bootstrap_args+=' --keep-env'
  [ "$FORCE" -eq 1 ] && bootstrap_args+=' --force'
  [ "$BUILD_ON_VPS" -eq 1 ] && bootstrap_args+=' --build-on-vps'
  [ "$DRY_RUN" -eq 0 ] || bootstrap_args+=' --dry-run'

  local runner='bash'
  local env_keep='BOT_TOKEN,OPENROUTER_API_KEY,ADMIN_USER_IDS'
  if [ "$SSH_USER" != 'root' ]; then
    runner="sudo -n --preserve-env=$env_keep bash"
  fi

  ssh_run "set -a; . \"\$HOME/.teopard-seed.env\"; set +a; $runner /tmp/teopard-bootstrap/bootstrap_vps.sh $bootstrap_args"

  cleanup_remote
}

cleanup_remote() {
  if [ "$DRY_RUN" -eq 1 ] || [ "$SEED_INSTALLED" -eq 0 ]; then
    return 0
  fi
  # shred when the box has it, otherwise plain rm. Best effort on purpose: a
  # failure here must not mask the bootstrap result.
  ssh "${SSH_OPTS[@]}" "$(ssh_target)" \
    'shred -u "$HOME/.teopard-seed.env" 2>/dev/null || rm -f "$HOME/.teopard-seed.env"; rm -rf /tmp/teopard-bootstrap /tmp/teopard-bootstrap.sh /tmp/teopard-common.sh /tmp/teopard-src.tgz' \
    >/dev/null 2>&1 || warn "could not remove the seed file / temp uploads on the box — clean them up by hand"
  SEED_INSTALLED=0
  ok "seed file shredded on the box"
}

# ───────────────────────── 6. deploy from here ───────────────────────────────
run_deploy() {
  step "6/6 deploy + smoke checks (from this machine)"

  local -a env_args
  env_args=(VPS_HOST="$IP" VPS_USER="$SSH_USER" SSH_PORT="$SSH_PORT" DOMAIN="$DOMAIN" APP_USER=teopard)
  if [ -n "$SSH_KEY" ]; then
    env_args+=(SSH_KEY="$SSH_KEY")
  fi

  if [ "$SKIP_DEPLOY" -eq 1 ]; then
    log "skipped (--skip-deploy). Run it yourself:"
    printf '    VPS_HOST=%s VPS_USER=%s DOMAIN=%s ./scripts/deploy.sh all\n' "$IP" "$SSH_USER" "$DOMAIN"
    return 0
  fi

  local -a deploy_args=(all)
  [ "$DRY_RUN" -eq 1 ] && deploy_args+=(--dry-run)

  # `bash deploy.sh` rather than `./deploy.sh`: works on a checkout whose exec
  # bit was lost (Windows FS), and deploy.sh has no bashisms that need more.
  run env "${env_args[@]}" bash "$SCRIPT_DIR/deploy.sh" "${deploy_args[@]}"
}

print_summary() {
  printf '\n%s════ provisioned ════%s\n' "$C_INFO" "$C_OFF"
  printf '  box          : %s (as %s)\n' "$IP" "$SSH_USER"
  printf '  domain       : %s\n' "$DOMAIN"
  printf '  HTTPS        : https://%s\n' "$DOMAIN"
  printf '  stamp        : /etc/teopard/provision.json\n'
  printf '  env          : /opt/teopard_bot/.env (600 teopard) — names only:\n'
  printf '                   BOT_TOKEN, OPENROUTER_API_KEY, ADMIN_USER_IDS,\n'
  printf '                   DATA_ENCRYPTION_KEY_FILE, DB_PATH, MINIAPP_PORT, MINI_APP_URL\n'
  printf '\n  Still manual (one minute, cannot be automated):\n'
  printf '   - BotFather → /setdomain %s   (then /setmenubutton https://%s)\n' "$DOMAIN" "$DOMAIN"
  printf '   - users add their Binance API keys in the Mini App (stored encrypted in /data/bot.db)\n'
  printf '   - back up /etc/teopard_bot/data_encryption_key offline\n\n'
}

cleanup_local() {
  if [ -n "$PAYLOAD_DIR" ] && [ -d "$PAYLOAD_DIR" ]; then
    rm -rf "$PAYLOAD_DIR"
  fi
  return 0
}

main() {
  parse_args "$@"
  [ "$DRY_RUN" -eq 1 ] && warn "DRY RUN — no ssh, no scp, no changes anywhere"
  load_config

  require_cmd ssh scp tar
  [ -f "$SCRIPT_DIR/deploy.sh" ] || die "missing $SCRIPT_DIR/deploy.sh — the deploy step needs it"
  [ -f "$SCRIPT_DIR/bootstrap_vps.sh" ] || die "missing $SCRIPT_DIR/bootstrap_vps.sh"
  [ -f "$SCRIPT_DIR/lib/common.sh" ] || die "missing $SCRIPT_DIR/lib/common.sh"
  if [ "$SKIP_DEPLOY" -eq 0 ]; then
    require_cmd curl
  fi

  trap 'cleanup_remote || true; cleanup_local' EXIT

  if [ "$DRY_RUN" -eq 1 ]; then
    printf '\n%sPLAN%s (nothing below is executed)\n' "$C_INFO" "$C_OFF"
    printf '  1  ssh %s@%s -p %s  (BatchMode) + sudo -n true when not root\n' "$SSH_USER" "$IP" "$SSH_PORT"
    printf '  2  read /etc/teopard/provision.json; refuse on a different domain without --force\n'
    printf '  3  git archive HEAD → payload; assert no .env / *.db / keys inside\n'
    printf '  4  read the three secrets locally, stage them 0600 on the box over stdin\n'
    printf '  5  run bootstrap_vps.sh on the box: apt+swap+ufw, venv, Fernet key,\n'
    printf '     .env, systemd units, nginx + certbot for %s, stamp\n' "$DOMAIN"
    printf '  6  ./scripts/deploy.sh all from here + the PASS/FAIL smoke table\n\n'
  fi

  validate_ssh
  guard_existing_provision
  build_payload
  collect_secrets
  run_bootstrap
  run_deploy

  if [ "$DRY_RUN" -eq 1 ]; then
    warn "DRY RUN finished — nothing was uploaded, installed or deployed"
    return 0
  fi
  print_summary
}

main "$@"
