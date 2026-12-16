#!/usr/bin/env bash
# =============================================================================
# Teopard — shared shell helpers for the provisioning scripts
#
#   scripts/bootstrap_vps.sh   (runs ON the VPS, as root)
#   scripts/provision.sh       (runs on the DEV machine, over ssh)
#
# both source this file:
#
#     . "$SCRIPT_DIR/lib/common.sh"
#
# Sourced, never executed. Provides: colours + logging, a dry-run aware command
# runner, tool/validator helpers, a retry loop, and `.env` helpers that never
# print a value.
#
# RULE OF THIS FILE: no side effects on source, no global state beyond the
# colour variables, and every mutating helper goes through run() so that
# `--dry-run` can never touch the box.
# =============================================================================
# shellcheck shell=bash

if [ -n "${TEOPARD_COMMON_SH:-}" ]; then
  return 0
fi
TEOPARD_COMMON_SH=1

DRY_RUN=${DRY_RUN:-0}

# ─────────────────────────────── output ──────────────────────────────────────
if [ -t 1 ]; then
  C_INFO=$'\033[1;34m'
  C_OK=$'\033[1;32m'
  C_WARN=$'\033[1;33m'
  C_ERR=$'\033[1;31m'
  C_DIM=$'\033[2m'
  C_OFF=$'\033[0m'
else
  C_INFO=''
  C_OK=''
  C_WARN=''
  C_ERR=''
  C_DIM=''
  C_OFF=''
fi

log()  { printf '%s==>%s %s\n' "$C_INFO" "$C_OFF" "$*"; }
ok()   { printf '%s  ok%s %s\n' "$C_OK" "$C_OFF" "$*"; }
warn() { printf '%s[warn]%s %s\n' "$C_WARN" "$C_OFF" "$*" >&2; }
die()  { printf '%s[fail]%s %s\n' "$C_ERR" "$C_OFF" "$*" >&2; exit 1; }
note() { printf '%s     %s%s\n' "$C_DIM" "$*" "$C_OFF"; }
step() { printf '\n%s── %s ──%s\n' "$C_INFO" "$*" "$C_OFF"; }

# ─────────────────────────── command runner ──────────────────────────────────
print_cmd() { printf '%s+%s %s\n' "$C_INFO" "$C_OFF" "$(printf '%q ' "$@")"; }

# run <cmd...> — print, then execute unless --dry-run.
run() {
  print_cmd "$@"
  [ "$DRY_RUN" -eq 1 ] && return 0
  "$@"
}

# run_shell "<shell string>" — for pipelines/redirects that must stay readable.
run_shell() {
  print_cmd bash -c "$1"
  [ "$DRY_RUN" -eq 1 ] && return 0
  bash -c "$1"
}

# run_as <user> <cmd...> — execute as another (service) account.
run_as() {
  local user=$1
  shift
  run sudo -u "$user" -- "$@"
}

# require_cmd <cmd...> — fail early with an actionable message.
require_cmd() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 \
      || die "required command not found on PATH: $tool"
  done
}

# retry <attempts> <sleep-seconds> <cmd...>
retry() {
  local attempts=$1
  local pause=$2
  shift 2
  local n=1
  while :; do
    if "$@"; then
      return 0
    fi
    if [ "$n" -ge "$attempts" ]; then
      return 1
    fi
    warn "attempt $n/$attempts failed: $(printf '%q ' "$@")— retrying in ${pause}s"
    sleep "$pause"
    n=$((n + 1))
  done
}

# write_text_file <path> <mode> <content> — dry-run safe; used for
# /etc/nginx/sites-available/… and /etc/teopard/provision.json.
write_text_file() {
  local path=$1
  local mode=$2
  local content=$3
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '%s+ cat > %s <<'"'"'EOF'"'"'%s   (mode %s)\n%s\nEOF\n' \
      "$C_INFO" "$path" "$C_OFF" "$mode" "$content"
    return 0
  fi
  printf '%s\n' "$content" > "$path"
  chmod "$mode" "$path"
}

# ───────────────────────────── validators ────────────────────────────────────
is_ipv4() {
  printf '%s' "${1:-}" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$'
}

is_domain_name() {
  printf '%s' "${1:-}" \
    | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$'
}

# 203.0.113.7 → 203-0-113-7 (the nip.io form, no DNS setup needed)
ip_to_nip_label() { printf '%s' "${1:-}" | tr '.' '-'; }

json_escape() { printf '%s' "${1:-}" | tr -d '\n\r' | sed 's/["\\]/_/g'; }

# ─────────────────────────────── .env helpers ────────────────────────────────
# These read/write KEY=value files. They NEVER print a value: callers either
# consume the value into a variable or ask for the presence report below.

# env_get <file> <KEY> — print the value (empty when unset). Do not log it.
env_get() {
  local file=$1
  local key=$2
  local line value
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line=${line%$'\r'}
    line=${line#"${line%%[![:space:]]*}"}
    case "$line" in ''|'#'*) continue ;; esac
    # Accept a shell-style "export KEY=value" too: people hand-write these files.
    case "$line" in
      'export '*)
        line=${line#export }
        line=${line#"${line%%[![:space:]]*}"}
        ;;
    esac
    case "$line" in "$key"=*) ;; *) continue ;; esac
    value=${line#*=}
    value=${value#"${value%%[![:space:]]*}"}
    value=${value%"${value##*[![:space:]]}"}
    value=${value#\"}; value=${value%\"}
    value=${value#\'}; value=${value%\'}
    printf '%s' "$value"
    return 0
  done < "$file"
  return 0
}

# env_set <file> <KEY> <VALUE> — replace the KEY= line in place, or append it.
# The value travels through the environment of awk (ENVIRON), never through
# argv, so it cannot be read out of `ps` and is not escape-mangled by awk -v.
# Comments, blank lines and every other key are preserved.
env_set() {
  local file=$1
  local key=$2
  local value=$3
  local tmp
  tmp=$(mktemp "${file}.XXXXXX")
  TEOPARD_ENV_KEY=$key TEOPARD_ENV_VALUE=$value awk '
    BEGIN { k = ENVIRON["TEOPARD_ENV_KEY"]; v = ENVIRON["TEOPARD_ENV_VALUE"]; seen = 0 }
    index($0, k "=") == 1 { print k "=" v; seen = 1; next }
    { print }
    END { if (!seen) print k "=" v }
  ' "$file" > "$tmp"
  cat "$tmp" > "$file"
  rm -f "$tmp"
  chmod 600 "$file"
}

# env_report <file> <KEY...> — names only: `set` or `(empty)`. Never a value.
env_report() {
  local file=$1
  shift
  local key
  for key in "$@"; do
    if [ -n "$(env_get "$file" "$key")" ]; then
      printf '     %-26s set\n' "$key"
    else
      printf '     %-26s (empty)\n' "$key"
    fi
  done
}

# prompt_secret <VARNAME> <prompt> — hidden input when stdin is a TTY.
prompt_secret() {
  local __var=$1
  local prompt=$2
  local value=''
  printf '%s: ' "$prompt" >&2
  if [ -t 0 ]; then
    IFS= read -r -s value || true
    printf '\n' >&2
  else
    IFS= read -r value || true
  fi
  printf -v "$__var" '%s' "$value"
}
