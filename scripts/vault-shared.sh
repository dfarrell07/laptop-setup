#!/usr/bin/env bash
# vault-shared.sh: one Ansible vault shared by every machine (docs/shared-vault.md), kept in the owner's private
# laptop-secrets repository:
#
#   vault.yml       the Ansible vault, encrypted with a random password
#   vault-pass.age  that password, encrypted with age to every enrolled YubiKey (age-plugin-yubikey, PIV)
#   recipients      the enrolled keys' public age recipients
#
# The resolved local vault is the working copy; this script keeps it in step with the
# shared one. scripts/vault-pass.sh becomes `age -d` of vault-pass.age (a YubiKey PIN and touch). Any enrolled key
# opens the vault on any machine; dropping a key is a recipients change plus a new password, nothing to reprogram.
#
#   init                 first machine: move this machine's vault into the shared repository (once)
#   join                 another machine: use the shared vault (its own vault is kept aside)
#   add-key [--no-pin]   enrol the plugged-in YubiKey (--no-pin: a spare opened by touch alone); RECIPIENT=age1...
#                        adds a recipient enrolled elsewhere instead
#   remove-key RECIPIENT drop a recipient and re-encrypt a NEW password (the old one stays in git history)
#   pull                 fetch the shared vault into the local working copy
#   refresh-helper       bring scripts/vault-pass.sh up to this version (no network, no key; make pull does it)
#   edit | view         edit (then commit and push) or view the shared vault
#   acli-token           set vault_acli_api_token (asked for, never echoed), then commit and push
#   gh-review-token      set vault_gh_review_token (asked for, never echoed), then commit and push
#   drive-token ACCOUNT CONF  set vault_drive_tokens.ACCOUNT from rclone's CONF (never echoed), then commit and push
#                             (--with-client after CONF: the remote's OAuth client too, make drive-connect)
#   merge FILE [--force] [--dry-run] [--add-auth-keys]  merge a private YAML fragment (FILE.age: opened with a YubiKey
#                        into a 0600 file on tmpfs, removed afterwards), then commit and push
#   agent-notes [REPO]   make vault_agent_notes (the agent-notes store's keys) if absent, commit and push it, then set
#                        this machine up from it (make agent-notes-init)
#   status               what is set up here (no secrets)
#
# Environment: SECRETS_DIR (default ~/src/<dotfiles_github_user>/laptop-secrets), SECRETS_REMOTE (default its GitHub
# HTTPS URL), VAULT_AGE_IDENTITIES (default ~/.config/laptop-setup/age-identities: YubiKey identity stubs, not
# secrets), FORCE=1 (approve a changed recipients list on this machine).
set -euo pipefail
# SECURITY: this script decrypts the vault password; never let xtrace record it.
{ set +x; } 2>/dev/null
# git output here is shown inline (a pager would hide the prompt that follows it).
export GIT_PAGER=cat
# shellcheck source=scripts/vault-path.sh
. "$(dirname "$0")/vault-path.sh"
vault_require_standard_git_environment || exit 1
vault_run_locked "$(dirname "$0")/.." "$@"
cd "$(dirname "$0")/.."
CHECKOUT_ROOT=$(pwd -P)
VAULT=$(vault_path) || exit 1
PASS_SH=scripts/vault-pass.sh
DISPATCH=scripts/verify-ansible-args.sh
MARK='# laptop-setup shared vault helper (scripts/vault-shared.sh)'
CONF=${XDG_CONFIG_HOME:-$HOME/.config}/laptop-setup
IDS=${VAULT_AGE_IDENTITIES:-$CONF/age-identities}
APPROVED=$CONF/age-recipients-approved
if [[ -n ${NO_COLOR:-} ]]; then R='' G='' Y='' N=''; else R='\033[0;31m' G='\033[0;32m' Y='\033[0;33m' N='\033[0m'; fi
die()  { printf "${R}ERROR: %s${N}\n" "$*" >&2; exit 1; }
ok()   { printf "${G}OK:    %s${N}\n" "$*"; }
warn() { printf "${Y}WARN:  %s${N}\n" "$*" >&2; }
# The YubiKey often waits in silence: age-plugin-yubikey asks for the PIN only on the first use after plugging in and
# may show no touch prompt, and ykman's and ssh's prompts drown in the collection checks and the commit hook's output.
# So every step that needs the key says so itself, on stderr (stdout may be the vault password), the moment it starts
# waiting, with a terminal bell. The generated helpers below carry the same line (CUE_SH).
# The key choice lives in yubikey-lib.sh (sourced here and copied into each generated helper): only plugged-in enrolled
# keys reach age, and with none plugged in it waits for one instead of letting age ask about each missing key.
LIB=scripts/yubikey-lib.sh
# shellcheck source=scripts/yubikey-lib.sh
. "$LIB"
release_card() { yk_release; }
yk() { release_card; printf '\n>>> YubiKey: %s\n' "$*" >&2; [[ ! -t 2 ]] || printf '\a' >&2; return 0; }
CUE_SH="printf '\\n>>> YubiKey: enter its PIV PIN if asked, then touch it when it blinks (opening the vault password)\\n' >&2; [ ! -t 2 ] || printf '\\a' >&2"
# age_open FILE [RECIPIENTS]: FILE opened with the plugged-in enrolled keys (waiting for one if none is plugged in).
age_open() {
  local ids
  ids=$(yk_wait_ids "$IDS" "${2:-$S/recipients}") || return 1
  printf '%s\n' "$ids" | age -d -i - "$1"
}
# The same for the POSIX sh helpers: lines that open $1 with the keys $IDS or the recipients file $2 enrol. smoke-test.sh
# reads the paths from the yk_wait_ids and age lines.
age_lines() {
  [[ $IDS$1$2 != *"'"* ]] || die "a path with a single quote cannot go in the helper: $IDS $1 $2"
  printf '%s\n' "_ids=\$(yk_wait_ids '$IDS' '$2') || exit 1" "$CUE_SH" \
    "printf '%s\\n' \"\$_ids\" | age -d -i - '$1'"
}
# A helper that prints the password sealed in $1 for the recipients in $2: the key choice, the cue, then age.
age_helper() { printf '#!/bin/sh\n{ set +x; } 2>/dev/null\n'; cat "$LIB"; age_lines "$1" "$2"; }
is_vault() { head -c 14 "$1" 2>/dev/null | grep -qF "\$ANSIBLE_VAULT"; }
need() { command -v "$1" >/dev/null || die "$1 is not installed: sudo dnf install $1 (Fedora; age-plugin-yubikey: make packages) or brew install $2 (macOS)"; }

