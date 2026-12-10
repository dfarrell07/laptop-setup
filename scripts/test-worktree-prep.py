#!/usr/bin/env python3
"""Tests for scripts/worktree-prep.sh (make worktree-prep): gate setup for a second worktree, never the main checkout."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t',
           GIT_AUTHOR_EMAIL='t@example.com', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.com')
REAL = 'real-vault-password-do-not-touch\n'


def git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True).stdout


class WorktreePrepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.main = base / 'main'
        git(base, 'init', '-q', '-b', 'main', str(self.main))
        (self.main / 'scripts').mkdir()
        for name in ('worktree-prep.sh', 'vault-pass-ci.sh', 'vault-pass-ci.sh.sha256'):
            shutil.copy(ROOT / 'scripts' / name, self.main / 'scripts' / name)
        git(self.main, 'add', '.')
        git(self.main, 'commit', '-qm', 'one')
        self.work = base / 'work'
        git(self.main, 'worktree', 'add', '-q', '-b', 'topic', str(self.work))
        # A stub make records what the script asks for and what session bus it sees.
        self.bin = base / 'bin'
        self.bin.mkdir()
        self.calls = base / 'calls'
        stub = self.bin / 'make'
        stub.write_text('#!/bin/sh\necho "$* bus=$DBUS_SESSION_BUS_ADDRESS" >>"%s"\n' % self.calls)
        stub.chmod(0o755)
        self.env = dict(ENV, PATH=f'{self.bin}:{os.environ["PATH"]}', DBUS_SESSION_BUS_ADDRESS='unix:path=/run/real')

    def tearDown(self):
        self.tmp.cleanup()

    def prep(self, checkout):
        return subprocess.run(['bash', str(checkout / 'scripts/worktree-prep.sh')], cwd=checkout, env=self.env,
                              capture_output=True, text=True)

    def test_refuses_in_the_main_checkout_and_keeps_its_vault_password(self):
        (self.main / 'scripts/vault-pass.sh').write_text(REAL)
        result = self.prep(self.main)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('main checkout', result.stderr)
        self.assertEqual((self.main / 'scripts/vault-pass.sh').read_text(), REAL)
        self.assertFalse(self.calls.exists())

    def test_worktree_gets_the_dummy_password_and_the_make_steps_off_the_session_bus(self):
        result = self.prep(self.work)
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.work / 'scripts/vault-pass.sh'
        self.assertEqual(target.read_text(), (self.work / 'scripts/vault-pass-ci.sh').read_text())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual(self.calls.read_text(), 'npm collections bus=unix:path=/nonexistent\n')

    def test_an_existing_password_file_stays(self):
        (self.work / 'scripts/vault-pass.sh').write_text(REAL)
        result = self.prep(self.work)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.work / 'scripts/vault-pass.sh').read_text(), REAL)
        self.assertIn('not the CI dummy', result.stderr)

    def test_a_tampered_ci_script_stops_the_prep(self):
        with open(self.work / 'scripts/vault-pass-ci.sh', 'a') as handle:
            handle.write('echo tampered\n')
        result = self.prep(self.work)
        self.assertEqual(result.returncode, 1)
        self.assertIn('integrity', result.stderr)
        self.assertFalse(self.calls.exists())
        self.assertFalse((self.work / 'scripts/vault-pass.sh').exists())


if __name__ == '__main__':
    unittest.main()
