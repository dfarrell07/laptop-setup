#!/usr/bin/env python3
"""scripts/machine-lock.py: one holder at a time per user, with a temporary HOME."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

LOCK = Path(__file__).with_name('machine-lock.py')


class MachineLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = dict(os.environ, HOME=str(self.home))
        self.env.pop('XDG_CACHE_HOME', None)
        self.dir = self.home / '.cache/laptop-setup/locks'

    def command(self, *args, name='gate'):
        return [sys.executable, '-I', str(LOCK), name, '--', *args]

    def run_lock(self, *args, **kwargs):
        return subprocess.run(self.command(*args, **kwargs), env=self.env, capture_output=True, text=True, timeout=10)

    def hold(self):
        """A holder that creates `ready` once it has the lock and exits when `release` appears."""
        ready, release = self.home / 'ready', self.home / 'release'
        code = ('import os,time; from pathlib import Path; Path(%r).write_text(str(os.getpid()))\n'
                'while not os.path.exists(%r): time.sleep(0.02)' % (str(ready), str(release)))
        proc = subprocess.Popen(self.command(sys.executable, '-c', code), env=self.env, cwd=self.home,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.communicate()))
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), 'holder never started')
        return proc, release

    def test_exit_code_passes_through(self):
        self.assertEqual(self.run_lock(sys.executable, '-c', 'raise SystemExit(7)').returncode, 7)
        self.assertEqual(self.run_lock(sys.executable, '-c', 'print("hi")').stdout, 'hi\n')

    def test_modes(self):
        self.run_lock('true')
        self.assertEqual(self.dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.dir / 'gate.lock').stat().st_mode & 0o777, 0o600)

    def test_second_holder_waits_and_names_the_first(self):
        first, release = self.hold()
        second = subprocess.Popen(self.command(sys.executable, '-c', 'print("ran")'), env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (second.poll() is None and second.kill(), second.communicate()))
        time.sleep(0.5)
        self.assertIsNone(second.poll(), 'second holder must wait')
        release.write_text('x')
        out, err = second.communicate(timeout=10)
        self.assertEqual(out, 'ran\n')
        self.assertEqual(second.returncode, 0)
        self.assertIn('gate: waiting for the gate in %s (pid %d, since ' % (self.home.resolve(), first.pid), err)
        self.assertEqual(first.wait(timeout=10), 0)

    def test_a_daemon_left_running_does_not_keep_the_lock(self):
        # The command starts a child that outlives it, with every inherited fd kept open (as a shell's background job would).
        pidfile = self.home / 'daemon.pid'
        daemon = ('import subprocess,sys; p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], '
                  'close_fds=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); '
                  'open(%r, "w").write(str(p.pid))' % str(pidfile))
        self.assertEqual(self.run_lock(sys.executable, '-c', daemon).returncode, 0)
        self.addCleanup(lambda: os.kill(int(pidfile.read_text()), signal.SIGKILL))
        started = time.monotonic()
        self.assertEqual(self.run_lock('true').returncode, 0)
        self.assertLess(time.monotonic() - started, 5)

    def test_a_terminated_holder_stops_its_command(self):
        first, release = self.hold()
        self.addCleanup(release.write_text, 'x')
        command = int((self.home / 'ready').read_text())
        first.terminate()
        self.assertEqual(first.wait(timeout=10), 128 + signal.SIGTERM)
        with self.assertRaises(ProcessLookupError):  # the command was stopped, not left running
            os.kill(command, 0)
        started = time.monotonic()
        self.assertEqual(self.run_lock('true').returncode, 0)
        self.assertLess(time.monotonic() - started, 5)

    def test_a_lock_path_that_is_a_directory_is_an_error_not_a_traceback(self):
        (self.dir / 'gate.lock').mkdir(parents=True)
        self.dir.chmod(0o700)
        result = self.run_lock('true')
        self.assertEqual(result.returncode, 2)
        self.assertNotIn('Traceback', result.stderr)

    def test_killed_holder_releases_the_lock(self):
        first, release = self.hold()
        self.addCleanup(release.write_text, 'x')  # SIGKILL leaves the command itself running: let it end
        os.kill(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        self.assertEqual(self.run_lock('true').returncode, 0)

    def test_symlinked_lock_path_is_refused(self):
        self.dir.mkdir(parents=True, mode=0o700)
        target = self.home / 'elsewhere'
        target.write_text('keep')
        (self.dir / 'gate.lock').symlink_to(target)
        result = self.run_lock(sys.executable, '-c', 'print("ran")')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('ran', result.stdout)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(target.read_text(), 'keep')

    def test_symlinked_lock_dir_is_refused(self):
        real = self.home / 'real'
        real.mkdir()
        (self.home / '.cache/laptop-setup').mkdir(parents=True)
        (self.home / '.cache/laptop-setup/locks').symlink_to(real)
        result = self.run_lock('true')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)

    def test_bad_usage(self):
        self.assertNotEqual(subprocess.run([sys.executable, '-I', str(LOCK), 'gate'], env=self.env,
                                           capture_output=True, timeout=10).returncode, 0)
        self.assertNotEqual(self.run_lock('true', name='../x').returncode, 0)


if __name__ == '__main__':
    unittest.main()
