#!/usr/bin/env bash
# github-ssh-keys.sh (make github-ssh-keys) — add every security-key SSH public key (~/.ssh/id_ed25519_sk.pub and each
# id_ed25519_sk_backup*.pub, made by make ssh-keys) to GitHub as an authentication key, and the commit-signing key
# (~/.ssh/id_ed25519_sk_signing.pub, from make vault-signing-key or make dotfiles) as a signing key. GitHub lists a
# user's keys publicly, so keys it already has are skipped without any token scope and a re-run is safe. Only a key
# that needs adding asks gh for its scope (admin:public_key, admin:ssh_signing_key), in a terminal. A signing-key scope
# added here is dropped again on exit: a token that can add signing keys can make any commit show as Verified.
# Known residual: if the drop fails every try (for example a network outage that outlasts the three tries), admin:ssh_signing_key
# stays on the token saved in this user's gh keyring (`gh auth status` lists it). The script then exits 1, prints the command and
# writes it to ~/.local/state/laptop-setup/github-scope-recovery.txt: gh auth refresh --hostname github.com --remove-scopes
# admin:ssh_signing_key. A later run that reads the token without the scope deletes the note.
# YUBIKEY_SYNC_ALLOW (set only by make yubikey-sync): newline-separated "BLOB NAME" entries; a file outside it is refused.
set -euo pipefail

