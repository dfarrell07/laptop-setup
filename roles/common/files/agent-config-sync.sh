#!/bin/bash
# Ansible managed source: roles/common/files/agent-config-sync.sh (deployed as ~/.local/bin/laptop-agent-config-sync).
#
# Keeps the managed agent instruction files (CLAUDE.md, AGENTS.md, GEMINI.md) on laptop-setup's main branch between
# provisioning runs. A user timer (launchd agent on macOS) runs it hourly; no sudo, no vault, no Ansible, and no code
# from the fetch is ever run.
#
# Everything lives in ~/.config/laptop-setup/agent-sync, which Claude sessions cannot write (claude_deny_write_only):
#   sync.conf         url=, branch=, header= (written by the agents roles)
#   targets.d/<role>  "#watch=<repo path>..." and "#applied=<fingerprint|dirty>" (that role's code and settings as
#                     last applied), then "<absolute destination><TAB><repo path> [<repo path>...]" lines
#   mirror.git        blobless bare clone of the one branch
#   status, lock
# Each target is rendered exactly as its Ansible template renders it: "# <header>", a blank line, then the parts
# (trailing newlines stripped) joined by a blank line. When main's watched paths differ from what a role last applied,
# the files end with a "Machine state" note asking for `make apply CHUNK=agents NOKEY=1 NOSUDO=1`, so sessions surface it.
set -eu
umask 077

base="${LAPTOP_AGENT_SYNC_DIR:-$HOME/.config/laptop-setup/agent-sync}"
mirror="$base/mirror.git"
status_file="$base/status"

log() { printf 'laptop-agent-config-sync: %s\n' "$*" >&2; }
die() { log "$*"; [ ! -d "$base" ] || printf 'error %s\n' "$*" > "$status_file"; exit 1; }

# Only PATH and HOME from the environment, no user or system git config (URL rewrites to SSH, credential helpers),
# no hooks or replace refs from the mirror, HTTPS or file only.
git_() {
  env -i PATH="$PATH" HOME="$HOME" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_NO_REPLACE_OBJECTS=1 \
    GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false SSH_ASKPASS=/bin/false \
    git -c core.hooksPath=/dev/null -c credential.helper= -c http.sslVerify=true -c protocol.allow=never \
        -c protocol.https.allow=always -c protocol.file.allow=always -c http.lowSpeedLimit=1000 \
        -c http.lowSpeedTime=60 "$@"
}

[ -f "$base/sync.conf" ] || die "no $base/sync.conf; run make apply CHUNK=agents NOKEY=1 NOSUDO=1"

url='' branch='' header=''
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    ''|'#'*) ;;
    url=*) url=${line#url=} ;;
    branch=*) branch=${line#branch=} ;;
    header=*) header=${line#header=} ;;
    *) die "unknown line in sync.conf: $line" ;;
  esac
done < "$base/sync.conf"

printf '%s' "$url" | grep -Eq '^(https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|file:///[A-Za-z0-9_./-]+)$' \
  || die "sync.conf url must be https://github.com/<owner>/<repo> or a file:/// path"
printf '%s' "$branch" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_./-]*$' || die "sync.conf branch is not a plain branch name"
printf '%s' "$header" | grep -Eq '^[^#].*$' || die "sync.conf header is empty"

# The lock is a directory holding this run's token (lock/owner); only the run whose token is there removes it.
lock="$base/lock"
token="$$.${RANDOM}${RANDOM}.$(date +%s)"
older_than() { [ -n "$(find "$1" -maxdepth 0 -mmin "+$2" 2>/dev/null)" ]; } # path minutes
take_lock() {
  if mkdir "$lock" 2>/dev/null; then printf '%s\n' "$token" > "$lock/owner"; return 0; fi
  older_than "$lock" 60 || return 1
  # A lock older than an hour is from a run that died. One run at a time takes it over, under lock.takeover, and only
  # while it is still that stale lock; a takeover lock left by a run that died over a minute ago is cleared.
  if ! mkdir "$lock.takeover" 2>/dev/null; then
    if older_than "$lock.takeover" 1; then rmdir "$lock.takeover" 2>/dev/null || true; fi
    return 1
  fi
  local won=1
  if older_than "$lock" 60; then
    rm -f "$lock/owner"
    if ! rmdir "$lock" 2>/dev/null; then
      rmdir "$lock.takeover" 2>/dev/null || true
      die "cannot take over the stale lock $lock (it holds other files): look inside, remove it (rm -r $lock), then run laptop-agent-config-sync again"
    fi
    if mkdir "$lock" 2>/dev/null; then printf '%s\n' "$token" > "$lock/owner"; won=0; fi
  fi
  rmdir "$lock.takeover" 2>/dev/null || true
  return "$won"
}
release_lock() {
  [ "$(cat "$lock/owner" 2>/dev/null)" = "$token" ] || return 0 # taken over meanwhile: that run's lock stays
  rm -f "$lock/owner"
  rmdir "$lock" 2>/dev/null || true
}
take_lock || { log "another run holds $lock"; exit 0; }
trap release_lock EXIT
trap 'exit 1' INT TERM HUP

