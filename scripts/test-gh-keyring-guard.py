#!/usr/bin/env python3
"""Tests for the gh wrapper that reports a locked login keyring."""

import os
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / 'roles/dotfiles/files/gh-keyring-guard'
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook') or 'ansible-playbook')


# GetAll replies, as busctl prints them: a Get as a new connection's first message can abort gnome-keyring 50.
UNLOCKED = "echo 'a{sv} 1 \"Locked\" b false'"
LOCKED = "echo 'a{sv} 1 \"Locked\" b true'"


@unittest.skipUnless(sys.platform == 'linux', 'the wrapper is installed on Linux only')
class GhKeyringGuard(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        real = self.home / 'real-gh'
        self.script(real, 'echo "real gh:"; for a in "$@"; do echo "[$a]"; done')
        text = GUARD.read_text()
        choose = '\nreal=/usr/bin/gh\n[ ! -x /usr/local/bin/gh ] || real=/usr/local/bin/gh\n'
        self.assertIn(choose, text)
        self.guard = self.home / 'gh'
        self.guard.write_text(text.replace(choose, f'\nreal={real}\n'))
        self.busctl(LOCKED)

    def script(self, path, body):
        path.write_text(f'#!/bin/sh\n{body}\n')
        path.chmod(0o755)

    def busctl(self, body):
        self.script(self.home / 'busctl', body)

    def run_gh(self, *args, env=None, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE):
        base = {'HOME': str(self.home), 'PATH': f'{self.home}:/usr/bin:/bin'}
        return subprocess.run(['sh', str(self.guard), *args], env={**base, **(env or {})}, text=True,
                              stdin=stdin, stdout=subprocess.PIPE, stderr=stderr, timeout=30)

    def assert_passed(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith('real gh:'), result.stdout)

    def test_locked_keyring_fails_with_the_reason(self):
        for args in (('api', 'user'), ('auth', 'status'), ('auth', 'git-credential', 'get'), ('pr', 'create')):
            result = self.run_gh(*args)
            self.assertEqual(result.returncode, 1, args)
            self.assertEqual(result.stdout, '', args)
            self.assertIn('login keyring is locked', result.stderr)
            self.assertIn("do not run 'gh auth login'", result.stderr)

    def test_unlocked_or_unknown_keyring_passes_arguments_through(self):
        for body in (UNLOCKED, 'exit 1', 'echo garbage'):
            self.busctl(body)
            result = self.run_gh('pr', 'create', '--title', 'two words')
            self.assert_passed(result)
            self.assertIn('[two words]', result.stdout)
            self.assertEqual(result.stderr, '')

    def test_lock_query_reads_only_the_lock_flag(self):
        self.busctl('echo "$@" >"$HOME/query"; ' + UNLOCKED)
        self.assert_passed(self.run_gh('api', 'user'))
        query = (self.home / 'query').read_text()
        self.assertTrue(query.startswith('--user call '), query)
        self.assertIn(' GetAll ', query)

    def test_no_tracked_file_reads_a_single_dbus_property(self):
        # gnome-keyring 50 aborts when a new connection's first message is Properties.Get (docs/logins.md), and a
        # crash locks the login keyring until the owner types the password. Use Properties.GetAll and match the
        # reply. Comment lines, docs and vendored collections may name the forbidden forms.
        # Only files that talk to the Secret Service are scanned, over the whole text, so a split line, an argv list
        # (`'...Properties', 'Get'`) or extra spacing cannot slip past.
        forbidden = re.compile('get' + r'-property|Properties[\s.\'",\\]+Get(?![A-Za-z])')
        files = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, capture_output=True, text=True, check=True)
        found = []
        for name in files.stdout.split('\0'):
            if not name or name.startswith(('docs/', 'collections-dist/')) or name.endswith('.md'):
                continue
            path = ROOT / name
            if not path.is_file() or path.is_symlink():
                continue
            try:
                text = path.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            if 'freedesktop.secrets' not in text and 'freedesktop/secrets' not in text:
                continue
            text = '\n'.join('' if line.lstrip().startswith('#') else line for line in text.splitlines())
            for match in forbidden.finditer(text):
                found.append(f'{name}:{text.count(chr(10), 0, match.start()) + 1}: {match.group(0)!r}')
        self.assertEqual(found, [], 'use busctl call ... Properties GetAll (docs/logins.md, Locked keyring after a crash)')

    def test_token_free_commands_pass(self):
        for args in ((), ('--version',), ('help', 'pr'), ('auth', 'login', '--web'), ('auth', 'logout'),
                     ('pr', 'create', '--help'), ('config', 'get', 'editor'), ('alias', 'list'), ('extension', 'list')):
            self.assert_passed(self.run_gh(*args))
        # -h is --hostname here, not help
        self.assertEqual(self.run_gh('auth', 'status', '-h', 'github.com').returncode, 1)

    def test_login_collection_wins_over_the_default_one(self):
        self.busctl('case "$*" in *collection/login*) ' + UNLOCKED + ';; *) ' + LOCKED + ';; esac')
        self.assert_passed(self.run_gh('api', 'user'))
        self.busctl('case "$*" in *collection/login*) exit 1;; *) ' + LOCKED + ';; esac')
        self.assertEqual(self.run_gh('api', 'user').returncode, 1)

    def test_environment_token_passes(self):
        for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN'):
            self.assert_passed(self.run_gh('api', 'user', env={name: 'x'}))

    def test_token_in_gh_file_passes_without_printing_it(self):
        hosts = self.home / '.config/gh/hosts.yml'
        hosts.parent.mkdir(parents=True)
        hosts.write_text('github.com:\n    oauth_token: not-a-real-token\n')
        result = self.run_gh('api', 'user')
        self.assert_passed(result)
        self.assertNotIn('not-a-real-token', result.stdout + result.stderr)
        hosts.write_text('github.com:\n    user: someone\n')
        self.assertEqual(self.run_gh('api', 'user').returncode, 1)

    def test_terminal_user_gets_the_note_and_the_real_dialog(self):
        leader, follower = pty.openpty()
        self.addCleanup(os.close, leader)
        try:
            result = self.run_gh('auth', 'status', stderr=follower)
            note = os.read(leader, 4096).decode()
        finally:
            os.close(follower)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.startswith('real gh:'), result.stdout)
        self.assertIn('login keyring is locked', note)

    def test_terminal_user_with_hidden_errors_still_gets_the_dialog(self):
        leader, follower = pty.openpty()
        self.addCleanup(os.close, leader)
        try:
            self.assert_passed(self.run_gh('auth', 'status', stdin=follower, stderr=subprocess.DEVNULL))
        finally:
            os.close(follower)

    def test_the_role_guards_a_packaged_tool_and_leaves_the_owners_file_alone(self):
        tasks = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        tasks = [task for task in tasks if 'keyring guards' in task['name']]
        self.assertEqual(len(tasks), 2)
        packaged, local = self.home / 'packaged', self.home / '.local/bin'
        packaged.mkdir()
        local.mkdir(parents=True)
        variables = {'ansible_facts': {'system': 'Linux', 'user_dir': str(self.home)}, 'role_path': str(ROOT / 'roles/dotfiles')}
        play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': variables, 'tasks': tasks}]
        (self.home / 'files').symlink_to(ROOT / 'roles/dotfiles/files')
        (self.home / 'play.yml').write_text(yaml.safe_dump(play, width=1000).replace('/usr/bin/', f'{packaged}/'))

        def apply():
            done = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', 'play.yml'],
                                  cwd=self.home, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL,
                                  env=dict(os.environ, HOME=str(self.home), ANSIBLE_LOCAL_TEMP=str(self.home / 'tmp'), ANSIBLE_REMOTE_TEMP=str(self.home / 'tmp'),
                                           ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')))
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        guards = {'gh': GUARD, 'acli': GUARD.with_name('acli-session-guard')}
        apply()
        self.assertEqual(list(local.iterdir()), [], 'no packaged tool, no guard')
        for tool in guards:
            (packaged / tool).touch()
        (local / 'gh').write_text('# gh-keyring-guard, an older one\n')
        apply()
        for tool, guard in guards.items():
            self.assertEqual((local / tool).read_text(), guard.read_text())
            self.assertEqual((local / tool).stat().st_mode & 0o777, 0o755)
        (local / 'gh').write_text('the owner put this here\n')
        (local / 'acli').unlink()
        (local / 'acli').symlink_to(self.home / 'elsewhere')
        apply()
        self.assertEqual((local / 'gh').read_text(), 'the owner put this here\n')
        self.assertTrue((local / 'acli').is_symlink())


if __name__ == '__main__':
    unittest.main()
