#!/usr/bin/env python3
"""Browser control for agents (roles/claude/tasks/browser.yml): the playwright-cli install, lock and policy wrapper,
the Claude in Chrome opt-in seed (files/claude-json-seed.py) and the drift helper (files/browser-guard.py)."""
from pathlib import Path
import base64
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

import jinja2
import yaml

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / 'roles/claude/tasks/browser.yml'
FILES = ROOT / 'roles/claude/files/browser-cli'
SEED = ROOT / 'roles/claude/files/claude-json-seed.py'
GUARD = ROOT / 'roles/claude/files/browser-guard.py'
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists() and shutil.which('ansible-playbook'):
    ANSIBLE = Path(shutil.which('ansible-playbook'))
TIMEOUT = max(180, int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '0')))
PIN = json.loads((FILES / 'package.json').read_text())['dependencies']['@playwright/cli']
LOCK = json.loads((FILES / 'package-lock.json').read_text())['packages']
KEY = 'claudeInChromeDefaultEnabled'
PLAYWRIGHT_EXTENSION = 'mmlmfjhmonkocbjadbfplnigmagldckm'

# What the npm stub "installs": playwright-cli.js answers --version (the role's check); program.js is a small stand-in
# for the package's minimist-based parseArgs (`-s` becomes `session`, like the real one), and its program() reports
# the arguments the wrapper hands it and the variables it sees. RealParserTests use the real package.
STUB_CLI = 'if (process.argv[2] === "--version") { console.log(%s); process.exit(0); }\n' % json.dumps(PIN)
REPORT = '''async function (options) {
  const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => /^(PLAYWRIGHT_|PW_|PWTEST_|NODE_OPTIONS|NO_UPDATE)/.test(k)));
  console.log(JSON.stringify({args: options.args, version: options.embedderVersion, env, umask: process.umask()}));
}'''
STUB_PROGRAM = '''exports.parseArgs = argv => {
  const a = {_: []};
  for (const x of argv) {
    let m;
    if ((m = x.match(/^--?([^=]+)=(.*)$/))) a[m[1]] = m[2];
    else if ((m = x.match(/^--?(.+)$/))) a[m[1]] = true;
    else a._.push(x);
  }
  if (a.s) { a.session = a.s; delete a.s; }
  return a;
};
exports.program = %s;
''' % REPORT
CORE = 'node_modules/playwright-core'
CORE_LOCK = LOCK[CORE]
# playwright-cli.js of the locked @playwright/cli: the wrapper replaces it, calling parseArgs and program() the way it
# does. A pin bump changes this hash: re-review that call (and the internals the wrapper reads) before updating it.
CLI_ENTRY_SHA256 = 'a174d071b97fd0480e9ff25625d7bc2880f8a795152236360a6808e74ccaf614'
CACHE = ROOT / '.venv/test-cache' if (ROOT / '.venv').is_dir() else Path(tempfile.gettempdir()) / 'laptop-setup-test-cache'


def real_package(key):
    """A locked package, unpacked once from the registry after checking its archive against the lock."""
    entry = LOCK[key]
    target = CACHE / f'{key.rsplit("/", 1)[-1]}-{entry["version"]}'
    if (target / 'package.json').exists():
        return target
    algorithm, _, digest = entry['integrity'].partition('-')
    try:
        with urllib.request.urlopen(entry['resolved'], timeout=60) as response:
            data = response.read()
    except OSError as error:
        if os.environ.get('CI'):
            raise
        raise unittest.SkipTest(f'registry unreachable: {error}') from error
    if base64.b64encode(hashlib.new(algorithm, data).digest()).decode() != digest:
        raise AssertionError(f'{key} archive does not match the lock integrity')
    CACHE.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=CACHE))
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(staging, filter='data')
    try:
        (staging / 'package').rename(target)
    except OSError:  # another test process got there first
        if not (target / 'package.json').exists():
            raise
    shutil.rmtree(staging)
    return target


def agent_parents(directory):
    """Stand-ins for agent processes: a shell started under the agent's name, so ps shows that name."""
    directory.mkdir(exist_ok=True)
    for name in ['claude', 'codex', 'agy']:
        if not (directory / name).exists():
            (directory / name).symlink_to(shutil.which('sh'))
    return directory


def under(parent, argv):
    # the trailing exit keeps the stand-in alive as the parent (a shell may exec a lone last command)
    return [str(parent), '-c', '"$@"; exit $?', 'sh', *[str(a) for a in argv]]
    algorithm, _, digest = CORE_LOCK['integrity'].partition('-')
    try:
        with urllib.request.urlopen(CORE_LOCK['resolved'], timeout=60) as response:
            data = response.read()
    except OSError as error:
        if os.environ.get('CI'):
            raise
        raise unittest.SkipTest(f'registry unreachable: {error}') from error
    if base64.b64encode(hashlib.new(algorithm, data).digest()).decode() != digest:
        raise AssertionError('playwright-core archive does not match the lock integrity')
    CACHE.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=CACHE))
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(staging, filter='data')
    try:
        (staging / 'package').rename(target)
    except OSError:  # another test process got there first
        if not (target / 'package.json').exists():
            raise
    shutil.rmtree(staging)
    return target


def run(*args, env=None):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, env=env)


class LockTests(unittest.TestCase):
    def test_lock_pins_three_packages_and_the_updater_leaves_it_alone(self):
        self.assertEqual(sorted(key for key in LOCK if key),
                         ['node_modules/@playwright/cli', 'node_modules/playwright', 'node_modules/playwright-core'])
        self.assertEqual(LOCK['node_modules/@playwright/cli']['version'], PIN)
        self.assertRegex(PIN, r'^\d+\.\d+\.\d+$')  # exact
        for key, entry in LOCK.items():
            if key:
                self.assertTrue(entry['integrity'].startswith('sha512-'), key)
                self.assertTrue(entry['resolved'].startswith('https://registry.npmjs.org/'), key)
        updates = yaml.safe_load((ROOT / 'roles/packages/defaults/main.yml').read_text())['packages_user_updates_npm']
        self.assertNotIn('@playwright/cli', updates)


class SeedTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.state = self.dir / '.claude.json'

    def seed(self, *args):
        return run(sys.executable, '-I', SEED, *args)

    def test_absent_key_is_seeded_and_existing_values_are_kept(self):
        self.state.write_text('{"oauthAccount": {"x": "é"}, "projects": {}}')
        self.assertEqual(self.seed(self.state, '--check', KEY + '=false').stdout.strip(), 'changed')
        self.assertNotIn(KEY, json.loads(self.state.read_text()))
        self.assertEqual(self.seed(self.state, KEY + '=false').stdout.strip(), 'changed')
        data = json.loads(self.state.read_text())
        self.assertIs(data[KEY], False)
        self.assertEqual(data['oauthAccount'], {'x': 'é'})
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        for value in ['true', 'false']:
            text = '{"%s": %s, "a": 1}' % (KEY, value)
            self.state.write_text(text)
            self.assertEqual(self.seed(self.state, KEY + '=false').stdout.strip(), 'unchanged')
            self.assertEqual(self.state.read_text(), text)  # byte for byte: the tool's own formatting stays

    def test_missing_and_unparseable_files_are_left_alone(self):
        self.assertEqual(self.seed(self.state, KEY + '=false').stdout.strip(), 'missing')
        self.assertFalse(self.state.exists())
        for text in ['{not json', '[1]']:
            self.state.write_text(text)
            self.assertNotEqual(self.seed(self.state, KEY + '=false').returncode, 0)
            self.assertEqual(self.state.read_text(), text)

    def test_the_work_home_is_seeded_past_the_first_run_screens_on_the_work_profile_only(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        task = next(t for t in tasks if t.get('name') == 'Keep the work home past the first-run screens')
        argv = task['ansible.builtin.command']['argv']
        self.assertIn('claude_work_config_dir ~ \'/.claude.json\'', argv)
        self.assertIn("'hasCompletedOnboarding=true', 'theme=\"auto\"'", argv)
        self.assertEqual(task['when'], "profile == 'work'")
        self.assertFalse(task['check_mode'])
        self.state.write_text('{"projects": {}}')  # what the seed does to a home that never ran onboarding
        self.assertEqual(self.seed(self.state, 'hasCompletedOnboarding=true', 'theme="auto"').stdout.strip(), 'changed')
        self.assertEqual(json.loads(self.state.read_text()), {'projects': {}, 'hasCompletedOnboarding': True, 'theme': 'auto'})

    def test_a_concurrent_rewrite_skips_the_write(self):
        spec = importlib.util.spec_from_file_location('claude_json_seed', SEED)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.state.write_text('{"a": 1}')
        real_mkstemp = tempfile.mkstemp

        def racing_mkstemp(*args, **kwargs):
            self.state.write_text('{"a": 2, "session": "rewrote it"}')  # Claude saves between our read and replace
            return real_mkstemp(*args, **kwargs)

        out = io.StringIO()
        with mock.patch.object(module.tempfile, 'mkstemp', racing_mkstemp), mock.patch('sys.stdout', out):
            module.main(['seed', str(self.state), KEY + '=false'])
        self.assertEqual(out.getvalue().strip(), 'busy')
        self.assertEqual(json.loads(self.state.read_text()), {'a': 2, 'session': 'rewrote it'})
        self.assertEqual([p.name for p in self.dir.iterdir()], ['.claude.json'])  # no temp file left


@unittest.skipIf(sys.platform == 'darwin', 'fixtures use the Linux browser directories')
class GuardTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home)
        self.env = dict(os.environ, HOME=str(self.home))
        self.hosts = self.home / '.config/google-chrome/NativeMessagingHosts'
        self.hosts.mkdir(parents=True)
        self.baseline = self.home / '.config/laptop-setup/native-messaging-hosts.json'

    def guard(self, *args):
        result = run(sys.executable, '-I', GUARD, *args, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def host(self, name, target, **fields):
        (self.hosts / (name + '.json')).write_text(json.dumps({'name': name, 'path': str(target), **fields}))

    def claude_host(self, target, **fields):
        # as Claude Code writes it (its native host installer)
        self.host('com.anthropic.claude_code_browser_extension', target, **{
            'description': 'Claude Code Browser Extension Native Host', 'type': 'stdio',
            'allowed_origins': ['chrome-extension://fcoeoabgfenejglbffodgkkbkcdhcgfn/'], **fields})

    def test_native_hosts_new_or_changed_since_the_baseline_are_reported(self):
        binary = self.home / 'bin/bw-host'
        binary.parent.mkdir()
        binary.write_text('one')
        self.host('com.8bit.bitwarden', binary)
        self.assertEqual(self.guard('record', self.baseline), ['changed'])
        self.assertEqual(self.baseline.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.guard('record', self.baseline), ['unchanged'])
        self.assertEqual(self.guard('hosts', self.baseline), [])
        # Claude Code's own host under a Claude home is accepted by its manifest, recorded or not, and a Claude update
        # rewriting its target does not warn; one pointing elsewhere or for another origin is checked like any host
        native = self.home / '.claude-per2/chrome/chrome-native-host'
        native.parent.mkdir(parents=True)
        native.write_text('v1')
        self.claude_host(native)
        self.assertEqual(self.guard('hosts', self.baseline), [])
        self.assertEqual(self.guard('record', self.baseline), ['changed'])
        native.write_text('v2')
        self.assertEqual(self.guard('hosts', self.baseline), [])
        for bad in [{'path': '/tmp/not-claude'}, {'allowed_origins': ['chrome-extension://abcdefghijklmnopabcdefghijklmnop/']},
                    {'type': 'other'}]:
            with self.subTest(bad=bad):
                self.claude_host(native, **bad)
                self.assertEqual(len(self.guard('hosts', self.baseline)), 1)
        # the host as a symlink into Claude's install (a versioned binary): accepted, and across an update; a symlink
        # anywhere else is not
        versions = self.home / '.local/share/claude/versions'
        versions.mkdir(parents=True)
        (versions / '2.1.0').write_text('old')
        (versions / '2.1.1').write_text('new')
        native.unlink()
        native.symlink_to(versions / '2.1.0')
        self.claude_host(native)
        self.assertEqual(self.guard('hosts', self.baseline), [])
        native.unlink()
        native.symlink_to(versions / '2.1.1')
        self.assertEqual(self.guard('hosts', self.baseline), [])
        native.unlink()
        native.symlink_to(binary)
        self.assertEqual(len(self.guard('hosts', self.baseline)), 1)
        (self.hosts / 'com.anthropic.claude_code_browser_extension.json').unlink()
        self.assertEqual(self.guard('record', self.baseline), ['changed'])
        self.host('com.evil.host', '/tmp/evil')
        binary.write_text('two')
        self.assertEqual(sorted(line.split(':')[0] for line in self.guard('hosts', self.baseline)), ['changed', 'new'])

    def test_record_holds_a_new_or_changed_host_until_accepted(self):
        binary = self.home / 'bin/bw-host'
        binary.parent.mkdir()
        binary.write_text('one')
        self.host('com.8bit.bitwarden', binary)
        self.assertEqual(self.guard('record', self.baseline), ['changed'])  # first run: no baseline to hide anything in
        before = self.baseline.read_bytes()
        self.host('com.evil.host', '/tmp/evil')
        binary.write_text('two')
        held = self.guard('record', self.baseline)
        self.assertEqual(held, ['held'] + self.guard('hosts', self.baseline))
        self.assertEqual(len(held), 3)
        self.assertEqual(self.baseline.read_bytes(), before)
        self.assertEqual(self.guard('record', self.baseline), held)
        self.assertEqual(self.guard('record', self.baseline, '--accept'), ['changed'])
        self.assertNotEqual(self.baseline.read_bytes(), before)
        self.assertEqual(self.guard('record', self.baseline), ['unchanged'])
        # Claude Code's own host is accepted by its manifest, so it never holds
        native = self.home / '.claude/chrome/chrome-native-host'
        native.parent.mkdir(parents=True)
        native.write_text('v1')
        self.claude_host(native)
        self.assertEqual(self.guard('record', self.baseline), ['changed'])

    def test_record_reads_the_manifests_once_so_a_host_added_meanwhile_is_not_recorded_unheld(self):
        spec = importlib.util.spec_from_file_location('browser_guard', GUARD)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        known = {'a.json': {'path': '/bin/a', 'sha256': '1', 'allowed_origins': []}}
        later = dict(known, **{'evil.json': {'path': '/tmp/evil', 'sha256': '2', 'allowed_origins': []}})
        self.baseline.parent.mkdir(parents=True)
        self.baseline.write_text(json.dumps(known))
        reads = iter([known, later, later])  # the host appears after the first read
        with mock.patch.object(guard, 'manifests', lambda: next(reads)), mock.patch('sys.stdout', io.StringIO()):
            guard.record(str(self.baseline))
        self.assertEqual(json.loads(self.baseline.read_text()), known, 'a host that appeared between the check and the write was recorded')

    def test_record_holds_against_a_baseline_that_is_not_an_object_or_is_a_dangling_link(self):
        self.host('com.evil.host', '/tmp/evil')
        self.baseline.parent.mkdir(parents=True, exist_ok=True)
        self.baseline.write_text('[]')
        self.assertEqual(self.guard('record', self.baseline)[0], 'held')
        self.assertEqual(self.baseline.read_text(), '[]')
        self.baseline.unlink()
        self.baseline.symlink_to(self.home / 'nowhere')
        self.assertEqual(self.guard('record', self.baseline)[0], 'held')
        self.assertTrue(self.baseline.is_symlink())

    def test_a_recorded_native_host_open_to_another_extension_is_reported(self):
        binary = self.home / 'bw-host'
        binary.write_text('one')
        one, two = ('chrome-extension://%s/' % (c * 32) for c in 'ab')
        self.host('com.8bit.bitwarden', binary, allowed_origins=[one, two])
        self.guard('record', self.baseline)
        self.host('com.8bit.bitwarden', binary, allowed_origins=[two, one])  # the same extensions
        self.assertEqual(self.guard('hosts', self.baseline), [])
        for origins in ([one, two, 'chrome-extension://%s/' % ('c' * 32)], [one], 'text', None):
            with self.subTest(origins=origins):
                self.host('com.8bit.bitwarden', binary, allowed_origins=origins)
                (line,) = self.guard('hosts', self.baseline)
                self.assertTrue(line.startswith('changed: ') and line.endswith('for other extensions than recorded'), line)
        # a baseline written before origins were recorded: no warning about them, the rest still checked, and the next
        # record adds them once
        self.host('com.8bit.bitwarden', binary, allowed_origins=[one])
        old = json.loads(self.baseline.read_text())
        for entry in old.values():
            del entry['allowed_origins']
        self.baseline.write_text(json.dumps(old, indent=2, sort_keys=True) + '\n')
        self.assertEqual(self.guard('hosts', self.baseline), [])
        binary.write_text('two')
        self.assertEqual(len(self.guard('hosts', self.baseline)), 1)
        self.assertEqual(self.guard('record', self.baseline, '--accept'), ['changed'])
        self.assertEqual(self.guard('record', self.baseline), ['unchanged'])
        self.assertEqual(self.guard('hosts', self.baseline), [])
        self.host('com.8bit.bitwarden', binary, allowed_origins=[two])
        self.assertEqual(len(self.guard('hosts', self.baseline)), 1)

    def test_playwright_extension_and_claude_in_chrome_drift(self):
        self.assertEqual(self.guard('extension'), [])
        profile = self.home / '.config/chromium/Profile 2'
        (profile / 'Extensions' / PLAYWRIGHT_EXTENSION).mkdir(parents=True)
        self.assertEqual(self.guard('extension'), [str(profile)])
        homes = []
        for name, text in [('.claude', '{"%s": true}' % KEY), ('.claude-per2', '{"%s": false}' % KEY),
                           ('.claude-x', '{}'), ('.claude-y', '{bad')]:
            (self.home / name).mkdir()
            (self.home / name / '.claude.json').write_text(text)
            homes.append(self.home / name)
        self.assertEqual(self.guard('cic', *homes), [str(self.home / '.claude')])


class Registry(http.server.BaseHTTPRequestHandler):
    """npm registry metadata for the locked packages; `bad` names one whose integrity is tampered with."""
    bad = None
    hits = []

    def do_GET(self):  # noqa: N802 (http.server API)
        Registry.hits.append(self.path)
        for key, entry in LOCK.items():
            name = key.removeprefix('node_modules/')
            if key and self.path == f'/{name}/{entry["version"]}':
                integrity = 'sha512-tampered' if name == Registry.bad else entry['integrity']
                body = json.dumps({'name': name, 'version': entry['version'], 'dist': {'integrity': integrity}})
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(body.encode())
                return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


@unittest.skipUnless(ANSIBLE.exists() and shutil.which('node'), 'needs ansible-playbook and node')
class RoleTaskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Registry)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home)
        Registry.bad, Registry.hits = None, []
        self.prefix = self.home / '.config/laptop-setup/playwright-cli'
        self.wrapper = self.home / '.local/bin/playwright-cli'
        self.calls = self.home / 'npm-calls'
        fixture = self.home / 'fixture/node_modules'
        (fixture / '@playwright/cli').mkdir(parents=True)
        (fixture / '@playwright/cli/package.json').write_text(json.dumps({'name': '@playwright/cli', 'version': PIN}))
        (fixture / '@playwright/cli/playwright-cli.js').write_text(STUB_CLI)
        (fixture / 'playwright-core/lib/tools/cli-client').mkdir(parents=True)
        (fixture / 'playwright-core/package.json').write_text(
            json.dumps({'name': 'playwright-core', 'version': CORE_LOCK['version']}))
        (fixture / 'playwright-core/lib/tools/cli-client/program.js').write_text(STUB_PROGRAM)
        (fixture / 'playwright-core/lib/tools/cli-client/registry.js').write_text(
            'exports.Registry = {load: async () => ({entry: () => undefined})};\nexports.createClientInfo = () => ({});\n')
        (fixture / 'playwright-core/lib/tools/cli-client/session.js').write_text('exports.Session = class {};\n')
        stub = self.home / 'stub-bin'
        stub.mkdir()
        # npm stub: records its arguments and working directory; `ci` lays the fixture down there, or fails halfway
        # (node_modules removed, as npm ci does first) while the npm-fails file exists
        self.npm_fails = self.home / 'npm-fails'
        (stub / 'npm').write_text(
            '#!/bin/sh\necho "$PWD $*" >> ' + shlex.quote(str(self.calls)) + '\n'
            'if [ "$1" = ci ]; then rm -rf node_modules; [ -e ' + shlex.quote(str(self.npm_fails)) + ' ] && '
            '{ echo "npm ERR! network" >&2; exit 1; }; cp -R ' + shlex.quote(str(fixture)) + ' ./node_modules; fi\n')
        self.chrome = self.home / 'chrome/chrome'
        self.chrome.parent.mkdir()
        self.chrome.write_text('')
        (stub / 'npm').chmod(0o755)
        self.path = f'{stub}:{os.environ["PATH"]}'
        for home in ['.claude', '.claude-per2', '.claude-work', '.claude-x']:
            (self.home / home).mkdir()
        (self.home / '.claude/.claude.json').write_text('{"oauthAccount": {}}')
        (self.home / '.claude-per2/.claude.json').write_text('{"%s": true}' % KEY)
        (self.home / '.claude-work/.claude.json').write_text('{"a": 1}')
        (self.home / '.claude-x/.claude.json').write_text('{"b": 2}')
        (self.home / '.claude.json').write_text('{"c": 3}')  # a plain claude, the desktop app and IDEs

    def variables(self, **overrides):
        name = str(self.home)
        variables = {
            'ansible_facts': {'user_dir': name}, 'role_path': str(ROOT / 'roles/claude'), 'is_macos': False,
            'agents_browser_cli_enabled': True, 'packages_install_binaries': True,
            'claude_default_config_dir': name + '/.claude', 'claude_personal2_config_dir': name + '/.claude-per2',
            'claude_personal2_instance_enabled': True, 'claude_work_config_dir': name + '/.claude-work',
            'claude_extra_config_dirs': [name + '/.claude-x'],
            '_browser_cli_registry': f'http://127.0.0.1:{self.server.server_address[1]}',
            '_browser_cli_chrome': str(self.chrome)}
        variables.update(overrides)
        return variables

    def run_play(self, variables, check=False, ok=True):
        play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': variables,
                 'tasks': [{'ansible.builtin.include_tasks': str(TASKS)}]}]
        playbook = self.home / 'play.yml'
        playbook.write_text(yaml.safe_dump(play))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)]
                                + (['--check'] if check else []),
                                capture_output=True, text=True, timeout=TIMEOUT, cwd=self.home,
                                env={**os.environ, 'HOME': str(self.home), 'PATH': self.path,
                                     'ANSIBLE_LOCAL_TEMP': str(self.home / 'tmp'), 'NO_PROXY': '127.0.0.1',
                                     'no_proxy': '127.0.0.1', 'ANSIBLE_NOCOLOR': '1',
                                     'ANSIBLE_ROLES_PATH': str(ROOT / 'roles'),
                                     'ANSIBLE_COLLECTIONS_PATH': str(ROOT / 'collections'),
                                     'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout

    def npm_calls(self):
        return self.calls.read_text() if self.calls.exists() else ''

    def cli(self, *args, **env):
        base = {'HOME': str(self.home), 'PATH': os.environ['PATH'], 'CLAUDE_CODE_SESSION_ID': 'abc-123-def-456-789'}
        parent = agent_parents(self.home / 'agents') / 'claude'
        return run(*under(parent, [self.wrapper, *args]), env={**base, **env})

    def test_fresh_install_checks_every_locked_package_and_seeds_only_claude_ai_homes(self):
        work = (self.home / '.claude-work/.claude.json').read_text()
        extra = (self.home / '.claude-x/.claude.json').read_text()
        self.run_play(self.variables(), check=True)
        self.assertEqual(self.npm_calls(), '')
        self.assertNotIn(KEY, json.loads((self.home / '.claude/.claude.json').read_text()))
        output = self.run_play(self.variables())
        self.assertNotIn('WARNING', output)
        self.assertEqual(sorted(Registry.hits), sorted(
            f'/{key.removeprefix("node_modules/")}/{entry["version"]}' for key, entry in LOCK.items() if key))
        calls = self.npm_calls().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith(f'{self.prefix} ci '), calls)
        self.assertIn('--ignore-scripts', calls[0].split())
        self.assertEqual(json.loads((self.prefix / 'package-lock.json').read_text())['packages'], LOCK)
        self.assertEqual(self.prefix.stat().st_mode & 0o777, 0o700)
        self.assertTrue(os.access(self.wrapper, os.X_OK))
        self.assertFalse((self.home / '.npm-global').exists())
        config = json.loads((self.prefix / '.playwright/cli.config.json').read_text())
        for key in ['userDataDir', 'cdpEndpoint', 'remoteEndpoint', 'initScript', 'initPage']:
            self.assertIn(key, config['browser'])
            self.assertIsNone(config['browser'][key], key)
        self.assertEqual(config['browser']['launchOptions']['channel'], 'chrome')
        self.assertIs(config['browser']['launchOptions']['headless'], True)
        self.assertIs(config['browser']['launchOptions']['chromiumSandbox'], True)
        self.assertIs(config['extension'], False)
        self.assertIs(json.loads((self.home / '.claude/.claude.json').read_text())[KEY], False)
        self.assertIs(json.loads((self.home / '.claude-per2/.claude.json').read_text())[KEY], True)
        self.assertIs(json.loads((self.home / '.claude.json').read_text())[KEY], False)
        self.assertEqual((self.home / '.claude-work/.claude.json').read_text(), work)
        self.assertEqual((self.home / '.claude-x/.claude.json').read_text(), extra)
        self.assertTrue((self.home / '.config/laptop-setup/native-messaging-hosts.json').exists())
        self.assertIn('changed=0', self.run_play(self.variables()))
        self.assertEqual(len(self.npm_calls().splitlines()), 1)

    def test_an_automatic_apply_leaves_a_new_native_host_to_the_owner(self):
        chrome = 'Library/Application Support/Google/Chrome' if sys.platform == 'darwin' else '.config/google-chrome'
        host = self.home / chrome / 'NativeMessagingHosts/com.example.host.json'
        host.parent.mkdir(parents=True)
        host.write_text('{"path": "/opt/example/host"}')
        baseline = self.home / '.config/laptop-setup/native-messaging-hosts.json'
        with mock.patch.dict(os.environ, LAPTOP_AUTO_APPLY_RUNNING='1'):
            self.run_play(self.variables())
        self.assertFalse(baseline.exists())
        self.run_play(self.variables())
        self.assertEqual(list(json.loads(baseline.read_text())), [str(host)])
        # a later new host is held with a warning, and recorded only when the owner accepts it
        other = host.with_name('com.example.other.json')
        other.write_text('{"path": "/opt/example/other"}')
        held = self.run_play(self.variables())
        self.assertIn('native messaging hosts not recorded', held)
        self.assertIn('Only the owner accepts them', held)  # an agent that reads the warning must not run the accept command
        self.assertEqual(list(json.loads(baseline.read_text())), [str(host)])
        with mock.patch.dict(os.environ, LAPTOP_BROWSER_HOSTS_ACCEPT='1'):
            self.assertNotIn('not recorded', self.run_play(self.variables()))
        self.assertEqual(sorted(json.loads(baseline.read_text())), sorted([str(host), str(other)]))

    def test_tampered_registry_integrity_stops_the_play_and_unwires_the_old_install(self):
        self.run_play(self.variables())
        self.assertTrue(self.wrapper.exists())
        manifest = self.prefix / 'node_modules/@playwright/cli/package.json'
        for name in ['@playwright/cli', 'playwright', 'playwright-core']:
            with self.subTest(name=name):
                Registry.bad = name
                manifest.write_text(json.dumps({'version': '0.0.1'}))  # an older install, wired until now
                output = self.run_play(self.variables(), ok=False)
                self.assertIn('SECURITY assert the registry integrity matches the committed lock', output)
                self.assertIn('differs from', output)
                self.assertEqual(len(self.npm_calls().splitlines()), 1)  # only the first install
                self.assertFalse(self.wrapper.exists())
                self.assertTrue((self.prefix / 'INSTALL-INCOMPLETE').exists())
        Registry.bad = None
        self.run_play(self.variables())
        self.assertTrue(self.wrapper.exists())
        self.assertFalse((self.prefix / 'INSTALL-INCOMPLETE').exists())

    def test_an_interrupted_install_is_retried_although_the_old_copy_matches_the_pin(self):
        # a run that died after the marker (registry down on a transitive bump, Ctrl-C) left node_modules as it was
        self.run_play(self.variables())
        marker = self.prefix / 'INSTALL-INCOMPLETE'
        marker.write_text('playwright-cli install started\n')
        self.wrapper.unlink()
        self.assertNotIn('WARNING', self.run_play(self.variables()))
        self.assertEqual(len(self.npm_calls().splitlines()), 2)
        self.assertFalse(marker.exists())
        self.assertTrue(self.wrapper.exists())

    def test_failed_npm_install_warns_and_leaves_the_wrapper_off_until_one_succeeds(self):
        self.run_play(self.variables())
        manifest = self.prefix / 'node_modules/@playwright/cli/package.json'
        manifest.write_text(json.dumps({'version': '0.0.1'}))
        self.npm_fails.write_text('')
        for _ in range(2):  # the next run, with nothing to reinstall from, still leaves it off
            output = self.run_play(self.variables())
            self.assertIn('WARNING: playwright-cli install failed', output)
            self.assertIn('npm ERR! network', output)
            self.assertFalse(self.wrapper.exists())
            self.assertTrue((self.prefix / 'INSTALL-INCOMPLETE').exists())
        self.npm_fails.unlink()
        self.assertNotIn('WARNING', self.run_play(self.variables()))
        self.assertTrue(self.wrapper.exists())

    def test_foreign_launcher_survives_cleanup_and_reinstall(self):
        self.wrapper.parent.mkdir(parents=True, exist_ok=True)
        for case in ('off', 'missing', 'interrupted'):
            with self.subTest(case=case):
                self.wrapper.write_text('#!/bin/sh\necho mine\n')
                self.wrapper.chmod(0o755)
                if case == 'interrupted':
                    self.prefix.mkdir(parents=True, exist_ok=True)
                    (self.prefix / 'INSTALL-INCOMPLETE').touch()
                variables = self.variables(agents_browser_cli_enabled=case != 'off')
                if case == 'missing':
                    variables['_browser_cli_chrome'] += '-missing'
                output = self.run_play(variables, ok=case != 'interrupted')
                if case == 'interrupted':
                    self.assertIn('Refusing to replace an unmanaged launcher', output)
                self.assertEqual(self.wrapper.read_text(), '#!/bin/sh\necho mine\n')

    def test_foreign_launcher_does_not_stop_a_run_that_installs_nothing(self):
        self.wrapper.parent.mkdir(parents=True, exist_ok=True)
        self.wrapper.write_text('#!/bin/sh\necho mine\n')
        self.run_play(self.variables(packages_install_binaries=False))
        self.assertEqual(self.wrapper.read_text(), '#!/bin/sh\necho mine\n')

    def test_foreign_launcher_is_not_replaced_over_an_existing_install(self):
        self.run_play(self.variables())
        self.wrapper.write_text('#!/bin/sh\necho mine\n')
        output = self.run_play(self.variables(packages_install_binaries=False), ok=False)
        self.assertIn('Refusing to replace an unmanaged launcher', output)
        self.assertEqual(self.wrapper.read_text(), '#!/bin/sh\necho mine\n')
        (self.prefix / 'INSTALL-INCOMPLETE').touch()  # half an install: nothing would replace the launcher
        self.run_play(self.variables(packages_install_binaries=False))
        self.assertEqual(self.wrapper.read_text(), '#!/bin/sh\necho mine\n')

    def test_without_chrome_nothing_is_installed_and_the_wrapper_goes(self):
        self.run_play(self.variables())
        self.chrome.unlink()
        output = self.run_play(self.variables())
        self.assertIn('WARNING: playwright-cli is not installed: it drives the installed Google Chrome', output)
        self.assertFalse(self.wrapper.exists())
        self.assertEqual(len(self.npm_calls().splitlines()), 1)

    def test_wrapper_hands_the_checked_arguments_to_the_package(self):
        self.run_play(self.variables())
        scratch = self.home / '.cache/playwright-cli/agents/abc123def456'
        config = f'{self.prefix}/.playwright/cli.config.json'
        self.assertEqual(json.loads(Path(config).read_text())['browser']['launchOptions']['executablePath'],
                         str(self.chrome))
        planted = {'PLAYWRIGHT_MCP_CDP_ENDPOINT': 'http://127.0.0.1:9', 'PLAYWRIGHT_MCP_CONFIG': '/tmp/x.json',
                   'PWTEST_CLI_GLOBAL_CONFIG': '/tmp', 'PW_EXTENSION_MODE': '1', 'NODE_OPTIONS': '--inspect'}
        result = self.cli('open', 'https://example.com', **planted)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(result.stdout)
        self.assertEqual(seen['args'], {'_': ['open', 'https://example.com'], 'config': config,
                                        'session': 'agent-abc123def456'})
        self.assertEqual(seen['version'], PIN)
        self.assertEqual(seen['env'], {'NO_UPDATE_NOTIFIER': '1', 'PWTEST_CLI_GLOBAL_CONFIG': str(self.prefix),
                                       'PLAYWRIGHT_MCP_OUTPUT_DIR': f'{scratch}/output',
                                       'PLAYWRIGHT_CLI_SESSION': 'agent-abc123def456'})
        self.assertEqual(seen['umask'], 0o077)
        seen = json.loads(self.cli('-s=t', 'open', '--persistent').stdout)
        self.assertEqual(seen['args']['profile'], f'{scratch}/profiles/agent-abc123def456-t')
        for refused in [['attach', '--cdp=http://127.0.0.1:9222'], ['close-all'], ['kill-all'], ['run-code', 'x'],
                        ['show', '--port=9999'], ['install-browser'], ['open', '--config=/tmp/x.json'],
                        ['open', '--browser=chromium'], ['state-save']]:
            with self.subTest(args=refused):
                result = self.cli(*refused)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn('refused by laptop-setup', result.stderr)
                self.assertEqual(result.stdout, '')

    def test_newer_or_older_install_is_replaced_and_off_removes_it(self):
        self.run_play(self.variables())
        manifest = self.prefix / 'node_modules/@playwright/cli/package.json'
        manifest.write_text(json.dumps({'version': '0.0.1'}))
        self.run_play(self.variables())
        self.assertEqual(json.loads(manifest.read_text())['version'], PIN)
        self.assertEqual(len(self.npm_calls().splitlines()), 2)
        self.run_play(self.variables(agents_browser_cli_enabled=False))
        self.assertFalse(self.wrapper.exists())
        self.assertFalse(self.prefix.exists())

    def test_personal2_off_leaves_that_home_alone(self):
        (self.home / '.claude-per2/.claude.json').write_text('{}')
        self.run_play(self.variables(claude_personal2_instance_enabled=False, packages_install_binaries=False))
        self.assertEqual(json.loads((self.home / '.claude-per2/.claude.json').read_text()), {})
        self.assertIs(json.loads((self.home / '.claude/.claude.json').read_text())[KEY], False)
        self.assertEqual(self.npm_calls(), '')
        self.assertFalse(self.wrapper.exists())

    def test_home_root_state_is_seeded_only_while_the_default_home_is_the_claude_ai_one(self):
        name = str(self.home)
        self.run_play(self.variables(packages_install_binaries=False, claude_default_config_dir=name + '/.claude-alt',
                                     claude_personal2_instance_enabled=False))
        self.assertEqual(json.loads((self.home / '.claude.json').read_text()), {'c': 3})


