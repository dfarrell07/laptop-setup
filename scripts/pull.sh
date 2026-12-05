#!/bin/bash
# make pull: fast-forward, preserving the local vault across stub edits and the move to secrets/.
set -euo pipefail
set +x  # keep vault handling out of traces

pull_main() {
die() { printf '\033[0;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
# shellcheck source=scripts/vault-path.sh
. "${BASH_SOURCE[0]%/*}/vault-path.sh"
vault_require_standard_git_environment || exit 1
python3 -I "${BASH_SOURCE[0]%/*}/vault-lock.py" --check || exit $?
# Capture this version before pulling: the incoming checkout may replace the scripts themselves.
stub_verifier=$(cat "${BASH_SOURCE[0]%/*}/verify-vault-stub.py")
cd -P "$(git rev-parse --show-toplevel)" || die "not in a git checkout"
OLD_VAULT=group_vars/all/vault.yml
NEW_VAULT=secrets/vault.yml
git_dir=$(vault_git_dir .) || exit 1
backup=$git_dir/vault.yml.pull-backup
stubs=$backup.stubs
umask 077

verified_stub() { git show "$1" | python3 -I -c "$stub_verifier"; }
known_stub() {
  local path=$1 oid=$2 recorded name
  if recorded=$(git rev-parse --verify "HEAD:$path" 2>/dev/null) && [[ $oid == "$recorded" ]]; then
    verified_stub "$oid"
    return $?
  fi
  [[ -f $stubs ]] || return 1
  while read -r name recorded; do
    if [[ $name == "$path" && $oid == "$recorded" ]]; then
      verified_stub "$oid"
      return $?
    fi
  done <"$stubs"
  return 1
}
is_stub() { known_stub "$1" "$(git hash-object -- "$1")"; }
# Only an exact, verified old/incoming stub or the byte-identical backup may be replaced.
# Any other index/worktree state keeps the backup for manual reconciliation.
restore_vault() {
  local target other path matches=0 tmp mode oid stage indexed index_changed=false
  vault_paths_safe || return 1
  if ! git diff --cached --quiet HEAD -- "$OLD_VAULT" "$NEW_VAULT"; then
    index_changed=true
    # A killed fast-forward may have published the incoming index before updating HEAD.
    # Only recorded stub entries are safe to reconcile; never discard other staged work.
    while read -r mode oid stage indexed; do
      if [[ $stage != 0 || $mode != 100644 ]] || ! known_stub "$indexed" "$oid"; then
        printf 'ERROR: vault index differs from HEAD and recorded stubs; keeping the backup\n' >&2
        return 1
      fi
    done < <(git ls-files --stage -- "$OLD_VAULT" "$NEW_VAULT")
    if ! git diff --cached --quiet HEAD -- . ":(exclude)$OLD_VAULT" ":(exclude)$NEW_VAULT"; then
      printf 'ERROR: cannot reconcile other staged changes from the interrupted pull; keeping the backup\n' >&2
      return 1
    fi
  fi
  target=$OLD_VAULT
  if git cat-file -e "HEAD:$NEW_VAULT" 2>/dev/null; then target=$NEW_VAULT; fi
  other=$OLD_VAULT
  [[ $target != "$OLD_VAULT" ]] || other=$NEW_VAULT
  for path in "$OLD_VAULT" "$NEW_VAULT"; do
    [[ -f $path ]] || continue
    if cmp -s "$backup" "$path"; then
      matches=$((matches + 1))
    elif ! is_stub "$path"; then
      printf 'ERROR: %s differs from the backup and recorded old/incoming stubs; keeping the backup\n' "$path" >&2
      return 1
    fi
  done
  if [[ $matches -gt 1 ]]; then
    printf 'ERROR: both vault paths match the backup; refusing to choose\n' >&2
    return 1
  fi
  if [[ -f $OLD_VAULT && -f $NEW_VAULT ]]; then
    # Also recover the old pull script's ciphertext left untracked beside the new stub.
    # With old HEAD, an interrupted rename may instead have left an incoming stub at the new path.
    if ! { [[ $target == "$NEW_VAULT" ]] && ! vault_tracked . "$OLD_VAULT" &&
           cmp -s "$backup" "$OLD_VAULT" && is_stub "$NEW_VAULT"; } &&
       ! { [[ $target == "$OLD_VAULT" ]] &&
           { [[ -f $stubs ]] || { is_stub "$OLD_VAULT" && cmp -s "$backup" "$NEW_VAULT"; }; }; }; then
      printf 'ERROR: both vault paths exist and are not a recognized pull recovery state\n' >&2
      return 1
    fi
  fi
  if $index_changed; then
    # Resetting the index may clear skip-worktree. Hide any working ciphertext behind its
    # verified indexed stub first, using the same private atomic installation as the normal pull.
    for path in "$OLD_VAULT" "$NEW_VAULT"; do
      if [[ -f $path ]] && cmp -s "$backup" "$path"; then
        # Include untracked ciphertext at a path HEAD is about to re-track.
        if git ls-files --error-unmatch -- "$path" >/dev/null 2>&1; then
          git update-index --skip-worktree -- "$path" || return 1
          oid=$(git rev-parse ":$path") || return 1
        elif ! oid=$(git rev-parse --verify "HEAD:$path" 2>/dev/null); then
          continue
        fi
        tmp=$(mktemp "$path.pull.XXXXXX") || return 1
        if ! { git show "$oid" >"$tmp" && chmod 600 "$tmp" && mv -f -- "$tmp" "$path"; }; then
          rm -f -- "$tmp"
          return 1
        fi
      fi
    done
    git reset -q HEAD -- "$OLD_VAULT" "$NEW_VAULT" || return 1
  fi
  mkdir -p -- "${target%/*}" || return 1
  tmp=$(mktemp "$target.pull.XXXXXX") || return 1
  # Copy bytes only: source permissions must never widen the mktemp file, even on SIGKILL.
  if ! { cat -- "$backup" >"$tmp" && chmod 600 "$tmp" && cmp -s "$backup" "$tmp" &&
         git update-index --skip-worktree -- "$target" && rm -f -- "$other" && mv -f -- "$tmp" "$target" &&
         cmp -s "$backup" "$target" && sync; }; then
    rm -f -- "$tmp"
    return 1
  fi
  cleanup_backup_links "$backup" || return 1
  rm -f -- "$backup" && rm -f -- "$stubs"
}
publish_backup() {
  local source=$1 saved
  saved=$(mktemp "${backup}.XXXXXX") || return 1
  if ! { cat -- "$source" >"$saved" && chmod 600 "$saved" && cmp -s "$source" "$saved" && ln -- "$saved" "$backup"; }; then
    rm -f -- "$saved"
    return 1
  fi
  rm -f -- "$saved" && sync
}
# A killed backup publication can leave a second hard link under mktemp's name.
# Remove only exact private temp names whose bytes have another complete copy.
cleanup_backup_links() {
  local reference=$1 path suffix
  [[ -f $reference && ! -L $reference ]] || return 0
  for path in "$backup."*; do
    suffix=${path#"$backup."}
    [[ ${#suffix} -eq 6 && $suffix != *[!a-zA-Z0-9]* && -f $path && ! -L $path && -O $path ]] || continue
    if cmp -s "$reference" "$path"; then rm -- "$path" || return 1; fi
  done
}
recovery_failed() {
  die "could not restore the local vault; your copy is in $backup (exists from an earlier make pull); inspect git status and reconcile the vault paths and staged changes with that backup before retrying make pull; keep the backup until restoration succeeds"
}

vault_paths_safe || exit 1
vault_no_symlinks "$git_dir" "${backup##*/}" || exit 1
vault_no_symlinks "$git_dir" "${stubs##*/}" || exit 1
for path in "$OLD_VAULT" "$NEW_VAULT"; do
  vault_cleanup_temps "$path" pull || exit 1
done
# Ignoring canonical names must not let Git overwrite the only untracked ciphertext.
# In a missing/stub + ciphertext state, publish that sole copy before reconciling the paths.
if [[ ! -e $backup ]]; then
  target=$(vault_tracked_path)
  other=$OLD_VAULT
  [[ $target != "$OLD_VAULT" ]] || other=$NEW_VAULT
  if [[ -f $other ]] && ! is_stub "$other" && { [[ ! -f $target ]] || is_stub "$target"; }; then
    head -n 1 "$other" | grep -q '^\$ANSIBLE_VAULT;' || die "$other is not a recognized encrypted vault; keeping both paths"
    publish_backup "$other" || die "could not save $other in $backup"
  fi
fi
if [[ -e $backup ]]; then
  [[ -f $backup ]] || die "$backup is not a regular file"
  cleanup_backup_links "$backup" || die "cannot remove redundant vault backup temp links"
  restore_vault || recovery_failed
  printf 'NOTE: recovered the local vault from an interrupted make pull\n'
fi
# Only pull can pass an unfinished move; ordinary consumers use vault_path's refusal guard.
VAULT=$(vault_tracked_path)
if [[ -f $OLD_VAULT && -f $NEW_VAULT ]]; then
  die "both vault paths exist without a backup; refusing to choose"
fi
cleanup_backup_links "$VAULT" || die "cannot remove redundant vault backup temp links"
[[ -n $(git status --porcelain --untracked-files=no -- . ":(exclude)$OLD_VAULT" ":(exclude)$NEW_VAULT") ]] &&
  die "local changes besides $VAULT: commit or stash them first (git status)"
git diff --cached --quiet HEAD -- "$OLD_VAULT" "$NEW_VAULT" || die "vault index differs from HEAD; reconcile it first"
if [[ $(git ls-files -v -- "$VAULT" | cut -c1) != S ]]; then
  if ! { verified_stub "HEAD:$VAULT" && git show "HEAD:$VAULT" | cmp -s - "$VAULT"; }; then
    die "$VAULT differs from the committed stub; run git update-index --skip-worktree -- $VAULT if it is your encrypted vault"
  fi
  git pull --ff-only
  exit 0
fi

# Fetch once, then merge that exact commit: the recorded incoming identities must match what Git checks out.
git fetch
incoming=$(git rev-parse --verify '@{u}')
old=$(git rev-parse HEAD)
saved=$(mktemp "${stubs}.XXXXXX")
for ref in "$old" "$incoming"; do
  for path in "$OLD_VAULT" "$NEW_VAULT"; do
    if oid=$(git rev-parse --verify "$ref:$path" 2>/dev/null); then
      verified_stub "$oid" || { rm -f -- "$saved"; die "$ref:$path is not a vault stub"; }
      printf '%s %s\n' "$path" "$oid" >>"$saved"
    fi
  done
done
mv -f -- "$saved" "$stubs"
# Atomic no-clobber publication. Sync the data and directory entries before touching the original.
publish_backup "$VAULT" || die "could not save the local vault in $backup"
restore() {
  local rc=$?
  trap - EXIT
  trap '' INT TERM
  if ! restore_vault; then recovery_failed; fi
  exit "$rc"
}
trap restore EXIT
trap 'exit 130' INT TERM
# Install HEAD's stub atomically while ciphertext is still hidden. Never clear the bit over ciphertext.
tmp=$(mktemp "$VAULT.pull.XXXXXX")
if ! { git show "HEAD:$VAULT" >"$tmp" && chmod 600 "$tmp" && mv -f -- "$tmp" "$VAULT"; }; then
  rm -f -- "$tmp"
  die "could not install the committed vault stub"
fi
git update-index --no-skip-worktree -- "$VAULT"
git merge --ff-only "$incoming"
stub_blob() { git rev-parse -q --verify "$1:$NEW_VAULT" 2>/dev/null || git rev-parse -q --verify "$1:$OLD_VAULT" 2>/dev/null; }
if [ "$(stub_blob "$old")" != "$(stub_blob HEAD)" ]; then  # a pure move of the stub is not a change
  printf 'NOTE: the vault stub changed upstream (new keys?): git diff %s HEAD -- %s %s, then make vault-edit\n' "${old:0:8}" "$OLD_VAULT" "$NEW_VAULT"
fi
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  # Pull is a top-level operation: even siblings under one wrapper must acquire independently.
  # Source only defines pull_main; the wrapper invokes it explicitly after a fresh acquisition.
  script=$(cd "$(dirname "$0")" && pwd -P)/${0##*/}
  # shellcheck source=scripts/vault-path.sh
  . "${script%/*}/vault-path.sh"
  vault_require_standard_git_environment || exit 1
  # shellcheck disable=SC2016 # The child shell expands its positional argument.
  exec python3 -I "${script%/*}/vault-lock.py" --fresh -- bash -c '. "$1"; pull_main' bash "$script"
fi
