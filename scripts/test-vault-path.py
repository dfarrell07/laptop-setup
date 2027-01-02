#!/usr/bin/env python3
"""Vault path selection and refusal checks, using only throwaway Git repositories."""
import fcntl
import os
import pty
import runpy
import shlex
import shutil
import subprocess
import tempfile
import time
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
        self.root = Path(self.tmp.name) / 'checkout'
        self.root.mkdir()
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
        self.git('add', '-f', name)

    def test_checkout_under_a_symlinked_ancestor_accepts_both_layouts(self):
        alias = Path(self.tmp.name) / 'ancestor'
        alias.symlink_to(self.tmp.name, target_is_directory=True)
        self.root = alias / 'checkout'
        for name in (OLD, NEW):
            with self.subTest(layout=name):
                self.track(name)
                result = subprocess.run(['bash', '-c', 'cd "$1" && bash "$2" "$PWD"',
                                         'test', str(self.root), str(HELPER.absolute())],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), name)
                self.git('rm', '-q', '-f', name)

    def test_internal_directory_symlink_is_refused_under_a_symlinked_ancestor(self):
        alias = Path(self.tmp.name) / 'ancestor'
        alias.symlink_to(self.tmp.name, target_is_directory=True)
        self.root = alias / 'checkout'
        elsewhere = Path(self.tmp.name) / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / 'vault.yml').write_text('stub\n')
        for name in ('secrets', 'group_vars/all'):
            with self.subTest(directory=name):
                link = self.root / name
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(elsewhere, target_is_directory=True)
                result = self.resolve()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('symlink component:', result.stderr)
                self.assertTrue(result.stderr.rstrip().endswith('/checkout/' + name), result.stderr)
                link.unlink()

    def test_writer_lock_in_a_git_dir_under_a_symlinked_ancestor(self):
        alias = Path(self.tmp.name) / 'ancestor'
        alias.symlink_to(self.tmp.name, target_is_directory=True)
        git_dir = alias / 'metadata'
        self.git('init', '-q', '--separate-git-dir', str(git_dir))
        result = subprocess.run(['bash', str(HELPER), '--write', 'true'], cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((git_dir / 'vault-write.lock').is_file())

    def test_symlinked_writer_lock_is_refused(self):
        (self.root / '.git/vault-write.lock').symlink_to(self.root / 'absent')
        result = subprocess.run(['bash', str(HELPER), '--write', 'true'], cwd=self.root,
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink component:', result.stderr)

    def test_refuses_a_missing_tracked_path_with_nonstub_at_other_path(self):
        self.track(OLD)
        self.assertEqual(self.resolve().stdout.strip(), OLD)
        (self.root / OLD).unlink()
        (self.root / NEW).parent.mkdir()
        (self.root / NEW).write_text('untracked\n')
        self.assertIn('run make pull to finish the vault move first', self.resolve().stderr)

    def test_pending_move_refuses_even_with_only_the_tracked_stub_present(self):
        self.track(OLD)
        backup = self.root / '.git/vault.yml.pull-backup'
        backup.write_text('encrypted backup\n')
        result = self.resolve()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('run make pull to finish the vault move first', result.stderr)

    def test_ignored_vaults_and_writer_temps_cannot_be_staged_and_guard_accepts_them(self):
        # Both canonical paths are ignored only when untracked; tracked stubs stay tracked.
        import runpy
        parser = runpy.run_path(str(ROOT / 'scripts/parse-config.py'))
        shutil.copy(ROOT / '.gitignore', self.root / '.gitignore')
        self.track(OLD)
        self.git('commit', '-qm', 'stub')
        for directory in ('group_vars/all', 'secrets'):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
            for name in ('vault.yml', '.vault-set.abcd1234', 'vault.yml.shared.abcdef',
                         'vault.yml.pre-shared.abcdef', 'vault.yml.import.abcdef', 'vault.yml.pull.abcdef',
                         *(f'vault.yml.{kind}.tmp.ABC123xyz456' for kind in ('shared', 'import', 'pull', 'pre-shared', 'init'))):
                path = directory + '/' + name
                if path == OLD:
                    continue
                (self.root / path).write_text('fixture ciphertext\n')
                result = subprocess.run(['git', 'check-ignore', path], cwd=self.root, capture_output=True)
                self.assertEqual(result.returncode, 0, path)
                self.assertIsNotNone(parser['UNTRACKED_ALLOWED'].fullmatch(path), path)
        self.git('add', '-A')
        self.assertEqual(self.git('diff', '--cached', '--name-only').strip(), '.gitignore')

    def test_tracked_stub_with_only_ciphertext_at_other_path_requires_pull(self):
        self.track(OLD)
        self.git('commit', '-qm', 'stub')
        (self.root / NEW).parent.mkdir()
        (self.root / NEW).write_text('$ANSIBLE_VAULT;1.1;AES256\n6162\n')
        result = self.resolve()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('run make pull to finish the vault move first', result.stderr)

    def test_untracked_old_vault_is_ignored_after_the_rename(self):
        self.track(NEW)
        self.git('commit', '-qm', 'stub')
        shutil.copy(ROOT / '.gitignore', self.root / '.gitignore')
        (self.root / OLD).parent.mkdir(parents=True)
        (self.root / OLD).write_text('$ANSIBLE_VAULT;1.1;AES256\n6162\n')
        self.git('add', '-A')
        self.assertEqual(self.git('diff', '--cached', '--name-only').strip(), '.gitignore')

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

    def test_locked_scripts_reexecute_by_absolute_path_from_scripts_directory(self):
        for name in ('vault-init.sh', 'vault-import.sh', 'vault-shared.sh', 'yubikey-lib.sh'):
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        for name, args, status, message in (
                ('vault-init.sh', [], 1, 'scripts/vault-pass.sh missing'),
                ('vault-import.sh', [], 1, 'usage: make vault-import'),
                ('vault-shared.sh', ['active'], 3, '')):
            with self.subTest(script=name):
                result = subprocess.run(['bash', './' + name, *args], cwd=self.repo / 'scripts', env=self.env,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertNotIn('No such file or directory', result.stderr)
                self.assertIn(message, result.stderr)

    def test_import_and_shared_refuse_git_environment_overrides_before_any_installation(self):
        for name in ('vault-import.sh', 'vault-shared.sh', 'yubikey-lib.sh'):
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        alternate = self.home / 'alternate-index'
        alternate.write_bytes((self.repo / '.git/index').read_bytes())
        for name, value in (('GIT_INDEX_FILE', str(alternate)), ('GIT_DIR', str(self.repo / '.git')),
                            ('GIT_WORK_TREE', str(self.repo))):
            for selected in (value, ''):
                for script, args in (('vault-import.sh', []), ('vault-shared.sh', ['active'])):
                    with self.subTest(variable=name, value=selected, script=script):
                        before = (self.repo / '.git/index').read_bytes(), alternate.read_bytes()
                        result = subprocess.run(['bash', 'scripts/' + script, *args], cwd=self.repo,
                                                env=dict(self.env, **{name: selected}),
                                                capture_output=True, text=True, timeout=10)
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn(name, result.stderr)
                        self.assertIn('unset', result.stderr)
                        self.assertEqual(((self.repo / '.git/index').read_bytes(), alternate.read_bytes()), before)
                        self.assertEqual(self.vault.read_bytes(), b'$ANSIBLE_VAULT;1.1;AES256\n6162\n')
                        self.assertFalse((self.repo / 'scripts/vault-pass.sh').exists())

    def test_setup_refuses_an_unreadable_vault_before_ykman(self):
        # chmod(000) really refuses a read for the ordinary user running this suite.
        # Root can read it, so refuse to pretend that root verified this boundary.
        if os.geteuid() == 0:
            self.skipTest('requires an unprivileged user to exercise a failed vault read')
        shutil.copy(ROOT / 'scripts/setup-yubikeys.sh', self.repo / 'scripts/setup-yubikeys.sh')
        self.executable('ykman', 'touch ' + shlex.quote(str(self.home / 'unexpected-ykman')) + '; exit 99')
        # Stop the broken implementation before its interactive program loop, even
        # when it ignores the failed read. No test can reach real key programming.
        self.executable('od', 'case " $* " in *" -N20 "*) touch ' +
                        shlex.quote(str(self.home / 'unexpected-secret')) + '; exit 99;; esac\nexec ' +
                        shlex.quote(shutil.which('od')) + ' "$@"')
        self.vault.chmod(0)
        self.addCleanup(self.vault.chmod, 0o600)
        with self.assertRaises(PermissionError):
            self.vault.read_bytes()
        master, slave = pty.openpty()
        try:
            result = subprocess.run(['bash', 'scripts/setup-yubikeys.sh'], cwd=self.repo, env=self.env,
                                    stdin=slave, capture_output=True, text=True, timeout=10)
        finally:
            os.close(slave)
            os.close(master)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot read the first line of ' + self.VAULT, result.stderr)
        self.assertFalse((self.home / 'unexpected-ykman').exists())
        self.assertFalse((self.home / 'unexpected-secret').exists())
        self.assertFalse((self.repo / 'scripts/vault-pass.sh').exists())

    def test_consumers_and_writers_refuse_a_pending_backup_before_external_commands(self):
        scripts = ('setup-yubikeys.sh', 'ssh-keys.sh', 'backup.sh', 'vault-init.sh',
                   'vault-import.sh', 'vault-shared.sh')
        for name in scripts:
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        shutil.copy(ROOT / 'Makefile', self.repo / 'Makefile')
        self.executable('getent', 'echo ' + shlex.quote(f't:x:1000:1000::{self.home}:/bin/sh'))
        (self.repo / '.git/vault.yml.pull-backup').write_bytes(self.vault.read_bytes())
        for name in scripts:
            with self.subTest(script=name):
                result = subprocess.run(['bash', str(self.repo / 'scripts' / name)], env=self.env,
                                        capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('run make pull to finish the vault move first', result.stderr)
        for target in ('vault-edit', 'vault-view'):
            result = subprocess.run(['make', target], cwd=self.repo, env=self.env,
                                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('run make pull to finish the vault move first', result.stderr)

    def test_all_writers_refuse_a_live_pull_lock(self):
        for name in ('vault-init.sh', 'vault-import.sh', 'vault-shared.sh'):
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        shutil.copy(ROOT / 'Makefile', self.repo / 'Makefile')
        lock = self.repo / '.git/vault-write.lock'
        stream = lock.open('a')
        self.addCleanup(stream.close)
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for command in (['bash', 'scripts/vault-init.sh'], ['bash', 'scripts/vault-import.sh'],
                        ['bash', 'scripts/vault-shared.sh', 'status'], ['make', 'vault-edit']):
            with self.subTest(command=command):
                result = subprocess.run(command, cwd=self.repo, env=self.env,
                                        capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('another vault operation', result.stderr)
        self.assertEqual(self.vault.read_bytes(), b'$ANSIBLE_VAULT;1.1;AES256\n6162\n')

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
        pending = self.repo / '.git/vault.yml.pull-backup'
        pending.write_bytes(self.vault.read_bytes())
        refused = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('run make pull to finish the vault move first', refused.stderr)
        pending.unlink()
        self.vault.write_text('different\n')
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertIn(f'vault-shared WARN {self.VAULT} differs', result.stdout)

    def test_make_edit_and_view_pass_the_resolved_path_and_refuse_ambiguity(self):
        shutil.copy(ROOT / 'Makefile', self.repo / 'Makefile')
        shared = self.repo / 'scripts/vault-shared.sh'
        shared.write_text('#!/bin/sh\nexit 3\n')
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

    def test_make_probe_failure_never_falls_back_to_a_local_operation(self):
        shutil.copy(ROOT / 'Makefile', self.repo / 'Makefile')
        shared = self.repo / 'scripts/vault-shared.sh'
        shared.write_text('#!/bin/sh\nexit 75\n')
        shared.chmod(0o700)
        dispatch = self.repo / 'scripts/verify-ansible-args.sh'
        dispatch.write_text('#!/bin/sh\ntouch unexpected-local-operation\n')
        dispatch.chmod(0o700)
        for target in ('vault-edit', 'vault-view'):
            result = subprocess.run(['make', target], cwd=self.repo, env=self.env,
                                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.repo / 'unexpected-local-operation').exists())

    def wait_for(self, path):
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(path.exists())

    def assert_contender_refused(self):
        result = subprocess.run(['python3', '-I', str(ROOT / 'scripts/vault-lock.py'), '--', 'true'],
                                cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn('another vault operation is running', result.stderr)

    def test_setup_and_backup_lock_before_resolving_the_vault(self):
        self.executable('getent', 'echo ' + shlex.quote(f't:x:1000:1000::{self.home}:/bin/sh'))
        self.executable('ykman', 'exit 99')  # hardware is never visible to this test
        helper = self.repo / 'scripts/vault-path.sh'
        original = helper.read_text()
        for name in ('setup-yubikeys.sh', 'backup.sh'):
            with self.subTest(script=name):
                shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
                marker, release = self.repo / 'resolving', self.repo / 'release'
                helper.write_text(original + '\nvault_path() { touch resolving; '
                                  'while [ ! -e release ]; do sleep 0.02; done; '
                                  'printf "%s\\n" ' + shlex.quote(self.VAULT) + '; }\n')
                proc = subprocess.Popen(['bash', 'scripts/' + name, '--dry-run'] if name == 'backup.sh' else
                                        ['bash', 'scripts/' + name], cwd=self.repo, env=self.env,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.wait_for(marker)
                    self.assert_contender_refused()
                finally:
                    release.touch()
                    proc.communicate(timeout=30)
                    marker.unlink(missing_ok=True)
                    release.unlink()
        helper.write_text(original)

    def test_setup_holds_lock_through_programming_and_helper_installation(self):
        shutil.copy(ROOT / 'scripts/setup-yubikeys.sh', self.repo / 'scripts/setup-yubikeys.sh')
        self.vault.write_text('vault_placeholder: encrypt-me\n')
        self.executable('getconf', 'echo ' + shlex.quote(str(self.home)))
        self.executable('ykman', '''case "$*" in
'list --serials') n=$(cat serial-count 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > serial-count; echo "$n" ;;
'otp info') echo 'Slot 2: empty' ;;
'otp chalresp --touch 2') touch programming; while [ ! -e release-program ]; do sleep 0.02; done; cat >/dev/null ;;
'otp calculate '*) echo fixture-output ;;
*) exit 99 ;;
esac''')
        writer = self.repo / 'scripts/write-vault-pass.sh'
        writer.write_text('#!/bin/sh\ntouch installing\nwhile [ ! -e release-install ]; do sleep 0.02; done\n'
                          'printf "#!/bin/sh\\necho fixture-output\\n" > scripts/vault-pass.sh\n'
                          'chmod 700 scripts/vault-pass.sh\n')
        writer.chmod(0o700)
        master, slave = pty.openpty()
        proc = subprocess.Popen(['bash', 'scripts/setup-yubikeys.sh'], cwd=self.repo, env=self.env, stdin=slave,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        os.close(slave)
        try:
            os.write(master, b'\n\nn\n')  # two fake keys, then finish
            self.wait_for(self.repo / 'programming')
            self.assert_contender_refused()
            (self.repo / 'release-program').touch()
            self.wait_for(self.repo / 'installing')
            self.assert_contender_refused()
        finally:
            (self.repo / 'release-program').touch()
            (self.repo / 'release-install').touch()
            try:
                out, err = proc.communicate(timeout=30)
            finally:
                os.close(master)
        self.assertEqual(proc.returncode, 0, out + err)

    def test_backup_holds_lock_through_the_vault_copy(self):
        for name in ('backup.sh', 'verify-vault-stub.py'):
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        self.executable('getent', 'echo ' + shlex.quote(f't:x:1000:1000::{self.home}:/bin/sh'))
        self.executable('cp', 'case "$*" in *vault.yml*) touch copying; '
                        'while [ ! -e release ]; do sleep 0.02; done;; esac\nexec ' +
                        shlex.quote(shutil.which('cp')) + ' "$@"')
        proc = subprocess.Popen(['bash', 'scripts/backup.sh'], cwd=self.repo, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.wait_for(self.repo / 'copying')
            # A real pull must fail before inspecting or changing the vault or its backup.
            contender = subprocess.run(['bash', str(ROOT / 'scripts/pull.sh')], cwd=self.repo, env=self.env,
                                       capture_output=True, text=True, timeout=10)
            self.assertEqual(contender.returncode, 75, contender.stderr)
        finally:
            (self.repo / 'release').touch()
            out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, out + err)
        copied = list(self.home.glob('laptop-setup-backup-*/checkout/' + self.VAULT))
        self.assertEqual(len(copied), 1)
        self.assertEqual(copied[0].read_bytes(), self.vault.read_bytes())

    def test_backup_private_files_under_a_symlinked_home_ancestor(self):
        for name in ('backup.sh', 'verify-vault-stub.py'):
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        alias = self.home / 'ancestor'
        alias.symlink_to(self.home, target_is_directory=True)
        logical_home = alias
        self.env['HOME'] = str(logical_home)
        self.executable('getent', 'echo ' + shlex.quote(f't:x:1000:1000::{logical_home}:/bin/sh'))
        files = {'config.yml': 'dotfiles_github_user: fixture\n',
                 'scripts/vault-pass.sh': '#!/bin/sh\nexit 99\n',
                 'CLAUDE.local.md': 'fixture local notes\n'}
        for name, content in files.items():
            (self.repo / name).write_text(content)
        # A link below HOME remains excluded even though HOME's ancestor is accepted.
        external = self.home / 'external'
        external.mkdir()
        (external / 'auth.json').write_text('fixture external credential\n')
        (self.home / '.codex').symlink_to(external, target_is_directory=True)
        for checkout in (self.repo, logical_home / 'checkout'):
            with self.subTest(checkout=checkout):
                result = subprocess.run(['bash', str(checkout / 'scripts/backup.sh')], cwd=checkout,
                                        env=self.env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                backups = list(self.home.glob('laptop-setup-backup-*'))
                self.assertEqual(len(backups), 1)
                backup = backups[0]
                for name, content in files.items():
                    self.assertEqual((backup / 'checkout' / name).read_text(), content)
                self.assertEqual((backup / 'checkout' / self.VAULT).read_bytes(), self.vault.read_bytes())
                self.assertFalse((backup / '.codex/auth.json').exists())
                self.assertIn('symlinked', result.stderr)
                shutil.rmtree(backup)

    def test_backup_warns_when_checkout_is_outside_home(self):
        for name in ('backup.sh', 'verify-vault-stub.py'):
            shutil.copy(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        home = self.home / 'separate-home'
        home.mkdir()
        self.executable('getent', 'echo ' + shlex.quote(f't:x:1000:1000::{home}:/bin/sh'))
        result = subprocess.run(['bash', str(self.repo / 'scripts/backup.sh'), '--dry-run'],
                                env=dict(self.env, HOME=str(home)), capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('WARNING: checkout is outside HOME', result.stderr)
        self.assertIn('private files are NOT backed up', result.stderr)
        for name in ('config.yml', 'vault-pass.sh', self.VAULT, 'CLAUDE.local.md'):
            self.assertIn(name, result.stderr)

    def test_make_holds_lock_during_the_shared_local_decision(self):
        shutil.copy(ROOT / 'Makefile', self.repo / 'Makefile')
        shared = self.repo / 'scripts/vault-shared.sh'
        shared.write_text('#!/bin/sh\ntouch probing\nwhile [ ! -e release ]; do sleep 0.02; done\nexit 3\n')
        shared.chmod(0o700)
        dispatch = self.repo / 'scripts/verify-ansible-args.sh'
        dispatch.write_text('#!/bin/sh\nexit 0\n')
        dispatch.chmod(0o700)
        for target in ('vault-edit', 'vault-view'):
            with self.subTest(target=target):
                proc = subprocess.Popen(['make', target], cwd=self.repo, env=self.env,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.wait_for(self.repo / 'probing')
                    self.assert_contender_refused()
                finally:
                    (self.repo / 'release').touch()
                    out, err = proc.communicate(timeout=30)
                    (self.repo / 'probing').unlink(missing_ok=True)
                    (self.repo / 'release').unlink()
                self.assertEqual(proc.returncode, 0, out + err)

    def shared_install(self, env=None):
        source = (ROOT / 'scripts/vault-shared.sh').read_text()
        begin = source.index('install_local() {')
        end = source.index('\n}\n', begin) + 3
        shared = self.home / 'shared'
        shared.mkdir(exist_ok=True)
        (shared / 'vault.yml').write_bytes(b'$ANSIBLE_VAULT;1.1;AES256\n6677\n')
        prefix = ('set -euo pipefail\n. scripts/vault-path.sh\n'
                  'VAULT=$1 S=$2 PASS_SH=scripts/vault-pass.sh\n'
                  'die() { echo "$*" >&2; exit 1; }\n'
                  'ok() { echo "$*"; }\nactive() { return 1; }\n')
        return subprocess.run(['bash', '-c', prefix + source[begin:end] + '\ninstall_local',
                               'fixture', self.VAULT, str(shared)], cwd=self.repo, env=env or self.env,
                              capture_output=True, text=True, timeout=10)

    def test_shared_install_does_not_follow_predictable_temp_symlink(self):
        outside = self.home / 'outside'
        outside.write_text('leave alone\n')
        self.vault.with_name('vault.yml.shared.tmp').symlink_to(outside)
        result = self.shared_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outside.read_text(), 'leave alone\n')
        self.assertFalse(self.vault.is_symlink())
        self.assertEqual(self.vault.stat().st_mode & 0o777, 0o600)

    def test_shared_install_never_reports_updated_when_final_chmod_fails(self):
        self.executable('chmod', 'case "$*" in *vault.yml) exit 73;; esac\nexec ' +
                        shlex.quote(shutil.which('chmod')) + ' "$@"')
        result = self.shared_install()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('updated', result.stdout)

    def test_shared_install_deletes_no_sibling_of_the_vault(self):
        keep = [self.vault.with_name(f'vault.yml.shared.{name}') for name in ('backup', 'tmp.ABC123xyz456')]
        for path in keep:
            path.write_text('unrelated\n')
        result = self.shared_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path.exists() for path in keep], [True, True])

    def test_shared_install_checks_each_copy_chmod_and_rename_failure(self):
        before = self.vault.read_bytes()
        for operation, commands in (('copy', ('cp', 'cat')), ('chmod', ('chmod',)), ('rename', ('mv',))):
            with self.subTest(operation=operation):
                for name in commands:
                    pattern = '*vault.yml*' if operation == 'copy' else '*.shared.*'
                    self.executable(name, 'case "$*" in ' + pattern + ') exit 73;; esac\nexec ' +
                                    shlex.quote(shutil.which(name)) + ' "$@"')
                result = self.shared_install()
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn('updated', result.stdout)
                self.assertEqual(self.vault.read_bytes(), before)
                for name in commands:
                    (self.bin / name).unlink()

    def test_shared_install_refuses_before_writing_when_skip_worktree_fails(self):
        source = (ROOT / 'scripts/vault-shared.sh').read_text()
        begin = source.index('install_local() {')
        end = source.index('\n}\n', begin) + 3
        helper = self.repo / 'scripts/vault-pass.sh'
        helper.write_text('previous fixture helper\n')
        before = self.vault.read_bytes()
        self.executable('git', 'exit 1')
        prefix = ('set -euo pipefail\n. scripts/vault-path.sh\nVAULT=$1\nPASS_SH=$2\n'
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


class VaultSuiteLayouts(unittest.TestCase):
    def test_suites_run_twice_cover_both_layouts(self):
        """A suite's base and Secrets classes once named the same path, so the old layout went untested."""
        found = []
        for suite in sorted(HELPER.parent.glob('test-*.py')):
            paths = [line.split("'")[1] for line in suite.read_text().splitlines() if line.startswith("    VAULT = '")]
            if paths:
                found.append(suite.name)
                self.assertEqual(paths, [OLD, NEW], suite.name)
        self.assertGreaterEqual(len(found), 8, found)


class VaultPathCallersSecrets(VaultPathCallers):
    VAULT = NEW


if __name__ == '__main__':
    unittest.main()