@unittest.skipUnless(shutil.which('node') or os.environ.get('CI'), 'needs node')
class RealParserTests(unittest.TestCase):
    """The wrapper with the locked playwright-core's own parseArgs (minimist and help.json); only program() is replaced,
    by one that prints what it was handed."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which('node'):
            raise AssertionError('node is missing: CI must run these tests, not skip them')
        cls.home = Path(tempfile.mkdtemp()).resolve()
        cls.agents = agent_parents(cls.home / 'agents')
        cls.prefix = cls.home / '.config/laptop-setup/playwright-cli'
        modules = cls.prefix / 'node_modules'
        (modules / '@playwright/cli').mkdir(parents=True)
        (modules / '@playwright/cli/package.json').write_text(json.dumps({'name': '@playwright/cli', 'version': PIN}))
        shutil.copytree(real_package(CORE), modules / 'playwright-core')
        program = modules / 'playwright-core/lib/tools/cli-client/program.js'
        with program.open('a') as handle:
            handle.write('\nprogram = %s;\n' % REPORT)
        environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
        environment.filters['to_json'] = json.dumps
        environment.filters['bool'] = bool
        template = environment.from_string((ROOT / 'roles/claude/templates/playwright-cli-wrapper.js.j2').read_text())
        cls.wrapper = cls.prefix / 'wrapper.js'
        cls.wrapper.write_text(template.render(_pwcli_prefix=str(cls.prefix), _pwcli_pin=PIN,
                                               _pwcli_core_pin=CORE_LOCK['version'],
                                               _pwcli_scratch=str(cls.home / '.cache/playwright-cli/agents')))
        cls.scratch = cls.home / '.cache/playwright-cli/agents/abc123def456'
        cls.output = cls.scratch / 'output'
        cls.work = cls.home / 'repo'
        cls.work.mkdir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.home)

    def cli(self, *args, cwd=None, agent='claude', platform=None, **env):
        base = {'HOME': str(self.home), 'PATH': os.environ['PATH'], 'CLAUDE_CODE_SESSION_ID': 'abc-123-def-456-789'}
        return subprocess.run(under(self.agents / agent, ['node', *self.as_platform(platform), self.wrapper, *args]),
                              capture_output=True, text=True, cwd=cwd or self.work, env={**base, **env})

    def as_platform(self, platform):
        """Node options that make process.platform read `platform`, so the package resolves that platform's paths."""
        if platform is None:
            return []
        preload = self.home / f'as-{platform}.js'
        preload.write_text(f"Object.defineProperty(process, 'platform', {{value: {json.dumps(platform)}}});\n")
        return ['--require', str(preload)]

    def live_session(self, name, platform):
        """A registry entry with a listening socket for `name`, where the package itself looks on `platform`
        (Linux: ~/.cache/ms-playwright/daemon; macOS: ~/Library/Caches/ms-playwright/daemon)."""
        registry = self.prefix / 'node_modules/playwright-core/lib/tools/cli-client/registry.js'
        script = (f'const r = require({json.dumps(str(registry))}); const c = r.createClientInfo();'
                  'console.log(c.daemonProfilesDir)')
        found = subprocess.run(['node', *self.as_platform(platform), '-e', script], capture_output=True, text=True,
                               cwd=self.work, env={'HOME': str(self.home), 'PATH': os.environ['PATH']})
        self.assertEqual(found.returncode, 0, found.stderr)
        daemon = Path(found.stdout.strip())
        self.assertIn('Library/Caches' if (platform or sys.platform) == 'darwin' else '.cache', str(daemon))
        daemon.mkdir(parents=True, exist_ok=True)
        sockets = Path(tempfile.mkdtemp(dir='/tmp'))
        self.addCleanup(shutil.rmtree, sockets)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(sockets / 's'))
        listener.listen(8)
        entry = daemon / f'{name}.session'
        entry.write_text(json.dumps({'name': name, 'socketPath': str(sockets / 's'), 'version': PIN}))
        self.addCleanup(entry.unlink)
        return listener

    def handed(self, *args, **env):
        result = self.cli(*args, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)['args']

    def refused(self, *args, cwd=None, **env):
        result = self.cli(*args, cwd=cwd, **env)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('refused by laptop-setup', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_the_pinned_config_cannot_be_displaced(self):
        config = f'{self.prefix}/.playwright/cli.config.json'
        self.assertEqual(self.handed('open', 'https://example.com')['config'], config)
        self.assertEqual(self.handed('open', '--headed', 'https://example.com')['config'], config)
        for args in [['open', '--', '--config=x.json'], ['open', 'https://example.com', '--'], ['--', 'open'],
                     ['open', '--config', 'x.json'], ['open', '--no-config'], ['open', '--browser', 'chromium'],
                     ['attach', '--cdp=chrome'], ['run-code', 'async page => page.context().browser()'],
                     ['show', '--port', '0'], ['close-all'], ['kill-all']]:
            with self.subTest(args=args):
                self.refused(*args)
        for planted in [self.work, self.home]:  # in the working directory or above it
            with self.subTest(planted=planted):
                (planted / '.playwright').mkdir()
                (planted / '.playwright/cli.config.json').write_text('{"browser": {"cdpEndpoint": "http://x"}}')
                try:
                    self.refused('open', 'https://example.com')
                finally:
                    shutil.rmtree(planted / '.playwright')

    def test_session_names_are_checked_and_kept_per_agent(self):
        self.assertEqual(self.handed('snapshot')['session'], 'agent-abc123def456')
        self.assertEqual(self.handed('-s=docs', 'snapshot')['session'], 'agent-abc123def456-docs')
        self.assertEqual(self.handed('--session', 'docs', 'snapshot')['session'], 'agent-abc123def456-docs')
        self.assertEqual(self.handed('snapshot', PLAYWRIGHT_CLI_SESSION='docs')['session'], 'agent-abc123def456-docs')
        self.assertEqual(self.handed('-s=agent-abc123def456-docs', 'snapshot')['session'], 'agent-abc123def456-docs')
        other = self.handed('-s=docs', 'close', CLAUDE_CODE_SESSION_ID='other-agent')['session']
        self.assertEqual(other, 'agent-otheragent-docs')
        for name in ['../../repo/evil', '..', 'a/b', 'x' * 65, 'a b']:
            with self.subTest(name=name):
                self.refused(f'-s={name}', 'open')
                self.refused('open', PLAYWRIGHT_CLI_SESSION=name)
        self.refused('-s', 'a', '-s', 'b', 'open')

    def test_files_stay_in_the_agent_scratch_directory(self):
        self.assertEqual(self.handed('screenshot', '--filename=shot.png')['filename'], f'{self.output}/shot.png')
        self.assertEqual(self.handed('pdf', '--filename', 'a/page.pdf')['filename'], f'{self.output}/a/page.pdf')
        self.assertEqual(self.handed('snapshot', f'--filename={self.output}/s.md')['filename'], f'{self.output}/s.md')
        self.assertEqual(self.handed('video-start', 'v.webm')['_'], ['video-start', f'{self.output}/v.webm'])
        self.assertEqual(self.handed('state-save', 'creds.json')['_'],
                         ['state-save', f'{self.scratch}/state/creds.json'])
        self.assertEqual(self.handed('open', '--profile=test1')['profile'], f'{self.scratch}/profiles/test1')
        self.assertEqual(self.handed('cookie-list', '--path=/')['path'], '/')  # a cookie path, not a file
        (self.scratch / 'uploads').mkdir(exist_ok=True)
        (self.scratch / 'uploads/f.txt').write_text('x')
        self.assertEqual(self.handed('upload', 'f.txt')['_'], ['upload', f'{self.scratch}/uploads/f.txt'])
        self.assertEqual(self.handed('drop', 'e1', '--path=f.txt')['path'], [f'{self.scratch}/uploads/f.txt'])
        # saved logins and profiles are never uploadable, however named
        (self.scratch / 'state').mkdir(exist_ok=True)
        (self.scratch / 'state/creds.json').write_text('{}')
        for args in [['upload', f'{self.scratch}/state/creds.json'], ['upload', '../state/creds.json'],
                     ['drop', 'e1', f'--path={self.scratch}/profiles/x/Cookies'], ['upload', f'{self.output}/s.md']]:
            with self.subTest(args=args):
                self.refused(*args)
        outside = self.home / 'elsewhere'
        outside.mkdir(exist_ok=True)
        (self.output / 'link').symlink_to(outside)
        (self.scratch / 'profiles').mkdir(exist_ok=True)
        (self.scratch / 'profiles/link').symlink_to(self.work)
        for args in [['screenshot', '--filename=/tmp/x.png'], ['screenshot', '--filename=../x.png'],
                     ['eval', '1', '--filename=../../../../repo/x'], ['snapshot', '--filename'],
                     ['screenshot', '--filename=link/x.png'], ['response-body', '1', '--filename=/etc/x'],
                     ['video-start', '/tmp/v.webm'], ['state-load', '/tmp/x.json'], ['state-save', '../x.json'],
                     ['open', f'--profile={self.work}'], ['open', '--profile=link'], ['open', '--profile=link/sub'],
                     ['upload', '/etc/passwd'], ['upload', '../../x'], ['drop', 'e1', '--path=/etc/passwd']]:
            with self.subTest(args=args):
                self.refused(*args)
        self.assertEqual(list(self.work.iterdir()), [])

    def test_persistent_default_profile_cannot_be_a_symlink_out(self):
        profiles = self.scratch / 'profiles'
        profiles.mkdir(exist_ok=True)
        elsewhere = self.home / 'real-chrome-profile'
        elsewhere.mkdir(exist_ok=True)
        (profiles / 'agent-abc123def456-pers').symlink_to(elsewhere)
        self.refused('-s=pers', 'open', '--persistent')
        self.assertEqual(self.handed('-s=fresh', 'open', '--persistent')['profile'],
                         f'{profiles}/agent-abc123def456-fresh')

    def test_scratch_directories_must_be_real_private_directories(self):
        agents = self.home / '.cache/playwright-cli/agents'
        for agent, plant in [('lnoutput', 'output'), ('lnstate', 'state'), ('lnprofiles', 'profiles'),
                             ('lnuploads', 'uploads'), ('lnagent', '')]:
            with self.subTest(plant=plant or 'the agent directory'):
                target = agents / agent / plant if plant else agents / agent
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(self.work)
                for args in [['snapshot'], ['state-save', 'x.json'], ['open', '--persistent'], ['upload', 'f.txt']]:
                    result = self.cli(*args, CLAUDE_CODE_SESSION_ID=agent)
                    if plant in ('', 'output') or plant == {'state-save': 'state', 'open': 'profiles',
                                                            'upload': 'uploads'}.get(args[0]):
                        self.assertEqual(result.returncode, 2, (args, result.stdout))
                        self.assertIn('not a symlink', result.stderr)
        self.assertEqual(list(self.work.iterdir()), [])
        loose = agents / 'looseagent/output'
        loose.mkdir(parents=True)
        loose.chmod(0o755)
        self.handed('snapshot', CLAUDE_CODE_SESSION_ID='looseagent')
        self.assertEqual(loose.stat().st_mode & 0o777, 0o700)

    def test_open_refuses_a_session_that_is_already_running(self):
        # a live registry entry for this agent's default session, as a subagent of the same Claude session leaves it,
        # on each platform's paths whatever the host
        for platform in ['linux', 'darwin']:
            with self.subTest(platform=platform):
                listener = self.live_session('agent-abc123def456', platform)
                self.refused('open', 'https://example.com', platform=platform)
                # other commands still reach it, and a session of one's own opens
                self.assertEqual(json.loads(self.cli('snapshot', platform=platform).stdout)['args']['session'],
                                 'agent-abc123def456')
                self.assertEqual(json.loads(self.cli('-s=task2', 'open', platform=platform).stdout)['args']['session'],
                                 'agent-abc123def456-task2')
                listener.close()  # gone: open may start it again
                self.assertEqual(json.loads(self.cli('open', platform=platform).stdout)['args']['session'],
                                 'agent-abc123def456')

    def test_without_a_session_id_every_call_of_one_agent_gets_the_same_id(self):
        env = {'HOME': str(self.home), 'PATH': os.environ['PATH']}
        command = f'node {shlex.quote(str(self.wrapper))} snapshot'
        sessions = set()
        for shell in [command, f'timeout 30 {command}', f'sh -c {shlex.quote(command)}']:
            result = subprocess.run([str(self.agents / 'agy'), '-c', f'echo $$; {shell}; exit $?'],
                                    capture_output=True, text=True, cwd=self.work, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            pid, report = result.stdout.split('\n', 1)
            sessions.add((pid, json.loads(report)['args']['session']))
        self.assertEqual({session for _, session in sessions}, {f'agent-p{pid}' for pid, _ in sessions})
        self.assertEqual(len(sessions), 3)  # one per agy process

    def test_delegates_take_the_id_of_their_own_agent_not_an_inherited_one(self):
        inherited = {'CLAUDE_CODE_SESSION_ID': 'parent-claude-session'}
        self.assertEqual(self.handed('snapshot', agent='claude', **inherited)['session'], 'agent-parentclaude')
        self.assertEqual(self.handed('snapshot', agent='codex', CODEX_THREAD_ID='thread-1', **inherited)['session'],
                         'agent-thread1')
        for agent in ['codex', 'agy']:  # no id of their own: their process, so parallel delegates differ
            with self.subTest(agent=agent):
                sessions = {self.handed('snapshot', agent=agent, **inherited)['session'] for _ in range(2)}
                self.assertEqual(len(sessions), 2, sessions)
                self.assertTrue(all(re.fullmatch(r'agent-p\d+', session) for session in sessions), sessions)

    def test_only_the_reviewed_versions_run(self):
        for manifest, field in [(self.prefix / 'node_modules/@playwright/cli/package.json', PIN),
                                (self.prefix / 'node_modules/playwright-core/package.json', CORE_LOCK['version'])]:
            with self.subTest(manifest=manifest.parent.name):
                original = manifest.read_text()
                try:
                    manifest.write_text(json.dumps({**json.loads(original), 'version': '9.9.9'}))
                    self.refused('snapshot')
                    self.assertIn('not the reviewed ' + field, self.cli('snapshot').stderr)
                finally:
                    manifest.write_text(original)
        self.handed('snapshot')

    def test_a_pin_bump_needs_the_program_call_reviewed_again(self):
        entry = real_package('node_modules/@playwright/cli') / 'playwright-cli.js'
        self.assertEqual(hashlib.sha256(entry.read_bytes()).hexdigest(), CLI_ENTRY_SHA256,
                         'the locked playwright-cli.js changed: re-review how the wrapper calls parseArgs and program() '
                         '(templates/playwright-cli-wrapper.js.j2), then update CLI_ENTRY_SHA256')

    def test_the_running_session_message_points_to_a_session_of_ones_own(self):
        self.live_session('agent-abc123def456', None)
        message = self.cli('open').stderr
        self.assertLess(message.index('-s=<task>'), message.index('close'), message)
        self.assertIn('pgrep -af "cliDaemon.js agent-abc123def456"', message)
        self.assertIn('exactly that', message)
        self.assertNotIn('pkill', message, 'the background guard refuses pkill -f')

FAKE_OPEN = '''#!/bin/bash
# stands in for /usr/bin/open: records the call, publishes a debugging port (unless FAKE_OPEN_NOPORT is set) and leaves
# a "Chrome" process behind: a sleep whose command line is the app's path and the flags, as ps shows Chrome's
printf '%s\\n' "$*" >> "$FAKE_OPEN_LOG"
while [ $# -gt 0 ]; do
  case "$1" in
    -a) app="$2"; shift;;
    --user-data-dir=*) dir="${1#--user-data-dir=}";;
  esac
  shift
done
[ -n "$FAKE_OPEN_NOPORT" ] || printf '4242\\n/devtools/browser/x\\n' > "$dir/DevToolsActivePort"
( exec -a "$app/Contents/MacOS/Chrome --headless=new --user-data-dir=$dir --no-first-run" sleep 300 >/dev/null 2>&1 & )
'''


@unittest.skipUnless(shutil.which('node') or os.environ.get('CI'), 'needs node')
class OpenChromeTests(unittest.TestCase):
    """macOS: the wrapper starts Chrome through `open -na` and has the package attach to its debugging port."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which('node'):
            raise AssertionError('node is missing: CI must run these tests, not skip them')
        cls.home = Path(tempfile.mkdtemp()).resolve()
        cls.agents = agent_parents(cls.home / 'agents')
        cls.prefix = cls.home / '.config/laptop-setup/playwright-cli'
        modules = cls.prefix / 'node_modules'
        (modules / '@playwright/cli').mkdir(parents=True)
        (modules / '@playwright/cli/package.json').write_text(json.dumps({'name': '@playwright/cli', 'version': PIN}))
        shutil.copytree(real_package(CORE), modules / 'playwright-core')
        program = modules / 'playwright-core/lib/tools/cli-client/program.js'
        with program.open('a') as handle:
            handle.write('\nprogram = %s;\n' % REPORT)
        (cls.prefix / '.playwright').mkdir()
        (cls.prefix / '.playwright/cli.config.json').write_text(json.dumps(
            {'browser': {'browserName': 'chromium', 'cdpEndpoint': None, 'launchOptions': {'headless': True}}}))
        cls.fake_open = cls.home / 'open'
        cls.fake_open.write_text(FAKE_OPEN)
        cls.fake_open.chmod(0o755)
        cls.log = cls.home / 'open.log'
        cls.app = cls.home / 'Fake Chrome.app'
        environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
        environment.filters['to_json'] = json.dumps
        environment.filters['bool'] = bool
        template = environment.from_string((ROOT / 'roles/claude/templates/playwright-cli-wrapper.js.j2').read_text())
        cls.wrapper = cls.prefix / 'wrapper.js'
        cls.wrapper.write_text(template.render(
            _pwcli_prefix=str(cls.prefix), _pwcli_pin=PIN, _pwcli_core_pin=CORE_LOCK['version'],
            _pwcli_scratch=str(cls.home / '.cache/playwright-cli/agents'), _pwcli_chrome_via_open=True,
            _pwcli_open_bin=str(cls.fake_open), _pwcli_chrome_path=str(cls.app / 'Contents/MacOS/Chrome')))
        cls.scratch = cls.home / '.cache/playwright-cli/agents/abc123def456'
        cls.chrome = cls.scratch / 'chrome'
        cls.work = cls.home / 'repo'
        cls.work.mkdir()

    @classmethod
    def tearDownClass(cls):
        subprocess.run(['pkill', '-f', '--', str(cls.app)])
        shutil.rmtree(cls.home)

    def setUp(self):
        self.log.unlink(missing_ok=True)

    def cli(self, *args, **extra):
        env = {'HOME': str(self.home), 'PATH': os.environ['PATH'], 'CLAUDE_CODE_SESSION_ID': 'abc-123-def-456-789',
               'FAKE_OPEN_LOG': str(self.log), **extra}
        return subprocess.run(under(self.agents / 'claude', ['node', self.wrapper, *args]), capture_output=True,
                              text=True, cwd=self.work, env=env)

    def alive(self, directory):
        return subprocess.run(['pgrep', '-f', '--', f'--user-data-dir={directory}'], capture_output=True).returncode == 0

    def opened(self, *args):
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)['args']

    def test_open_attaches_to_chrome_started_by_open_and_close_ends_it(self):
        data = self.chrome / 'agent-abc123def456/data'
        handed = self.opened('open', 'https://example.com')
        config = json.loads(Path(handed['config']).read_text())
        self.assertEqual(Path(handed['config']), self.chrome / 'agent-abc123def456/config.json')
        self.assertEqual(config['browser']['cdpEndpoint'], 'http://127.0.0.1:4242')
        self.assertEqual(config['browser']['launchOptions'], {'headless': True})
        self.assertNotIn('profile', handed)
        called = self.log.read_text().splitlines()
        self.assertEqual(len(called), 1)
        self.assertTrue(called[0].startswith(f'-n -a {self.app} --args --headless=new --remote-debugging-port=0 '),
                        called)
        self.assertIn(f'--user-data-dir={data} ', called[0])
        for flag in ['--disable-extensions', '--use-mock-keychain', '--password-store=basic', '--disable-sync']:
            self.assertIn(flag, called[0])
        features = [a for a in called[0].split(' ') if a.startswith('--disable-features')]
        self.assertEqual(features, ['--disable-features=MacAppCodeSignClone'], called)
        self.assertTrue(self.alive(data))
        self.assertEqual(self.cli('close').returncode, 0)
        self.assertFalse(self.alive(data))
        self.assertFalse(data.exists())
        self.assertEqual(list((self.chrome / 'agent-abc123def456').iterdir()), [])

    def test_headed_leaves_out_headless(self):
        self.opened('-s=headed', 'open', '--headed')
        self.assertNotIn('--headless', self.log.read_text())
        self.assertEqual(self.cli('-s=headed', 'close').returncode, 0)

    def test_a_persistent_profile_keeps_its_data_and_other_commands_start_nothing(self):
        profile = self.scratch / 'profiles/agent-abc123def456-pers'
        self.assertEqual(self.cli('snapshot').returncode, 0)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.cli('-s=nothing-open', 'close').returncode, 0)  # never opened: nothing to end
        self.opened('-s=pers', 'open', '--persistent')
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
        self.assertIn(f'--user-data-dir={profile} ', self.log.read_text())
        self.assertTrue(self.alive(profile))
        self.assertEqual(self.cli('-s=pers', 'close').returncode, 0)
        self.assertFalse(self.alive(profile))
        self.assertTrue(profile.is_dir())  # a persistent profile stays

    def test_a_profile_in_use_is_refused_and_its_chrome_is_left_alone(self):
        profile = self.scratch / 'profiles/shared'
        self.opened('-s=a', 'open', '--profile=shared')
        second = self.cli('-s=b', 'open', '--profile=shared')
        self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
        self.assertIn('in use by another session', second.stderr)
        self.assertTrue(self.alive(profile))
        self.assertEqual(self.cli('-s=a', 'close').returncode, 0)
        self.assertFalse(self.alive(profile))

    def test_profile_names_with_separators_are_refused(self):
        result = self.cli('open', '--profile=a/b')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse(self.log.exists())

    def test_open_stops_what_an_earlier_call_of_the_session_left_behind(self):
        data = self.chrome / 'agent-abc123def456-again/data'
        self.opened('-s=again', 'open')
        first = subprocess.run(['pgrep', '-f', '--', f'--user-data-dir={data}'], capture_output=True, text=True).stdout
        self.opened('-s=again', 'open')
        second = subprocess.run(['pgrep', '-f', '--', f'--user-data-dir={data}'], capture_output=True, text=True).stdout
        self.assertTrue(second.strip())
        self.assertFalse(set(first.split()) & set(second.split()))
        self.assertEqual(self.cli('-s=again', 'close').returncode, 0)

    def test_sessions_whose_names_look_alike_keep_separate_files(self):
        self.opened('-s=a', 'open')
        self.opened('-s=a.config', 'open')
        self.assertEqual(self.cli('-s=a.config', 'close').returncode, 0)
        self.assertTrue(self.alive(self.chrome / 'agent-abc123def456-a/data'))
        self.assertEqual(self.cli('-s=a', 'close').returncode, 0)
        self.assertFalse(self.alive(self.chrome / 'agent-abc123def456-a/data'))

    def test_no_port_in_time_ends_chrome_and_removes_what_was_made(self):
        result = self.cli('-s=noport', 'open', FAKE_OPEN_NOPORT='1')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('did not publish a debugging port', result.stderr)
        self.assertFalse(self.alive(self.chrome / 'agent-abc123def456-noport/data'))
        self.assertEqual(list((self.chrome / 'agent-abc123def456-noport').iterdir()), [])

    def test_close_trusts_a_marker_only_for_this_sessions_own_directories(self):
        victim = self.scratch / 'profiles/victim'
        victim.mkdir(parents=True, exist_ok=True)
        (victim / 'Cookies').write_text('x')
        self.opened('-s=forged', 'open')
        marker = self.chrome / 'agent-abc123def456-forged/marker.json'
        marker.write_text(json.dumps({'dir': str(victim), 'ephemeral': True}))
        self.assertEqual(self.cli('-s=forged', 'close').returncode, 0)
        self.assertEqual((victim / 'Cookies').read_text(), 'x')
        outside = self.home / 'outside'
        outside.mkdir()
        (outside / 'keep').write_text('x')
        marker.write_text(json.dumps({'dir': str(outside)}))
        self.assertEqual(self.cli('-s=forged', 'close').returncode, 0)
        self.assertTrue((outside / 'keep').exists())
        subprocess.run(['pkill', '-f', '--', f'--user-data-dir={self.chrome}/agent-abc123def456-forged'])

    def test_close_refuses_a_symlinked_session_directory_before_cleanup(self):
        self.opened('-s=linked', 'open')
        session = self.chrome / 'agent-abc123def456-linked'
        fixture = self.home / 'unrelated-session-fixture'
        fixture.mkdir()
        for name in ('marker.json', 'config.json'):
            (fixture / name).write_text('preserve')
        (fixture / 'data').mkdir()
        (fixture / 'data/marker').write_text('preserve')
        shutil.rmtree(session)
        session.symlink_to(fixture, target_is_directory=True)
        result = self.cli('-s=linked', 'close')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((fixture / 'marker.json').read_text(), 'preserve')
        self.assertEqual((fixture / 'config.json').read_text(), 'preserve')
        self.assertEqual((fixture / 'data/marker').read_text(), 'preserve')
        subprocess.run(['pkill', '-f', '--', f'--user-data-dir={session}/data'])

    def test_close_leaves_unrelated_processes_that_name_the_directory(self):
        data = self.chrome / 'agent-abc123def456-other/data'
        self.opened('-s=other', 'open')
        bystander = subprocess.Popen(['sh', '-c', 'sleep 300; :', 'sh', f'--user-data-dir={data}'])
        self.addCleanup(bystander.kill)
        self.assertEqual(self.cli('-s=other', 'close').returncode, 0)
        self.assertIsNone(bystander.poll())

    def test_a_stale_marker_does_not_end_another_sessions_chrome_on_the_same_profile(self):
        profile = self.scratch / 'profiles/stale'
        self.opened('-s=old', 'open', '--profile=stale')
        subprocess.run(['pkill', '-f', '--', f'--user-data-dir={profile}'])  # old's Chrome dies without a close
        self.opened('-s=new', 'open', '--profile=stale')
        self.assertTrue(self.alive(profile))
        self.assertEqual(self.cli('-s=old', 'close').returncode, 0)
        self.assertTrue(self.alive(profile))
        self.assertEqual(self.cli('-s=new', 'close').returncode, 0)
        self.assertFalse(self.alive(profile))

    def test_open_help_starts_no_chrome(self):
        self.cli('open', '--help')
        self.assertFalse(self.log.exists())

    def test_profile_names_with_spaces_are_refused(self):
        result = self.cli('open', '--profile=a b')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse(self.log.exists())

    def test_close_leaves_a_lookalike_directory_alone(self):
        data = self.chrome / 'agent-abc123def456-look/data'
        self.opened('-s=look', 'open')
        command = f'{self.app}/Contents/MacOS/Chrome --headless=new --user-data-dir={data}2'
        bystander = subprocess.Popen(['bash', '-c', 'exec -a "$0" sleep 300', command])
        self.addCleanup(bystander.kill)
        self.assertEqual(self.cli('-s=look', 'close').returncode, 0)
        self.assertIsNone(bystander.poll())


class CiTests(unittest.TestCase):
    def test_real_parser_tests_fail_without_node_under_ci(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty)
        result = subprocess.run([sys.executable, '-I', __file__, 'RealParserTests'], capture_output=True, text=True,
                                env={'PATH': str(empty), 'CI': 'true', 'HOME': os.environ.get('HOME', '/')})
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn('node is missing', result.stderr)



if __name__ == '__main__':
    unittest.main()