# A blobless bare clone of the one branch: trees for the fingerprints, blobs only for the files rendered
if [ ! -d "$mirror" ]; then
  git_ clone --quiet --bare --filter=blob:none --single-branch --branch "$branch" "$url" "$mirror" \
    || { rm -rf "$mirror"; die "cannot clone $url"; }
elif [ "$(git_ -C "$mirror" remote get-url origin)" != "$url" ]; then
  git_ -C "$mirror" remote set-url origin "$url"
fi
git_ -C "$mirror" fetch --quiet origin "+refs/heads/$branch:refs/heads/$branch" || die "cannot fetch $url $branch"
head=$(git_ -C "$mirror" rev-parse --verify "refs/heads/$branch^{commit}") || die "no $branch in $url"
short=${head%"${head#????????}"}

# The same fingerprint the roles record: the tree entries (mode, id, path) of the watched paths
fingerprint() { # paths...
  git_ -C "$mirror" ls-tree -r "$head" -- "$@" | grep -v "	roles/claude/files/claude-instructions\.md\$" \
    | git_ hash-object --stdin
}

valid_path='^roles/[a-z_]+(/[A-Za-z0-9_.-]+)*$'
tab=$(printf '\t')
note='' stale_roles='' written=0 total=0
dests=''
for targets in "$base"/targets.d/*; do
  [ -f "$targets" ] || continue
  role=${targets##*/}
  watch='' applied=''
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      '#watch='*) watch=${line#'#watch='} ;;
      '#applied='*) applied=${line#'#applied='} ;;
      ''|'#'*) ;;
      *"$tab"*) dests="$dests$line
" ;;
      *) die "unreadable line in $targets" ;;
    esac
  done < "$targets"
  for part in $watch; do printf '%s' "$part" | grep -Eq "$valid_path" || die "refusing watch path $part"; done
  if [ -n "$watch" ] && [ -n "$applied" ]; then
    # shellcheck disable=SC2086  # validated, space-separated paths
    if [ "$applied" = dirty ] || [ "$applied" != "$(fingerprint $watch)" ]; then stale_roles="$stale_roles $role"; fi
  fi
done
if [ -n "$stale_roles" ]; then
  note="main ($short) changed the agent roles' code or settings since the last apply of:$stale_roles"
fi

while IFS="$tab" read -r dest parts; do
  [ -n "$dest" ] || continue
  case "$dest" in
    "$HOME"/.claude/CLAUDE.md|"$HOME"/.claude-*/CLAUDE.md|"$HOME"/.codex/AGENTS.md|"$HOME"/.codex-*/AGENTS.md|\
    "$HOME"/.gemini/GEMINI.md|"$HOME"/.gemini-*/GEMINI.md|"$HOME"/.grok-*/AGENTS.md) ;;
    *) die "refusing target outside the agent homes: $dest" ;;
  esac
  printf '%s' "${dest#"$HOME"/}" | grep -Eq '^\.(claude|codex|gemini|grok)(-[a-z0-9][a-z0-9-]*)?/[A-Z]+\.md$' \
    || die "refusing target outside the agent homes: $dest"
  for part in $parts; do
    printf '%s' "$part" | grep -Eq '^roles/[a-z_]+/files/[a-z0-9_-]+\.md$' || die "refusing source $part"
  done
  dir=${dest%/*}
  if [ ! -d "$dir" ] || [ -L "$dir" ] || [ -L "$dest" ]; then log "skipping $dest (home missing or a symlink)"; continue; fi
  content="# $header"
  for part in $parts; do
    text=$(git_ -C "$mirror" show "$head:$part") || die "cannot read $part at $short"
    content="$content

$text"
  done
  if [ -n "$note" ]; then
    content="$content

## Machine state

- Agent settings here are behind laptop-setup: $note. Apply them yourself, without
  asking: \`make apply CHUNK=agents NOKEY=1 NOSUDO=1\` from the clean main checkout after
  \`make pull\` (laptop-setup docs/design-principles.md section 6)."
  fi
  total=$((total + 1))
  if [ -f "$dest" ] && [ "$(cat "$dest"; printf x)" = "$content
x" ]; then continue; fi
  tmp=$(mktemp "$dir/.agent-config-sync.XXXXXX")
  printf '%s\n' "$content" > "$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" "$dest"
  written=$((written + 1))
  log "updated $dest"
done <<EOF
$dests
EOF

printf '%s %s %s targets%s\n' "$([ -n "$note" ] && echo stale || echo ok)" "$head" "$total" "${note:+; $note}" \
  > "$status_file"
log "$branch at $short: $written of $total files updated${note:+; $note}"
