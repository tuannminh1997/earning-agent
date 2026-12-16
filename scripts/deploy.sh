#!/usr/bin/env bash
# =============================================================================
# Teopard — local-build → VPS deploy tooling
#
#   ./scripts/deploy.sh [be|fe|all|check] [--dry-run]
#
# WHY THIS SCRIPT EXISTS
#   The VPS is small (1 vCPU / 1 GB). It must NEVER build the frontend: building
#   TanStack Start + Vite/nitro needs far more RAM than the box has, and a swap
#   thrash during `vite build` is how you take production down with a deploy.
#   So: build the UI here (locally), upload only the finished `.output`.
#   The backend is plain Python source — no build step at all, just upload.
#
# WHAT IT GUARDS (the two failure modes that cost production time)
#   (a) nginx `/api/` pointing at the UI port (127.0.0.1:3000) instead of the
#       bot API (127.0.0.1:8787) → every API call 404s / returns empty data.
#       Guarded by the `check` verb, which expects `/api/market` → 401.
#   (b) FE asset-hash mismatch — the served HTML references `assets/index-<hash>.js`
#       but `.output/public/assets/` holds a different hash (stale/partial upload)
#       → blank app. Guarded BEFORE upload by `assert_fe_consistency`, and again
#       after restart by curling the asset named in the served HTML.
#
# SECRETS
#   `.env` is NEVER printed, packed or uploaded by this script. The archives are
#   built from an explicit include list and then re-verified member-by-member;
#   if any `.env` / `*.db` / `*.pem` / `*.key` member sneaks in, the run aborts.
#   Secrets are installed on the VPS by hand (see specifications/AD/deployment.md).
#
# CONFIG
#   Environment variables, with an optional `.deploy.env` at the repo root
#   (KEY=value lines). Anything exported in the shell wins over the file.
#   See specifications/AD/deployment.md for the full table.
#
# This script does NOT git commit / push and does NOT build on the VPS.
# =============================================================================
if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi
set -euo pipefail

SCRIPT_NAME=${0##*/}
REPO_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)

if [ -t 1 ]; then
  C_INFO=$'\033[1;34m'
  C_OK=$'\033[1;32m'
  C_WARN=$'\033[1;33m'
  C_ERR=$'\033[1;31m'
  C_OFF=$'\033[0m'
else
  C_INFO=''
  C_OK=''
  C_WARN=''
  C_ERR=''
  C_OFF=''
fi

DRY_RUN=0
VERB=''
WORK_DIR=''
CHECK_ROWS=()
CHECK_FAILS=0
ON_VPS=0
SSH_OPTS=()
SCP_OPTS=()

# ─────────────────────────────── output helpers ──────────────────────────────
log()  { printf '%s==>%s %s\n' "$C_INFO" "$C_OFF" "$*"; }
ok()   { printf '%s  ok%s %s\n' "$C_OK" "$C_OFF" "$*"; }
warn() { printf '%s[warn]%s %s\n' "$C_WARN" "$C_OFF" "$*" >&2; }
die()  { printf '%s[fail]%s %s\n' "$C_ERR" "$C_OFF" "$*" >&2; exit 1; }

print_cmd() { printf '%s+%s %s\n' "$C_INFO" "$C_OFF" "$(printf '%q ' "$@")"; }

run() {
  print_cmd "$@"
  [ "$DRY_RUN" -eq 1 ] && return 0
  "$@"
}

usage() {
  cat <<'USAGE'
Usage: ./scripts/deploy.sh [VERB] [--dry-run]

Verbs
  be       Upload the backend Python source (no build) to $BE_DIR, restart
           $SERVICE_BE and read the last 30 journal lines (a traceback is a
           warning, not a failure).
  fe       Build the Mini App LOCALLY (miniapp/ → .output), assert the entry
           asset hash matches what the server bundle references, upload only
           .output, keep the previous .output as .output.prev, restart
           $SERVICE_FE and curl the UI on 127.0.0.1:3000.
  all      be → fe → check (default deploy; backend first so the new API is
           live before the new UI polls it).
  check    Smoke checks only, nothing is changed. Default verb when omitted.
           Prints a PASS/FAIL table and exits non-zero if any row failed.

Options
  --dry-run   Print every command that would run and change nothing.
  -h, --help  This text.

Config: environment variables, or KEY=value lines in .deploy.env at the repo
root (shell env wins). See specifications/AD/deployment.md.
USAGE
}

