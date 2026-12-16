#!/bin/bash
# chrome-clone-clean DAYS [DIR] (installed by roles/claude on macOS; docs/chrome.md § "Chrome's code-sign clones").
# macOS Chrome copies its app into DIR/code_sign_clone.XXXXXX at each launch (DIR defaults to
# <per-user temp>/../X/com.google.Chrome.code_sign_clone) and removes the copy on a clean quit; a Chrome that crashed or
# was killed leaves it, about 1.5 GB of disk per Chrome version once Chrome updates. Removes a copy only when the copy
# itself is older than DAYS days, its Chrome version is readable, no running process names a path in it or runs that
# Chrome version, and no process has a file open in it. Chrome makes a new copy at each launch and never reuses an old
# one, so a copy that passed these checks does not come back into use. Only direct children named code_sign_clone.*,
# never links, never another file system. Prints each removal (the LaunchAgent logs to
# ~/Library/Logs/chrome-clone-clean.log). Exit 1, removing nothing, when ps or lsof fails; exit 1 when a removal fails;
# 2 on bad arguments. CHROME_CLONE_CLEAN_CUTOFF (epoch seconds) and CHROME_CLONE_CLEAN_PATH are for tests.
set -uo pipefail
usage() { echo "usage: chrome-clone-clean DAYS [/DIR]" >&2; exit 2; }
days=${1:-}
[[ $days =~ ^[1-9][0-9]{0,4}$ ]] || usage
(( $# <= 2 )) || usage
# The system tools only: Homebrew's gnubin first on PATH would give GNU find and touch
PATH=${CHROME_CLONE_CLEAN_PATH:-/usr/bin:/bin:/usr/sbin:/sbin}
if (( $# == 2 )); then
  dir=$2
else
  dir=$(getconf DARWIN_USER_TEMP_DIR) && [[ -n $dir ]] ||
    { echo "chrome-clone-clean: no per-user temp directory" >&2; exit 1; }
  dir=${dir%/}/../X/com.google.Chrome.code_sign_clone
fi
[[ $dir == /* ]] || usage
[[ -d $dir && ! -L $dir ]] || exit 0
dir=$(cd -P -- "$dir" && pwd -P) || exit 1

cutoff=${CHROME_CLONE_CLEAN_CUTOFF:-$(($(date +%s) - days * 86400))}
[[ $cutoff =~ ^[0-9]+$ ]] || { echo "chrome-clone-clean: bad cutoff $cutoff" >&2; exit 2; }
ref=$(mktemp "${TMPDIR:-/tmp}/chrome-clone-clean.XXXXXX") || exit 1
trap 'rm -f -- "$ref"' EXIT
if [[ $(uname -s) == Darwin ]]; then
  touch -t "$(date -r "$cutoff" +%Y%m%d%H%M.%S)" "$ref" || exit 1
else
  touch -d "@$cutoff" "$ref" || exit 1
fi

# Every process's arguments (-ww: never cut) and every open file, read once. Chrome's helpers run from
# .../Google Chrome Framework.framework/Versions/<version>/. Without either list a copy in use could look stale: stop.
ps_out=$(ps -axww -o args=) || { echo "chrome-clone-clean: ps failed; nothing removed" >&2; exit 1; }
running=" $(printf '%s\n' "$ps_out" | grep -o 'Google Chrome Framework\.framework/Versions/[^/]*' |
  sed 's#.*/##' | sort -u | tr '\n' ' ')"
# lsof exits 1 on harmless warnings, so judge it by its output: a snapshot with no process in it is a failure
open_files=$(lsof -nP -Fn 2>/dev/null)
grep -q '^p' <<<"$open_files" || { echo "chrome-clone-clean: lsof gave no processes; nothing removed" >&2; exit 1; }

rc=0
shopt -s nullglob
for unit in "$dir"/code_sign_clone.*; do
  [[ -d $unit && ! -L $unit ]] || continue
  [[ -n $(find "$unit" -maxdepth 0 -newermm "$ref" -print 2>/dev/null) ]] && continue  # young
  version=$(plutil -extract CFBundleShortVersionString raw -o - \
    "$unit/Google Chrome.app.bundle/Contents/Info.plist" 2>/dev/null) || continue  # unknown: keep
  [[ $version =~ ^[0-9][0-9.]*$ ]] || continue
  [[ $running == *" $version "* ]] && continue
  # Any mention counts, with or without a trailing slash and in the /var form getconf gives (unit is /private/var)
  grep -qF -e "$unit" -e "${unit#/private}" <<<"$ps_out" && continue
  grep -qF -- "n$unit" <<<"$open_files" && continue
  # The bundle holds read-only directories: make them writable first, then delete depth first, never crossing a mount
  find "$unit" -xdev -type d ! -perm -0200 -exec chmod u+w {} + 2>/dev/null
  find "$unit" -xdev -delete 2>/dev/null
  if [[ -e $unit ]]; then echo "chrome-clone-clean: could not remove $unit" >&2; rc=1
  else echo "$(date '+%F %T') removed $unit (Chrome $version)"; fi
done
exit "$rc"
