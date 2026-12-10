#!/bin/bash
# Ansible managed source: roles/dotfiles/files/laptop-auto-apply.sh (deployed as ~/.local/bin/laptop-auto-apply).
#
# Opt-in (auto_apply_enabled): keeps the main laptop-setup checkout on origin/main and applies the low-risk chunks
# that main changed, so no-sudo applies do not wait on someone remembering them. A user timer (launchd agent on
# macOS) runs it every few hours, never with a terminal:
#   1. take a lock; skip, with the reason logged, when the checkout is not the main worktree on main tracking
#      origin/main over HTTPS, has tracked changes or files the Ansible wrapper would refuse, or another
#      make pull, Ansible or vault run is active
#   2. make pull (fast-forward only); HEAD must then equal origin/main: local commits are never applied
#   3. make state JSON=1; each DIRTY or PENDING chunk on the allowlist gets
#      make apply CHUNK=x NOKEY=1 NOSUDO=1 (no vault key, no sudo), then make verify CHUNK=x
# A chunk is tried at most once per commit and config.yml, so a check an apply cannot fix does not repeat it.
# Unlike laptop-agent-config-sync this runs code fetched from main (docs/auto-updates.md weighs that).
#
# Files, in ~/.config/laptop-setup/auto-apply (Claude sessions cannot write there):
#   auto-apply.conf  checkout=<main worktree>, chunks=<allowlist> (written by the dotfiles role)
#   status           one line: ok|failed|skipped|error <UTC time> <HEAD> <detail>
#   attempted        "<chunk> <HEAD> <config.yml blob>" per chunk last applied
#   lock
# Each apply's output: ${XDG_STATE_HOME:-~/.local/state}/laptop-setup/auto-apply/<chunk>.log (last run only).
set -u
umask 077

