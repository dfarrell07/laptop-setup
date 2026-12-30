#!/bin/bash
# Ansible managed source: roles/dotfiles/files/laptop-auto-apply.sh (deployed as ~/.local/bin/laptop-auto-apply).
#
# Opt-in (auto_apply_enabled): keeps the main laptop-setup checkout on origin/main and applies the low-risk chunks
# that main changed, so no-sudo applies do not wait on someone remembering them. A user timer (launchd agent on
# macOS) runs it every few hours, never with a terminal:
#   1. take a lock; skip, with the reason logged, when the checkout is not the main worktree on main tracking the
#      expected origin URL, has tracked changes or files the Ansible wrapper would refuse, or another make pull,
#      Ansible or vault run is active
#   2. git fetch origin main; HEAD must be an ancestor of origin/main before any code from the checkout runs, and
#      equal to it after make pull (fast-forward only): local commits are never applied. What the commit does not
#      cover: the checkout's .venv, config.yml and .git/config (the job's own git calls run with hooks and fsmonitor
#      off, make pull's do not)
#   3. make state JSON=1; each DIRTY or PENDING chunk on the allowlist gets
#      make apply CHUNK=x NOKEY=1 NOSUDO=1 (no vault key, no sudo), then make verify CHUNK=x, each after
#      checking again that the checkout has not moved and nothing else started
# A chunk is tried at most once per commit and config.yml; a failed try (failed or timed-out verify too) is reported
# until main or config.yml changes, and retried after a day (a timed-out apply is not recorded, so the next run
# retries it); a chunk still due after a verified apply is reported as failed. A verify whose only non-passing
# checks say "(needs sudo)" for a chunk with root tasks pending is root-pending, the owner's step, not a failure.
# A verify that ran every check with WARN as the only non-passing result is not a failure. If every WARN ends in
# " (owner step)" (the smoke check's mark for a warning only the owner can clear) the chunk is warned: applied, the
# checks named in "verify warnings:", also on later runs while make state has it due for nothing but those. Any other
# WARN, whatever it says, leaves the chunk not applied: "verify warned:", run status warned, retried after a day.
# Unlike laptop-agent-config-sync this runs code fetched from main (docs/auto-updates.md weighs that).
#
# Files, in ~/.config/laptop-setup/auto-apply (Claude sessions cannot write there):
#   auto-apply.conf  checkout=<main worktree>, origin=<expected origin URL>, chunks=<allowlist> (from the dotfiles role)
#   status           one line: ok|warned|failed|skipped|error <UTC time> <HEAD> <detail> (the last finished run; a run that
#                    finds the lock held changes nothing)
#   attempted        "<chunk> <HEAD> <config.yml blob> <ok|owner-warned|root-pending|verify-warned|failed|verify-failed> <epoch>" per chunk last tried
#   last-ok          touched by each ok run (the auto-apply smoke check warns when it is two days old)
#   lock             a directory holding the owner's token ("<pid> <time>"); held only while that pid runs this script,
#                    else the next run takes it over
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
apply_timeout="${LAPTOP_AUTO_APPLY_TIMEOUT:-3600}"     # each make apply
step_timeout="${LAPTOP_AUTO_APPLY_STEP_TIMEOUT:-900}"  # git fetch, make pull, make state, each make verify
# The whole run: no apply starts unless it and its verify fit (the systemd unit's TimeoutStartSec covers this)
run_budget="${LAPTOP_AUTO_APPLY_BUDGET:-14400}"
started=$SECONDS
retry_after="${LAPTOP_AUTO_APPLY_RETRY_AFTER:-86400}"  # seconds before a failed chunk is tried again at one commit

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
  case "$1" in ok|warned|skipped) exit 0 ;; *) exit 1 ;; esac
}
# Runs a command with a time limit: GNU timeout (Linux, Homebrew coreutils) or, the macOS fallback, perl. Either
# leads a process group of its own holding the command, ends all of it at the deadline (exit 124), and outlives a
# kill of the job's group, so the deadline still holds. It execs: run it in the background or a subshell.
limited() { # seconds command...
  local seconds=$1
  shift
  if command -v timeout >/dev/null 2>&1; then
    exec timeout -k 30 "$seconds" "$@"
  elif [ -x /usr/bin/perl ]; then
    exec /usr/bin/perl -e '
      use POSIX ":sys_wait_h";
      my $seconds = shift;
      setpgrp(0, 0);
      my $pid = fork() // exit 125;
      if (!$pid) { exec { $ARGV[0] } @ARGV or exit 127; }
      my $end = sub {  # TERM the group (perl aside), then KILL it, perl too, if the command outlasts the grace
        my $code = shift;
        alarm 0;
        $SIG{TERM} = "IGNORE";
        kill "TERM", -$$;
        # -1: the main waitpid reaped it before this handler ran (perl runs handlers between ops; on Linux a wait4
        # woken by the signal reaps an exited child instead of returning EINTR)
        for (1 .. 30) { last if waitpid($pid, WNOHANG) != 0; sleep 1; }
        kill "KILL", -$$ if kill 0, $pid;
        exit $code;
      };
      $SIG{ALRM} = sub { $end->(124) };
      $SIG{TERM} = sub { $end->(143) };
      alarm $seconds;
      waitpid($pid, 0);
      exit($? & 127 ? 128 + ($? & 127) : $? >> 8);' "$seconds" "$@"
  else
    exec "$@"
  fi
}
# limited in the background: bash runs a trap only once its foreground child exits, so a stop signal waiting on a
# long apply would leave it running. The trap ends the child's group (stop_child) at once instead.
child=''
run_limited() { # seconds command...
  local rc
  limited "$@" &
  child=$!
  wait "$child"
  rc=$?
  child=''
  return "$rc"
}
stop_child() {
  [ -n "$child" ] || return 0
  kill -TERM -- "-$child" 2>/dev/null || kill -TERM "$child" 2>/dev/null
  local i=0
  while [ "$i" -lt 30 ] && kill -0 "$child" 2>/dev/null; do sleep 1; i=$((i + 1)); done
  kill -KILL -- "-$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null
  child=''
}
timed_out() { case "$1" in 124|137|142) return 0 ;; *) return 1 ;; esac; }

