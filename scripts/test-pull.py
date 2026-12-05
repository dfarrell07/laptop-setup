#!/usr/bin/env python3
"""Tests for scripts/pull.sh (make pull): fast-forward that keeps a skip-worktree local vault."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PULL = ROOT / 'scripts/pull.sh'
VAULT = 'group_vars/all/vault.yml'
NEW_VAULT = 'secrets/vault.yml'
CIPHER = b'$ANSIBLE_VAULT;1.1;AES256\n616263646566\n'
ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t',
           GIT_AUTHOR_EMAIL='t@example.com', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.com')


def git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True).stdout


class PullTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.upstream, self.clone = base / 'upstream', base / 'clone'
        git(base, 'init', '-q', '-b', 'main', str(self.upstream))
        (self.upstream / 'group_vars/all').mkdir(parents=True)
        (self.upstream / VAULT).write_text('vault_a: ""\n')
        (self.upstream / 'README').write_text('one\n')
        git(self.upstream, 'add', '.')
        git(self.upstream, 'commit', '-qm', 'one')
        git(base, 'clone', '-q', str(self.upstream), str(self.clone))
        (self.clone / VAULT).write_bytes(CIPHER)
        git(self.clone, 'update-index', '--skip-worktree', '--', VAULT)

    def tearDown(self):
        self.tmp.cleanup()

    def upstream_commit(self, path, text):
        (self.upstream / path).write_text(text)
        git(self.upstream, 'commit', '-qam', path)

    def pull(self):
        return subprocess.run(['bash', str(PULL)], cwd=self.clone, env=ENV, capture_output=True, text=True)

    def test_keeps_the_local_vault_across_a_stub_change(self):
        self.upstream_commit(VAULT, 'vault_a: ""\nvault_b: ""\n')
        self.upstream_commit('README', 'two\n')
        self.assertNotEqual(subprocess.run(['git', 'pull', '--ff-only'], cwd=self.clone, env=ENV,
                                           capture_output=True).returncode, 0)  # what make pull exists for
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.clone / 'README').read_text(), 'two\n')
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)
        self.assertEqual(git(self.clone, 'ls-files', '-v', '--', VAULT)[0], 'S')
        self.assertIn('the vault stub changed upstream', result.stdout)
        self.assertFalse((self.clone / '.git/vault.yml.pull-backup').exists())

    def test_a_failed_pull_puts_the_vault_back(self):
        self.upstream_commit('README', 'upstream\n')
        (self.clone / 'README').write_text('local\n')
        git(self.clone, 'commit', '-qam', 'local')  # diverged: --ff-only fails
        result = self.pull()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)
        self.assertEqual(git(self.clone, 'ls-files', '-v', '--', VAULT)[0], 'S')
        self.assertFalse((self.clone / '.git/vault.yml.pull-backup').exists())

    def test_refuses_other_local_changes_and_a_leftover_backup(self):
        (self.clone / 'README').write_text('edited\n')
        result = self.pull()
        self.assertIn('local changes besides', result.stderr)
        git(self.clone, 'checkout', '-q', '--', 'README')
        (self.clone / '.git/vault.yml.pull-backup').write_text('the only copy\n')
        result = self.pull()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('exists from an earlier make pull', result.stderr)
        self.assertEqual((self.clone / '.git/vault.yml.pull-backup').read_text(), 'the only copy\n')

    def test_a_checkout_without_a_local_vault_pulls_plainly(self):
        git(self.clone, 'update-index', '--no-skip-worktree', '--', VAULT)
        git(self.clone, 'checkout', '-q', '--', VAULT)
        self.upstream_commit(VAULT, 'vault_a: ""\nvault_b: ""\n')
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('vault_b', (self.clone / VAULT).read_text())

    def move_upstream(self):
        (self.upstream / 'secrets').mkdir()
        git(self.upstream, 'mv', VAULT, NEW_VAULT)
        git(self.upstream, 'commit', '-qm', 'move stub')

    def assert_migrated(self):
        self.assertEqual((self.clone / NEW_VAULT).read_bytes(), CIPHER)
        self.assertEqual((self.clone / NEW_VAULT).stat().st_mode & 0o777, 0o600)
        self.assertEqual(git(self.clone, 'ls-files', '-v', '--', NEW_VAULT)[0], 'S')
        self.assertFalse((self.clone / VAULT).exists())
        self.assertFalse((self.clone / '.git/vault.yml.pull-backup').exists())

    def test_moves_local_ciphertext_with_the_stub(self):
        self.move_upstream()
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()

    def test_subsequent_stub_changes_in_the_new_layout_keep_ciphertext(self):
        self.move_upstream()
        self.assertEqual(self.pull().returncode, 0)
        self.upstream_commit(NEW_VAULT, 'vault_a: ""\nvault_b: ""\n')
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()

    def test_rename_without_a_local_vault_just_pulls_the_stub(self):
        git(self.clone, 'update-index', '--no-skip-worktree', '--', VAULT)
        git(self.clone, 'checkout', '-q', '--', VAULT)
        self.move_upstream()
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.clone / NEW_VAULT).read_text(), 'vault_a: ""\n')
        self.assertFalse((self.clone / VAULT).exists())

    def test_refuses_two_matching_copies_even_with_a_backup(self):
        (self.clone / '.git/vault.yml.pull-backup').write_bytes(CIPHER)
        (self.clone / NEW_VAULT).parent.mkdir()
        (self.clone / NEW_VAULT).write_bytes(CIPHER)
        result = self.pull()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('both vault paths', result.stderr)
        self.assertEqual((self.clone / '.git/vault.yml.pull-backup').read_bytes(), CIPHER)

    def test_recovers_after_each_interrupted_migration_step(self):
        self.move_upstream()
        # Kill the shell immediately after a real filesystem/git operation, bypassing its EXIT trap.
        # Each fixture starts before the rename, with only the old path tracked.
        steps = ['backup', 'unmark', 'checkout', 'pull', 'copy', 'chmod', 'mark', 'install', 'remove-old', 'remove-backup']
        pristine = self.clone.parent / 'pristine'
        shutil.copytree(self.clone, pristine)
        real = {name: shutil.which(name) for name in ('git', 'cp', 'chmod', 'mv', 'rm', 'ln')}
        fake = self.clone.parent / 'bin'
        fake.mkdir()
        wrapper = fake / 'wrapper'
        wrapper.write_text('''#!/usr/bin/env python3
import os, signal, subprocess, sys
from pathlib import Path
name, args = Path(sys.argv[0]).name, sys.argv[1:]
rc = subprocess.run([os.environ['REAL_' + name.upper()], *args]).returncode
step = os.environ['INTERRUPT_STEP']
hit = ((step == 'backup' and name == 'ln') or
       (name == 'git' and ((step == 'unmark' and '--no-skip-worktree' in args) or
                          (step == 'checkout' and 'checkout' in args) or
                          (step == 'pull' and 'pull' in args) or
                          (step == 'mark' and '--skip-worktree' in args))) or
       (step == 'copy' and name == 'cp' and '.pull.' in args[-1]) or
       (step == 'chmod' and name == 'chmod' and 'secrets/vault.yml.pull.' in args[-1]) or
       (step == 'install' and name == 'mv') or
       (step == 'remove-old' and name == 'rm' and args[-1] == 'group_vars/all/vault.yml') or
       (step == 'remove-backup' and name == 'rm' and args[-1].endswith('vault.yml.pull-backup')))
if not rc and hit:
    os.kill(os.getppid(), signal.SIGKILL)
sys.exit(rc)
''')
        wrapper.chmod(0o755)
        for name in real:
            (fake / name).symlink_to(wrapper)
        for step in steps:
            with self.subTest(step=step):
                shutil.rmtree(self.clone)
                shutil.copytree(pristine, self.clone)
                env = dict(ENV, PATH=str(fake) + ':' + os.environ['PATH'], INTERRUPT_STEP=step,
                           **{'REAL_' + k.upper(): v for k, v in real.items()})
                result = subprocess.run(['bash', str(PULL)], cwd=self.clone, env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0, f'interruption not reached: {step}')
                result = self.pull()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_migrated()

    def test_old_pull_leftover_is_recovered(self):
        self.move_upstream()
        backup = self.clone / '.git/vault.yml.pull-backup'
        backup.write_bytes(CIPHER)
        git(self.clone, 'update-index', '--no-skip-worktree', '--', VAULT)
        git(self.clone, 'checkout', '-q', '--', VAULT)
        git(self.clone, 'pull', '--ff-only')
        (self.clone / VAULT).parent.mkdir(parents=True, exist_ok=True)
        (self.clone / VAULT).write_bytes(CIPHER)  # the old trap restored to the now-untracked path
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()

    def test_backup_only_is_recovered(self):
        (self.clone / '.git/vault.yml.pull-backup').write_bytes(CIPHER)
        (self.clone / VAULT).unlink()
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)

    def test_refuses_both_paths_without_a_backup(self):
        (self.clone / NEW_VAULT).parent.mkdir()
        (self.clone / NEW_VAULT).write_bytes(CIPHER)
        result = self.pull()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('both vault paths', result.stderr)
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)

    def test_refuses_leaf_and_parent_symlinks_even_at_the_unused_path(self):
        for path in (VAULT, NEW_VAULT, 'secrets', 'group_vars/all'):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as outside:
                original = self.clone / path
                saved = self.clone.parent / 'saved'
                existed = original.exists()
                if existed:
                    original.rename(saved)
                original.parent.mkdir(parents=True, exist_ok=True)
                original.symlink_to(Path(outside) / 'absent')
                result = self.pull()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('symlink', result.stderr)
                original.unlink()
                if existed:
                    saved.rename(original)


if __name__ == '__main__':
    unittest.main()
