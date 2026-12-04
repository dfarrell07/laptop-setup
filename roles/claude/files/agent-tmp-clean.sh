#!/bin/bash
# agent-tmp-clean [--claude-only] ROOT DAYS [[--claude-only] ROOT DAYS ...] (installed by roles/claude; docs/agent-config.md
# § "Agent temp space"). Each ROOT DAYS group is cleaned in turn, all of them even when one fails; the exit status is
# the worst. --claude-only cleans only Claude Code's own tree in ROOT (claude-<this uid>, owned by this user): that is
# how the shared /tmp is aged, where Claude Code keeps its scratch for sessions started without CLAUDE_CODE_TMPDIR (for
# example before the agent temp root existed). /tmp, /var/tmp and macOS /private/tmp are refused without it.
# Removes whole units under the agent temp root, never single files, so a worktree or venv still in use is never left
# half deleted. A unit is each top-level entry of ROOT; inside Claude Code's own tree (exactly claude-<this uid>), each
# <project>/<session> directory (scratchpads sit one level deeper) and each other entry. A unit is kept when anything
# in it (the unit itself included) has an mtime or ctime within DAYS days, when a running process works in it, below
# it or in a directory between it and ROOT, when it is a live Claude session's directory (~/.claude*/sessions), or
# when it is a mount point or on another file system than ROOT. Symlinks are removed as links, never followed; other
# file systems are never entered; ROOT stays. Exit 1 when a removal failed (the other units are still processed).
# Daily from agent-tmp-clean.timer (Linux) or the com.laptop-setup.agent-tmp-clean LaunchAgent (macOS).
# AGENT_TMP_CLEAN_CUTOFF (epoch seconds) replaces now - DAYS (tests).
set -uo pipefail
usage() { echo "usage: agent-tmp-clean [--claude-only] /ROOT DAYS [[--claude-only] /ROOT DAYS ...]" >&2; exit 2; }
# Every group's form is checked before any is cleaned, so a mistyped later group stops the run before it starts (a
# group refused for what it names, such as the home folder, cleans nothing when its turn comes)
rest=("$@")
while (( ${#rest[@]} )); do
  [[ ${rest[0]} == --claude-only ]] && rest=("${rest[@]:1}")
  (( ${#rest[@]} >= 2 )) && [[ ${rest[1]} =~ ^[1-9][0-9]{0,4}$ && ${rest[0]} == /* ]] || usage  # days: at most 99999
  rest=("${rest[@]:2}")
done
claude_only=false
[[ ${1:-} == --claude-only ]] && { claude_only=true; shift; }
root=${1:-} days=${2:-}
[[ $days =~ ^[1-9][0-9]{0,4}$ && $root == /* ]] || usage
if (( $# > 2 )); then  # more groups: this one, then the rest, each a run of its own
  first=("$root" "$days")
  $claude_only && first=(--claude-only "${first[@]}")
  shift 2
  /bin/bash "$0" "${first[@]}"; rc_first=$?
  /bin/bash "$0" "$@"; rc_rest=$?
  (( rc_rest > rc_first )) && rc_first=$rc_rest
  exit "$rc_first"
fi
shared_tmp() {  # refuse a shared temp dir without --claude-only, by its name and by its real path
  case $1 in
  /tmp | /tmp/ | /var/tmp | /var/tmp/ | /private/tmp | /private/tmp/ | /private/var/tmp | /private/var/tmp/)
    $claude_only || { echo "agent-tmp-clean: refusing to clean all of $1 (--claude-only cleans Claude's tree there)" >&2; exit 2; } ;;
  esac
}
shared_tmp "$root"
# --claude-only may name a root through a link (macOS: /tmp is a link to private/tmp); the claude-<uid> directory in
# it is checked on its own. Any other root must be a directory itself, not a link.
$claude_only && [[ -L $root ]] && { root=$(cd -P -- "$root" 2>/dev/null && pwd -P) || exit 0; }
[[ -d $root && ! -L $root ]] || exit 0
root=$(cd -P -- "$root" && pwd -P) || exit 1
case $root in /|"${HOME%/}") echo "agent-tmp-clean: refusing to clean $root" >&2; exit 2 ;; esac
shared_tmp "$root"
darwin=false
[[ $(uname -s) == Darwin ]] && darwin=true
# macOS: the system tools only. Homebrew's gnubin first on PATH would give GNU stat, date and find, whose -f, -r and -x
# mean something else or nothing (lsof is in /usr/sbin).
$darwin && PATH=/usr/bin:/bin:/usr/sbin:/sbin
rc=0

dev() { if $darwin; then stat -f %d -- "$1"; else stat -c %d -- "$1"; fi; }
root_dev=$(dev "$root") || exit 1

cutoff=${AGENT_TMP_CLEAN_CUTOFF:-$(($(date +%s) - days * 86400))}
[[ $cutoff =~ ^[0-9]+$ ]] || { echo "agent-tmp-clean: bad cutoff $cutoff" >&2; exit 2; }
# find compares mtime and ctime with the reference file's mtime (-newermm, -newercm: GNU and BSD find alike)
ref=$(mktemp "${XDG_RUNTIME_DIR:-/tmp}/agent-tmp-clean.XXXXXX") || exit 1
trap 'rm -f -- "$ref"' EXIT
if $darwin; then touch -t "$(date -r "$cutoff" +%Y%m%d%H%M.%S)" "$ref"; else touch -d "@$cutoff" "$ref"; fi || exit 1

# Working directories of running processes, one array element each (a name may hold a newline). Only this user's are
# readable, which are the ones that matter. macOS: lsof, best effort. Read again just before each removal, since a
# process can enter an old unit while a long scan runs.
read_cwds() {
  local line link cwd
  cwds=()
  if $darwin; then
    while IFS= read -r line; do [[ $line == n/* ]] && cwds+=("${line#n}"); done < <(lsof -a -d cwd -Fn 2>/dev/null)
  else
    for link in /proc/[0-9]*/cwd; do
      cwd=$(readlink -- "$link" 2>/dev/null && printf x) || continue
      cwds+=("${cwd%$'\n'x}")
    done
  fi
}
read_cwds

# Live Claude sessions: ~/.claude*/sessions/<pid>.json names the session and its process (pid, procStart). Only the
# *.json files are read; the same directory holds key files. On Linux procStart must match the process's start time
# (field 22 of /proc/<pid>/stat), so a reused pid does not keep a dead session; where it does not have that form (or on
# macOS) a live pid is enough. Read again just before each removal, like the cwds: a session can be resumed while a
# long scan runs.
read_sessions() {
  local json text id pid start stat_line
  local -a fields
  live_sessions=" "
  # Only instances under ~/.claude and ~/.claude-* (every managed home) are seen; a CLAUDE_CONFIG_DIR elsewhere would not count as live.
  for json in "$HOME"/.claude/sessions/*.json "$HOME"/.claude-*/sessions/*.json; do
    [[ -f $json && ! -L $json ]] || continue
    text=$(tr -d '\n' <"$json" 2>/dev/null) || continue
    id=$(printf '%s' "$text" | grep -o '"sessionId": *"[A-Za-z0-9-]*"' | head -n 1 | sed 's/.*"\([A-Za-z0-9-]*\)"$/\1/')
    pid=$(printf '%s' "$text" | grep -o '"pid": *[0-9]*' | head -n 1 | sed 's/.*[^0-9]//')
    start=$(printf '%s' "$text" | grep -o '"procStart": *"\{0,1\}[0-9]*' | head -n 1 | sed 's/.*[^0-9]//')
    { [[ -n $id && -n $pid ]] && kill -0 "$pid" 2>/dev/null; } || continue
    if ! $darwin && [[ -n $start && -r /proc/$pid/stat ]]; then
      stat_line=$(cat "/proc/$pid/stat" 2>/dev/null) || continue
      read -r -a fields <<<"${stat_line##*) }"  # after the command name, which may hold spaces; starts at field 3
      [[ ${fields[19]:-} == "$start" ]] || continue
    fi
    live_sessions+="$id "
  done
}
read_sessions

in_use() {  # a process works in the unit, below it, or in a directory between ROOT and it
  local cwd prefix
  for cwd in ${cwds[@]+"${cwds[@]}"}; do
    if [[ $cwd == *\\* ]]; then
      # macOS lsof escapes some characters (\n, \t, \\, \xNN): keep every unit that could be that cwd, its parent or
      # below it, judged by the part before the first backslash
      prefix=${cwd%%\\*}
      [[ $1 == "$prefix"* || $prefix == "$1"/* ]] && return 0
      continue
    fi
    [[ $cwd == "$1" || $cwd == "$1"/* ]] && return 0
    [[ $cwd == "$root"/?* && $1 == "$cwd"/* ]] && return 0
  done
  return 1
}

# Something in the unit changed after the cutoff. Any error (an unreadable directory, a find failure) counts as
# recent, so the unit is kept: an unreadable tree cannot be removed whole anyway. With pipefail, find killed by SIGPIPE
# (141) once head has its line also lands in || return 0, which is right: a line means recent.
recent() {
  local found
  found=$(find "$1" -xdev \( -newermm "$ref" -o -newercm "$ref" \) -print 2>/dev/null | head -n 1) || return 0
  [[ -n $found ]]
}

other_fs() {  # a mount point or another device: never entered, never removed
  local d
  d=$(dev "$1") || return 0
  [[ $d != "$root_dev" ]] && return 0
  if ! $darwin && command -v mountpoint >/dev/null; then mountpoint -q -- "$1" && return 0; fi
  return 1
}

remove() {
  [[ -L $1 ]] && { rm -f -- "$1"; return; }
  if $darwin; then
    # BSD rm cannot stay on one file system: find -x deletes depth first without crossing mounts or following links
    # BSD find -delete reports a file it cannot remove (uchg, permissions) but still exits 0: judge by what is left
    find -x "$1" -delete 2>/dev/null
    [[ -e $1 || -L $1 ]] || return 0
    find -x "$1" -type d ! -perm -0200 -exec chmod u+w {} + 2>/dev/null
    find -x "$1" -delete
    [[ ! -e $1 && ! -L $1 ]]
  else
    rm -rf --one-file-system -- "$1" 2>/dev/null && return 0
    find "$1" -xdev -type d ! -perm -0200 -exec chmod u+w {} + 2>/dev/null  # read-only dirs (Go module trees)
    rm -rf --one-file-system -- "$1"
  fi
}

consider() {
  local unit=$1
  [[ $unit == "$root"/?* ]] || return 0
  [[ -e $unit || -L $unit ]] || return 0
  [[ ! -L $unit ]] && other_fs "$unit" && return 0
  recent "$unit" && return 0
  in_use "$unit" && return 0
  read_cwds
  in_use "$unit" && return 0
  read_sessions
  [[ $live_sessions == *" ${unit##*/} "* ]] && return 0  # a session resumed meanwhile
  if remove "$unit"; then echo "removed $unit"; else echo "agent-tmp-clean: could not remove $unit" >&2; rc=1; fi
}

shopt -s nullglob dotglob
claude_dir="$root/claude-$(id -u)"
entries=("$root"/*)
if $claude_only; then
  # only this user's own directory: in a shared /tmp another user (or a planted link) may hold the name
  entries=()
  [[ -d $claude_dir && ! -L $claude_dir && -O $claude_dir ]] && entries=("$claude_dir")
fi
for entry in ${entries[@]+"${entries[@]}"}; do
  if [[ $entry == "$claude_dir" && -d $entry && ! -L $entry ]] && ! other_fs "$entry"; then
    for item in "$entry"/*; do
      if [[ ${item##*/} == -* && -d $item && ! -L $item ]] && ! other_fs "$item"; then  # a project: sessions inside
        for session in "$item"/*; do
          [[ $live_sessions == *" ${session##*/} "* ]] && continue  # a live session, however idle
          consider "$session"
        done
        items=("$item"/*)
        (( ${#items[@]} == 0 )) && consider "$item"  # an empty project, unchanged as long
      else
        consider "$item"
      fi
    done
  else
    consider "$entry"
  fi
done
exit "$rc"