# Nothing here may wait for a person: no terminal, no pagers, no credential or sudo prompts, no stalled transfer.
exec < /dev/null
export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false SSH_ASKPASS=/bin/false SUDO_ASKPASS=/bin/false GIT_PAGER=cat PAGER=cat
export GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60
# Marks the run: the dotfiles role then leaves this job's own launchd registration alone (a bootout would end the
# run), and the auto-apply smoke check does not judge the run in progress by the last one
export LAPTOP_AUTO_APPLY_RUNNING=1
unset NOKEY NOSUDO CHUNK
# The checkout's .git/config is local, not reviewed code: no fsmonitor, hook or credential helper program from it runs
# in the job's git (the origin is public https, so no credential is ever needed and none may raise a GUI prompt)
git() { command git -c core.fsmonitor=false -c core.hooksPath=/dev/null -c credential.helper= "$@"; }

[ -d "$base" ] || { log "no $base: turn on auto_apply_enabled and run make apply CHUNK=dotfiles NOSUDO=1"; exit 1; }
conf="$base/auto-apply.conf"
[ -f "$conf" ] || finish error "no $conf; run make apply CHUNK=dotfiles NOSUDO=1"
checkout='' chunks='' origin_want=''
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    ''|'#'*) ;;
    checkout=*) checkout=${line#checkout=} ;;
    origin=*) origin_want=${line#origin=} ;;
    chunks=*) chunks=${line#chunks=} ;;
    *) finish error "unknown line in auto-apply.conf: $line" ;;
  esac
