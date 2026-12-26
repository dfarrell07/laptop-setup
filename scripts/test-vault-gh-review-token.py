#!/usr/bin/env python3
"""scripts/vault-set-gh-review-token.py (make gh-review-token): a throwaway vault, the token on stdin, a fake vault-pass.sh."""
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
fixture_vault = runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault']
VAULT_BIN = ROOT / '.venv/bin/ansible-vault'
TOKEN = 'github_pat_EXAMPLE0123456789abcdefghij_KLMNOP'
# A stand-in for a terminal, in the test's own copy only: the shipped script has no switch that reads the token from a
# pipe. It reads stdin only when asked, so the script's re-entry under the checkout lock still finds the pipe unread.
TTY_SHIM = (
    'import getpass, importlib.util, pathlib, sys' '\n'
    'class Tty:' '\n'
    '    def __init__(self, real):' '\n'
    '        self.real = real' '\n'
    '    def isatty(self):' '\n'
    '        return True' '\n'
    '    def __getattr__(self, name):' '\n'
    '        return getattr(self.real, name)' '\n'
    'sys.stdin = Tty(sys.stdin)' '\n'
    "getpass.getpass = lambda prompt='': sys.stdin.real.readline()" '\n'
    "spec = importlib.util.spec_from_file_location('real', pathlib.Path(__file__).with_name('real-vault-set-gh-review-token.py'))" '\n'
    'module = importlib.util.module_from_spec(spec)' '\n'
    'spec.loader.exec_module(module)' '\n'
    'module.main()' '\n')


@unittest.skipUnless(VAULT_BIN.exists(), 'no dev venv (make bootstrap)')
class VaultGhReviewToken(unittest.TestCase):
    VAULT = 'group_vars/all/vault.yml'

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / 'scripts').mkdir()
        for name in ('vault-set-gh-review-token.py', 'vault-set-signing-key.py'):
            shutil.copy(ROOT / 'scripts' / name, self.dir / 'scripts' / name)
        shutil.copy(ROOT / 'scripts/vault-set-gh-review-token.py', self.dir / 'scripts/real-vault-set-gh-review-token.py')
        (self.dir / 'scripts/tty-vault-set-gh-review-token.py').write_text(TTY_SHIM)
        (self.dir / 'scripts/vault-pass.sh').write_text('#!/bin/sh\necho test-password\n')
        (self.dir / 'scripts/vault-pass.sh').chmod(0o700)
        self.vault = fixture_vault(self.dir, self.VAULT)
        self.vault.write_text("vault_ssh_auth_key: 'keep-me'\nvault_gh_review_token: ''\nvault_codex_api_key: ''\n")
        self.env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(self.dir / 'scripts/vault-pass.sh'))
        self.encrypt()

    def encrypt(self):
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)

    def run_script(self, token, stdin_allowed=True):
        script = 'tty-vault-set-gh-review-token.py' if stdin_allowed else 'vault-set-gh-review-token.py'
        return subprocess.run([sys.executable, '-I', str(self.dir / 'scripts' / script), str(self.vault)],
                              input=token + '\n', cwd=self.dir, env=self.env, capture_output=True, text=True,
                              timeout=60)

    def test_with_no_terminal_it_refuses_and_reads_nothing(self):
        before = self.vault.read_bytes()
        result = self.run_script(TOKEN, stdin_allowed=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('no terminal', result.stderr)
        self.assertIn('nothing changed', result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)

    def decrypted(self):
        out = subprocess.run([str(VAULT_BIN), 'view', str(self.vault)], env=self.env, check=True, capture_output=True,
                             text=True)
        return yaml.safe_load(out.stdout)

    def test_sets_the_token_and_keeps_the_rest(self):
        result = self.run_script(TOKEN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)  # never printed
        self.assertIn('stored', result.stderr)
        values = self.decrypted()
        self.assertEqual(values['vault_gh_review_token'], TOKEN)
        self.assertEqual(values['vault_ssh_auth_key'], 'keep-me')
        self.assertEqual(values['vault_codex_api_key'], '')
        self.assertTrue(self.vault.read_text().startswith('$ANSIBLE_VAULT'))
        self.assertEqual(self.vault.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_script(TOKEN + 'X').returncode, 0)  # a new token replaces the old one
        self.assertEqual(self.decrypted()['vault_gh_review_token'], TOKEN + 'X')

    def test_a_missing_entry_is_added(self):
        self.vault.write_text("vault_ssh_auth_key: 'keep-me'\n")
        self.encrypt()
        self.assertEqual(self.run_script(TOKEN).returncode, 0)
        self.assertEqual(self.decrypted(), {'vault_ssh_auth_key': 'keep-me', 'vault_gh_review_token': TOKEN})

    def test_the_same_token_again_changes_nothing(self):
        self.assertEqual(self.run_script(TOKEN).returncode, 0)
        before = self.vault.read_bytes()
        again = self.run_script(TOKEN)
        self.assertEqual(again.returncode, 3)
        self.assertIn('nothing changed', again.stderr)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_refuses_classic_and_malformed_tokens(self):
        before = self.vault.read_bytes()
        bad_tokens = [
            '', 'short', 'ghp_' + 'a' * 36, 'gho_' + 'a' * 36, 'ghs_' + 'a' * 36, 'github_pat_short',
            'github_pat_' + 'a' * 301, 'github_pat_has spaces in the token value', "github_pat_quo'te-aaaaaaaaaaaaaaaa",
            "{{ lookup('pipe', 'id') }}" + TOKEN, 'x' + TOKEN,
        ]
        for bad in bad_tokens:
            result = self.run_script(bad)
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertIn('nothing changed', result.stderr, bad)
            self.assertNotIn('Traceback', result.stderr, bad)
            if bad:
                self.assertNotIn(bad, result.stdout + result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_a_wrong_password_or_a_plaintext_vault_is_a_clear_error(self):
        before = self.vault.read_bytes()
        (self.dir / 'scripts/vault-pass.sh').write_text('#!/bin/sh\necho another-password\n')
        result = self.run_script(TOKEN)
        self.assertIn('could not be decrypted', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)
        self.vault.write_text("vault_gh_review_token: ''\n")
        result = self.run_script(TOKEN)  # refused before any prompt
        self.assertIn('is not an encrypted vault', result.stderr)
        self.assertEqual(self.vault.read_text(), "vault_gh_review_token: ''\n")


@unittest.skipUnless(VAULT_BIN.exists(), 'no dev venv (make bootstrap)')
class VaultGhReviewTokenSecrets(VaultGhReviewToken):
    VAULT = 'secrets/vault.yml'


if __name__ == '__main__':
    unittest.main()
