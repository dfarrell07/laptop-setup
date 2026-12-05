#!/usr/bin/env python3
"""Kernel vault lock lifetime and inheritance, in disposable checkouts only."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

LOCK = Path(__file__).with_name('vault-lock.py')


class VaultLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        self.env.pop('VAULT_LOCK_FD', None)
        subprocess.run(['git', 'init', '-q', str(self.root)], env=self.env, check=True)
        self.lock = self.root / '.git/vault-write.lock'

    def command(self, *args):
        return [sys.executable, '-I', str(LOCK), '--', *args]

    def run_lock(self, *args, **kwargs):
        return subprocess.run(self.command(*args), cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=10, **kwargs)

    def wait_for(self, path):
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(path.exists(), str(path))

    def holder(self):
        ready, release = self.root / 'ready', self.root / 'release'
        code = ('import os,time; from pathlib import Path; '
                f'Path({str(ready)!r}).write_text(str(os.getpid())); '
                f'\nwhile not Path({str(release)!r}).exists(): time.sleep(0.02)')
        proc = subprocess.Popen(self.command(sys.executable, '-I', '-c', code), cwd=self.root, env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def cleanup():
            release.touch()
            proc.wait(timeout=10)
        self.addCleanup(cleanup)
        self.wait_for(ready)
        return proc, ready, release

    def test_two_concurrent_acquirers_refuse_immediately(self):
        self.holder()
        result = self.run_lock('true')
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn('another vault operation is running', result.stderr)

    def test_help_limits_lifetime_to_the_ciphertext_installer_and_inheriting_children(self):
        result = subprocess.run([sys.executable, '-I', str(LOCK), '--help'],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        help_text = ' '.join(result.stdout.split())
        self.assertIn('ciphertext installer', help_text)
        self.assertIn('inheriting children', help_text)
        self.assertIn('editor alone does not keep the lock', help_text)

    def test_wrapper_death_keeps_child_lock_until_child_exits(self):
        wrapper, ready, release = self.holder()
        wrapper.kill()
        wrapper.wait(timeout=10)
        self.assertEqual(self.run_lock('true').returncode, 75)
        release.touch()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.run_lock('true')
            if result.returncode == 0:
                break
            time.sleep(0.02)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_failing_command_frees_lock_and_preserves_status(self):
        self.assertEqual(self.run_lock('sh', '-c', 'exit 42').returncode, 42)
        self.assertEqual(self.run_lock('true').returncode, 0)
        self.assertEqual(self.lock.stat().st_mode & 0o777, 0o600)

    def test_nested_helpers_reuse_the_verified_fd(self):
        result = self.run_lock(*self.command('true'))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_shell_private_descriptors_do_not_replace_the_checkout_lock(self):
        # Shared-vault reserves descriptor 9. Start with several inherited descriptors so
        # the checkout lock cannot depend on open() happening to choose descriptor 3.
        streams = [(self.root / ('fd-' + str(n))).open('w') for n in range(6)]
        try:
            result = self.run_lock('bash', '-c', 'exec 9>shared-lock; exec "$@"', 'fixture',
                                   *self.command('true'), pass_fds=tuple(s.fileno() for s in streams))
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            for stream in streams:
                stream.close()

    def test_forged_inherited_fd_does_not_bypass_lock(self):
        self.holder()
        other = self.root / 'unrelated'
        with other.open('w') as stream:
            self.env['VAULT_LOCK_FD'] = str(stream.fileno())
            result = self.run_lock('true', pass_fds=(stream.fileno(),))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('inherited', result.stderr)

    def test_closed_inherited_fd_is_refused(self):
        self.env['VAULT_LOCK_FD'] = '1000'
        self.assertNotEqual(self.run_lock('true').returncode, 0)

    def test_inherited_unlocked_descriptor_still_acquires_lock(self):
        self.holder()
        with self.lock.open('r+') as stream:
            self.env['VAULT_LOCK_FD'] = str(stream.fileno())
            self.assertEqual(self.run_lock('true', pass_fds=(stream.fileno(),)).returncode, 75)

    def test_symlinked_lock_is_refused(self):
        outside = self.root / 'outside'
        outside.write_text('untouched')
        self.lock.symlink_to(outside)
        result = self.run_lock('true')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(outside.read_text(), 'untouched')

    def test_signal_is_forwarded_and_child_status_returned(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                ready = self.root / ('signal-' + str(sig))
                code = ('import signal,time; from pathlib import Path; '
                        f'signal.signal({int(sig)}, lambda *args: exit(43)); '
                        f'Path({str(ready)!r}).touch(); time.sleep(30)')
                proc = subprocess.Popen(self.command(sys.executable, '-I', '-c', code), cwd=self.root,
                                        env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    self.wait_for(ready)
                    proc.send_signal(sig)
                    self.assertEqual(proc.wait(timeout=10), 43)
                    self.assertEqual(self.run_lock('true').returncode, 0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=10)


if __name__ == '__main__':
    unittest.main()