done < "$conf"
case "$checkout" in /*) ;; *) finish error "auto-apply.conf checkout must be an absolute path" ;; esac
# An SSH remote would wait for a security key touch on fetch
case "$origin_want" in
  https://*|file:///*) ;;
  *) finish error "auto-apply.conf origin must be an https:// or file:/// URL" ;;
esac
[ -n "$chunks" ] || finish error "auto-apply.conf lists no chunks"
for chunk in $chunks; do
  case "$permitted" in
    *" $chunk "*) ;;
    *) finish error "refusing chunk $chunk: only$permitted may run unattended" ;;
  esac
done

# The lock directory holds this run's token: only the holder removes it. A holder counts only while its pid is alive
# and runs this script (scripts/verify-ansible-args.sh judges it the same way); a dead one, or a pid since reused by
# another program, is taken over.
lock="$base/lock"
token="$$ $(now)"
take_lock() { mkdir "$lock" 2>/dev/null && printf '%s\n' "$token" > "$lock/owner"; }
lock_live() { # owner line
  local pid=${1%% *}
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  kill -0 "$pid" 2>/dev/null || return 1
  case "$(ps -p "$pid" -o command= 2>/dev/null)" in *laptop-auto-apply*) return 0 ;; *) return 1 ;; esac
}
release_lock() {
  [ "$(cat "$lock/owner" 2>/dev/null)" = "$token" ] || return 0
  rm -f "$lock/owner"
  rmdir "$lock" 2>/dev/null || true
}
if ! take_lock; then
  holder=$(cat "$lock/owner" 2>/dev/null)
  # A run between its mkdir and writing the owner
  if [ -z "$holder" ] && [ -z "$(find "$lock" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
    log "skipped: another run is taking $lock"
    exit 0
  fi
  if lock_live "$holder"; then
    log "skipped: another run holds $lock ($holder)"
    exit 0
  fi
  # Take it over: of runs racing here one rename wins; one that moved a lock other than the stale one puts it back
  stale="$lock.stale.$$"
  mv "$lock" "$stale" 2>/dev/null || { log "skipped: another run took $lock"; exit 0; }
  if [ "$(cat "$stale/owner" 2>/dev/null)" != "$holder" ]; then
    [ -e "$lock" ] || mv "$stale" "$lock" 2>/dev/null
    log "skipped: another run took $lock"
    exit 0
  fi
  log "taking over the lock of a run that is gone: ${holder:-no owner}"
  rm -f "$stale/owner"
  rmdir "$stale" 2>/dev/null
  take_lock || { log "skipped: another run took $lock"; exit 0; }
fi
trap 'release_lock' EXIT
trap 'stop_child; finish error "stopped by a signal"' INT TERM HUP

cd "$checkout" 2>/dev/null || finish error "cannot enter $checkout"
checkout_real=$(pwd -P)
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
url_key() { local url=${1%/}; printf '%s' "${url%.git}"; }
url=$(git remote get-url origin 2>/dev/null)
[ "$(url_key "$url")" = "$(url_key "$origin_want")" ] || finish skipped "origin is ${url:-unset}, not $origin_want"

# git only: what a fetch and the ancestry check need
git_clean() {
  local hidden tracked untracked
  # git status does not show changes to files marked skip-worktree (S) or assume-unchanged (lower case): only the
  # encrypted vault may be (make vault-init marks it)
  hidden=$(git ls-files -v 2>/dev/null) || { echo "git inspection failed: ls-files -v"; return 1; }
  hidden=$(printf '%s\n' "$hidden" | grep -E '^([a-z]|S) ' | cut -c3- | grep -vx 'secrets/vault.yml' | head -n 5)
  [ -z "$hidden" ] || { echo "files git does not check for changes: $(printf '%s' "$hidden" | tr '\n' ' ')"; return 1; }
  tracked=$(git status --porcelain --untracked-files=no 2>/dev/null) || { echo "git inspection failed: status"; return 1; }
  tracked=$(printf '%s\n' "$tracked" | cut -c4- | head -n 5)
  [ -z "$tracked" ] || { echo "tracked changes: $(printf '%s' "$tracked" | tr '\n' ' ')"; return 1; }
  untracked=$(git ls-files --others --exclude-standard 2>/dev/null) || { echo "git inspection failed: ls-files --others"; return 1; }
  # The empty lock Fedora's toolbox leaves in the working directory: the wrapper allows it too (parse-config.py)
  if [ ! -L toolbox ] && [ ! -L toolbox/migrate.lock ] && [ -f toolbox/migrate.lock ] && [ ! -s toolbox/migrate.lock ]; then
    untracked=$(printf '%s' "$untracked" | grep -vx 'toolbox/migrate.lock')
  fi
  untracked=$(printf '%s' "$untracked" | head -n 5)
  [ -z "$untracked" ] || { echo "untracked files: $(printf '%s' "$untracked" | tr '\n' ' ')"; return 1; }
}
# The checks the Ansible wrapper makes (scripts/verify-ansible-args.sh): without a terminal it refuses tracked changes,
# untracked files and ignored files outside its allowlist, so skip here with the reason instead of failing there.
# Runs the checkout's parse-config.py: only once HEAD is known to be on origin/main.
checkout_clean() {
  local refused rc
  git_clean || return 1
  refused=$(.venv/bin/python3 -I -S scripts/parse-config.py --vars-files --mode provision --remove-bytecode \
    --inventory "$checkout/inventory" 2>&1) && rc=0 || rc=$?
  [ "$rc" -eq 0 ] || { echo "files the Ansible wrapper refuses: $(printf '%s' "$refused" | head -n 5 | tr '\n' ' ')"; return 1; }
}
# A process's working directory, or nothing
cwd_of() {
  if [ -d "/proc/$1" ]; then
    readlink "/proc/$1/cwd" 2>/dev/null
  else
    # macOS keeps lsof in /usr/sbin, which a stripped PATH may lack
    PATH="$PATH:/usr/sbin:/sbin" lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1
  fi
}
# Another provisioning, pull or vault run in this checkout (syntax checks and task listings aside): one that names a
# path in it or runs from it. Ansible tests in other checkouts and temporary directories do not count.
not_busy() {
  local pid command dir
  while read -r pid command; do
    case "$command" in *"$checkout_real/"*|*"$checkout/"*) ;; *)
      dir=$(cwd_of "$pid")
      case "$dir/" in "$checkout_real/"*|"$checkout/"*) ;; *) continue ;; esac ;;
    esac
    echo "another run is active: ${command:0:120}"
    return 1
  done < <(ps -U "$(id -u)" -o pid=,command= 2>/dev/null \
    | grep -E '(ansible-playbook|ansible-vault|verify-ansible-args\.sh|scripts/pull\.sh|vault-shared\.sh)' \
    | grep -Ev -- '--syntax-check|--list-tasks|--list-hosts|--list-tags|grep -E')
  return 0
}

if ! reason=$(git_clean); then finish skipped "$reason"; fi
mkdir -p "$out_dir" || finish error "cannot create $out_dir"
log "fetching origin main (main at $head_sha)"
# an explicit refspec, so a custom remote.origin.fetch cannot leave origin/main stale
run_limited "$step_timeout" git -c core.fsmonitor=false -c core.hooksPath=/dev/null -c credential.helper= \
  fetch -q --no-tags origin +refs/heads/main:refs/remotes/origin/main > "$out_dir/fetch.log" 2>&1
rc=$?
if [ "$rc" -ne 0 ]; then
  timed_out "$rc" && finish error "git fetch origin main timed out after ${step_timeout}s"
  finish error "git fetch origin main failed: $(tail -n 1 "$out_dir/fetch.log")"
fi
# Before anything from the checkout runs (parse-config.py, make pull): it must be code that was on origin/main
git merge-base --is-ancestor HEAD refs/remotes/origin/main 2>/dev/null \
  || finish skipped "main has local commits not on origin/main"
if ! reason=$(checkout_clean); then finish skipped "$reason"; fi
if ! reason=$(not_busy); then finish skipped "$reason"; fi

log "pulling $checkout"
run_limited "$step_timeout" make --no-print-directory pull > "$out_dir/pull.log" 2>&1
rc=$?
cat "$out_dir/pull.log"
if [ "$rc" -ne 0 ]; then
  timed_out "$rc" && finish error "make pull timed out after ${step_timeout}s"
  finish error "make pull failed: $(tail -n 1 "$out_dir/pull.log")"
fi
head=$(git rev-parse HEAD) || finish error "cannot read HEAD"
head_sha=${head%"${head#????????}"}
# Only reviewed, CI-checked main: never local commits that are not on origin/main
[ "$head" = "$(git rev-parse --verify --quiet refs/remotes/origin/main)" ] \
  || finish skipped "main has local commits not on origin/main"
if ! reason=$(checkout_clean); then finish skipped "after the pull: $reason"; fi
config_blob=$(git hash-object --no-filters config.yml 2>/dev/null || echo none)

# Before each apply and verify: still main at the same commit, clean, and nothing else started meanwhile
unchanged() {
  local now_branch
  now_branch=$(git symbolic-ref --quiet --short HEAD 2>/dev/null)
  [ "$now_branch" = main ] || { echo "the checkout moved to ${now_branch:-a detached HEAD}"; return 1; }
  [ "$(git rev-parse HEAD 2>/dev/null)" = "$head" ] || { echo "HEAD moved from $head_sha"; return 1; }
  checkout_clean && not_busy
}

state_json="$out_dir/state.json"
run_limited "$step_timeout" make --no-print-directory state JSON=1 > "$state_json" 2> "$out_dir/state.err"
rc=$?
if [ "$rc" -ne 0 ]; then
  timed_out "$rc" && finish error "make state timed out after ${step_timeout}s"
  finish error "make state failed: $(tail -n 1 "$out_dir/state.err")"
fi
# "<chunk> <state> <number of smoke checks make verify runs for it> <root: 1 when only the owner's root apply is left (root tasks pending for a reason
# other than a changed shared file, or never applied here with sudo wanted), else 0> <the warning checks, comma-joined,
# when nothing else makes the chunk due (make state lists changes and failed checks first), else ->" for every chunk
rows=$(.venv/bin/python3 -I -c '
import json, sys
for row in json.load(open(sys.argv[1], encoding="utf-8"))["chunks"]:
    owner = (row.get("root_pending") and row.get("root_why") in ("never", "owned", "config")) or row.get("root_unapplied")
    warned = ",".join(n for n, c in row.get("checks", {}).items() if c.get("status") == "WARN")
    unchecked = any(c.get("status") in ("UNKNOWN", "ROOT-UNKNOWN")
                    or c.get("status") == "WARN" and not str(c.get("detail", "")).endswith(" (owner step)")
                    for c in row.get("checks", {}).values())
    only = warned if str(row.get("evidence", "")).startswith("warning checks: ") and not unchecked else ""
    failing = any(c.get("status") == "FAIL" for c in row.get("checks", {}).values())
    bad = [c for c in row.get("checks", {}).values() if c.get("status") not in ("PASS", "N/A")]
    root_only = owner and bad and all(c.get("status") in ("FAIL", "WARN") and str(c.get("detail", "")).endswith(" (needs sudo)")
                                      for c in bad)
    print(row["name"], row["state"], row.get("verify_checks", 0), int(bool(owner)), only or "-", int(failing), int(bool(root_only)))
' "$state_json") || finish error "cannot read make state JSON"

# The last try of a chunk at this commit and config.yml: "<result> <epoch>", or nothing
last_try() { [ -f "$attempted" ] && awk -v c="$1" -v h="$head" -v b="$config_blob" '$1 == c && $2 == h && $3 == b { print $4, $5; exit }' "$attempted"; }
record() { # chunk result
  { [ -f "$attempted" ] && awk -v c="$1" '$1 != c' "$attempted"; printf '%s %s %s %s %s\n' "$1" "$head" "$config_blob" "$2" "$(date +%s)"; } \
    > "$attempted.tmp" && mv -f "$attempted.tmp" "$attempted"
}

# make verify output: true when it ran to its summary line, listed one line per check of the chunk ($2), and has
# non-passing checks that are all FAIL or WARN lines ending in " (needs sudo)". Every SKIP is a real failure: the
# generic --only SKIP ("...or needs root") and the "needs root (re-run: sudo ...)" read-failure warnings are not root-only
root_only_failures() {
  local bad rootish seen total
  total=$(sed -nE 's/^--- [0-9]+ PASS .*\(total ([0-9]+)\) ---$/\1/p' "$1" 2>/dev/null | tail -n 1)
  [ -n "$total" ] && [ "$total" = "$2" ] || return 1
  seen=$(grep -cE '^(PASS|FAIL|WARN|SKIP|N/A) ' "$1" 2>/dev/null)
  [ "${seen:-0}" = "$2" ] || return 1
  bad=$(grep -cE '^(FAIL|WARN|SKIP) ' "$1" 2>/dev/null)
  rootish=$(grep -E '^(FAIL|WARN) ' "$1" 2>/dev/null | grep -cE ' \(needs sudo\)$')
  [ "${bad:-0}" -gt 0 ] && [ "$bad" = "$rootish" ]
}

# make verify output: prints the WARN check names, comma-joined, and succeeds when it ran to its summary line, listed
# one line per check of the chunk ($2; N/A lines are not in the summary's total), no FAIL or SKIP counted there, and
# nothing but PASS, N/A and WARN
warn_names() { sed -nE 's/^WARN +([^ ]+).*/\1/p' "$1" | paste -sd, -; }
warnings_only() {
  local total seen na names
  total=$(sed -nE 's/^--- [0-9]+ PASS .*\(total ([0-9]+)\) ---$/\1/p' "$1" 2>/dev/null | tail -n 1)
  seen=$(grep -cE '^(PASS|FAIL|WARN|SKIP|N/A) ' "$1" 2>/dev/null)
  na=$(grep -cE '^N/A ' "$1" 2>/dev/null)
  [ -n "$total" ] && [ "${seen:-0}" = "$2" ] && [ $((total + ${na:-0})) = "$2" ] || return 1
  ! grep -qE '^(FAIL|SKIP) |^--- .* [1-9][0-9]* (FAIL|SKIP)' "$1" || return 1
  names=$(warn_names "$1")
  [ -n "$names" ] && printf '%s' "$names"
}

