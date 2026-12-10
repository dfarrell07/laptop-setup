#!/usr/bin/env python3
"""Tests for the acli wrapper that finds the session bus and reports a locked login keyring."""

import os
import pty
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / 'roles/dotfiles/files/acli-session-guard'


# GetAll replies, as busctl prints them: a Get as a new connection's first message can abort gnome-keyring 50.
UNLOCKED = "echo 'a{sv} 1 \"Locked\" b false'"
LOCKED = "echo 'a{sv} 1 \"Locked\" b true'"


@unittest.skipUnless(sys.platform == 'linux', 'the wrapper is installed on Linux only')
class AcliSessionGuard(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        real = self.home / 'real-acli'
        self.script(real, 'echo "real acli: bus=${DBUS_SESSION_BUS_ADDRESS:-none}"; for a in "$@"; do echo "[$a]"; done')
        text = GUARD.read_text()
        choose = '\nreal=/usr/bin/acli\n[ ! -x /usr/local/bin/acli ] || real=/usr/local/bin/acli\n'
        self.assertIn(choose, text)
        self.guard = self.home / 'acli'
        self.guard.write_text(text.replace(choose, f'\nreal={real}\n'))
        self.runtime = self.home / 'run'
        self.runtime.mkdir()
        self.busctl(UNLOCKED)

    def script(self, path, body):
        path.write_text(f'#!/bin/sh\n{body}\n')
        path.chmod(0o755)

    def busctl(self, body):
        self.script(self.home / 'busctl', body)

    def run_acli(self, *args, env=None, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE):
        base = {'HOME': str(self.home), 'PATH': f'{self.home}:/usr/bin:/bin', 'XDG_RUNTIME_DIR': str(self.runtime)}
        return subprocess.run(['sh', str(self.guard), *args], env={**base, **(env or {})}, text=True,
                              stdin=stdin, stdout=subprocess.PIPE, stderr=stderr, timeout=30)

    def make_bus_socket(self):
        import socket
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(str(self.runtime / 'bus'))

    def test_missing_bus_address_is_filled_in_from_the_runtime_dir(self):
        self.make_bus_socket()
        result = self.run_acli('jira', 'workitem', 'view', 'X-1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'bus=unix:path={self.runtime}/bus', result.stdout)
        self.assertIn('[X-1]', result.stdout)

    def test_existing_bus_address_is_kept(self):
        self.make_bus_socket()
        result = self.run_acli('jira', 'auth', 'status', env={'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/elsewhere'})
        self.assertIn('bus=unix:path=/elsewhere', result.stdout)

    def test_no_bus_socket_leaves_the_address_unset_and_passes_through(self):
        result = self.run_acli('jira', 'auth', 'status')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('bus=none', result.stdout)

    def test_locked_keyring_fails_with_the_reason(self):
        self.busctl(LOCKED)
        for args in (('jira', 'workitem', 'view', 'X-1'), ('jira', 'auth', 'status'), ('jira', 'workitem', 'comment', 'list')):
            result = self.run_acli(*args)
            self.assertEqual(result.returncode, 1, args)
            self.assertEqual(result.stdout, '', args)
            self.assertIn('login keyring is locked', result.stderr)
            self.assertIn('not an expired token', result.stderr)

    def test_locked_keyring_at_a_terminal_reaches_the_real_acli(self):
        self.busctl(LOCKED)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        result = self.run_acli('jira', 'auth', 'status', stdin=slave)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith('real acli:'), result.stdout)

    def test_locked_keyring_under_an_agent_pty_fails_instead_of_hanging(self):
        self.busctl(LOCKED)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        for var in ('CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID'):
            result = self.run_acli('jira', 'auth', 'status', stdin=slave, env={var: '1'})
            self.assertEqual(result.returncode, 1, var)
            self.assertIn('login keyring is locked', result.stderr)

    def test_login_and_help_words_inside_a_flag_value_do_not_skip_the_check(self):
        self.busctl(LOCKED)
        for args in (('jira', 'workitem', 'comment', 'create', '--body', 'run auth login then -h'),
                     ('jira', 'workitem', 'create', '--summary', 'auth login')):
            result = self.run_acli(*args)
            self.assertEqual(result.returncode, 1, args)
            self.assertIn('login keyring is locked', result.stderr)

    def test_unlocked_or_unknown_keyring_passes_arguments_through(self):
        for body in (UNLOCKED, 'exit 1', 'echo garbage'):
            self.busctl(body)
            result = self.run_acli('jira', 'workitem', 'create', '--summary', 'two words')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('[two words]', result.stdout)
            self.assertEqual(result.stderr, '')

    def test_lock_query_reads_only_the_lock_flag(self):
        self.busctl('echo "$@" >"$HOME/query"; ' + UNLOCKED)
        self.run_acli('jira', 'workitem', 'view', 'X-1')
        query = (self.home / 'query').read_text()
        self.assertTrue(query.startswith('--user call '), query)
        self.assertIn(' GetAll ', query)

    def test_token_free_commands_and_login_pass_while_locked(self):
        self.busctl(LOCKED)
        for args in ((), ('--version',), ('help',), ('jira', '--help'), ('jira', 'auth', 'login', '--web'),
                     ('jira', 'auth', 'logout'), ('jira', 'workitem', 'view', '--help')):
            result = self.run_acli(*args)
            self.assertEqual(result.returncode, 0, (args, result.stderr))
            self.assertTrue(result.stdout.startswith('real acli:'), (args, result.stdout))


if __name__ == '__main__':
    unittest.main()
