#!/usr/bin/env python3
"""scripts/vault-set-ssh-auth-keys.py (make vault-ssh-auth-keys): a throwaway vault, fake .pub files, a fake
vault-pass.sh."""
import base64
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
SCRIPT = ROOT / 'scripts/vault-set-ssh-auth-keys.py'
HELPER = ROOT / 'scripts/vault-set-signing-key.py'
VAULT_BIN = ROOT / '.venv/bin/ansible-vault'
def fake_key(seed, comment):
    blob = base64.b64encode(b'\x00\x00\x00\x1ask-ssh-ed25519@openssh.com' + bytes([seed]) * 32).decode()
    return f'sk-ssh-ed25519@openssh.com {blob} {comment}'


THINKPAD = fake_key(1, 'yubikey-111')
MAC = fake_key(2, 'yubikey-222')
MAC_BACKUP = fake_key(3, 'yubikey-333')


@unittest.skipUnless(VAULT_BIN.exists(), 'no dev venv (make bootstrap)')
class VaultSshAuthKeys(unittest.TestCase):
    VAULT = 'group_vars/all/vault.yml'

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / 'scripts').mkdir()
        for f in (SCRIPT, HELPER):
            shutil.copy(f, self.dir / 'scripts' / f.name)
        (self.dir / 'scripts/vault-pass.sh').write_text('#!/bin/sh\necho test-password\n')
        (self.dir / 'scripts/vault-pass.sh').chmod(0o700)
        self.ssh = self.dir / 'ssh'
        self.ssh.mkdir()
        self.vault = fixture_vault(self.dir, self.VAULT)
        self.vault.write_text("vault_ssh_auth_key: |\n  stands for the ThinkPad's key handle\n  second line\n"
                              f"vault_ssh_auth_key_pub: |\n  {THINKPAD}\n"
                              "vault_codex_api_key: ''\n")
        self.env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(self.dir / 'scripts/vault-pass.sh'))
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)

    def run_script(self):
        return subprocess.run([sys.executable, str(self.dir / 'scripts' / SCRIPT.name), str(self.ssh), str(self.vault)],
                              cwd=self.dir, env=self.env, capture_output=True, text=True, timeout=60)

    def decrypted(self):
        out = subprocess.run([str(VAULT_BIN), 'view', str(self.vault)], env=self.env, check=True, capture_output=True,
                             text=True)
        return yaml.safe_load(out.stdout)

    def test_appends_missing_keys_keeps_order_and_the_rest(self):
        (self.ssh / 'id_ed25519_sk.pub').write_text(MAC + '\n')
        (self.ssh / 'id_ed25519_sk_backup.pub').write_text(MAC_BACKUP + '\n')
        before = self.decrypted()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('added 2 SSH public key(s)', result.stderr)
        after = self.decrypted()
        self.assertEqual(after['vault_ssh_auth_key_pub'].splitlines(), [THINKPAD, MAC, MAC_BACKUP])  # first stays first
        self.assertEqual(after['vault_ssh_auth_key'], before['vault_ssh_auth_key'])
        self.assertEqual(after['vault_codex_api_key'], '')
        self.assertTrue(self.vault.read_text().startswith('$ANSIBLE_VAULT'))
        self.assertEqual(self.vault.stat().st_mode & 0o777, 0o600)
        # a re-run changes nothing and says so with exit 3, leaving the file byte for byte
        raw = self.vault.read_bytes()
        again = self.run_script()
        self.assertEqual(again.returncode, 3, again.stderr)
        self.assertEqual(self.vault.read_bytes(), raw)

    def test_key_already_listed_under_another_comment_is_not_added_twice(self):
        (self.ssh / 'id_ed25519_sk.pub').write_text(THINKPAD.replace('yubikey-111', 'renamed') + '\n')
        result = self.run_script()
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(self.decrypted()['vault_ssh_auth_key_pub'].splitlines(), [THINKPAD])

    def test_refuses_bad_files_and_leaves_the_vault(self):
        raw = self.vault.read_bytes()
        self.assertIn('run make ssh-keys first', self.run_script().stderr)
        (self.ssh / 'id_ed25519_sk.pub').write_text('/home/me/.ssh/id_ed25519_sk.pub\n')
        self.assertIn('public key line', self.run_script().stderr)
        (self.ssh / 'id_ed25519_sk.pub').write_text(MAC + ' {{ 6 * 7 }}\n')
        self.assertIn('template markers', self.run_script().stderr)
        (self.ssh / 'id_ed25519_sk.pub').unlink()
        (self.ssh / 'id_ed25519_sk.pub').symlink_to(self.dir / 'elsewhere.pub')
        (self.dir / 'elsewhere.pub').write_text(MAC + '\n')
        self.assertIn('is not a regular file', self.run_script().stderr)
        self.assertEqual(self.vault.read_bytes(), raw)

    def test_a_vault_without_ssh_keys_is_left_to_vault_init(self):
        subprocess.run([str(VAULT_BIN), 'decrypt', str(self.vault)], env=self.env, check=True, capture_output=True)
        self.vault.write_text("vault_ssh_auth_key: ''\nvault_ssh_auth_key_pub: ''\n")
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)
        raw = self.vault.read_bytes()
        (self.ssh / 'id_ed25519_sk.pub').write_text(MAC + '\n')
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn('make vault-init', result.stderr)  # its first line must be the key of vault_ssh_auth_key
        self.assertEqual(self.vault.read_bytes(), raw)

    def test_same_key_in_two_files_is_added_once_and_options_are_read_past(self):
        subprocess.run([str(VAULT_BIN), 'decrypt', str(self.vault)], env=self.env, check=True, capture_output=True)
        self.vault.write_text(f"vault_ssh_auth_key: 'handle'\nvault_ssh_auth_key_pub: |\n"
                              f"  from=\"10.0.0.0/8\" {THINKPAD}\n")
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)
        (self.ssh / 'id_ed25519_sk.pub').write_text(THINKPAD + '\n')  # listed already, behind options
        (self.ssh / 'id_ed25519_sk_backup.pub').write_text(MAC + '\n')
        (self.ssh / 'id_ed25519_sk_backup2.pub').write_text(MAC.replace('yubikey-222', 'copy') + '\n')
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.decrypted()['vault_ssh_auth_key_pub'].splitlines(),
                         [f'from="10.0.0.0/8" {THINKPAD}', MAC])

    def vault_with(self, pub_block):
        subprocess.run([str(VAULT_BIN), 'decrypt', str(self.vault)], env=self.env, check=True, capture_output=True)
        self.vault.write_text("vault_ssh_auth_key: 'handle'\nvault_ssh_auth_key_pub: |\n"
                              + ''.join(f'  {l}\n' for l in pub_block))
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)

    def test_key_like_words_inside_a_quoted_option_are_not_the_key(self):
        restricted = f'command="exec ssh-agent bash -c foo" {THINKPAD}'
        self.vault_with([restricted])
        (self.ssh / 'id_ed25519_sk.pub').write_text(THINKPAD + '\n')
        self.assertEqual(self.run_script().returncode, 3)  # already listed: no unrestricted copy is added
        self.assertEqual(self.decrypted()['vault_ssh_auth_key_pub'].splitlines(), [restricted])

    def test_blob_with_no_key_material_or_a_bad_length_is_refused(self):
        for raw in (b'\x00\x00\x00\x1ask-ssh-ed25519@openssh.com',  # the type alone
                    b'\xff\xff\xff\xffsk-ssh-ed25519@openssh.com' + b'\x01' * 32):  # a length past the end
            (self.ssh / 'id_ed25519_sk.pub').write_text(
                f'sk-ssh-ed25519@openssh.com {base64.b64encode(raw).decode()} yubikey-9\n')
            self.assertIn('does not hold a valid key', self.run_script().stderr)

    def test_commented_key_does_not_count_and_quoted_options_are_read_past(self):
        self.vault_with([f'command="env A=1 B=2" {THINKPAD}', f'# {MAC} (retired)'])
        (self.ssh / 'id_ed25519_sk.pub').write_text(THINKPAD + '\n')
        (self.ssh / 'id_ed25519_sk_backup.pub').write_text(MAC + '\n')
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.decrypted()['vault_ssh_auth_key_pub'].splitlines(),
                         [f'command="env A=1 B=2" {THINKPAD}', f'# {MAC} (retired)', MAC])

    def test_comment_only_list_is_refused(self):
        self.vault_with([f'# {THINKPAD}'])
        raw = self.vault.read_bytes()
        (self.ssh / 'id_ed25519_sk.pub').write_text(MAC + '\n')
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn('lists no active key', result.stderr)
        self.assertEqual(self.vault.read_bytes(), raw)

    def test_refuses_key_types_sshd_rejects_bad_blobs_and_dangling_links(self):
        raw = self.vault.read_bytes()
        (self.ssh / 'id_ed25519_sk.pub').write_text('ssh-rsa ' + MAC.split()[1] + ' rsa\n')
        self.assertIn('not a single ed25519', self.run_script().stderr)
        (self.ssh / 'id_ed25519_sk.pub').write_text('sk-ssh-ed25519@openssh.com AAAA yubikey-9\n')
        self.assertIn('does not hold a valid key', self.run_script().stderr)
        # a blob of another type under an ed25519-sk label
        other = base64.b64encode(b'\x00\x00\x00\x0bssh-ed25519' + b'\x01' * 32).decode()
        (self.ssh / 'id_ed25519_sk.pub').write_text(f'sk-ssh-ed25519@openssh.com {other} yubikey-9\n')
        self.assertIn('does not hold a valid key', self.run_script().stderr)
        (self.ssh / 'id_ed25519_sk.pub').write_text(MAC + '\x1b[2J\n')  # a terminal escape in the comment
        self.assertIn('public key line', self.run_script().stderr)
        (self.ssh / 'id_ed25519_sk.pub').unlink()
        (self.ssh / 'id_ed25519_sk_backup.pub').symlink_to(self.dir / 'missing.pub')
        self.assertIn('is not a regular file', self.run_script().stderr)
        self.assertEqual(self.vault.read_bytes(), raw)


class VaultSshAuthKeysSecrets(VaultSshAuthKeys):
    VAULT = 'secrets/vault.yml'


if __name__ == '__main__':
    unittest.main()