base="${LAPTOP_AUTO_APPLY_DIR:-$HOME/.config/laptop-setup/auto-apply}"
state_base="${XDG_STATE_HOME:-$HOME/.local/state}"
case "$state_base" in /*) ;; *) state_base="$HOME/.local/state" ;; esac
out_dir="${LAPTOP_AUTO_APPLY_OUT:-$state_base/laptop-setup/auto-apply}"
status_file="$base/status"
attempted="$base/attempted"
# Chunks that may ever run unattended: low risk, no terminal confirmation, nothing that needs a key touch to work
# (repos and ssh_client clone or pin over SSH). auto_apply_chunks picks from these.
permitted=" dotfiles agents desktop packages distrobox "
apply_timeout="${LAPTOP_AUTO_APPLY_TIMEOUT:-3600}"

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
log() { printf '%s laptop-auto-apply: %s\n' "$(now)" "$*"; }
head_sha='-'
write_status() { # state detail
  [ -d "$base" ] || return 0
  local tmp
  tmp=$(mktemp "$base/.status.XXXXXX") || return 0
  printf '%s %s %s %s\n' "$1" "$(now)" "$head_sha" "$2" > "$tmp" && mv -f "$tmp" "$status_file"
}
finish() { # state detail: log, record and exit (0 for ok and skipped)
  log "$1: $2"
  write_status "$1" "$2"
  case "$1" in ok|skipped) exit 0 ;; *) exit 1 ;; esac
}

# Nothing here may wait for a person: no terminal, no pagers, no credential or sudo prompts.
exec < /dev/null
export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false SSH_ASKPASS=/bin/false SUDO_ASKPASS=/bin/false GIT_PAGER=cat PAGER=cat
unset NOKEY NOSUDO CHUNK

[ -d "$base" ] || { log "no $base: turn on auto_apply_enabled and run make apply CHUNK=dotfiles NOSUDO=1"; exit 1; }
conf="$base/auto-apply.conf"
[ -f "$conf" ] || finish error "no $conf; run make apply CHUNK=dotfiles NOSUDO=1"
checkout='' chunks=''
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    ''|'#'*) ;;
    checkout=*) checkout=${line#checkout=} ;;
    chunks=*) chunks=${line#chunks=} ;;
    *) finish error "unknown line in auto-apply.conf: $line" ;;
  esac
done < "$conf"
case "$checkout" in /*) ;; *) finish error "auto-apply.conf checkout must be an absolute path" ;; esac
[ -n "$chunks" ] || finish error "auto-apply.conf lists no chunks"
for chunk in $chunks; do
  case "$permitted" in
    *" $chunk "*) ;;
    *) finish error "refusing chunk $chunk: only$permitted may run unattended" ;;
  esac
done

lock="$base/lock"
if ! mkdir "$lock" 2>/dev/null; then
  # A lock older than the longest run (every apply timing out) is from a run that died
  if [ -n "$(find "$lock" -maxdepth 0 -mmin +360 2>/dev/null)" ]; then
    rmdir "$lock" && mkdir "$lock" || finish skipped "cannot take $lock"
  else
    log "skipped: another run holds $lock"
    exit 0
  fi
fi
trap 'rmdir "$lock" 2>/dev/null || true' EXIT
trap 'exit 1' INT TERM HUP

cd "$checkout" 2>/dev/null || finish error "cannot enter $checkout"
git_dir=$(git rev-parse --path-format=absolute --git-dir 2>/dev/null) || finish error "$checkout is not a git checkout"
common_dir=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || finish error "cannot read $checkout"
[ "$git_dir" = "$common_dir" ] || finish skipped "$checkout is a linked worktree, not the main checkout"
[ "$(git rev-parse --show-toplevel 2>/dev/null)" = "$(pwd -P)" ] || finish error "$checkout is not the top of its checkout"
head_sha=$(git rev-parse --short=8 HEAD 2>/dev/null || echo -)
[ -x .venv/bin/python3 ] || finish skipped "no .venv in $checkout yet (make bootstrap)"

branch=$(git symbolic-ref --quiet --short HEAD 2>/dev/null)
[ "$branch" = main ] || finish skipped "checkout is on ${branch:-a detached HEAD}, not main"
upstream=$(git rev-parse --abbrev-ref '@{u}' 2>/dev/null)
[ "$upstream" = origin/main ] || finish skipped "main tracks ${upstream:-nothing}, not origin/main"
# An SSH remote would wait for a security key touch on fetch
url=$(git remote get-url origin 2>/dev/null)
case "$url" in
  https://*|file://*) ;;
  *) finish skipped "origin is not an HTTPS URL (a fetch over SSH can wait on a key touch)" ;;
esac

# The checks the Ansible wrapper makes (scripts/verify-ansible-args.sh): without a terminal it refuses tracked changes,
# untracked files and ignored files outside its allowlist, so skip here with the reason instead of failing there.
checkout_clean() {
  local tracked untracked refused rc
  tracked=$(git status --porcelain --untracked-files=no 2>/dev/null | cut -c4- | head -n 5)
  [ -z "$tracked" ] || { echo "tracked changes: $(printf '%s' "$tracked" | tr '\n' ' ')"; return 1; }
  untracked=$(git ls-files --others --exclude-standard 2>/dev/null | head -n 5)
  [ -z "$untracked" ] || { echo "untracked files: $(printf '%s' "$untracked" | tr '\n' ' ')"; return 1; }
  refused=$(.venv/bin/python3 -I -S scripts/parse-config.py --vars-files --mode provision --remove-bytecode \
    --inventory "$checkout/inventory" 2>&1) && rc=0 || rc=$?
  [ "$rc" -eq 0 ] || { echo "files the Ansible wrapper refuses: $(printf '%s' "$refused" | head -n 5 | tr '\n' ' ')"; return 1; }
}
if ! reason=$(checkout_clean); then finish skipped "$reason"; fi

# Another provisioning, pull or vault run in any checkout of this user (syntax checks and task listings aside)
busy=$(ps -U "$(id -u)" -o command= 2>/dev/null \
  | grep -E '(ansible-playbook|ansible-vault|verify-ansible-args\.sh|scripts/pull\.sh|vault-shared\.sh)' \
  | grep -Ev -- '--syntax-check|--list-tasks|--list-hosts|--list-tags|grep -E' | head -n 1)
[ -z "$busy" ] || finish skipped "another run is active: ${busy:0:120}"

log "pulling $checkout (main at $head_sha)"
if ! pull_out=$(make --no-print-directory pull 2>&1); then
  printf '%s\n' "$pull_out"
  finish error "make pull failed: $(printf '%s' "$pull_out" | tail -n 1)"
fi
[ -z "$pull_out" ] || printf '%s\n' "$pull_out"
head=$(git rev-parse HEAD) || finish error "cannot read HEAD"
head_sha=${head%"${head#????????}"}
# Only reviewed, CI-checked main: never local commits that are not on origin/main
[ "$head" = "$(git rev-parse --verify --quiet refs/remotes/origin/main)" ] \
  || finish skipped "main has local commits not on origin/main"
if ! reason=$(checkout_clean); then finish skipped "after the pull: $reason"; fi
config_blob=$(git hash-object --no-filters config.yml 2>/dev/null || echo none)

mkdir -p "$out_dir" || finish error "cannot create $out_dir"
state_json="$out_dir/state.json"
if ! make --no-print-directory state JSON=1 > "$state_json" 2> "$out_dir/state.err"; then
  finish error "make state failed: $(tail -n 1 "$out_dir/state.err")"
fi
# "<chunk> <state> <number of checks>" for every chunk
rows=$(.venv/bin/python3 -I -c '
import json, sys
for row in json.load(open(sys.argv[1], encoding="utf-8"))["chunks"]:
    print(row["name"], row["state"], len(row.get("checks") or {}))
' "$state_json") || finish error "cannot read make state JSON"

applied='' failed='' verify_failed='' retried='' due=0
for chunk in $chunks; do
  row=$(printf '%s\n' "$rows" | grep -E "^$chunk " | head -n 1)
  set -- $row
  state=${2:-missing} checks=${3:-0}
  case "$state" in DIRTY|PENDING) ;; *) continue ;; esac
  due=$((due + 1))
  key="$chunk $head $config_blob"
  if [ -f "$attempted" ] && grep -qxF -e "$key" "$attempted"; then
    log "$chunk is $state but was applied at this commit and config.yml already; skipping it until either changes"
    retried="$retried $chunk"
    continue
  fi
  log "$chunk is $state: make apply CHUNK=$chunk NOKEY=1 NOSUDO=1 (output: $out_dir/$chunk.log)"
  runner=''
  command -v timeout >/dev/null 2>&1 && runner="timeout $apply_timeout"
  $runner make --no-print-directory apply CHUNK="$chunk" NOKEY=1 NOSUDO=1 QUIET=1 > "$out_dir/$chunk.log" 2>&1
  rc=$?
  { [ -f "$attempted" ] && grep -v -E "^$chunk " "$attempted"; printf '%s\n' "$key"; } > "$attempted.tmp" \
    && mv -f "$attempted.tmp" "$attempted"
  if [ "$rc" -ne 0 ]; then
    log "$chunk: apply failed (exit $rc): $(tail -n 1 "$out_dir/$chunk.log")"
    failed="$failed $chunk"
    continue
  fi
  applied="$applied $chunk"
  if [ "$checks" -eq 0 ]; then
    log "$chunk: applied; it has no smoke check here"
    continue
  fi
  if make --no-print-directory verify CHUNK="$chunk" >> "$out_dir/$chunk.log" 2>&1; then
    log "$chunk: applied and verified"
  else
    log "$chunk: applied, but make verify CHUNK=$chunk failed (see $out_dir/$chunk.log)"
    verify_failed="$verify_failed $chunk"
  fi
done

detail="applied:${applied:- none}"
[ -z "$failed" ] || detail="$detail; apply failed:$failed"
[ -z "$verify_failed" ] || detail="$detail; verify failed:$verify_failed"
[ -z "$retried" ] || detail="$detail; still due after an apply at this commit:$retried"
[ "$due" -gt 0 ] || detail="nothing due on the allowlist ($chunks)"
if [ -n "$failed$verify_failed" ]; then finish failed "$detail"; fi
finish ok "$detail"
