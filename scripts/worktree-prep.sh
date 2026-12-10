#!/bin/bash
# make worktree-prep: ready a second git worktree to run make gate, which needs a vault-pass.sh and its own
# node_modules and collections/.venv (CLAUDE.md "Testing and CI"). Refuses in the main checkout, whose vault-pass.sh
# is the real one: the copy below would replace it with the fixed CI dummy.
set -euo pipefail
set +x  # keep vault handling out of traces

die() { printf '\033[0;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

root=$(cd "${BASH_SOURCE[0]%/*}/.." && pwd -P)
cd "$root"
git_dir=$(cd "$(git rev-parse --git-dir)" && pwd -P)
common_dir=$(cd "$(git rev-parse --git-common-dir)" && pwd -P)
[ "$git_dir" != "$common_dir" ] \
    || die "$root is the main checkout (its vault-pass.sh is the real one). Run this in a worktree: git worktree add ~/tmp/NAME -b BRANCH origin/main"

[ -f scripts/vault-pass-ci.sh ] || die "scripts/vault-pass-ci.sh missing; restore it with: git checkout scripts/vault-pass-ci.sh"
(cd scripts && sha256sum -c vault-pass-ci.sh.sha256 >/dev/null 2>&1) \
    || die "scripts/vault-pass-ci.sh failed its integrity check (scripts/vault-pass-ci.sh.sha256): possible tampering"

if [ ! -e scripts/vault-pass.sh ]; then
    cp scripts/vault-pass-ci.sh scripts/vault-pass.sh
    printf 'Created scripts/vault-pass.sh (the fixed CI dummy)\n'
elif ! cmp -s scripts/vault-pass-ci.sh scripts/vault-pass.sh; then
    printf 'NOTE: scripts/vault-pass.sh is not the CI dummy; left as it is\n' >&2
fi
chmod 700 scripts/vault-pass.sh scripts/vault-pass-ci.sh

# An unreachable session bus keeps these steps off the Secret Service: gnome-keyring 50 crashes on some first
# messages and a crash locks the login keyring (docs/logins.md, "Locked keyring after a crash").
DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent "${MAKE:-make}" npm collections
printf 'Worktree ready: run make gate (in the background: a foreground command is killed after 10 minutes)\n'
