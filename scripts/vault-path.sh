#!/usr/bin/env bash
# Source from Bash, or run with bash scripts/vault-path.sh [CHECKOUT] for a relative path.
# Git's index/HEAD, never an untracked file, decides which layout is active.
vault_no_symlinks() {
  local path=$1
  [[ $path == /* ]] || path=$PWD/$path
  while [[ -n $path && $path != / ]]; do
    if [[ -L $path ]]; then
      printf 'ERROR: vault path has a symlink component: %s\n' "$path" >&2
      return 1
    fi
    path=${path%/*}
  done
}

vault_paths_safe() {
  local root=${1:-.} name
  for name in group_vars/all/vault.yml secrets/vault.yml; do
    vault_no_symlinks "$root/$name" || return 1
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

vault_path() {
  local root=${1:-.}
  vault_paths_safe "$root" || return 1
  if [[ -f $root/group_vars/all/vault.yml && -f $root/secrets/vault.yml ]]; then
    printf 'ERROR: both vault paths exist: group_vars/all/vault.yml and secrets/vault.yml; refusing to choose\n' >&2
    return 1
  fi
  vault_tracked_path "$root"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  vault_path "${1:-.}"
fi