die()  { printf '\033[0;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
ok()   { printf '\033[0;32mOK:    %s\033[0m\n' "$*"; }
note() { printf '\033[0;33mNOTE:  %s\033[0m\n' "$*"; }

host=github.com
# The token's scopes, as gh's X-OAuth-Scopes header lists them. Fails when gh fails or the header is missing (a header that is
# present and empty is a token with no scopes: that is a different answer, and prints an empty line).
read_scopes() {
  gh api --hostname "$host" -i user 2>/dev/null | tr -d '\r' |
    awk 'tolower($0) ~ /^x-oauth-scopes:/ { sub(/^[^:]*: */, ""); print; found = 1 } END { exit !found }'
}

# Signals are only RECORDED, from the first line to the last (an exit in a handler could skip the scope drop and the removal of
# the copies when a second signal arrives): interrupted holds the status of the last one (INT 130, TERM 143, HUP 129). The
# steps below call bail before going on, and finish gives that status at the end. SIGPIPE (a closed stdout) must not end the
# script either.
interrupted=""
trap 'interrupted=130' INT
trap 'interrupted=143' TERM
trap 'interrupted=129' HUP
trap '' PIPE
bail() { [[ -z $interrupted ]] || exit "$interrupted"; }

snapdir=""
cleanup_failed=""
drop_armed=""
cleanup_snapshots() {  # a failing rm is recorded, never fatal here
  [[ -z $snapdir ]] && return 0
  [[ $snapdir == /*/github-ssh-keys.* ]] || { cleanup_failed=1; return 0; }
  rm -rf -- "$snapdir" || cleanup_failed=1
}
cleanup_report() {  # prints and fails when the copies could not be removed
  [[ -z $cleanup_failed ]] && return 0
  printf '\033[0;31mERROR: %s\033[0m\n' "could not remove the private copies in $snapdir: remove that directory yourself" >&2 || true
  return 1
}
# Drop a signing-key scope this run asked for, on every exit path (a failed key add, a refresh that failed after the token was
# saved, a signal included). It re-reads what the token holds and refreshes only when the scope is there or the read failed
# (state unknown: a refresh that granted nothing needs no second browser step, but an unreadable token is not trusted). After
# ANY removal that failed or cannot be confirmed (a Ctrl-C that reached gh as well as this script, a network error, an answer
# without the scopes header) it reads again and tries up to three times in all, with a pause between (default 1 s;
# GITHUB_SSH_KEYS_RETRY_PAUSE, a number up to 5, is for the tests); a removal gh reports as done counts as dropped. Status 1:
# it could not be dropped; the recovery command is then also written to the note file (a hangup can close the terminal that
# shows the message), as a fresh 0600 file made by replacing the old one (a symlink there is not followed, and a directory
# there is refused). Any read that finds the scope absent deletes the note.
note_file=${HOME:-/nonexistent}/.local/state/laptop-setup/github-scope-recovery.txt
dropped() { if [[ -e $note_file || -L $note_file ]]; then rm -f -- "$note_file" || true; fi; return 0; }
scope_gone() { local now; now=$(read_scopes) && [[ ", $now, " != *", admin:ssh_signing_key, "* ]]; }
retry_pause() {
  local p=${GITHUB_SSH_KEYS_RETRY_PAUSE:-1}
  if [[ $p =~ ^[0-9]+(\.[0-9]+)?$ ]] && awk -v p="$p" 'BEGIN { exit !(p <= 5) }'; then printf '%s' "$p"; else printf 1; fi
}
write_note() {  # a failure here is reported by the caller, never ignored silently
  [[ ! -d $note_file ]] || return 1  # a directory, or a symlink to one: mv would move the note into it
  (
    umask 077
    tmp=""
    if mkdir -p -- "${note_file%/*}" && tmp=$(mktemp "${note_file%/*}/.recovery.XXXXXX") \
      && printf '%s admin:ssh_signing_key may still be on the gh token: gh auth refresh --hostname %s --remove-scopes admin:ssh_signing_key\n' "$(date +%FT%T)" "$host" > "$tmp" \
      && mv -f -- "$tmp" "$note_file"; then exit 0; fi
    [[ -z $tmp ]] || rm -f -- "$tmp"
    exit 1
  ) 2>/dev/null
}
drop_signing_scope() {
  local try where
  for try in 1 2 3; do
    if scope_gone; then dropped; return 0; fi
    [[ $try == 1 ]] || sleep "$(retry_pause)"
    printf 'Dropping admin:ssh_signing_key from the gh token again: follow the prompts.\n' || true
    if gh auth refresh --hostname "$host" --remove-scopes admin:ssh_signing_key; then dropped; return 0; fi
  done
  if scope_gone; then dropped; return 0; fi
  if write_note; then where="also written to $note_file"; else where="the note $note_file could NOT be written"; fi
  printf '\033[0;31mERROR: %s\033[0m\n' "could not drop admin:ssh_signing_key: gh auth refresh --hostname $host --remove-scopes admin:ssh_signing_key ($where)" >&2 || true
  return 1
}
# The one EXIT handler (no trap changes: they are in place from the top). It drops the scope BEFORE removing the copies (the
# drop can wait on a browser), then reports each failure. The status is a recorded signal's, else 1 for a failed drop or removal,
# else the one the script ended with.
finish() {
  local rc=$? fail=""
  set +e
  [[ -z $drop_armed ]] || drop_signing_scope || fail=1
  cleanup_snapshots
  cleanup_report || fail=1
  if [[ -n $interrupted ]]; then rc=$interrupted; elif [[ -n $fail ]]; then rc=1; fi
  exit "$rc"
}
trap finish EXIT

command -v gh >/dev/null || die "gh not found: run make packages"
gh auth status --hostname "$host" >/dev/null 2>&1 || die "gh is not logged in: gh auth login"
pubs=()
for pub in "$HOME/.ssh/id_ed25519_sk.pub" "$HOME"/.ssh/id_ed25519_sk_backup*.pub; do [[ -f $pub ]] && pubs+=("$pub"); done
[[ ${#pubs[@]} -gt 0 ]] || die "no ~/.ssh/id_ed25519_sk*.pub: run make ssh-keys first"

login=$(gh api --hostname "$host" user --jq .login) || die "cannot read the GitHub user from gh"
list_keys() { gh api --hostname "$host" --paginate "users/$login/$1" --jq '.[].key'; }
# known BLOB LIST: the key blob is in the list GitHub returned
known() { printf '%s\n' "$2" | awk -v b="$1" '$2 == b { found = 1 } END { exit !found }'; }
# The key blob is the second field of the first line; make yubikey-sync finds it with a regex over that line. They agree on a key
# line, and if they ever differ the allowlist entry does not match and the file is refused (fail safe).
blob() { local _ b; read -r _ b _ < "$1" || true; printf '%s' "$b"; }

auth_missing=()
registered=$(list_keys keys) || die "cannot list $login's GitHub SSH keys"
for pub in "${pubs[@]}"; do
  if known "$(blob "$pub")" "$registered"; then ok "$pub is already on GitHub (authentication)"; else auth_missing+=("$pub"); fi
done
signing="$HOME/.ssh/id_ed25519_sk_signing.pub"
signing_missing=""
if [[ ! -f $signing ]]; then
  note "no $signing, signing key skipped (make dotfiles or make vault-signing-key)"
else
  signing_registered=$(list_keys ssh_signing_keys) || die "cannot list $login's GitHub SSH signing keys"
  if known "$(blob "$signing")" "$signing_registered"; then ok "$signing is already on GitHub (signing)"; else signing_missing=$signing; fi
fi

# The token's scopes (write: or admin: both allow adding keys).
scopes_unread=""
scopes=$(read_scopes) || { scopes=""; scopes_unread=1; }  # only a run that has a key to add needs them: see below
has_scope() { [[ ", $scopes, " == *", admin:$1, "* || ", $scopes, " == *", write:$1, "* ]]; }
# A token that can add signing keys can make any commit show as Verified: one this run did not grant is pointed out on
# every exit path (dropping it needs the browser), with the scope names it actually holds.
held_signing=()
for s in admin write; do [[ ", $scopes, " == *", $s:ssh_signing_key, "* ]] && held_signing+=("$s:ssh_signing_key"); done
if [[ ${#held_signing[@]} -gt 0 ]]; then
  note "the gh token can add signing keys; drop that: gh auth refresh --hostname $host --remove-scopes $(IFS=,; printf '%s' "${held_signing[*]}")"
fi
# a read that shows the token without the scope makes an older recovery note stale
[[ -n $scopes_unread || ", $scopes, " == *", admin:ssh_signing_key, "* ]] || dropped
[[ ${#auth_missing[@]} -gt 0 || -n $signing_missing ]] || exit 0
[[ -z $scopes_unread ]] || die "cannot read the gh token's scopes (no X-OAuth-Scopes header): nothing was added"

# Copy every file this run will add into a private directory (mode 700, removed on every exit path) BEFORE any scope is
# requested: the browser step below can take minutes, and a file swapped during it must not be the one uploaded. Everything
# after this point (the allowlist check, the title, the upload) reads the copies, which keep the original file names.
# The handlers at the top of this file are already installed and cleanup tolerates a path not yet set; bash runs a trapped
# signal after the foreground command (mktemp inside the substitution) finishes, so the assignment has happened by then. A
# SIGKILL leaves the directory. TMPDIR must be absolute (a relative one would make the removal run on a relative path), and the
# removal refuses any path that is not an absolute github-ssh-keys.* one.
tmproot=${TMPDIR:-/tmp}
[[ $tmproot == /* ]] || die "TMPDIR must be an absolute path (it is '$tmproot'): nothing was added"
snapdir=$(mktemp -d "$tmproot/github-ssh-keys.XXXXXX") || die "cannot make a private temporary directory"
snapn=0
snapshot() {  # snapshot FILE: its copy is in $snapped
  snapn=$((snapn + 1))
  bail
  if ! mkdir "$snapdir/$snapn" || ! cp -- "$1" "$snapdir/$snapn/${1##*/}"; then die "cannot copy $1"; fi
  snapped="$snapdir/$snapn/${1##*/}"
}
snap_auth=()
for pub in ${auth_missing[@]+"${auth_missing[@]}"}; do snapshot "$pub"; snap_auth+=("$snapped"); done
snap_signing=""
if [[ -n $signing_missing ]]; then snapshot "$signing_missing"; snap_signing=$snapped; fi

# make yubikey-sync names the files its plan showed (YUBIKEY_SYNC_ALLOW: one "BLOB NAME" entry per line): any other file this
# run would add, and any whose key differs from the one shown, is refused before a scope is requested or a key is added, so a
# file that appeared or changed after the plan goes nowhere. A name is compared whole against whole entries (never as a
# substring of the joined list), and a name with a newline is refused. The copies are checked, and the copies are uploaded.
if [[ -n ${YUBIKEY_SYNC_ALLOW+set} ]]; then
  allowed=()
  while IFS= read -r entry; do allowed+=("$entry"); done <<< "$YUBIKEY_SYNC_ALLOW"
  cands=(${snap_auth[@]+"${snap_auth[@]}"} ${snap_signing:+"$snap_signing"})
  for f in ${cands[@]+"${cands[@]}"}; do
    name=${f##*/}
    [[ $name != *$'\n'* ]] || die "a key file with a newline in its name would be added: nothing was added; run make github-ssh-keys yourself"
    want="$(blob "$f") $name"
    listed=""
    for entry in ${allowed[@]+"${allowed[@]}"}; do [[ $entry == "$want" ]] && listed=1; done
    [[ -n $listed ]] \
      || die "$name would be added, but make yubikey-sync did not list it (or its key changed): nothing was added; run make github-ssh-keys yourself, or make yubikey-sync again"
  done
fi

# Ask only for the scopes the missing keys need and the token lacks.
need=()
[[ ${#auth_missing[@]} -gt 0 ]] && ! has_scope public_key && need+=(admin:public_key)
[[ -n $signing_missing ]] && ! has_scope ssh_signing_key && need+=(admin:ssh_signing_key)
unscoped=""
if [[ ${#need[@]} -gt 0 && ! -t 0 ]]; then  # no terminal for the browser step: add what the token allows, then fail
  unscoped="the gh token lacks ${need[*]} to add the remaining keys: run make github-ssh-keys in a terminal"
  [[ " ${need[*]} " != *" admin:public_key "* ]] || { auth_missing=(); snap_auth=(); }
  [[ " ${need[*]} " != *" admin:ssh_signing_key "* ]] || { signing_missing=""; snap_signing=""; }
elif [[ ${#need[@]} -gt 0 ]]; then
  printf 'gh needs %s to add the missing keys: follow the prompts.\n' "${need[*]}"
  # armed BEFORE the refresh: it can save the grant and then fail, or be signalled, and the scope must still be dropped
  if [[ " ${need[*]} " == *" admin:ssh_signing_key "* ]]; then drop_armed=1; fi
  request=$(IFS=,; printf '%s' "${need[*]}")
  bail
  gh auth refresh --hostname "$host" --scopes "$request"
  bail  # a signal during the browser step: nothing is added
fi

add_key() {  # add_key COPY TYPE ORIGINAL: uploads the copy made before any scope step
  local comment title
  read -r _ _ comment _ < "$1" || true
  title=${comment:-$(basename "$1" .pub)}
  bail
  gh ssh-key add "$1" --title "$title" --type "$2" >/dev/null || die "gh ssh-key add $3 ($2) failed"
  ok "added $3 to GitHub ($2)"
}
for ((i = 0; i < ${#snap_auth[@]}; i++)); do add_key "${snap_auth[$i]}" authentication "${auth_missing[$i]}"; done
[[ -z $snap_signing ]] || add_key "$snap_signing" signing "$signing_missing"
[[ -z $unscoped ]] || die "$unscoped"
