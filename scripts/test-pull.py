#!/usr/bin/env python3
"""Tests for scripts/pull.sh (make pull): fast-forward that keeps a skip-worktree local vault."""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PULL = ROOT / 'scripts/pull.sh'
VAULT = 'group_vars/all/vault.yml'
NEW_VAULT = 'secrets/vault.yml'
CIPHER = b'$ANSIBLE_VAULT;1.1;AES256\n616263646566\n'
ENV = {k: v for k, v in os.environ.items()
       if k not in ('GIT_DIR', 'GIT_INDEX_FILE', 'GIT_WORK_TREE', 'GIT_COMMON_DIR')}
ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t',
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
        (self.upstream / VAULT).write_text('vault_placeholder: encrypt-me\nvault_a: ""\n')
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
        self.upstream_commit(VAULT, 'vault_placeholder: encrypt-me\nvault_a: ""\nvault_b: ""\n')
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
        self.upstream_commit(VAULT, 'vault_placeholder: encrypt-me\nvault_a: ""\nvault_b: ""\n')
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('vault_b', (self.clone / VAULT).read_text())

    def test_ordinary_pull_refuses_any_vault_differing_from_the_committed_stub(self):
        for path in (VAULT, NEW_VAULT):
            if path == NEW_VAULT:
                self.move_upstream()
                self.assertEqual(self.pull().returncode, 0)
            git(self.clone, 'update-index', '--no-skip-worktree', '--', path)
            for content in (CIPHER, b'vault_a: local-plaintext\n'):
                with self.subTest(path=path, content=content):
                    (self.clone / path).write_bytes(content)
                    result = self.pull()
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn('differs from the committed stub', result.stderr)
                    self.assertIn('run git update-index --skip-worktree -- ' + path, result.stderr)
                    self.assertEqual((self.clone / path).read_bytes(), content)
                    self.assertNotEqual(git(self.clone, 'ls-files', '-v', '--', path)[0], 'S')
            # Restore the expected local-vault state before migrating the next layout.
            (self.clone / path).write_bytes(CIPHER)
            git(self.clone, 'update-index', '--skip-worktree', '--', path)

    def test_refuses_an_incoming_commit_whose_vault_is_not_a_stub(self):
        head = git(self.clone, 'rev-parse', 'HEAD')
        self.upstream_commit(VAULT, CIPHER.decode())
        result = self.pull()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{VAULT} is not a vault stub', result.stderr)
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), head)
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)
        self.assertEqual(git(self.clone, 'ls-files', '-v', '--', VAULT)[0], 'S')

    def test_git_environment_overrides_are_refused_before_recovery(self):
        backup = self.clone / '.git/vault.yml.pull-backup'
        alternate = self.clone.parent / 'alternate-index'
        alternate.write_bytes((self.clone / '.git/index').read_bytes())
        for name, value in (('GIT_INDEX_FILE', str(alternate)), ('GIT_DIR', str(self.clone / '.git')),
                            ('GIT_WORK_TREE', str(self.clone))):
            for selected in (value, ''):
                with self.subTest(variable=name, value=selected):
                    backup.write_bytes(CIPHER)
                    before = (self.clone / '.git/index').read_bytes(), alternate.read_bytes()
                    result = subprocess.run(['bash', str(PULL)], cwd=self.clone, env=dict(ENV, **{name: selected}),
                                            capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(name, result.stderr)
                    self.assertIn('unset', result.stderr)
                    self.assertEqual(backup.read_bytes(), CIPHER)
                    self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)
                    self.assertEqual(((self.clone / '.git/index').read_bytes(), alternate.read_bytes()), before)

    def move_upstream(self):
        (self.upstream / 'secrets').mkdir()
        git(self.upstream, 'mv', VAULT, NEW_VAULT)
        git(self.upstream, 'commit', '-qm', 'move stub')

    def assert_migrated(self):
        self.assertEqual((self.clone / NEW_VAULT).read_bytes(), CIPHER)
        self.assertEqual((self.clone / NEW_VAULT).stat().st_mode & 0o777, 0o600)
        self.assertEqual(git(self.clone, 'ls-files', '-v', '--', NEW_VAULT)[0], 'S')
        self.assertFalse((self.clone / VAULT).exists())
        git_dir = Path(git(self.clone, 'rev-parse', '--absolute-git-dir').strip())
        self.assertFalse((git_dir / 'vault.yml.pull-backup').exists())

    def test_moves_local_ciphertext_with_the_stub(self):
        self.move_upstream()
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()
        self.assertNotIn('the vault stub changed upstream', result.stdout)

    def test_moves_vault_with_checkout_and_git_dir_under_a_symlinked_ancestor(self):
        alias = self.clone.parent / 'ancestor'
        alias.symlink_to(self.tmp.name, target_is_directory=True)
        self.clone = alias / 'clone'
        git(self.clone, 'init', '-q', '--separate-git-dir', str(alias / 'metadata'))
        self.move_upstream()
        result = subprocess.run(['bash', '-c', 'cd "$1" && bash "$2"',
                                 'test', str(self.clone), str(PULL)],
                                env=ENV, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()
        for name in ('vault.yml.pull-backup', 'vault.yml.pull-backup.stubs'):
            self.assertFalse((alias / 'metadata' / name).exists(), name)

    def test_symlinked_backup_and_stub_record_are_refused(self):
        for name in ('vault.yml.pull-backup', 'vault.yml.pull-backup.stubs'):
            with self.subTest(path=name):
                link = self.clone / '.git' / name
                link.symlink_to(self.clone.parent / 'absent')
                result = self.pull()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('symlink component:', result.stderr)
                self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)
                link.unlink()

    def test_subsequent_stub_changes_in_the_new_layout_keep_ciphertext(self):
        self.move_upstream()
        self.assertEqual(self.pull().returncode, 0)
        self.upstream_commit(NEW_VAULT, 'vault_placeholder: encrypt-me\nvault_a: ""\nvault_b: ""\n')
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()

    def test_rename_without_a_local_vault_just_pulls_the_stub(self):
        git(self.clone, 'update-index', '--no-skip-worktree', '--', VAULT)
        git(self.clone, 'checkout', '-q', '--', VAULT)
        self.move_upstream()
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.clone / NEW_VAULT).read_text(), 'vault_placeholder: encrypt-me\nvault_a: ""\n')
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
        real = {name: shutil.which(name) for name in ('git', 'cat', 'chmod', 'mv', 'rm', 'ln')}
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
                          (step == 'checkout' and 'show' in args and any(x.startswith('HEAD:') for x in args)) or
                          (step == 'pull' and 'merge' in args) or
                          (step == 'mark' and '--skip-worktree' in args))) or
       (step == 'copy' and name == 'cat' and args[-1].endswith('vault.yml.pull-backup')) or
       (step == 'chmod' and name == 'chmod' and 'secrets/vault.yml.pull.' in args[-1]) or
       (step == 'install' and name == 'mv' and args[-1] == 'secrets/vault.yml') or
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
                for path in list(self.clone.glob('**/vault.yml.pull.*')) + list(self.clone.glob('.git/vault.yml.pull-backup.*')):
                    self.assertEqual(path.stat().st_mode & 0o077, 0, str(path))
                for path in (VAULT, NEW_VAULT):
                    entry = git(self.clone, 'ls-files', '-v', '--', path)
                    if entry and entry[0] != 'S' and (self.clone / path).exists():
                        self.assertNotEqual((self.clone / path).read_bytes(), CIPHER,
                                            'ciphertext exposed as a tracked modification')
                result = self.pull()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_migrated()
                self.assertFalse(list((self.clone / '.git').glob('vault.yml.pull-backup.??????')))

    def test_backup_temp_links_removed_only_when_a_complete_identical_copy_exists(self):
        backup = self.clone / '.git/vault.yml.pull-backup'
        backup.write_bytes(CIPHER)
        leftover = backup.with_name(backup.name + '.ABC123')
        os.link(backup, leftover)
        unrelated = backup.with_name(backup.name + '.notes')
        unrelated.write_text('unrelated')
        near_match = backup.with_name(backup.name + '.notes.ABC123')
        near_match.write_bytes(CIPHER)
        different = backup.with_name(backup.name + '.DIFF12')
        different.write_text('different: keep the only copy')
        link = backup.with_name(backup.name + '.LINK12')
        link.symlink_to(different)
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(leftover.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(near_match.exists())
        self.assertTrue(different.exists())
        self.assertTrue(link.is_symlink())
        # An interruption just after canonical-backup removal leaves only its temp link.
        leftover.write_bytes(CIPHER)
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(leftover.exists())
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)

    def test_live_checkout_lock_refuses_without_consuming_backup(self):
        lock = self.clone / '.git/vault-write.lock'
        stream = lock.open('a')
        self.addCleanup(stream.close)
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        backup = self.clone / '.git/vault.yml.pull-backup'
        backup.write_bytes(CIPHER)
        result = self.pull()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('another vault operation', result.stderr)
        self.assertEqual(backup.read_bytes(), CIPHER)
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)

    def test_overlapping_pull_does_not_recover_the_live_pulls_backup(self):
        fake = self.clone.parent / 'pause-bin'
        fake.mkdir()
        marker = fake / 'paused'
        release = fake / 'release'
        wrapper = fake / 'ln'
        wrapper.write_text(f'''#!/bin/sh
{shutil.which('ln')} "$@" || exit $?
touch "{marker}"
while [ ! -e "{release}" ]; do sleep 0.05; done
''')
        wrapper.chmod(0o700)
        env = dict(ENV, PATH=str(fake) + ':' + ENV['PATH'])
        first = subprocess.Popen(['bash', str(PULL)], cwd=self.clone, env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            result = self.pull()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('another vault operation', result.stderr)
            self.assertEqual((self.clone / '.git/vault.yml.pull-backup').read_bytes(), CIPHER)
        finally:
            release.touch()
            out, err = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0, out + err)
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)

    def test_sibling_pulls_inheriting_one_held_lock_are_both_refused(self):
        backup = self.clone / '.git/vault.yml.pull-backup'
        backup.write_bytes(CIPHER)
        code = '''import concurrent.futures,json,os,subprocess,sys
def pull(_):
    result = subprocess.run(['bash', sys.argv[1]], pass_fds=(int(os.environ['VAULT_LOCK_FD']),),
                            capture_output=True, text=True, timeout=15)
    return result.returncode, result.stderr
with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    print(json.dumps(list(pool.map(pull, range(2)))))
'''
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/vault-lock.py'), '--',
                                 sys.executable, '-I', '-c', code, str(PULL)],
                                cwd=self.clone, env=ENV, capture_output=True, text=True, timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr)
        results = json.loads(result.stdout)
        self.assertEqual([status for status, _ in results], [75, 75], results)
        for _, message in results:
            self.assertIn('another vault operation', message)
        self.assertEqual(backup.read_bytes(), CIPHER)
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)

    def test_recovers_incoming_stub_with_old_head_after_killed_fast_forward(self):
        self.upstream_commit(VAULT, 'vault_placeholder: encrypt-me\nvault_a: ""\nvault_b: ""\n')
        fake = self.clone.parent / 'mid-checkout'
        fake.mkdir()
        wrapper = fake / 'git'
        wrapper.write_text(f'''#!/usr/bin/env python3
import os, signal, subprocess, sys
args = sys.argv[1:]
real = {shutil.which('git')!r}
if ('pull' in args or 'merge' in args) and '--ff-only' in args:
    subprocess.run([real, 'fetch'], check=True)
    data = subprocess.check_output([real, 'show', '@{{u}}:{VAULT}'])
    with open({VAULT!r}, 'wb') as f:
        f.write(data)
    os.kill(os.getppid(), signal.SIGKILL)
else:
    sys.exit(subprocess.run([real, *args]).returncode)
''')
        wrapper.chmod(0o700)
        old = git(self.clone, 'rev-parse', 'HEAD')
        result = subprocess.run(['bash', str(PULL)], cwd=self.clone,
                                env=dict(ENV, PATH=str(fake) + ':' + ENV['PATH']), capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), old)
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.clone / VAULT).read_bytes(), CIPHER)
        self.assertFalse((self.clone / '.git/vault.yml.pull-backup').exists())

    def test_recorded_incoming_stub_recovers_a_rename_with_old_head(self):
        self.move_upstream()
        git(self.clone, 'fetch')
        incoming = git(self.clone, 'rev-parse', '@{u}:' + NEW_VAULT).strip()
        backup = self.clone / '.git/vault.yml.pull-backup'
        backup.write_bytes(CIPHER)
        backup.with_suffix(backup.suffix + '.stubs').write_text(f'{NEW_VAULT} {incoming}\n')
        (self.clone / VAULT).unlink()
        (self.clone / NEW_VAULT).parent.mkdir()
        (self.clone / NEW_VAULT).write_text(git(self.clone, 'show', incoming))
        git(self.clone, 'read-tree', '@{u}')  # index published, ref update not yet performed
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()

    def test_reconciling_an_incoming_index_never_unhides_ciphertext(self):
        self.move_upstream()
        git(self.clone, 'fetch')
        incoming = git(self.clone, 'rev-parse', '@{u}:' + NEW_VAULT).strip()
        backup = self.clone / '.git/vault.yml.pull-backup'
        backup.write_bytes(CIPHER)
        backup.with_suffix(backup.suffix + '.stubs').write_text(f'{NEW_VAULT} {incoming}\n')
        (self.clone / NEW_VAULT).parent.mkdir()
        (self.clone / NEW_VAULT).write_text(git(self.clone, 'show', incoming))
        git(self.clone, 'read-tree', '@{u}')
        fake = self.clone.parent / 'reset-bin'
        fake.mkdir()
        wrapper = fake / 'git'
        wrapper.write_text(f'''#!/bin/sh
{shutil.which('git')} "$@" || exit $?
case "$1" in reset) kill -KILL "$PPID";; esac
''')
        wrapper.chmod(0o700)
        result = subprocess.run(['bash', str(PULL)], cwd=self.clone,
                                env=dict(ENV, PATH=str(fake) + ':' + ENV['PATH']), capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        entry = git(self.clone, 'ls-files', '-v', '--', VAULT)
        if entry and entry[0] != 'S':
            self.assertNotEqual((self.clone / VAULT).read_bytes(), CIPHER)
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()

    def test_only_untracked_ciphertext_is_recovered_before_git_can_overwrite_it(self):
        self.move_upstream()
        (self.clone / '.git/info/exclude').write_text('/secrets/vault.yml\n')
        git(self.clone, 'update-index', '--no-skip-worktree', VAULT)
        (self.clone / VAULT).unlink()
        (self.clone / NEW_VAULT).parent.mkdir()
        (self.clone / NEW_VAULT).write_bytes(CIPHER)
        result = self.pull()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_migrated()

    def test_unknown_stub_or_index_edit_keeps_the_backup(self):
        backup = self.clone / '.git/vault.yml.pull-backup'
        backup.write_bytes(CIPHER)
        (self.clone / VAULT).write_text('vault_placeholder: encrypt-me\nvault_unknown: ""\n')
        result = self.pull()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('keeping the backup', result.stderr)
        self.assertEqual(backup.read_bytes(), CIPHER)
        git(self.clone, 'update-index', '--no-skip-worktree', VAULT)
        git(self.clone, 'add', VAULT)
        result = self.pull()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('vault index differs', result.stderr)
        self.assertEqual(backup.read_bytes(), CIPHER)

    def test_syncs_backup_before_checkout_and_restoration_before_backup_removal(self):
        fake = self.clone.parent / 'sync-bin'
        fake.mkdir()
        log = fake / 'events'
        for name in ('ln', 'git', 'mv', 'rm', 'sync'):
            wrapper = fake / name
            wrapper.write_text(f'''#!/bin/sh
printf '%s %s\\n' {name} "$*" >> "{log}"
exec {shutil.which(name)} "$@"
''')
            wrapper.chmod(0o700)
        result = subprocess.run(['bash', str(PULL)], cwd=self.clone,
                                env=dict(ENV, PATH=str(fake) + ':' + ENV['PATH']), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        events = log.read_text().splitlines()
        backup = next(i for i, x in enumerate(events) if x.startswith('ln '))
        unmark = next(i for i, x in enumerate(events) if '--no-skip-worktree' in x)
        install = max(i for i, x in enumerate(events) if x.startswith('mv '))
        remove = next(i for i, x in enumerate(events) if x.startswith('rm ') and x.endswith('vault.yml.pull-backup'))
        self.assertIn('sync ', events[backup + 1:unmark])
        self.assertIn('sync ', events[install + 1:remove])

    def test_interrupted_recovery_never_leaves_public_temporary_ciphertext(self):
        backup = self.clone / '.git/vault.yml.pull-backup'
        backup.write_bytes(CIPHER)
        backup.chmod(0o644)  # legacy backup: its permissions must never propagate to the private temporary
        (self.clone / VAULT).unlink()
        fake = self.clone.parent / 'copy-bin'
        fake.mkdir()
        for name in ('cp', 'cat'):
            wrapper = fake / name
            wrapper.write_text(f'''#!/bin/sh
{shutil.which(name)} "$@" || exit $?
case "$*" in *vault.yml.pull-backup*) kill -KILL "$PPID";; esac
''')
            wrapper.chmod(0o700)
        result = subprocess.run(['bash', str(PULL)], cwd=self.clone,
                                env=dict(ENV, PATH=str(fake) + ':' + ENV['PATH']), capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        leftovers = list(self.clone.glob('**/vault.yml.pull.*'))
        self.assertTrue(leftovers)
        for path in leftovers:
            self.assertEqual(path.stat().st_mode & 0o077, 0, str(path))
        self.assertEqual(self.pull().returncode, 0)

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
