#!/usr/bin/env bash
# Source from Bash, or run with bash scripts/vault-path.sh [CHECKOUT] for a relative path.
# Git's index/HEAD, never an untracked file, decides which layout is active.
vault_require_standard_git_environment() {
  if [[ -n ${GIT_INDEX_FILE+x} || -n ${GIT_DIR+x} || -n ${GIT_WORK_TREE+x} ]]; then
    printf 'ERROR: refusing alternate Git state; unset GIT_INDEX_FILE, GIT_DIR and GIT_WORK_TREE before running this command\n' >&2
    return 1
  fi
}

vault_no_symlinks() {
  # Resolve only the boundary; resolving the descendant would hide an unsafe symlink.
  local root path=$2
  root=$(cd "$1" && pwd -P) || return 1
  case /$path/ in
    //*|*'/../'*|*'/./'*) printf 'ERROR: vault path must be relative to its root: %s\n' "$path" >&2; return 1 ;;
  esac
  path=${root%/}/$path
  while [[ $path != "$root" ]]; do
    if [[ -L $path ]]; then
      printf 'ERROR: vault path has a symlink component: %s\n' "$path" >&2
      return 1
    fi
    path=${path%/*}
    [[ -n $path ]] || path=/
  done
}

vault_paths_safe() {
  local root=${1:-.} name
  root=$(cd "$root" && pwd -P) || return 1
  for name in group_vars/all/vault.yml secrets/vault.yml; do
    vault_no_symlinks "$root" "$name" || return 1
    if [[ -e $root/$name && ! -f $root/$name ]]; then
      printf 'ERROR: vault path is not a regular file: %s\n' "$root/$name" >&2
      return 1
    fi
  done
}

vault_tracked() {
  git -C "$1" ls-files --error-unmatch -- "$2" >/dev/null 2>&1 ||
    git -C "$1" cat-file -e "HEAD:$2" 2>/dev/null
}

# Separate from validation for pull's narrowly checked recovery of the old script's two-file state.
vault_tracked_path() {
  if vault_tracked "${1:-.}" secrets/vault.yml; then
    printf '%s\n' secrets/vault.yml
  else
    printf '%s\n' group_vars/all/vault.yml
  fi
}

# The physical Git directory is the boundary for lock and recovery files.
vault_git_dir() {
  local dir
  dir=$(git -C "${1:-.}" rev-parse --absolute-git-dir) || return 1
  (cd "$dir" && pwd -P)
}
# Re-enter the whole script under the wrapper, or validate its inherited descriptor.
# Every caller must do this before changing directory or resolving the vault path.
vault_run_locked() {
  local root=$1 helper script
  shift
  helper=$(cd "${BASH_SOURCE[0]%/*}" && pwd -P)/vault-lock.py || exit 1
  script=$(cd "$(dirname "$0")" && pwd -P)/${0##*/} || exit 1
  if [[ -n ${VAULT_LOCK_FD+x} ]]; then
    python3 -I "$helper" --root "$root" --check || exit $?
  else
    exec python3 -I "$helper" --root "$root" -- bash "$script" "$@"
  fi
}
# Only this writer's exact mktemp pattern, in the vault directory, is eligible for retry cleanup.
vault_cleanup_temps() {
  local vault=$1 kind=$2 path suffix
  for path in "$vault.$kind."*; do
    suffix=${path##*.}
    [[ ${#suffix} -eq 6 && $suffix != *[!a-zA-Z0-9]* && -f $path && ! -L $path && -O $path ]] || continue
    rm -- "$path" || return 1
  done
}
vault_move_pending() {
  local root=$1 target other dir
  dir=$(vault_git_dir "$root") || return 1
  if [[ -e $dir/vault.yml.pull-backup || -L $dir/vault.yml.pull-backup ]]; then
    printf 'ERROR: run make pull to finish the vault move first\n' >&2
    return 1
  fi
  target=$(vault_tracked_path "$root")
  other=group_vars/all/vault.yml
  [[ $target != "$other" ]] || other=secrets/vault.yml
  if [[ -f $root/$other ]] &&
     ! (git -C "$root" show "HEAD:$other" 2>/dev/null | cmp -s - "$root/$other") &&
     { [[ ! -f $root/$target ]] || git -C "$root" show "HEAD:$target" 2>/dev/null | cmp -s - "$root/$target"; }; then
    printf 'ERROR: run make pull to finish the vault move first\n' >&2
    return 1
  fi
}

vault_path() {
  local root=${1:-.}
  vault_paths_safe "$root" || return 1
  vault_move_pending "$root" || return 1
  if [[ -f $root/group_vars/all/vault.yml && -f $root/secrets/vault.yml ]]; then
    printf 'ERROR: both vault paths exist: group_vars/all/vault.yml and secrets/vault.yml; refusing to choose\n' >&2
    return 1
  fi
  vault_tracked_path "$root"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  case ${1:-} in
    --write)
      shift
      exec python3 -I "${BASH_SOURCE[0]%/*}/vault-lock.py" -- "$@" ;;
    *) vault_path "${1:-.}" ;;
  esac
fi