# ──────────────────────────────── config ─────────────────────────────────────
load_config() {
  local cfg="$REPO_ROOT/.deploy.env"
  if [ -f "$cfg" ]; then
    log "config: $cfg"
    local line key value
    while IFS= read -r line || [ -n "$line" ]; do
      line=${line%$'\r'}
      line=${line#"${line%%[![:space:]]*}"}
      case "$line" in ''|'#'*) continue ;; esac
      case "$line" in *=*) ;; *) continue ;; esac
      key=${line%%=*}
      value=${line#*=}
      key=${key#"${key%%[![:space:]]*}"}
      key=${key%"${key##*[![:space:]]}"}
      value=${value#"${value%%[![:space:]]*}"}
      value=${value%"${value##*[![:space:]]}"}
      value=${value#\"}; value=${value%\"}
      value=${value#\'}; value=${value%\'}
      case "$key" in ''|*[!A-Za-z0-9_]*) continue ;; esac
      case "$key" in [0-9]*) continue ;; esac
      # Shell environment wins; the file only fills the gaps.
      if [ -z "${!key+x}" ]; then
        printf -v "$key" '%s' "$value"
        export "$key"
      elif [ -z "${!key}" ]; then
        printf -v "$key" '%s' "$value"
        export "$key"
      fi
    done < "$cfg"
  fi

  # Never read .env here (secrets guarantee). On the VPS itself, read non-secret domain from
  # /etc/teopard/provision.json when available; otherwise fall back to public project defaults.
  if [ -z "${DOMAIN:-}" ] && [ -f /etc/teopard/provision.json ]; then
    local stamped_domain
    stamped_domain=$(sed -n 's/.*"domain"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' /etc/teopard/provision.json | head -n 1 || true)
    [ -n "$stamped_domain" ] && DOMAIN=$stamped_domain
  fi

  VPS_HOST=${VPS_HOST:-174.138.24.111}
  VPS_USER=${VPS_USER:-root}
  if [ -z "${SSH_KEY:-}" ] && [ -f "${HOME:-}/.ssh/teopard_do" ]; then
    SSH_KEY="${HOME}/.ssh/teopard_do"
  fi
  SSH_KEY=${SSH_KEY:-}
  SSH_PORT=${SSH_PORT:-22}
  BE_DIR=${BE_DIR:-/opt/teopard_bot}
  FE_DIR=${FE_DIR:-/opt/teopard-bot-ui}
  SERVICE_BE=${SERVICE_BE:-teopard-bot}
  SERVICE_FE=${SERVICE_FE:-teopard-bot-ui}
  if [ -z "${DOMAIN:-}" ] && printf '%s' "$VPS_HOST" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$'; then
    DOMAIN="$(printf '%s' "$VPS_HOST" | tr '.' '-').nip.io"
  fi
  DOMAIN=${DOMAIN:-}
  # Extras (documented, all optional):
  APP_USER=${APP_USER:-teopard}          # service user that must own BE_DIR/FE_DIR
  BE_PORT=${BE_PORT:-8787}               # bot API loopback port (nginx /api/ target)
  FE_PORT=${FE_PORT:-3000}               # UI loopback port (nginx / target)
  INSTALL_BE_DEPS=${INSTALL_BE_DEPS:-0}  # 1 → run pip install -r requirements.txt remotely
  BE_PATHS=${BE_PATHS:-bot.py requirements.txt api core credentials execution scheduler storage streams trading prompts ops systemd scripts}

  BE_PATH_LIST=()
  # shellcheck disable=SC2206  # intentional word splitting of BE_PATHS
  BE_PATH_LIST=(${BE_PATHS})

  if [ -n "$SSH_KEY" ] && [ ! -f "$SSH_KEY" ]; then
    die "SSH_KEY points to a file that does not exist: $SSH_KEY"
  fi

  # Auto-detect when deploy.sh is invoked directly ON the target Linux VPS so it executes
  # locally instead of failing to ssh/scp back into itself.
  if [ "${FORCE_REMOTE:-0}" != "1" ] \
    && [ "$(uname -s 2>/dev/null || true)" = "Linux" ] \
    && command -v systemctl >/dev/null 2>&1 \
    && { [ -f "/etc/systemd/system/${SERVICE_BE}.service" ] || [ -f /etc/teopard/provision.json ]; }; then
    ON_VPS=1
    export PATH="/usr/local/bin:${HOME:-/root}/.bun/bin:$PATH"
  fi
}

require_host() {
  [ -n "$VPS_HOST" ] || die "VPS_HOST is not set. Put VPS_HOST=<ip-or-host> in .deploy.env or export it (see specifications/AD/deployment.md)."
}

require_domain() {
  [ -n "$DOMAIN" ] || die "DOMAIN is not set. The smoke checks need the public hostname, e.g. export DOMAIN=174-138-24-111.nip.io"
}

need_tools() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 || die "required tool not on PATH: $tool"
  done
}

# ──────────────────────────── ssh / scp wrappers ─────────────────────────────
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

ssh_target() { printf '%s@%s' "$VPS_USER" "$VPS_HOST"; }

ssh_run() {
  # ssh_run "<remote command>"
  if [ "$ON_VPS" -eq 1 ]; then
    print_cmd bash -c "$1"
    [ "$DRY_RUN" -eq 1 ] && return 0
    bash -c "$1"
    return $?
  fi
  print_cmd ssh "${SSH_OPTS[@]}" "$(ssh_target)" "$1"
  [ "$DRY_RUN" -eq 1 ] && return 0
  ssh "${SSH_OPTS[@]}" "$(ssh_target)" "$1"
}

ssh_capture() {
  # ssh_capture "<remote command>"  → stdout of the remote command
  # The command echo goes to STDERR, not stdout: callers capture stdout into a variable, and
  # printing the trace there made `svc_out` hold the echo line instead of the real answer.
  if [ "$ON_VPS" -eq 1 ]; then
    print_cmd bash -c "$1" >&2
    [ "$DRY_RUN" -eq 1 ] && return 0
    bash -c "$1"
    return $?
  fi
  print_cmd ssh "${SSH_OPTS[@]}" "$(ssh_target)" "$1" >&2
  [ "$DRY_RUN" -eq 1 ] && return 0
  ssh "${SSH_OPTS[@]}" "$(ssh_target)" "$1"
}

ssh_script() {
  # ssh_script <<EOF ... EOF   (script interpolated locally, then piped to bash -s)
  local script
  script=$(cat)
  if [ "$ON_VPS" -eq 1 ]; then
    printf '%s+%s bash -s <<'"'"'LOCAL_VPS'"'"'\n' "$C_INFO" "$C_OFF"
    printf '%s\n' "$script"
    printf 'LOCAL_VPS\n'
    [ "$DRY_RUN" -eq 1 ] && return 0
    printf '%s\n' "$script" | bash -s
    return $?
  fi
  printf '%s+%s ssh %s %s bash -s <<'"'"'REMOTE'"'"'\n' \
    "$C_INFO" "$C_OFF" "$(printf '%q ' "${SSH_OPTS[@]}")" "$(ssh_target)"
  printf '%s\n' "$script"
  printf 'REMOTE\n'
  [ "$DRY_RUN" -eq 1 ] && return 0
  printf '%s\n' "$script" | ssh "${SSH_OPTS[@]}" "$(ssh_target)" bash -s
}

scp_put() {
  # scp_put <local-file> <remote-path>
  if [ "$ON_VPS" -eq 1 ]; then
    print_cmd cp -f "$1" "$2"
    [ "$DRY_RUN" -eq 1 ] && return 0
    cp -f "$1" "$2"
    return $?
  fi
  print_cmd scp "${SCP_OPTS[@]}" "$1" "$(ssh_target):$2"
  [ "$DRY_RUN" -eq 1 ] && return 0
  scp "${SCP_OPTS[@]}" "$1" "$(ssh_target):$2"
}

# ────────────────────────── secret / archive guards ──────────────────────────
assert_no_secrets_in_archive() {
  local archive=$1 listing bad
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '%s+ verify archive is secret-free: %s%s\n' "$C_INFO" "$archive" "$C_OFF"
    return 0
  fi
  [ -f "$archive" ] || die "archive not found: $archive"
  local tar_local_opts=()
  if tar --version 2>/dev/null | grep -qi 'gnu'; then
    tar_local_opts+=(--force-local)
  fi
  listing=$(tar "${tar_local_opts[@]}" -tzf "$archive")
  [ -n "$listing" ] || die "archive is empty: $archive"

  # Any .env* member (except the public template) means secrets are about to
  # travel over the wire and land in a directory a web server can reach.
  bad=$(printf '%s\n' "$listing" \
    | grep -E '(^|/)\.env(\.[^/]*)?$' \
    | grep -vE '(^|/)\.env\.example$' || true)
  if [ -n "$bad" ]; then
    printf '%s\n' "$bad" >&2
    die "refusing to continue: archive contains .env-style files (above). Secrets are installed on the VPS by hand, never uploaded."
  fi

  # Same for runtime state and private keys — a bot.db in the archive would
  # shadow /data/bot.db on extract and take the live state with it.
  bad=$(printf '%s\n' "$listing" \
    | grep -E '\.(db|db-wal|db-shm|sqlite3|pem|key|p12|ppk)$' || true)
  if [ -n "$bad" ]; then
    printf '%s\n' "$bad" >&2
    die "refusing to continue: archive contains database or key files (above)."
  fi

  ok "archive verified secret-free ($(basename "$archive"), $(printf '%s\n' "$listing" | wc -l | tr -d ' ') members)"
}

# ──────────────────────────────── backend ────────────────────────────────────
build_backend_archive() {
  local archive=$1 present=() p
  for p in "${BE_PATH_LIST[@]}"; do
    if [ -e "$REPO_ROOT/$p" ]; then
      present+=("$p")
    else
      warn "backend path missing locally, skipped: $p"
    fi
  done
  [ "${#present[@]}" -gt 0 ] || die "none of the backend paths exist under $REPO_ROOT"

  local tar_local_opts=()
  if tar --version 2>/dev/null | grep -qi 'gnu'; then
    tar_local_opts+=(--force-local)
  fi

  # Explicit include list: no dots, no .env, no DB, no build output.
  run tar "${tar_local_opts[@]}" -czf "$archive" \
    --exclude='.env' \
    --exclude='.env.*' \
    --exclude='*.db' \
    --exclude='*.db-wal' \
    --exclude='*.db-shm' \
    --exclude='*.sqlite3' \
    --exclude='*.pem' \
    --exclude='*.key' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.pytest_cache' \
    --exclude='.venv' \
    --exclude='.git' \
    --exclude='htmlcov' \
    --exclude='.coverage' \
    --exclude='.commandcode' \
    --exclude='node_modules' \
    --exclude='miniapp' \
    -C "$REPO_ROOT" "${present[@]}"
}

deploy_be() {
  if [ "$ON_VPS" -eq 0 ]; then
    require_host
    need_tools tar scp ssh
  else
    need_tools tar
  fi
  log "backend: ${VPS_USER}@${VPS_HOST}:${BE_DIR} (plain source upload — no build)"

  local stamp archive remote_archive skip_extract=0
  stamp=$(date +%Y%m%d-%H%M%S)
  archive="$WORK_DIR/teopard-be-$stamp.tgz"
  remote_archive="/tmp/teopard-be-$stamp.tgz"

  if [ "$ON_VPS" -eq 1 ] && [ "$(cd -- "$REPO_ROOT" && pwd -P)" = "$(cd -- "$BE_DIR" 2>/dev/null && pwd -P || true)" ]; then
    skip_extract=1
    log "running directly inside ${BE_DIR} on VPS — skipping self-archive extract"
  else
    build_backend_archive "$archive"
    assert_no_secrets_in_archive "$archive"
    scp_put "$archive" "$remote_archive"
  fi

  ssh_script <<EOF
set -euo pipefail
install -d -m 750 '${BE_DIR}'
if [ '${skip_extract}' = '0' ]; then
  tar -xzf '${remote_archive}' -C '${BE_DIR}'
  rm -f '${remote_archive}'
fi
# Ownership follows the service user; .venv and .git are left untouched so venv & git pull stay clean.
if id -u '${APP_USER}' >/dev/null 2>&1; then
  find '${BE_DIR}' \( -path '${BE_DIR}/.venv' -o -path '${BE_DIR}/.git' \) -prune -o -exec chown '${APP_USER}:${APP_USER}' {} +
  find '${BE_DIR}' \( -path '${BE_DIR}/.venv' -o -path '${BE_DIR}/.git' \) -prune -o -type d -exec chmod 750 {} +
  find '${BE_DIR}' \( -path '${BE_DIR}/.venv' -o -path '${BE_DIR}/.git' \) -prune -o -type f ! -name '*.sh' -exec chmod 640 {} +
  find '${BE_DIR}' \( -path '${BE_DIR}/.venv' -o -path '${BE_DIR}/.git' \) -prune -o -type f -name '*.sh' -exec chmod 750 {} +
  if [ -f '${BE_DIR}/.env' ]; then chmod 600 '${BE_DIR}/.env'; fi
fi
if [ '${INSTALL_BE_DEPS}' = '1' ]; then
  '${BE_DIR}/.venv/bin/pip' install --disable-pip-version-check -r '${BE_DIR}/requirements.txt'
fi
systemctl restart '${SERVICE_BE}'
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if systemctl is-active --quiet '${SERVICE_BE}'; then break; fi
  sleep 1
done
systemctl is-active --quiet '${SERVICE_BE}'
echo "[be] ${SERVICE_BE} active, NRestarts=\$(systemctl show -p NRestarts --value '${SERVICE_BE}')"
EOF

  tail_backend_log
}

tail_backend_log() {
  local logs
  logs=$(ssh_capture "journalctl -u ${SERVICE_BE} -n 30 --no-pager 2>&1 || true") || logs=''
  printf '\n--- journalctl -u %s -n 30 ---\n%s\n---\n' "$SERVICE_BE" "$logs"
  if printf '%s' "$logs" | grep -qiE 'traceback|ModuleNotFoundError|ImportError'; then
    # Deliberately a warning: the deploy itself may be fine and the log window
    # may still hold lines from before the restart got to the new code.
    warn "backend log shows a traceback/import error. Inspect: ssh -p ${SSH_PORT} $(ssh_target) 'journalctl -u ${SERVICE_BE} -n 200 --no-pager'"
  fi
}

# ──────────────────────────────── frontend ───────────────────────────────────
build_fe() {
  local dir="$REPO_ROOT/miniapp"
  [ -d "$dir" ] || die "miniapp/ not found under $REPO_ROOT — miniapp IS the UI source of truth (new_ui is retired)."
  log "frontend: building locally in miniapp/ (the VPS must never build this)"
  if [ "$DRY_RUN" -eq 1 ]; then
    if command -v bun >/dev/null 2>&1; then
      printf '%s+%s %s\n' "$C_INFO" "$C_OFF" "( cd miniapp && rm -rf .output && bun install && bun run build )"
    else
      printf '%s+%s %s\n' "$C_INFO" "$C_OFF" "( cd miniapp && rm -rf .output && npm install --legacy-peer-deps && npm run build )"
    fi
    return 0
  fi
  rm -rf "$dir/.output"
  if command -v bun >/dev/null 2>&1; then
    ( cd "$dir" && bun install && bun run build ) || die "FE build FAILED — nothing was uploaded, the VPS still serves the previous .output"
  elif command -v npm >/dev/null 2>&1; then
    ( cd "$dir" && npm install --legacy-peer-deps && npm run build ) || die "FE build FAILED — nothing was uploaded, the VPS still serves the previous .output"
  else
    die "Neither 'bun' nor 'npm' is on PATH — install Bun or Node.js locally to build miniapp/."
  fi
  [ -d "$dir/.output/public/assets" ] || die "build finished but .output/public/assets is missing — unusable artifact, nothing uploaded"
  [ -f "$dir/.output/server/index.mjs" ] || die "build finished but .output/server/index.mjs is missing — unusable artifact, nothing uploaded"
  ok "build produced miniapp/.output"
}

assert_fe_consistency() {
  local out="$REPO_ROOT/miniapp/.output"
  local referenced available extra

  [ -d "$out/public/assets" ] || die "asset-hash check failed: $out/public/assets does not exist — run the build first"
  [ -d "$out/server" ] || die "asset-hash check failed: $out/server does not exist — run the build first"

  # The SSR bundle carries the client manifest: it is what decides WHICH hashed
  # entry file the served HTML will ask for. If that name is not in
  # .output/public/assets the browser gets a 404 for the app bundle → blank page.
  referenced=$(grep -rhoE '/assets/index-[A-Za-z0-9_.-]+\.js' "$out/server" \
    | sed 's#^/assets/##' | sort -u || true)
  available=$(find "$out/public/assets" -maxdepth 1 -type f -name 'index-*.js' -exec basename {} \; \
    | sort -u)

  if [ -z "$referenced" ]; then
    die "asset-hash check failed: no '/assets/index-*.js' reference found under .output/server — this does not look like a TanStack Start/nitro build. Nothing uploaded."
  fi
  if [ -z "$available" ]; then
    die "asset-hash check failed: .output/public/assets contains no index-*.js (only: $(find "$out/public/assets" -maxdepth 1 -type f -exec basename {} \; | head -n 5 | tr '\n' ' ')). Nothing uploaded."
  fi

  if [ "$referenced" != "$available" ]; then
    if printf '%s\n' "$available" | grep -qxF "$referenced"; then
      extra=$(printf '%s\n' "$available" | grep -vxF "$referenced" | tr '\n' ' ')
      warn "stale index-*.js left in .output/public/assets: $extra (the referenced bundle $referenced exists, continuing)"
    else
      {
        printf '  server bundle references: %s\n' "$(printf '%s ' $referenced)"
        printf '  present in assets/      : %s\n' "$(printf '%s ' $available)"
      } >&2
      die "asset-hash MISMATCH — the served HTML would ask for a bundle that is not in .output/public/assets (blank app). Nothing uploaded. Fix: rm -rf miniapp/.output && ( cd miniapp && npm run build )"
    fi
  fi

  ok "asset hash consistent: $(printf '%s ' $referenced)"
}

deploy_fe() {
  if [ "$ON_VPS" -eq 0 ]; then
    require_host
    need_tools tar scp ssh
  else
    need_tools tar
  fi
  log "frontend: ${VPS_USER}@${VPS_HOST}:${FE_DIR} (upload .output only)"
  build_fe
  [ "$DRY_RUN" -eq 1 ] || assert_fe_consistency

  local stamp archive remote_archive
  stamp=$(date +%Y%m%d-%H%M%S)
  archive="$WORK_DIR/teopard-fe-$stamp.tgz"
  remote_archive="/tmp/teopard-fe-$stamp.tgz"

  local tar_local_opts=()
  if tar --version 2>/dev/null | grep -qi 'gnu'; then
    tar_local_opts+=(--force-local)
  fi
  run tar "${tar_local_opts[@]}" -czf "$archive" -C "$REPO_ROOT/miniapp" .output
  assert_no_secrets_in_archive "$archive"
  scp_put "$archive" "$remote_archive"

  ssh_script <<EOF
set -euo pipefail
install -d -m 750 '${FE_DIR}'
# Keep exactly one generation for rollback (the box is small: no rotation history).
rm -rf '${FE_DIR}/.output.prev'
if [ -d '${FE_DIR}/.output' ]; then mv '${FE_DIR}/.output' '${FE_DIR}/.output.prev'; fi
rm -rf '${FE_DIR}/.output'
tar -xzf '${remote_archive}' -C '${FE_DIR}'
rm -f '${remote_archive}'
if id -u '${APP_USER}' >/dev/null 2>&1; then
  chown -R '${APP_USER}:${APP_USER}' '${FE_DIR}/.output'
fi
systemctl restart '${SERVICE_FE}'
code=''
for _ in 1 2 3 4 5 6 7 8 9 10; do
  code=\$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:${FE_PORT}/" 2>/dev/null || true)
  if [ "\$code" = '200' ]; then break; fi
  sleep 1
done
echo "[fe] http://127.0.0.1:${FE_PORT}/ -> \${code}"
if [ "\$code" != '200' ]; then
  journalctl -u '${SERVICE_FE}' -n 30 --no-pager || true
  exit 1
fi
asset=\$(curl -sS "http://127.0.0.1:${FE_PORT}/" 2>/dev/null | grep -oE '/assets/index-[A-Za-z0-9_.-]+\.js' | head -n 1 || true)
if [ -n "\$asset" ]; then
  acode=\$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:${FE_PORT}\${asset}" 2>/dev/null || true)
  echo "[fe] \${asset} -> \${acode}"
  if [ "\$acode" != '200' ]; then
    echo "[fe] asset-hash MISMATCH on the server: served HTML references \${asset} but that file is not in ${FE_DIR}/.output/public/assets" >&2
    exit 1
  fi
fi
EOF
}

# ──────────────────────────────── smoke checks ───────────────────────────────
http_code() {
  local code
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 "$1" 2>/dev/null) || code=000
  printf '%s' "${code:-000}"
}

