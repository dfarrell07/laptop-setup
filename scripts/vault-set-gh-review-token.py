#!/usr/bin/env python3
"""Store the swarm's read-only GitHub token in the vault (make gh-review-token).

Asks for the token with echo off on the terminal (with no terminal it refuses and reads nothing), checks that it
is a fine-grained token (github_pat_...; a classic ghp_ token is refused as too broad), then sets vault_gh_review_token the
way make acli-token sets the Atlassian token: the vault is decrypted in memory with scripts/vault-pass.sh (a YubiKey
touch), re-encrypted with the same password and replaced atomically. The token is never printed, logged or written in
plaintext. Exit 3: the vault already holds it.

Usage: vault-set-gh-review-token.py VAULT_FILE
"""
import getpass
import importlib.util
import os
import re
import sys
from pathlib import Path

# Fine-grained personal access tokens: github_pat_ then letters, digits and underscores (about 82 characters today).
# The value is later read through a Jinja template, so anything outside this set, braces above all, is refused.
TOKEN_RE = re.compile(r'^github_pat_[A-Za-z0-9_]{20,300}$')


def load_vault_helpers():
    path = Path(__file__).resolve().with_name('vault-set-signing-key.py')
    spec = importlib.util.spec_from_file_location('vault_set_signing_key', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_token():
    if sys.stdin.isatty():
        print('Create a fine-grained token at https://github.com/settings/personal-access-tokens/new: '
              'public repositories (read-only), no permissions, 90 days', file=sys.stderr)
        token = getpass.getpass('GitHub token (input hidden): ')
    elif os.environ.get('LAPTOP_SETUP_TEST_TOKEN_ON_STDIN') == '1':
        token = sys.stdin.readline()  # only the test suites set this
    else:
        # `echo github_pat_... | make gh-review-token` would leave the token in the shell history
        raise NoTerminal
    return token.strip()


class NoTerminal(Exception):
    pass


def refusal(token):
    """Why the token is refused (never quoting it), or None when it is acceptable."""
    if not token:
        return 'no token given'
    if token.startswith(('ghp_', 'gho_', 'ghu_', 'ghs_', 'ghr_')):
        return 'that is a classic GitHub token, which is too broad: create a fine-grained one (github_pat_...)'
    if not TOKEN_RE.match(token):
        return 'that does not look like a fine-grained GitHub token (github_pat_ and 20 or more letters, digits or _)'
    return None


def main():
    helpers = load_vault_helpers()
    helpers.ensure_vault_lock()
    if len(sys.argv) != 2:
        helpers.die('usage: vault-set-gh-review-token.py VAULT_FILE')
    vault = helpers.vault_file(sys.argv[1])
    if not vault.is_file() or not vault.read_bytes().startswith(b'$ANSIBLE_VAULT'):
        helpers.die(f'{vault} is not an encrypted vault: make vault-init (or vault-import) first; nothing changed')
    try:
        token = read_token()
    except NoTerminal:
        helpers.die('there is no terminal to ask on (stdin is not read, so the token stays out of shell history): '
                    'run make gh-review-token from a terminal; nothing changed')
    except (KeyboardInterrupt, EOFError):
        print(file=sys.stderr)
        helpers.die('cancelled; nothing changed')
    reason = refusal(token)
    if reason:
        helpers.die(reason + '; nothing changed')
    entries = {'vault_gh_review_token': "vault_gh_review_token: '" + token + "'\n"}
    if not helpers.update_vault(sys.argv[1], {'vault_gh_review_token': token}, entries, 'vault_gh_review_token'):
        print('OK: the vault already holds this token; nothing changed', file=sys.stderr)
        sys.exit(3)
    print('stored', file=sys.stderr)


if __name__ == '__main__':
    main()
