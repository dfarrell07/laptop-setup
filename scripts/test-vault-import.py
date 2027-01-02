#!/usr/bin/env python3
"""Vault import and rollback in both layouts; only fixture ciphertext and fake key helpers are used."""
import fcntl
import os
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
fixture_vault = runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault']
VAULT_HEAD = b'$ANSIBLE_VAULT;1.1;AES256\n6162\n'


class VaultImportTests(unittest.TestCase):
    VAULT = 'group_vars/all/vault.yml'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        self.repo.mkdir()
        self.vault = fixture_vault(self.repo, self.VAULT)
        for name in ('vault-import.sh', 'vault-init.sh'):
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        # A writer and dispatch stand-in let us exercise install and rollback without hardware or host secrets.
        writer = self.repo / 'scripts/write-vault-pass.sh'
        writer.write_text('#!/bin/sh\nprintf "#!/bin/sh\\nexit 99\\n" > scripts/vault-pass.sh\n'
                          'chmod 700 scripts/vault-pass.sh\necho fixture > scripts/vault-pass.sh.sha256\n')
        writer.chmod(0o700)
        dispatch = self.repo / 'scripts/verify-ansible-args.sh'
        dispatch.write_text('#!/bin/sh\nexit "${TEST_DECRYPT_RC:-0}"\n')
        dispatch.chmod(0o700)
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        self.source = self.repo.parent / 'source.yml'
        self.source.write_bytes(VAULT_HEAD)

    def run_import(self, *args, **env):
        return subprocess.run(['bash', str(self.repo / 'scripts/vault-import.sh'), *map(str, args)],
                              cwd=self.repo, capture_output=True, text=True, timeout=60,
                              env=dict(self.env, **env))

    def test_needs_a_source(self):
        result = self.run_import()
        self.assertEqual(result.returncode, 1)
        self.assertIn('usage: make vault-import', result.stderr)

    def test_rejects_an_option_like_source(self):
        self.assertIn("must not start with '-'", self.run_import('-oProxyCommand=x').stderr)

    def test_missing_path(self):
        result = self.run_import('/nonexistent/vault.yml')
        self.assertEqual(result.returncode, 1)
        self.assertIn('no such file or directory', result.stderr)

    def test_plaintext_is_not_imported(self):
        self.source.write_text('vault_placeholder: x\n')
        result = self.run_import(self.source)
        self.assertEqual(result.returncode, 1)
        self.assertIn('is not an encrypted Ansible vault', result.stderr)
        self.assertFalse((self.repo / 'scripts/vault-pass.sh').exists())

    def test_a_plaintext_vault_with_local_values_is_never_replaced(self):
        self.vault.write_text('vault_placeholder: ""\nvault_fixture_token: typed-by-hand\n')
        before = self.vault.read_bytes()
        result = self.run_import(self.source)
        self.assertEqual(result.returncode, 1)
        self.assertIn('differs from the committed stub', result.stderr)
        self.assertIn(f'git show HEAD:{self.VAULT} > {self.VAULT}', result.stderr)  # says how to keep or drop them
        self.assertNotIn('typed-by-hand', result.stdout + result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)
        self.assertFalse((self.repo / 'scripts/vault-pass.sh').exists())
        subprocess.run(['git', 'show', f'HEAD:{self.VAULT}'], cwd=self.repo, env=self.env, check=True,
                       stdout=self.vault.open('wb'))
        result = self.run_import(self.source)  # the stub restored: the import goes ahead
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.vault.read_bytes(), VAULT_HEAD)

    def test_a_directory_must_hold_exactly_one_vault(self):
        source = self.repo.parent / 'backup'
        source.mkdir()
        self.assertIn('found 0', self.run_import(source).stderr)
        for layout in ('group_vars/all/vault.yml', 'secrets/vault.yml'):
            vault = source / 'repo' / layout
            vault.parent.mkdir(parents=True, exist_ok=True)
            vault.write_bytes(VAULT_HEAD)
        self.assertIn('found 2', self.run_import(source).stderr)

    def test_imports_files_checkouts_and_backup_directories_of_both_layouts(self):
        for layout in ('vault.yml', 'group_vars/all/vault.yml', 'secrets/vault.yml',
                       'archived/repo/group_vars/all/vault.yml', 'archived/repo/secrets/vault.yml'):
            with self.subTest(source=layout), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / layout
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(VAULT_HEAD)
                for path in (source, Path(tmp)):
                    self.vault.write_text('vault_placeholder: ""\n')
                    result = self.run_import(path)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.vault.read_bytes(), VAULT_HEAD)
                    self.assertEqual(self.vault.stat().st_mode & 0o777, 0o600)
                    flag = subprocess.run(['git', 'ls-files', '-v', '--', self.VAULT], cwd=self.repo,
                                          env=self.env, check=True, capture_output=True, text=True).stdout
                    self.assertTrue(flag.startswith('S '))

    def test_failed_backup_keeps_helper(self):
        helper = self.repo / 'scripts/vault-pass.sh'
        helper.write_text('ci-dummy-vault-password')
        baseline = helper.with_name('vault-pass.sh.sha256')
        baseline.write_text('old checksum')
        cp = self.repo / 'cp'
        cp.write_text('#!/bin/sh\n[ "$1" != "$FAIL_COPY" ] || exit 1\nexec /bin/cp "$@"\n')
        cp.chmod(0o755)
        for original in (helper, baseline):
            with self.subTest(original=original):
                result = self.run_import(self.source, PATH=f'{self.repo}:{os.environ["PATH"]}',
                                         FAIL_COPY=str(original.relative_to(self.repo)), TEST_DECRYPT_RC='1')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(helper.read_text(), 'ci-dummy-vault-password')
                self.assertEqual(baseline.read_text(), 'old checksum')

    def test_failed_decrypt_restores_previous_helper_and_vault(self):
        helper = self.repo / 'scripts/vault-pass.sh'
        helper.write_text('#!/bin/sh\n# private edited fixture\nexit 99\n')
        helper.chmod(0o700)
        baseline = helper.with_name('vault-pass.sh.sha256')
        baseline.write_text('old checksum\n')
        before = self.vault.read_bytes()
        # Use the same generated helper so the failure reaches the decrypt step.
        subprocess.run([str(self.repo / 'scripts/write-vault-pass.sh')], cwd=self.repo, check=True)
        old_helper, old_sha = helper.read_bytes(), baseline.read_bytes()
        result = self.run_import(self.source, TEST_DECRYPT_RC='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('did not open the vault', result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)
        self.assertEqual(helper.read_bytes(), old_helper)
        self.assertEqual(baseline.read_bytes(), old_sha)

    def test_refuses_ambiguous_or_symlinked_local_paths_before_writing(self):
        other = self.repo / ('secrets/vault.yml' if self.VAULT.startswith('group_vars') else 'group_vars/all/vault.yml')
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_bytes(VAULT_HEAD)
        result = self.run_import(self.source)
        self.assertIn('run make pull to finish the vault move first', result.stderr)
        other.unlink()
        other.symlink_to(self.source)
        result = self.run_import(self.source)
        self.assertIn('symlink', result.stderr)
        self.assertFalse((self.repo / 'scripts/vault-pass.sh').exists())

    def test_rejects_a_symlinked_source(self):
        source = self.repo.parent / 'link.yml'
        source.symlink_to(self.source)
        self.assertIn('symlink', self.run_import(source).stderr)

    def test_imports_through_symlinked_checkout_and_source_ancestors(self):
        alias = self.repo.parent / 'ancestor'
        alias.symlink_to(self.tmp.name, target_is_directory=True)
        self.repo = alias / 'repo'
        source_root = alias / 'source-checkout'
        source = source_root / 'secrets/vault.yml'
        source.parent.mkdir(parents=True)
        source.write_bytes(VAULT_HEAD)
        for path in (source, source_root):
            with self.subTest(source=str(path)):
                self.vault.write_text('vault_placeholder: ""\n')
                result = self.run_import(path)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.vault.read_bytes(), VAULT_HEAD)
                with (self.repo / '.git/vault-write.lock').open('r+') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_source_directory_symlinks_inside_a_checkout_are_refused(self):
        source_root = self.repo.parent / 'source-checkout'
        source_root.mkdir()
        elsewhere = self.repo.parent / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / 'vault.yml').write_bytes(VAULT_HEAD)
        (source_root / 'secrets').symlink_to(elsewhere, target_is_directory=True)
        result = self.run_import(source_root / 'secrets/vault.yml')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink component:', result.stderr)
        self.assertEqual(self.vault.read_text(), 'vault_placeholder: ""\n')

    def test_import_preserves_its_source_during_retry_cleanup(self):
        for suffix in ('backup', 'tmp.Ab1234Cd5678'):
            with self.subTest(suffix=suffix):
                self.vault.write_text('vault_placeholder: ""\n')
                source = self.vault.with_name('vault.yml.import.' + suffix)
                source.write_bytes(VAULT_HEAD)
                result = self.run_import(source)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(source.read_bytes(), VAULT_HEAD)
                self.assertEqual(self.vault.read_bytes(), VAULT_HEAD)

    def test_no_temp_file_left_behind(self):
        self.run_import('/nonexistent/vault.yml')
        self.assertEqual(list(self.vault.parent.glob('vault.yml.import.*')), [])


class VaultImportSecretsTests(VaultImportTests):
    VAULT = 'secrets/vault.yml'


if __name__ == '__main__':
    unittest.main()