applied='' failed='' verify_failed='' warnings='' root_waiting='' failed_before='' retried='' stopped='' due=0 unapplied='' unapplied_before=''
for chunk in $chunks; do
  row=$(printf '%s\n' "$rows" | grep -E "^$chunk " | head -n 1)
  # shellcheck disable=SC2086  # split "<chunk> <state> <checks>" into fields
  set -- $row
  state=${2:-missing} checks=${3:-0} root_pending=${4:-0} state_warnings=${5:--} failing=${6:-0} root_only=${7:-0}
  case "$state" in DIRTY|PENDING) ;; *) continue ;; esac
  due=$((due + 1))
  # shellcheck disable=SC2046  # "<result> <epoch>" into fields
  set -- $(last_try "$chunk")
  last=${1:-} last_at=${2:-}
  # A root-pending record only holds while the chunk is still waiting for the owner's root apply
  [ "$last" != root-pending ] || [ "$root_only" = 1 ] || last=stale
  # A "warned" record (an older runner, which counted any warning as applied) matches nothing: verified again
  case "$last" in
    ok|owner-warned)
      if [ "$state_warnings" != - ]; then
        log "$chunk is $state for warning checks only ($state_warnings); not applying it again"
        warnings="$warnings $chunk($state_warnings)"
        continue
      fi
      # Applied and verified at this commit and config.yml, yet due again: the apply does not take
      log "$chunk is $state after an apply at this commit and config.yml; not applying it again until either changes"
      retried="$retried $chunk"
      continue ;;
    root-pending)
      # Applied without root and verified except for checks only the owner's root apply can satisfy: not a failure
      log "$chunk is $state: only the owner's root apply is left; not trying it again until main or config.yml changes"
      root_waiting="$root_waiting $chunk"
      continue ;;
    verify-warned)
      if [ "$state_warnings" != - ]; then
        log "$chunk is $state for the owner's steps only ($state_warnings); not applying it again"
        warnings="$warnings $chunk($state_warnings)"
        continue
      fi
      if [ $(( $(date +%s) - ${last_at:-0} )) -lt "$retry_after" ]; then
        if [ "$failing" = 1 ]; then  # a check that fails now is a failure, not a warning still waiting
          log "$chunk: a check fails since its last try at this commit and config.yml; see make state"
          verify_failed="$verify_failed $chunk"
          continue
        fi
        log "$chunk: make verify warned at its last try at this commit and config.yml; see $out_dir/$chunk.log"
        unapplied_before="$unapplied_before $chunk"
        continue
      fi ;;
    failed|verify-failed)
      if [ $(( $(date +%s) - ${last_at:-0} )) -lt "$retry_after" ]; then
        log "$chunk: its last try at this commit and config.yml failed ($last); see $out_dir/$chunk.log"
        failed_before="$failed_before $chunk"
        continue
      fi ;;
  esac
  if [ $((SECONDS - started + apply_timeout + step_timeout)) -gt "$run_budget" ]; then
    stopped="before applying $chunk: the run's time budget (${run_budget}s) would not cover it"
    break
  fi
  if ! reason=$(unchanged); then stopped="before applying $chunk: $reason"; break; fi
  log "$chunk is $state: make apply CHUNK=$chunk NOKEY=1 NOSUDO=1 (output: $out_dir/$chunk.log)"
  run_limited "$apply_timeout" make --no-print-directory apply CHUNK="$chunk" NOKEY=1 NOSUDO=1 QUIET=1 > "$out_dir/$chunk.log" 2>&1
  rc=$?
  if timed_out "$rc"; then
    # Not recorded: the next run tries again
    log "$chunk: apply timed out after ${apply_timeout}s"
    failed="$failed $chunk(timed-out)"
    continue
  elif [ "$rc" -ne 0 ]; then
    log "$chunk: apply failed (exit $rc): $(tail -n 1 "$out_dir/$chunk.log")"
    record "$chunk" failed
    failed="$failed $chunk"
    continue
  fi
  applied="$applied $chunk"
  # A chunk counts as done (ok) only once verified; with no smoke check here, once applied
  if [ "$checks" -eq 0 ]; then
    record "$chunk" ok
    log "$chunk: applied; it has no smoke check here"
    continue
  fi
  # Stopped before its verify, the chunk is not recorded: the next run applies and verifies it again
  if ! reason=$(unchanged); then stopped="before verifying $chunk: $reason"; break; fi
  verify_out="$out_dir/$chunk.verify"
  run_limited "$step_timeout" make --no-print-directory verify CHUNK="$chunk" > "$verify_out" 2>&1
  rc=$?
  cat "$verify_out" >> "$out_dir/$chunk.log" 2>/dev/null
  if [ "$rc" -eq 0 ]; then
    record "$chunk" ok
    log "$chunk: applied and verified"
  elif ! timed_out "$rc" && [ "$rc" -ne 0 ] && [ "$root_pending" = 1 ] && root_only_failures "$verify_out" "$checks"; then
    # Every check that did not pass says it needs sudo and the chunk's root tasks are the owner's to apply
    record "$chunk" root-pending
    log "$chunk: applied; the checks left need the owner's root apply (make apply CHUNK=$chunk)"
    root_waiting="$root_waiting $chunk"
  elif { [ "$rc" -eq 1 ] || [ "$rc" -eq 2 ]; } && warned=$(warnings_only "$verify_out" "$checks"); then
    if grep -E '^WARN ' "$verify_out" | grep -qvE ' \(owner step\)$'; then
      record "$chunk" verify-warned
      log "$chunk: not counted as applied: make verify CHUNK=$chunk warns ($warned)"
      unapplied="$unapplied $chunk($warned)"
      applied=${applied% "$chunk"}
    else
      record "$chunk" owner-warned
      log "$chunk: applied; make verify CHUNK=$chunk only warns of the owner's steps ($warned)"
      warnings="$warnings $chunk($warned)"
    fi
  elif timed_out "$rc"; then
    log "$chunk: applied, but make verify CHUNK=$chunk timed out after ${step_timeout}s"
    record "$chunk" verify-failed
    verify_failed="$verify_failed $chunk(timed-out)"
  else
    log "$chunk: applied, but make verify CHUNK=$chunk failed (see $out_dir/$chunk.log)"
    record "$chunk" verify-failed
    verify_failed="$verify_failed $chunk"
  fi