github_user() {
  awk -F: '/^dotfiles_github_user:/ { v=$2; sub(/#.*/, "", v); sub(/!unsafe/, "", v); gsub(/[ \047"]/, "", v); print v; exit }' \
    config.yml 2>/dev/null
}
user=$(github_user || true)
[[ $user =~ ^[A-Za-z0-9-]+$ && $user != CHANGE_ME ]] || user=''
SECRETS_DIR=${SECRETS_DIR:-${user:+$HOME/src/$user/laptop-secrets}}
SECRETS_REMOTE=${SECRETS_REMOTE:-${user:+https://github.com/$user/laptop-secrets.git}}
SIGNERS=${VAULT_ALLOWED_SIGNERS:-$CONF/vault-allowed-signers}
S=$SECRETS_DIR
need_dir() {
  [[ -n $S ]] || die "set dotfiles_github_user in config.yml (or SECRETS_DIR)"
  [[ $S != *"'"* && $IDS != *"'"* ]] || die "SECRETS_DIR and the identities path must not contain a quote"
}

# The recipients a file lists (comments and blank lines dropped), sorted, once each.
recipients_of() { [[ -f $1 ]] && grep -Ev '^[[:space:]]*(#|$)' "$1" | tr -d ' \t' | sort -u || true; }
shared_helper() { [[ -f $PASS_SH ]] && grep -qxF "$MARK" "$PASS_SH"; }
active() { [[ -n $S ]] && shared_helper && [[ -f $S/vault-pass.age ]]; }

helper_text() {
  # checked here too: age_lines' own check runs in the command substitution below, where die would not stop this
  [[ $IDS$S != *"'"* ]] || die "a path with a single quote cannot go in the helper: $IDS $S"
  cat <<EOF
#!/bin/sh
$MARK
# Prints the vault password: age opens $S/vault-pass.age with a plugged-in enrolled YubiKey (PIN, touch).
{ set +x; } 2>/dev/null
$(cat "$LIB")
$(age_lines "$S/vault-pass.age" "$S/recipients")
EOF
}
write_helper() {
  local tmp
  tmp=$(mktemp "$PASS_SH.XXXXXX")
  helper_text >"$tmp"
  chmod 700 "$tmp"
  mv -f "$tmp" "$PASS_SH"
  (cd scripts && sha256sum vault-pass.sh >vault-pass.sh.sha256)
}

# Refuse to encrypt the password to a recipients list this machine has not approved: anyone who can push to the
# secrets repository could add their own key (Health's design). FORCE=1 approves the current list here.
check_approved() {  # $1: a recipient being removed, which need not be approved here
  local now extra
  now=$(recipients_of "$S/recipients" | grep -vxF "${1:-age1-none}" || true)
  [[ -n $now ]] || die "no recipients in $S/recipients: make vault-add-key"
  extra=$(comm -13 <(recipients_of "$APPROVED") <(printf '%s\n' "$now"))
  if [[ -n $extra && ${FORCE:-} != 1 ]]; then
    printf '%s\n' "$extra" | sed 's/^/  not approved here: /' >&2
    die "the recipients list has keys this machine never approved: check them (git -C $S log -p recipients), then FORCE=1"
  fi
  approve
}
approve() { mkdir -p "$CONF" && recipients_of "$S/recipients" >"$APPROVED" && chmod 600 "$APPROVED"; }

# Encrypt a password from stdin to a recipients file ($1, default the repository's), replacing vault-pass.age only
# once age has succeeded.
seal_password() {
  local tmp list=${1:-$S/recipients}
  tmp=$(mktemp "$S/.vault-pass.age.XXXXXX")
  if ! age -R "$list" -o "$tmp"; then rm -f "$tmp"; die "age could not encrypt to $list"; fi
  mv -f "$tmp" "$S/vault-pass.age"
}

# Bring the clone up to date before using or changing anything. The upstream commit is resolved once to a SHA; its
# whole history must be signed (verified SHAs are cached) and descend from the last commit this machine accepted (no
# rollback to an older signed state, which could bring back a removed key); its tree is checked; and then exactly that
# SHA is fast-forwarded to. An empty new repository has no upstream yet.
LAST_SEEN=$CONF/vault-last-seen
VERIFIED=$CONF/vault-verified-commits
sync_clone() {
  local target='' local_only=false
  # The working files must be HEAD's exactly (a deleted or renamed recipients file would let add-key drop every other
  # key), except a clone whose first join stopped before checkout, which has no tracked files at all yet.
  local present
  present=$(git -C "$S" ls-files 2>/dev/null | while IFS= read -r f; do [[ ! -e $S/$f ]] || printf x; done)
  [[ -z $present || -z $(git -C "$S" status --porcelain 2>/dev/null | grep -v '^??') ]] ||
    die "$S has uncommitted changes (an interrupted run?): inspect git -C $S status, then git -C $S checkout -- . to drop them"
  # --prune when the newest is required: a renamed or deleted branch must not leave a stale origin ref to read
  if ! git -C "$S" fetch -q ${FETCH_REQUIRED:+--prune} 2>/dev/null; then
    [[ -z ${FETCH_REQUIRED:-} ]] || die "could not fetch $S: this command needs the newest shared vault (offline?)"
    warn "could not fetch $S (offline?): using the local clone"
  elif ! target=$(git -C "$S" rev-parse -q --verify '@{u}^{commit}' 2>/dev/null); then
    [[ -z ${FETCH_REQUIRED:-} ]] || die "$S follows no upstream branch: this command needs the newest shared vault (git -C $S branch -u origin/main)"
  fi
  if [[ -z $target ]]; then
    local_only=true
    if ! target=$(git -C "$S" rev-parse -q --verify 'HEAD^{commit}'); then
      # Only initial enrolment in a new clone can proceed without a commit.
      local branch refs
      branch=$(git -C "$S" symbolic-ref -q HEAD) || die "cannot resolve HEAD in $S"
      refs=$(git -C "$S" for-each-ref --format='%(refname)') || die "cannot read refs in $S"
      [[ ${1:-} == allow-empty && $branch == refs/heads/* && -z $refs && ! -e $LAST_SEEN ]] ||
        die "cannot resolve HEAD in $S"
      return 0
    fi
  fi
  no_rollback "$target"
  git -C "$S" merge-base --is-ancestor HEAD "$target" ||
    die "$S has local commits not on GitHub: push them (git -C $S push) or drop them (git -C $S reset --hard $(cat "$LAST_SEEN" 2>/dev/null || echo '<the last commit you trust>'))"
  verify_all "$target"
  check_tree "$target"
  if ! $local_only; then
    git -C "$S" merge -q --ff-only "$target" || die "git merge in $S failed: resolve it there (git -C $S status), then re-run"
  fi
  seen "$target"
  $local_only || ! active || install_local
}
seen() { mkdir -p "$CONF" && printf '%s\n' "$1" >"$LAST_SEEN" && chmod 600 "$LAST_SEEN"; }
no_rollback() {
  local last answer
  last=$(cat "$LAST_SEEN" 2>/dev/null || true)
  if [[ -z $last ]]; then
    # A machine with no record yet cannot tell a rolled-back history from the real one: show what it would trust.
    printf 'The shared vault on GitHub is at:\n' >&2
    git -C "$S" log -1 --format='  %h %ci %s' "$1" >&2
    [[ -z ${VAULT_JOIN_CONFIRMED:-} ]] || return 0
    [[ -t 0 ]] || die "confirm the newest vault change in a terminal (make vault-join)"
    read -r -p "Is that the newest change you made to the vault? [y/N] " answer
    [[ $answer == [yY] ]] || die "not confirmed: nothing was used"
    return 0
  fi
  git -C "$S" merge-base --is-ancestor "$last" "$1" 2>/dev/null ||
    die "GitHub's laptop-secrets no longer contains $last, the last commit this machine accepted: its history was rewritten (a rollback could bring back a removed key). Find out why before using it; to accept it anyway: rm $LAST_SEEN"
}
new_password() { python3 -I -c 'import secrets; print(secrets.token_urlsafe(48))'; }

# Trust comes from commit signatures, not from age: age does not say who encrypted a file, so anyone who can push
# could seal a password of their own choosing to your keys. Every commit must carry a signature by one of the owner's
# SSH signing keys: those in ~/.config/git/allowed_signers, else the ones GitHub lists for the owner (fetched once).
# A signer list's entries as "<options exactly as written, or empty>|<keytype key>", principals dropped (the vault
# accepts any committer). ssh-keygen itself interprets the options (namespaces, valid-before, verify-required...), so
# they pass through unchanged; only a certificate authority line is skipped (not a plain signing key).
signer_entries() {
  grep -Ev '^[[:space:]]*(#|$)' "$1" 2>/dev/null | awk '{
    for (i = 2; i <= NF; i++) if ($i ~ /^(sk-)?ssh-[a-z0-9@.-]+$/ && i < NF) break
    if (i > NF) next
    opts = ""
    for (k = 2; k < i; k++) opts = opts (opts == "" ? "" : " ") $k
    if (tolower(opts) ~ /(^|,)[[:space:]]*cert-authority/) next
    print opts "|" $i " " $(i + 1)
  }'
}
ensure_signers() {
  [[ -n ${SIGNERS_READY:-} ]] && return 0
  mkdir -p "$CONF" && chmod 700 "$CONF"
  local entries='' from='' pins raw
  # Optional pin (config.yml secrets_signing_fingerprints: "SHA256:... SHA256:..."; public values): only keys with
  # these fingerprints are ever trusted, from any source, the cached list included.
  raw=$(grep -m1 '^secrets_signing_fingerprints:' config.yml 2>/dev/null || true)
  [[ -z $raw || $raw =~ :[[:space:]]*[^[:space:]#] ]] ||
    die "secrets_signing_fingerprints in config.yml must be one quoted string (\"SHA256:... SHA256:...\"), not a list"
  pins=${VAULT_SIGNING_FINGERPRINTS:-$(printf '%s' "$raw" | sed 's/^secrets_signing_fingerprints:[[:space:]]*//; s/[[:space:]]#.*//; s/^!unsafe[[:space:]]*//' | tr -d "\"'")}
  # Rebuilt every run from allowed_signers (managed by make ssh), so a retired key stops being trusted; its
  # its options pass through to ssh-keygen (valid-before compares the commit's own date, so it is a weak limit).
  if [[ -s $HOME/.config/git/allowed_signers ]]; then
    entries=$(signer_entries "$HOME/.config/git/allowed_signers"); from=allowed_signers
  elif [[ -s $SIGNERS && -z ${VAULT_SIGNERS_REFRESH:-} ]]; then
    entries=$(signer_entries "$SIGNERS"); from=cache  # confirmed on an earlier run
  elif [[ -n $user ]] && command -v gh >/dev/null; then
    entries=$(gh api "users/$user/ssh_signing_keys" --jq '.[].key' 2>/dev/null |
      grep -oE '(sk-)?ssh-[a-z0-9@.-]+ [A-Za-z0-9+/=]+' | sed 's/^/namespaces="git"|/' || true)
    from=github
  fi
  [[ -n $entries ]] || die "no SSH signing key to check the shared vault's commits: make ssh (writes ~/.config/git/allowed_signers from the vault), or put your signing key on GitHub with make github-ssh-keys"
  local opts key fp kept=''
  while IFS='|' read -r opts key; do
    fp=$(printf '%s\n' "$key" | ssh-keygen -lf - 2>/dev/null | awk '{print $2}' || true)
    [[ -n $fp ]] || continue
    if [[ -n $pins ]] && [[ " $pins " != *" $fp "* ]]; then continue; fi
    kept+="* ${opts:+$opts }$key"$'\n'
    [[ $from == cache ]] || printf '  signer: %s (%s)\n' "$fp" "$from"
  done <<<"$entries"
  [[ -n $kept ]] || die "none of the signing keys from $from match secrets_signing_fingerprints in config.yml"
  if [[ $from == github && -z $pins ]]; then
    # Keys GitHub lists are only as trustworthy as the GitHub account that can also push: confirm them by eye once.
    [[ -t 0 ]] || die "confirm the signing keys above in a terminal, or pin them (secrets_signing_fingerprints in config.yml), or run make ssh first"
    local answer
    read -r -p "Are these your signing keys (compare: ssh-keygen -lf <your signing key>.pub)? [y/N] " answer
    [[ $answer == [yY] ]] || die "not confirmed: nothing was trusted"
  fi
  printf '%s' "$kept" >"$SIGNERS.tmp.$$" && chmod 600 "$SIGNERS.tmp.$$" && mv -f "$SIGNERS.tmp.$$" "$SIGNERS"
  # The verified-commit cache belongs to this signer set: a different set re-verifies everything.
  VERIFIED=$CONF/vault-verified-$(sha256sum "$SIGNERS" | cut -c1-16)
  SIGNERS_READY=1
}
verify_all() {  # every commit reachable from $1 must be signed by an allowed signer
  local c commits
  commits=$(git -C "$S" rev-list "$1") || die "cannot read history of $1 in $S"
  [[ -n $commits ]] || die "no commits found for $1 in $S"
  ensure_signers
  mkdir -p "$CONF" && chmod 700 "$CONF" && touch "$VERIFIED" && chmod 600 "$VERIFIED"
  for c in $commits; do
    grep -qxF "$c" "$VERIFIED" && continue
    # An SSH signature only: verify-commit would also accept an OpenPGP one from any key gpg trusts.
    [[ $(git -C "$S" cat-file commit "$c" | sed '/^$/q' | grep -c '^gpgsig ') == 1 ]] &&
      git -C "$S" cat-file commit "$c" | sed '/^$/q' | grep -q '^gpgsig -----BEGIN SSH SIGNATURE-----' &&
      git -C "$S" -c gpg.ssh.allowedSignersFile="$SIGNERS" -c gpg.program=false -c gpg.openpgp.program=false \
        -c gpg.x509.program=false -c gpg.ssh.program=/usr/bin/ssh-keygen verify-commit "$c" >/dev/null 2>&1 ||
      die "commit $c in $S is not signed by your signing key: nothing was merged or used. Inspect it (git -C $S show --show-signature $c)"
    printf '%s\n' "$c" >>"$VERIFIED"
  done
}
# No symlinks or odd files in the repository: the script writes next to them.
check_tree() {
  local bad
  bad=$(git -C "$S" ls-tree -r "$1" | awk '$1 != "100644" && $1 != "100755" {print $4}')
  [[ -z $bad ]] || die "$S holds non-regular files ($bad): refusing to use it"
  for f in vault.yml vault-pass.age recipients; do
    [[ ! -L $S/$f ]] || die "$S/$f is a symlink: refusing to use it"
  done
}

# A change to the shared repository is all or nothing until it is pushed: txn_begin saves vault.yml, vault-pass.age,
# recipients and HEAD; any failure or interrupt before txn_end restores them (and drops an unpushed commit).
txn_begin() {
  mkdir -p "$CONF" && chmod 700 "$CONF"
  TXN_DIR=$(mktemp -d "$CONF/txn.XXXXXX")
  TXN_HEAD=$(git -C "$S" rev-parse -q --verify HEAD 2>/dev/null || true)
  local f
  for f in vault.yml vault-pass.age recipients; do [[ ! -f $S/$f ]] || cp -p "$S/$f" "$TXN_DIR/$f"; done
  trap 'txn_rollback' EXIT
  trap 'exit 130' INT TERM
}
txn_end() { trap - EXIT; trap 'exit 130' INT TERM; [[ -z ${TXN_DIR:-} ]] || rm -rf "$TXN_DIR"; TXN_DIR=''; }
txn_rollback() {
  local rc=$? f remote
  trap - EXIT
  set +e  # the restore runs to the end even when a step in it fails (offline: ls-remote fails too)
  trap '' INT TERM  # a second Ctrl-C must not stop the restore halfway
  # Interrupted while git push was finishing: if GitHub already has the new commit, the change is done, not undone.
  if [[ -n ${TXN_PUSHING:-} ]]; then
    remote=$(exec 9>&-; timeout 20 git -C "$S" ls-remote origin "refs/heads/$(git -C "$S" symbolic-ref --short HEAD 2>/dev/null)" 2>/dev/null | cut -f1)
    if [[ $remote == "$TXN_PUSHING" ]]; then
      rm -rf "$TXN_DIR"
      seen "$TXN_PUSHING"
      warn "interrupted after the push reached GitHub: the change is in place; run make vault-pull to finish here"
      exit "$rc"
    fi
  fi
  [[ -z ${TXN_UNDO:-} ]] || "$TXN_UNDO"
  local broken=0
  for f in vault.yml vault-pass.age recipients; do
    if [[ -f $TXN_DIR/$f ]]; then cp -p "$TXN_DIR/$f" "$S/$f" || broken=1; else rm -f "$S/$f" || broken=1; fi
  done
  if [[ -n $TXN_HEAD ]]; then git -C "$S" reset -q "$TXN_HEAD" 2>/dev/null || true
  elif git -C "$S" rev-parse -q --verify HEAD >/dev/null 2>&1; then git -C "$S" update-ref -d HEAD 2>/dev/null || true; fi
  git -C "$S" reset -q 2>/dev/null || true
  if [[ $broken != 0 ]]; then
    warn "stopped, and restoring $S failed: the previous files are kept in $TXN_DIR; copy them back (cp -p $TXN_DIR/* $S/) before running anything else"
    exit "$rc"
  fi
  rm -rf "$TXN_DIR"
  warn "stopped before the change was pushed: the shared vault is as it was; run the command again"
  exit "$rc"
}

# The signing key is a FIDO key handle that only one YubiKey can use, while any enrolled key opens the vault. Each
# signed commit records the serial of the YubiKey that signed it (when exactly one was plugged in), so the next one can
# name the key it needs before ssh asks for a passphrase and PIN that would end in "invalid format".
SIGNING_KEYS=$CONF/signing-yubikeys
plugged_serials() { yk_plugged_serials; }
# Before signing: when the recorded signing key is not plugged in, one message, then a check every second until it
# is (YUBIKEY_WAIT seconds, default 300), no question asked. Enter (or Ctrl-D) signs with the plugged-in key anyway.
want_signing_key() {
  [[ -s $SIGNING_KEYS ]] || return 0
  command -v ykman >/dev/null || return 0
  local want plugged said='' rc left=${YUBIKEY_WAIT:-300}
  [[ $left =~ ^[0-9]+$ ]] || left=300
  want=$(grep -E '^[0-9]+$' "$SIGNING_KEYS" | sort -nu | paste -sd' ' - || true)
  [[ -n $want ]] || return 0
  while true; do
    plugged=$(plugged_serials | paste -sd' ' - || true)
    if [[ -n $plugged ]] && grep -qxFf <(tr ' ' '\n' <<<"$want") <(tr ' ' '\n' <<<"$plugged"); then
      [[ -z $said ]] || printf '>>> YubiKey: found it\n' >&2
      return 0
    fi
    if [[ -z $said ]]; then
      yk "the signing key is on YubiKey ${want// / or } (plugged in now: ${plugged:-none}): plug it in"
      [[ -t 0 && -t 2 ]] || return 0
      printf '    Waiting up to %ss; Enter signs with the plugged-in key anyway (recorded if it signs; to forget the\n' "$left" >&2
      printf '    old ones, delete %s); Ctrl-C stops, nothing is pushed.\n' "$SIGNING_KEYS" >&2
      said=1
    fi
    if ((left <= 0)); then
      printf '>>> YubiKey: signing with the plugged-in key (%s)\n' "${plugged:-none}" >&2
      return 0
    fi
    rc=0
    read -r -t 1 _ || rc=$?
    # a line (or, on bash 4+, end of input): sign with what is plugged in. bash 3.2 (macOS /bin/bash) returns 1 on a
    # timeout as on end of input, so there only Enter stops the wait.
    ((rc > 128 || (rc == 1 && BASH_VERSINFO[0] < 4))) || return 0
    left=$((left - 1))
  done
}
record_signing_key() {
  local plugged
  plugged=$(plugged_serials)
  [[ -n $plugged && $(wc -l <<<"$plugged") -eq 1 ]] || return 0
  mkdir -p "$CONF" && touch "$SIGNING_KEYS" && chmod 600 "$SIGNING_KEYS"
  grep -qxF "$plugged" "$SIGNING_KEYS" || printf '%s\n' "$plugged" >>"$SIGNING_KEYS"
}

commit_push() {
  local f
  for f in vault.yml vault-pass.age recipients .gitattributes README.md; do
    [[ ! -e $S/$f ]] || git -C "$S" add -- "$f"
  done
  if git -C "$S" diff --cached --quiet; then return 0; fi
  # Signed, always: the other machines refuse an unsigned commit (a touch of the signing YubiKey). git runs the SSH
  # signing program after the commit hooks, so a wrapper around it gives the cue at that moment. git keeps that
  # program's stderr to itself (shown only on failure), so the cue goes to the terminal, as ssh's own prompts do.
  local signer sign_wrap=${TXN_DIR:-$CONF}/sign-cue tty=${VAULT_CUE_TTY:-/dev/tty}
  signer=$(git -C "$S" config gpg.ssh.program 2>/dev/null || echo ssh-keygen)
  printf '#!/bin/sh\n%s\nexec %q "$@"\n' \
    "{ printf '\\n>>> YubiKey: signing the commit: the signing key file'\\''s passphrase if it asks, then the YubiKey FIDO2 PIN (not the PIV PIN), then touch it when it blinks\\n\\a' >$(printf %q "$tty"); } 2>/dev/null || true" \
    "$signer" >"$sign_wrap"
  chmod 700 "$sign_wrap"
  want_signing_key
  # ssh-keygen's reasons are terse: "invalid format" is a YubiKey without this key handle, and "incorrect passphrase"
  # is the key file's passphrase or, after the touch prompt, the FIDO2 PIN. The prompts go to the terminal, so only
  # git's and the hooks' messages land in the file, shown once the commit ends. It sits beside sign-cue, in the
  # transaction directory that rollback removes, and is created 0600.
  local commit_err=${TXN_DIR:-$CONF}/sign-err rc=0
  (umask 077 && : >"$commit_err")
  git -C "$S" -c gpg.ssh.program="$sign_wrap" commit -q -s -S -m "$1" 2>"$commit_err" || rc=$?
  cat "$commit_err" >&2
  if [[ $rc != 0 ]]; then
    local why plugged
    plugged=$(plugged_serials | paste -sd' ' - || true)
    if grep -q 'invalid format' "$commit_err"; then
      why="YubiKey ${plugged:-plugged in} does not hold the signing key: plug in the one that does"
    elif grep -q 'incorrect passphrase' "$commit_err"; then
      why="a wrong passphrase for the key file, or a wrong FIDO2 PIN at \"Enter PIN for ED25519-SK key\" (the PIN make ssh-keys set, not the PIV PIN; three wrong in a row need the key unplugged and back)"
    else
      why="the signing key file ~/.ssh/id_ed25519_sk_signing must load (make ssh installs it) and the YubiKey that holds it must be plugged in"
    fi
    rm -f "$commit_err"
    die "signed commit in $S failed: $why"
  fi
  rm -f "$commit_err"
  record_signing_key
  rm -f "$sign_wrap"
  TXN_PUSHING=$(git -C "$S" rev-parse HEAD)
  git -C "$S" push -q || die "push from $S failed (offline, or another machine pushed first): run the command again"
  TXN_PUSHING=
  txn_end  # pushed: from here on nothing may roll the clone back
  seen "$(git -C "$S" rev-parse HEAD)"
  ok "committed and pushed: $1"
}

preserve_local() {
  local kept=$VAULT.pre-shared tmp
  vault_no_symlinks . "$kept" || die "unsafe preservation path $kept"
  if [[ -e $kept ]]; then
    cmp -s "$VAULT" "$kept" || die "$kept differs from the current local vault; reconcile it before replacement"
    chmod 600 "$kept" || die "cannot protect $kept (0600)"
    return 0
  fi
  tmp=$(vault_temp "$VAULT" pre-shared) || die "cannot create private preservation temp"
  if ! { cp -- "$VAULT" "$tmp" && chmod 600 "$tmp" && ln -- "$tmp" "$kept"; }; then
    rm -f -- "$tmp"
    die "could not preserve the current local vault at $kept"
  fi
  rm -f -- "$tmp" || die "could not remove preservation temp $tmp"
}

install_local() {
  # Refuse before changing either the helper or the working copy when protection cannot be set.
  git update-index --skip-worktree -- "$VAULT" || die "cannot mark $VAULT skip-worktree; shared vault not installed"
  # A shared-vault helper written by an older version of this script is brought up to date (it holds no secret).
  if active && [[ $(helper_text) != "$(cat "$PASS_SH")" ]]; then
    write_helper
    ok "scripts/vault-pass.sh updated to this version"
  fi
  local updated=false tmp
  if ! cmp -s "$S/vault.yml" "$VAULT"; then
    tmp=$(vault_temp "$VAULT" shared) || die "cannot create private shared-vault temp"
    if ! { cp -- "$S/vault.yml" "$tmp" && chmod 600 "$tmp" && mv -f -- "$tmp" "$VAULT"; }; then
      rm -f -- "$tmp"
      die "could not install $VAULT from the shared vault"
    fi
    updated=true
  fi
  chmod 600 "$VAULT" || die "could not protect $VAULT (0600)"
  if $updated; then ok "$VAULT updated from the shared vault"; fi
}

prove_opens() {
  printf 'Opening the shared vault (plug in an enrolled YubiKey: PIN, then touch)...\n'
  "$DISPATCH" ansible-vault view "$1" >/dev/null ||
    die "the vault did not open: is an enrolled YubiKey plugged in (make vault-status)?"
}

identity_stubs() {
  need age-plugin-yubikey age-plugin-yubikey
  mkdir -p "$CONF" && chmod 700 "$CONF"
  local stubs line added=0
  stubs=$(age-plugin-yubikey --identity 2>/dev/null | grep '^AGE-PLUGIN-YUBIKEY-' || true)
  [[ -n $stubs ]] || return 1
  touch "$IDS" && chmod 600 "$IDS"
  while IFS= read -r line; do
    grep -qxF "$line" "$IDS" || { printf '%s\n' "$line" >>"$IDS"; added=$((added + 1)); }
  done <<<"$stubs"
  ok "identity stubs for the plugged-in YubiKey(s) in $IDS ($added new)"
}

# Use the checker's plugin parser. A listed alias enrols the whole key, including its tagged recipient.
key_recipients() {
  python3 -I - "$S/recipients" <<'PYTHON'
import runpy, sys
from pathlib import Path
check = runpy.run_path("scripts/yubikey-check.py")
ages, why = check["age_recipients"](force=True)
if ages is None:
    sys.exit(why)
path = Path(sys.argv[1])
listed, why = check["recipient_tokens"](path) if path.exists() else (set(), "")
if listed is None:
    sys.exit(why)
for serial in sorted(ages, key=int):
    keys = ages[serial]
    if keys is None:
        sys.exit(f"invalid recipient for YubiKey {serial}")
    if keys:
        print(serial, next((key for key in keys if key in listed), keys[0]))
PYTHON
}

cmd_add_key() {
  need age age
  [[ -d $S/.git ]] || die "$S is not a clone: gh repo create $user/laptop-secrets --private --clone (in ~/src/$user), or make vault-join"
  sync_clone allow-empty
  # A repository with history but no vault-pass.age here is a clone whose files are missing: add-key would neither
  # re-encrypt nor push. Restore them first.
  if git -C "$S" rev-parse -q --verify HEAD >/dev/null 2>&1 && git -C "$S" cat-file -e HEAD:vault-pass.age 2>/dev/null &&
    [[ ! -f $S/vault-pass.age ]]; then
    die "$S is missing its files: make vault-join (or git -C $S checkout -- .) first"
  fi
  local rec='' label='' nopin=false
  [[ ${1:-} == --no-pin ]] && nopin=true
  if [[ -n ${RECIPIENT:-} ]]; then
    [[ -z ${YUBIKEY_SYNC_SERIAL:-} ]] || die "a hand-supplied recipient cannot confirm the approved key"
    [[ $RECIPIENT =~ ^age1[a-z0-9]+$ ]] || die "RECIPIENT must be an age recipient (age1...)"
    rec=$RECIPIENT label="added by hand"
  else
    need age-plugin-yubikey age-plugin-yubikey
    [[ -t 0 ]] || die "run it in your own terminal (the YubiKey asks for its PIN and a touch)"
    # Which plugged-in key to enrol, without asking: the first (lowest serial) whose age recipient is not in the list
    # yet, else the first with no age slot (one is made on it), else the first (already enrolled: its stub is added).
    release_card
    local serial='' have mine s r
    mine=$(key_recipients) || die "could not list YubiKey recipients"
    have=$(plugged_serials)
    [[ -n $have ]] || have=$(awk '{ print $1 }' <<<"$mine")  # no ykman: the keys with an age slot
    if [[ -z $have ]] && command -v ykman >/dev/null; then
      die "no YubiKey is plugged in: plug in the one to enrol and re-run"
    fi
    while read -r s r; do
      [[ -n $r ]] && ! recipients_of "$S/recipients" | grep -qxF "$r" && { serial=$s rec=$r; break; }
    done <<<"$mine"
    if [[ -z $serial ]]; then
      for s in $have; do grep -q "^$s " <<<"$mine" || { serial=$s; break; }; done
    fi
    if [[ -z $serial && -n $mine ]]; then
      read -r serial rec <<<"$mine"
    fi
    [[ -z ${YUBIKEY_SYNC_SERIAL:-} || $serial == "$YUBIKEY_SYNC_SERIAL" ]] ||
      die "selected YubiKey ${serial:-unknown} differs from the approved key $YUBIKEY_SYNC_SERIAL: run yubikey-sync again"
    [[ $(wc -w <<<"$have") -le 1 ]] || printf 'YubiKeys plugged in: %s; enrolling %s\n' "$(paste -sd' ' - <<<"$have")" "$serial"
    if [[ -z $rec ]]; then
      # Without ykman and with no age slot on any plugged-in key the serial is unknown: the plugin picks the key.
      local gen=(--generate --serial "$serial") which="YubiKey $serial"
      [[ -n $serial ]] || { gen=(--generate) which='the plugged-in YubiKey'; }
      # Firmware 5.7+ ships an AES management key the plugin cannot use: switch it to a PIN-protected TDES one first.
      if command -v ykman >/dev/null && ykman --device "$serial" piv info 2>/dev/null | grep -q 'default Management key' &&
        ykman --device "$serial" piv info 2>/dev/null | grep -Eq 'Management key algorithm:[[:space:]]*AES'; then
        printf 'This YubiKey has an AES factory management key, which age-plugin-yubikey cannot use; ykman makes a\n'
        printf 'PIN-protected TDES one (enter the PIV PIN; a new key has 123456).\n'
        ykman --device "$serial" piv access change-management-key -a TDES --protect \
          -m 010203040506070801020304050607080102030405060708 || die "ykman could not change the management key"
      fi
      if $nopin; then
        yk "making an age key on $which: touch it when it blinks"
        age-plugin-yubikey "${gen[@]}" --pin-policy never --touch-policy always >/dev/null ||
          die "age-plugin-yubikey --generate failed"
      else
        yk "making an age key on $which: its PIV PIN (a new key has 123456), then touch it when it blinks"
        age-plugin-yubikey "${gen[@]}" >/dev/null ||
          die "age-plugin-yubikey --generate failed (a new key's PIN is 123456)"
      fi
      mine=$(key_recipients) || die "could not list YubiKey recipients"
      while read -r s r; do
        [[ -n $r && ( -z $serial || $s == "$serial" ) ]] && ! recipients_of "$S/recipients" | grep -qxF "$r" &&
          { serial=$s rec=$r; break; }
      done <<<"$mine"
      [[ -n $rec ]] || die "no new age slot on $which after --generate"
    elif $nopin; then
      warn "this YubiKey already has an age slot; its own PIN setting stays"
    fi
    identity_stubs || die "age-plugin-yubikey listed no identity for the plugged-in key"
    label="YubiKey $serial, added $(date +%F) on $(hostname -s)"
  fi
  if recipients_of "$S/recipients" | grep -qxF "$rec"; then
    ok "already a recipient: $rec"
    approve_if_new_file
    return 0
  fi
  # The existing list must be approved here before the password is re-encrypted to it plus the new key.
  [[ -z $(recipients_of "$S/recipients") ]] || check_approved
  txn_begin
  local next=$TXN_DIR/recipients.next
  { [[ ! -f $S/recipients ]] || cat "$S/recipients"; printf '# %s\n%s\n' "$label" "$rec"; } >"$next"
  if [[ -f $S/vault-pass.age ]]; then
    yk "re-encrypting the vault password to the new list: an enrolled key opens it (PIV PIN if asked, then touch)"
    local pass
    pass=$(age_open "$S/vault-pass.age") || die "could not open vault-pass.age with an enrolled key"
    printf '%s' "$pass" | seal_password "$next"
    unset pass
  fi
  cp -f "$next" "$S/recipients"
  [[ ! -f $S/vault-pass.age ]] || commit_push "Recipients: add a key"
  txn_end
  approve
  ok "recipient added: $rec"
}
approve_if_new_file() { [[ -f $APPROVED ]] || approve; }

cmd_remove_key() {
  local rec=${1:-${RECIPIENT:-}}
  [[ $rec =~ ^age1[a-z0-9]+$ ]] || die "usage: make vault-remove-key RECIPIENT=age1..."
  recipients_of "$S/recipients" | grep -qxF "$rec" || die "$rec is not a recipient"
  [[ $(recipients_of "$S/recipients" | wc -l) -gt 1 ]] || die "refusing to remove the last recipient"
  active || die "the shared vault is not active here: make vault-join"
  sync_clone
  check_approved "$rec"
  # Drop the recipient (and its comment line) from a copy, then rotate to the copy: the old password stays readable in
  # git history, so the vault gets a new one.
  txn_begin
  local next=$TXN_DIR/recipients.next
  awk -v r="$rec" 'BEGIN{c=""} /^[[:space:]]*#/ {c=$0; next} { gsub(/[ \t]/,""); if ($0 != r) { if (c!="") print c; print } c="" }' \
    "$S/recipients" >"$next"
  rotate "Recipients: remove a key, new vault password" "$next"
  txn_end
  approve
  install_local
}

# Inside a transaction: a new random password sealed to the recipients file $2, vault.yml rekeyed to it, both proved
# to open with a plugged-in key before anything is replaced, then committed and pushed. Any failure or interrupt up to
# the push restores the previous files (txn_rollback).
rotate() {
  local list=$2 helper=$TXN_DIR/helper newpass=$TXN_DIR/vault-pass.age.next
  need age age
  new_password | age -R "$list" -o "$newpass" || die "age could not encrypt the new password"
  age_helper "$newpass" "$list" >"$helper"
  chmod 700 "$helper"
  "$DISPATCH" ansible-vault rekey --new-vault-password-file "$helper" "$S/vault.yml" ||
    die "ansible-vault rekey failed (the key you remove cannot be the only one plugged in)"
  yk "checking the new password opens with a key you keep: PIV PIN if asked, then touch it when it blinks"
  age_open "$newpass" "$list" >/dev/null || die "no plugged-in key opens the new password"
  cp -f "$newpass" "$S/vault-pass.age"
  cp -f "$list" "$S/recipients"
  commit_push "$1"
}

write_repo_files() {
  [[ -f $S/.gitattributes ]] || printf '*.age -text -diff\nvault.yml -diff\n' >"$S/.gitattributes"
  [[ -f $S/README.md ]] || cat >"$S/README.md" <<'EOF'
# laptop-secrets

The shared Ansible vault for laptop-setup (its docs/shared-vault.md). `vault.yml` is encrypted with a random password;
`vault-pass.age` is that password encrypted with age to every YubiKey in `recipients`. Change it only through
laptop-setup's make targets (`make vault-edit`, `make vault-add-key`, `make vault-remove-key`).
EOF
}

cmd_init() {
  need age age
  [[ -d $S/.git ]] || die "$S is not a clone: create the private repository first (gh repo create $user/laptop-secrets --private --clone, run in ~/src/$user)"
  [[ ! -f $S/vault-pass.age ]] || die "$S already holds a shared vault: use make vault-join"
  is_vault "$VAULT" || die "$VAULT is not encrypted here: make vault-init first (or vault-join on a machine with none)"
  ! shared_helper || die "$PASS_SH is already the shared helper"
  [[ -n $(recipients_of "$S/recipients") ]] || cmd_add_key
  [[ -n $(recipients_of "$S/recipients") ]] || die "no recipients: make vault-add-key"
  printf 'Recipients:\n'; recipients_of "$S/recipients" | sed 's/^/  /'
  check_approved
  local old_helper=$PASS_SH.pre-shared
  [[ ! -e $old_helper ]] || old_helper=$PASS_SH.pre-shared.$(date +%Y%m%d%H%M%S)
  cp -p "$PASS_SH" "$old_helper"
  cp -p scripts/vault-pass.sh.sha256 "$old_helper.sha256" 2>/dev/null || true
  # Until the push, any exit (an error, Ctrl-C at a PIN or touch prompt) restores the shared clone and HEAD and puts
  # the old helper back, so init can simply be run again.
  INIT_OLD=$old_helper TXN_UNDO=init_undo
  txn_begin
  new_password | seal_password
  cp -f -- "$VAULT" "$S/vault.yml" && chmod 600 "$S/vault.yml"
  local helper=$TXN_DIR/helper
  age_helper "$S/vault-pass.age" "$S/recipients" >"$helper"
  chmod 700 "$helper"
  printf 'The YubiKey is needed four times; each time a ">>> YubiKey:" line (with a bell) says what to do:\n'
  printf '  1. touch: the current vault password\n'
  printf '  2. PIV PIN (first use after plugging in) and touch: the new password\n'
  printf '  3. touch: a check that the shared vault opens\n'
  printf '  4. signing the commit: the signing key file passphrase if it has one, the YubiKey PIN, touch\n'
  yk "touch it when it blinks: the current vault password (ykman also says \"Touch your YubiKey...\")"
  "$DISPATCH" ansible-vault rekey --new-vault-password-file "$helper" "$S/vault.yml" || die "ansible-vault rekey failed"
  write_helper
  prove_opens "$S/vault.yml"
  preserve_local
  write_repo_files
  commit_push "Shared vault: initial"
  txn_end
  install_local
  ok "the shared vault is active. The old helper is $old_helper and the old vault $VAULT.pre-shared (keep them until"
  printf '       every machine has joined, then delete them). Other machines: make vault-join\n'
}

init_undo() {
  cp -p "$INIT_OLD" "$PASS_SH" || { warn "could not restore the previous helper: it is kept at $INIT_OLD"; return; }
  [[ ! -f $INIT_OLD.sha256 ]] || cp -p "$INIT_OLD.sha256" scripts/vault-pass.sh.sha256
  rm -f "$INIT_OLD" "$INIT_OLD.sha256"
}

cmd_join() {
  need age age
  if [[ -s $VAULT ]] && ! is_vault "$VAULT" && ! cmp -s -- "$VAULT" <(git show "HEAD:$VAULT" 2>/dev/null); then
    die "$VAULT differs from the committed plaintext stub: move it aside before joining"
  fi
  if [[ ! -d $S/.git ]]; then
    [[ -n $SECRETS_REMOTE ]] || die "set SECRETS_REMOTE"
    mkdir -p "$(dirname "$S")"
    git clone -q --no-checkout -- "$SECRETS_REMOTE" "$S" || die "git clone $SECRETS_REMOTE failed (gh auth login? the repo is private)"
    if git -C "$S" rev-parse -q --verify HEAD >/dev/null 2>&1; then
      verify_all HEAD
      check_tree HEAD
      git -C "$S" checkout -q || die "checkout in $S failed"
    fi
  fi
  sync_clone
  verify_all HEAD  # a clone made by hand: its own commits too
  check_tree HEAD
  # A clone whose first join stopped before checkout has a verified HEAD but no files yet.
  if [[ ! -e $S/vault.yml ]] && git -C "$S" rev-parse -q --verify HEAD >/dev/null 2>&1; then
    git -C "$S" checkout -q HEAD -- . || die "checkout in $S failed"
  fi
  [[ -f $S/vault-pass.age && -f $S/vault.yml ]] || die "$S has no shared vault yet: make vault-share-init on the first machine"
  if [[ ! -s $IDS ]]; then identity_stubs || die "no enrolled YubiKey plugged in (age-plugin-yubikey --identity listed none)"; fi
  printf 'Recipients in the shared vault:\n'; recipients_of "$S/recipients" | sed 's/^/  /'
  # The first join trusts the list it shows (check it against your keys); after that, a change needs FORCE=1.
  if [[ -f $APPROVED ]]; then check_approved; else approve; fi
  prove_opens_with_age
  if ! shared_helper; then
    # This machine's own vault and helper are kept once, never overwritten by a later join.
    local kept=$PASS_SH.pre-shared
    if [[ -f $PASS_SH && ( -e $kept || -L $kept ) ]]; then
      [[ -f $kept && ! -L $kept ]] && cmp -s "$PASS_SH" "$kept" ||
        die "$kept differs from $PASS_SH or is unsafe: move it aside with its vault before retrying make vault-join"
    fi
    if is_vault "$VAULT" && ! cmp -s "$S/vault.yml" "$VAULT"; then
      preserve_local
      warn "this machine's own vault is kept as $VAULT.pre-shared: move any values only it has with make vault-edit"
    fi
    [[ ! -f $PASS_SH || -e $kept ]] || cp -p "$PASS_SH" "$kept"
  fi
  write_helper
  install_local
  ok "the shared vault is active here"
}
prove_opens_with_age() {
  yk "opening the vault password: plug in an enrolled key, PIV PIN if asked, then touch it when it blinks"
  age_open "$S/vault-pass.age" >/dev/null || die "no enrolled YubiKey opened vault-pass.age: plug one in, or enrol this one on a joined machine (make vault-add-key)"
}

cmd_pull() {
  active || die "the shared vault is not active here: make vault-join (or vault-share-init on the first machine)"
  sync_clone
  # A recipients change made elsewhere only matters when this machine re-encrypts; say so now.
  [[ -z $(comm -13 <(recipients_of "$APPROVED") <(recipients_of "$S/recipients")) ]] ||
    warn "the recipients list changed since this machine approved it: review git -C $S log -p recipients"
  install_local
}

# A shared-vault helper an older version wrote names every enrolled YubiKey to age, which then asks "insert YubiKey with
# serial ..." for each one that is not plugged in. The helper holds no secret, so any run (make pull) rewrites it:
# nothing here needs the network, the key or the identities file. Not the shared vault here: nothing to do.
# --check only reports: exit 1 when the helper differs from this version's (smoke-test.sh), nothing is written.
cmd_refresh_helper() {
  active || return 0
  if [[ $(helper_text) != "$(cat "$PASS_SH")" ]]; then
    [[ ${1:-} != --check ]] || return 1
    write_helper
    ok "scripts/vault-pass.sh updated to this version"
  fi
}

cmd_edit() {
  cmd_pull
  check_approved  # an edit is sealed under the shared password: only to keys this machine approved
  local before
  before=$(sha256sum "$S/vault.yml")
  EDITOR='' VISUAL='' ANSIBLE_EDITOR='' "$DISPATCH" ansible-vault edit "$S/vault.yml"
  [[ $(sha256sum "$S/vault.yml") != "$before" ]] || { ok "no change"; return 0; }
  publish_change "Vault: edit"
}

# A fragment sealed to YubiKeys (FILE.age, for make vault-merge): opened with the same key choice as the vault password
# (yubikey-lib.sh, then age -d -i -) into a 0600 file in a fresh 0700 directory on tmpfs, which is removed again when the
# command ends, however it ends. Nothing is printed, and nothing touches the vault until the plaintext is in place.
FRAGMENT_MAX=1048576
fragment_check() {  # $1: the .age file: a regular file (not a symlink), at most 1 MiB, in age's format
  local size head
  [[ ! -L $1 ]] || die "$1 is a symlink: give the file itself"
  [[ -f $1 && -r $1 ]] || die "$1 is not a readable regular file"
  size=$(wc -c <"$1") || die "cannot read $1"
  (( size <= FRAGMENT_MAX )) || die "$1 is larger than 1 MiB: not a fragment"
  head=$(LC_ALL=C head -c 40 "$1" 2>/dev/null | tr -d '\0') || true
  case $head in
    'age-encryption.org/v1'* | '-----BEGIN AGE ENCRYPTED FILE-----'*) ;;
    *) die "$1 is not an age-encrypted file" ;;
  esac
}
fragment_tmpdir() {  # a new 0700 directory on tmpfs under $XDG_RUNTIME_DIR, else /dev/shm: never a disk path
  local base mode fs
  for base in "${XDG_RUNTIME_DIR:-}" /dev/shm; do
    [[ -n $base && -d $base && ! -L $base && -w $base ]] || continue
    mode=$(stat -c %a "$base" 2>/dev/null) || continue
    # Ours and closed to others, or a sticky directory of ours or root's, such as /dev/shm: nobody else can swap our directory
    if { [[ -k $base ]] && { [[ -O $base ]] || [[ $(stat -c %u "$base" 2>/dev/null) == 0 ]]; }; } ||
       { [[ -O $base ]] && (( (8#$mode & 8#022) == 0 )); }; then :; else continue; fi
    fs=$(stat -f -c %T "$base" 2>/dev/null) || continue
    # Memory only. LAPTOP_SETUP_FRAGMENT_ANY_FS=1 is for the tests, which have no tmpfs they may use.
    [[ $fs == tmpfs || $fs == ramfs || ${LAPTOP_SETUP_FRAGMENT_ANY_FS:-} == 1 ]] || continue
    mktemp -d "$base/laptop-setup-fragment.XXXXXX" && return 0
  done
  die "no tmpfs directory for the decrypted fragment: XDG_RUNTIME_DIR and /dev/shm are missing, not yours, writable by others or not memory-backed"
}
# run_with_fragment FILE CMD [ARG...]: runs CMD with every argument @FRAGMENT@ replaced by the fragment's path (FILE
# itself unless it ends in .age, when it is the decrypted copy), and returns CMD's status. A subshell, so its cleanup
# trap neither replaces nor is replaced by the transaction traps of publish_change.
run_with_fragment() {
  local file=$1 arg
  local -a args=()
  shift
  if [[ $file != *.age ]]; then
    for arg in "$@"; do
      if [[ $arg == @FRAGMENT@ ]]; then args+=("$file"); else args+=("$arg"); fi
    done
    "${args[@]}"
    return
  fi
  fragment_check "$file"
  need age age
  (
    umask 077
    dir='' out='' ids='' size='' st=''
    # A failed removal must not pass silently: the plaintext is still there, so the command fails (and publishes nothing).
    trap 'st=$?; [[ -z $out ]] || rm -f "$out" 2>/dev/null; [[ -z $dir ]] || rmdir "$dir" 2>/dev/null
      if [[ -n $out && -e $out ]]; then echo "ERROR: could not remove the decrypted fragment $out: remove it by hand" >&2; exit 1; fi
      exit "$st"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    dir=$(fragment_tmpdir) || exit 1
    out=$dir/fragment.yml
    ids=$(yk_wait_ids "$IDS" "${S:+$S/recipients}") || die "no YubiKey to open $file with: nothing changed"
    yk "opening $file (PIV PIN if asked, then touch)"
    : >"$out" || die "cannot create the decrypted copy: nothing changed"
    printf '%s\n' "$ids" | age -d -i - "$file" >"$out" ||
      die "cannot open $file: the wrong YubiKey is plugged in, or the touch timed out; nothing changed"
    size=$(wc -c <"$out") || die "cannot read the decrypted copy: nothing changed"
    (( size <= FRAGMENT_MAX )) || die "the decrypted fragment is larger than 1 MiB: nothing changed"
    for arg in "$@"; do
      if [[ $arg == @FRAGMENT@ ]]; then args+=("$out"); else args+=("$arg"); fi
    done
    rc=0
    "${args[@]}" || rc=$?
    exit "$rc"
  )
}

# Commit and push a change already made to $S/vault.yml, as a transaction (vault-edit, vault-signing-key).
publish_change() {
  # Keep the edited (still encrypted) vault aside: if the commit or push fails, the clone goes back to GitHub's state
  # and this copy holds the edit.
  EDIT_KEEP=$CONF/vault.yml.unpushed.$(date +%Y%m%d%H%M%S)
  cp -p "$S/vault.yml" "$EDIT_KEEP" || die "cannot save a recovery copy: your edit is still in $S/vault.yml"
  chmod 600 "$EDIT_KEEP"
  local edited=$EDIT_KEEP
  cp -p "$S/vault.yml" "$edited.tmp" || die "cannot stage the edit: your edit is kept in $EDIT_KEEP"
  git -C "$S" checkout -q -- vault.yml
  TXN_UNDO=${2:-edit_undo}
  txn_begin
  mv -f "$edited.tmp" "$S/vault.yml"
  commit_push "$1"
  txn_end
  rm -f "$EDIT_KEEP"
  install_local
}

ansible_python() {
  local py
  py=$(command -v python3) || py=''
  if [[ -n $py ]] && "$py" -I -c 'import ansible' 2>/dev/null; then
    printf '%s\n' "$py"
  elif "$CHECKOUT_ROOT/.venv/bin/python3" -I -c 'import ansible' 2>/dev/null; then
    printf '%s\n' "$CHECKOUT_ROOT/.venv/bin/python3"
  else
    die "no Python interpreter can import ansible (tried python3 on PATH and $CHECKOUT_ROOT/.venv/bin/python3); run make bootstrap in $CHECKOUT_ROOT"
  fi
}

# make vault-signing-key: the key files into the shared vault, then published like an edit.
cmd_signing_key() {
  cmd_pull
  check_approved
  local before py
  before=$(sha256sum "$S/vault.yml")
  py=$(ansible_python) || return 1
  local rc=0
  "$py" -I scripts/vault-set-signing-key.py "$1" "$S/vault.yml" || rc=$?
  [[ $rc != 3 ]] || return 0  # already the vault's signing key
  [[ $rc == 0 ]] || exit "$rc"
  [[ $(sha256sum "$S/vault.yml") != "$before" ]] || { ok "no change"; return 0; }
  publish_change "Vault: signing key"
}
# make vault-ssh-auth-keys: this machine's YubiKey SSH public keys into the shared vault, published like an edit.
cmd_ssh_auth_keys() {
  cmd_pull
  check_approved
  local before py
  before=$(sha256sum "$S/vault.yml")
  py=$(ansible_python) || return 1
  local rc=0
  "$py" -I scripts/vault-set-ssh-auth-keys.py "$1" "$S/vault.yml" || rc=$?
  [[ $rc != 3 ]] || return 0  # the vault already lists them
  [[ $rc == 0 ]] || exit "$rc"
  [[ $(sha256sum "$S/vault.yml") != "$before" ]] || { ok "no change"; return 0; }
  publish_change "Vault: SSH auth keys"
}
# make acli-token: the Atlassian API token (asked for with echo off) into the shared vault, published like an edit.
cmd_acli_token() {
  cmd_pull
  check_approved
  local before py
  before=$(sha256sum "$S/vault.yml")
  py=$(ansible_python) || return 1
  local rc=0
  "$py" -I scripts/vault-set-acli-token.py "$S/vault.yml" || rc=$?
  [[ $rc != 3 ]] || return 0  # already the vault's token
  [[ $rc == 0 ]] || exit "$rc"
  [[ $(sha256sum "$S/vault.yml") != "$before" ]] || { ok "no change"; return 0; }
  publish_change "Vault: Atlassian token"
}
# make gh-review-token: the swarm's read-only GitHub token (asked for with echo off) into the shared vault, published like an edit.
cmd_gh_review_token() {
  cmd_pull
  check_approved
  local before py
  before=$(sha256sum "$S/vault.yml")
  py=$(ansible_python) || return 1
  local rc=0
  "$py" -I scripts/vault-set-gh-review-token.py "$S/vault.yml" || rc=$?
  [[ $rc != 3 ]] || return 0  # already the vault's token
  [[ $rc == 0 ]] || exit "$rc"
  [[ $(sha256sum "$S/vault.yml") != "$before" ]] || { ok "no change"; return 0; }
  publish_change "Vault: GitHub review token"
}
# make vault-drive-token: an authorized Drive token from the rclone config into the shared vault, published like an edit.
cmd_drive_token() {
  cmd_pull
  check_approved
  local before py
  before=$(sha256sum "$S/vault.yml")
  py=$(ansible_python) || return 1
  local rc=0
  "$py" -I scripts/vault-set-drive-token.py ${3:+"$3"} "$1" "$2" "$S/vault.yml" || rc=$?
  [[ $rc != 3 ]] || return 0  # already the vault's token
  [[ $rc == 0 ]] || exit "$rc"
  [[ $(sha256sum "$S/vault.yml") != "$before" ]] || { ok "no change"; return 0; }
  publish_change "Vault: Drive token${3:+ and OAuth client} for $1"
}
# make vault-merge: a private YAML fragment (FILE, or FILE.age opened with a YubiKey) merged into the shared vault by
# scripts/vault-merge.py, then published like an edit. --dry-run publishes nothing.
cmd_merge() {
  local file=$1 flag dry=0
  shift
  for flag in "$@"; do
    case $flag in
      --dry-run) dry=1 ;;
      --force | --add-auth-keys) ;;
      *) die "unknown option $flag (use --force, --dry-run, --add-auth-keys)" ;;
    esac
  done
  [[ $file != *.age ]] || fragment_check "$file"  # before any touch
  cmd_pull
  check_approved
  local before py rc=0
  before=$(sha256sum "$S/vault.yml")
  py=$(ansible_python) || return 1
  run_with_fragment "$file" "$py" -I scripts/vault-merge.py @FRAGMENT@ "$S/vault.yml" "$@" || rc=$?
  [[ $rc != 3 ]] || return 0  # nothing to add: the vault already has it
  [[ $rc == 0 ]] || exit "$rc"
  [[ $dry == 0 ]] || return 0
  [[ $(sha256sum "$S/vault.yml") != "$before" ]] || { ok "no change"; return 0; }
  publish_change "Vault: merge fragment"
}
# make agent-notes-init: the store entry every machine shares (made by the first one) out of the shared vault, then the
# machine's own files (scripts/agent-notes-init.py). A new entry is published before anything else happens (GitHub, local
# files), so a machine that loses a race to create it has changed nothing and simply runs again. The newest vault is
# required: a stale entry could register a replaced store's deploy key again. The entry holds keys: it passes from the
# reader to the writer in a variable and a pipe (printf is a builtin), never a file or an argument, and +x keeps an
# inherited export attribute off the variable.
cmd_agent_notes() {
  local FETCH_REQUIRED=1
  cmd_pull
  check_approved
  local before py repo=${1:-}
  local +x entry=''
  [[ -n $repo ]] || repo=${user:+$user/agent-notes}
  before=$(sha256sum "$S/vault.yml")
  py=$(ansible_python) || return 1
  if ! entry=$("$py" -I scripts/vault-set-agent-notes.py "$S/vault.yml" "$repo"); then
    git -C "$S" checkout -q -- vault.yml 2>/dev/null || true
    exit 1
  fi
  [[ $(sha256sum "$S/vault.yml") == "$before" ]] || publish_change "Vault: agent-notes store" agent_notes_undo
  printf '%s' "$entry" | python3 -I scripts/agent-notes-init.py apply
}
agent_notes_undo() {  # nothing typed by hand is lost: a new run makes the entry again, or takes another machine's
  rm -f "$EDIT_KEEP"
  warn "the new agent-notes entry was not published: run make agent-notes-init again (not make vault-edit)"
}
edit_undo() {
  warn "your edit is kept, encrypted, in $EDIT_KEEP: view it with .venv/bin/ansible-vault view --vault-password-file scripts/vault-pass.sh $EDIT_KEEP and redo it with make vault-edit"
}

cmd_view() {
  (cmd_pull >/dev/null) || warn "showing this machine's working copy (the shared vault could not be updated)"
  PAGER='' ANSIBLE_PAGER='' MANPAGER='' SYSTEMD_PAGER='' EDITOR='' VISUAL='' ANSIBLE_EDITOR='' "$DISPATCH" ansible-vault view "$VAULT"
}

cmd_status() {
  printf 'secrets repo:   %s %s\n' "$S" "$([[ -d $S/.git ]] && echo '(cloned)' || echo '(missing)')"
  printf 'shared helper:  %s\n' "$(shared_helper && echo yes || echo no)"
  printf 'recipients:     %s\n' "$(recipients_of "$S/recipients" | wc -l)"
  printf 'identity stubs: %s\n' "$(grep -c '^AGE-PLUGIN-YUBIKEY-' "$IDS" 2>/dev/null || true)"
  if [[ -d $S/.git ]] && git -C "$S" rev-parse -q --verify '@{u}' >/dev/null 2>&1; then
    printf 'clone:          %s ahead, %s behind GitHub (as of the last fetch)\n' \
      "$(git -C "$S" rev-list --count '@{u}..HEAD')" "$(git -C "$S" rev-list --count 'HEAD..@{u}')"
  fi
  printf 'approved here:  %s\n' "$(recipients_of "$APPROVED" | wc -l)"
  if active && cmp -s "$S/vault.yml" "$VAULT"; then echo "working copy:   in step"; else echo "working copy:   not in step (make vault-pull)"; fi
}

case ${1:-} in active|status|refresh-helper|with-fragment|'') ;; *)
  need_dir
  # One run at a time: concurrent runs would share the clone's index, the records and the signer file.
  mkdir -p "$CONF" && chmod 700 "$CONF"
  command -v flock >/dev/null || die "flock is not installed: make packages (macOS: brew install flock)"
  exec 9>"$CONF/lock"
  flock -n 9 || die "another vault command is running (lock $CONF/lock)"
  # Daemons git starts (credential-cache, an ssh master) must not inherit the lock and hold it after this run.
  git() { command git "$@" 9>&-; }
  ;;
esac
case ${1:-} in
  init) cmd_init ;;
  join) cmd_join ;;
  add-key) shift; cmd_add_key "$@" ;;
  remove-key) shift; cmd_remove_key "$@" ;;
  pull) cmd_pull ;;
  refresh-helper) shift; cmd_refresh_helper "$@" ;;
  edit) cmd_edit ;;
  signing-key) shift; cmd_signing_key "${1:?usage: vault-shared.sh signing-key KEY}" ;;
  ssh-auth-keys) shift; cmd_ssh_auth_keys "${1:?usage: vault-shared.sh ssh-auth-keys SSH_DIR}" ;;
  acli-token) cmd_acli_token ;;
  gh-review-token) cmd_gh_review_token ;;
  agent-notes) shift; cmd_agent_notes "${1:-}" ;;
  drive-token) shift
    [[ $# -le 2 || ( $# -eq 3 && $3 == --with-client ) ]] || die "usage: vault-shared.sh drive-token ACCOUNT CONF [--with-client]"
    cmd_drive_token "${1:?usage: vault-shared.sh drive-token ACCOUNT CONF}" "${2:?usage: vault-shared.sh drive-token ACCOUNT CONF}" "${3:-}" ;;
  merge) shift; cmd_merge "${1:?usage: vault-shared.sh merge FILE [--force] [--dry-run] [--add-auth-keys]}" "${@:2}" ;;
  with-fragment) shift; run_with_fragment "${1:?usage: vault-shared.sh with-fragment FILE CMD [ARG...]}" "${@:2}" ;;
  view) cmd_view ;;
  status) cmd_status ;;
  active)
    if ! shared_helper; then exit 3; fi
    [[ -n $S && -f $S/vault-pass.age ]] || die "shared vault helper is installed but its sealed password is missing; restore the secrets repository, then run make vault-pull"
    exit 0 ;;
  *) sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
