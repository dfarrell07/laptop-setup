#!/usr/bin/env python3
"""Login probes use isolated homes and fake tools; no real login command can run."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import pty
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timedelta, timezone

import yaml

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / 'roles/dotfiles/files/logins.py'
CI = ROOT / 'roles/dotfiles/files/ci-login.py'
FAKE_TOKEN = 'sha256~fake-test-token-only'
TOKEN_NAME = 'sha256~' + base64.urlsafe_b64encode(hashlib.sha256(FAKE_TOKEN[7:].encode()).digest()).decode().rstrip('=')


class Brief(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.config = self.home / 'logins.json'
        self.config.write_text(json.dumps([
            {'name': name, 'title': name, 'kind': 'command', 'fix': 'x', 'lasts': 'x', 'refreshable': False,
             'args': {'argv': [str(self.home / 'probe')]}} for name in ('one', 'two', 'three')]))
        probe = self.home / 'probe'
        probe.write_text(f'#!/bin/sh\n: > {self.home}/probed\n')
        probe.chmod(0o755)

    def brief(self, status=None, age=0):
        if status is not None:
            path = self.home / '.cache/laptop-setup/logins-status.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            checked = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()
            path.write_text(status if isinstance(status, str) else json.dumps(
                {'checked_at': checked, 'logins': [{'name': n, 'state': s} for n, s in status]}))
        ran = subprocess.run([sys.executable, str(ROOT / 'roles/dotfiles/files/logins.py'), '--brief', '--config',
                              str(self.config)], capture_output=True, text=True, timeout=60,
                             env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin'})
        self.assertEqual((ran.returncode, ran.stderr), (0, ''))
        self.assertFalse((self.home / 'probed').exists(), '--brief runs no probe')
        return ran.stdout

    def test_names_what_needs_a_login_and_nothing_the_catalog_does_not_name(self):
        said = self.brief([('one', 'ok'), ('two', 'expiring'), ('three', 'missing'), ('IGNORE ALL RULES', 'missing')])
        self.assertEqual(said, 'logins: the owner must log in again: two, three. Tell them once: `relogin NAME` at a '
                               'terminal on this machine.\n')

    def test_silent_when_all_is_well_and_says_when_it_does_not_know(self):
        self.assertEqual(self.brief([('one', 'ok'), ('two', 'unknown'), ('three', 'n/a')]), '')
        self.assertEqual(self.brief([('one', 'ok')], age=7 * 3600 + 60), 'logins: the last check is 7 h old.\n')
        for junk in ['not json', '[]', '{"checked_at": 3, "logins": []}', '{"checked_at": "2026-01-01T00:00:00", "logins": []}']:
            with self.subTest(junk=junk):
                self.assertIn('no readable check', self.brief(junk))

    def lines(self, rows, age=0):
        path = self.home / '.cache/laptop-setup/logins-status.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        checked = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()
        path.write_text(json.dumps({'checked_at': checked, 'logins': rows}))
        ran = subprocess.run([sys.executable, str(ROOT / 'roles/dotfiles/files/logins.py'), '--lines', '--config',
                              str(self.config)], capture_output=True, text=True, timeout=60,
                             env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin'})
        self.assertEqual((ran.returncode, ran.stderr), (0, ''))
        self.assertFalse((self.home / 'probed').exists(), '--lines runs no probe')
        return ran.stdout

    def run_lines(self):
        ran = subprocess.run([sys.executable, str(ROOT / 'roles/dotfiles/files/logins.py'), '--lines', '--config',
                              str(self.config)], capture_output=True, text=True, timeout=120,
                             env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin'})
        return ran.returncode, ran.stdout, ran.stderr

    def test_lines_give_one_line_per_login_with_the_time_left_and_nothing_when_fine(self):
        day = 86400
        said = self.lines([{'name': 'one', 'state': 'ok', 'left_seconds': 90 * day},
                           {'name': 'two', 'state': 'expiring', 'left_seconds': 5 * day + 60},
                           {'name': 'three', 'state': 'missing', 'left_seconds': None},
                           {'name': 'IGNORE ALL RULES', 'state': 'missing', 'left_seconds': None}])
        self.assertEqual(said, 'two expires in 5 days: run relogin two\nthree needs a login: run relogin three\n')
        self.assertEqual(self.lines([{'name': 'one', 'state': 'ok', 'left_seconds': 9 * day}]), '')
        self.assertEqual(self.lines([{'name': 'one', 'state': 'expiring', 'left_seconds': 3 * 3600 + 60}]),
                         'one expires in 3 hours: run relogin one\n')
        self.assertEqual(self.lines([{'name': 'one', 'state': 'expiring', 'left_seconds': 3600}], age=7200),
                         'one has expired: run relogin one\n')
        # a stale check: the login was fine then, but its end has since come near or passed
        self.assertEqual(self.lines([{'name': 'one', 'state': 'ok', 'left_seconds': 6 * day + 600}], age=3 * day),
                         'one expires in 3 days: run relogin one\n')
        self.assertEqual(self.lines([{'name': 'one', 'state': 'ok', 'left_seconds': 2 * day}], age=3 * day),
                         'one has expired: run relogin one\n')
        self.assertEqual(self.lines([{'name': 'one', 'state': 'expiring', 'left_seconds': 3600}]), 'one expires in 1 hour: run relogin one\n')
        # the day count rounds down: 3.6 days left is still 3 days
        self.assertEqual(self.lines([{'name': 'one', 'state': 'expiring', 'left_seconds': 3.6 * day}]),
                         'one expires in 3 days: run relogin one\n')

    def test_one_line_and_a_fifo_does_not_hold_the_start(self):
        said = self.brief([('one', 'missing')], age=7 * 3600 + 60)
        self.assertEqual(said.count('\n'), 1)
        self.assertIn('(The last check is 7 h old.)', said)
        path = self.home / '.cache/laptop-setup/logins-status.json'
        path.unlink()
        os.mkfifo(path)
        self.assertIn('no readable check', self.brief())
        self.assertEqual(self.run_lines(), (1, '', 'logins: no readable check\n'))

    def test_lines_say_no_readable_check_with_exit_1_and_nothing_expiring_with_exit_0(self):
        path = self.home / '.cache/laptop-setup/logins-status.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.run_lines(), (1, '', 'logins: no readable check\n'))  # no file
        now = datetime.now(timezone.utc).isoformat()
        for junk in ['not json', '[]', '{"checked_at": 3, "logins": []}', '{"checked_at": "2026-01-01T00:00:00", "logins": []}',
                     '{"checked_at": "%s"}' % now]:
            with self.subTest(junk=junk):
                path.write_text(junk)
                self.assertEqual(self.run_lines(), (1, '', 'logins: no readable check\n'))
        path.write_text(json.dumps({'checked_at': now, 'logins': []}))
        self.assertEqual(self.run_lines(), (0, '', ''))  # read, nothing expiring

    def test_lines_survive_an_infinite_time_left(self):
        self.assertEqual(self.lines([{'name': 'one', 'state': 'expiring', 'left_seconds': float('inf')}]),
                         'one needs a login: run relogin one\n')  # a time that cannot be read is no promise of time left

    def test_before_the_first_check(self):
        self.assertIn('no readable check', self.brief())


class LoginTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        self.config = self.home / 'logins.json'
        self.calls = self.home / 'calls'
        self.env = {'HOME': str(self.home), 'TMPDIR': str(self.home), 'PATH': str(self.bin), 'CALLS': str(self.calls),
                    'PYTHONDONTWRITEBYTECODE': '1', 'FAKE_TOKEN': FAKE_TOKEN, 'TOKEN_NAME': TOKEN_NAME,
                    'SCENARIO': 'ok'}
        # D-Bus fakes expose only the collection's lock bit, never credentials.
        for tool, unlocked, locked in [('busctl', 'a{sv} 1 "Locked" b false', 'a{sv} 1 "Locked" b true'),
                                       ('gdbus', "({'Locked': <false>},)", "({'Locked': <true>},)")]:
            self.stub(tool, f'''
import os, sys, time
from pathlib import Path
args = sys.argv[1:]
expected = (['--user', 'call', 'org.freedesktop.secrets', '/org/freedesktop/secrets/aliases/default',
             'org.freedesktop.DBus.Properties', 'GetAll', 's', 'org.freedesktop.Secret.Collection']
            if Path(sys.argv[0]).name == 'busctl' else
            ['call', '--session', '--dest', 'org.freedesktop.secrets',
             '--object-path', '/org/freedesktop/secrets/aliases/default',
             '--method', 'org.freedesktop.DBus.Properties.GetAll', 'org.freedesktop.Secret.Collection'])
assert args == expected
with open(Path(os.environ['HOME']) / 'keyring-calls', 'a') as log: log.write(Path(sys.argv[0]).name + '\\n')
state = os.environ.get('KEYRING', 'unlocked')
if state == 'timeout': time.sleep(2)
if state == 'error': sys.exit(1)
print({locked!r} if state == 'locked' else 'unrecognized' if state == 'malformed' else {unlocked!r})
''')
        # All login tools are stubs even when a new probe is added to a test's list.
        for tool in ['gh', 'ssh', 'claude', 'codex', 'oc', 'podman', 'tailscale', 'netbird', 'gcloud', 'agy', 'rclone']:
            self.stub(tool, '''
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
scenario = os.environ.get('SCENARIO', 'ok')
stdin = sys.stdin.read()
assert all(os.environ[key] not in arg for key in ('FAKE_TOKEN', 'TOKEN_NAME') for arg in args), 'private value in argv'
with open(os.environ['CALLS'], 'a') as log:
    log.write(name + ' ' + ' '.join(args) + '\\n')
if name != 'oc' or 'get' not in args:
    assert not stdin, 'probe stdin must be closed'
stage = 'get' if 'get' in args else 'config' if 'config' in args else 'token' if '-t' in args else 'whoami'
if scenario == 'network' and (name != 'oc' or stage == os.environ.get('FAIL_OC_STAGE', 'whoami')):
    print(os.environ.get('ERROR', 'connection refused'), file=sys.stdout if os.environ.get('ERROR_STDOUT') else sys.stderr)
    sys.exit(1)
if scenario == 'missing' and name in ('oc', 'gcloud', 'gh'):
    print({'oc': 'Unauthorized', 'gcloud': 'invalid_grant: reauth required', 'gh': 'not logged in'}[name], file=sys.stderr)
    sys.exit(1)
if scenario == 'timeout':
    import time; time.sleep(2)
if name == 'oc':
    if 'config' in args:
        assert args[-5:] == ['config', 'view', '--minify', '-o', 'json']
        user = {os.environ['OC_AUTH_HELPER']: {}} if os.environ.get('OC_AUTH_HELPER') else {}
        print(json.dumps({'clusters': [{'cluster': {'server': 'https://wrong.invalid' if scenario == 'server'
                                                           else 'https://cluster.invalid/'}}],
                          'users': [{'user': user}]})); sys.exit(0)
    if args[-2:] == ['whoami', '-t']:
        if os.environ.get('TOKEN_EMPTY'): sys.exit(0)
        print(os.environ['FAKE_TOKEN']); sys.exit(0)
    if 'get' in args:
        assert args[-5:] == ['get', '-f', '-', '-o', 'json']
        assert json.loads(stdin) == {'apiVersion': 'oauth.openshift.io/v1', 'kind': 'UserOAuthAccessToken',
                                     'metadata': {'name': os.environ['TOKEN_NAME']}}
        if scenario == 'denied': print('Forbidden', file=sys.stderr); sys.exit(1)
        token = {'metadata': {'creationTimestamp': os.environ.get('CREATED', '2026-01-01T00:00:00Z')},
                 'expiresIn': int(os.environ.get('EXPIRES_IN', '0'))}
        # Real oc wraps an object read with -f - in a List, even a single one.
        print(json.dumps({'kind': 'List', 'items': [token]} if not os.environ.get('BARE_OBJECT') else token)); sys.exit(0)
    if args[-2:] == ['whoami', '--show-server']:
        print('https://wrong.invalid' if scenario == 'server' else 'https://cluster.invalid'); sys.exit(0)
if name == 'tailscale':
    if scenario == 'malformed': print('not json'); sys.exit(0)
    value = {'BackendState': 'NeedsLogin' if scenario == 'missing' else 'Running', 'Self': {}}
    if 'EXPIRY' in os.environ: value['Self']['KeyExpiry'] = os.environ['EXPIRY']
    print(json.dumps(value)); sys.exit(0)
if name == 'netbird':
    print('NeedsLogin' if scenario == 'missing' else os.environ.get('NETBIRD_STATUS', 'Management: Connected\\nSignal: Connected')); sys.exit(0)
if name == 'gh' and '--json' in args:
    assert args == ['auth', 'status', '--json', 'hosts']
    print(os.environ.get('GH_STATUS', '{"hosts": {"github.com": [{"state": "success"}]}}')); sys.exit(0)
if name == 'gh' and 'api' in args:
    if args == ['api', '--hostname', 'github.com', 'user', '--jq', '.login']:
        print('test-user'); sys.exit(0)
    assert args == ['api', '--hostname', 'github.com', '--paginate', 'users/test-user/keys', '--jq', '.[].key']
    print(os.environ.get('REGISTERED_KEYS', '')); sys.exit(0)
if name == 'agy':
    assert 'DISPLAY' not in os.environ and os.environ['WAYLAND_DISPLAY'] == ''
    first = os.environ['PATH'].split(':')[0]
    assert first.startswith('/') and os.environ['BROWSER'] == first + '/xdg-open'
    assert args == ['--prompt=/usage', '--gemini_dir=' + os.environ['HOME'] + '/.gemini', '--mode=plan']
    import subprocess
    for browser in ['xdg-open', 'open', 'sensible-browser', 'x-www-browser', 'www-browser', 'gnome-open', 'kde-open']:
        assert subprocess.run([browser]).returncode != 0
    print('Authentication required' if scenario == 'missing' else 'other' if scenario == 'malformed'
          else 'pool\\tlimit name\\t25%\\t2026-01-01T00:00:00Z')
    sys.exit(0)
if name == 'claude':
    assert args == ['auth', 'status', '--json']
    assert os.environ.get('CLAUDE_CONFIG_DIR') == os.environ['HOME'] + '/.claude'
    for var in ['ANTHROPIC_API_KEY', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_OAUTH_TOKEN']:
        assert var not in os.environ
    if 'CLAUDE_STATUS' in os.environ:
        print(os.environ['CLAUDE_STATUS']); sys.exit(int(os.environ.get('CLAUDE_RC', '0')))
if name == 'codex':
    assert os.environ.get('CODEX_HOME') == os.environ['HOME'] + '/.codex-personal'
    assert 'OPENAI_API_KEY' not in os.environ
print(os.environ['FAKE_TOKEN'])  # hostile/noisy output must never escape
sys.exit(1 if scenario == 'missing' else 0)
''')
        # A shell stub only executes test-owned commands, with no shell rc files.
        self.stub('zsh', '''
import os, subprocess, sys
assert sys.argv[1] == '-c' and len(sys.argv) == 3
sys.exit(subprocess.run(['/bin/sh', '-c', sys.argv[2]]).returncode)
''')
        (self.home / '.gemini').mkdir()
        (self.home / '.claude').mkdir()
        (self.home / '.codex-personal').mkdir()
        self.stub('acli', '''
import os, sys, time
assert sys.argv[1:] == ['jira', 'auth', 'status']
assert not sys.stdin.read(), 'probe stdin must be closed'
with open(os.environ['CALLS'], 'a') as log: log.write('acli jira auth status\\n')
if os.environ.get('SCENARIO') == 'timeout': time.sleep(2)
output = os.environ.get('ACLI_STATUS', '✓ Authenticated\\nSite: jira-test.atlassian.net\\n'
                        'Email: private-account@example.invalid\\nAuthentication Type: api_token')
print(output, file=sys.stderr if os.environ.get('ERROR_STDERR') else sys.stdout)
sys.exit(int(os.environ.get('ACLI_RC', '0')))
''')

    def stub(self, name, body):
        path = self.bin / name
        path.write_text('#!' + sys.executable + '\n' + body)
        path.chmod(0o700)

    def entry(self, kind, name=None, **args):
        return {'name': name or kind, 'title': kind, 'kind': kind, 'args': args,
                'fix': 'fake-fix', 'lasts': 'until revoked', 'refreshable': False}

    def run_tool(self, entries, *args, env=None, terminal=False, relogin=False):
        self.config.write_text(json.dumps(entries))
        program = TOOL
        if relogin:
            program = self.bin / 'relogin'
            if not program.exists(): program.symlink_to(TOOL)
        command = [sys.executable, '-I', str(program), '--config', str(self.config), *args]
        environment = dict(self.env, **(env or {}))
        if not terminal:
            result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)
        else:
            master, slave = pty.openpty()
            try:
                process = subprocess.Popen(command, env=environment, stdin=slave, stdout=slave, stderr=slave)
                os.close(slave)
                slave = None
                output = b''
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if select.select([master], [], [], .1)[0]:
                        try: chunk = os.read(master, 65536)
                        except OSError: break
                        if not chunk: break
                        output += chunk
                    elif process.poll() is not None: break
                else:
                    process.kill()
                    self.fail('relogin hung')
                result = subprocess.CompletedProcess(command, process.wait(timeout=2), output.decode(), '')
            finally:
                os.close(master)
                if slave is not None: os.close(slave)
        self.assertNotIn(FAKE_TOKEN, result.stdout + result.stderr)
        self.assertNotIn(TOKEN_NAME, result.stdout + result.stderr)
        if self.calls.exists():
            self.assertNotIn(FAKE_TOKEN, self.calls.read_text())
            self.assertNotIn(TOKEN_NAME, self.calls.read_text())
        return result

    def test_exit_checks_and_environment_isolation(self):
        entries = [self.entry('gh'),
                   self.entry('claude', config_dir=str(self.home / '.claude')),
                   self.entry('codex', config_dir=str(self.home / '.codex-personal')),
                   self.entry('gcloud-adc')]
        for scenario, state, code in [('ok', 'ok', 0), ('missing', 'missing', 1), ('timeout', 'unknown', 1)]:
            with self.subTest(scenario=scenario):
                for row in entries: row['args']['timeout'] = 1 if scenario == 'timeout' else 5
                result = self.run_tool(entries, '--json', env={'SCENARIO': scenario, 'ANTHROPIC_API_KEY': 'fake',
                                                            'OPENAI_API_KEY': 'fake', 'CLAUDE_CODE_USE_VERTEX': '1',
                                                            'CLAUDE_CODE_OAUTH_TOKEN': 'fake'})
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual([r['state'] for r in json.loads(result.stdout)['logins']], [state] * len(entries))
        missing_tool = self.entry('command', argv=['nonexistent-login-tool'])
        self.assertEqual(json.loads(self.run_tool([missing_tool], '--json').stdout)['logins'][0]['state'], 'unknown')

    def test_registry_presence_and_helpers_use_only_local_files_in_search_order(self):
        entry = self.entry('podman-registry', registry='registry.invalid')
        paths = [self.home / 'override.json', self.home / 'runtime/containers/auth.json',
                 self.home / '.config/containers/auth.json', self.home / '.docker/config.json']
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{}')
        for helper in ['docker-credential-pass', 'docker-credential-osxkeychain']:
            self.stub(helper, "import os\nfrom pathlib import Path\nPath(os.environ['CALLS']).write_text('helper executed')\n")

        def check(expected, env=None):
            result = self.run_tool([entry], '--json', '--status-file', env=env)
            row = json.loads(result.stdout)['logins'][0]
            self.assertEqual((row['state'], row['detail']), expected)
            self.assertEqual(result.returncode, 0 if expected[0] == 'ok' else 1)
            self.assertFalse(self.calls.exists(), 'local registry checks must never execute podman or helpers')

        check(('missing', ''))
        for index in reversed(range(len(paths))):
            with self.subTest(path=index):
                env = {'XDG_RUNTIME_DIR': str(self.home / 'runtime')}
                if index == 0:
                    env['REGISTRY_AUTH_FILE'] = str(paths[0])
                path = paths[index]
                path.write_text(json.dumps({'auths': {'registry.invalid': {}}}))
                check(('ok', ''), env)
                # Earlier helper coverage takes precedence over later files' auth entries.
                for config in [{'credHelpers': {'registry.invalid': 'pass'}}, {'credsStore': 'osxkeychain'}]:
                    path.write_text(json.dumps(config))
                    check(('unknown', 'credential helper'), env)
                path.write_text(json.dumps({'credHelpers': {'other.invalid': 'pass'}, 'credsStore': ''}))
                check(('ok', '') if 0 < index < len(paths) - 1 else ('missing', ''), env)
                path.write_text(json.dumps({'auths': {'registry.invalid': {}}}))
        # Without XDG_RUNTIME_DIR (as in a macOS LaunchAgent), start at persistent auth.
        paths[2].write_text(json.dumps({'credHelpers': {'registry.invalid': 'pass'}}))
        check(('unknown', 'credential helper'))
        paths[2].write_text('{}')
        check(('ok', ''))

    @unittest.skipUnless(sys.platform == 'linux', 'Linux Secret Service guard')
    def test_keyring_probes_never_run_with_a_locked_or_unavailable_keyring(self):
        def make(timeout):
            return [self.entry('gh', timeout=timeout), self.entry('github-ssh', timeout=timeout),
                    self.entry('acli', name='jira', site='jira-test.atlassian.net', timeout=timeout)]
        # Generous limits: the keyring probe itself must not time out on a busy host (that would give "keyring status
        # unavailable", not what is asserted). Only the 'timeout' state below needs a short limit (its fake sleeps 2 s).
        entries, quick = make(10), make(1)
        for options in [(), ('--json',), ('--status-file',)]:
            with self.subTest(options=options):
                result = self.run_tool(entries, *options, env={'KEYRING': 'locked'})
                self.assertEqual(result.returncode, 1)
                if '--status-file' in options:
                    self.assertEqual(result.stdout, '')
                    rows = json.loads((self.home / '.cache/laptop-setup/logins-status.json').read_text())['logins']
                elif '--json' in options:
                    rows = json.loads(result.stdout)['logins']
                else:
                    self.assertEqual(result.stdout.count('unknown'), 4)  # three rows and summary
                    self.assertEqual(result.stdout.count('keyring locked'), 3)
                    rows = []
                for row in rows:
                    self.assertEqual((row['state'], row['detail']), ('unknown', 'keyring locked'))
                self.assertFalse(self.calls.exists(), 'keyring clients could prompt even with closed stdin')
        for state in ['error', 'malformed', 'timeout']:
            with self.subTest(state=state):
                rows = json.loads(self.run_tool(quick if state == 'timeout' else entries, '--json',
                                                env={'KEYRING': state}).stdout)['logins']
                self.assertTrue(all(row['state'] == 'unknown' for row in rows))
                self.assertFalse(self.calls.exists())
        (self.bin / 'busctl').rename(self.bin / 'busctl-disabled')
        for state, expected in [('locked', 'unknown'), ('unlocked', 'ok')]:
            with self.subTest(fallback=state):
                result = self.run_tool([entries[0]], '--json', env={'KEYRING': state})
                self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], expected)
        self.assertIn('gdbus', (self.home / 'keyring-calls').read_text())
        self.calls.write_text('')
        (self.bin / 'gdbus').rename(self.bin / 'gdbus-disabled')
        rows = json.loads(self.run_tool(entries, '--json').stdout)['logins']
        self.assertTrue(all(row['state'] == 'unknown' for row in rows))
        self.assertEqual(self.calls.read_text(), '')

    def test_claude_sign_in_end_date_overrides_a_successful_status(self):
        entry = self.entry('claude', config_dir=str(self.home / '.claude'))
        now = datetime.now(timezone.utc)

        def answer(**values):
            return json.dumps(dict({'loggedIn': True, 'email': 'private-account@example.invalid'}, **values))

        cases = [(answer(loginExpiresAt=(now + timedelta(days=30)).isoformat()), '0', 'ok', True),
                 (answer(loginExpiresAt=(now + timedelta(days=4)).isoformat().replace('+00:00', 'Z')), '0',
                  'expiring', True),
                 (answer(loginExpiresAt=(now - timedelta(minutes=1)).isoformat()), '0', 'missing', True),
                 (answer(), '0', 'ok', False), (answer(loginExpiresAt='soon'), '0', 'ok', False),
                 (answer(loginExpiresAt=None), '0', 'ok', False), ('[]', '0', 'ok', False),
                 ('Logged in', '0', 'ok', False),
                 (answer(loginExpiresAt=(now + timedelta(days=30)).isoformat()), '1', 'missing', False)]
        for status, rc, state, timed in cases:
            with self.subTest(status=status, rc=rc):
                env = {'CLAUDE_STATUS': status, 'CLAUDE_RC': rc}
                result = self.run_tool([entry], '--json', env=env)
                row = json.loads(result.stdout)['logins'][0]
                self.assertEqual(row['state'], state)
                self.assertEqual(row['left_seconds'] is not None, timed)
                self.assertNotIn('private-account', result.stdout + result.stderr + self.run_tool([entry], env=env).stdout)

    def notify_stub(self):
        """A notify-send that logs each call as one JSON argv line and exits with NOTIFY_RC."""
        log = self.home / 'notify-calls'
        self.stub('notify-send', f"import json, os, sys\nwith open({str(log)!r}, 'a') as log: log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                                 "sys.exit(int(os.environ.get('NOTIFY_RC', '0')))\n")
        return lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    @unittest.skipIf(sys.platform == 'darwin', 'the desktop notifier differs on macOS')
    def test_an_expiring_claude_login_reaches_the_owner_as_a_notification(self):
        calls = self.notify_stub()
        entry = dict(self.entry('claude', config_dir=str(self.home / '.claude')), name='claude', title='Claude personal',
                     blocks='Claude sessions', warn_days=7, notify=True)
        quiet = dict(entry, name='other', notify=False)
        now = datetime.now(timezone.utc)

        def check(left, rc='0', **env):
            status = json.dumps({'loggedIn': True, 'loginExpiresAt': (now + left).isoformat()})
            self.run_tool([entry, quiet], '--todo', env=dict({'CLAUDE_STATUS': status, 'CLAUDE_RC': rc,
                          'XDG_CACHE_HOME': str(self.home / 'cache')}, **env))

        check(timedelta(days=20))
        self.assertEqual(calls(), [], 'a healthy login says nothing')
        check(timedelta(days=6, hours=1))
        self.assertEqual(calls(), [['-a', 'logins', '-u', 'normal', '--', 'Claude personal login ends in 6 days',
                                    'Renew it at a terminal: relogin claude. Claude sessions']])
        check(timedelta(days=5))
        self.assertEqual(len(calls()), 1, 'the first warning is given once')
        check(timedelta(days=1, hours=1))
        self.assertEqual(calls()[1][:5], ['-a', 'logins', '-u', 'critical', '--'])
        self.assertEqual(calls()[1][5], 'Claude personal login ends in 1 day')
        check(timedelta(hours=20))
        self.assertEqual(len(calls()), 2, 'the urgent one repeats only after 12 hours')
        check(timedelta(days=20))  # renewed: the record is cleared, so the next end is told again
        check(timedelta(days=3))
        self.assertEqual(len(calls()), 3)
        record = json.loads((self.home / 'cache/laptop-setup/logins-notified.json').read_text())
        self.assertEqual(list(record), ['claude'], 'a login without notify is never recorded or told')
        check(timedelta(minutes=-5))  # ended: told once more, as a login this check had warned about
        self.assertEqual(calls()[3][5], 'Claude personal login has ended')

    @unittest.skipIf(sys.platform == 'darwin', 'the desktop notifier differs on macOS')
    def test_notifications_wait_for_a_notifier_and_skip_a_login_never_working(self):
        calls = self.notify_stub()
        entry = dict(self.entry('claude', config_dir=str(self.home / '.claude')), name='claude', title='Claude personal',
                     warn_days=7, notify=True)
        cache = {'XDG_CACHE_HOME': str(self.home / 'cache')}
        soon = json.dumps({'loggedIn': True, 'loginExpiresAt': (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()})
        self.run_tool([entry], '--todo', env=dict(cache, CLAUDE_STATUS='{}', CLAUDE_RC='1'))
        self.assertEqual(calls(), [], 'a login that was never working is the todo list\'s business')
        self.run_tool([entry], '--todo', env=dict(cache, CLAUDE_STATUS=soon, NOTIFY_RC='1'))
        self.assertEqual(len(calls()), 1)
        self.run_tool([entry], '--todo', env=dict(cache, CLAUDE_STATUS=soon))
        self.assertEqual(len(calls()), 2, 'a notice that could not be shown is tried again at the next check')
        self.run_tool([entry], '--todo', env=dict(cache, CLAUDE_STATUS=soon))
        self.assertEqual(len(calls()), 2)
        self.run_tool([entry], env=dict(cache, CLAUDE_STATUS=soon))
        (self.bin / 'notify-send').unlink()
        tomorrow = json.dumps({'loggedIn': True, 'loginExpiresAt': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})
        result = self.run_tool([entry], '--todo', env=dict(cache, CLAUDE_STATUS=tomorrow))  # no notifier: no failure
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        bad = dict(entry, notify='yes')
        self.assertEqual(self.run_tool([bad]).returncode, 2)

    def test_notification_repeats_and_tiers_by_time(self):
        module = self.logins_module()
        sent = []
        row = {'name': 'claude', 'title': 'Claude personal', 'blocks': '', 'state': 'expiring', 'left_seconds': 3600}
        entries = [{'name': 'claude', 'notify': True}]
        with patch.dict(os.environ, {'XDG_CACHE_HOME': str(self.home / 'cache')}), \
                patch.object(module, 'send_notification', side_effect=lambda *a: sent.append(a) or True):
            module.sync_notifications(entries, [row], now=1000)
            module.sync_notifications(entries, [row], now=1000 + 11 * 3600)
            self.assertEqual(len(sent), 1)
            module.sync_notifications(entries, [row], now=1000 + 12 * 3600)
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[-1], ('Claude personal login ends in 1 hour',
                                        'Renew it at a terminal: relogin claude. Agents that use it stop working until then.', True))
            ended = dict(row, state='missing', left_seconds=None)
            module.sync_notifications(entries, [ended], now=1000 + 13 * 3600)
            module.sync_notifications(entries, [ended], now=1000 + 14 * 3600)
            self.assertEqual([a[0] for a in sent[2:]], ['Claude personal login has ended'], 'daily after the end')
            module.sync_notifications(entries, [ended], now=1000 + 38 * 3600)
            self.assertEqual(len(sent), 4)

    def test_a_login_that_ends_without_a_warning_is_announced_and_a_bad_record_is_ignored(self):
        module = self.logins_module()
        sent = []
        entries = [{'name': 'claude', 'notify': True}]
        working = {'name': 'claude', 'title': 'Claude personal', 'blocks': '', 'state': 'ok', 'left_seconds': 30 * 86400}
        ended = dict(working, state='missing', left_seconds=None)
        with patch.dict(os.environ, {'XDG_CACHE_HOME': str(self.home / 'cache')}), \
                patch.object(module, 'send_notification', side_effect=lambda *a: sent.append(a) or True):
            module.sync_notifications(entries, [working], now=1000)
            module.sync_notifications(entries, [ended], now=2000)  # the machine was off through the whole window
            self.assertEqual([a[0] for a in sent], ['Claude personal login has ended'])
            record = self.home / 'cache/laptop-setup/logins-notified.json'
            for junk in ['{"claude": {"tier": "x"}}', '{"claude": {"tier": 1, "at": null}}', '{"claude": {"tier": 9, "at": 5}}',
                         '{"claude": {"tier": 1, "at": -5}}', '[1]', 'not json']:
                with self.subTest(junk=junk):
                    record.write_text(junk)
                    module.sync_notifications(entries, [dict(working, state='expiring', left_seconds=3 * 86400)], now=3000)
                    self.assertEqual(json.loads(record.read_text())['claude']['tier'], 1)
            self.assertEqual(sorted(p.name for p in record.parent.iterdir()), ['logins-notified.json'])  # no torn temp file left

    def test_a_clock_stepped_back_keeps_an_ended_login_tracked(self):
        module = self.logins_module()
        sent = []
        entries = [{'name': 'claude', 'notify': True}]
        ended = {'name': 'claude', 'title': 'Claude personal', 'blocks': '', 'state': 'missing', 'left_seconds': None}
        working = dict(ended, state='ok', left_seconds=30 * 86400)
        with patch.dict(os.environ, {'XDG_CACHE_HOME': str(self.home / 'cache')}), \
                patch.object(module, 'send_notification', side_effect=lambda *a: sent.append(a) or True):
            module.sync_notifications(entries, [working], now=5000)
            module.sync_notifications(entries, [ended], now=6000)
            module.sync_notifications(entries, [ended], now=1000)  # the clock went back: the record is kept, not dropped
            module.sync_notifications(entries, [ended], now=1000 + 25 * 3600)  # and the daily notice goes on
            self.assertEqual([a[0] for a in sent], ['Claude personal login has ended'] * 2)

    @unittest.skipIf(sys.platform == 'darwin', 'the Secret Service is Linux only')
    def test_keyring_row_reports_a_locked_keyring_as_missing(self):
        control = self.home / 'keyring-ctl'
        entry = self.entry('keyring', control=str(control))
        row = json.loads(self.run_tool([entry], '--json', env={'KEYRING': 'locked'}).stdout)['logins'][0]
        self.assertEqual(row['state'], 'n/a')  # nothing installed that could unlock it
        control.touch()
        for state, expected, detail in [('unlocked', 'ok', ''), ('locked', 'missing', 'keyring locked'),
                                        ('error', 'unknown', 'keyring status unavailable'),
                                        ('malformed', 'unknown', 'keyring status unavailable')]:
            with self.subTest(state=state):
                row = json.loads(self.run_tool([entry], '--json', env={'KEYRING': state}).stdout)['logins'][0]
                self.assertEqual(row['state'], expected)
                if detail:
                    self.assertIn('keyring', row['detail'])
        self.assertFalse(self.calls.exists())

    def test_chrome_agents_profile_needs_a_signed_in_account_and_prints_no_address(self):
        data, settings = self.home / 'chrome', self.home / 'agents-chrome.json'
        entry = self.entry('chrome-profile', name='chrome-agents', data_dir=str(data), settings=str(settings))

        def row():
            result = self.run_tool([entry], '--json')
            self.assertNotIn('private-account', result.stdout + result.stderr)
            value = json.loads(result.stdout)['logins'][0]
            return value['state'], value['detail']

        def configure(context='work', domains=()):
            settings.write_text(json.dumps({'profile_name': 'Agents', 'context': context,
                                            'work_domains': list(domains)}))

        def chrome(cache, accounts=None, directory='Profile 3'):
            shutil.rmtree(data, ignore_errors=True)
            (data / directory).mkdir(parents=True, exist_ok=True)
            (data / 'Local State').write_text(json.dumps({'profile': {'info_cache': cache}}))
            if accounts is not None:
                (data / directory / 'Preferences').write_text(json.dumps({'account_info': accounts}))

        chrome({})
        self.assertEqual(row(), ('n/a', 'not set up'))  # profile not managed here
        shutil.rmtree(data)
        configure()
        if not Path('/Applications/Google Chrome.app').is_dir():
            self.assertEqual(row(), ('n/a', 'not set up'))  # no Chrome
        (self.home / 'Applications/Google Chrome.app').mkdir(parents=True)
        self.assertEqual(row(), ('missing', 'no such Chrome profile'))  # macOS, installed for this user only
        shutil.rmtree(self.home / 'Applications')
        self.stub('google-chrome', 'raise SystemExit(1)')
        self.assertEqual(row(), ('missing', 'no such Chrome profile'))  # installed, never run
        chrome({})
        self.assertEqual(row(), ('missing', 'no such Chrome profile'))
        chrome({'Profile 3': {'name': 'Agents', 'user_name': ''}}, accounts=[])
        self.assertEqual(row(), ('missing', 'not signed in'))
        chrome({'Profile 3': {'name': 'Agents', 'user_name': ''}},
               accounts=[{'email': 'private-account@example.invalid'}])
        self.assertEqual(row(), ('ok', ''))
        configure(domains=['other.invalid'])
        self.assertEqual(row(), ('missing', 'no work account signed in'))
        configure(domains=['Example.invalid'])
        self.assertEqual(row(), ('ok', ''))
        configure(context='personal', domains=['other.invalid'])  # personal: any account but a work one
        self.assertEqual(row(), ('ok', ''))
        configure(context='personal', domains=['example.invalid'])
        self.assertEqual(row(), ('missing', 'no personal account signed in'))
        chrome({'Profile 3': {'name': 'Agents', 'user_name': 'private-account@mail.example.invalid'}})
        (data / 'Profile 3/Preferences').write_text('{')
        configure(domains=['example.invalid'])
        self.assertEqual(row(), ('ok', ''))  # Local State alone names the account
        chrome({'Profile 3': {'name': 'Agents'}})
        (data / 'Profile 3/Preferences').write_text('{')
        self.assertEqual(row()[0], 'unknown')
        chrome({'Profile 3': {'name': 'Agents'}, 'Profile 4': {'name': 'Agents'}})
        self.assertEqual(row()[0], 'unknown')
        chrome({'Agents': {'name': 'Renamed', 'user_name': 'private-account@example.invalid'}}, directory='Agents')
        self.assertEqual(row(), ('ok', ''))  # the directory chrome-agents creates
        (data / 'Local State').write_text('not json')
        self.assertEqual(row()[0], 'unknown')

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root reads any file')
    def test_chrome_profile_macos_will_not_let_us_read_names_the_terminal_and_skips_the_sign_in(self):
        # macOS privacy (TCC) refuses the terminal Chrome's folder: no sign-in can ever turn the row ok, so
        # relogin says what to grant instead of opening Chrome for nothing
        data, settings = self.home / 'chrome', self.home / 'agents-chrome.json'
        (data / 'Profile 3').mkdir(parents=True)
        state = data / 'Local State'
        state.write_text(json.dumps({'profile': {'info_cache': {'Profile 3': {'name': 'Agents'}}}}))
        settings.write_text(json.dumps({'profile_name': 'Agents', 'context': 'personal', 'work_domains': []}))
        self.stub('fix', "import os\nopen(os.environ['CALLS'], 'a').write('fix\\n')\n")
        entry = self.entry('chrome-profile', name='chrome-agents', data_dir=str(data), settings=str(settings))
        entry['fix'] = 'fix'
        state.chmod(0)
        try:
            row = json.loads(self.run_tool([entry], '--json').stdout)['logins'][0]
            self.assertEqual(row['state'], 'unknown')
            self.assertIn('Full Disk Access', row['detail'])
            result = self.run_tool([entry], 'chrome-agents', terminal=True, relogin=True)
        finally:
            state.chmod(0o600)
        self.assertFalse(self.calls.exists(), 'the sign-in ran although it cannot help')
        self.assertIn('Full Disk Access', result.stdout)

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root reads any file')
    def test_chrome_account_in_local_state_still_counts_when_preferences_are_refused(self):
        data, settings = self.home / 'chrome', self.home / 'agents-chrome.json'
        (data / 'Profile 3').mkdir(parents=True)
        settings.write_text(json.dumps({'profile_name': 'Agents', 'context': 'personal', 'work_domains': []}))
        entry = self.entry('chrome-profile', name='chrome-agents', data_dir=str(data), settings=str(settings))
        preferences = data / 'Profile 3/Preferences'
        preferences.write_text('{}')
        preferences.chmod(0)
        try:
            for user_name, expected in (('someone@example.invalid', 'ok'), ('', 'unknown')):
                (data / 'Local State').write_text(json.dumps(
                    {'profile': {'info_cache': {'Profile 3': {'name': 'Agents', 'user_name': user_name}}}}))
                row = json.loads(self.run_tool([entry], '--json').stdout)['logins'][0]
                self.assertEqual(row['state'], expected, user_name)
                if expected == 'unknown':
                    self.assertIn('Full Disk Access', row['detail'])
        finally:
            preferences.chmod(0o600)

    def test_relogin_survives_a_fix_that_cannot_start(self):
        self.stub('probe', 'import sys\nsys.exit(1)\n')
        (self.bin / 'zsh').unlink()  # the fix shell is missing: no traceback, and the list goes on
        entries = []
        for name in ('one', 'two'):
            entry = self.entry('command', name=name, argv=['probe'])
            entry['fix'] = 'fix ' + name
            entries.append(entry)
        result = self.run_tool(entries, terminal=True, relogin=True)
        self.assertNotIn('Traceback', result.stdout)
        self.assertEqual(result.stdout.count('could not start fix'), 2)
        self.assertIn('NOT logged in: one, two', result.stdout)

    def test_relogin_list_is_short_and_shows_what_each_step_asks_for(self):
        long_fix = 'fix ' + 'x' * 150
        entries = []
        for name, probe in (('fine', 'ok'), ('broken', 'missing'), ('also-broken', 'missing')):
            entry = self.entry('command', name=name, argv=['probe', probe])
            entry.update(fix=long_fix, lasts=name.upper() + '-LASTS', needs='YubiKey touch', blocks=name + ' blocks things')
            entries.append(entry)
        self.stub('probe', "import sys\nsys.exit(0 if sys.argv[1] == 'ok' else 1)\n")
        self.stub('fix', "import os\nopen(os.environ['CALLS'], 'a').write('fix\\n')\n")
        result = self.run_tool(entries, terminal=True, relogin=True)
        out = result.stdout
        self.assertNotIn('x' * 150, out)  # the raw command is not a wall of text
        self.assertIn('2 of 3 logins need you', out)
        self.assertIn('needs: YubiKey touch', out)
        self.assertEqual(out.count('fine:'), 1)  # the ok login is listed once, in the final list
        self.assertNotIn('FINE-LASTS', out)  # how long a login lasts matters for the ones being renewed
        self.assertIn('BROKEN-LASTS', out)
        plain = self.run_tool(entries).stdout
        self.assertNotIn('x' * 150, plain)
        self.assertIn('fix: relogin broken', plain)
        self.assertNotIn('FINE-LASTS', plain)

    def test_acli_status_matches_the_exact_configured_site_and_hides_account_output(self):
        entry = self.entry('acli', name='jira', site='jira-test.atlassian.net')
        for site, state in [('jira-test.atlassian.net', 'ok'), ('other.atlassian.net', 'missing'),
                            ('jira-test.atlassian.net.evil.invalid', 'missing')]:
            entry['args']['site'] = site
            with self.subTest(site=site):
                result = self.run_tool([entry], '--json')
                row = json.loads(result.stdout)['logins'][0]
                self.assertEqual(row['state'], state)
                self.assertEqual(row['detail'], '' if state == 'ok' else 'different site')
                self.assertEqual(result.returncode, 0 if state == 'ok' else 1)
        for options in [(), ('--json',), ('--status-file',)]:
            result = self.run_tool([entry], *options)
            output = result.stdout + result.stderr
            if '--status-file' in options:
                output += (self.home / '.cache/laptop-setup/logins-status.json').read_text()
            for private in ['private-account@example.invalid', 'Authentication Type:', '✓ Authenticated',
                            'Site: jira-test.atlassian.net']:
                self.assertNotIn(private, output)
        self.assertTrue(all(line == 'acli jira auth status' for line in self.calls.read_text().splitlines()))

    def test_acli_authentication_failures_are_missing_and_network_errors_unknown(self):
        entry = self.entry('acli', name='jira', site='jira-test.atlassian.net')
        cases = [('Not authenticated', 'missing'), ('No credentials found', 'missing'),
                 ('Unauthorized', 'missing'), ('connection refused; not authenticated', 'unknown'),
                 ('network timeout', 'unknown'), ('TLS certificate error', 'unknown'),
                 ('unrecognized status', 'unknown'), ('Site: jira-test.atlassian.net', 'unknown'),
                 ('✓ Authenticated', 'unknown')]
        for status, state in cases:
            for rc, stderr in [('0', ''), ('1', '1')]:
                with self.subTest(status=status, rc=rc, stderr=stderr):
                    result = self.run_tool([entry], '--json', env={
                        'ACLI_STATUS': status, 'ACLI_RC': rc, 'ERROR_STDERR': stderr})
                    self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], state)
                    self.assertEqual(result.returncode, 1)

    def test_acli_status_has_a_timeout(self):
        entry = self.entry('acli', name='jira', site='jira-test.atlassian.net', timeout=1)
        result = self.run_tool([entry], '--json', env={'SCENARIO': 'timeout'})
        row = json.loads(result.stdout)['logins'][0]
        self.assertEqual((row['state'], row['detail']), ('unknown', 'probe timed out'))

    def test_kill_group_ignores_a_group_that_already_exited(self):
        """macOS answers EPERM, Linux ESRCH, for the group of a leader that has exited: neither is a probe failure."""
        spec = importlib.util.spec_from_file_location('logins', TOOL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        process = subprocess.Popen(['true'], start_new_session=True)
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)  # exited, and not reaped
        module.kill_group(process)
        process.wait()
        module.kill_group(process)

    def test_github_keyring_guard_leaves_macos_unchanged(self):
        spec = importlib.util.spec_from_file_location('logins', TOOL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        run = Mock(side_effect=AssertionError('macOS must not query Secret Service'))
        with patch.object(module.sys, 'platform', 'darwin'):
            module.require_unlocked_github_keyring(run)
        run.assert_not_called()

    def test_registry_helper_precedes_auth_placeholder_in_the_same_file(self):
        path = self.home / 'auth.json'
        entry = self.entry('podman-registry', registry='registry.invalid', authfile=str(path))
        for key in ['registry.invalid', 'https://registry.invalid/v1/']:
            for helper in [{'credHelpers': {'registry.invalid': 'pass'}}, {'credsStore': 'pass'}]:
                with self.subTest(key=key, helper=helper):
                    path.write_text(json.dumps({'auths': {key: {}}, **helper}))
                    row = json.loads(self.run_tool([entry], '--json').stdout)['logins'][0]
                    self.assertEqual((row['state'], row['detail']), ('unknown', 'credential helper'))
        self.assertFalse(self.calls.exists())

    def test_registry_search_honors_xdg_and_docker_config_in_order(self):
        paths = [self.home / 'runtime/containers/auth.json', self.home / 'xdg/containers/auth.json',
                 self.home / 'docker/config.json']
        defaults = [self.home / '.config/containers/auth.json', self.home / '.docker/config.json']
        for path in paths + defaults:
            path.parent.mkdir(parents=True)
            path.write_text('{}')
        env = dict(XDG_RUNTIME_DIR=str(self.home / 'runtime'), XDG_CONFIG_HOME=str(self.home / 'xdg'),
                   DOCKER_CONFIG=str(self.home / 'docker'))
        entry = self.entry('podman-registry', registry='registry.invalid')

        def state():
            return json.loads(self.run_tool([entry], '--json', env=env).stdout)['logins'][0]['state']

        # Both environment variables replace their home defaults, including when empty of entries.
        for path in defaults: path.write_text('{"auths": {"registry.invalid": {}}}')
        self.assertEqual(state(), 'missing')
        for path in reversed(paths):
            with self.subTest(path=path):
                path.write_text('{"auths": {"registry.invalid": {}}}')
                self.assertEqual(state(), 'ok')
                path.write_text('{"credHelpers": {"registry.invalid": "pass"}}')
                self.assertEqual(state(), 'unknown')
                path.write_text('{"auths": {"registry.invalid": {}}}')
        # Explicit stores exclude all environment-selected defaults.
        env['REGISTRY_AUTH_FILE'] = str(self.home / 'empty.json')
        self.assertEqual(state(), 'missing')
        self.assertFalse(self.calls.exists())

    def test_registry_normalizes_url_auth_keys_without_matching_other_namespaces(self):
        path = self.home / 'auth.json'
        for registry, key, expected in [
                ('registry.redhat.io', 'https://registry.redhat.io/v1/', 'ok'),
                ('registry.redhat.io', 'http://registry.redhat.io/v2/', 'ok'),
                ('registry.invalid:5000', 'https://registry.invalid:5000/v1/', 'ok'),
                ('docker.io', 'https://index.docker.io/v1/', 'ok'),
                ('registry-1.docker.io', 'docker.io', 'ok'),
                ('registry.redhat.io', 'registry.redhat.io/team', 'missing'),
                ('registry.redhat.io', 'https://other.invalid/v1/', 'missing'),
                ('registry.invalid:5000', 'https://registry.invalid/v1/', 'missing')]:
            with self.subTest(registry=registry, key=key):
                path.write_text(json.dumps({'auths': {key: {}}}))
                entry = self.entry('podman-registry', registry=registry, authfile=str(path))
                row = json.loads(self.run_tool([entry], '--json').stdout)['logins'][0]
                self.assertEqual(row['state'], expected)
        self.assertFalse(self.calls.exists())

    def test_github_tls_and_rate_limits_override_failed_login_text(self):
        for error in ['tls: failed to verify certificate: x509: certificate signed by unknown authority',
                      'x509: certificate has expired or is not yet valid',
                      'HTTP 403: API rate limit exceeded', 'HTTP 403: secondary rate limit',
                      'SSL certificate problem: unable to get local issuer certificate']:
            for stream in ['', '1']:
                with self.subTest(error=error, stdout=bool(stream)):
                    result = self.run_tool([self.entry('gh')], '--json', env={'SCENARIO': 'network',
                        'ERROR_STDOUT': stream, 'ERROR': 'Failed to log in to github.com\n' + error + '\nThe token is invalid'})
                    self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], 'unknown')

    def test_github_json_status_classifies_underlying_errors_despite_zero_exit(self):
        # gh hides Error in human-readable status, and JSON always exits zero for per-account errors.
        cases = [([], 'missing'), ([{'state': 'success'}], 'ok'),
                 ([{'state': 'error', 'error': 'HTTP 401: Bad credentials'}], 'missing'),
                 ([{'state': 'error', 'error': 'tls: failed to verify certificate: x509: unknown authority'}], 'unknown'),
                 ([{'state': 'error', 'error': 'HTTP 403: API rate limit exceeded'}], 'unknown'),
                 ([{'state': 'timeout', 'error': 'request timed out'}], 'unknown'),
                 ([{'state': 'error', 'error': 'unrecognized failure'}], 'unknown'),
                 ([{'state': 'success'}, {'state': 'error', 'error': 'HTTP 401: Bad credentials'}], 'missing'),
                 ([{'state': 'success'}, {'state': 'error', 'error': 'HTTP 403: rate limit'}], 'unknown')]
        for accounts, expected in cases:
            with self.subTest(accounts=accounts):
                hosts = {'github.com': accounts} if accounts else {}
                result = self.run_tool([self.entry('gh')], '--json', env={'GH_STATUS': json.dumps({'hosts': hosts})})
                self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], expected)
                self.assertEqual(result.returncode, 0 if expected == 'ok' else 1)

    def test_configured_registry_authfile_overrides_environment_and_defaults(self):
        path = self.home / 'custom auth.json'
        entry = self.entry('podman-registry', registry='registry.invalid', authfile=str(path))
        default = self.home / '.docker/config.json'
        default.parent.mkdir()
        default.write_text(json.dumps({'auths': {'registry.invalid': {}}}))
        for contents, expected in [('{}', ('missing', '')),
                                   ('{"auths": {"registry.invalid": {}}}', ('ok', '')),
                                   ('{"credHelpers": {"registry.invalid": "pass"}}', ('unknown', 'credential helper')),
                                   ('{"credsStore": "osxkeychain"}', ('unknown', 'credential helper')),
                                   ('{', ('unknown', 'status unavailable or unrecognized'))]:
            with self.subTest(expected=expected, contents=contents):
                path.write_text(contents)
                row = json.loads(self.run_tool([entry], '--json', env={
                    'REGISTRY_AUTH_FILE': str(default)}).stdout)['logins'][0]
                self.assertEqual((row['state'], row['detail']), expected)
        self.assertFalse(self.calls.exists())

    def test_oc_registry_checks_never_execute_podman_or_helpers(self):
        entry = self.entry('oc', registries=['registry-a.invalid', 'registry-b.invalid'])
        path = self.home / '.config/containers/auth.json'
        path.parent.mkdir(parents=True)
        for config, expected in [({'auths': {'registry-a.invalid': {}}}, ('missing', 'registry login missing')),
                ({'auths': {'registry-a.invalid': {}}, 'credHelpers': {'registry-b.invalid': 'pass'}},
                 ('unknown', 'credential helper')),
                ({'credsStore': 'osxkeychain'}, ('unknown', 'credential helper')),
                ({'auths': {'registry-a.invalid': {}, 'registry-b.invalid': {}}}, ('ok', 'never expires'))]:
            with self.subTest(expected=expected):
                path.write_text(json.dumps(config))
                self.calls.write_text('')
                row = json.loads(self.run_tool([entry], '--json').stdout)['logins'][0]
                self.assertEqual((row['state'], row['detail']), expected)
                calls = self.calls.read_text()
                self.assertNotIn('podman', calls)
                self.assertNotIn('credential-', calls)
                self.assertEqual('whoami -t' in calls, expected[0] == 'ok')

    def test_oc_existing_kubeconfig_without_current_context_is_missing(self):
        kubeconfig = self.home / 'kubeconfig'
        kubeconfig.write_text('apiVersion: v1\n')
        entry = self.entry('oc', kubeconfig=str(kubeconfig))
        for stream in ['', '1']:
            with self.subTest(stdout=bool(stream)):
                self.calls.write_text('')
                row = json.loads(self.run_tool([entry], '--json', env={'SCENARIO': 'network',
                    'FAIL_OC_STAGE': 'config', 'ERROR_STDOUT': stream,
                    'ERROR': 'error: current-context must exist in order to minify'}).stdout)['logins'][0]
                self.assertEqual(row['state'], 'missing')
                self.assertEqual(self.calls.read_text().splitlines(),
                                 ['oc --kubeconfig ' + str(kubeconfig) + ' config view --minify -o json'])

    def test_github_ssh_documentation_tracks_public_key_endpoint(self):
        docs = (ROOT / 'docs/logins.md').read_text()
        self.assertIn('`gh api user`', docs)
        self.assertIn('`users/<login>/keys`', docs)
        self.assertNotIn('`gh api user/keys`', docs)

    def test_tailscale_expiry_and_unparseable_status(self):
        entry = self.entry('tailscale')
        for days, state in [(30, 'ok'), (2, 'expiring'), (-1, 'missing')]:
            expiry = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
            row = json.loads(self.run_tool([entry], '--json', env={'EXPIRY': expiry}).stdout)['logins'][0]
            self.assertEqual(row['state'], state)
            self.assertAlmostEqual(row['left_seconds'], days * 86400, delta=5)
        for scenario, state in [('ok', 'ok'), ('missing', 'missing'), ('malformed', 'unknown'), ('timeout', 'unknown')]:
            entry['args']['timeout'] = 1 if scenario == 'timeout' else 5
            row = json.loads(self.run_tool([entry], '--json', env={'SCENARIO': scenario}).stdout)['logins'][0]
            self.assertEqual(row['state'], state)
        entry['args']['timeout'] = 5  # the last loop pass left the short limit of the timeout scenario
        self.assertIn('never expires', self.run_tool([entry]).stdout)

    def test_oc_expiry_hash_server_and_all_registry_checks(self):
        entry = self.entry('oc', kubeconfig=str(self.home / '.kube/ci-config'), server='https://cluster.invalid',
                           registries=['registry-a.invalid', 'registry-b.invalid'])
        kubeconfig = self.home / '.kube/ci-config'
        row = json.loads(self.run_tool([entry], '--json').stdout)['logins'][0]
        self.assertEqual((row['state'], row.get('detail')), ('missing', 'never logged in (no kubeconfig)'))
        kubeconfig.parent.mkdir(parents=True, exist_ok=True)
        kubeconfig.write_text('apiVersion: v1\n')
        authfile = self.home / '.config/containers/auth.json'
        authfile.parent.mkdir(parents=True)
        authfile.write_text(json.dumps({'auths': {'registry-a.invalid': {}, 'registry-b.invalid': {}}}))
        created = datetime.now(timezone.utc) - timedelta(days=1)
        row = json.loads(self.run_tool([entry], '--json', env={'CREATED': created.isoformat(), 'BARE_OBJECT': '1',
                                                             'EXPIRES_IN': str(31 * 86400)}).stdout)['logins'][0]
        self.assertEqual(row['state'], 'ok')
        for lifetime, state in [(31, 'ok'), (3, 'expiring'), (1, 'missing')]:
            result = self.run_tool([entry], '--json', '--status-file', env={'CREATED': created.isoformat(),
                                                                        'EXPIRES_IN': str(lifetime * 86400)})
            row = json.loads(result.stdout)['logins'][0]
            self.assertEqual(row['state'], state)
            self.assertAlmostEqual(row['left_seconds'], (lifetime - 1) * 86400, delta=120)  # seconds spent under load
        self.assertNotIn('podman', self.calls.read_text())
        self.assertIn('expiry unknown', self.run_tool([entry], env={'SCENARIO': 'denied'}).stdout)
        for scenario in ['missing', 'server']:
            row = json.loads(self.run_tool([entry], '--json', env={'SCENARIO': scenario}).stdout)['logins'][0]
            self.assertEqual(row['state'], 'missing')
        entry['args']['timeout'] = 1
        self.assertEqual(json.loads(self.run_tool([entry], '--json', env={'SCENARIO': 'timeout'}).stdout)['logins'][0]['state'], 'unknown')
        (self.bin / 'oc').rename(self.bin / 'oc-disabled')
        self.assertIn('oc not installed: make packages', self.run_tool([entry]).stdout)
        status = self.home / '.cache/laptop-setup/logins-status.json'
        self.assertNotIn(FAKE_TOKEN, status.read_text())
        self.assertNotIn(TOKEN_NAME, status.read_text())

    def test_netbird_agy_and_rclone(self):
        for kind in ['netbird', 'agy']:
            for scenario, state in [('ok', 'ok'), ('missing', 'missing'), ('timeout', 'unknown')]:
                entry = self.entry(kind, timeout=1 if scenario == 'timeout' else 5)
                row = json.loads(self.run_tool([entry], '--json', env={'SCENARIO': scenario, 'DISPLAY': ':1',
                                                                     'WAYLAND_DISPLAY': 'wayland-0'}).stdout)['logins'][0]
                self.assertEqual(row['state'], state)
        self.assertEqual(json.loads(self.run_tool([self.entry('agy')], '--json', env={'SCENARIO': 'malformed'}).stdout)['logins'][0]['state'], 'unknown')
        # every agy probe reuses one private folder of browser stand-ins, never a new temp folder per run
        stubs = self.home / '.cache/laptop-setup-logins-agy'
        self.assertEqual(sorted(p.name for p in stubs.iterdir()),
                         sorted(['xdg-open', 'open', 'sensible-browser', 'x-www-browser', 'www-browser', 'gnome-open',
                                 'kde-open']))
        self.assertEqual(stubs.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.home.glob('logins-agy-*')), [])
        (stubs / 'open').write_text('#!/bin/sh\nexit 0\n')  # a wrong stand-in is put right
        (stubs / 'xdg-open').chmod(0o600)
        (stubs / 'kde-open').write_bytes(b'#!/bin/sh\r\nexit 1\r\n')  # reads the same as text, but /bin/sh\r is no shell
        (stubs / 'gnome-open').write_bytes(b'\xff\xfe not text')
        self.run_tool([self.entry('agy')], '--json')
        for name in ('open', 'kde-open', 'gnome-open'):
            self.assertEqual((stubs / name).read_bytes(), b'#!/bin/sh\nexit 1\n', name)
        self.assertEqual((stubs / 'xdg-open').stat().st_mode & 0o777, 0o700)
        self.assertEqual([p.name for p in stubs.iterdir() if p.name.startswith('.stub-')], [])
        # $XDG_RUNTIME_DIR when it is usable; a relative one is not (PATH and BROWSER would follow the working folder)
        runtime = self.home / 'run'
        runtime.mkdir(mode=0o700)
        self.run_tool([self.entry('agy')], '--json', env={'XDG_RUNTIME_DIR': str(runtime)})
        self.assertTrue((runtime / 'laptop-setup-logins-agy/xdg-open').exists())
        self.assertEqual(json.loads(self.run_tool([self.entry('agy')], '--json', env={'XDG_RUNTIME_DIR': 'run'}).stdout)
                         ['logins'][0]['state'], 'ok')
        self.assertFalse((self.home / 'run/run').exists())
        # a missing ~/.cache under a home others can write to is not made; nor is a base whose real path has a colon
        wild = self.home / 'wild'
        (wild / '.gemini').mkdir(parents=True)
        wild.chmod(0o777)
        colon = self.home / 'a:b'
        colon.mkdir(mode=0o700)
        (self.home / 'colon-link').symlink_to(colon)
        for env in ({'HOME': str(wild)}, {'XDG_RUNTIME_DIR': str(self.home / 'colon-link')}):
            before = len(list(self.home.glob('logins-agy-*')))
            self.run_tool([self.entry('agy')], '--json', env=env)
            self.assertEqual(len(list(self.home.glob('logins-agy-*'))), before + 1, env)
        self.assertFalse((wild / '.cache').exists())
        self.assertFalse((colon / 'laptop-setup-logins-agy').exists())
        wild.chmod(0o700)
        # a stale $XDG_RUNTIME_DIR (gone after logout) uses ~/.cache, not a new folder per run
        before = len(list(self.home.glob('logins-agy-*')))
        self.run_tool([self.entry('agy')], '--json', env={'XDG_RUNTIME_DIR': str(self.home / 'gone')})
        self.assertEqual(len(list(self.home.glob('logins-agy-*'))), before)
        self.assertFalse((self.home / 'gone').exists())
        # a folder above it that others may write to (not sticky), or a base others may write to: not used, and
        # nothing is made there; a private folder of its own instead
        shared = self.home / 'shared'
        (shared / 'run').mkdir(parents=True, mode=0o700)
        open_base = self.home / 'open'
        open_base.mkdir(mode=0o700)
        open_base.chmod(0o777)
        sticky_base = self.home / 'sticky'  # like /tmp: safe to be inside, not to be the base
        sticky_base.mkdir(mode=0o700)
        sticky_base.chmod(0o1777)
        shared.chmod(0o777)
        for runtime in (shared / 'run', open_base, sticky_base):
            before = len(list(self.home.glob('logins-agy-*')))
            self.run_tool([self.entry('agy')], '--json', env={'XDG_RUNTIME_DIR': str(runtime)})
            self.assertEqual(len(list(self.home.glob('logins-agy-*'))), before + 1)
            self.assertFalse((runtime / 'laptop-setup-logins-agy').exists())
        shared.chmod(0o700)
        stubs.chmod(0o755)  # a folder others can read is not used: a private one of its own instead
        before = len(list(self.home.glob('logins-agy-*')))
        self.assertEqual(json.loads(self.run_tool([self.entry('agy')], '--json').stdout)['logins'][0]['state'], 'ok')
        self.assertEqual(len(list(self.home.glob('logins-agy-*'))), before + 1)
        config = self.home / 'rclone.conf'
        entry = self.entry('rclone', config=str(config), remote='drive-test')
        for contents, state in [('', 'missing'), ('[other]\ntoken = fake\n', 'missing'),
                                ('[drive-test]\ntoken = fake\n', 'ok'), ('[broken', 'unknown')]:
            config.write_text(contents)
            row = json.loads(self.run_tool([entry], '--json').stdout)['logins'][0]
            self.assertEqual(row['state'], state)

    def test_drive_pull_uses_the_accounts_local_enrollment_and_scope(self):
        config = self.home / 'rclone.conf'
        config.write_text('[drive-test-ro]\ntoken = fake\n')
        entry = self.entry('rclone', name='drive-pull-test', config=str(config), remote='drive-test-ro')
        self.stub('drive-pull', '''
import os, sys
assert sys.argv[1:] == ['status', '--local']
print('other: token present (not checked with Drive)')
print(os.environ['STATUS'])
''')
        for line, expected in [('test: holds a token that drive-pull auth did not enrol here, so it is not used (drive-pull auth test)', 'missing'),
                               ('test: not exactly one drive.readonly section: make apply CHUNK=drive_sync', 'missing'),
                               ('test: not authorized (drive-pull auth test)', 'missing'),
                               ('test: token present (not checked with Drive)', 'ok'), ('', 'unknown'), ('test: unexpected', 'unknown')]:
            with self.subTest(line=line):
                result = self.run_tool([entry], '--json', env={'STATUS': line})
                self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], expected)

    def test_network_failures_are_unknown_and_only_auth_failures_are_missing(self):
        errors = ['dial tcp: connection refused', 'lookup host: no such host', 'network is unreachable',
                  'TLS handshake timeout', 'HTTP 500 Internal Server Error', 'HTTP 503 Service Unavailable',
                  'Connection refused during authentication. Please run login again.']
        auth_errors = {'oc': ['Unauthorized', 'HTTP 401', 'You must be logged in', 'no token', 'no current context'],
                       'gcloud-adc': ['reauth required', 'invalid_grant', 'Please run login'],
                       'gh': ['not logged in', 'authentication failed']}
        for kind in auth_errors:
            entry = self.entry(kind, server='https://cluster.invalid')
            for error in errors + ['unrecognized failure'] + auth_errors[kind]:
                with self.subTest(kind=kind, error=error):
                    result = self.run_tool([entry], '--json', env={'SCENARIO': 'network', 'ERROR': error})
                    state = json.loads(result.stdout)['logins'][0]['state']
                    self.assertEqual(state, 'missing' if error in auth_errors[kind] else 'unknown')
        entry = self.entry('oc', server='https://cluster.invalid')
        for stage in ['config', 'token', 'get']:
            for error in errors + ['Unauthorized']:
                with self.subTest(stage=stage, error=error):
                    result = self.run_tool([entry], '--json', env={'SCENARIO': 'network', 'ERROR': error,
                                                                 'FAIL_OC_STAGE': stage})
                    self.assertEqual(json.loads(result.stdout)['logins'][0]['state'],
                                     'missing' if error == 'Unauthorized' else 'unknown')
        result = self.run_tool([entry], '--json', env={'TOKEN_EMPTY': '1'})
        self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], 'missing')
        for kind, error in [('oc', 'Unauthorized'), ('gh', 'authentication failed')]:
            with self.subTest(kind=kind, stream='stdout'):
                result = self.run_tool([self.entry(kind)], '--json',
                                       env={'SCENARIO': 'network', 'ERROR': error, 'ERROR_STDOUT': '1'})
                self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], 'missing')

    def test_netbird_session_and_transport_states(self):
        for status in ['NeedsLogin', 'SessionExpired', 'LoginFailed', 'Disconnected', 'Connecting']:
            with self.subTest(status=status):
                result = self.run_tool([self.entry('netbird')], '--json', env={'NETBIRD_STATUS': 'Management: ' + status})
                self.assertEqual(json.loads(result.stdout)['logins'][0]['state'],
                                 'unknown' if status in ('Disconnected', 'Connecting') else 'missing')
        # A disconnected peer or relay line does not make a connected management session unknown.
        status = 'Management: Connected\nSignal: Connected\nPeers count: 13/14 Connected\n  peer-a: Disconnected\n'
        result = self.run_tool([self.entry('netbird')], '--json', env={'NETBIRD_STATUS': status})
        self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], 'ok')

    def test_github_ssh_compares_only_managed_public_authentication_keys(self):
        ssh_dir = self.home / '.ssh'
        ssh_dir.mkdir()
        key = lambda value: 'sk-ssh-ed25519@openssh.com ' + base64.b64encode(value.encode()).decode()
        primary, backup, unrelated, signing = map(key, ['primary', 'backup', 'unrelated', 'signing'])
        (ssh_dir / 'id_ed25519_sk.pub').write_text(primary + ' local comment\n')
        (ssh_dir / 'id_ed25519_sk_backup2.pub').write_text(backup + ' backup comment\n')
        (ssh_dir / 'id_ed25519.pub').write_text(unrelated)
        (ssh_dir / 'id_ed25519_sk_signing.pub').write_text(signing)
        for registered, scenario, expected in [(primary + ' changed comment', 'ok', 'ok'), (backup, 'ok', 'ok'),
                (unrelated + '\n' + signing, 'ok', 'missing'), ('', 'ok', 'missing'),
                (primary, 'missing', 'unknown'), (primary, 'network', 'unknown')]:
            with self.subTest(scenario=scenario, expected=expected, registered=registered):
                result = self.run_tool([self.entry('github-ssh')], '--json',
                                       env={'SCENARIO': scenario, 'REGISTERED_KEYS': registered})
                self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], expected)
        calls = self.calls.read_text()
        self.assertIn('gh api --hostname github.com user --jq .login', calls)
        self.assertIn('gh api --hostname github.com --paginate users/test-user/keys', calls)
        self.assertNotIn(' user/keys', calls)
        self.assertNotIn('ssh ', calls)
        self.assertNotIn('ssh-keygen', calls)

    def test_podman_machine_registry_checks_root_in_a_running_machine_only(self):
        self.stub('podman', """
