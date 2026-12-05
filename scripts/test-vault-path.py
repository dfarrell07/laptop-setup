#!/usr/bin/env python3
"""Vault path selection and refusal checks, using only throwaway Git repositories."""
import os
import runpy
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HELPER = Path(__file__).with_name('vault-path.sh')
ROOT = HELPER.parent.parent
fixture_vault = runpy.run_path(str(HELPER.with_name('vault-test-fixture.py')))['fixture_vault']
OLD, NEW = 'group_vars/all/vault.yml', 'secrets/vault.yml'


class VaultPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git('init', '-q')

    def git(self, *args):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false',
                               *args], cwd=self.root, env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                                                              GIT_CONFIG_NOSYSTEM='1'),
                              check=True, capture_output=True, text=True).stdout

    def resolve(self):
        return subprocess.run(['bash', str(HELPER), str(self.root)], capture_output=True, text=True)

    def track(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('stub\n')
        self.git('add', name)

    def test_defaults_old_and_ignores_untracked_new(self):
        self.track(OLD)
        self.assertEqual(self.resolve().stdout.strip(), OLD)
        (self.root / OLD).unlink()
        (self.root / NEW).parent.mkdir()
        (self.root / NEW).write_text('untracked\n')
        self.assertEqual(self.resolve().stdout.strip(), OLD)

    def test_selects_new_from_index_or_head_even_when_missing(self):
        self.track(NEW)
        self.assertEqual(self.resolve().stdout.strip(), NEW)
        self.git('commit', '-qm', 'fixture')
        self.git('rm', '-q', NEW)
        self.assertEqual(self.resolve().stdout.strip(), NEW)

    def test_refuses_two_regular_files_even_when_identical(self):
        self.track(OLD)
        self.track(NEW)
        result = self.resolve()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('both vault paths', result.stderr)

    def test_refuses_all_symlink_components_and_nonregular_leaves(self):
        for name in (OLD, NEW, 'group_vars', 'group_vars/all', 'secrets'):
            with self.subTest(name=name):
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(self.root / 'absent')
                result = self.resolve()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('symlink', result.stderr)
                path.unlink()
                for parent in ('group_vars', 'secrets'):
                    if (self.root / parent).exists():
                        shutil.rmtree(self.root / parent)
        (self.root / NEW).parent.mkdir()
        (self.root / NEW).mkdir()
        self.assertNotEqual(self.resolve().returncode, 0)


class VaultPathCallers(unittest.TestCase):
    VAULT = OLD

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.repo = self.home / 'checkout'
        self.repo.mkdir()
        self.vault = fixture_vault(self.repo, self.VAULT)
        self.vault.write_bytes(b'$ANSIBLE_VAULT;1.1;AES256\n6162\n')
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), PATH=str(self.bin) + ':' + os.environ['PATH'],
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')

    def executable(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o700)

    def test_backup_copies_the_resolved_vault_and_import_finds_it(self):
        for name in ('backup.sh', 'verify-vault-stub.py', 'vault-import.sh'):
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        self.executable('getent', 'echo ' + shlex.quote(f't:x:1000:1000::{self.home}:/bin/sh'))
        result = subprocess.run(['bash', str(self.repo / 'scripts/backup.sh')], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        backups = list(self.home.glob('laptop-setup-backup-*'))
        self.assertEqual(len(backups), 1)
        copied = backups[0] / 'checkout' / self.VAULT
        self.assertEqual(copied.read_bytes(), self.vault.read_bytes())
        # The decrypt stand-in fails: reaching it proves backup discovery accepted this layout,
        # and the previous local stub must still be intact after rollback.
        self.vault.write_text('vault_placeholder: ""\n')
        writer = self.repo / 'scripts/write-vault-pass.sh'
        writer.write_text('#!/bin/sh\nprintf "#!/bin/sh\\nexit 99\\n" > scripts/vault-pass.sh\n'
                          'chmod 700 scripts/vault-pass.sh\n')
        writer.chmod(0o700)
        dispatch = self.repo / 'scripts/verify-ansible-args.sh'
        dispatch.write_text('#!/bin/sh\nexit 1\n')
        dispatch.chmod(0o700)
        result = subprocess.run(['bash', str(self.repo / 'scripts/vault-import.sh'), str(backups[0])],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertIn('did not open the vault', result.stderr)
        self.assertEqual(self.vault.read_text(), 'vault_placeholder: ""\n')

    def test_smoke_shared_comparison_uses_resolved_path(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        begin = source.index('  # Shared vault (docs/shared-vault.md):')
        end = source.index('  unset _vp', begin)
        shared = self.home / 'shared'
        shared.mkdir()
        (shared / 'vault.yml').write_bytes(self.vault.read_bytes())
        (shared / 'vault-pass.age').write_text('fixture\n')
        ids = self.home / 'identities'
        ids.write_text('AGE-PLUGIN-YUBIKEY-FIXTURE\n')
        helper = self.repo / 'scripts/vault-pass.sh'
        helper.write_text('# laptop-setup shared vault helper (scripts/vault-shared.sh)\n'
                          f"exec age -d -i '{ids}' '{shared}/vault-pass.age'\n")
        for name in ('age', 'age-plugin-yubikey'):
            self.executable(name, 'exit 99')  # only command availability is checked
        prefix = 'set -euo pipefail\nSCRIPT_DIR=$1\n_vp=$1/vault-pass.sh\nrecord() { echo "$*"; }\n'
        command = ['bash', '-c', prefix + source[begin:end], 'fixture', str(self.repo / 'scripts')]
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('vault-shared PASS', result.stdout)
        self.vault.write_text('different\n')
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertIn(f'vault-shared WARN {self.VAULT} differs', result.stdout)

    def test_make_edit_and_view_pass_the_resolved_path_and_refuse_ambiguity(self):
        shutil.copy(ROOT / 'Makefile', self.repo / 'Makefile')
        shared = self.repo / 'scripts/vault-shared.sh'
        shared.write_text('#!/bin/sh\nexit 1\n')
        shared.chmod(0o700)
        dispatch = self.repo / 'scripts/verify-ansible-args.sh'
        dispatch.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        dispatch.chmod(0o700)
        for target, action in (('vault-edit', 'edit'), ('vault-view', 'view')):
            result = subprocess.run(['make', '--no-print-directory', target], cwd=self.repo, env=self.env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ['ansible-vault', action, self.VAULT])
        other = self.repo / (NEW if self.VAULT == OLD else OLD)
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text('other\n')
        result = subprocess.run(['make', '--no-print-directory', 'vault-edit'], cwd=self.repo, env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('both vault paths', result.stderr)

    def test_shared_install_refuses_before_writing_when_skip_worktree_fails(self):
        source = (ROOT / 'scripts/vault-shared.sh').read_text()
        begin = source.index('install_local() {')
        end = source.index('\n}\n', begin) + 3
        helper = self.repo / 'scripts/vault-pass.sh'
        helper.write_text('previous fixture helper\n')
        before = self.vault.read_bytes()
        self.executable('git', 'exit 1')
        prefix = ('set -euo pipefail\nVAULT=$1\nPASS_SH=$2\n'
                  'die() { echo "$*" >&2; exit 1; }\n'
                  'active() { return 0; }\nhelper_text() { echo changed; }\n'
                  'write_helper() { echo changed > "$PASS_SH"; }\n')
        result = subprocess.run(['bash', '-c', prefix + source[begin:end] + '\ninstall_local',
                                 'fixture', self.VAULT, str(helper)], cwd=self.repo, env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('skip-worktree', result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)
        self.assertEqual(helper.read_text(), 'previous fixture helper\n')


class VaultPathCallersSecrets(VaultPathCallers):
    VAULT = NEW


if __name__ == '__main__':
    unittest.main()
