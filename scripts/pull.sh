#!/bin/bash
# make pull: fast-forward, preserving the local vault across stub edits and the move to secrets/.
set -euo pipefail
set +x  # keep vault handling out of traces

die() { printf '\033[0;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
# Source this version before pulling: the incoming checkout may replace the scripts themselves.
# shellcheck source=scripts/vault-path.sh
. "$(dirname "$0")/vault-path.sh"
cd "$(git rev-parse --show-toplevel)" || die "not in a git checkout"
OLD_VAULT=group_vars/all/vault.yml
NEW_VAULT=secrets/vault.yml
backup=$(git rev-parse --git-dir)/vault.yml.pull-backup
umask 077

# Only Git's exact stub or the byte-identical backup may be replaced during recovery. A different
# local copy needs a human to reconcile it; the never-overwritten backup stays available.
is_stub() {
  local path=$1
  git cat-file -e "HEAD:$path" 2>/dev/null &&
    git show "HEAD:$path" | cmp -s - "$path"
}
restore_vault() {
  local target other path matches=0 tmp
  vault_paths_safe || return 1
  target=$(vault_tracked_path)
  other=$OLD_VAULT
  [[ $target != "$OLD_VAULT" ]] || other=$NEW_VAULT
  for path in "$OLD_VAULT" "$NEW_VAULT"; do
    [[ -f $path ]] || continue
    if cmp -s "$backup" "$path"; then
      matches=$((matches + 1))
    elif ! is_stub "$path"; then
      printf 'ERROR: %s differs from the backup and the committed stub; refusing to overwrite it\n' "$path" >&2
      return 1
    fi
  done
  if [[ $matches -gt 1 ]]; then
    printf 'ERROR: both vault paths match the backup; refusing to choose\n' >&2
    return 1
  fi
  if [[ -f $OLD_VAULT && -f $NEW_VAULT ]]; then
    # The old script restored ciphertext at the now-untracked old path after pulling the rename.
    # No other two-file state is unambiguous enough to repair automatically.
    if [[ $target != "$NEW_VAULT" ]] || vault_tracked . "$OLD_VAULT" ||
       ! cmp -s "$backup" "$OLD_VAULT" || ! is_stub "$NEW_VAULT"; then
      printf 'ERROR: both vault paths exist and are not the old pull recovery state\n' >&2
      return 1
    fi
  fi
  # Mark before installing ciphertext. The temp and rename keep a killed copy from leaving a partial vault.
  mkdir -p -- "${target%/*}" || return 1
  tmp=$(mktemp "$target.pull.XXXXXX") || return 1
  if ! { cp -p -- "$backup" "$tmp" && cmp -s "$backup" "$tmp" && chmod 600 "$tmp" &&
         git update-index --skip-worktree -- "$target" && rm -f -- "$other" && mv -f -- "$tmp" "$target" &&
         cmp -s "$backup" "$target"; }; then
    rm -f -- "$tmp"
    return 1
  fi
  cmp -s "$backup" "$target" && rm -f -- "$backup"
}
recovery_failed() {
  die "could not restore the local vault; your copy is in $backup (exists from an earlier make pull); reconcile the vault paths before retrying"
}

vault_paths_safe || exit 1
vault_no_symlinks "$backup" || exit 1
if [[ -e $backup ]]; then
  [[ -f $backup ]] || die "$backup is not a regular file"
  restore_vault || recovery_failed
  printf 'NOTE: recovered the local vault from an interrupted make pull\n'
fi
VAULT=$(vault_path) || exit 1
[[ -n $(git status --porcelain --untracked-files=no -- . ":(exclude)$OLD_VAULT" ":(exclude)$NEW_VAULT") ]] &&
  die "local changes besides $VAULT: commit or stash them first (git status)"
if [[ $(git ls-files -v -- "$VAULT" | cut -c1) != S ]]; then
  git pull --ff-only
  exit 0
fi

# Publish the backup atomically and without overwriting even a dangling symlink. An interruption
# during copying leaves the original vault intact; after the link, recovery owns the complete copy.
saved=$(mktemp "${backup}.XXXXXX")
if ! { cp -p -- "$VAULT" "$saved" && chmod 600 "$saved" && cmp -s "$VAULT" "$saved" && ln -- "$saved" "$backup"; }; then
  rm -f -- "$saved"
  die "could not save the local vault in $backup"
fi
rm -f -- "$saved"
restore() {
  local rc=$?
  trap - EXIT
  trap '' INT TERM
  restore_vault || recovery_failed
  exit "$rc"
}
trap restore EXIT
trap 'exit 130' INT TERM
old=$(git rev-parse HEAD)
git update-index --no-skip-worktree -- "$VAULT"
git checkout -q -- "$VAULT"
git pull --ff-only
if ! git diff --quiet "$old" HEAD -- "$OLD_VAULT" "$NEW_VAULT"; then
  printf 'NOTE: the vault stub changed upstream (new keys?): git diff %s HEAD -- %s %s, then make vault-edit\n' "${old:0:8}" "$OLD_VAULT" "$NEW_VAULT"
fi