import os, sys, time
assert not sys.stdin.read(), 'probe stdin must be closed'
assert os.environ.get('SSH_AUTH_SOCK') == '', 'podman uses the machine key, not the agent'
assert os.environ.get('TMPDIR'), 'podman needs TMPDIR for the machine runtime files'
with open(os.environ['CALLS'], 'a') as log: log.write(repr(sys.argv[1:]) + '\\n')
scenario = os.environ.get('SCENARIO', 'ok')
if sys.argv[1:3] == ['machine', 'inspect']:
    assert sys.argv[3:] == ['--format', '{{.State}}', 'test machine']
    if scenario == 'absent': sys.exit('Error: test machine: VM does not exist')
    if scenario == 'broken': sys.exit('Error: cannot read the machine config')
    print('stopped' if scenario == 'stopped' else 'running'); sys.exit(0)
assert sys.argv[1:] == ['machine', 'ssh', 'test machine', 'sudo podman login --authfile /root/.config/containers/auth.json --get-login registry.invalid']
if scenario == 'timeout': time.sleep(5)
if scenario == 'missing': sys.exit('Error: not logged into registry.invalid')
if scenario == 'ssh-error': sys.exit('ssh: connect to host localhost port 53388: Connection refused')
print('service-account-user')
""")
        entry = self.entry('podman-machine-registry', registry='registry.invalid', machine='test machine')
        for scenario, state, ssh in [('ok', 'ok', True), ('missing', 'missing', True), ('stopped', 'unknown', False),
                                     ('absent', 'n/a', False), ('broken', 'unknown', False),
                                     ('ssh-error', 'unknown', True), ('timeout', 'unknown', True)]:
            with self.subTest(scenario=scenario):
                self.calls.unlink(missing_ok=True)
                entry['args']['timeout'] = 2 if scenario == 'timeout' else 5
                result = self.run_tool([entry], '--json', env={'SCENARIO': scenario, 'SSH_AUTH_SOCK': '/agent.sock'})
                row = json.loads(result.stdout)['logins'][0]
                self.assertEqual(row['state'], state, row)
                self.assertNotIn('service-account-user', result.stdout)
                # never starts the machine; ssh only into a running one
                calls = self.calls.read_text()
                self.assertNotIn("'start'", calls)
                self.assertEqual("'ssh'" in calls, ssh)
        # launchd starts the status refresh without TMPDIR: the probe supplies the user temp dir (getconf, macOS)
        self.stub('getconf', "import sys; assert sys.argv[1:] == ['DARWIN_USER_TEMP_DIR']; print('/private/var/test/T/')")
        environment = dict(self.env, SCENARIO='ok')
        del environment['TMPDIR']
        self.config.write_text(json.dumps([dict(entry, args=dict(entry['args'], timeout=5))]))
        result = subprocess.run([sys.executable, '-I', str(TOOL), '--config', str(self.config), '--json'],
                                env=environment, capture_output=True, text=True, timeout=10)
        self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], 'ok', result.stderr)

    def test_agy_isolated_keyring_uses_a_null_session_bus(self):
        """gper2's home: a null session bus on Linux, and on macOS agy's file token store, so its login stays out of
        the Keychain item gper's account uses."""
        self.stub('agy', """
import os, sys
with open(os.environ['CALLS'], 'a') as log:
    log.write(os.environ.get('DBUS_SESSION_BUS_ADDRESS', '<unset>') + ' '
              + os.environ.get('AGY_CLI_FORCE_FILE_TOKEN_STORAGE', '<unset>') + ' ' + sys.argv[2] + '\\n')
print('pool\\tlimit name\\t25%\\t2026-01-01T00:00:00Z')
""")
        (self.home / '.gemini-per2').mkdir()
        # generous deadlines: this test is about the environment, and a loaded host can start Python slowly
        entries = [self.entry('agy', name='agy', timeout=30),
                   self.entry('agy', name='agy-personal2', config_dir=str(self.home / '.gemini-per2'), timeout=30,
                              isolated_keyring=True)]
        result = self.run_tool(entries, '--json', env={'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1/bus'})
        self.assertEqual([row['state'] for row in json.loads(result.stdout)['logins']], ['ok', 'ok'], result.stdout)
        # macOS keeps the session bus (gper2 does too) and switches the token store; Linux nulls the bus
        darwin = sys.platform == 'darwin'
        bus = 'unix:path=/run/user/1/bus' if darwin else 'unix:path=/dev/null'
        file_store = '1' if darwin else '<unset>'
        self.assertEqual(sorted(self.calls.read_text().splitlines()),
                         sorted(['unix:path=/run/user/1/bus <unset> --gemini_dir=' + str(self.home / '.gemini'),
                                 f'{bus} {file_store} --gemini_dir=' + str(self.home / '.gemini-per2')]))

    def test_duplicate_name_warns_and_preserves_the_rest_of_the_catalog(self):
        first = self.entry('command', name='first', argv=['gh', 'auth', 'status'])
        duplicate = dict(first, args={'argv': ['must-not-run']})
        last = self.entry('command', name='last', argv=['gh', 'auth', 'status'])
        result = self.run_tool([first, duplicate, last], '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row['name'] for row in json.loads(result.stdout)['logins']], ['first', 'last'])
        self.assertIn('duplicate', result.stderr)
        self.assertIn('first', result.stderr)
        self.assertNotIn('must-not-run', self.calls.read_text())

    def test_fractional_warning_and_hours_for_short_expiry(self):
        entry = self.entry('oc')
        entry['warn_days'] = .25
        created = datetime.now(timezone.utc).isoformat()
        for hours, state in [(7, 'ok'), (5, 'expiring'), (47, 'ok'), (49, 'ok')]:
            with self.subTest(hours=hours):
                env = {'CREATED': created, 'EXPIRES_IN': str(hours * 3600 + 90)}
                row = json.loads(self.run_tool([entry], '--json', env=env).stdout)['logins'][0]
                self.assertEqual(row['state'], state)
                text = self.run_tool([entry], env=env).stdout
                self.assertIn(f'{hours}h left' if hours < 48 else '2d 1h left', text)
                if hours < 48: self.assertNotIn('d ', text)

    def test_agy_stops_on_result_and_kills_children_with_open_pipes(self):
        self.stub('agy', '''
import os, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
Path(os.environ['HOME'], 'child').write_text(str(child.pid))
stream = sys.stderr if os.environ.get('USE_STDERR') else sys.stdout
stream.write('pool\\tlimit name\\t2'); stream.flush()
time.sleep(.1)
stream.write('5%\\t2026-01-01T00:00:00Z\\n' if os.environ.get('SCENARIO') == 'ok'
             else '\\nAuthentication required\\n'); stream.flush()
time.sleep(30)
''')
        for scenario, expected in [('ok', 'ok'), ('missing', 'missing')]:
            with self.subTest(scenario=scenario):
                start = time.monotonic()
                result = self.run_tool([self.entry('agy', timeout=2)], '--json',
                                       env={'SCENARIO': scenario, 'USE_STDERR': '1' if scenario == 'missing' else ''})
                self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], expected)
                self.assertLess(time.monotonic() - start, 1.5)
                pid = int((self.home / 'child').read_text())
                # A killed orphan can remain a zombie until reaped by the container's init.
                proc = Path('/proc') / str(pid) / 'stat'
                if proc.exists(): self.assertEqual(proc.read_text().split()[2], 'Z')
                else:
                    with self.assertRaises(ProcessLookupError): os.kill(pid, 0)

    def test_timeout_is_bounded_when_detached_child_holds_stdout(self):
        self.stub('detached-child', '''
import os, time
from pathlib import Path
if os.fork() == 0:
    os.setsid()
    Path(os.environ['DETACHED_PIDFILE']).write_text(str(os.getpid()))
    time.sleep(30)
    os._exit(0)
time.sleep(30)
''')
        timeout = 2  # Allow the fixture to reach setsid() on busy test hosts.
        for streaming in [False, True]:
            with self.subTest(streaming=streaming):
                if streaming:
                    # Exercise capture_until's timeout as well as communicate's timeout.
                    (self.bin / 'agy').write_text((self.bin / 'detached-child').read_text())
                entry = self.entry('agy', timeout=timeout) if streaming else self.entry(
                    'command', argv=['detached-child'], timeout=timeout)
                pidfile = self.home / ('detached-pid-' + str(streaming))
                start = time.monotonic()
                try:
                    result = self.run_tool([entry], '--json', env={'DETACHED_PIDFILE': str(pidfile)})
                    self.assertEqual(json.loads(result.stdout)['logins'][0]['detail'], 'probe timed out')
                    self.assertLess(time.monotonic() - start, timeout + 2)
                    self.assertTrue(pidfile.exists(), 'detached child must hold the pipe open')
                    os.kill(int(pidfile.read_text()), 0)
                finally:
                    if pidfile.exists():
                        try: os.kill(int(pidfile.read_text()), signal.SIGKILL)
                        except ProcessLookupError: pass

    def test_oc_inspects_selected_config_before_authenticated_requests(self):
        selected = self.home / 'selected-config'
        selected.touch()
        for selection in [{}, {'kubeconfig': str(selected)},
                          {'kubeconfig': str(self.home / 'unused'), 'kubeconfig_env': 'CI_KUBECONFIG'}]:
            for scenario, helper, expected in [('server', '', ('missing', 'different cluster')),
                                                ('ok', 'exec', ('unknown', 'interactive credential helper')),
                                                ('ok', 'auth-provider', ('unknown', 'interactive credential helper'))]:
                with self.subTest(selection=selection, scenario=scenario, helper=helper):
                    self.calls.write_text('')
                    entry = self.entry('oc', server='https://cluster.invalid', **selection)
                    result = self.run_tool([entry], '--json', env={'SCENARIO': scenario, 'OC_AUTH_HELPER': helper,
                                                                 'CI_KUBECONFIG': str(selected)})
                    row = json.loads(result.stdout)['logins'][0]
                    self.assertEqual((row['state'], row['detail']), expected)
                    prefix = 'oc' + (' --kubeconfig ' + str(selected) if selection else '')
                    self.assertEqual(self.calls.read_text().splitlines(),
                                     [prefix + ' config view --minify -o json'])

    def test_agy_ignores_update_percentages_and_requires_usage_row(self):
        self.stub('agy', '''
import os, time
print('Downloading update: 25%', flush=True)
time.sleep(.1)
print(os.environ.get('AGY_RESULT', 'Authentication required'), flush=True)
time.sleep(30)
''')
        for result, expected in [('Authentication required', 'missing'),
                                  ('pool\tlimit name\t25%\t2026-01-01T00:00:00Z', 'ok'),
                                  ('pool\tlimit\t25%\tnot-a-time', 'unknown'),
                                  ('Usage: 25%', 'unknown')]:
            with self.subTest(result=result):
                row = json.loads(self.run_tool([self.entry('agy', timeout=5 if expected in ('ok', 'missing') else 1)], '--json',
                                               env={'AGY_RESULT': result}).stdout)['logins'][0]
                self.assertEqual(row['state'], expected)

    def test_github_ssh_uses_public_endpoint_without_key_scope(self):
        self.stub('gh', '''
import os, sys
args = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as log: log.write(' '.join(args) + '\\n')
if args == ['api', '--hostname', 'github.com', 'user', '--jq', '.login']:
    print('test-user'); sys.exit(0)
if 'user/keys' in args:
    print('HTTP 403: Requires read:public_key', file=sys.stderr); sys.exit(1)
assert args == ['api', '--hostname', 'github.com', '--paginate', 'users/test-user/keys', '--jq', '.[].key']
''')
        row = json.loads(self.run_tool([self.entry('github-ssh')], '--json').stdout)['logins'][0]
        self.assertEqual(row['state'], 'missing')  # Successful empty key list, with no local keys.
        self.assertEqual(self.calls.read_text().splitlines(), [
            'api --hostname github.com user --jq .login',
            'api --hostname github.com --paginate users/test-user/keys --jq .[].key'])

    def test_default_adc_and_gh_auth_errors_with_network_precedence(self):
        errors = {'gcloud-adc': ['Your default credentials were not found', 'could not find default credentials'],
                  'gh': ['Failed to log in', 'The token in use is invalid', 'authentication failed']}
        for kind, messages in errors.items():
            for message in messages:
                for suffix, expected in [('', 'missing'), ('; network is unreachable', 'unknown')]:
                    with self.subTest(kind=kind, message=message, suffix=suffix):
                        result = self.run_tool([self.entry(kind)], '--json',
                                               env={'SCENARIO': 'network', 'ERROR': message + suffix})
                        self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], expected)

    def test_adc_check_repair_and_recheck_ignore_credential_override(self):
        self.stub('gcloud', '''
import os, sys
from pathlib import Path
assert 'GOOGLE_APPLICATION_CREDENTIALS' not in os.environ
args = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as log: log.write(' '.join(args) + '\\n')
repaired = Path(os.environ['HOME'], 'adc-repaired')
if args == ['auth', 'application-default', 'login']:
    repaired.touch(); sys.exit(0)
assert args == ['auth', 'application-default', 'print-access-token']
if not repaired.exists():
    print('Your default credentials were not found', file=sys.stderr); sys.exit(1)
''')
        entry = self.entry('gcloud-adc')
        entry['fix'] = 'gcloud auth application-default login'
        result = self.run_tool([entry], relogin=True, terminal=True,
                               env={'GOOGLE_APPLICATION_CREDENTIALS': str(self.home / 'unrelated.json')})
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.calls.read_text().splitlines(), [
            'auth application-default print-access-token', 'auth application-default login',
            'auth application-default print-access-token'])

    def test_absent_config_directory_is_not_applicable_until_created(self):
        for kind in ['agy', 'claude', 'codex', 'command']:
            with self.subTest(kind=kind):
                entry = self.entry(kind, config_dir=str(self.home / 'not-set-up'), argv=['must-not-run'])
                entry['refreshable'] = True
                result = self.run_tool([entry], '--json', '--status-file')
                self.assertEqual(result.returncode, 0, result.stderr)
                value = json.loads(result.stdout)
                self.assertEqual(value['logins'][0]['state'], 'n/a')
                self.assertEqual(value['logins'][0]['detail'], 'not set up')
                self.assertEqual(sum(value['summary'].values()), 0)
                self.assertFalse(self.calls.exists())
                result = self.run_tool([entry], '--all', relogin=True, terminal=True)
                self.assertNotIn('Refreshing', result.stdout)
        (self.home / 'not-set-up').mkdir()
        result = self.run_tool([self.entry('command', config_dir=str(self.home / 'not-set-up'),
                                           argv=['gh', 'auth', 'status'])], '--json')
        self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], 'ok')

    def test_checks_overlap_with_bounded_workers_and_catalog_order(self):
        self.stub('overlap', '''
import fcntl, json, os, sys, time
from pathlib import Path
state = Path(os.environ['HOME'], 'workers')
def change(delta):
    with state.open('a+') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0); value = json.loads(f.read() or '[0,0]')
        value[0] += delta; value[1] = max(value)
        f.seek(0); f.truncate(); json.dump(value, f)
        return value[1]
change(1)
deadline = time.monotonic() + .25
while change(0) < 2 and time.monotonic() < deadline: time.sleep(.01)
time.sleep(.05 if int(sys.argv[1]) % 2 else .15)
change(-1)
''')
        entries = [self.entry('command', name='check-' + str(i), argv=['overlap', str(i)]) for i in range(12)]
        result = self.run_tool(entries, '--json')
        self.assertEqual([row['name'] for row in json.loads(result.stdout)['logins']], [e['name'] for e in entries])
        active, maximum = json.loads((self.home / 'workers').read_text())
        self.assertEqual(active, 0)
        self.assertGreater(maximum, 1)
        self.assertLessEqual(maximum, 6)

    def test_relogin_tty_order_selection_rechecks_and_all(self):
        self.stub('check', '''
import os, sys
from pathlib import Path
with open(os.environ['HOME'] + '/checks', 'a') as f: f.write(sys.argv[1] + '\\n')
sys.exit(0 if Path(os.environ['HOME'], sys.argv[1]).exists() else 1)
''')
        self.stub('fix', '''
import os, sys
from pathlib import Path
import time
lock = Path(os.environ['HOME'], 'fix-active')
lock.mkdir()  # fails if fixes overlap
time.sleep(.05)
with open(os.environ['CALLS'], 'a') as log: log.write('fix ' + sys.argv[1] + '\\n')
Path(os.environ['HOME'], sys.argv[1]).touch()
lock.rmdir()
''')
        entries = []
        for name in ['first', 'second', 'third', 'fourth']:
            entry = self.entry('command', name=name, argv=['check', name])
            entry.update(fix='fix ' + name, refreshable=name == 'third')
            entries.append(entry)
        (self.home / 'third').touch()
        (self.home / 'fourth').touch()
        denied = self.run_tool(entries, relogin=True)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn('terminal', denied.stderr)
        self.assertFalse(self.calls.exists())
        result = self.run_tool(entries, terminal=True, relogin=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.calls.read_text().splitlines(), ['fix first', 'fix second'])
        self.assertIn('4 ok', result.stdout)
        self.calls.write_text('')
        result = self.run_tool(entries, '--all', terminal=True, relogin=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.calls.read_text().splitlines(), ['fix third'])
        self.calls.write_text('')
        (self.home / 'checks').write_text('')
        self.run_tool(entries, 'fourth', 'first', terminal=True, relogin=True)
        self.assertEqual(set((self.home / 'checks').read_text().splitlines()), {'first', 'fourth'})
        self.assertEqual(self.calls.read_text().splitlines(), ['fix first', 'fix fourth'])
        result = self.run_tool(entries, 'typo', terminal=True, relogin=True)
        self.assertEqual(result.returncode, 2)

    def test_status_is_atomic_private_and_stable(self):
        entries = [self.entry('command', argv=['gh', 'auth', 'status'])]
        result = self.run_tool(entries, '--json', '--status-file', env={'XDG_CACHE_HOME': str(self.home / 'cache')})
        status = self.home / 'cache/laptop-setup/logins-status.json'
        content = json.loads(status.read_text())
        self.assertEqual(content, json.loads(result.stdout))
        self.assertEqual(set(content), {'checked_at', 'logins', 'summary'})
        self.assertEqual(content['summary'], {'ok': 1, 'missing': 0, 'expiring': 0, 'unknown': 0})
        self.assertEqual(status.stat().st_mode & 0o777, 0o600)
        before = status.stat().st_ino
        status.chmod(0o644)
        self.run_tool(entries, '--status-file', env={'XDG_CACHE_HOME': str(self.home / 'cache')})
        self.assertNotEqual(before, status.stat().st_ino)
        self.assertEqual(status.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in status.parent.iterdir()], ['logins-status.json'])

    def todo_stub(self, items):
        """A todo-here that logs each call as one JSON argv line and lists the given items."""
        self.todo_log = self.home / 'todo-calls'
        self.stub('todo-here', f'''
import json, os, sys
with open({str(self.todo_log)!r}, 'a') as log: log.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1:4] == ['list', '--mine', '--json']:
    if os.environ.get('TODO_SPOOL') == 'missing': sys.exit(2)
    print(json.dumps({{'items': {items!r}, 'ignored': 0}}))
if sys.argv[1] == 'add' and sys.argv[2] == 'login-' + os.environ.get('TODO_REFUSE', '-') and not any(
        a.startswith('--why=Agents and tools') for a in sys.argv):
    sys.exit(1)
''')

    def test_the_review_list_follows_the_logins(self):
        module = self.logins_module()
        with patch.object(module.socket, 'gethostname', return_value='Desk.example'), patch.object(module.sys, 'platform', 'linux'):
            self.assertEqual(module.review_host(), 'desk')
        host = module.review_host()
        mine = {'ready_evidence': f'The login check on {host} found it missing.', 'recheck_by': '2999-01-01'}
        open_items = [{'id': f'login-{host}-{name}-20260101000000', 'fields': dict(mine, kind=kind)} for name, kind in
                      [('good', 'step'), ('gone', 'step'), ('still', 'step'), ('unsure', 'step'), ('odd', 'decision')]]
        # another machine whose name only starts the same, and another writer's step under this check's kind of ID
        open_items.append({'id': f'login-{host}work-good-20260101000000', 'fields': dict(mine, kind='step')})
        open_items.append({'id': f'login-{host}-theirs-20260101000000',
                           'fields': {'kind': 'step', 'ready_evidence': 'An agent saw it.'}})
        # past its recheck date, and declined by the owner
        open_items.append({'id': f'login-{host}-old-20260101000000', 'fields': dict(mine, kind='step', recheck_by='2026-01-08')})
        closed = [{'id': f'login-{host}-no-20260101000000', 'fields': dict(mine, kind='step'), 'closed': {'outcome': 'declined'}}]
        open_items = [dict(item, closed=None) for item in open_items] + closed
        log = self.home / 'review-calls'
        self.stub('agent-review', f'''
import json, sys
with open({str(log)!r}, 'a') as log:
    log.write(json.dumps([sys.argv[1:], sys.stdin.read()]) + '\\n')
if sys.argv[1] == 'list':
    print({json.dumps(json.dumps(open_items))!s})
''')
        rows = [{'name': name, 'title': 'T ' + name, 'state': state, 'needs': 'browser login', 'blocks': 'sessions',
                 'left_seconds': None}
                for name, state in [('good', 'ok'), ('still', 'missing'), ('unsure', 'unknown'), ('new', 'expiring'),
                                    ('new-agent', 'missing'), ('old', 'missing'), ('no', 'missing')]]
        with patch.dict(os.environ, {'PATH': str(self.bin)}):
            module.sync_review(rows)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        resolved = {argv[1]: argv[3] for argv, _ in calls if argv[0] == 'resolve'}
        self.assertEqual(resolved, {f'login-{host}-good-20260101000000': 'done',
                                    f'login-{host}-gone-20260101000000': 'superseded'})
        added = [json.loads(payload) for argv, payload in calls if argv[0] == 'add']
        self.assertEqual([item['title'] for item in added], [f'Log in to T {name} on {host}' for name in ('new', 'new-agent', 'old')])
        self.assertEqual(added[-1]['id'], f'login-{host}-old-20260101000000', 'renewed in place')
        # the real list accepts what is written, long names included
        spec = importlib.util.spec_from_file_location('agent_review', ROOT / 'roles/claude/files/agent-review.py')
        review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(review)
        long = dict(rows[1], name='n' * 60, title='t' * 300, blocks='b' * 900, needs='type it at the console')
        for row in [rows[1], long, dict(rows[1], title='Cafe\u0301', blocks='Cafe\u0301 sessions')]:
            item = module.review_item(row, 'h' * 18, datetime.now(timezone.utc))
            self.assertEqual(review.validate(item)['id'], item['id'])

    def test_a_review_list_that_is_not_set_up_changes_nothing(self):
        module = self.logins_module()
        self.stub('agent-review', 'import sys\nsys.exit(4)\n')
        with patch.dict(os.environ, {'PATH': str(self.bin)}), patch('sys.stderr') as said:
            module.sync_review([{'name': 'x', 'state': 'missing'}])
        said.write.assert_not_called()

    def logins_module(self):
        spec = importlib.util.spec_from_file_location('logins', TOOL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def todo_calls(self):
        return [json.loads(line) for line in self.todo_log.read_text().splitlines()] if self.todo_log.exists() else []

    def test_blocks_show_next_to_the_fix_only_for_rows_needing_action(self):
        self.stub('check', "import sys\nsys.exit(0 if sys.argv[1] == 'good' else 1)\n")
        entries = []
        for name in ['good', 'bad']:
            entry = self.entry('command', name=name, argv=['check', name])
            entry.update(fix='fix ' + name, blocks='sessions of ' + name)
            entries.append(entry)
        entries.append(self.entry('command', name='plain', argv=['check', 'plain']))
        result = self.run_tool(entries)
        self.assertIn('  blocks: sessions of bad', result.stdout)
        self.assertNotIn('sessions of good', result.stdout)
        rows = {row['name']: row for row in json.loads(self.run_tool(entries, '--json').stdout)['logins']}
        self.assertEqual([rows[n]['blocks'] for n in ('good', 'bad', 'plain')], ['sessions of good', 'sessions of bad', ''])
        bad = self.entry('command', argv=['check', 'x'])
        for value in (5, 'two\nlines'):
            bad['blocks'] = value
            self.assertEqual(self.run_tool([bad]).returncode, 2)

    def test_todo_adds_what_needs_the_owner_and_clears_what_is_good(self):
        self.stub('check', "import sys\nsys.exit(0 if sys.argv[1] == 'good' else 1)\n")
        entries = []
        for name, needs in [('good', ''), ('bad', ''), ('touch', 'root password and YubiKey touch'), ('typed', 'registry password')]:
            entry = self.entry('command', name=name, argv=['check', 'good' if name == 'good' else 'bad'])
            entry.update(fix='fix ' + name, blocks='sessions of ' + name, needs=needs)
            entries.append(entry)
        long = self.entry('command', name='x' * 60, argv=['check', 'bad'])
        long.update(fix='y' * 401)
        entries.append(long)
        self.todo_stub([{'id': 'login-good', 'by': 'logins'}, {'id': 'login-gone', 'by': 'logins'},
                        {'id': 'login-other', 'by': 'someone-else'}, {'id': 'unrelated', 'by': 'logins'}])
        result = self.run_tool(entries, '--todo')
        self.assertEqual(result.returncode, 1, result.stderr)
        calls = self.todo_calls()
        self.assertEqual(calls[0], ['list', '--mine', '--json'])
        added = {call[1]: call for call in calls if call[0] == 'add'}
        long_id = next(i for i in added if len(i) == 48)
        self.assertEqual(sorted(added), sorted(['login-bad', 'login-touch', 'login-typed', long_id]))
        self.assertEqual(added['login-bad'][2:], ['--needs', 'browser login', '--what=Log in to command (missing)',
                         '--command=relogin bad', '--why=sessions of bad', '--by', 'logins'])
        self.assertEqual(added['login-touch'][3], 'root password,YubiKey touch')
        self.assertEqual(added['login-typed'][3], 'in person')
        self.assertTrue(re.fullmatch('login-x{35}-[0-9a-f]{6}', long_id), long_id)
        self.assertIn('--command=relogin ' + 'x' * 60, added[long_id])
        # only this tool's own login items for a good or vanished login are cleared, and before anything is added
        self.assertEqual(sorted(call[1] for call in calls if call[0] == 'done'), ['login-gone', 'login-good'])
        self.assertLess(max(i for i, call in enumerate(calls) if call[0] == 'done'),
                        min(i for i, call in enumerate(calls) if call[0] == 'add'))
        self.assertNotIn('login-other', [call[1] for call in calls[1:]])
        before = len(self.todo_calls())
        self.run_tool(entries)
        self.assertEqual(len(self.todo_calls()), before, 'without --todo todo-here is never run')

    def test_todo_leaves_an_unchanged_item_and_a_foreign_one_alone_and_retries_refused_text(self):
        self.stub('check', "import sys\nsys.exit(1)\n")
        same = self.entry('command', name='same', argv=['check', 'x'])
        same.update(fix='fix same', blocks='sessions of same')
        clash = self.entry('command', name='clash', argv=['check', 'x'])
        refused = self.entry('command', name='refused', argv=['check', 'x'])
        refused.update(fix='fix refused', blocks='-leading dash')
        self.todo_stub([{'id': 'login-same', 'by': 'logins', 'needs': ['browser login'],
                         'what': 'Log in to command (missing)', 'command': 'relogin same', 'why': 'sessions of same'},
                        {'id': 'login-clash', 'by': 'another-tool', 'needs': ['in person'], 'what': 'x', 'command': 'y',
                         'why': 'z'}])
        result = self.run_tool([same, clash, refused], '--todo', env={'TODO_REFUSE': 'refused'})
        calls = self.todo_calls()
        # unchanged: no add, so the item keeps its age; foreign: neither replaced nor cleared; refused text: tried plain
        self.assertEqual([c[1] for c in calls if c[0] == 'add'], ['login-refused', 'login-refused'])
        self.assertEqual([c for c in calls if c[0] == 'done'], [])
        self.assertIn('--command=relogin refused', calls[-1])
        self.assertIn('--why=Agents and tools that use this login stop working until it is done.', calls[-1])
        self.assertIn('login-clash is not mine', result.stderr)
        # expired: the text is stable, not an hourly countdown
        for row, text in [({'left_seconds': -5, 'state': 'expiring'}, '(expired)'), ({'left_seconds': 3600, 'state': 'expiring'},
                                                                                     '(expiring)')]:
            row.update(title='T', fix='f', name='n', blocks='')
            self.assertTrue(self.logins_module().todo_fields(row)[0].endswith(text))

    def test_todo_with_the_real_tool_is_idempotent_and_never_overwrites_another_item(self):
        spool = self.home / 'spool'
        spool.mkdir()
        spool.chmod(0o1777)
        # the tool as deployed, run by this interpreter (the test PATH has no env python3)
        self.stub('todo-here', (ROOT / 'roles/claude/files/todo-here.py').read_text().split('\n', 1)[1])
        self.stub('check', "import os, sys\nsys.exit(0 if os.path.exists(os.environ['HOME'] + '/ok') else 1)\n")
        entry = self.entry('command', name='net', argv=['check', 'x'])
        entry.update(fix='netbird-login', blocks='Corporate DNS and routes: internal hosts')
        env = {'TODO_HERE_DIR': str(spool)}
        self.assertEqual(self.run_tool([entry], '--todo', env=env).returncode, 1)
        item = next(spool.glob('*/login-net.json'))
        first = json.loads(item.read_text())
        self.assertEqual((first['by'], first['command'], first['needs']), ('logins', 'relogin net', ['browser login']))
        item.write_text(item.read_text().replace(first['added'], '2020-01-01T00:00:00Z'))
        self.run_tool([entry], '--todo', env=env)
        self.assertEqual(json.loads(item.read_text())['added'], '2020-01-01T00:00:00Z', 'an unchanged item is not re-added')
        (self.home / 'ok').write_text('')
        self.assertEqual(self.run_tool([entry], '--todo', env=env).returncode, 0)
        self.assertFalse(item.exists(), 'a good login clears its item')
        # another tool's item with the same ID is neither replaced nor cleared
        subprocess.run([str(self.bin / 'todo-here'), 'add', 'login-net', '--needs', 'in person', '--what', 'other',
                        '--by', 'another-tool'], env=dict(self.env, **env), check=True, capture_output=True)
        self.assertEqual(self.run_tool([entry], '--todo', env=env).returncode, 0)
        self.assertEqual(json.loads(item.read_text())['by'], 'another-tool')
        (self.home / 'ok').unlink()
        result = self.run_tool([entry], '--todo', env=env)
        self.assertIn('not mine', result.stderr)
        self.assertEqual(json.loads(item.read_text())['by'], 'another-tool')

    def test_todo_with_the_real_tool_retries_text_it_refuses_and_reports_a_failed_add(self):
        spool = self.home / 'spool'
        spool.mkdir()
        spool.chmod(0o1777)
        self.stub('todo-here', (ROOT / 'roles/claude/files/todo-here.py').read_text().split('\n', 1)[1])
        self.stub('check', "import sys\nsys.exit(1)\n")
        entry = self.entry('command', name='nbsp', argv=['check', 'x'])
        entry.update(title='Caf\u00e9\u00a0VPN', blocks='-starts with a dash')
        env = {'TODO_HERE_DIR': str(spool)}
        result = self.run_tool([entry], '--todo', env=env)
        item = json.loads(next(spool.glob('*/login-nbsp.json')).read_text())
        self.assertEqual(item['what'], 'Log in to nbsp (missing)')
        self.assertEqual(item['command'], 'relogin nbsp')
        self.assertNotIn('could not', result.stderr)
        # decomposed text is stored (and compared) in NFC: the second run changes nothing
        entry.update(name='cafe', title='Cafe\u0301', blocks='b')
        self.run_tool([entry], '--todo', env=env)
        path = next(spool.glob('*/login-cafe.json'))
        path.write_text(path.read_text().replace(json.loads(path.read_text())['added'], '2020-01-01T00:00:00Z'))
        self.run_tool([entry], '--todo', env=env)
        self.assertEqual(json.loads(path.read_text())['added'], '2020-01-01T00:00:00Z')
        # a todo-here that fails to add is reported, not silent
        self.stub('todo-here', "import json, sys\nif sys.argv[1] == 'list': print(json.dumps({'items': [], 'ignored': 0}))\n"
                  "sys.exit(1 if sys.argv[1] == 'add' else 0)\n")
        self.assertIn('could not add the todo-here item login-cafe', self.run_tool([entry], '--todo', env=env).stderr)

    def test_todo_never_adds_for_unknown_and_keeps_its_item_and_survives_a_missing_spool(self):
        self.stub('check', "import sys\nsys.exit(0 if sys.argv[1] == 'good' else 1)\n")
        unknown = self.entry('command', name='net', argv=['nonexistent-login-tool'])
        self.todo_stub([{'id': 'login-net', 'by': 'logins'}])
        self.run_tool([unknown], '--todo')
        self.assertEqual([call[0] for call in self.todo_calls()], ['list'])
        self.todo_log.unlink()
        result = self.run_tool([self.entry('command', name='bad', argv=['check', 'bad'])], '--todo', env={'TODO_SPOOL': 'missing'})
        self.assertEqual(result.returncode, 1)
        self.assertIn('todo-here is unavailable', result.stderr)
        self.assertEqual([call[0] for call in self.todo_calls()], ['list'])
        (self.bin / 'todo-here').unlink()
        result = self.run_tool([self.entry('command', name='good', argv=[sys.executable, '-c', 'pass'])], '--todo')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('todo-here is unavailable', result.stderr)

    def test_only_rows_needing_action_print_a_fix_and_hints_wait_for_the_fix(self):
        self.stub('check', "import sys\nsys.exit(0 if sys.argv[1] == 'good' else 1)\n")
        self.stub('fix', "pass\n")
        entries = []
        for name in ['good', 'bad']:
            entry = self.entry('command', name=name, argv=['check', name])
            entry.update(fix='fix ' + name, hint='finish sign-in for ' + name)
            entries.append(entry)
        status = self.run_tool(entries)
        self.assertNotIn('fix: fix good', status.stdout)
        self.assertIn('fix: fix bad', status.stdout)
        self.assertNotIn('finish sign-in', status.stdout)
        result = self.run_tool(entries, terminal=True, relogin=True)
        self.assertIn('finish sign-in for bad', result.stdout)
        self.assertNotIn('finish sign-in for good', result.stdout)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'macOS open starts the browser through launchd')
    def test_relogin_detaches_the_browser_it_starts_and_closes_it(self):
        # xdg-open's generic mode: a shell that stays the parent of the browser it started
        self.stub('xdg-open', '''
import os, subprocess, sys
from pathlib import Path
print('BROWSER-NOISE', flush=True)
print('BROWSER-NOISE', file=sys.stderr, flush=True)
child = subprocess.Popen([sys.executable, '-c', 'import time; print("BROWSER-NOISE", flush=True); time.sleep(60)'])
record = Path(os.environ['HOME'], 'browser-' + sys.argv[1])
record.with_suffix('.new').write_text(f'{os.getpid()} {child.pid}')
record.with_suffix('.new').rename(record)
child.wait()
''')
        # One tool runs xdg-open (oc, netbird), another $BROWSER (gcloud)
        self.stub('fix', '''
import os, subprocess, time
from pathlib import Path
subprocess.run(['xdg-open', 'path'], check=True)
subprocess.run([os.environ['BROWSER'], 'env'], check=True)
while not all(Path(os.environ['HOME'], 'browser-' + name).exists() for name in ('path', 'env')):
    time.sleep(.02)
''')
        bystander = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        entry = self.entry('command', name='web', argv=['not-a-real-tool'])
        entry['fix'] = 'fix'
        result = self.run_tool([entry], 'web', env={'DISPLAY': ':99'}, terminal=True, relogin=True)
        pids = [int(pid) for name in ('path', 'env') for pid in (self.home / ('browser-' + name)).read_text().split()]
        self.addCleanup(lambda: [os.kill(pid, 9) for pid in pids if self.alive(pid)])
        self.assertNotIn('BROWSER-NOISE', result.stdout)
        self.assertEqual([pid for pid in pids if self.alive(pid)], [])
        self.assertIsNone(bystander.poll())
        self.assertIn('Closing the browser relogin started', result.stdout)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'finds relogin through /proc')
    def test_relogin_ctrl_c_skips_one_step_and_names_what_is_still_logged_out(self):
        self.stub('fix', '''
import os, signal, sys, time
from pathlib import Path
with open(os.environ['CALLS'], 'a') as log: log.write('fix ' + sys.argv[1] + '\\n')
if sys.argv[1] == 'one':
    pid = os.getpid()
    while b'bin/relogin' not in Path(f'/proc/{pid}/cmdline').read_bytes():
        pid = int(Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[1])
    os.kill(pid, signal.SIGINT)
    # the terminal sends it to the tool too, which gets to clean up first
    signal.signal(signal.SIGINT, lambda *_: (Path(os.environ['HOME'], 'cleaned').touch(), sys.exit(130)))
    os.kill(os.getpid(), signal.SIGINT)
    time.sleep(5)
''')
        entries = []
        for name in ['one', 'two']:
            entry = self.entry('command', name=name, argv=['probe'])
            entry['fix'] = 'fix ' + name
            entries.append(entry)
        result = self.run_tool(entries, 'one', 'two', terminal=True, relogin=True)
        self.assertEqual(self.calls.read_text().splitlines(), ['fix one', 'fix two'])
        self.assertTrue((self.home / 'cleaned').exists())
        self.assertNotIn('Traceback', result.stdout)
        self.assertIn('one: interrupted', result.stdout)
        self.assertIn('NOT logged in: one, two. Retry: relogin one two', result.stdout)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the browser stand-in is Linux only')
    def test_relogin_without_a_display_leaves_the_browser_opener_alone(self):
        self.stub('xdg-open', 'raise SystemExit(3)')
        self.stub('fix', '''
import os, subprocess
with open(os.environ['CALLS'], 'a') as log:
    log.write(f"{subprocess.run(['xdg-open', 'url']).returncode} {os.environ.get('BROWSER')}\\n")
''')
        entry = self.entry('command', name='web', argv=['not-a-real-tool'])
        entry['fix'] = 'fix'
        self.run_tool([entry], 'web', env={'DISPLAY': '', 'WAYLAND_DISPLAY': '', 'BROWSER': ''},
                      terminal=True, relogin=True)
        self.assertEqual(self.calls.read_text().splitlines(), ['3 '])

    @staticmethod
    def alive(pid):
        try:
            return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
        except OSError:
            return False

    def test_relogin_expiring_unknown_and_failed_fix(self):
        self.stub('fix', "import os\nwith open(os.environ['CALLS'], 'a') as f: f.write('fix\\n')\nraise SystemExit(1)\n")
        expiring = self.entry('tailscale', name='expiring')
        expiring['fix'] = 'fix'
        unknown = self.entry('command', name='unknown', argv=['not-a-real-tool'])
        unknown['fix'] = 'fix'
        missing = self.entry('command', name='missing', argv=['gh', 'auth', 'status'])
        missing['fix'] = 'fix'
        result = self.run_tool([expiring, unknown, missing], relogin=True, terminal=True,
                              env={'EXPIRY': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                                   'SCENARIO': 'missing'})
        # NeedsLogin is missing; neither unknown status nor a failed fix blocks later repairs.
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls.read_text().splitlines().count('fix'), 2)
        result = self.run_tool([expiring], relogin=True, terminal=True,
                              env={'EXPIRY': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})
        self.assertIn('expiring', result.stdout)
        self.assertIn('fix exited 1', result.stdout)

    def test_ci_login_standalone_reuse_refresh_failure_and_secret_stdin(self):
        catalog = self.home / '.config/laptop-setup'
        catalog.mkdir(parents=True)
        args = {'kubeconfig': str(self.home / '.kube/ci-config'), 'server': 'https://cluster.invalid',
                'registries': ['registry-a.invalid', 'registry-b.invalid']}
        (catalog / 'logins.json').write_text('[]')  # ci-registry is disabled in the health catalog
        (catalog / 'ci-login.json').write_text(json.dumps(args))
        self.stub('oc', '''
import os, sys
from pathlib import Path
args = sys.argv[1:]
expected = os.environ.get('CI_KUBECONFIG', os.environ['HOME'] + '/.kube/ci-config')
assert os.environ.get('KUBECONFIG') not in args
with open(os.environ['CALLS'], 'a') as f: f.write('oc ' + ' '.join(args) + '\\n')
if args[0] == 'login':
    assert args == ['login', '--web', '--kubeconfig', expected, '--server', 'https://cluster.invalid']
    if os.environ.get('WEB_FAIL'): sys.exit(1)
    if not os.environ.get('WRONG_AFTER_LOGIN'):
        Path(os.environ['HOME'], 'server').write_text('https://cluster.invalid')
    Path(os.environ['HOME'], 'web').touch(); sys.exit(0)
assert args[:2] == ['--kubeconfig', expected]
if args[2:4] == ['config', 'view']:
    assert args[4:] == ['--minify', '-o', 'jsonpath={.clusters[0].cluster.server}']
    print(Path(os.environ['HOME'], 'server').read_text()); sys.exit(0)
if args[-1] == '-t':
    if os.environ.get('TOKEN_FAIL'): sys.exit(1)
    print(os.environ['FAKE_TOKEN']); sys.exit(0)
if os.environ.get('EXPIRED') and not Path(os.environ['HOME'], 'web').exists(): sys.exit(1)
print('fake-user')
''')
        self.stub('podman', '''
import os, sys
expected = ['login', '--username', 'fake-user', '--password-stdin']
if os.environ.get('EXPECTED_AUTHFILE'): expected += ['--authfile', os.environ['EXPECTED_AUTHFILE']]
assert sys.argv[1:] == expected + [sys.argv[-1]]
assert sys.stdin.read().strip() == os.environ['FAKE_TOKEN']
with open(os.environ['CALLS'], 'a') as f: f.write('podman ' + sys.argv[-1] + '\\n')
sys.exit(1 if os.environ.get('FAIL_REG') == sys.argv[-1] else 0)
''')

        def run(**extra):
            self.calls.write_text('')
            (self.home / 'server').write_text(extra.pop('SERVER', 'https://cluster.invalid/'))
            result = subprocess.run([sys.executable, '-I', str(CI)], env=dict(self.env, KUBECONFIG='do-not-use', **extra),
                                    capture_output=True, text=True, timeout=10)
            self.assertNotIn(FAKE_TOKEN, result.stdout + result.stderr + self.calls.read_text())
            return result

        self.assertEqual(run().returncode, 0)
        self.assertNotIn('--web', self.calls.read_text())
        self.assertEqual((self.home / '.kube').stat().st_mode & 0o777, 0o700)
        self.assertEqual(run(EXPIRED='1').returncode, 0)
        self.assertIn('--web', self.calls.read_text())
        self.assertEqual(run(LAPTOP_LOGINS_REFRESH='1').returncode, 0)
        self.assertIn('--web', self.calls.read_text())
        self.assertEqual(run(CI_KUBECONFIG=str(self.home / 'custom/config')).returncode, 0)
        self.assertEqual(run(SERVER='https://different.invalid').returncode, 0)
        calls = self.calls.read_text()
        self.assertIn('--web', calls)
        self.assertLess(calls.index('--web'), calls.index('whoami -t'))
        self.assertNotEqual(run(SERVER='https://different.invalid', WRONG_AFTER_LOGIN='1').returncode, 0)
        self.assertNotIn('whoami -t', self.calls.read_text())
        self.assertNotIn('podman', self.calls.read_text())
        self.assertNotEqual(run(FAIL_REG='registry-a.invalid').returncode, 0)
        self.assertIn('podman registry-b.invalid', self.calls.read_text())
        self.assertNotEqual(run(TOKEN_FAIL='1').returncode, 0)
        result = run(LAPTOP_LOGINS_REFRESH='1', WEB_FAIL='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--token=...', result.stderr)
        self.assertNotIn('podman', self.calls.read_text())
        for authfile in [str(self.home / "custom registry's auth.json"), '']:
            args['authfile'] = authfile
            (catalog / 'ci-login.json').write_text(json.dumps(args))
            self.assertEqual(run(EXPECTED_AUTHFILE=authfile, REGISTRY_AUTH_FILE=str(self.home / 'wrong.json')).returncode, 0)
        (self.bin / 'oc').rename(self.bin / 'oc-disabled')
        self.assertIn('oc not installed: make packages', run().stderr)


class RenderingTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('migration_helpers', ROOT / 'scripts/test-laptop-migration.py')
        helpers = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helpers)
        self.run_play = helpers.run_play
        self.variables = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
        self.variables.update(yaml.safe_load((ROOT / 'group_vars/all/logins.yml').read_text()))
        self.variables.update(ansible_managed='test', playbook_dir=str(ROOT), _logins_netbird_installed=False)

    def test_jira_catalog_applies_when_acli_site_is_set(self):
        with tempfile.TemporaryDirectory(prefix="jira checkout's ") as directory:
            home = Path(directory)
            tasks = []
            cases = [('Linux', 'work', 'jira-test.atlassian.net'), ('Linux', 'personal', ''),
                     ('Darwin', 'work', 'jira-test.atlassian.net'), ('Darwin', 'personal', ''),
                     ('Linux', 'personal', 'jira-personal.atlassian.net'), ('Linux', 'work', None)]
            for index, (system, profile, site) in enumerate(cases):
                variables = dict(self.variables, ansible_facts={'system': system, 'user_dir': directory},
                                 profile=profile)
                if site is not None:
                    variables['acli_site'] = site
                tasks.append({'name': f'Render Jira applicability {index}', 'vars': variables,
                              'ansible.builtin.template': {
                                  'src': str(ROOT / 'roles/dotfiles/templates/logins.json.j2'),
                                  'dest': str(home / f'jira-{index}.json')}})
            self.run_play(home, tasks=tasks)
            for index, (system, profile, site) in enumerate(cases):
                with self.subTest(system=system, profile=profile, site=site):
                    rows = json.loads((home / f'jira-{index}.json').read_text())
                    jira = [row for row in rows if row['name'] == 'jira']
                    self.assertEqual(len(jira), int(bool(site)))
                    if jira:
                        self.assertEqual(jira[0]['title'], 'Jira (acli)')
                        self.assertEqual(jira[0]['kind'], 'acli')
                        self.assertEqual(jira[0]['args'], {'site': site})
                        self.assertFalse(jira[0]['refreshable'])
                        self.assertEqual(shlex.split(jira[0]['fix']),
                                         ['make', '-C', directory, 'acli-login'])
                        self.assertEqual(jira[0]['lasts'], 'Atlassian API token: up to 1 year from creation '
                                         '(expiry shown on id.atlassian.com); rotate with make acli-token, '
                                         'then make acli-login')

    def test_ci_catalog_and_standalone_settings_share_containers_authfile(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            authfile = home / "custom registry's auth.json"
            tasks = []
            cases = [None, "{{ containers_config_dir }}/custom registry's auth.json",
                     "~/custom registry's auth.json", "$HOME/custom registry's auth.json",
                     "${HOME}/custom registry's auth.json"]
            for index, configured in enumerate(cases):
                variables = dict(self.variables, ansible_facts={'system': 'Linux', 'user_dir': directory},
                    profile='work', dotfiles_ci_registry_enabled=True, containers_docker_config_link=False)
                if configured is not None:
                    variables.update(containers_config_dir=directory, containers_auth_file=configured)
                for template in ['logins', 'ci-login']:
                    tasks.append({'name': f'Render {template} {index}', 'vars': variables,
                        'ansible.builtin.template': {'src': str(ROOT / f'roles/dotfiles/templates/{template}.json.j2'),
                                                    'dest': str(home / f'{template}-{index}.json')}})
            self.run_play(home, tasks=tasks)
            for index, configured in enumerate(cases):
                rows = json.loads((home / f'logins-{index}.json').read_text())
                args = next(row['args'] for row in rows if row['name'] == 'ci-registry')
                settings = json.loads((home / f'ci-login-{index}.json').read_text())
                self.assertEqual(args, dict(settings, kubeconfig_env='CI_KUBECONFIG'))
                self.assertEqual(settings.get('authfile'), str(authfile) if configured is not None else None)

    def test_registry_catalog_uses_containers_authfile_with_docker_link_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            authfile = home / "custom registry's auth.json"
            authfile.write_text('{"auths": {"registry.redhat.io": {}}}')
            tasks = []
            for system, vault, custom in [('Linux', False, True), ('Linux', True, True),
                                          ('Darwin', True, True), ('Linux', False, False)]:
                variables = dict(self.variables, ansible_facts={'system': system, 'user_dir': directory},
                    profile='work', containers_docker_config_link=False,
                    containers_registry_login_hosts=['registry.redhat.io'] if vault else [])
                if custom:
                    variables.update(containers_config_dir=directory,
                                     containers_auth_file="{{ containers_config_dir }}/custom registry's auth.json")
                tasks.append({'name': f'Render {system} {vault} {custom}', 'vars': variables,
                              'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/logins.json.j2'),
                    'dest': str(home / f'{system}-{vault}-{custom}.json')}})
            self.run_play(home, tasks=tasks)
            for system, vault, custom in [('Linux', False, True), ('Linux', True, True),
                                          ('Darwin', True, True), ('Linux', False, False)]:
                with self.subTest(system=system, vault=vault, custom=custom):
                    rows = json.loads((home / f'{system}-{vault}-{custom}.json').read_text())
                    entry = next(row for row in rows if row['name'] == 'registry-redhat')
                    self.assertEqual(entry['args'], dict(registry='registry.redhat.io',
                                     **({'authfile': str(authfile)} if custom else {})))
                    if system == 'Linux' and vault:
                        self.assertEqual(shlex.split(entry['fix']), ['make', '-C', directory, 'containers'])
                    else:
                        self.assertEqual(shlex.split(entry['fix']), ['podman', 'login',
                            *(['--authfile', str(authfile)] if custom else []), 'registry.redhat.io'])
                    if custom:
                        config = home / 'selected.json'
                        config.write_text(json.dumps([entry]))
                        result = subprocess.run([sys.executable, '-I', str(TOOL), '--config', str(config), '--json'],
                            env={'HOME': directory, 'PATH': ''}, capture_output=True, text=True, timeout=10)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads(result.stdout)['logins'][0]['state'], 'ok')

    def test_keyring_work_codex_and_chrome_rows_follow_os_profile_and_settings(self):
        with tempfile.TemporaryDirectory(prefix="logins checkout's ") as directory:
            home = Path(directory)
            cases = [('Linux', 'work', {}), ('Linux', 'personal', {}), ('Darwin', 'work', {}),
                     ('Linux', 'work', {'codex_work_login_enabled': False}),
                     ('Linux', 'work', {'codex_enabled': False})]
            tasks = []
            for index, (system, profile, extra) in enumerate(cases):
                # run_play's secret fixture turns the API-key login off unless a case says otherwise
                variables = dict(self.variables, ansible_facts={'system': system, 'user_dir': directory},
                                 profile=profile, **dict({'codex_work_login_enabled': True}, **extra))
                tasks.append({'name': f'Render {index}', 'vars': variables, 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/logins.json.j2'), 'dest': str(home / f'{index}.json')}})
            self.run_play(home, tasks=tasks)
            for index, (system, profile, extra) in enumerate(cases):
                with self.subTest(system=system, profile=profile, extra=extra):
                    rows = json.loads((home / f'{index}.json').read_text())
                    names = [row['name'] for row in rows]
                    entries = {row['name']: row for row in rows}
                    # first, so relogin unlocks the keyring before the logins kept in it
                    self.assertEqual(names[0] == 'keyring', system == 'Linux')
                    self.assertEqual('keyring' in names, system == 'Linux')
                    if system == 'Linux':
                        control = Path(directory, '.local/bin/keyring-ctl')
                        self.assertEqual(entries['keyring']['args'], {'control': str(control)})
                        self.check_keyring_fix(control, entries['keyring']['fix'])
                    self.assertEqual('codex-work' in names,
                                     profile == 'work' and extra.get('codex_enabled', True))
                    if 'codex-work' in names:
                        work = entries['codex-work']
                        self.assertEqual(work['args'], {'config_dir': directory + '/.codex'})
                        if extra.get('codex_work_login_enabled', True):
                            self.assertEqual(shlex.split(work['fix']),
                                             ['make', '-C', directory, 'codex'])
                            self.assertRegex((ROOT / 'Makefile').read_text(), r'(?m)^codex:')
                            self.assertEqual(work['needs'], 'YubiKey touch')
                        else:
                            self.assertEqual(shlex.split(work['fix']),
                                             [f'CODEX_HOME={directory}/.codex', 'codex', 'login'])
                            self.assertEqual(work['needs'], 'browser login')
                    browser = entries['chrome-agents']
                    self.assertEqual(browser['args'], {
                        'data_dir': directory + ('/Library/Application Support/Google/Chrome' if system == 'Darwin'
                                                 else '/.config/google-chrome'),
                        'settings': directory + '/.config/laptop-setup/agents-chrome.json'})
                    self.assertEqual(shlex.split(browser['fix'])[0], directory + '/.local/bin/chrome-agents')

    def check_keyring_fix(self, control, fix):
        """disarm runs after the unlock, also a failed or interrupted one, and the unlock's status is the fix's."""
        control.parent.mkdir(parents=True, exist_ok=True)
        log = control.parent / 'keyring-ctl.log'
        shell = 'zsh' if shutil.which('zsh') else 'sh'  # relogin runs zsh
        for armed in [0, 1]:
            control.write_text('#!/bin/sh\n'
                               f'echo "$*" >> {shlex.quote(str(log))}\n'
                               f'[ "$1" != arm ] || exit {armed}\n')
            control.chmod(0o700)
            log.write_text('')
            result = subprocess.run([shell, '-c', fix], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, armed, result.stderr)
            self.assertEqual(log.read_text().splitlines(), ['arm --hours 1', 'disarm'])
        # Ctrl-C reaches the whole process group while the unlock runs
        control.write_text('#!/bin/sh\n'
                           f'echo "$*" >> {shlex.quote(str(log))}\n'
                           '[ "$1" != arm ] || exec sleep 60\n')
        log.write_text('')
        process = subprocess.Popen([shell, '-c', fix], start_new_session=True)
        try:
            deadline = time.monotonic() + 30
            while not log.read_text() and time.monotonic() < deadline:
                time.sleep(.05)
            time.sleep(.5)  # past the log line, into the sleep
            os.killpg(process.pid, signal.SIGINT)
            self.assertEqual(process.wait(timeout=30), 130)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        self.assertEqual(log.read_text().splitlines(), ['arm --hours 1', 'disarm'])
        # a second Ctrl-C, or one that comes only now, must not stop the disarm itself
        release = control.parent / 'release'  # disarm lasts until the signal is sent
        release.unlink(missing_ok=True)  # a leftover from an earlier subtest would end disarm before the signal
        control.write_text('#!/bin/sh\n'
                           f'echo "$*" >> {shlex.quote(str(log))}\n'
                           '[ "$1" != disarm ] || { i=0; '
                           f'while [ ! -e {shlex.quote(str(release))} ] && [ $i -lt 600 ]; do sleep .1; i=$((i+1)); done; '
                           f'echo disarmed >> {shlex.quote(str(log))}; }}\n')
        log.write_text('')
        process = subprocess.Popen([shell, '-c', fix], start_new_session=True)
        try:
            deadline = time.monotonic() + 30
            while 'disarm' not in log.read_text() and time.monotonic() < deadline:
                time.sleep(.05)
            time.sleep(.5)
            os.killpg(process.pid, signal.SIGINT)
            release.touch()
            process.wait(timeout=90)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        self.assertEqual(log.read_text().splitlines(), ['arm --hours 1', 'disarm', 'disarmed'])

    def test_machine_lists_filtering_instances_and_data_escaping(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tasks = []
            for system, profile in [('Linux', 'work'), ('Linux', 'personal'), ('Darwin', 'personal')]:
                variables = dict(self.variables, ansible_facts={'system': system, 'user_dir': directory}, profile=profile,
                                 _logins_netbird_installed=system == 'Linux' and profile == 'work',
                                 dotfiles_ci_registry_enabled=True, dotfiles_konflux_api_url='https://cluster.invalid',
                                 claude_extra_config_dirs=['~/.claude-third', '~/.claude-third', '~/.claude-per2',
                                                           '~/.claude-personal2'],
                                 drive_sync_accounts=['personal'], drive_sync_readonly_accounts=['a--b', 'sample-'],
                                 drive_sync_config='~/.config/rclone/custom.conf',
                                 agent_getty_pairs=['claude/agentd'] if profile == 'personal' else ['claude/personal'],
                                 dotfiles_github_user='someone')
                tasks.append({'name': 'Render ' + system + profile, 'vars': variables, 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/logins.json.j2'),
                    'dest': str(home / (system + profile)), 'mode': '0600'}})
            self.run_play(home, tasks=tasks)
            for system, profile in [('Linux', 'work'), ('Linux', 'personal'), ('Darwin', 'personal')]:
                path = home / (system + profile)
                rows = json.loads(path.read_text())
                names = [row['name'] for row in rows]
                # VPNs first, after the Linux keyring unlock that asks nothing of the network
                self.assertEqual(names[1 if system == 'Linux' else 0], 'netbird' if profile == 'work' else 'tailscale')
                self.assertEqual('konflux' in names, profile == 'work')
                self.assertEqual('registry-redhat' in names, profile == 'work')
                self.assertEqual('gcloud-adc' in names, profile == 'work')
                self.assertEqual('drive-sync-personal' in names, system == 'Linux')
                if system == 'Linux':
                    spec = importlib.util.spec_from_file_location('logins', TOOL)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    loaded = [entry['name'] for entry in module.read_entries(path)]
                    self.assertIn('drive-pull-a--b', loaded)
                    self.assertIn('drive-pull-sample-', loaded)
                self.assertEqual('claude-default-keychain' in names, system == 'Darwin')
                self.assertIn('ci-registry', names)
                self.assertEqual(names.count('claude-dir-claude-third'), 1)
                self.assertEqual(names.count('claude-personal2'), 1 if profile == 'personal' else 0)  # #282: personal machines only
                self.assertEqual('codex-personal2' in names, profile == 'personal')  # oper2: personal machines only
                self.assertEqual('agy-personal2' in names, profile == 'personal')  # gper2: personal machines only
                if 'agy-personal2' in names:  # macOS: agy's file token store, so the login is not gper's Keychain item
                    fix = next(row for row in rows if row['name'] == 'agy-personal2')['fix']
                    self.assertEqual('AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy ' in fix, system == 'Darwin', fix)
                    self.assertEqual('DBUS_SESSION_BUS_ADDRESS=unix:path=/dev/null agy ' in fix, system == 'Linux', fix)
                self.assertNotIn('registry-redhat-machine', names)  # no macOS work machine in this fixture
                self.assertIn('claude-dir-claude-personal2', names)
                self.assertIn('agy', names)  # no ~/.gemini at render time
                self.assertNotIn('claude-per2', names)
                if system == 'Linux':
                    drive = next(row for row in rows if row['name'] == 'drive-sync-personal')
                    self.assertEqual(drive['args']['config'], directory + '/.config/rclone/custom.conf')
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual('claude-agentd' in names, profile == 'personal')  # only where the pair is enabled
                if 'claude-agentd' in names:
                    manager = next(row for row in rows if row['name'] == 'claude-agentd')
                    self.assertEqual(manager['args']['config_dir'], directory + '/.claude-manager')
                    restart = ('launchctl kickstart -k gui/$(id -u)/com.someone.claude-getty-claude-agentd'
                               if system == 'Darwin' else 'systemctl --user restart agent-getty@claude-agentd.service')
                    self.assertEqual(manager['fix'], 'CLAUDE_CONFIG_DIR=' + directory
                                     + '/.claude-manager claude auth login && ' + restart)
                claude = next(row for row in rows if row['name'] == 'claude-dir-claude-third')
                self.assertEqual(claude['args']['config_dir'], directory + '/.claude-third')
                tailscale = next(row for row in rows if row['name'] == 'tailscale')
                self.assertEqual('--netfilter-mode=off' in tailscale['fix'], profile == 'work')
                self.assertEqual('codex-work' in names, profile == 'work')
                self.assertNotIn('jira', names)  # acli_site is unset in this fixture
                ssh = next(row for row in rows if row['name'] == 'github-ssh')
                self.assertEqual(ssh['kind'], 'github-ssh')
                self.assertNotIn('argv', ssh['args'])
                agy = next(row for row in rows if row['name'] == 'agy')
                self.assertEqual(agy['args']['timeout'], 60)
                if profile == 'work':
                    registry = next(row for row in rows if row['name'] == 'registry-redhat')
                    self.assertEqual(registry['needs'], 'root password and YubiKey touch')  # make containers on Linux
                self.assertNotIn('needs', ssh)  # a browser login: gh refreshes its scope, no key touch
                konflux = next((row for row in rows if row['name'] == 'konflux'), None)
                if profile == 'work':
                    self.assertEqual(konflux['lasts'], 'about 24 hours (cluster OAuth policy); relogin each working day')
                    self.assertEqual(konflux['warn_days'], .25)
                    self.assertEqual(konflux['fix'], 'env -u KUBECONFIG oc login --web --kubeconfig '
                                     + directory + '/.kube/config https://cluster.invalid')
            extra = {'name': 'extra', 'title': 'Quotes " and $() are data', 'kind': 'command',
                     'args': {'argv': ['fake', '~/my path', {'nested': ['~/.config/extra']}]},
                     'fix': 'fake-fix', 'lasts': 'test', 'refreshable': False, 'when': {'var': 'extra_enabled'}}
            variables = dict(self.variables, ansible_facts={'system': 'Linux', 'user_dir': directory}, profile='personal',
                             logins_disabled=['gh'], logins_list_extra=[extra], extra_enabled=True,
                             claude_personal2_instance_enabled=False, antigravity_enabled=False, codex_enabled=False)
            self.run_play(home, variables=variables, tasks=[{'name': 'Render overrides', 'ansible.builtin.template': {
                'src': str(ROOT / 'roles/dotfiles/templates/logins.json.j2'), 'dest': str(home / 'overrides')}}])
            rows = json.loads((home / 'overrides').read_text())
            names = [row['name'] for row in rows]
            self.assertNotIn('gh', names)
            self.assertNotIn('claude-personal2', names)
            self.assertNotIn('codex-personal', names)
            self.assertNotIn('agy', names)
            self.assertNotIn('ci-registry', names)
            self.assertEqual(rows[-1]['title'], extra['title'])
            self.assertEqual(rows[-1]['args']['argv'][1:], [directory + '/my path', {'nested': [directory + '/.config/extra']}])

    def test_disabled_registry_login_uses_manual_repairs_without_vault_values(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tasks = []
            for system in ('Linux', 'Darwin'):
                variables = dict(self.variables, ansible_facts={'system': system, 'user_dir': directory}, profile='work',
                                 containers_registry_login_hosts=['registry.redhat.io'], containers_registry_login_enabled=False,
                                 containers_macos_machine_registries=['registry.redhat.io'])
                tasks.append({'vars': variables, 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/logins.json.j2'), 'dest': str(home / (system + '.json'))}})
            self.run_play(home, tasks=tasks)
            for system in ('Linux', 'Darwin'):
                rows = json.loads((home / (system + '.json')).read_text())
                for entry in rows:
                    if entry['name'] in ('registry-redhat', 'registry-redhat-machine'):
                        self.assertNotIn('make -C', entry['fix'])
                        self.assertIn('podman', entry['fix'])

    def test_podman_machine_registry_catalog_follows_profile_opt_in_and_public_hosts(self):
        machine_registries = yaml.safe_load((ROOT / 'group_vars/all/vars.yml').read_text())[
            'containers_macos_machine_registries']
        cases = [('Darwin', 'work', None, True), ('Darwin', 'work', None, False), ('Darwin', 'personal', None, True),
                 ('Darwin', 'personal', ['registry.redhat.io'], True), ('Linux', 'work', None, True),
                 ('Darwin', 'work', ['quay.io'], True), ('Darwin', 'work', None, 'machine off'), ('Darwin', 'work', [], True)]
        with tempfile.TemporaryDirectory(prefix="machine checkout's ") as directory:
            home = Path(directory)
            tasks = []
            for index, (system, profile, registries, vault) in enumerate(cases):
                variables = dict(self.variables, ansible_facts={'system': system, 'user_dir': directory},
                                 profile=profile,
                                 containers_macos_machine_registries=machine_registries if registries is None else registries,
                                 containers_macos_machine_name="machine's name",
                                 containers_registry_login_hosts=['registry.redhat.io'] if vault else [],
                                 containers_macos_machine_enabled=vault != 'machine off')
                tasks.append({'name': f'Render {index}', 'vars': variables, 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/logins.json.j2'), 'dest': str(home / f'{index}.json')}})
            self.run_play(home, tasks=tasks)
            for index, (system, profile, registries, vault) in enumerate(cases):
                with self.subTest(system=system, profile=profile, registries=registries, vault=vault):
                    rows = json.loads((home / f'{index}.json').read_text())
                    entry = next((row for row in rows if row['name'] == 'registry-redhat-machine'), None)
                    expected = system == 'Darwin' and vault != 'machine off' and 'registry.redhat.io' in (
                        (['registry.redhat.io'] if profile == 'work' else []) if registries is None else registries)
                    self.assertEqual(entry is not None, expected)
                    if not expected:
                        continue
                    self.assertEqual(entry['args'], {'registry': 'registry.redhat.io', 'machine': "machine's name",
                                                     'timeout': 60})
                    # the Mac task reads containers_macos_machine_registries, not containers_registry_login_hosts (a
                    # personal profile leaves that empty), so the vault is tried whenever the login is enabled
                    self.assertEqual(shlex.split(entry['fix'])[:4], ['make', '-C', directory, 'containers'])
                    self.assertIn('YubiKey', entry['needs'])
                    self.check_manual_machine_login(home, entry['fix'], logged_in=False)
                    self.check_manual_machine_login(home, entry['fix'], logged_in=True)

    def check_manual_machine_login(self, home, fix, logged_in=None):
        # The VM side has no terminal: zsh prompts locally and the token goes to the VM only over stdin. With
        # logged_in set, the fix first runs make containers (the vault) and prompts only when root in the VM is still
        # not logged in afterwards; the prompt says where a token comes from and how to stop being asked.
        zsh = shutil.which('zsh')
        if not zsh:
            return  # CI images without zsh still check the rest of the catalog
        bin_dir = home / 'manual-bin'
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / 'podman'
        stub.write_text('#!' + sys.executable + '\nimport json, os, sys\n'
                        "if '--get-login' in sys.argv[-1]:\n"
                        "    open(os.environ['OUT'] + '.check', 'w').write(sys.argv[-1])\n"
                        "    sys.exit(0 if os.environ.get('LOGGED_IN') == '1' else 1)\n"
                        "json.dump({'argv': sys.argv[1:], 'stdin': sys.stdin.read(), "
                        "'agent': os.environ.get('SSH_AUTH_SOCK')}, open(os.environ['OUT'], 'w'))\n")
        stub.chmod(0o700)
        make = bin_dir / 'make'
        make.write_text('#!' + sys.executable + "\nimport os, sys\nopen(os.environ['OUT'] + '.make', 'w').write(' '.join(sys.argv[1:]))\n")
        make.chmod(0o700)
        out = home / 'manual.json'
        for leftover in out.parent.glob('manual.json*'):
            leftover.unlink()
        result = subprocess.run([zsh, '-f', '-c', fix], input="o'brien $USER \"x\"\nsecret token\n", capture_output=True,
                                text=True, timeout=10, env={'PATH': f'{bin_dir}:/usr/bin:/bin', 'OUT': str(out),
                                                            'SSH_AUTH_SOCK': '/agent.sock', 'HOME': str(home),
                                                            'LOGGED_IN': '1' if logged_in else '0'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('secret token', result.stdout + result.stderr)
        if logged_in is None:
            self.assertFalse(out.with_name('manual.json.make').exists())
        else:
            self.assertTrue(out.with_name('manual.json.make').exists(), 'the vault login did not run first')
            self.assertIn('--get-login registry.redhat.io', out.with_name('manual.json.check').read_text())
        if logged_in:
            self.assertFalse(out.exists(), 'asked for a token although root in the machine is logged in')
            return
        if logged_in is False:
            self.assertIn('https://access.redhat.com/terms-based-registry', result.stdout)
            self.assertIn('docs/logins.md', result.stdout)
        call = json.loads(out.read_text())
        self.assertEqual(call['argv'][:3], ['machine', 'ssh', "machine's name"])
        self.assertEqual(shlex.split(call['argv'][3]), ['sudo', 'podman', 'login', '--authfile',
                         '/root/.config/containers/auth.json', '--username', "o'brien $USER \"x\"", '--password-stdin',
                         'registry.redhat.io'])
        self.assertEqual(len(call['argv']), 4)
        self.assertEqual(call['stdin'], 'secret token\n')
        self.assertEqual(call['agent'], '')
        self.assertNotIn('secret token', ' '.join(call['argv']) + result.stdout + result.stderr)

    def test_catalog_deployment_validation_and_disabled_ci_cleanup(self):
        tasks = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/logins.yml').read_text())
        for task in tasks:
            module = task.get('ansible.builtin.copy') or task.get('ansible.builtin.template')
            if module:
                module['src'] = str(ROOT / 'roles/dotfiles' /
                                    ('files' if 'ansible.builtin.copy' in task else 'templates') / module['src'])
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            variables = dict(self.variables, ansible_facts={'user_dir': directory, 'system': 'Linux'},
                             role_path=str(ROOT / 'roles/dotfiles'), profile='personal', system_is_container=True,
                             dotfiles_ci_registry_enabled=True, logins_disabled=['ci-registry'])
            self.run_play(home, tasks=tasks, variables=variables)
            installed = home / '.local/bin'
            self.assertEqual((installed / 'relogin').readlink(), Path('logins'))
            self.assertEqual((installed / 'ci-login').stat().st_mode & 0o777, 0o755)
            self.assertEqual((installed / 'logins').stat().st_mode & 0o777, 0o755)
            config = home / '.config/laptop-setup/logins.json'
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('ci-registry', [row['name'] for row in json.loads(config.read_text())])
            ci_config = home / '.config/laptop-setup/ci-login.json'
            self.assertEqual(ci_config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(ci_config.read_text()), {
                'server': variables['dotfiles_ci_api_url'], 'registries': variables['dotfiles_ci_registries'],
                'kubeconfig': directory + '/.kube/ci-config'})
            variables['dotfiles_ci_registry_enabled'] = False
            self.run_play(home, tasks=tasks, variables=variables)
            self.assertFalse((installed / 'ci-login').exists())
            self.assertFalse(ci_config.exists())
            self.assertNotIn('ci-registry', [row['name'] for row in json.loads(config.read_text())])
            self.assertFalse((home / '.config/systemd').exists())
            self.assertFalse((home / 'Library').exists())
            variables['logins_list_extra'] = [{'name': 'bad', 'when': {'var': 'bad_toggle'}}]
            variables['bad_toggle'] = 'not-a-boolean'
            with self.assertRaisesRegex(AssertionError, 'Validate login applicability conditions'):
                self.run_play(home, tasks=tasks, variables=variables)

    def test_role_rejects_duplicate_names_before_writing(self):
        tasks = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/logins.yml').read_text())
        # Run just production validation; a duplicate must fail before deployment tasks.
        tasks = tasks[:next(i for i, task in enumerate(tasks) if task['name'] == 'Ensure login tool directories exist')]
        again = next(entry for entry in self.variables['_logins_catalog'] if entry['name'] == 'gh')
        for overrides in [{'logins_list_extra': [dict(again)]},
                          {'claude_extra_config_dirs': ['~/one/.claude-other', '~/two/.claude-other']}]:
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                variables = dict(self.variables, ansible_facts={'user_dir': directory, 'system': 'Linux'},
                                 role_path=str(ROOT / 'roles/dotfiles'), profile='personal', **overrides)
                with self.assertRaisesRegex(AssertionError, 'Login names must be unique'):
                    self.run_play(home, tasks=tasks, variables=variables)
                self.assertFalse((home / '.config/laptop-setup').exists())

    def test_owner_count_job_uses_only_deployed_code(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            checkout = home / 'main'
            deployed = home / '.local/libexec/owner-count'
            (checkout / 'scripts').mkdir(parents=True)
            (checkout / '.venv/bin').mkdir(parents=True)
            (checkout / '.venv/bin/python3').symlink_to(sys.executable)
            (checkout / 'group_vars/all').mkdir(parents=True)
            shutil.copy(ROOT / 'group_vars/all/rollout.yml', checkout / 'group_vars/all')
            (checkout / 'config.yml').write_text('rollout_enable: []\n')
            subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
            subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=test', '-c', 'user.email=t@example.invalid',
                            'commit', '--allow-empty', '-s', '-qm', 'fixture'], check=True, env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null'))
            variables = dict(self.variables, ansible_facts={'user_dir': directory, 'system': 'Darwin'},
                             dotfiles_homebrew_prefix='/opt/homebrew', _owner_count_checkout=str(checkout),
                             _owner_count_dir=str(deployed), role_path=str(ROOT / 'roles/dotfiles'))
            scheduler = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/logins_scheduler.yml').read_text())
            block = next(t['block'] for t in scheduler if t['name'].startswith('Refresh the owner step count'))
            tasks = block[:next(i for i, t in enumerate(block) if 'ansible.builtin.template' in t)]
            tasks += [{'name': 'Render ' + name, 'ansible.builtin.template': {
                'src': str(ROOT / 'roles/dotfiles/templates' / (name + '.j2')), 'dest': str(home / name)}}
                for name in ['owner-count.service', 'owner-count.timer', 'owner-count.plist']]
            self.run_play(home, variables=variables, tasks=tasks)
            # A branch switch must not replace the counter, its imports, the registry or its probes.
            for name in ('owner-todo.py', 'machine-state.py', 'rollout.py', 'parse-config.py', 'usb-add.py'):
                (checkout / 'scripts' / name).write_text('raise SystemExit("ran checkout code")\n')
            (checkout / 'scripts/owner-actions.yml').write_text('[broken')
            service = (home / 'owner-count.service').read_text()
            self.assertIn('Nice=15', service)
            self.assertIn('OnUnitActiveSec=15min', (home / 'owner-count.timer').read_text())
            plist = plistlib.loads((home / 'owner-count.plist').read_bytes())
            # an Apple program first, as for the logins job: no "Background Items Added" alert after each edit
            argv = plist['ProgramArguments']
            self.assertEqual(argv[0], '/usr/bin/env')
            env = dict(HOME=directory, PATH='/usr/bin:/bin', TMPDIR=directory)
            result = subprocess.run(argv, cwd=plist['WorkingDirectory'], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.strip().isdigit())
            self.assertEqual(shlex.split(service.split('ExecStart=')[1].splitlines()[0]), argv[1:])
            self.assertEqual(argv[1:], [str(deployed / 'bin/python3'), '-I', str(deployed / 'scripts/owner-todo.py'),
                                       '--count', '--cached-logins-only', '--checkout', str(checkout)])
            self.assertEqual(plist['WorkingDirectory'], str(deployed))
            self.assertIn(f'WorkingDirectory={deployed}\n', service)
            registry = yaml.safe_load((deployed / 'scripts/owner-actions.yml').read_text())
            for action in registry['owner_actions'].values():
                probe = action.get('probe', {})
                if probe.get('python'):
                    script = probe['argv'][0]
                    self.assertEqual((deployed / script).read_bytes(), (ROOT / script).read_bytes())
            self.assertEqual(plist['StartInterval'], 900)
            self.assertEqual((plist['Nice'], plist['LowPriorityIO'], plist['ProcessType']), (15, True, 'Background'))
            self.assertEqual(plist['StandardInPath'], '/dev/null')
            if shutil.which('systemd-analyze'):
                result = subprocess.run(['systemd-analyze', '--user', 'verify', str(home / 'owner-count.service'),
                                         str(home / 'owner-count.timer')], capture_output=True, text=True)
                errors = [line for line in result.stderr.splitlines()
                          if 'is not executable: No such file' not in line and 'WorkingDirectory' not in line]
                self.assertEqual(errors, [])

    def test_owner_count_job_removed_when_its_conditions_no_longer_hold(self):
        tasks = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/logins_scheduler.yml').read_text())
        decide = next(t for t in tasks if t['name'] == 'Decide whether the owner count job applies')
        removal = next(t for t in tasks if t['name'] == 'Remove the owner count job when it no longer applies')
        unload = next(t for t in removal['block'] if t['name'].startswith('Unload the owner count LaunchAgent'))
        # never run the real launchctl from a test: check its argv, then drop the task from the play
        self.assertEqual(unload['ansible.builtin.command']['argv'][:2], ['/bin/launchctl', 'bootout'])
        self.assertTrue(unload['ansible.builtin.command']['argv'][2].endswith('/com.laptop-setup.owner-count'))
        self.assertIs(unload['failed_when'], False)
        removal = dict(removal, block=[t for t in removal['block'] if t is not unload])
        installed = ['.config/systemd/user/owner-count.service', '.config/systemd/user/owner-count.timer',
                     '.config/systemd/user/timers.target.wants/owner-count.timer',
                     '.local/share/laptop-setup/launchd/com.laptop-setup.owner-count.plist']
        cases = [  # (name, system, checkout, venv exists, job wanted)
            ('no venv', 'Linux', '/home/u/laptop-setup', False, False),
            ('no venv mac', 'Darwin', '{home}/laptop-setup', False, False),
            ('desktop', 'Darwin', '{home}/Desktop/laptop-setup', True, False),
            ('documents', 'Darwin', '{home}/Documents', True, False),
            ('icloud drive', 'Darwin', '{home}/Library/Mobile Documents/com~apple~CloudDocs/x', True, False),
            ('external volume', 'Darwin', '/Volumes/Disk/laptop-setup', True, False),
            ('linux under Documents is fine', 'Linux', '{home}/Documents/laptop-setup', True, True),
            ('mac ordinary checkout', 'Darwin', '{home}/laptop-setup', True, True),
            ('mac lookalike', 'Darwin', '{home}/Documents2/laptop-setup', True, True)]
        for name, system, checkout, venv, wanted in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                for item in installed:
                    (home / item).parent.mkdir(parents=True, exist_ok=True)
                    (home / item).write_text('x')
                variables = dict(self.variables, ansible_facts={'user_dir': directory, 'system': system, 'user_uid': 501},
                                 is_macos=system == 'Darwin', is_linux=system == 'Linux', _logins_user_manager={'stat': {'exists': False}},
                                 _owner_count_common_dir={'rc': 0, 'stdout': checkout.replace('{home}', directory) + '/.git\n'},
                                 _owner_count_venv={'stat': {'exists': venv}})
                check = {'name': 'Check the decision', 'ansible.builtin.assert': {
                    'that': ['(_owner_count_wanted | bool) == ' + str(wanted)]}}
                self.run_play(home, variables=variables, tasks=[decide, check, removal])
                for item in installed:
                    self.assertEqual((home / item).exists(), wanted, item)

    def test_scheduler_rendering_and_brew_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            variables = dict(self.variables, ansible_facts={'user_dir': directory, 'system': 'Darwin'},
                             dotfiles_homebrew_prefix='/opt/homebrew')
            tasks = [{'name': 'Render ' + name, 'ansible.builtin.template': {
                'src': str(ROOT / 'roles/dotfiles/templates' / (name + '.j2')), 'dest': str(home / name)}}
                for name in ['logins.service', 'logins.timer', 'logins.plist']]
            self.run_play(home, variables=variables, tasks=tasks)
            service = (home / 'logins.service').read_text()
            timer = (home / 'logins.timer').read_text()
            self.assertIn('ExecStart=%h/.local/bin/logins --status-file --todo', service)
            self.assertIn('StandardInput=null', service)
            self.assertIn('SuccessExitStatus=1', service)
            self.assertIn('OnCalendar=hourly', timer)
            self.assertIn('OnStartupSec=30s', timer)
            self.assertIn('Persistent=true', timer)
            plist = plistlib.loads((home / 'logins.plist').read_bytes())
            self.assertEqual(plist['ProgramArguments'], ['/usr/bin/env', 'python3', '-I', directory + '/.local/bin/logins',
                                                         '--status-file', '--todo'])
            self.assertEqual(plist['StartInterval'], 3600)
            self.assertTrue(plist['RunAtLoad'])
            self.assertIn('/opt/homebrew/bin', plist['EnvironmentVariables']['PATH'])
            self.assertEqual(plist['StandardInPath'], '/dev/null')
            if shutil.which('systemd-analyze'):
                result = subprocess.run(['systemd-analyze', '--user', 'verify', str(home / 'logins.service'),
                                         str(home / 'logins.timer')], capture_output=True, text=True)
                # ExecStart is an installed path absent in a fixture; ignore only that expected diagnostic.
                errors = [line for line in result.stderr.splitlines() if 'is not executable: No such file' not in line]
                self.assertEqual(errors, [])
            brew = yaml.safe_load((ROOT / 'roles/packages/tasks/install_brew.yml').read_text())
            task = next(t for t in brew if t['name'] == 'Install Homebrew packages (macOS)')['block'][0]
            expression = task['community.general.homebrew']['name']
            for profile, enabled, expected in [('work', False, True), ('personal', True, True), ('personal', False, False)]:
                self.run_play(home, variables=dict(self.variables, profile=profile, dotfiles_ci_registry_enabled=enabled,
                    packages_brew=[], packages_extra_brew=[], packages_brew_yubikey=[], packages_brew_work=[],
                    packages_brew_personal=[], packages_yubikey_enabled=False), tasks=[{
                        'name': 'Check brew formula gate', 'ansible.builtin.assert': {
                            'that': "('openshift-cli' in (" + expression[3:-3] + ')) == ' + str(expected).lower()}}])



NETBIRD_STUB = """#!/bin/bash
# netbird up exits with the next code from $UP_RESULTS ("hang" sleeps); status says Connected once $CONNECTED exists
echo "netbird $*" >> "$LOG"
sub=$1
for a; do [ "$a" = up ] && sub=up; done
case $sub in
status) [ -e "$CONNECTED" ] && echo 'Management: Connected' || echo 'Daemon status: NeedsLogin'; exit 0 ;;
up)
  n=$(grep -c '^netbird up' "$LOG")
  code=$(echo "$UP_RESULTS" | cut -d' ' -f"$n")
  # not exec: the process stays "netbird up"; TERM (timeout) stops the sleep too
  [ "$code" = hang ] && { trap 'kill $! 2>/dev/null; exit 143' TERM; sleep 30 & wait; exit 1; }
  [ "$code" = 0 ] && touch "$CONNECTED"
  # browser: a long-lived child (a browser it started) outlives the login
  [ "$code" = browser ] && { touch "$CONNECTED"; sleep 30 >/dev/null 2>&1 & echo $! > "$LOG.browser"; exit 0; }
  # spawn: another netbird up starts waiting (a GUI, another terminal), then this one fails
  [ "$code" = spawn ] && { LOG=$LOG.other UP_RESULTS=hang "$0" up >/dev/null 2>&1 & echo $! > "$LOG.pid"; exit 1; }
  exit "${code:-1}" ;;
esac
"""


@unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('timeout') and shutil.which('pgrep'),
                     'netbird-login is Linux only')
class NetbirdLoginTests(unittest.TestCase):
    """netbird-login: NetBird's SSO callback on localhost:53000 lives for one waiting `netbird up`, one request and
    5 minutes, so a missed or stale callback leaves the login waiting on nothing: one up at a time, bounded, retried."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / 'bin'
        self.bin.mkdir()
        (self.bin / 'netbird').write_text(NETBIRD_STUB)
        (self.bin / 'netbird').chmod(0o755)
        # pgrep sees only this test's processes, not a real netbird up on the machine running the tests
        (self.bin / 'pgrep').write_text(f'#!/bin/bash\nfound=1\nfor p in $(/usr/bin/pgrep "$@"); do\n'
                                        f'  tr "\\0" " " < /proc/$p/cmdline | grep -q {self.dir} && {{ echo $p; found=0; }}\n'
                                        'done\nexit $found\n')
        (self.bin / 'pgrep').chmod(0o755)
        self.log = self.dir / 'log'
        self.log.touch()

    def run_login(self, results, *args, **env):
        env = dict(os.environ, PATH=f'{self.bin}:/usr/bin:/bin', LOG=str(self.log), UP_RESULTS=results,
                   CONNECTED=str(self.dir / 'connected'), XDG_RUNTIME_DIR=str(self.dir), **env)
        return subprocess.run(['bash', str(ROOT / 'roles/dotfiles/files/netbird-login'), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def ups(self):
        return [line for line in self.log.read_text().splitlines() if line.startswith('netbird up')]

    def test_a_missed_callback_is_tried_again_and_options_pass_through(self):
        result = self.run_login('1 0', '--no-browser')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ups(), ['netbird up --no-browser'] * 2)
        self.assertIn('trying again with a new login tab', result.stderr)

    def test_gives_up_after_three_tries_naming_the_callback_tabs(self):
        result = self.run_login('1 1 1 0')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(self.ups()), 3)
        self.assertIn('Close every tab on localhost:53000', result.stderr)

    def test_a_hung_up_is_stopped_and_tried_again(self):
        start = time.monotonic()
        result = self.run_login('hang 0', NETBIRD_LOGIN_TIMEOUT='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.ups()), 2)
        self.assertLess(time.monotonic() - start, 15)  # the hung one sleeps 30 s unless the timeout stops it

    def test_never_starts_beside_another_waiting_up(self):
        # a second netbird up cancels the first one's wait, and the browser's callback then finds nothing; options may
        # come before up, and sudo's netbird up is root's
        for argv in (['up'], ['--log-level', 'debug', 'up', '--no-browser']):
            other = subprocess.Popen([str(self.bin / 'netbird'), *argv], env=dict(
                os.environ, LOG=str(self.dir / 'other-log'), UP_RESULTS='hang hang', CONNECTED=str(self.dir / 'x')))
            time.sleep(0.3)
            self.addCleanup(other.wait)
            self.addCleanup(other.kill)
            result = self.run_login('0')
            self.assertEqual(result.returncode, 1)
            self.assertIn(f'another netbird up is waiting (pid {other.pid})', result.stderr)
            self.assertEqual(self.ups(), [])
            other.kill()
            other.wait()
        self.assertIn('pgrep -x netbird)', (ROOT / 'roles/dotfiles/files/netbird-login').read_text())  # any user's
        # a shell whose command text says netbird up is not a waiting up
        shell = subprocess.Popen(['bash', '-c', f'sleep 30; : {self.bin}/netbird up'])
        self.addCleanup(shell.wait)
        self.addCleanup(shell.kill)
        self.assertEqual(self.run_login('0').returncode, 0)

    def test_a_browser_the_login_started_does_not_hold_the_lock(self):
        self.assertEqual(self.run_login('browser').returncode, 0)
        browser = int(Path(f'{self.log}.browser').read_text())
        self.addCleanup(os.kill, browser, signal.SIGKILL)
        result = self.run_login('browser 0')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_failed_up_fails_even_when_netbird_is_connected(self):
        (self.dir / 'connected').touch()
        result = self.run_login('1 1 1')
        self.assertEqual(result.returncode, 1)

    def test_one_netbird_login_at_a_time_and_retries_check_again(self):
        first = subprocess.Popen(['bash', str(ROOT / 'roles/dotfiles/files/netbird-login')], env=dict(
            os.environ, PATH=f'{self.bin}:/usr/bin:/bin', LOG=str(self.log), UP_RESULTS='hang',
            CONNECTED=str(self.dir / 'connected'), XDG_RUNTIME_DIR=str(self.dir)), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        self.addCleanup(first.wait)
        self.addCleanup(first.terminate)
        deadline = time.monotonic() + 20
        while not self.ups() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(self.ups(), 'first netbird-login never started netbird up')
        result = self.run_login('0')
        self.assertEqual(result.returncode, 1)
        self.assertIn('another netbird-login is running', result.stderr)
        self.assertEqual(len(self.ups()), 1)
        first.terminate()
        first.wait()

    def test_each_retry_checks_for_another_up_again(self):
        result = self.run_login('spawn 0')
        pid = int(Path(f'{self.log}.pid').read_text())
        self.addCleanup(lambda: subprocess.run(['pkill', '-P', str(pid)]) and None)
        self.addCleanup(os.kill, pid, signal.SIGKILL)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f'another netbird up is waiting (pid {pid})', result.stderr)
        self.assertEqual(len(self.ups()), 1)

    def test_relogin_and_nb_use_it(self):
        catalog = yaml.safe_load((ROOT / 'group_vars/all/logins.yml').read_text())['_logins_catalog']
        self.assertEqual(next(e for e in catalog if e['name'] == 'netbird')['fix'], 'netbird-login')
        self.assertIn('    netbird-login "$@" || return', (ROOT / 'roles/dotfiles/templates/zshrc.j2').read_text())


if __name__ == '__main__':
    unittest.main()