verdict() {
  if [ "$1" = "$2" ]; then printf 'PASS'; else printf 'FAIL'; fi
}

record() {
  # record <name> <target> <expected> <got>
  local result
  result=$(verdict "$3" "$4")
  [ "$result" = 'PASS' ] || CHECK_FAILS=$((CHECK_FAILS + 1))
  CHECK_ROWS+=("$1|$2|$3|$4|$result")
}

print_check_table() {
  local row name target expect got result
  printf '\n%-14s %-58s %-8s %-8s %s\n' 'CHECK' 'TARGET' 'EXPECT' 'GOT' 'RESULT'
  printf '%s\n' '---------------------------------------------------------------------------------------------------------------'
  for row in "${CHECK_ROWS[@]}"; do
    IFS='|' read -r name target expect got result <<< "$row"
    printf '%-14s %-58s %-8s %-8s %s\n' "$name" "$target" "$expect" "$got" "$result"
  done
  printf '\n'
}

run_check() {
  require_domain
  if [ "$ON_VPS" -eq 0 ]; then
    require_host
    need_tools curl ssh
  else
    need_tools curl
  fi
  CHECK_ROWS=()
  CHECK_FAILS=0

  local base="https://$DOMAIN"

  if [ "$DRY_RUN" -eq 1 ]; then
    log "check: dry-run, commands that would run"
    printf '%s+%s curl -sS -o /dev/null -w '"'"'%%{http_code}'"'"' %s/\n' "$C_INFO" "$C_OFF" "$base"
    printf '%s+%s curl -sS -o /dev/null -w '"'"'%%{http_code}'"'"' %s/spot\n' "$C_INFO" "$C_OFF" "$base"
    printf '%s+%s curl -sS -o /dev/null -w '"'"'%%{http_code}'"'"' "%s/api/market?market=futures"\n' "$C_INFO" "$C_OFF" "$base"
    printf '%s+%s curl -sS -o /dev/null -w '"'"'%%{http_code}'"'"' %s/.env\n' "$C_INFO" "$C_OFF" "$base"
    printf '%s+%s curl -sS %s/   # extract /assets/index-*.js, then curl it\n' "$C_INFO" "$C_OFF" "$base"
    printf '%s+%s ssh %s %s systemctl is-active %s %s nginx\n' \
      "$C_INFO" "$C_OFF" "$(printf '%q ' "${SSH_OPTS[@]}")" "$(ssh_target)" "$SERVICE_BE" "$SERVICE_FE"
    return 0
  fi

  log "smoke checks against $base"

  record 'home' "GET $base/" '200' "$(http_code "$base/")"
  record 'spot' "GET $base/spot" '200' "$(http_code "$base/spot")"
  # No X-Telegram-Init-Data → the API must answer 401. A 404 here means nginx
  # `/api/` is proxying the UI (:3000) instead of the bot API (:8787).
  record 'api' "GET $base/api/market?market=futures" '401' \
    "$(http_code "$base/api/market?market=futures")"
  record 'secrets' "GET $base/.env" '403' "$(http_code "$base/.env")"

  # Failure mode (b): the HTML the browser gets must reference an asset that
  # actually answers 200 (hash match between the served HTML and .output).
  local html asset
  html=$(curl -sS --max-time 15 "$base/" 2>/dev/null || true)
  asset=$(printf '%s' "$html" | grep -oE '/assets/index-[A-Za-z0-9_.-]+\.js' | head -n 1 || true)
  if [ -z "$asset" ]; then
    record 'asset' "GET $base/ (entry bundle in HTML)" 'present' 'missing'
  else
    record 'asset' "GET $base$asset" '200' "$(http_code "$base$asset")"
  fi

  local svc_out
  svc_out=$(ssh_capture "systemctl is-active $SERVICE_BE $SERVICE_FE nginx 2>/dev/null || true") || svc_out=''
  record "svc:$SERVICE_BE" "systemctl is-active $SERVICE_BE" 'active' \
    "$(printf '%s\n' "$svc_out" | sed -n '1p' | tr -d '\r' | sed 's/^$/unknown/')"
  record "svc:$SERVICE_FE" "systemctl is-active $SERVICE_FE" 'active' \
    "$(printf '%s\n' "$svc_out" | sed -n '2p' | tr -d '\r' | sed 's/^$/unknown/')"
  record 'svc:nginx' 'systemctl is-active nginx' 'active' \
    "$(printf '%s\n' "$svc_out" | sed -n '3p' | tr -d '\r' | sed 's/^$/unknown/')"

  print_check_table
  if [ "$CHECK_FAILS" -gt 0 ]; then
    die "$CHECK_FAILS smoke check(s) FAILED — see specifications/AD/deployment.md → Failure modes"
  fi
  ok "all smoke checks passed"
}

# ─────────────────────────────────── main ────────────────────────────────────
cleanup() {
  if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
    rm -rf "$WORK_DIR"
  fi
}

parse_args() {
  local arg
  for arg in "$@"; do
    case "$arg" in
      be|fe|all|check) VERB=$arg ;;
      --dry-run) DRY_RUN=1 ;;
      -h|--help) usage; exit 0 ;;
      *) usage >&2; die "unknown argument: $arg" ;;
    esac
  done
  VERB=${VERB:-check}
}

main() {
  parse_args "$@"
  [ "$DRY_RUN" -eq 1 ] && warn "DRY RUN — nothing will be uploaded, restarted or checked"
  load_config
  build_ssh_opts

  WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/teopard-deploy.XXXXXX")
  trap cleanup EXIT

  case "$VERB" in
    be)
      deploy_be
      log "done: backend deployed"
      ;;
    fe)
      deploy_fe
      log "done: frontend deployed"
      ;;
    all)
      deploy_be
      deploy_fe
      run_check
      log "done: backend + frontend deployed and verified"
      ;;
    check)
      run_check
      ;;
    *)
      usage >&2
      die "unknown verb: $VERB"
      ;;
  esac
}

main "$@"