done

detail="applied:${applied:- none}"
[ -z "$failed" ] || detail="$detail; apply failed:$failed"
[ -z "$verify_failed" ] || detail="$detail; verify failed:$verify_failed"
[ -z "$unapplied" ] || detail="$detail; verify warned:$unapplied"
[ -z "$warnings" ] || detail="$detail; verify warnings:$warnings"
[ -z "$root_waiting" ] || detail="$detail; waiting for the owner's root apply:$root_waiting"
[ -z "$failed_before" ] || detail="$detail; failed earlier at this commit:$failed_before"
[ -z "$unapplied_before" ] || detail="$detail; verify warned earlier at this commit:$unapplied_before"
[ -z "$retried" ] || detail="$detail; still due after a verified apply at this commit:$retried"
[ "$due" -gt 0 ] || detail="nothing due on the allowlist ($chunks)"
[ -z "$stopped" ] || detail="$detail; stopped $stopped"
if [ -n "$failed$verify_failed$failed_before$retried" ]; then finish failed "$detail"; fi
if [ -n "$stopped" ]; then finish skipped "$detail"; fi
# Not ok: last-ok ages, so the auto-apply smoke check reports warnings that stay
if [ -n "$unapplied$unapplied_before" ]; then finish warned "$detail"; fi
# The smoke check warns when this is old: a job that only ever skips (feature branch, local changes) does nothing
touch "$base/last-ok" 2>/dev/null || true
finish ok "$detail"
