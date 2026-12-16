#!/usr/bin/env python3
"""scripts/vault-set-signing-key.py (make vault-signing-key): a throwaway vault, fake key files, a fake vault-pass.sh."""
import fcntl
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
fixture_vault = runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault']
SCRIPT = ROOT / 'scripts/vault-set-signing-key.py'
VAULT_BIN = ROOT / '.venv/bin/ansible-vault'
PRIVATE = '-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\nZmFrZQ==\n-----END OPENSSH PRIVATE KEY-----\n'
PUBLIC = 'sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29t signing\n'


@unittest.skipUnless(VAULT_BIN.exists(), 'no dev venv (make bootstrap)')
class VaultSigningKey(unittest.TestCase):
    VAULT = 'group_vars/all/vault.yml'

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / 'scripts').mkdir()
        shutil.copy(SCRIPT, self.dir / 'scripts/vault-set-signing-key.py')
        (self.dir / 'scripts/vault-pass.sh').write_text('#!/bin/sh\necho test-password\n')
        (self.dir / 'scripts/vault-pass.sh').chmod(0o700)
        self.vault = fixture_vault(self.dir, self.VAULT)
        # The mistake this target replaces: paths pasted where the key contents belong.
        self.vault.write_text("vault_ssh_auth_key: 'keep-me'\n"
                              "vault_ssh_signing_key: /home/me/.ssh/id_ed25519_sk_signing\n"
                              "vault_ssh_signing_key_pub: /home/me/.ssh/id_ed25519_sk_signing.pub\n"
                              "vault_codex_api_key: ''\n")
        self.env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(self.dir / 'scripts/vault-pass.sh'))
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)
        self.key = self.dir / 'id_ed25519_sk_signing'
        self.key.write_text(PRIVATE)
        Path(f'{self.key}.pub').write_text(PUBLIC)

    def run_script(self, key=None):
        return subprocess.run([sys.executable, str(self.dir / 'scripts/vault-set-signing-key.py'),
                               str(self.key if key is None else key),
                               str(self.vault)], cwd=self.dir, env=self.env, capture_output=True, text=True, timeout=60)

    def decrypted(self):
        out = subprocess.run([str(VAULT_BIN), 'view', str(self.vault)], env=self.env, check=True, capture_output=True,
                             text=True)
        return yaml.safe_load(out.stdout)

    def test_writer_through_a_symlinked_ancestor_uses_the_tracked_layout(self):
        alias = self.dir / 'ancestor'
        alias.symlink_to(self.dir, target_is_directory=True)
        # Pass the inactive canonical name: the adapter must still select the tracked one.
        inactive = 'secrets/vault.yml' if self.VAULT.startswith('group_vars') else 'group_vars/all/vault.yml'
        result = subprocess.run([sys.executable, str(alias / 'scripts/vault-set-signing-key.py'),
                                 str(self.key), str(alias / inactive)], cwd=alias, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.decrypted()['vault_ssh_signing_key'], PRIVATE)
        self.assertFalse((self.dir / inactive).exists())
        with (self.dir / '.git/vault-write.lock').open('r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_ambiguous_and_symlinked_local_vaults_are_refused_before_decryption(self):
        other_name = 'secrets/vault.yml' if self.VAULT.startswith('group_vars') else 'group_vars/all/vault.yml'
        other = self.dir / other_name
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_bytes(self.vault.read_bytes())
        helper = self.dir / 'scripts/vault-pass.sh'
        touched = self.dir / 'unexpected-touch'
        helper.write_text('#!/bin/sh\ntouch unexpected-touch\nexit 99\n')
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('both vault paths', result.stderr)
        self.assertFalse(touched.exists())
        other.unlink()
        other.symlink_to(self.vault)
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        self.assertFalse(touched.exists())

    def test_pending_pull_and_live_lock_refuse_before_decryption(self):
        helper = self.dir / 'scripts/vault-pass.sh'
        helper.write_text('#!/bin/sh\ntouch unexpected-touch\nexit 99\n')
        backup = self.dir / '.git/vault.yml.pull-backup'
        backup.write_bytes(self.vault.read_bytes())
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('run make pull to finish the vault move first', result.stderr)
        backup.unlink()
        lock = self.dir / '.git/vault-write.lock'
        stream = lock.open('a')
        self.addCleanup(stream.close)
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('another vault operation', result.stderr)
        self.assertFalse((self.dir / 'unexpected-touch').exists())

    def test_writer_holds_the_checkout_lock_through_decryption_and_installation(self):
        helper = self.dir / 'scripts/vault-pass.sh'
        marker, release = self.dir / 'reading', self.dir / 'release'
        helper.write_text('#!/bin/sh\ntouch reading\nwhile [ ! -e release ]; do sleep 0.05; done\necho test-password\n')
        writer = subprocess.Popen([sys.executable, str(self.dir / 'scripts/vault-set-signing-key.py'),
                                   str(self.key), str(self.vault)], cwd=self.dir, env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            contender = subprocess.run(['bash', str(self.dir / 'scripts/vault-path.sh'), '--write', 'true'],
                                       cwd=self.dir, env=self.env, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(contender.returncode, 0)
            self.assertIn('another vault operation', contender.stderr)
        finally:
            release.touch()
            out, err = writer.communicate(timeout=30)
        self.assertEqual(writer.returncode, 0, out + err)
        with (self.dir / '.git/vault-write.lock').open('r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_next_writer_removes_only_its_own_abandoned_temps(self):
        abandoned = self.vault.parent / '.vault-set.abcd1234'
        abandoned.write_bytes(self.vault.read_bytes())
        keep = self.vault.parent / '.vault-set.notes'
        keep.write_text('unrelated\n')
        elsewhere = self.dir / '.vault-set.abcd1234'
        elsewhere.write_text('unrelated\n')
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(abandoned.exists())
        self.assertTrue(keep.exists())
        self.assertTrue(elsewhere.exists())

    def test_sets_both_entries_and_keeps_the_rest(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('PRIVATE KEY', result.stdout + result.stderr)  # nothing secret printed
        self.assertNotIn('AAAAGnNr', result.stdout + result.stderr)
        values = self.decrypted()
        self.assertEqual(values['vault_ssh_signing_key'], PRIVATE)
        self.assertEqual(values['vault_ssh_signing_key_pub'], PUBLIC.strip())
        self.assertEqual(values['vault_ssh_auth_key'], 'keep-me')
        self.assertEqual(values['vault_codex_api_key'], '')
        self.assertTrue(self.vault.read_text().startswith('$ANSIBLE_VAULT'))
        self.assertEqual(self.vault.stat().st_mode & 0o777, 0o600)
        Path(f'{self.key}.pub').write_text(PUBLIC.replace('signing', 'renamed'))
        self.assertEqual(self.run_script().returncode, 0)  # a second run replaces the block it wrote
        self.assertEqual(self.decrypted()['vault_ssh_signing_key'], PRIVATE)
        self.assertEqual(self.decrypted()['vault_ssh_signing_key_pub'], PUBLIC.replace('signing', 'renamed').strip())

    def test_refuses_files_that_are_not_keys(self):
        before = self.vault.read_bytes()
        Path(f'{self.key}.pub').write_text('/home/me/.ssh/id_ed25519_sk_signing.pub\n')
        self.assertIn('not a single public key line', self.run_script().stderr)
        Path(f'{self.key}.pub').write_text(PUBLIC)
        self.key.write_text('/home/me/.ssh/id_ed25519_sk_signing\n')
        self.assertIn('not a private key file', self.run_script().stderr)
        self.assertIn('is not a regular file', self.run_script(self.dir / 'missing').stderr)
        # vault values are templated: a header line or a comment carrying Jinja, or a #jinja2 header, is refused
        for key_text, pub_text in ((PRIVATE.replace('-----\n', '-----\nComment: {{ 6 * 7 }}\n', 1), PUBLIC),
                                   (PRIVATE, PUBLIC.rstrip('\n') + ' {{ 6 * 9 }}\n'),
                                   ("#jinja2:variable_start_string:'<<'\n" + PRIVATE, PUBLIC)):
            self.key.write_text(key_text)
            Path(f'{self.key}.pub').write_text(pub_text)
            result = self.run_script()
            self.assertNotEqual(result.returncode, 0)
            # the random temp dir in the message can itself contain 42
            self.assertNotIn('42', result.stderr.replace(str(self.dir), '<dir>'))
        self.assertEqual(self.vault.read_bytes(), before)


    def test_a_layout_it_cannot_edit_safely_is_left_untouched(self):
        """The reviewer's repros: a list value, an anchor used elsewhere, a document end marker, a quoted key."""
        for text in ["vault_ssh_signing_key:\n- a\nvault_list:\n- keep1\n",
                     "vault_ssh_signing_key: &anc |\n  old\nvault_a: *anc\n",
                     "vault_a: x\n...\n",
                     '"vault_ssh_signing_key": old\nvault_a: x\n']:
            self.vault.write_text(text)
            subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)
            before = self.vault.read_bytes()
            result = self.run_script()
            self.assertNotEqual(result.returncode, 0, text)
            self.assertIn('cannot edit safely', result.stderr, text)
            self.assertEqual(self.vault.read_bytes(), before, text)

    def test_the_same_key_again_changes_nothing(self):
        self.assertEqual(self.run_script().returncode, 0)
        before = self.vault.read_bytes()
        again = self.run_script()
        self.assertEqual(again.returncode, 3)
        self.assertIn('nothing changed', again.stderr)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_an_empty_key_is_a_clear_error(self):
        result = self.run_script(key=' ')
        self.assertIn('KEY is empty', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

class VaultSigningKeySecrets(VaultSigningKey):
    VAULT = 'secrets/vault.yml'


if __name__ == '__main__':
    unittest.main()
