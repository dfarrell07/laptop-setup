#!/usr/bin/env python3
"""delegate-cron (docs/delegate-cron.md): the cron parser and its next/previous-fire maths (steps, ranges, lists, aliases, the
day-of-month/day-of-week rule, Feb 29, year end, DST both ways), a tick against a fake delegate (catch-up once whatever the delay,
overlap, the max_runs cap, exit codes 3 waiting / 2 and 4 stopped, backoff, harvest, pruning,
stuck runs, elastic, pause, a held lock, a corrupt state file, log trim), the catalog rules, signing and verifying with a
real ssh-keygen key, the role's rendered files and the invariant that matters most: with the anchor account blocked, every
due task still runs through delegate, the script never names an account and never starts an LLM session. The signing tests
use a software ed25519 key (a touch key needs hardware), so they widen ALLOWED_KEY_TYPES in this process only; the touch
flag is tested with crafted security key signatures. Nothing here reaches a real delegate, account or timer."""
import base64
import contextlib
import datetime
import errno
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/delegate-cron.py'
SOURCE = SCRIPT.read_text()
GENERATOR = ROOT / 'scripts/gen-delegate-cron-example.py'
EXAMPLE = ROOT / 'roles/claude/files/delegate-cron-example/catalog.yml.example'
TASKS = ROOT / 'roles/claude/tasks/delegate_cron.yml'
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook') or 'ansible-playbook')
SSH_KEYGEN = shutil.which('ssh-keygen') or (os.environ.get('CI') and 'ssh-keygen')  # in CI a missing tool fails its tests: a skip looks like a pass
MARKER = 'PROMPT-TEXT-NEVER-LOGGED-7d3a'
SENTINEL = 'DIAG-SENTINEL-5e81'
SK = 'sk-ssh-ed25519@openssh.com'
HAVE_NY = os.path.exists('/usr/share/zoneinfo/America/New_York') or bool(os.environ.get('CI'))
try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:
    if os.environ.get('CI'):
        raise
    Ed25519PrivateKey = None

FAKE = '''#!%(python)s
"""A fake delegate. cfg.json (next to it) steers it; every call is appended to calls.jsonl."""
import json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, 'cfg.json')
cfg = json.load(open(CFG))
argv = sys.argv[1:]
with open(os.path.join(HERE, 'calls.jsonl'), 'a') as log:
    log.write(json.dumps({'argv': argv, 'env': dict(os.environ)}) + '\\n')


def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None


SCHED = (chr(10) + cfg['sched_line'] if 'sched_line' in cfg else
         chr(10) + "DELEGATE_SCHEDULED=1: a scheduled call; never uses another person" + chr(39) + "s account"
         if cfg.get('has_scheduled', True) else '')  # an older delegate prints no such line and ignores the variable
cmd = argv[0] if argv else ''
if cmd == 'run':
    if '--help' in argv and cfg.get('alt_usage'):  # a usage of another shape, without the scheduled line
        print('usage: delegate [-h] {run,pick}', file=sys.stderr)
        sys.exit(2)
    if '--help' in argv and cfg.get('no_usage'):  # the wrapper's plugin is not installed: no usage text, exit 127
        print('delegate: plugin not found', file=sys.stderr)
        sys.exit(127)
    if '--help' in argv:
        # like the real one: the usage goes to stderr with exit 2
        flags = (' [--web off] [--guard DIR]' if cfg.get('has_web', True) else '') if cfg.get('has_content', True) else ''
        if cfg.get('has_content', True) and cfg.get('has_confine', True):
            flags += ' [--confine]'
        print('usage: delegate run' + (' [--content CLASS]' if cfg.get('has_content', True) else '') + flags + SCHED, file=sys.stderr)
        sys.exit(2)
    if '--confine' in argv and not cfg.get('has_confine', True):  # like an older delegate: the flag is unknown
        print('delegate run: error: unrecognized arguments: --confine', file=sys.stderr)
        sys.exit(2)
    codes = cfg.get('run_codes', [])
    code = codes.pop(0) if codes else 0
    json.dump(cfg, open(CFG, 'w'))
    accounts = cfg.get('accounts', {'claude:personal': 'ok', 'agy:personal': 'ok', 'claude:work': 'ok'})
    content = opt('--content')
    eligible = [a for a, v in accounts.items() if v == 'ok' and (content != 'internal' or a.endswith(':work'))
                and (content != 'personal' or not a.endswith(':work'))]
    if opt('--target'):
        eligible = [a for a in eligible if a == opt('--target')]
    if code == 0 and not eligible:
        print('delegate: no allowed account has room', file=sys.stderr)
        sys.exit(3)
    if code != 0:
        print('delegate: forced exit %%d' %% code, file=sys.stderr)
        if cfg.get('noise'):
            print(cfg['noise'])
            print(cfg['noise'], file=sys.stderr)
        sys.exit(code)
    runs = os.path.join(os.environ['HOME'], '.cache', 'delegate', 'runs')
    os.makedirs(runs, exist_ok=True)
    n = len(os.listdir(runs)) + 1
    rundir = os.path.join(runs, '20261215T0600%%02d-%%06x' %% (n %% 60, n))
    os.makedirs(rundir)
    if cfg.get('result_files', 1):
        text = cfg.get('result_text')
        if text is None:
            text = 'VERDICT: ok, result of ' + os.path.basename(opt('--prompt-file')) + '\\n'
            tokens = [l.split()[1] for l in open(opt('--prompt-file')).read().splitlines()[:3] if l.startswith('SNAP-TOKEN: ')]
            if tokens and not cfg.get('ignore_token'):  # a model that follows the header
                text = text.rstrip('\\n') + ' [snap ' + tokens[0] + ']\\n'
        open(os.path.join(rundir, '1.md'), 'w').write(text)
    open(os.path.join(rundir, '1.status'), 'w').write(cfg.get('status_text', 'ok\\n'))
    # what the real one keeps: the prompt it read, and a plan with its start time and where it was called from
    open(os.path.join(rundir, 'prompt.md'), 'wb').write(open(opt('--prompt-file'), 'rb').read())
    json.dump({'started': time.time(), 'from': os.getcwd(), 'pid': os.getpid()}, open(os.path.join(rundir, 'plan.json'), 'w'))
    if cfg.get('noise'):
        print(cfg['noise'], file=sys.stderr)
    if cfg.get('run_output') is not None:
        print(cfg['run_output'])
        sys.exit(0)
    print(rundir)
    print('  started parallel: 1 %%s; working in /x' %% eligible[0])
    print('  next: delegate wait ' + rundir)
elif cmd == 'status':
    name = os.path.basename(argv[1])
    sys.exit(cfg.get('status', {}).get(name, cfg.get('status_default', 124)))
elif cmd == 'pick':
    if not cfg.get('has_pick', True):
        print('delegate: unknown command pick; see delegate --help', file=sys.stderr)
        sys.exit(2)
    if '--help' in argv and cfg.get('pick_help_code'):  # a broken install: no usage, a failing exit
        if cfg.get('pick_help_text'):
            print(cfg['pick_help_text'], file=sys.stderr)
        sys.exit(cfg['pick_help_code'])
    if '--help' in argv:
        flags = ' [--web {on,off}]' if cfg.get('pick_web', True) else ''
        flags += ' [--confine]' if cfg.get('pick_confine', True) else ''
        print('usage: delegate pick [--content CLASS]' + flags + ' ...' + SCHED, file=sys.stderr)
        sys.exit(2)
    if '--web' in argv and not cfg.get('pick_web', True):
        print('delegate pick: error: unrecognized arguments: --web', file=sys.stderr)
        sys.exit(2)
    if '--confine' in argv and not cfg.get('pick_confine', True):
        print('delegate pick: error: unrecognized arguments: --confine', file=sys.stderr)
        sys.exit(2)
    if cfg.get('noise'):
        print(cfg['noise'], file=sys.stderr)
    if cfg.get('pick_code'):  # a broken or signed-out delegate: no JSON, a failing exit
        print('delegate: not logged in', file=sys.stderr)
        sys.exit(cfg['pick_code'])
    if cfg.get('pick_swap'):  # a file changes while `pick` runs
        open(cfg['pick_swap']['path'], 'w').write(cfg['pick_swap']['text'])
    print(json.dumps(cfg.get('pick', {'action': 'skip', 'targets': []})))
else:
    sys.exit(2)
'''
GO = {'action': 'run', 'target': 'agy:personal'}


def local_ts(y, mo, d, h=0, mi=0):
    return datetime.datetime(y, mo, d, h, mi).timestamp()


def load(source=SOURCE):
    module = types.ModuleType('delegate_cron')
    module.__file__ = str(SCRIPT)
    exec(compile(source, str(SCRIPT), 'exec'), module.__dict__)  # noqa: S102 (the script under test)
    return module


def run_cli(module, argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, env or {}):
        code = module.main(argv)
    return code, out.getvalue(), err.getvalue()


def s(blob):
    return struct.pack('>I', len(blob)) + blob


def sk_sign(message, flags, namespace=b'delegate-cron'):
    """(public key line, armored SSHSIG) as a security key would make them, with the FIDO flags byte given (0x01 is the
    touch). A fresh software key stands in for the token."""
    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    app = b'ssh:'
    pub = s(SK.encode()) + s(raw) + s(app)
    tbs = b'SSHSIG' + s(namespace) + s(b'') + s(b'sha512') + s(hashlib.sha512(message).digest())
    signed = hashlib.sha256(app).digest() + bytes([flags]) + struct.pack('>I', 7) + hashlib.sha256(tbs).digest()
    sigblob = s(SK.encode()) + s(key.sign(signed)) + bytes([flags]) + struct.pack('>I', 7)
    blob = b'SSHSIG' + struct.pack('>I', 1) + s(pub) + s(namespace) + s(b'') + s(b'sha512') + s(sigblob)
    text = base64.b64encode(blob).decode()
    armored = ('-----BEGIN SSH SIGNATURE-----\n' + '\n'.join(text[i:i + 70] for i in range(0, len(text), 70)) +
               '\n-----END SSH SIGNATURE-----\n')
    return SK + ' ' + base64.b64encode(pub).decode(), armored.encode()


def task(task_id='t1', cron='30 6 * * *', kind='review', content='open', text=None, **extra):
    out = {'id': task_id, 'cron': cron, 'kind': kind, 'content': content, 'text': text or 'Review things for %s.\n' % task_id}
    out.update(extra)
    return out


class Env(object):
    """A temporary home with a catalog folder, a fake delegate, a software signing key and a fresh copy of the script."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='dc-test-')).resolve()  # the tool names real paths: macOS /var is /private/var
        os.chmod(self.tmp, 0o700)
        self.home = self.tmp / 'home'
        self.home.mkdir(mode=0o700)
        self.root = self.home / '.config' / 'laptop-setup' / 'delegate-cron'
        self.root.mkdir(parents=True, mode=0o700)
        self.fake = self.tmp / 'fake'
        self.fake.mkdir(parents=True)
        (self.fake / 'delegate').write_text(FAKE % {'python': sys.executable})
        os.chmod(self.fake / 'delegate', 0o755)
        self.cfg({})
        self.key = self.tmp / 'key'
        self.make_key(self.key)
        self.signers = self.home / '.config' / 'allowed_signers'
        self.pin(self.key)
        self.settings_path = self.tmp / 'settings.json'
        self.settings = {'catalog_dir': str(self.root), 'allowed_signers': str(self.signers), 'home': str(self.home),
                         'delegate': str(self.fake / 'delegate')}
        self.settings_path.write_text(json.dumps(self.settings))
        self.generation = 0
        self.dc = load()
        self.dc._HOME['path'] = str(self.home)
        self.dc.ALLOWED_KEY_TYPES = (SK, 'ssh-ed25519')
        self.dc.NOW[0] = None

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- the fake delegate
    def cfg(self, update, reset=False):
        path = self.fake / 'cfg.json'
        data = {} if reset or not path.exists() else json.loads(path.read_text())
        data.update(update)
        path.write_text(json.dumps(data))

    def calls(self, cmd=None, usage=False):
        """The calls delegate got; `--help` asks (the scheduled-mark probe and `check`) only with usage=True."""
        path = self.fake / 'calls.jsonl'
        rows = [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if (cmd is None or (r['argv'] and r['argv'][0] == cmd)) and (usage or '--help' not in r['argv'])]

    def runs(self):
        return self.calls('run')

    def finish(self, status=0):
        """Every run folder the fake made reports `status` (0 ok, 1 failed, 124 running)."""
        self.cfg({'status_default': status})

    # -- keys
    def make_key(self, path):
        subprocess.run([SSH_KEYGEN, '-q', '-t', 'ed25519', '-N', '', '-f', str(path)], check=True)

    def pin(self, key, mode='w'):
        pub = Path(str(key) + '.pub').read_text().split()
        with open(self.signers, mode) as handle:
            handle.write('delegate-cron namespaces="delegate-cron" %s %s\n' % (pub[0], pub[1]))
        os.chmod(self.signers, 0o600)

    # -- the catalog
    def write_catalog(self, tasks=None, settings=None, elastic=None, sign=True, extra=None):
        tasks = [task()] if tasks is None else tasks
        (self.root / 'prompts').mkdir(exist_ok=True, mode=0o700)
        entries = []
        for t in tasks:
            t = dict(t)
            text = t.pop('text')
            rel = t.pop('prompt', 'prompts/%s.txt' % t['id'])
            (self.root / rel).write_text(text)
            t.setdefault('sha256', hashlib.sha256(text.encode()).hexdigest())
            entries.append(dict(id=t.pop('id'), cron=t.pop('cron'), prompt=rel, **t))
        self.generation += 1  # every catalog written is newer than the one before, as an owner's signing would make it
        data = {'version': 1, 'generation': self.generation, 'settings': settings or {'max_runs': 2},
                'tasks': entries}
        if elastic:
            folder = settings.get('elastic', {}).get('prompts', 'elastic') if settings else 'elastic'
            (self.root / 'prompts' / folder).mkdir(exist_ok=True, mode=0o700)
            data['elastic_sha256'] = {}
            for name, text in elastic.items():
                (self.root / 'prompts' / folder / name).write_text(text)
                data['elastic_sha256'][name] = hashlib.sha256(text.encode()).hexdigest()
        data.update(extra or {})
        (self.root / 'catalog.yml').write_text(yaml.safe_dump(data, sort_keys=False))
        os.chmod(self.root / 'catalog.yml', 0o600)
        if sign:
            self.sign()

    def sign(self, key=None):
        code, out, err = run_cli(self.dc, ['--config', str(self.settings_path), 'sign', '--key', str(key or self.key)])
        assert code == 0, out + err

    def cli(self, *argv):
        return run_cli(self.dc, ['--config', str(self.settings_path)] + list(argv))

    def catalog_text(self):
        return (self.root / 'catalog.yml').read_text()

    # -- time
    def tick(self, at):
        self.dc.NOW[0] = at
        return self.dc.tick(self.settings)

    def state(self):
        return json.loads((self.root / 'state' / 'state.json').read_text())

    def log(self):
        path = self.root / 'log'
        return path.read_text() if path.exists() else ''

    def edit_state(self, fn):
        path = self.root / 'state' / 'state.json'
        data = json.loads(path.read_text())
        fn(data)
        path.write_text(json.dumps(data))


def with_env(fn):
    return fn


class Base(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get('TZ')
        os.environ['TZ'] = 'UTC'
        time.tzset()
        self.env = Env()
        self.addCleanup(self.env.close)
        self.addCleanup(self.restore_tz)
        self.day = (2026, 12, 15)

    def restore_tz(self):
        if self._tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = self._tz
        time.tzset()

    def at(self, h, mi, day=None):
        y, mo, d = day or self.day
        return local_ts(y, mo, d, h, mi)

    def edit_state(self, fn):
        self.env.edit_state(fn)

    def start_one(self, **kwargs):
        """One daily 06:30 task, the first tick at 06:00 (sets the scan start), a tick at 06:30 that starts it."""
        self.env.write_catalog([task(**kwargs)])
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))


# ---- cron maths ---------------------------------------------------------------------------------------------------------

class CronTests(Base):
    def test_fields_steps_ranges_lists_and_aliases(self):
        dc = self.env.dc
        c = dc.parse_cron('*/15 1-3,22 * * *')
        self.assertEqual(sorted(c.minutes), [0, 15, 30, 45])
        self.assertEqual(sorted(c.hours), [1, 2, 3, 22])
        self.assertEqual(sorted(dc.parse_cron('0-30/10 0-23/12 * * *').minutes), [0, 10, 20, 30])
        self.assertEqual(sorted(dc.parse_cron('0 0-23/12 * * *').hours), [0, 12])
        self.assertEqual(sorted(dc.parse_cron('0 0 * * 7').dows), [0])
        self.assertEqual(sorted(dc.parse_cron('0 0 * * 0,7').dows), [0])
        self.assertEqual(sorted(dc.parse_cron('0 0 * * 1-5').dows), [1, 2, 3, 4, 5])
        self.assertEqual(sorted(dc.parse_cron('@hourly').minutes), [0])
        self.assertEqual(len(dc.parse_cron('@hourly').hours), 24)
        self.assertEqual((sorted(dc.parse_cron('@daily').hours), sorted(dc.parse_cron('@daily').minutes)), ([0], [0]))
        self.assertEqual(sorted(dc.parse_cron('@weekly').dows), [0])

    def test_bad_cron_is_refused(self):
        dc = self.env.dc
        for bad in ('mon * * * *', '0 0 * jan *', '0 0 * * mon-fri', '5/10 * * * *', '60 * * * *', '* 24 * * *', '* * 0 * *',
                    '* * * 13 *', '* * * * 8', '*/0 * * * *', '1-70 * * * *', '5-1 * * * *', '* * * *', '* * * * * *',
                    '', '@monthly', '@reboot', '0 0 31 2 *', '0 0 30 2 *', '1- * * * *', ',1 * * * *', '-1 * * * *',
                    '0 0 * * 1#2', '0 0 L * *', 1, None, '*/-1 * * * *', '0 0 * * ?'):
            with self.assertRaises(dc.CronError, msg=repr(bad)):
                dc.parse_cron(bad)

    def nxt(self, expr, *when):
        dc = self.env.dc
        got = dc.next_after(dc.parse_cron(expr), datetime.datetime(*when))
        return got and got.strftime('%Y-%m-%d %H:%M')

    def prev(self, expr, *when):
        dc = self.env.dc
        got = dc.previous_at_or_before(dc.parse_cron(expr), datetime.datetime(*when))
        return got and got.strftime('%Y-%m-%d %H:%M')

    def test_next_fire(self):
        self.assertEqual(self.nxt('30 6 * * *', 2026, 12, 15, 6, 29), '2026-12-15 06:30')
        self.assertEqual(self.nxt('30 6 * * *', 2026, 12, 15, 6, 30), '2026-12-16 06:30')  # strictly after
        self.assertEqual(self.nxt('*/20 * * * *', 2026, 12, 15, 6, 41), '2026-12-15 07:00')
        self.assertEqual(self.nxt('0 5 * * 1', 2026, 12, 15, 4, 0), '2026-12-21 05:00')  # Tue -> next Monday
        self.assertEqual(self.nxt('30 6 * * 1-5', 2026, 12, 18, 7, 0), '2026-12-21 06:30')  # Friday -> Monday
        self.assertEqual(self.nxt('0 0 1 * *', 2026, 12, 15), '2027-01-01 00:00')
        self.assertEqual(self.nxt('@weekly', 2026, 12, 15), '2026-12-20 00:00')  # Sunday
        self.assertEqual(self.nxt('@hourly', 2026, 12, 15, 6, 30), '2026-12-15 07:00')
        self.assertEqual(self.nxt('0 0 * * 7', 2026, 12, 15), '2026-12-20 00:00')

    def test_year_end_and_leap_day(self):
        self.assertEqual(self.nxt('59 23 31 12 *', 2026, 12, 31, 23, 58), '2026-12-31 23:59')
        self.assertEqual(self.nxt('0 0 * * *', 2026, 12, 31, 23, 59), '2027-01-01 00:00')
        self.assertEqual(self.nxt('30 6 29 2 *', 2026, 3, 1), '2028-02-29 06:30')
        self.assertEqual(self.nxt('30 6 29 2 *', 2028, 2, 29, 6, 30), '2032-02-29 06:30')
        self.assertEqual(self.prev('30 6 29 2 *', 2026, 12, 15), '2024-02-29 06:30')
        self.assertEqual(self.nxt('0 0 * 2 *', 2027, 2, 28, 12, 0), '2028-02-01 00:00')

    def test_day_of_month_and_day_of_week_rule(self):
        # both restricted: either matches (vixie); one is *: both must
        self.assertEqual(self.nxt('0 0 13 * 5', 2026, 12, 1), '2026-12-04 00:00')  # Friday the 4th, not the 13th
        self.assertEqual(self.nxt('0 0 13 * 5', 2026, 12, 5), '2026-12-11 00:00')
        self.assertEqual(self.nxt('0 0 13 * 5', 2026, 12, 12), '2026-12-13 00:00')  # a Sunday: the 13th
        self.assertEqual(self.nxt('0 0 13 * *', 2026, 12, 1), '2026-12-13 00:00')
        self.assertEqual(self.nxt('0 0 * * 5', 2026, 12, 1), '2026-12-04 00:00')
        self.assertEqual(self.nxt('0 0 */2 * 1', 2026, 12, 1), '2026-12-07 00:00')  # */2 counts as a star: both must match

    def test_previous_fire(self):
        self.assertEqual(self.prev('30 6 * * *', 2026, 12, 15, 6, 30), '2026-12-15 06:30')  # at or before
        self.assertEqual(self.prev('30 6 * * *', 2026, 12, 15, 6, 29), '2026-12-14 06:30')
        self.assertEqual(self.prev('30 6 * * 1-5', 2026, 12, 20, 12, 0), '2026-12-18 06:30')  # Sunday -> Friday
        self.assertEqual(self.prev('0 0 * * *', 2027, 1, 1, 0, 0), '2027-01-01 00:00')
        self.assertEqual(self.prev('59 23 31 12 *', 2027, 1, 5), '2026-12-31 23:59')

    def test_occurrences_by_the_minute(self):
        dc = self.env.dc
        c = dc.parse_cron('*/10 * * * *')
        start = int(self.at(6, 0) // 60)
        got = dc.occurrences(c, start, start + 35)
        self.assertEqual([e - start for e, _ in got], [10, 20, 30])

    @unittest.skipUnless(HAVE_NY, 'no tz database')
    def test_spring_forward_fires_a_skipped_time_once(self):
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        dc = self.env.dc
        c = dc.parse_cron('30 2 * * *')  # 02:30 does not exist on 2026-03-08
        start = int(local_ts(2026, 3, 8, 1, 50) // 60)
        end = int(local_ts(2026, 3, 8, 4, 0) // 60)
        got = dc.occurrences(c, start, end)
        self.assertEqual(len(got), 1)
        self.assertEqual(datetime.datetime.fromtimestamp(got[0][0] * 60).strftime('%H:%M'), '03:00')
        # a time after the gap is not doubled, and an ordinary day fires at its own time
        self.assertEqual(len(dc.occurrences(dc.parse_cron('30 3 * * *'), start, end)), 1)
        day = int(local_ts(2026, 3, 9, 0, 0) // 60)
        self.assertEqual(len(dc.occurrences(c, day, day + 1440)), 1)

    @unittest.skipUnless(HAVE_NY, 'no tz database')
    def test_fall_back_fires_a_repeated_time_once(self):
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        dc = self.env.dc
        c = dc.parse_cron('30 1 * * *')  # 01:30 happens twice on 2026-11-01
        start = int((datetime.datetime(2026, 11, 1, 5, 0, tzinfo=datetime.timezone.utc).timestamp()) // 60)  # 01:00 EDT
        got = dc.occurrences(c, start, start + 240)
        self.assertEqual(len(got), 1)

    @unittest.skipUnless(HAVE_NY, 'no tz database')
    def test_fall_back_across_ticks_fires_once(self):
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        self.env.write_catalog([task(cron='30 1 * * *')])
        self.env.finish(0)
        utc = datetime.timezone.utc
        base = datetime.datetime(2026, 11, 1, 5, 0, tzinfo=utc).timestamp()  # 01:00 EDT
        for minutes in (-1 + 0, 29, 30, 31, 60 + 29, 60 + 30, 60 + 31, 130):
            self.env.tick(base + minutes * 60)
        self.assertEqual(len(self.env.runs()), 1)

    @unittest.skipUnless(HAVE_NY, 'no tz database')
    def test_spring_forward_across_ticks_fires_once(self):
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        self.env.write_catalog([task(cron='30 2 * * *')])
        self.env.finish(0)
        base = local_ts(2026, 3, 8, 1, 58)
        for minutes in (0, 1, 2, 3, 4, 60):
            self.env.tick(base + minutes * 60)
        self.assertEqual(len(self.env.runs()), 1)

    @unittest.skipUnless(HAVE_NY, 'no tz database')
    def test_fall_back_fires_two_repeated_times_once_each(self):
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        dc = self.env.dc
        c = dc.parse_cron('0,30 1 * * *')  # 01:00 and 01:30 both happen twice on 2026-11-01
        start = int(datetime.datetime(2026, 11, 1, 5, 0, tzinfo=datetime.timezone.utc).timestamp() // 60)  # 01:00 EDT
        self.assertEqual(len(dc.occurrences(c, start - 1, start + 240)), 2)

    @unittest.skipUnless(HAVE_NY, 'no tz database')
    def test_fall_back_of_two_fixed_times_fires_each_once_across_ticks(self):
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        self.env.write_catalog([task(cron='0,30 1 * * *')])
        self.env.finish(0)
        base = datetime.datetime(2026, 11, 1, 5, 0, tzinfo=datetime.timezone.utc).timestamp()  # 01:00 EDT
        for step in range(-1, 20):  # every ten minutes from 04:50 UTC to 08:00 UTC
            self.env.tick(base + step * 600)
        self.assertEqual(len(self.env.runs()), 2)

    @unittest.skipUnless(HAVE_NY, 'no tz database')
    def test_an_hourly_cron_still_follows_the_clock_through_a_fall_back(self):
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        self.env.write_catalog([task(cron='0 * * * *')])
        self.env.finish(0)
        base = datetime.datetime(2026, 11, 1, 4, 30, tzinfo=datetime.timezone.utc).timestamp()
        for step in range(0, 6):  # every hour at :30, 04:30 to 09:30 UTC
            self.env.tick(base + step * 3600)
        self.assertEqual(len(self.env.runs()), 5)  # 05, 06, 07, 08 and 09 UTC: the repeated wall hour is a real hour


# ---- ticks against the fake delegate ------------------------------------------------------------------------------------

class ArtifactsTests(Base):
    """The folders a scheduled run gets (docs/agent-artifacts.md)."""

    def start(self, content='internal', task_extra=None, **settings):
        self.env.settings.update(settings)
        self.start_one(content=content, **(task_extra or {}))
        argv = self.env.runs()[0]['argv']
        prompt = Path(argv[argv.index('--prompt-file') + 1]).read_text()
        return prompt, Path(self.env.settings['catalog_dir']) / 'jobs' / 't1'

    def written(self, prompt):
        return Path(prompt.split('Put what is worth keeping long term (binary files, files later runs need) in: ')[1]
                    .split('\n')[0])

    def test_the_prompt_names_the_folders_and_a_finished_run_is_published(self):
        prompt, job = self.start()
        run = self.written(prompt)
        kept = job / 'artifacts' / 'internal'
        self.assertEqual(run.parent, job / 'staging' / 'internal')
        self.assertTrue(run.is_dir())
        self.assertIn('Files kept from earlier runs (read only): %s\n' % kept, prompt)
        (run / 'report.bin').write_text('x')
        self.env.finish(0)
        self.env.tick(self.at(7, 0))
        self.assertEqual((kept / run.name / 'report.bin').read_text(), 'x')
        self.assertEqual(os.listdir(run.parent), [])

    def test_a_personal_run_publishes_into_the_drive_tree(self):
        drive = self.env.root / 'drive'
        (drive / 'owner').mkdir(parents=True)
        prompt, job = self.start('personal', artifacts_account='owner', drive_root=str(drive))
        (self.written(prompt) / 'a').write_text('x')
        self.env.finish(1)
        self.env.tick(self.at(7, 0))
        kept = drive / 'owner' / 'agent-artifacts' / 'jobs' / 't1'
        self.assertEqual(len(list(kept.glob('*/a'))), 1)
        self.assertEqual((job / 'artifacts' / 'personal').resolve(), kept.resolve())
        argv = self.env.runs()[0]['argv']  # delegate takes real folders only
        self.assertEqual(argv[argv.index('--allow-read') + 1], os.path.realpath(kept))

    def test_a_run_folder_that_cannot_be_made_does_not_stop_the_run(self):
        def full(staging):
            raise OSError(28, 'No space left on device')
        with mock.patch.object(self.env.dc.artifacts_module(), 'new_run', full):
            self.start_one()
        argv = self.env.runs()[0]['argv']
        self.assertEqual(Path(argv[argv.index('--prompt-file') + 1]).read_text(), 'Review things for t1.\n')
        self.assertNotIn('artifacts', self.env.state()['running'][0])
        self.assertIn('--confine', argv)  # still confined, with no folder of its own
        self.assertEqual([a for a in argv if a.startswith('--allow')], [])

    def test_a_prompt_that_cannot_be_staged_does_not_stop_the_tick(self):
        pruned = []
        real_prune = self.env.dc.prune_caches

        def spy(ctx, ts):
            pruned.append(ts)
            return real_prune(ctx, ts)
        full = OSError(28, 'No space left on device')
        self.env.write_catalog([task('t1', content='internal')])
        self.env.tick(self.at(6, 0))
        with mock.patch.object(self.env.dc, 'stage_prompt', side_effect=full), mock.patch.object(self.env.dc, 'prune_caches', spy):
            self.env.tick(self.at(6, 30))
        self.assertEqual(len(pruned), 1, 'the prunes that free space ran after the failed start')
        state = self.env.state()
        self.assertEqual(state['running'], [])
        self.assertEqual(state['launching'], [])
        self.assertEqual(state['last_tick'], int(self.at(6, 30)))
        self.assertEqual(state['tasks']['t1']['fails'], 1, 'counted as a failed start, tried again later')
        self.assertIsNotNone(state['tasks']['t1'].get('pending'))
        self.assertEqual(list((Path(self.env.settings['catalog_dir']) / 'state' / 'staged').iterdir()), [])
        self.assertIn('could not stage the prompt: [Errno 28] No space left on device', self.env.log())
        self.assertNotIn('tick failed', self.env.log())
        staging = Path(self.env.settings['catalog_dir']) / 'jobs' / 't1' / 'staging'
        self.assertEqual(list(staging.glob('*/*')), [], 'the empty run folder of the failed start was left behind')

    def test_a_prompt_written_in_part_is_removed_when_the_write_fails(self):
        staged = Path(self.env.settings['catalog_dir']) / 'state' / 'staged'
        real_write = os.write

        def full(fd, data):
            real_write(fd, bytes(data)[:3])
            raise OSError(28, 'No space left on device')
        ctx = mock.Mock(staged_dir=str(staged))
        staged.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(self.env.dc.os, 'write', full), self.assertRaises(OSError):
            self.env.dc.stage_prompt(ctx, 't1', b'a prompt')
        self.assertEqual(list(staged.iterdir()), [], 'a part-written prompt stayed in the staged folder')

    def test_a_prompt_whose_close_fails_is_removed(self):
        staged = Path(self.env.settings['catalog_dir']) / 'state' / 'staged'
        staged.mkdir(parents=True, exist_ok=True)
        real_close, seen = os.close, []

        def failing(fd):
            real_close(fd)
            if not seen:  # the first close is the prompt's file, the second the folder's descriptor
                seen.append(fd)
                raise OSError(5, 'Input/output error')
        with mock.patch.object(self.env.dc.os, 'close', failing), self.assertRaises(OSError):
            self.env.dc.stage_prompt(mock.Mock(staged_dir=str(staged)), 't1', b'a prompt')
        self.assertEqual(list(staged.iterdir()), [], 'a prompt whose close failed stayed in the staged folder')

    def result_folder(self):
        return next((self.env.root / 'results' / 't1').iterdir())

    def test_a_cut_run_keeps_the_findings_it_wrote_as_it_went(self):
        self.env.cfg({'result_files': 0})
        prompt, job = self.start()
        run = self.written(prompt)
        (run / 'findings.md').write_text('minor: a.py:3 swallows an error\n')
        (run / 'cursor.txt').write_text('covered: a.py\nnext: b.py\n')
        self.assertFalse((Path(self.env.state()['running'][0]['dir']) / '1.md').exists())
        self.env.finish(1)
        self.env.tick(self.at(6, 31))
        folder = self.result_folder()
        self.assertEqual((folder / 'findings.md').read_text(), 'minor: a.py:3 swallows an error\n')
        outcome = (folder / 'outcome').read_text()
        self.assertTrue(outcome.startswith('failed\n'))
        self.assertIn('findings 32 bytes (the answer is missing', outcome)
        # the cursor is published for the next run, which reads it from the kept folder
        self.assertEqual((job / 'artifacts' / 'internal' / run.name / 'cursor.txt').read_text(), 'covered: a.py\nnext: b.py\n')

    def harvested(self, answer, finish=0, findings='minor: a.py:3 swallows an error\nreported\n', task_extra=None):
        """One run that wrote findings.md, finished and harvested; -> its published folder."""
        self.env.cfg({'result_text': answer})
        prompt, job = self.start(task_extra=task_extra)
        run = self.written(prompt)
        if findings is not None:
            (run / 'findings.md').write_text(findings)
        (run / 'cursor.txt').write_text('covered: a.py\nnext: b.py\n')
        self.env.finish(finish)
        self.env.tick(self.at(6, 31))
        return job / 'artifacts' / 'internal' / run.name

    def test_an_ok_harvest_marks_the_kept_findings_as_reported(self):
        kept = self.harvested('VERDICT: minor, 1\n')
        self.assertEqual((kept / 'harvested-ok').read_text(), '')
        self.assertTrue((kept / 'findings.md').exists())

    def test_a_no_result_or_cut_run_leaves_no_marker_beside_its_findings(self):
        for case, answer, finish in (('no-result', '', 0), ('pointer', 'The findings are in findings.md\n', 0), ('failed', 'x', 1)):
            with self.subTest(case):
                self.setUp()
                kept = self.harvested(answer, finish)
                self.assertTrue((kept / 'findings.md').exists())  # the findings are kept, the claim that they were reported is not
                self.assertFalse((kept / 'harvested-ok').exists())

    def test_a_verdict_task_is_marked_whatever_word_follows_its_verdict(self):
        kept = self.harvested('VERDICT: no issues found\n')  # a verdict task needs the line, not one of our three words
        self.assertTrue((kept / 'harvested-ok').is_file())

    def test_a_filler_run_is_marked_only_when_its_answer_began_with_a_verdict(self):
        for answer, marked in (('Session limit reached\n', False), ('The findings are in findings.md\n', False), ('VERDICT: clean\n', True)):
            with self.subTest(answer):
                self.setUp()
                kept = self.harvested(answer, task_extra={'expect': 'any'})  # filler takes any text as an ok answer
                self.assertEqual((kept / 'harvested-ok').exists(), marked)

    def test_a_marker_the_run_planted_itself_is_removed_before_its_findings_are_kept(self):
        for plant in ('file', 'folder', 'full folder', 'link', 'in a read-only folder', 'in a folder with no mode'):
            for case, answer, finish in (('no-result', '', 0), ('failed', 'x', 1), ('ok', 'VERDICT: clean\n', 0)):
                with self.subTest('%s %s' % (plant, case)):
                    self.setUp()
                    self.env.cfg({'result_text': answer})
                    prompt, job = self.start()
                    run = self.written(prompt)
                    (run / 'findings.md').write_text('minor: a.py:3 x\nreported\n')
                    marker = run / 'harvested-ok'
                    if plant in ('file', 'in a read-only folder', 'in a folder with no mode'):
                        marker.write_text('')
                    elif plant == 'link':
                        marker.symlink_to(self.env.tmp)
                    else:
                        marker.mkdir()
                        if plant == 'full folder':
                            (marker / 'deep').mkdir()
                            (marker / 'deep' / 'x').write_text('x')
                    if plant in ('in a read-only folder', 'in a folder with no mode'):
                        os.chmod(run, 0o500 if plant == 'in a read-only folder' else 0)  # the scheduler takes that back before it unlinks
                    self.env.finish(finish)
                    self.env.tick(self.at(6, 31))
                    kept = job / 'artifacts' / 'internal' / run.name
                    self.assertTrue((kept / 'findings.md').exists())
                    if case == 'ok':  # the scheduler's own, fresh: a regular empty file
                        self.assertTrue((kept / 'harvested-ok').is_file() and not (kept / 'harvested-ok').is_symlink())
                    else:
                        self.assertFalse(os.path.lexists(kept / 'harvested-ok'))
                    self.assertTrue(self.env.tmp.exists())

    def test_a_marker_that_cannot_be_removed_keeps_the_folder_from_being_published(self):
        self.env.cfg({'result_text': 'VERDICT: clean\n'})
        prompt, job = self.start()
        run = self.written(prompt)
        (run / 'findings.md').write_text('minor: a.py:3 x\nreported\n')
        (run / 'harvested-ok').write_text('')
        self.env.finish(0)
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if path == 'harvested-ok':
                raise OSError(5, 'Input/output error')
            return real_unlink(path, *args, **kwargs)
        with mock.patch.object(os, 'unlink', unlink):
            self.env.tick(self.at(6, 31))
        self.assertFalse((job / 'artifacts' / 'internal' / run.name).exists())  # not published with the run's own marker
        self.assertIn('the run folder is not cleared of a harvested-ok', self.env.log())
        self.assertIn('not published: a harvested-ok could not be removed', self.env.log())

    def test_a_run_folder_reached_through_a_link_is_neither_chmodded_nor_cleared(self):
        self.env.cfg({'result_text': 'VERDICT: clean\n'})
        prompt, job = self.start()
        run = self.written(prompt)
        (run / 'findings.md').write_text('minor: a.py:3 x\nreported\n')
        (run / 'harvested-ok').write_text('')
        os.chmod(run, 0o500)
        staging = run.parent.parent  # a link above the class folder: only the path check sees it, the parent is opened with O_NOFOLLOW
        real = staging.with_name(staging.name + '-real')
        staging.rename(real)
        staging.symlink_to(real)
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        moved = real / run.parent.name / run.name
        self.assertEqual(os.stat(moved).st_mode & 0o777, 0o500)
        self.assertTrue((moved / 'harvested-ok').exists())
        self.assertIn('not published', self.env.log())
        os.chmod(moved, 0o700)

    def test_a_run_folder_with_no_mode_still_has_its_findings_in_the_results(self):
        self.env.cfg({'result_text': 'VERDICT: minor, 1\n'})
        prompt, job = self.start()
        run = self.written(prompt)
        (run / 'findings.md').write_text('minor: a.py:3 x\nreported\n')
        os.chmod(run, 0)
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        self.assertEqual((self.result_folder() / 'findings.md').read_text(), 'minor: a.py:3 x\nreported\n')
        self.assertTrue((job / 'artifacts' / 'internal' / run.name / 'harvested-ok').is_file())

    def test_a_link_swapped_in_for_the_run_folder_while_its_mode_is_restored_is_not_followed(self):
        for swap in ('the run folder', 'the folder above it'):
            with self.subTest(swap):
                self.setUp()
                self.env.cfg({'result_text': 'VERDICT: clean\n'})
                prompt, job = self.start()
                run = self.written(prompt)
                (run / 'findings.md').write_text('minor: a.py:3 x\nreported\n')
                victim = self.env.tmp / ('victim-' + swap.split()[-1])
                (victim / run.name).mkdir(parents=True)
                os.chmod(victim / run.name, 0o500)
                real_open = os.open
                swapped = []

                def racing_open(path, flags, *args, **kwargs):
                    if not swapped and swap == 'the run folder' and path == run.name and flags & getattr(os, 'O_PATH', 0):
                        swapped.append(1)
                        shutil.rmtree(run)
                        run.symlink_to(victim / run.name)
                    if not swapped and swap == 'the folder above it' and path == str(run.parent) and not kwargs.get('dir_fd'):
                        swapped.append(1)
                        run.parent.rename(run.parent.with_name('moved-away'))
                        run.parent.symlink_to(victim)
                    return real_open(path, flags, *args, **kwargs)
                with mock.patch.object(os, 'open', racing_open):
                    self.env.finish(0)
                    self.env.tick(self.at(6, 31))
                self.assertEqual(swapped, [1])
                self.assertEqual(os.stat(victim / run.name).st_mode & 0o777, 0o500)  # not chmodded through the link
                os.chmod(victim / run.name, 0o700)

    def restore_case(self, mode=0):
        """A run folder of the given mode in a catalog folder of its own: -> (ctx, run, folder, log lines)."""
        catalog = Path(tempfile.mkdtemp(dir=self.env.tmp))
        folder = catalog / 'jobs' / 'n' / 'staging' / 'internal' / 'r1'
        folder.mkdir(parents=True)
        os.chmod(folder, mode)
        lines = []
        ctx = types.SimpleNamespace(settings={'catalog_dir': str(catalog)}, log=lines.append)
        run = {'id': 't1', 'artifacts': {'kind': 'jobs', 'name': 'n', 'class': 'internal', 'run': 'r1'}}
        self.addCleanup(lambda: os.path.isdir(folder) and os.chmod(folder, 0o700))
        return ctx, run, folder, lines

    def test_a_run_folder_gets_exactly_the_owner_mode_back(self):
        for before in (0, 0o500, 0o777):
            with self.subTest(oct(before)):
                ctx, run, folder, lines = self.restore_case(before)
                self.env.dc.restore_folder_mode(ctx, run)
                self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)
                self.assertEqual(lines, [])

    def test_a_link_swapped_in_between_opening_the_folder_and_its_chmod_is_not_followed(self):
        ctx, run, folder, lines = self.restore_case(0)
        victim = self.env.tmp / 'victim-between'
        victim.mkdir()
        os.chmod(victim, 0o500)
        self.addCleanup(os.chmod, victim, 0o700)
        real_chmod = os.chmod

        def swapping(path, *args, **kwargs):
            if folder.is_dir() and not folder.is_symlink():
                folder.rename(folder.with_name('moved-away'))
                folder.symlink_to(victim)
            return real_chmod(path, *args, **kwargs)
        with mock.patch.object(os, 'chmod', swapping):
            self.env.dc.restore_folder_mode(ctx, run)
        self.assertEqual(os.stat(victim).st_mode & 0o777, 0o500)
        self.assertEqual(os.stat(folder.with_name('moved-away')).st_mode & 0o777, 0o700)  # the folder that was opened is the one restored
        os.chmod(folder.with_name('moved-away'), 0o700)

    def test_a_mode_that_cannot_be_restored_is_logged_whatever_the_reason(self):
        for error in (FileNotFoundError(2, 'No such file or directory'), ValueError('cannot use dir_fd and follow_symlinks together'),
                      NotImplementedError('chmod: follow_symlinks unavailable'), PermissionError(1, 'Operation not permitted')):
            with self.subTest(type(error).__name__):
                ctx, run, folder, lines = self.restore_case(0)
                with mock.patch.object(os, 'chmod', side_effect=error):
                    self.env.dc.restore_folder_mode(ctx, run)
                self.assertEqual(len(lines), 1)
                self.assertIn('the mode of the run folder is not restored', lines[0])

    def without_o_path(self):
        """macOS: no os.O_PATH, so the mode is set by name with follow_symlinks=False."""
        patch = mock.patch.dict(os.__dict__)
        patch.start()
        self.addCleanup(patch.stop)
        if hasattr(os, 'O_PATH'):
            del os.O_PATH

    def test_without_o_path_the_run_folder_gets_its_owner_mode_back_too(self):
        self.without_o_path()
        ctx, run, folder, lines = self.restore_case(0)
        self.env.dc.restore_folder_mode(ctx, run)
        self.assertEqual((os.stat(folder).st_mode & 0o777, lines), (0o700, []))

    def test_without_o_path_a_mode_that_cannot_be_restored_is_logged(self):
        self.without_o_path()
        ctx, run, folder, lines = self.restore_case(0)
        with mock.patch.object(os, 'chmod', side_effect=PermissionError(1, 'Operation not permitted')):
            self.env.dc.restore_folder_mode(ctx, run)
        self.assertEqual(len(lines), 1)
        self.assertIn('the mode of the run folder is not restored', lines[0])

    def test_without_o_path_a_link_swapped_in_before_the_chmod_is_not_followed(self):
        self.without_o_path()
        ctx, run, folder, lines = self.restore_case(0)
        victim = self.env.tmp / 'victim-fallback'
        victim.mkdir()
        os.chmod(victim, 0o500)
        self.addCleanup(os.chmod, victim, 0o700)
        real_chmod = os.chmod

        def swapping(path, *args, **kwargs):
            if folder.is_dir() and not folder.is_symlink():
                folder.rename(folder.with_name('moved-away'))
                folder.symlink_to(victim)
            return real_chmod(path, *args, **kwargs)
        with mock.patch.object(os, 'chmod', swapping):
            self.env.dc.restore_folder_mode(ctx, run)
        self.addCleanup(real_chmod, folder.with_name('moved-away'), 0o700)
        self.assertEqual(os.stat(victim).st_mode & 0o777, 0o500)

    def test_a_marker_is_not_written_into_a_run_folder_reached_through_a_linked_parent(self):
        ctx, run, folder, lines = self.restore_case(0o700)
        real_class = folder.parent
        elsewhere = self.env.tmp / 'elsewhere-class'
        real_class.rename(elsewhere)
        real_class.symlink_to(elsewhere)  # staging/internal is now a link; r1 with its findings is behind it
        (elsewhere / 'r1' / 'findings.md').write_text('x\nreported\n')
        self.env.dc.mark_harvested(ctx, run)
        self.assertEqual(sorted(os.listdir(elsewhere / 'r1')), ['findings.md'])

    def test_a_run_record_without_its_folder_names_logs_instead_of_stopping_the_harvest(self):
        ctx, run, folder, lines = self.restore_case(0)
        run['artifacts'] = {'kind': 'jobs'}
        self.env.dc.restore_folder_mode(ctx, run)
        self.assertEqual(len(lines), 1)
        self.assertIn('not restored', lines[0])

    def test_a_run_folder_that_is_gone_needs_no_restore_and_says_nothing(self):
        ctx, run, folder, lines = self.restore_case()
        folder.rmdir()
        self.env.dc.restore_folder_mode(ctx, run)
        self.assertEqual(lines, [])

    def test_a_run_folder_that_is_gone_says_nothing_without_an_o_path_too(self):
        ctx, run, folder, lines = self.restore_case()
        folder.rmdir()
        with mock.patch.dict(os.__dict__):
            if hasattr(os, 'O_PATH'):
                del os.O_PATH  # macOS: the fallback chmod by name
            self.env.dc.restore_folder_mode(ctx, run)
        self.assertEqual(lines, [])

    def test_a_run_without_findings_gets_no_marker_and_a_link_in_its_place_is_not_followed(self):
        kept = self.harvested('VERDICT: clean\n', findings=None)
        self.assertFalse((kept / 'harvested-ok').exists())
        self.setUp()
        prompt, job = self.start()
        run = self.written(prompt)
        (run / 'findings.md').write_text('x\n')
        secret = self.env.tmp / 'victim'
        secret.write_text('keep')
        (run / 'harvested-ok').symlink_to(secret)  # the run planted its own marker as a link
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        self.assertEqual(secret.read_text(), 'keep')

    def test_no_findings_file_is_no_line_and_a_link_is_never_followed(self):
        prompt, _job = self.start()
        run = self.written(prompt)
        secret = self.env.tmp / 'secret.md'
        secret.write_text('not for the results\n')
        (run / 'findings.md').symlink_to(secret)
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        folder = self.result_folder()
        self.assertFalse((folder / 'findings.md').exists())
        self.assertNotIn('findings', (folder / 'outcome').read_text())

    def test_a_second_name_for_another_file_is_never_copied(self):
        prompt, _job = self.start()
        run = self.written(prompt)
        secret = self.env.tmp / 'secret.md'
        secret.write_text('not for the results\n')
        os.link(secret, run / 'findings.md')  # the run made findings.md a second name for a file of the user's
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        folder = self.result_folder()
        self.assertFalse((folder / 'findings.md').exists())
        self.assertTrue((folder / 'outcome').read_text().startswith('ok\n'))
        self.assertIn('findings not copied', (self.env.root / 'log').read_text())

    def test_a_read_error_in_findings_does_not_change_the_outcome_and_a_half_copy_is_removed(self):
        prompt, _job = self.start()
        (self.written(prompt) / 'findings.md').write_text('minor: a.py:3\n')
        self.env.finish(0)
        real_write = os.fdopen

        class Broken:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def write(self, data):
                self.handle.write(data[:4])
                raise OSError(5, 'Input/output error')

        real_open, mine = os.open, set()

        def tracking(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if str(path).endswith('/findings.md') and args and args[0] & os.O_WRONLY:
                mine.add(fd)  # the copy's destination, not the run's own file
            return fd

        def broken(fd, mode='r', *args, **kwargs):
            handle = real_write(fd, mode, *args, **kwargs)
            if fd in mine:
                mine.discard(fd)  # descriptor numbers are reused
                return Broken(handle)
            return handle
        with mock.patch.object(self.env.dc.os, 'fdopen', broken), mock.patch.object(self.env.dc.os, 'open', tracking):
            self.env.tick(self.at(6, 31))
        folder = self.result_folder()
        self.assertFalse((folder / 'findings.md').exists())
        self.assertTrue((folder / 'outcome').read_text().startswith('ok\n'))

    def test_an_existing_destination_file_is_not_removed_by_a_failed_copy(self):
        prompt, _job = self.start()
        (self.written(prompt) / 'findings.md').write_text('minor: a.py:3\n')
        self.env.finish(0)
        real_open = os.open

        def exists(path, flags, *args, **kwargs):
            if str(path).endswith('/findings.md') and flags & os.O_EXCL:
                raise FileExistsError(17, 'File exists')  # something else already made it
            return real_open(path, flags, *args, **kwargs)
        with mock.patch.object(self.env.dc.os, 'open', exists), mock.patch.object(self.env.dc.os, 'unlink', wraps=os.unlink) as unlink:
            self.env.tick(self.at(6, 31))
        folders = [call.args[0] for call in unlink.call_args_list if str(call.args[0]).endswith('/findings.md')]
        self.assertEqual(folders, [])

    def test_a_read_error_on_findings_is_only_logged(self):
        prompt, _job = self.start()
        (self.written(prompt) / 'findings.md').write_text('minor: a.py:3\n')
        self.env.finish(0)

        real = self.env.dc._read_fd

        def eio(fd, cap, label):
            if label == 'findings.md':
                raise OSError(5, 'Input/output error')
            return real(fd, cap, label)
        with mock.patch.object(self.env.dc, '_read_fd', eio):
            self.env.tick(self.at(6, 31))
        self.assertTrue((self.result_folder() / 'outcome').read_text().startswith('ok\n'))
        self.assertIn('findings not copied', (self.env.root / 'log').read_text())

    def test_a_pipe_named_findings_is_not_read(self):
        prompt, _job = self.start()
        os.mkfifo(self.written(prompt) / 'findings.md')
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        folder = self.result_folder()
        self.assertFalse((folder / 'findings.md').exists())
        self.assertTrue((folder / 'outcome').read_text().startswith('ok\n'))

    def test_oversized_findings_are_not_copied_and_do_not_change_the_outcome(self):
        prompt, _job = self.start()
        run = self.written(prompt)
        (run / 'findings.md').write_text('x' * 200)
        self.env.finish(0)
        with mock.patch.object(self.env.dc, 'MAX_RESULT_FILE', 120):
            self.env.tick(self.at(6, 31))
        folder = self.result_folder()
        self.assertFalse((folder / 'findings.md').exists())
        self.assertTrue((folder / 'outcome').read_text().startswith('ok\n'))

    def test_findings_that_cannot_be_written_do_not_turn_an_answered_run_into_a_failure(self):
        prompt, _job = self.start()
        run = self.written(prompt)
        (run / 'findings.md').write_text('minor: a.py:3\n')
        self.env.finish(0)
        real_open = os.open

        def refuse(path, flags, *args, **kwargs):
            if str(path).endswith('/findings.md') and flags & os.O_WRONLY:
                raise OSError(28, 'No space left on device')
            return real_open(path, flags, *args, **kwargs)
        with mock.patch.object(self.env.dc.os, 'open', refuse):
            self.env.tick(self.at(6, 31))
        folder = self.result_folder()
        self.assertFalse((folder / 'findings.md').exists())
        self.assertTrue((folder / 'outcome').read_text().startswith('ok\n'))

    def test_a_run_delegate_stopped_gets_the_clock_time_not_the_zero_it_wrote(self):
        self.env.cfg({'status_text': 'stopped\n{"secs": 0}\n'})
        self.start_one(timeout_min=5)
        status = Path(self.env.state()['running'][0]['dir']) / '1.status'
        self.assertEqual(status.read_text(), 'stopped\n{"secs": 0}\n')
        self.env.tick(self.at(6, 33))
        self.env.finish(1)
        self.env.tick(self.at(6, 36))
        self.assertIn('seconds 360\nlimit_min 5\nhit_limit yes\ntiming estimated\n', (self.result_folder() / 'outcome').read_text())

    def test_every_run_records_how_long_it_took_and_whether_it_hit_its_limit(self):
        self.start_one(timeout_min=5)
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        folder = self.result_folder()
        self.assertIn('seconds 60\nlimit_min 5\nhit_limit no\n', (folder / 'outcome').read_text())
        last = self.env.state()['tasks']['t1']['last']
        self.assertEqual((last['secs'], last['limit_min']), (60, 5))
        self.assertRegex((self.env.root / 'runtimes.tsv').read_text(), r'Z\tt1\tok\t60\t5\tno\t0\n')
        self.assertIn('(1.0 of 5 min)', self.env.cli('status')[1])
        out = self.env.cli('runtimes')[1]
        self.assertRegex(out, r't1 +1 +1 +1\.0m +1\.0m +5m +0 +0')

    def test_a_failed_run_near_its_limit_counts_as_having_hit_it(self):
        self.start_one(timeout_min=5)
        self.env.tick(self.at(6, 33))  # a look in between: a longer gap would count as sleep
        self.env.finish(1)
        self.env.tick(self.at(6, 36))  # 6 minutes after the start: past 90% of 5
        self.assertIn('hit_limit yes\n', (self.result_folder() / 'outcome').read_text())
        self.assertRegex((self.env.root / 'runtimes.tsv').read_text(), r'\tt1\tfailed\t360\t5\tyes\t0\n')
        self.assertRegex(self.env.cli('runtimes')[1], r't1 +1 +0 +6\.0m +6\.0m +5m +1 +0')

    def test_runtimes_says_so_when_nothing_ran_and_skips_damaged_lines(self):
        self.assertIn('no runs recorded yet', self.env.cli('runtimes')[1])
        (self.env.root / 'runtimes.tsv').write_text('garbage\nx\tt1\tok\tNaN\t5\tno\t0\n')
        self.assertIn('no runs recorded yet', self.env.cli('runtimes')[1])

    def test_a_refused_start_leaves_no_run_folder(self):
        self.env.cfg({'run_codes': [3]})
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        job = Path(self.env.settings['catalog_dir']) / 'jobs' / 't1'
        self.assertEqual([os.listdir(p) for p in (job / 'staging').iterdir()], [[]])


class TickTests(Base):
    def test_first_tick_starts_nothing_and_the_due_minute_starts_one_run(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 31))  # first ever tick: no history to catch up
        self.assertEqual(self.env.runs(), [])
        self.env.tick(self.at(7, 0))
        self.assertEqual(self.env.runs(), [])
        self.env.tick(self.at(6, 0, (2026, 12, 16)))
        self.assertEqual(self.env.runs(), [])
        self.env.tick(self.at(6, 30, (2026, 12, 16)))
        self.assertEqual(len(self.env.runs()), 1)

    def test_the_run_command_line_is_exact_and_read_only(self):
        self.start_one(kind='audit', content='internal')
        argv = self.env.runs()[0]['argv']
        jobs = os.path.join(os.path.realpath(self.env.settings['catalog_dir']), 'jobs', 't1')
        run = argv[argv.index('--allow-write') + 1]
        self.assertEqual(os.path.dirname(run), os.path.join(jobs, 'staging', 'internal'))
        self.assertEqual(argv, ['run', '--kind', 'audit', '--content', 'internal', '--prompt-file', argv[6], '--confine',
                                '--allow-read', os.path.join(jobs, 'artifacts', 'internal'), '--allow-write', run,
                                '--web', 'off'])
        self.assertNotIn('--target', argv)
        self.assertNotIn('--diverse', argv)
        self.assertNotIn('--write', argv)
        self.assertNotIn('--in-place', argv)
        staged = Path(argv[6])
        self.assertEqual(staged.parent, self.env.root / 'state' / 'staged')
        self.assertTrue(staged.read_text().startswith('Review things for t1.\n\n<artifacts>\n'))  # the checked bytes first
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o400)

    def test_a_missed_tick_catches_up_once_and_never_twice(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(7, 15))  # the machine slept through 06:30
        self.assertEqual(len(self.env.runs()), 1)
        self.env.finish(0)
        for h, m in ((7, 16), (7, 40), (9, 0), (23, 59)):
            self.env.tick(self.at(h, m))
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(6, 29, (2026, 12, 16)))
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(6, 30, (2026, 12, 16)))
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_run_missed_by_hours_still_runs_once_when_the_machine_is_back(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(9, 45))  # 3 h 15 min late: there is no catch-up window
        self.assertEqual(len(self.env.runs()), 1)
        self.env.finish(0)
        self.env.tick(self.at(9, 50))
        self.assertEqual(len(self.env.runs()), 1)

    def test_days_off_run_a_daily_task_once_not_once_per_day(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(12, 0, (2026, 12, 25)))  # ten days later
        self.assertEqual(len(self.env.runs()), 1)
        self.env.finish(0)
        self.env.tick(self.at(12, 1, (2026, 12, 25)))
        self.assertEqual(len(self.env.runs()), 1)
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'ok')

    def test_weeks_off_still_run_a_weekly_task_once_though_its_fire_is_older_than_the_scan(self):
        self.env.write_catalog([task(cron='30 6 * * 1')])  # Mondays; 2026-12-14 is a Monday
        self.env.tick(self.at(6, 0, (2026, 12, 14)))
        self.env.tick(self.at(12, 0, (2027, 1, 6)))  # a Wednesday; the last Monday fire (01-04) is 56 hours back
        self.assertEqual(len(self.env.runs()), 1)
        self.env.finish(0)
        self.env.tick(self.at(12, 5, (2027, 1, 6)))
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(6, 30, (2027, 1, 11)))  # and the next Monday runs again
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_catch_up_fires_only_the_latest_of_several_missed_occurrences(self):
        self.env.write_catalog([task(cron='*/10 * * * *')], settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 55))  # 06:10 .. 06:50 were missed: one run, for 06:50
        self.assertEqual(len(self.env.runs()), 1)
        self.assertIn('superseded', self.env.log())

    def test_exit_3_waits_and_asks_again_every_five_minutes(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'run_codes': [3, 3, 3]})
        for m in range(30, 43):  # delegate reads an account's usage every five minutes: asking each minute learns nothing
            self.env.tick(self.at(6, m))
        self.assertEqual(len(self.env.runs()), 3)
        state = self.env.state()['tasks']['t1']
        self.assertFalse(state.get('fails'))
        self.assertFalse(state.get('stopped'))
        self.assertEqual(state['pending'], int(self.at(6, 30) // 60))
        self.env.tick(self.at(6, 45))  # delegate has room again
        self.assertEqual(len(self.env.runs()), 4)
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'started')
        self.assertEqual(self.env.log().count('waiting: no account has room'), 2)  # one line per reason per 10 minutes

    def test_waiting_has_no_time_limit_and_runs_once_when_an_account_has_room(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'accounts': {'claude:personal': 'blocked'}})
        for m in range(30, 60, 10):
            self.env.tick(self.at(6, m))
        self.env.tick(self.at(8, 31))
        self.env.tick(self.at(18, 31))  # twelve hours on
        self.assertIsNotNone(self.env.state()['tasks']['t1']['pending'])
        self.assertNotEqual((self.env.state()['tasks']['t1'].get('last') or {}).get('outcome'), 'missed')
        refused = len(self.env.runs())  # each refused try is a call that made no run
        self.env.cfg({'accounts': {'claude:personal': 'ok'}})
        self.env.tick(self.at(18, 36))
        self.assertEqual(len(self.env.runs()), refused + 1)
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'started')
        self.assertIsNone(self.env.state()['tasks']['t1']['pending'])

    def fill(self, path, size, age_s, at):
        path.mkdir(parents=True)
        (path / 'f').write_bytes(b'x' * size)
        stamp_ = at - age_s
        for each in (path / 'f', path, path.parent):
            os.utime(each, (stamp_, stamp_))

    def test_snapshots_over_the_total_cap_lose_the_oldest_unused_ones_first(self):
        self.env.write_catalog()
        at = self.at(6, 0)
        self.env.tick(at)
        snaps = self.env.root / 'state' / 'snap' / 't1'
        for i, (stamp_, age) in enumerate((('20261215T010000Z-1', 3000), ('20261215T020000Z-1', 2000),
                                           ('20261215T030000Z-1', 1000))):
            self.fill(snaps / stamp_ / 'main', 400, age, at)
        with mock.patch.object(self.env.dc, 'SNAP_TOTAL_MAX', 900):
            self.env.tick(self.at(6, 40))
        left = sorted(os.listdir(snaps))
        self.assertEqual(left, ['20261215T020000Z-1', '20261215T030000Z-1'])
        self.assertIn('all snapshots were over', self.env.log())

    def test_a_snapshot_a_run_or_a_queue_entry_uses_is_never_removed_for_the_cap(self):
        at = self.at(6, 0)
        snaps = self.env.root / 'state' / 'snap'
        used = ('20261215T010000Z-1', '20261215T020000Z-1')
        for owner, stamp_ in (('t1', used[0]), ('t2', used[1]), ('t1', '20261215T030000Z-1')):
            self.fill(snaps / owner / stamp_ / 'main', 400, 3000, at)
        logged = []
        ctx = types.SimpleNamespace(
            snap_dir=str(snaps), state_dir=str(self.env.root / 'state'), log=logged.append,
            state={'logged': {}, 'running': [{'snap': str(snaps / 't1' / used[0] / 'main')}], 'launching': [],
                   'tasks': {'t2': {'queue': [{'snap': str(snaps / 't2' / used[1] / 'main')}]}}})
        with mock.patch.object(self.env.dc, 'SNAP_TOTAL_MAX', 500):
            self.env.dc.prune_caches(ctx, at)
        self.assertEqual(os.listdir(snaps / 't1'), [used[0]])
        self.assertEqual(os.listdir(snaps / 't2'), [used[1]])

    def test_the_mirrors_folder_is_the_one_the_fetchers_write(self):
        self.assertEqual(self.env.dc.MIRRORS_FOLDER, self.env.dc.prefetch_module().CHECKOUT_MIRRORS)

    def test_a_tick_prunes_mirrors_without_loading_the_fetcher_module(self):
        self.env.write_catalog()
        at = self.at(6, 0)
        mirrors = self.env.root / 'state' / 'mirrors-checkout'
        self.env.tick(at)
        self.fill(mirrors / 'a__old.git', 400, 90000, at)
        with mock.patch.object(self.env.dc, 'MIRRORS_MAX', 100), \
                mock.patch.object(self.env.dc, 'prefetch_module', side_effect=self.env.dc.CronError('no module')):
            self.env.tick(self.at(6, 40))
        self.assertFalse((mirrors / 'a__old.git').exists())

    def test_mirrors_over_the_cap_lose_the_least_recently_fetched_first_and_only_as_many_as_needed(self):
        self.env.write_catalog()
        at = self.at(6, 0)
        self.env.tick(at)
        mirrors = self.env.root / 'state' / 'mirrors-checkout'
        self.fill(mirrors / 'a__old.git', 400, 90000, at)
        self.fill(mirrors / 'b__mid.git', 400, 50000, at)
        self.fill(mirrors / 'c__fresh.git', 100, 100, at)
        with mock.patch.object(self.env.dc, 'MIRRORS_MAX', 700):
            self.env.tick(self.at(6, 40))
        self.assertEqual(sorted(os.listdir(mirrors)), ['b__mid.git', 'c__fresh.git'])

    def test_a_mirror_fetched_within_the_hour_is_kept_even_when_it_alone_is_over_the_cap(self):
        self.env.write_catalog()
        at = self.at(6, 0)
        self.env.tick(at)
        mirrors = self.env.root / 'state' / 'mirrors-checkout'
        self.fill(mirrors / 'c__fresh.git', 400, 100, at)
        with mock.patch.object(self.env.dc, 'MIRRORS_MAX', 100):
            self.env.tick(self.at(6, 40))
        self.assertEqual(os.listdir(mirrors), ['c__fresh.git'])

    def test_a_link_in_the_mirrors_folder_is_not_a_mirror_and_counts_for_nothing(self):
        self.env.write_catalog()
        at = self.at(6, 0)
        self.env.tick(at)
        mirrors = self.env.root / 'state' / 'mirrors-checkout'
        self.fill(mirrors / 'a__old.git', 400, 90000, at)
        outside = self.env.root / 'outside'
        self.fill(outside, 400, 99000, at)
        (mirrors / 'z__link.git').symlink_to(outside)
        os.utime(mirrors / 'z__link.git', (at - 80000, at - 80000), follow_symlinks=False)
        with mock.patch.object(self.env.dc, 'MIRRORS_MAX', 500):  # the one real mirror fits; the link's target would not make two
            self.env.tick(self.at(6, 40))
        self.assertEqual(sorted(os.listdir(mirrors)), ['a__old.git', 'z__link.git'])
        self.assertTrue((outside / 'f').exists())

    def test_a_folder_of_another_name_in_the_mirrors_folder_is_never_removed(self):
        self.env.write_catalog()
        at = self.at(6, 0)
        self.env.tick(at)
        mirrors = self.env.root / 'state' / 'mirrors-checkout'
        self.fill(mirrors / 'a__old.git', 400, 90000, at)
        self.fill(mirrors / 'notes', 400, 95000, at)
        with mock.patch.object(self.env.dc, 'MIRRORS_MAX', 100):
            self.env.tick(self.at(6, 40))
        self.assertEqual(sorted(os.listdir(mirrors)), ['notes'])

    def test_the_caps_are_measured_every_half_hour_not_every_tick(self):
        self.env.write_catalog()
        at = self.at(6, 0)
        self.env.tick(at)
        mirrors = self.env.root / 'state' / 'mirrors-checkout'
        self.env.tick(self.at(6, 1))
        self.fill(mirrors / 'a__old.git', 400, 90000, at)
        with mock.patch.object(self.env.dc, 'MIRRORS_MAX', 100):
            self.env.tick(self.at(6, 2))
            self.assertTrue((mirrors / 'a__old.git').exists())  # checked a minute ago
            self.env.tick(self.at(6, 40))
        self.assertFalse((mirrors / 'a__old.git').exists())

    def test_the_waiting_log_line_comes_once_per_ten_minutes(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'accounts': {'claude:personal': 'blocked'}})
        for m in range(30, 45):
            self.env.tick(self.at(6, m))
        self.assertEqual(self.env.log().count('waiting: no account has room'), 2)  # 06:30 and 06:40

    def test_exit_4_stops_the_task_and_does_not_retry(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'run_codes': [4]})
        self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.runs()), 1)
        self.assertIn('STOPPED', self.env.log())
        for m in (31, 32, 45):
            self.env.tick(self.at(6, m))
        self.assertEqual(len(self.env.runs()), 1)
        self.assertIn('exit 4', self.env.state()['tasks']['t1']['stopped'])
        code, out, err = self.env.cli('resume')
        self.assertEqual(code, 0)
        self.env.tick(self.at(6, 46))
        self.assertEqual(len(self.env.runs()), 2)

    def test_exit_2_stops_the_task_too(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'run_codes': [2]})
        self.env.tick(self.at(6, 30))
        self.env.tick(self.at(6, 31))
        self.assertEqual(len(self.env.runs()), 1)
        self.assertIn('exit 2', self.env.state()['tasks']['t1']['stopped'])

    def test_a_delegate_without_confine_is_retried_and_stops_nothing(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'has_confine': False})  # the stub refuses the unknown flag itself, as an older delegate does
        self.env.tick(self.at(6, 30))
        self.assertFalse(self.env.state()['tasks']['t1'].get('stopped'))
        self.assertIn('delegate lacks --confine (update delegate)', self.env.log())
        self.assertEqual(len(self.env.runs()), 1)  # nothing started unconfined
        self.env.cfg({})
        self.env.tick(self.at(6, 46))
        self.assertEqual(len(self.env.runs()), 2)  # tried again, confined

    def test_a_delegate_that_ignores_the_scheduled_marker_starts_nothing_and_stops_nothing(self):
        self.env.write_catalog()
        self.env.cfg({'has_scheduled': False})  # older than claude-skills #194: it would use another person's account
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.assertFalse(self.env.state()['tasks'].get('t1', {}).get('stopped'))
        self.assertIn('delegate does not know DELEGATE_SCHEDULED (update delegate)', self.env.log())
        self.assertEqual(self.env.runs(), [])  # nothing was started, and no reservation was left behind
        self.assertEqual(self.env.state()['launching'], [])
        self.env.cfg({'has_scheduled': True})
        self.env.tick(self.at(6, 46))
        self.assertEqual(len(self.env.runs()), 1)

    def test_other_help_text_naming_the_variable_does_not_count_as_knowing_it(self):
        self.env.write_catalog()
        self.env.cfg({'sched_line': 'DELEGATE_SCHEDULED_DISABLED: not a thing'})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.assertEqual(self.env.runs(), [])
        self.assertIn('delegate does not know DELEGATE_SCHEDULED', self.env.log())

    def test_a_probe_that_fails_starts_nothing_whatever_the_reason(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        real = self.env.dc.delegate_call
        for n, (code, usage, why) in enumerate([(-1, '', 'not installed'), (-1, '', 'could not run'), (-1, '', 'timed out'),
                                                (2, "invalid choice: 'run'", ''), (2, 'usage: delegate run', '')]):
            def probe(settings, argv, timeout, _r=(code, usage, why), **kwargs):
                if argv[:2] == ['run', '--help']:
                    return _r
                return real(settings, argv, timeout, **kwargs)
            with mock.patch.object(self.env.dc, 'delegate_call', probe):
                self.env.tick(self.at(7 + n, 0))
            self.assertEqual(self.env.runs(), [], (code, usage, why))
            self.assertEqual(self.env.state()['launching'], [])
            self.assertFalse(self.env.state()['tasks'].get('t1', {}).get('stopped'))

    def test_the_delegate_found_on_path_is_the_one_probed_and_launched(self):
        """The probe and the launch must call the same executable: PATH is read once, so a second delegate that appears on it
        after the probe is never the one started."""
        first, second = self.env.root / 'bin1', self.env.root / 'bin2'
        for folder in (first, second):
            folder.mkdir()
            (folder / 'delegate').write_text('#!/bin/sh\nexit 0\n')
            os.chmod(folder / 'delegate', 0o755)
        settings = {'home': str(self.env.home)}
        with mock.patch.dict(os.environ, {'PATH': str(first)}):
            self.assertEqual(self.env.dc.find_delegate(settings), str(first / 'delegate'))
        with mock.patch.dict(os.environ, {'PATH': str(second)}):
            self.assertEqual(self.env.dc.find_delegate(settings), str(first / 'delegate'))
            self.assertEqual(self.env.dc.find_delegate({'home': str(self.env.home)}), str(second / 'delegate'))

    def test_a_delegate_without_web_off_is_retried_and_stops_nothing(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'run_codes': [2], 'has_web': False})
        self.env.tick(self.at(6, 30))
        self.assertFalse(self.env.state()['tasks']['t1'].get('stopped'))
        self.assertIn('delegate lacks --web (update delegate)', self.env.log())
        self.env.cfg({})
        self.env.tick(self.at(6, 46))
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_stopped_task_is_released_by_a_new_catalog(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'run_codes': [4]})
        self.env.tick(self.at(6, 30))
        self.env.write_catalog([task(text='Changed prompt.\n')])
        self.env.tick(self.at(6, 31))
        self.assertEqual(len(self.env.runs()), 2)

    def test_other_failures_back_off_5_10_20_minutes(self):
        self.env.write_catalog([task()], settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))
        self.env.cfg({'run_codes': [1, 1, 1, 1, 0]})
        self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(6, 34))  # inside the 5 minutes
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(6, 35))
        self.assertEqual(len(self.env.runs()), 2)
        self.env.tick(self.at(6, 44))  # 10 minutes
        self.assertEqual(len(self.env.runs()), 2)
        self.env.tick(self.at(6, 45))
        self.assertEqual(len(self.env.runs()), 3)
        self.env.tick(self.at(7, 4))  # 20 minutes
        self.assertEqual(len(self.env.runs()), 3)
        self.env.tick(self.at(7, 5))
        self.assertEqual(len(self.env.runs()), 4)
        self.env.tick(self.at(7, 24))  # stays at 20
        self.assertEqual(len(self.env.runs()), 4)
        self.env.tick(self.at(7, 25))
        self.assertEqual(len(self.env.runs()), 5)
        self.assertEqual(self.env.state()['tasks']['t1']['fails'], 0)

    def test_a_running_task_skips_its_next_occurrence_instead_of_overlapping(self):
        self.env.write_catalog([task(cron='*/10 * * * *')])
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 10))
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(6, 20))  # the first run is still going
        self.assertEqual(len(self.env.runs()), 1)
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'skipped-overlap')

    def test_max_runs_caps_how_many_go_at_once_and_the_rest_wait(self):
        tasks = [task('a'), task('b'), task('c')]
        self.env.write_catalog(tasks, settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.runs()), 2)
        self.assertEqual(len(self.env.state()['running']), 2)
        self.env.tick(self.at(6, 31))
        self.assertEqual(len(self.env.runs()), 2)
        self.env.cfg({'status': {'20261215T060001-000001': 0}})
        self.env.tick(self.at(6, 32))  # a finished: c may go
        self.assertEqual(len(self.env.runs()), 3)
        self.assertEqual(sorted(r['id'] for r in self.env.state()['running']), ['b', 'c'])

    def test_every_due_task_is_started_in_catalog_order(self):
        self.env.write_catalog([task('first'), task('second')], settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        names = [Path(r['argv'][6]).name for r in self.env.runs()]
        self.assertTrue(names[0].startswith('first-') and names[1].startswith('second-'))

    def test_a_task_with_a_changed_prompt_is_refused_and_reported(self):
        self.env.write_catalog([task('a'), task('b')])
        (self.env.root / 'prompts' / 'a.txt').write_text('swapped\n')
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.assertEqual(self.env.runs(), [])  # the catalog as a whole is not trusted: nothing starts
        self.assertIn('catalog not trusted', self.env.log())
        self.assertIn('prompts/a.txt changed', self.env.log())

    def test_a_prompt_changed_between_the_check_and_the_start_is_refused_for_that_task_alone(self):
        self.env.write_catalog([task('a'), task('b')])
        self.env.tick(self.at(6, 0))
        real = self.env.dc.trust_error

        def swap(settings, state=None):
            result = real(settings, state)
            (self.env.root / 'prompts' / 'a.txt').write_text('swapped after the check\n')
            return result

        with mock.patch.object(self.env.dc, 'trust_error', swap):
            self.env.tick(self.at(6, 30))
        self.assertEqual([Path(r['argv'][6]).name.split('-')[0] for r in self.env.runs()], ['b'])
        self.assertIn('task a refused: prompt prompts/a.txt changed', self.env.log())

    def test_unsigned_stale_and_tampered_catalogs_start_nothing_and_log_once(self):
        self.env.write_catalog(sign=False)
        for m in (0, 1, 2):
            self.env.tick(self.at(6, m))
        self.assertEqual(self.env.runs(), [])
        self.assertEqual(self.env.log().count('catalog not trusted'), 1)
        self.env.sign()
        self.env.tick(self.at(6, 32))  # the first trusted tick only sets the scan start: no history is replayed
        self.assertEqual(self.env.runs(), [])
        self.env.tick(self.at(6, 30, (2026, 12, 16)))
        self.assertEqual(len(self.env.runs()), 1)
        (self.env.root / 'catalog.yml').write_text(self.env.catalog_text() + '\n# edited after signing\n')
        self.env.finish(0)
        self.env.tick(self.at(6, 0, (2026, 12, 17)))
        self.env.tick(self.at(6, 30, (2026, 12, 17)))
        self.assertEqual(len(self.env.runs()), 1)
        self.assertGreaterEqual(self.env.log().count('catalog not trusted'), 2)  # logged again once the trust was lost anew

    def test_pause_starts_nothing_but_still_collects_results(self):
        self.start_one()
        self.assertEqual(len(self.env.runs()), 1)
        code, out, _ = self.env.cli('pause')
        self.assertEqual(code, 0)
        self.env.finish(0)
        self.env.tick(self.at(6, 0, (2026, 12, 16)))
        self.env.tick(self.at(6, 30, (2026, 12, 16)))
        self.assertEqual(len(self.env.runs()), 1)
        self.assertEqual(self.env.state()['running'], [])  # harvested while paused
        self.assertTrue(list((self.env.root / 'results' / 't1').iterdir()))
        self.env.cli('resume')
        self.env.tick(self.at(6, 40, (2026, 12, 16)))  # inside the window: the paused occurrence runs
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_pause_while_a_tick_works_holds_for_the_rest_of_that_tick_and_after_it(self):
        dc = self.env.dc
        self.env.write_catalog([task('t1'), task('t2')])
        self.env.tick(self.at(6, 0))
        real_stage, real_lock, paused = dc.stage_prompt, dc.Lock, []

        def stage(*args):  # the first start of the tick is being made when the owner types `pause`
            if not paused:
                with mock.patch.object(dc, 'Lock', lambda ctx, wait=0: real_lock(ctx)):  # not the 10 s wait for the tick
                    paused.append(self.env.cli('pause'))
            return real_stage(*args)
        with mock.patch.object(dc, 'stage_prompt', stage):
            self.env.tick(self.at(6, 30))
        self.assertEqual(paused[0][0], 0, paused)
        self.assertIn('paused', paused[0][1])
        self.assertEqual(len(self.env.runs()), 1)  # the start it was making, not the second task's
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        self.assertEqual(len(self.env.runs()), 1)  # that tick saved its state over the pause
        self.env.cli('resume')
        self.env.tick(self.at(6, 32))
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_pause_while_the_checkouts_are_copied_stops_that_start(self):
        dc = self.env.dc
        self.env.write_catalog([task('t1')])
        self.env.tick(self.at(6, 0))
        real_lock = dc.Lock

        def copies(*_args):  # the copies can take minutes: the owner types `pause` meanwhile
            with mock.patch.object(dc, 'Lock', lambda ctx, wait=0: real_lock(ctx)):
                self.env.cli('pause')
            return []
        with mock.patch.object(dc, 'checkout_copies', copies):
            self.env.tick(self.at(6, 30))
        self.assertEqual(self.env.runs(), [])

    def test_a_damaged_state_does_not_lift_a_pause(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cli('pause')
        (self.env.root / 'state/state.json').write_text('{')
        self.env.tick(self.at(6, 1))
        self.env.tick(self.at(6, 30))
        self.assertEqual(self.env.runs(), [])
        self.assertTrue(json.loads(self.env.cli('status', '--json')[1])['paused'])
        self.env.cli('resume')
        self.assertFalse(json.loads(self.env.cli('status', '--json')[1])['paused'])

    def test_a_held_lock_ends_the_tick_quietly(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        fd = os.open(str(self.env.root / 'state' / 'lock'), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = (self.env.root / 'state' / 'state.json').read_bytes()
            self.assertEqual(self.env.tick(self.at(6, 30)), 0)
            self.assertEqual(self.env.runs(), [])
            self.assertEqual((self.env.root / 'state' / 'state.json').read_bytes(), before)
            code, out, err = self.env.cli('run', 't1')
            self.assertEqual(code, 1)
            self.assertIn('a tick is working', err)
        finally:
            os.close(fd)
        self.env.tick(self.at(6, 31))
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_corrupt_state_file_is_moved_aside_and_does_not_replay_old_occurrences(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        (self.env.root / 'state' / 'state.json').write_text('{ not json')
        self.env.tick(self.at(7, 0))  # the 06:30 occurrence is inside the window but must not fire
        self.assertEqual(self.env.runs(), [])
        self.assertTrue(list((self.env.root / 'state').glob('state.json.bad-*')))
        self.assertIn('unreadable', self.env.log())
        self.env.tick(self.at(6, 30, (2026, 12, 16)))  # the scan restarted at 07:00 the day before: this one is new
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_state_file_of_the_wrong_shape_is_recovered_too(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        (self.env.root / 'state' / 'state.json').write_text('[1, 2]')
        self.assertEqual(self.env.tick(self.at(6, 31)), 0)
        self.assertTrue(list((self.env.root / 'state').glob('state.json.bad-*')))

    def test_an_empty_huge_or_linked_state_file_is_moved_aside_not_trusted(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        path = self.env.root / 'state' / 'state.json'
        other = self.env.tmp / 'other-state.json'
        other.write_text(path.read_text().replace('"seen"', '"paused": true, "seen"'))  # whole and well formed, but elsewhere
        for n, damage in enumerate((lambda: path.write_text(''), lambda: path.write_bytes(b'{"tasks": {}, "x": "' + b'a' * 10 ** 7 + b'"}'),
                                    lambda: (path.unlink(), path.symlink_to(other)))):
            damage()
            self.assertEqual(self.env.tick(self.at(6, 1 + n)), 0, n)
            self.assertEqual(len(list(path.parent.glob('state.json.bad-*'))), 1, n)
            self.assertFalse(path.is_symlink(), n)
            self.assertFalse(self.env.state().get('paused'), n)
            for bad in path.parent.glob('state.json.bad-*'):
                bad.unlink()
        self.assertIn('paused', other.read_text())  # the file the link named is left as it was

    def test_damaged_state_files_of_one_second_are_all_kept_and_at_most_five(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        path = self.env.root / 'state' / 'state.json'
        for n in range(2):  # two damages in the same second: the first copy is not overwritten
            path.write_text('{ broken %d' % n)
            self.assertEqual(self.env.tick(self.at(6, 1)), 0, n)
        kept = sorted(p.read_text() for p in path.parent.glob('state.json.bad-*'))
        self.assertEqual(kept, ['{ broken 0', '{ broken 1'])
        for n in range(2, 9):
            path.write_text('{ broken %d' % n)
            self.assertEqual(self.env.tick(self.at(6, n)), 0, n)
        kept = sorted(p.read_text() for p in path.parent.glob('state.json.bad-*'))
        self.assertEqual(kept, ['{ broken %d' % n for n in range(4, 9)])  # the newest five

    def test_damaged_state_files_made_while_the_clock_ran_ahead_still_leave_five_with_the_new_one(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        path = self.env.root / 'state' / 'state.json'
        for n in range(5):  # five kept copies named for a time an hour after the tick that follows
            stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(self.at(7, 0) + n))
            (path.parent / ('state.json.bad-' + stamp)).write_text('{ ahead %d' % n)
        path.write_text('{ broken new')
        self.assertEqual(self.env.tick(self.at(6, 1)), 0)
        kept = sorted(p.read_text() for p in path.parent.glob('state.json.bad-*'))
        self.assertEqual(len(kept), 5)
        self.assertIn('{ broken new', kept)

    def test_the_log_is_trimmed_and_its_lines_are_short(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        ctx = self.env.dc.Ctx(self.env.settings)
        for i in range(2000):
            ctx.log('line %d %s' % (i, 'x' * 300))
        size = (self.env.root / 'log').stat().st_size
        self.assertLessEqual(size, self.env.dc.LOG_MAX)
        ctx.log('y' * 5000)
        lines = (self.env.root / 'log').read_text().splitlines()
        self.assertTrue(all(len(l) <= 400 for l in lines))
        self.assertIn('line 1999', lines[-2])
        ctx.log('z' * 300)
        self.assertLessEqual((self.env.root / 'log').stat().st_size, self.env.dc.LOG_MAX)
        self.assertLess((self.env.root / 'log').stat().st_size, self.env.dc.LOG_MAX - 300 + 1)

    def test_the_log_drops_to_the_keep_size_when_it_passes_the_cap(self):
        ctx = self.env.dc.Ctx(self.env.settings)
        ctx.prepare()
        line = 'x' * 300
        for _ in range(1700):
            ctx.log(line)
        size = (self.env.root / 'log').stat().st_size
        self.assertLessEqual(size, self.env.dc.LOG_MAX)
        self.assertGreater(size, 0)
        sizes = set()
        for _ in range(300):
            ctx.log(line)
            sizes.add((self.env.root / 'log').stat().st_size)
        self.assertLessEqual(max(sizes), self.env.dc.LOG_MAX)
        self.assertLessEqual(min(sizes), self.env.dc.LOG_KEEP + 1000)  # a trim happened: down to about the keep size

    def test_prompt_text_never_reaches_the_log_or_the_state(self):
        self.start_one(text='Review %s now.\n' % MARKER)
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        self.assertNotIn(MARKER, self.env.log())
        self.assertNotIn(MARKER, (self.env.root / 'state' / 'state.json').read_text())
        out = self.env.cli('status')[1] + self.env.cli('plan')[1] + self.env.cli('results')[1]
        self.assertNotIn(MARKER, out)

    def test_the_child_environment_is_an_allowlist_and_always_marks_a_scheduled_call(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        leaked = {'GH_TOKEN': 'x', 'ANTHROPIC_API_KEY': 'k', 'SSH_AUTH_SOCK': '/s', 'DELEGATE_SCHEDULED': '0',
                  'DELEGATE_KNOB': 'dropped', 'AWS_SECRET_ACCESS_KEY': 'z'}
        with mock.patch.dict(os.environ, leaked):
            self.env.tick(self.at(6, 30))
        env = self.env.runs()[0]['env']
        self.assertEqual(env['DELEGATE_TIMEOUT'], '3000')  # the run's own limit, not one from the shell
        for name in ('GH_TOKEN', 'ANTHROPIC_API_KEY', 'SSH_AUTH_SOCK', 'AWS_SECRET_ACCESS_KEY'):
            self.assertNotIn(name, env)
        self.assertEqual(env['DELEGATE_SCHEDULED'], '1')  # set explicitly, whatever the shell had
        self.assertNotIn('DELEGATE_KNOB', env)  # a DELEGATE_* knob in the timer's environment is not passed on
        self.assertTrue(env['PATH'].startswith(str(self.env.home / '.local' / 'bin')))
        self.assertEqual(env['HOME'], str(self.env.home))
        allowed = set(self.env.dc.ENV_KEEP) | {'DELEGATE_SCHEDULED', 'DELEGATE_TIMEOUT'}
        # the shell and macOS add these to a child themselves (__CF_USER_TEXT_ENCODING comes from the system, not delegate-cron)
        self.assertLessEqual(set(env) - {'PWD', 'SHLVL', '_', 'LC_CTYPE', '__CF_USER_TEXT_ENCODING'}, allowed)

    def test_the_tick_deadline_stops_new_starts(self):
        self.env.write_catalog([task('a'), task('b')], settings={'max_runs': 4})
        self.env.tick(self.at(6, 0))
        with mock.patch.object(self.env.dc, 'TICK_DEADLINE', -1):
            self.env.tick(self.at(6, 30))
        self.assertEqual(self.env.runs(), [])
        self.env.tick(self.at(6, 31))
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_missing_catalog_folder_ends_the_tick_without_error(self):
        shutil.rmtree(self.env.root)
        code, out, err = self.env.cli('tick')
        self.assertEqual(code, 0)

    # -- what a child gets and what is kept of it

    def test_no_delegate_knob_but_the_scheduled_mark_reaches_a_child(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        knobs = {'DELEGATE_WRITE': '1', 'DELEGATE_SHARED_OK': '1', 'DELEGATE_ALLOW_SUBAGENTS': '1', 'DELEGATE_CONTENT': 'personal',
                 'DELEGATE_TIMEOUT': '9'}
        with mock.patch.dict(os.environ, knobs):
            self.env.tick(self.at(6, 30))
            self.env.finish(0)
            self.env.tick(self.at(6, 31))
        calls = self.env.calls()
        self.assertTrue({'run', 'status'} <= set(c['argv'][0] for c in calls))
        for call in calls:
            run = call['argv'][0] == 'run'
            self.assertEqual(sorted(k for k in call['env'] if k.startswith('DELEGATE_')),
                             ['DELEGATE_SCHEDULED'] + (['DELEGATE_TIMEOUT'] if run else []), call['argv'])
            if run:
                self.assertEqual(call['env']['DELEGATE_TIMEOUT'], '3000')

    def test_the_diagnostics_delegate_prints_never_reach_the_log_state_or_any_command(self):
        for code, words in ((1, 'exit 1'), (3, 'no account has room'), (4, 'content class refused'), (2, 'usage error')):
            self.setUp()
            self.env.write_catalog()
            self.env.cfg({'noise': SENTINEL, 'run_codes': [code]})  # the sentinel is on both of delegate's streams
            self.env.tick(self.at(6, 0))
            self.env.tick(self.at(6, 30))
            self.assertEqual(len(self.env.runs()), 1, code)
            self.assertIn(words, self.env.log() + self.env.cli('status', '--json')[1], code)
            self.assert_no_sentinel()
        self.setUp()
        self.env.write_catalog()
        self.env.cfg({'noise': SENTINEL})  # a run that starts: its stderr noise is not kept either
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.env.finish(1)
        self.env.tick(self.at(6, 31))
        self.assert_no_sentinel()

    def test_a_run_whose_output_carries_diagnostics_and_no_folder_is_not_quoted(self):
        self.env.write_catalog()
        self.env.cfg({'noise': SENTINEL, 'run_output': 'trouble: %s\n' % SENTINEL})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.state()['launching']), 1)
        self.assertIn('no usable run folder', self.env.log())
        self.assert_no_sentinel()

    def test_a_delegate_that_cannot_run_is_reported_in_our_words_only(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        real = subprocess.run

        def cannot_run(argv, *a, **k):
            if os.path.basename(argv[0]) == 'delegate':
                raise OSError('%s: exec format error' % SENTINEL)
            return real(argv, *a, **k)
        with mock.patch.object(self.env.dc.subprocess, 'run', cannot_run):
            self.env.tick(self.at(6, 30))
        self.assertIn('could not run', self.env.log())
        self.assert_no_sentinel()

    def assert_no_sentinel(self):
        shown = [self.env.log(), (self.env.root / 'state' / 'state.json').read_text()]
        for argv in (['status', '--json'], ['status'], ['plan'], ['results'], ['check']):
            shown.append(''.join(self.env.cli(*argv)[1:]))
        for text in shown:
            self.assertNotIn(SENTINEL, text)

    # -- the launch reservation

    def spy_on_run(self, fn):
        """delegate_call patched so that fn(argv) is called before each `delegate run`."""
        dc = self.env.dc
        real = dc.delegate_call

        def spy(settings, argv, timeout, **kwargs):
            if argv[0] == 'run' and '--help' not in argv:
                fn(argv)
            return real(settings, argv, timeout, **kwargs)
        return mock.patch.object(dc, 'delegate_call', spy)

    def test_the_start_is_reserved_in_the_saved_state_before_delegate_is_called(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        seen = []

        def look(argv):
            seen.append(json.loads((self.env.root / 'state' / 'state.json').read_text())['launching'])
            seen.append(Path(argv[argv.index('--prompt-file') + 1]).exists())
            seen.append(hashlib.sha256(Path(argv[argv.index('--prompt-file') + 1]).read_bytes()).hexdigest())
        with self.spy_on_run(look):
            self.env.tick(self.at(6, 30))
        self.assertEqual(len(seen[0]), 1)
        self.assertEqual(seen[0][0]['id'], 't1')
        self.assertEqual(seen[0][0]['sha'], seen[2])  # of the bytes delegate is given
        self.assertTrue(seen[1])
        self.assertEqual(self.env.state()['launching'], [])  # confirmed: it is a running run now
        self.assertEqual(len(self.env.state()['running']), 1)

    def test_a_crash_after_delegate_started_the_run_is_adopted_not_repeated(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        dc = self.env.dc
        real = dc.delegate_call

        def crash(settings, argv, timeout, **kwargs):
            out = real(settings, argv, timeout, **kwargs)
            if argv[0] == 'run' and '--help' not in argv:
                raise RuntimeError('the tick died here')
            return out
        with mock.patch.object(dc, 'delegate_call', crash):
            with self.assertRaises(RuntimeError):
                self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.runs()), 1)
        self.assertEqual(len(self.env.state()['launching']), 1)
        self.env.tick(self.at(6, 31))
        self.env.tick(self.at(6, 32))
        self.assertEqual(len(self.env.runs()), 1)  # not started a second time
        state = self.env.state()
        self.assertEqual((len(state['running']), state['launching']), (1, []))
        self.assertIsNone(state['tasks']['t1'].get('pending'))
        self.assertIn('adopted the run', self.env.log())
        self.assertEqual(state['tasks']['t1']['last']['outcome'], 'started')

    def test_a_crash_after_the_start_was_saved_does_not_leave_the_occurrence_due_again(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        dc = self.env.dc
        real = dc.try_task

        def crash(*args, **kwargs):
            out = real(*args, **kwargs)
            raise RuntimeError('the tick died after the start was saved')
        with mock.patch.object(dc, 'try_task', crash):
            with self.assertRaises(RuntimeError):
                self.env.tick(self.at(6, 30))
        state = self.env.state()
        self.assertEqual((len(state['running']), state['launching']), (1, []))
        self.assertIsNone(state['tasks']['t1'].get('pending'))  # used up in the save that made the run known
        self.assertEqual(state['tasks']['t1']['last_fired'], int(self.at(6, 30) // 60))
        self.env.finish(0)
        self.env.tick(self.at(6, 31))  # the run is harvested first
        self.env.tick(self.at(6, 32))
        self.assertEqual(len(self.env.runs()), 1)

    def test_exit_0_with_output_that_names_no_folder_is_adopted_not_failed_or_repeated(self):
        self.env.write_catalog()
        self.env.cfg({'run_output': 'this is not a run folder\n'})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        state = self.env.state()
        self.assertEqual((state['running'], len(state['launching'])), ([], 1))
        self.assertEqual(state['tasks']['t1'].get('fails', 0), 0)  # delegate said it started: not a failed start
        self.env.tick(self.at(6, 31))
        self.assertEqual(len(self.env.runs()), 1)
        state = self.env.state()
        self.assertEqual((len(state['running']), state['launching']), (1, []))

    def test_a_start_whose_recorded_prompt_is_longer_than_a_catalog_file_is_still_adopted(self):
        # a queued item's prompt is the pinned one plus the SNAP header, so it can pass the cap on a catalog file
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        calls, patch = self.timed_out_start()
        with patch:
            self.env.tick(self.at(6, 30))
        reserved = self.env.state()['launching'][0]
        run = self.env.home / '.cache' / 'delegate' / 'runs' / '20261215T063000-aaaaaa'
        run.mkdir(parents=True)
        staged = Path(reserved['staged']).read_bytes()
        (run / 'prompt.md').write_bytes(staged + b'x' * self.env.dc.MAX_FILE)
        (run / 'plan.json').write_text(json.dumps({'started': reserved['real'] + 1, 'from': str(self.env.home)}))
        self.env.tick(self.at(6, 31))
        state = self.env.state()
        self.assertEqual(([r['dir'] for r in state['running']], state['launching']), ([str(run)], []))
        self.assertEqual(state['tasks']['t1']['last_started_at'], reserved['at'])

    def test_a_prompt_with_carriage_returns_is_staged_as_delegate_will_record_it(self):
        # delegate reads the prompt as text, which turns CR LF into LF: other bytes would never match an unconfirmed start
        self.env.write_catalog([task(text='one\r\ntwo\rthree\n')])
        self.env.tick(self.at(6, 0))
        calls, patch = self.timed_out_start()
        with patch:
            self.env.tick(self.at(6, 30))
        reserved = self.env.state()['launching'][0]
        self.assertTrue(Path(reserved['staged']).read_bytes().startswith(b'one\ntwo\nthree\n\n<artifacts>\n'))

    def timed_out_start(self):
        calls = []
        real = self.env.dc.delegate_call

        def slow(settings, argv, timeout, **kwargs):
            if argv[0] == 'run' and '--help' not in argv:
                calls.append(argv)
                return -1, '', 'timed out'
            return real(settings, argv, timeout, **kwargs)
        return calls, mock.patch.object(self.env.dc, 'delegate_call', slow)

    def test_a_timed_out_start_is_kept_until_the_grace_ends_and_blocks_a_second_start(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        calls, patch = self.timed_out_start()
        with patch:
            self.env.tick(self.at(6, 30))
            self.env.tick(self.at(6, 31))
            self.env.tick(self.at(6, 40))
        self.assertEqual(len(calls), 1)
        reserved = self.env.state()['launching']
        self.assertEqual(len(reserved), 1)
        self.assertTrue(Path(reserved[0]['staged']).exists())
        self.assertEqual(self.env.cli('status', '--json')[1].count('"launching": 1'), 1)
        old = reserved[0]['staged']
        self.edit_state(lambda d: d['launching'][0].update(real=time.time() - 1000))
        with patch:
            self.env.tick(self.at(6, 41))
        self.assertIn('let go', self.env.log())
        self.assertFalse(Path(old).exists())
        last = json.loads(self.env.cli('status', '--json')[1])['tasks']['t1']['last']
        self.assertEqual((last['outcome'], last['run']), ('lost', None))  # status says the start never happened
        # a delegate that hangs (a login it waits for) is not called again at once: the lost start backs off like a failed run
        self.assertEqual((len(calls), self.env.state()['tasks']['t1'].get('bad')), (1, 1))
        with patch:
            self.env.tick(self.at(6, 45))
        self.assertEqual(len(calls), 1)
        with patch:
            self.env.tick(self.at(6, 47))
        self.assertEqual(len(calls), 2)  # only now is the task started again

    def test_a_reservation_with_a_time_that_is_not_a_real_one_is_still_let_go(self):
        # NaN or infinity (json reads both) or a time far ahead never passes the grace test: the task would be blocked forever
        for bad in (float('nan'), float('inf'), time.time() + 10 ** 9):
            self.setUp()
            self.env.write_catalog()
            self.env.tick(self.at(6, 0))
            calls, patch = self.timed_out_start()
            with patch:
                self.env.tick(self.at(6, 30))
            self.edit_state(lambda d: d['launching'][0].update(real=bad))
            with patch:
                self.env.tick(self.at(6, 31))
            reserved = self.env.state()['launching']
            self.assertEqual(len(reserved), 1, bad)
            self.assertTrue(math.isfinite(reserved[0]['real']) and reserved[0]['real'] <= time.time(), bad)
            self.edit_state(lambda d: d['launching'][0].update(real=time.time() - 1000))
            with patch:
                self.env.tick(self.at(6, 41))
            self.assertIn('let go', self.env.log(), bad)
            with patch:
                self.env.tick(self.at(6, 47))  # after the lost start's back-off
            self.assertEqual(len(calls), 2, bad)

    def test_a_run_listed_twice_is_harvested_and_counted_once(self):
        self.start_one()
        self.edit_state(lambda d: d['running'].append(dict(d['running'][0])))
        self.env.finish(1)
        self.env.tick(self.at(6, 31))
        st = self.env.state()['tasks']['t1']
        self.assertEqual((st['last']['outcome'], st.get('bad')), ('failed', 1))
        self.assertIn('1 malformed entry dropped', self.env.log())

    def test_results_kept_from_a_clock_that_ran_ahead_are_pruned_before_the_new_one(self):
        # a clock that was years ahead for a while named its result folders after that time: once it is right again they must
        # not outlive every new result (by name a new one is the oldest, so it was removed the moment it was made)
        folder = self.env.root / 'results' / 't1'
        folder.mkdir(parents=True)
        for n in range(self.env.dc.KEEP_RESULTS):
            (folder / ('20301215T0600%02dZ' % n)).mkdir()
        self.start_one()
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        last = self.env.state()['tasks']['t1']['last']
        self.assertEqual(last['outcome'], 'ok')
        self.assertTrue(Path(last['results']).is_dir())
        self.assertEqual(len([p for p in folder.iterdir()]), self.env.dc.KEEP_RESULTS)
        self.assertFalse((folder / '20301215T060000Z').exists())

    def test_the_new_result_is_kept_after_a_clock_that_ran_a_few_hours_ahead(self):
        # under a day ahead the old folders still sort as newest: the one just made must not be the one pruned
        folder = self.env.root / 'results' / 't1'
        folder.mkdir(parents=True)
        ahead = time.strftime('%Y%m%dT%H%M', time.gmtime(self.at(6, 31) + 12 * 3600))
        for n in range(self.env.dc.KEEP_RESULTS):
            (folder / ('%s%02dZ' % (ahead, n))).mkdir()
        self.start_one()
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        last = self.env.state()['tasks']['t1']['last']
        self.assertTrue(Path(last['results']).is_dir())
        self.assertEqual(len([p for p in folder.iterdir()]), self.env.dc.KEEP_RESULTS)
        self.assertFalse((folder / ('%s00Z' % ahead)).exists())

    def test_results_of_one_second_are_pruned_in_the_order_they_were_made(self):
        folder = self.env.tmp / 'res'
        folder.mkdir()
        names = ['20261215T060000Z'] + ['20261215T060000Z-%d' % n for n in range(2, 13)]
        for name in names:
            (folder / name).mkdir()
        self.env.dc.prune_results(str(folder), 3)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted(names[-3:]))

    def test_a_run_folder_that_is_not_the_reserved_launch_is_not_adopted(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        calls, patch = self.timed_out_start()
        with patch:
            self.env.tick(self.at(6, 30))
        runs = self.env.home / '.cache' / 'delegate' / 'runs'
        runs.mkdir(parents=True, exist_ok=True)
        same = Path(self.env.state()['launching'][0]['staged']).read_bytes()  # what was staged: the task's prompt and what start_run adds
        cases = [('20261215T060101-aaaaaa', time.time() + 1, str(self.env.home), same[:-1] + b'!'),  # not our bytes, same length
                 ('20261215T060102-bbbbbb', time.time() - 500, str(self.env.home), same),  # older than the reservation
                 ('20261215T060103-cccccc', time.time() + 1, '/somewhere/else', same)]  # called from elsewhere
        for name, started, where, prompt in cases:
            (runs / name).mkdir()
            (runs / name / 'prompt.md').write_bytes(prompt)
            (runs / name / 'plan.json').write_text(json.dumps({'started': started, 'from': where}))
        (runs / '20261215T060104-dddddd').mkdir()  # no plan at all
        link = runs / '20261215T060105-eeeeee'
        link.symlink_to(runs / cases[0][0])
        with patch:
            self.env.tick(self.at(6, 31))
        state = self.env.state()
        self.assertEqual((state['running'], len(state['launching'])), ([], 1))
        self.assertNotIn('adopted', self.env.log())
        # the control: with nothing wrong the same folder is adopted
        (runs / cases[1][0] / 'plan.json').write_text(json.dumps({'started': time.time() + 1, 'from': str(self.env.home)}))
        with patch:
            self.env.tick(self.at(6, 32))
        self.assertEqual([os.path.basename(r['dir']) for r in self.env.state()['running']], [cases[1][0]])

    def test_a_queued_item_waits_while_a_run_of_the_same_item_is_going(self):
        dc = self.env.dc
        ctx = dc.Ctx(self.env.settings)
        ctx.prepare()
        ctx.load_state()
        cat = types.SimpleNamespace(max_runs=4, tasks=[{'id': 'prs', 'prefetch': {'fetcher': 'x'}}])
        for key in ('running', 'launching'):
            for busy, started in (('pr7', ['pr8']), ('pr9', ['pr7', 'pr8'])):
                with self.subTest(key=key, busy=busy):
                    ctx.state.update(running=[], launching=[])
                    ctx.state[key] = [{'id': 'prs', 'item': busy, 'elastic': False}]
                    ctx.task_state('prs')['queue'] = [{'item': i, 'snap': '/none', 'at': 1000} for i in ('pr7', 'pr8')]
                    asked = []
                    with mock.patch.object(dc, 'try_task', lambda c, k, t, due, entry: asked.append(entry['item']) or ('started', '')):
                        dc.process_queues(ctx, cat, 1000, time.monotonic() + 60)
                    self.assertEqual(asked, started)

    def test_a_paused_scheduler_starts_no_queued_item_whoever_asks(self):
        # `delegate-cron run` of a fetching task reaches the queue without the tick's own look at the pause
        dc = self.env.dc
        ctx = dc.Ctx(self.env.settings)
        ctx.prepare()
        ctx.load_state()
        cat = types.SimpleNamespace(max_runs=4, tasks=[{'id': 'prs', 'prefetch': {'fetcher': 'x'}}])
        ctx.task_state('prs')['queue'] = [{'item': 'pr7', 'snap': '/none', 'at': 1000}]
        asked = []
        with mock.patch.object(dc, 'try_task', lambda *a, **k: asked.append(1) or ('started', '')):
            ctx.state['paused'] = True
            dc.process_queues(ctx, cat, 1000, time.monotonic() + 60)
            self.assertEqual((asked, len(ctx.task_state('prs')['queue'])), ([], 1))
            ctx.state['paused'] = False
            dc.process_queues(ctx, cat, 1000, time.monotonic() + 60)
        self.assertEqual(asked, [1])

    def test_only_a_staged_prompt_of_ours_is_dropped(self):
        (self.env.tmp / 'staged').mkdir()
        (self.env.tmp / 'kept').mkdir()
        name = 't1-1765780200-0123456789ab.txt'
        self.assertRegex(name, self.env.dc.STAGED_RE)
        for path in (self.env.tmp / 'kept' / name, self.env.tmp / 'staged' / 'notes.md', self.env.tmp / 'staged' / name):
            path.write_text('x')
            self.env.dc.drop_staged(str(path))
        self.assertEqual(sorted(p.name for d in ('kept', 'staged') for p in (self.env.tmp / d).iterdir()), ['notes.md', name])

    def test_an_unconfirmed_start_holds_its_slot(self):
        self.env.write_catalog([task('a'), task('b')], settings={'max_runs': 1})
        self.env.tick(self.at(6, 0))
        calls, patch = self.timed_out_start()
        with patch:
            self.env.tick(self.at(6, 30))
            self.assertEqual((len(calls), len(self.env.state()['launching'])), (1, 1))  # the run may be going: b waits for its slot
            self.env.tick(self.at(6, 31))
        self.assertEqual(len(calls), 1)

    def test_two_unconfirmed_starts_with_the_same_bytes_never_adopt_one_run_twice(self):
        dc = self.env.dc
        ctx = dc.Ctx(self.env.settings)
        ctx.prepare()
        ctx.load_state()
        runs = self.env.home / '.cache' / 'delegate' / 'runs'
        for name in ('20261215T060101-aaaaaa', '20261215T060102-bbbbbb'):
            (runs / name).mkdir(parents=True)
            (runs / name / 'prompt.md').write_bytes(b'the same')
            (runs / name / 'plan.json').write_text(json.dumps({'started': time.time(), 'from': str(self.env.home)}))

        def reserve(nonce):
            return {'nonce': nonce * 12, 'id': 'elastic-x', 'at': int(dc.now()), 'real': time.time(), 'staged': None, 'timeout_min': 30,
                    'elastic': True, 'prompt': 'x', 'expect': 'any', 'size': 8, 'sha': hashlib.sha256(b'the same').hexdigest(), 'due': None}
        ctx.state['launching'] = [reserve('a'), reserve('b')]
        dc.reconcile_launches(ctx)
        self.assertEqual(sorted(os.path.basename(r['dir']) for r in ctx.state['running']), ['20261215T060101-aaaaaa', '20261215T060102-bbbbbb'])
        ctx.state['launching'] = [reserve('c')]  # both folders are runs already known: this one waits for its own
        dc.reconcile_launches(ctx)
        self.assertEqual((len(ctx.state['running']), len(ctx.state['launching'])), (2, 1))

    # -- reading the run folder from what delegate printed

    def rundir_ctx(self):
        ctx = self.env.dc.Ctx(self.env.settings)
        runs = Path(ctx.runs_root)
        runs.mkdir(parents=True, exist_ok=True)
        for name in ('20261215T060000-aaaaaa', '20261215T060001-bbbbbb'):
            (runs / name).mkdir(exist_ok=True)
        return ctx, runs

    def test_parse_rundir_wants_a_real_run_folder_directly_under_delegates_runs_folder(self):
        ctx, runs = self.rundir_ctx()
        a, b = str(runs / '20261215T060000-aaaaaa'), str(runs / '20261215T060001-bbbbbb')
        parse = self.env.dc.parse_rundir
        self.assertEqual(parse(ctx, '%s\n  started parallel: 1 x\n  next: delegate wait %s\n' % (a, a)), a)
        self.assertEqual(parse(ctx, '  next: delegate wait %s\n' % a), a)  # the next: line alone
        self.assertEqual(parse(ctx, '%s\nsomething else\n' % a), a)  # the first line alone
        self.assertIsNone(parse(ctx, '%s\n  next: delegate wait %s\n' % (a, b)))  # they disagree
        self.assertIsNone(parse(ctx, ''))
        self.assertIsNone(parse(ctx, 'no folder here\n'))

    def test_parse_rundir_refuses_a_folder_that_is_elsewhere_or_not_a_real_directory(self):
        ctx, runs = self.rundir_ctx()
        parse = self.env.dc.parse_rundir
        (runs / 'afile').write_text('x')
        (runs / 'alink').symlink_to(runs / '20261215T060000-aaaaaa')
        (runs / 'nest' / 'deep').mkdir(parents=True)
        elsewhere = self.env.tmp / 'elsewhere'
        elsewhere.mkdir()
        for bad in (str(elsewhere), str(runs / '..' / 'runs' / '20261215T060000-aaaaaa'), str(runs / 'missing'),
                    str(runs / 'afile'), str(runs / 'alink'), str(runs / 'nest' / 'deep'), '20261215T060000-aaaaaa', '/',
                    str(runs) + '/', str(runs / '-rf')):
            self.assertIsNone(parse(ctx, bad + '\n'), bad)
            self.assertIsNone(parse(ctx, '  next: delegate wait %s\n' % bad), bad)

    # -- what a state file is allowed to say

    def test_state_entries_naming_other_folders_or_ids_are_dropped_and_touch_nothing(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        victim = self.env.tmp / 'victim'
        victim.mkdir()
        (victim / '1.md').write_text('VERDICT: x\n')
        keep = self.env.tmp / 'other' / 'staged'
        keep.mkdir(parents=True)
        canary = keep / 'canary.txt'
        canary.write_text('keep me')
        runs = self.env.home / '.cache' / 'delegate' / 'runs'
        runs.mkdir(parents=True, exist_ok=True)
        real = runs / '20261215T060000-000001'
        real.mkdir()

        def inject(data):
            data['running'] = [
                {'id': '../../victim', 'dir': str(real), 'started': 1, 'timeout_min': 30, 'staged': str(canary)},
                {'id': 't1', 'dir': str(victim), 'started': 1},
                {'id': 't1', 'dir': str(runs / '..' / 'victim'), 'started': 1},
                {'id': 't1', 'dir': str(real), 'started': 1, 'staged': str(canary)}]  # fine, but the staged path is not ours
            data['tasks']['../../x'] = {'pending': 5}
        self.edit_state(inject)
        self.env.finish(0)
        self.env.tick(self.at(6, 1))
        self.assertFalse((self.env.root.parent / 'victim').exists())  # results/../../victim
        self.assertFalse((self.env.root / 'results' / '..' / '..' / 'x').exists())
        self.assertEqual(len(list((self.env.root / 'results' / 't1').iterdir())), 1)  # the one good entry, not the victim's
        self.assertEqual(canary.read_text(), 'keep me')
        self.assertEqual((victim / '1.md').read_text(), 'VERDICT: x\n')
        self.assertRegex(self.env.log(), r'4 malformed entries dropped')
        self.assertNotIn(str(victim), self.env.log())

    def test_a_state_with_the_wrong_types_is_cleaned_not_trusted(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))

        def damage(data):
            data['tasks']['t1'] = {'pending': 'soon', 'fails': -4, 'next_try': 10 ** 30, 'last': 'x', 'recent_walls': 5}
            data['elastic'] = {'skips': 'many', 'index': [1], 'off': 'yes'}
            data['running'] = ['junk', 5, None]
            data['launching'] = [5, {'id': 't1'}]
            data['paused'] = 'no'
        self.edit_state(damage)
        self.assertEqual(self.env.cli('tick')[0], 0)
        self.assertNotIn('tick failed', self.env.log())
        state = self.env.state()
        self.assertNotEqual(state['tasks']['t1'].get('pending'), 'soon')
        self.assertLess(state['tasks']['t1'].get('next_try', 0), 4 * 10 ** 9)
        self.assertFalse(state.get('paused'))
        self.assertEqual(state['launching'], [])

    # -- staging a prompt

    def stage_ctx(self):
        ctx = self.env.dc.Ctx(self.env.settings)
        ctx.prepare()
        self.env.dc.NOW[0] = self.at(6, 0)
        return ctx

    def test_a_staged_prompt_is_a_new_read_only_file_with_a_unique_name(self):
        ctx = self.stage_ctx()
        first = self.env.dc.stage_prompt(ctx, 'a', b'one\n')
        second = self.env.dc.stage_prompt(ctx, 'a', b'two\n')
        self.assertNotEqual(first, second)
        self.assertEqual((Path(first).read_bytes(), Path(second).read_bytes()), (b'one\n', b'two\n'))
        self.assertEqual(stat.S_IMODE(os.stat(first).st_mode), 0o400)
        self.assertRegex(Path(first).name, r'^a-\d+-[0-9a-f]{12}\.txt$')
        self.assertEqual(Path(first).parent, self.env.root / 'state' / 'staged')

    def test_staging_never_truncates_or_follows_what_is_already_at_the_name(self):
        ctx = self.stage_ctx()
        staged = self.env.root / 'state' / 'staged'
        stamp = int(self.env.dc.now())
        precious = staged / ('a-%d-aaaaaaaaaaaa.txt' % stamp)
        precious.write_text('precious bytes')
        outside = self.env.tmp / 'outside.txt'
        outside.write_text('outside bytes')
        (staged / ('a-%d-bbbbbbbbbbbb.txt' % stamp)).symlink_to(outside)
        names = iter(['aaaaaaaaaaaa', 'bbbbbbbbbbbb', 'cccccccccccc'])
        with mock.patch.object(self.env.dc.secrets, 'token_hex', lambda n: next(names)):
            made = self.env.dc.stage_prompt(ctx, 'a', b'new body\n')
        self.assertTrue(made.endswith('cccccccccccc.txt'))
        self.assertEqual(Path(made).read_bytes(), b'new body\n')
        self.assertEqual(precious.read_text(), 'precious bytes')
        self.assertEqual(outside.read_text(), 'outside bytes')

    def test_a_staging_folder_that_became_a_link_is_refused(self):
        ctx = self.stage_ctx()
        staged = self.env.root / 'state' / 'staged'
        moved = self.env.root / 'state' / 'staged-real'
        staged.rename(moved)
        staged.symlink_to(moved)
        with self.assertRaises(OSError):
            self.env.dc.stage_prompt(ctx, 'a', b'x\n')
        self.assertEqual(list(moved.iterdir()), [])

    # -- the clock going back

    def test_a_clock_that_goes_back_restarts_the_scan_and_runs_nothing_early(self):
        self.env.write_catalog()
        self.env.cfg({'run_codes': [3]})  # no account has room: the 06:30 occurrence stays pending
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.calls('run')), 1)
        self.assertIsNotNone(self.env.state()['tasks']['t1']['pending'])
        self.env.tick(self.at(5, 0))  # the clock was set back an hour and a half
        self.assertIn('the clock went back', self.env.log())
        self.assertEqual(self.env.state()['seen'], int(self.at(5, 0) // 60))
        self.assertIsNone(self.env.state()['tasks']['t1'].get('pending'))
        self.env.tick(self.at(5, 1))
        self.env.tick(self.at(5, 40))
        self.assertEqual(len(self.env.calls('run')), 1)  # the 06:30 occurrence did not fire at 05:01
        self.env.tick(self.at(6, 29))
        self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.calls('run')), 2)  # and it fires once the clock reaches it
        self.assertEqual(self.env.log().count('the clock went back'), 1)


    def test_a_weekly_fire_a_wrong_clock_replaced_still_runs_once_the_clock_is_right(self):
        self.env.write_catalog([task(cron='30 6 * * 2')])
        self.env.cfg({'run_codes': [3]})  # booted without a network: nothing can start
        self.env.tick(self.at(6, 0))  # a Tuesday; off over 06:30, and back at noon with a clock eight days ahead
        self.env.tick(self.at(12, 0) + 8 * 86400)
        self.env.tick(self.at(12, 1) + 8 * 86400)
        self.assertEqual(self.env.state()['tasks']['t1']['pending'], int(self.at(6, 30) // 60) + 7 * 1440)
        self.env.tick(self.at(12, 10))
        self.assertEqual(self.env.state()['tasks']['t1']['pending'], int(self.at(6, 30) // 60))
        self.env.finish(0)
        self.env.tick(self.at(13, 15))
        self.assertEqual(len(self.env.calls('run')), 2)  # the refused one and this
        self.env.tick(self.at(12, 0) + 3 * 86400)
        self.env.tick(self.at(12, 0) + 2 * 86400)  # a step back with nothing waiting brings nothing back
        self.env.tick(self.at(12, 1) + 2 * 86400)
        self.assertEqual(len(self.env.calls('run')), 2)

    def test_a_big_step_back_forgets_a_fire_a_wrong_clock_made_so_the_real_time_runs(self):
        self.env.write_catalog([task(cron='0 12 * * *')])
        self.env.finish(0)
        self.env.tick(self.at(11, 0))
        self.env.tick(self.at(12, 0))  # the clock was two hours fast: this is really 10:00
        self.env.tick(self.at(12, 1))
        self.assertEqual(len(self.env.calls('run')), 1)
        self.env.tick(self.at(10, 2))  # the clock is corrected
        self.env.tick(self.at(11, 59))
        self.env.tick(self.at(12, 0))  # the real 12:00 is not hidden by the wrong one
        self.assertEqual(len(self.env.calls('run')), 2)

    def test_a_logged_time_from_a_wrong_clock_does_not_silence_the_caps_check(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.edit_state(lambda d: d['logged'].update({'caps-checked': int(self.at(6, 0)) + 10 * 86400}))
        self.env.tick(self.at(6, 1))
        self.assertLessEqual(self.env.state()['logged']['caps-checked'], int(self.at(6, 1)) + 3600)

    def test_a_small_step_back_does_not_repeat_an_hourly_or_a_pending_occurrence(self):
        self.env.write_catalog([task(cron='0 * * * *')])
        self.env.finish(0)
        self.env.tick(self.at(5, 30))
        self.env.tick(self.at(6, 0, ))
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(5, 59))  # an NTP step back by one minute
        self.assertIn('the clock stepped back 1 min', self.env.log())
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 1))
        self.assertEqual(len(self.env.runs()), 1)  # 06:00 is not run a second time
        self.env.tick(self.at(7, 0))
        self.assertEqual(len(self.env.runs()), 2)  # and the clock goes on as before

    def test_a_small_step_back_keeps_an_occurrence_that_has_not_run_yet(self):
        self.env.write_catalog()
        self.env.cfg({'run_codes': [3]})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.assertIsNotNone(self.env.state()['tasks']['t1']['pending'])
        self.env.cfg({'run_codes': []})
        self.env.tick(self.at(6, 20))  # ten minutes back: the 06:30 occurrence is kept, and runs once its wait is over
        self.env.tick(self.at(6, 35))
        self.assertEqual(len(self.env.runs()), 2)
        self.assertIsNone(self.env.state()['tasks']['t1']['pending'])
        self.env.tick(self.at(6, 36))
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_long_sleep_on_a_wildcard_cron_logs_one_line_for_the_superseded(self):
        self.env.write_catalog([task(cron='* * * * *')], settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(7, 30))
        self.assertEqual(self.env.log().count('superseded'), 1)
        self.assertIn('earlier occurrences', self.env.log())

    def test_a_pending_occurrence_in_the_future_is_dropped_from_a_crafted_state(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))

        def craft(data):
            data['tasks']['t1']['pending'] = int(self.at(6, 0) // 60) + 5000
        self.env.edit_state(craft)
        self.env.tick(self.at(6, 1))
        self.assertEqual(self.env.runs(), [])
        self.assertIsNone(self.env.state()['tasks']['t1'].get('pending'))

    def test_a_retry_time_days_ahead_in_a_crafted_state_is_held_to_an_hour(self):
        # a clock set back by days must not hold a queue or a task for days: each retry time is clamped on load
        now = int(self.at(6, 0))
        self.env.dc.NOW[0] = now
        far = now + 10 * 86400
        crafted = {'tasks': {'t1': {'start_try': far, 'next_try': far}, 't2': {'start_try': now + 600, 'next_try': now + 600}},
                   'elastic': {'next_try': far, 'cooldown_until': far}}
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        cleaned = self.env.dc.clean_state(crafted, root, root, root)[0]
        for key in ('start_try', 'next_try'):
            self.assertEqual(cleaned['tasks']['t1'][key], now + 3600, key)
        for key in ('next_try', 'cooldown_until'):
            self.assertEqual(cleaned['elastic'][key], now + 3600, key)
        for key in ('start_try', 'next_try'):  # a time already within the hour is kept as it is
            self.assertEqual(cleaned['tasks']['t2'][key], now + 600, key)

    @unittest.skipUnless(HAVE_NY, 'no tz database')
    def test_a_per_minute_cron_in_the_repeated_hour_of_a_fall_back_fires_each_wall_minute_once(self):
        os.environ['TZ'] = 'America/New_York'
        time.tzset()
        self.env.write_catalog([task(cron='0-59 1 * * *')], settings={'max_runs': 2})
        self.env.finish(0)
        base = datetime.datetime(2026, 11, 1, 4, 50, tzinfo=datetime.timezone.utc).timestamp()  # 00:50 EDT
        for step in range(0, 19):  # every ten minutes to 07:50 UTC (02:50 EST)
            self.env.tick(base + step * 600)
        # wall hour 01: the first pass (05:00 to 05:59 UTC) and the repeat (06:00 to 06:59 UTC): the 10-minute ticks that see
        # a new wall minute run; the repeat sees only wall minutes already fired, so it adds nothing
        self.assertEqual(len(self.env.runs()), 7)


# ---- harvest -------------------------------------------------------------------------------------------------------------

class HarvestTests(Base):
    def test_a_run_folder_with_no_answer_file_at_all_is_no_result(self):
        self.start_one()
        for path in Path(self.env.state()['running'][0]['dir']).glob('1.*'):
            path.unlink()
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'no-result')

    def test_a_finished_run_is_copied_and_recorded(self):
        self.start_one()
        rundir = self.env.state()['running'][0]['dir']
        self.assertEqual(len(self.env.state()['running']), 1)
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        self.assertEqual(self.env.state()['running'], [])
        last = self.env.state()['tasks']['t1']['last']
        self.assertEqual(last['outcome'], 'ok')
        folders = list((self.env.root / 'results' / 't1').iterdir())
        self.assertEqual(len(folders), 1)
        self.assertRegex(folders[0].name, r'^\d{8}T\d{6}Z$')
        self.assertEqual(sorted(p.name for p in folders[0].iterdir()), ['1.md', '1.status', 'outcome'])  # not prompt.md
        self.assertEqual((folders[0] / '1.md').read_text(), Path(rundir, '1.md').read_text())
        self.assertTrue((folders[0] / 'outcome').read_text().startswith('ok\n'))
        self.assertEqual(stat.S_IMODE((folders[0] / '1.md').stat().st_mode), 0o600)
        self.assertEqual(list((self.env.root / 'state' / 'staged').iterdir()), [])  # staged prompt cleaned up

    def test_a_failed_run_is_recorded_failed_and_its_files_kept(self):
        self.start_one()
        self.env.finish(1)
        self.env.tick(self.at(6, 31))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'failed')
        folder = next((self.env.root / 'results' / 't1').iterdir())
        self.assertTrue((folder / 'outcome').read_text().startswith('failed\n'))

    def test_results_are_pruned_to_the_newest_forty(self):
        folder = self.env.root / 'results' / 't1'
        folder.mkdir(parents=True, mode=0o700)
        for i in range(45):
            (folder / ('20260101T0000%02dZ' % i)).mkdir()
        self.start_one()
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        names = sorted(p.name for p in folder.iterdir())
        self.assertEqual(len(names), 40)
        self.assertEqual(names[0], '20260101T000006Z')  # the oldest went
        self.assertTrue(names[-1].startswith('20261215'))

    def test_a_stuck_run_is_recorded_and_let_go_never_killed(self):
        self.start_one(timeout_min=10)
        for minute in (34, 38, 42, 46, 50, 54, 58, 59):  # up to 29 minutes: inside two limits (a second account's try) + 10
            self.env.tick(self.at(6, minute))
        self.assertEqual(len(self.env.state()['running']), 1)
        self.env.tick(self.at(7, 1))  # 31 minutes
        self.assertEqual(self.env.state()['running'], [])
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'stuck')
        self.assertIsNone(self.env.state()['tasks']['t1'].get('pending'))  # it may still be going: no second try beside it
        self.assertIn('stuck', self.env.log())
        self.assertEqual([c['argv'][0] for c in self.env.calls() if c['argv'][0] not in ('run', 'status')], [])

    def test_a_run_whose_delegate_is_gone_for_hours_is_not_stuck_and_its_answer_is_collected(self):
        self.start_one(timeout_min=10)
        self.env.finish(0)
        delegate = self.env.fake / 'delegate'
        real = delegate.read_text()
        for broken in (None, '#!/bin/sh\nexit 127\n'):  # no delegate, or a wrapper whose plugin is gone
            delegate.unlink()
            if broken:
                delegate.write_text(broken)
                delegate.chmod(0o755)
            for minute in range(31, 60, 4):
                self.env.tick(self.at(9 if broken else 7, minute))
            self.assertEqual(len(self.env.state()['running']), 1)
            if not broken:
                delegate.touch()
        delegate.write_text(real)
        self.env.tick(self.at(10, 0))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'ok')

    def test_a_run_the_machine_slept_through_is_not_stuck_and_its_answer_is_collected(self):
        # delegate's limit counts awake time only, so a suspended run goes on after the wake and finishes then
        self.start_one(timeout_min=10)
        self.env.tick(self.at(6, 33))
        self.env.tick(self.at(11, 0))  # the lid was closed at 06:33
        self.env.tick(self.at(11, 5))
        self.assertEqual(len(self.env.state()['running']), 1)
        self.env.finish(0)
        self.env.tick(self.at(11, 6))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'ok')
        self.assertEqual(len(list((self.env.root / 'results' / 't1').glob('*/1.md'))), 1)

    def test_time_asleep_is_no_part_of_what_a_run_took(self):
        for secs, looks, low, high in ((16500, (33, 34), 300, 420),  # the lid was closed over it at 06:34
                                       (45, (), 45, 45)):  # it was over in 45 seconds, before the lid was closed
            self.setUp()
            self.env.cfg({'status_text': json.dumps({'secs': secs}) + '\n'})
            self.start_one(timeout_min=10)
            for minute in looks:
                self.env.tick(self.at(6, minute))
            if looks:
                self.env.tick(self.at(11, 0))
            self.env.finish(1)
            self.env.tick(self.at(11, 2))
            took = self.env.state()['tasks']['t1']['last']['secs']
            self.assertTrue(low <= took <= high, took)
            self.assertIn('\tno\t', (self.env.root / 'runtimes.tsv').read_text())

    def test_a_run_that_never_ends_is_stuck_after_a_sleep_too(self):
        self.start_one(timeout_min=10)
        self.env.tick(self.at(11, 0))
        for minute in range(4, 36, 4):
            self.env.tick(self.at(11, minute))
        self.assertEqual(self.env.state()['running'], [])
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'stuck')

    def test_only_the_part_of_a_gap_that_a_run_lived_through_is_slept_time(self):
        self.env.write_catalog([task(timeout_min=10)])
        self.env.tick(self.at(6, 0))
        self.assertEqual(self.env.cli('run', 't1')[0], 0)  # by hand, eight hours later, before any tick
        self.env.edit_state(lambda state: state['running'][0].update(started=int(self.at(14, 0))))
        self.env.tick(self.at(14, 1))
        self.assertEqual(self.env.state()['running'][0].get('asleep', 0), 0)
        for minute in range(5, 34, 4):
            self.env.tick(self.at(14, minute))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'stuck')

    def test_a_sleep_is_counted_once_when_a_look_saves_the_state_before_the_next_tick(self):
        # `delegate-cron run` looks at the runs and saves, but is no tick; a tick killed in a long fetch has saved too
        self.start_one(timeout_min=10)
        self.env.write_catalog([task(timeout_min=10), task('t2', cron='0 5 * * 1')])
        self.env.dc.NOW[0] = self.at(14, 0)
        self.assertEqual(self.env.cli('run', 't2')[0], 0)
        self.env.tick(self.at(14, 1))
        run = [r for r in self.env.state()['running'] if r['id'] == 't1'][0]
        self.assertLessEqual(run['asleep'], 7.5 * 3600 + 60)

    def test_a_clock_put_back_after_a_jump_ahead_hides_no_hung_run(self):
        for first in (self.at(6, 30), self.at(18, 30)):  # started before the jump, and while the clock was ahead
            self.setUp()
            self.env.write_catalog([task(timeout_min=10)])
            for ts in (self.at(6, 0), first, self.at(18, 31)):
                self.env.tick(ts)
            for minute in range(31, 60, 4):
                self.env.tick(self.at(6, minute))
            self.assertEqual(len(self.env.state()['running']), 1)
            self.env.tick(self.at(7, 3))
            self.assertEqual(self.env.state()['running'], [])
            self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'stuck')

    def test_a_failed_run_is_tried_once_more_and_no_third_time(self):
        self.start_one(cron='30 6 * * 2')  # weekly: without a second try the week is lost
        self.env.finish(1)
        self.env.tick(self.at(6, 31))
        self.assertEqual(len(self.env.runs()), 1)  # backed off for five minutes
        self.env.tick(self.at(6, 37))
        self.assertEqual(len(self.env.runs()), 2)
        for minute in (38, 50, 59):
            self.env.tick(self.at(6, minute))
        self.assertEqual(len(self.env.runs()), 2)
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'failed')
        self.env.finish(0)
        self.env.tick(self.at(6, 30, (2026, 12, 22)))  # the next fire has its own two tries
        self.assertEqual(len(self.env.runs()), 3)

    def test_a_fire_due_during_a_second_try_starts_after_it(self):
        self.start_one(cron='30 * * * *', timeout_min=50)
        self.env.tick(self.at(7, 20))
        self.env.finish(1)
        self.env.tick(self.at(7, 21))
        self.env.finish(124)
        self.env.tick(self.at(7, 27))  # the second try of 06:30
        self.env.tick(self.at(7, 30))
        self.assertEqual(len(self.env.runs()), 2)  # never two at once
        self.env.finish(1)
        self.env.tick(self.at(7, 40))  # it fails too: 07:30 waits for the back-off like any start
        self.env.finish(124)
        self.env.tick(self.at(7, 51))
        self.assertEqual(len(self.env.runs()), 3)
        self.assertEqual(self.env.state()['running'][0]['due'], int(self.at(7, 30) // 60))

    def test_a_newer_fire_takes_the_place_of_the_second_try(self):
        self.start_one(cron='30,33 6 * * *')
        self.env.finish(1)
        self.env.tick(self.at(6, 31))
        self.env.tick(self.at(6, 33))  # inside the five minute wait
        self.env.tick(self.at(6, 37))
        self.assertEqual(self.env.state()['running'][0]['due'], int(self.at(6, 33) // 60))
        self.env.finish(0)
        self.env.tick(self.at(6, 38))
        self.env.tick(self.at(6, 50))
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_fire_already_due_when_the_run_fails_is_not_replaced_by_a_second_try(self):
        self.start_one()
        newer = int(self.at(6, 32) // 60)
        self.env.edit_state(lambda state: state['tasks']['t1'].update(pending=newer))  # the tick ended before it got to this task
        self.env.finish(1)
        self.env.tick(self.at(6, 33))
        self.assertEqual(self.env.state()['tasks']['t1']['pending'], newer)

    def test_a_failed_run_started_by_hand_adds_no_try(self):
        self.env.write_catalog([task()])
        self.env.tick(self.at(6, 0))
        self.assertEqual(self.env.cli('run', 't1')[0], 0)
        self.env.finish(1)
        self.env.tick(self.at(6, 10))
        self.env.tick(self.at(6, 20))
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_start_whose_state_cannot_be_saved_leaves_no_files_behind(self):
        self.env.write_catalog([task()])
        self.env.tick(self.at(6, 0))

        def full(_ctx):
            raise OSError(28, 'No space left on device')

        with mock.patch.object(self.env.dc.Ctx, 'save_state', full):
            for minute in range(30, 33):
                with self.assertRaises(OSError):
                    self.env.tick(self.at(6, minute))
        self.assertEqual(os.listdir(self.env.root / 'state' / 'staged'), [])
        self.assertEqual(os.listdir(self.env.root / 'jobs' / 't1' / 'staging' / 'open'), [])
        self.assertEqual(self.env.runs(), [])
        self.env.tick(self.at(6, 33))
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_full_disk_at_the_harvest_keeps_the_old_state_whole_and_the_failure_is_recorded_once_it_has_room(self):
        self.start_one()
        state_path = self.env.root / 'state' / 'state.json'
        before = state_path.read_bytes()
        self.env.finish(1)

        def full(_fd):
            raise OSError(28, 'No space left on device')

        with mock.patch.object(self.env.dc.os, 'fsync', full):
            self.env.dc.NOW[0] = self.at(6, 31)
            code, _out, err = self.env.cli('tick')
        self.assertEqual(code, 0)
        self.assertIn('tick failed', err)
        self.assertEqual(state_path.read_bytes(), before)  # the old state, whole: never a half-written file
        self.assertEqual([p.name for p in state_path.parent.iterdir() if p.name.endswith('.tmp')], [])
        self.assertIn('tick failed', self.env.log())
        self.env.tick(self.at(6, 32))  # room again: the failure is recorded, and once
        self.assertEqual(self.env.state()['running'], [])
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'failed')
        folders = sorted((self.env.root / 'results' / 't1').iterdir())
        self.assertEqual(len(folders), 1, [p.name for p in folders])
        self.assertTrue((folders[0] / 'outcome').read_text().startswith('failed\n'))
        self.assertEqual(len((self.env.root / 'runtimes.tsv').read_text().splitlines()), 1)
        secs = self.env.state()['tasks']['t1']['last']['secs']  # the figure of the reused folder, not lost with the state
        self.assertIn('seconds %d\n' % secs, (folders[0] / 'outcome').read_text())
        self.assertEqual(secs, 60)

    def full_disk_tick(self, when):
        def full(_fd):
            raise OSError(28, 'No space left on device')
        with mock.patch.object(self.env.dc.os, 'fsync', full):
            self.env.dc.NOW[0] = when
            code, _out, err = self.env.cli('tick')
        self.assertIn('tick failed', err)

    def test_the_next_finished_run_of_a_task_gets_its_own_result_folder(self):
        self.start_one()
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        self.env.tick(self.at(6, 30, day=(2026, 12, 16)))  # the next day's run
        self.env.tick(self.at(6, 31, day=(2026, 12, 16)))
        folders = sorted((self.env.root / 'results' / 't1').iterdir())
        self.assertEqual(len(folders), 2, [p.name for p in folders])
        dirs = [(f / 'outcome').read_text().splitlines()[2] for f in folders]
        self.assertEqual(len(set(dirs)), 2, dirs)  # each folder is of its own run: another run's folder is never reused
        self.assertEqual(len((self.env.root / 'runtimes.tsv').read_text().splitlines()), 2)

    def test_a_run_ending_after_a_stuck_record_that_was_not_saved_gets_its_answer_copied(self):
        self.start_one(timeout_min=10)  # stuck after 2 * 10 + 10 awake minutes: looks at most SLEEP_GAP apart
        self.env.cfg({'status_default': 124})
        for minute in range(34, 60, 4):
            self.env.tick(self.at(6, minute))
        self.full_disk_tick(self.at(7, 2))  # recorded stuck in a result folder, but the state still holds the run
        self.env.finish(0)
        self.env.tick(self.at(7, 3))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'ok')
        outcomes = sorted((f / 'outcome').read_text().split('\n')[0] for f in (self.env.root / 'results' / 't1').iterdir())
        self.assertEqual(outcomes, ['ok', 'stuck'])

    def test_a_tick_that_dies_after_the_outcome_file_adds_the_one_missing_runtimes_line_next_time(self):
        self.start_one()
        self.env.finish(1)

        class Killed(BaseException):
            pass

        def dies(*_args):
            raise Killed()  # the tick is killed (or the power goes) between the outcome file and the runtimes line
        with mock.patch.object(self.env.dc, 'note_runtime', dies), self.assertRaises(Killed):
            self.env.dc.NOW[0] = self.at(6, 31)
            self.env.cli('tick')
        folders = sorted((self.env.root / 'results' / 't1').iterdir())
        self.assertEqual(len(folders), 1)
        self.assertTrue((folders[0] / 'outcome').read_text().startswith('failed\n'))  # written before the runtimes line
        self.assertFalse((self.env.root / 'runtimes.tsv').exists())
        self.env.tick(self.at(6, 32))
        self.assertEqual(len(list((self.env.root / 'results' / 't1').iterdir())), 1)
        self.assertEqual(len((self.env.root / 'runtimes.tsv').read_text().splitlines()), 1)
        self.env.tick(self.at(6, 33))
        self.assertEqual(len((self.env.root / 'runtimes.tsv').read_text().splitlines()), 1)

    def test_a_run_that_slept_records_its_awake_time_when_delegate_timed_nothing(self):
        self.start_one(timeout_min=10)  # the fake's 1.status carries no seconds
        self.env.cfg({'status_default': 124})
        self.env.tick(self.at(6, 35))  # 5 awake minutes
        self.env.tick(self.at(9, 0))  # asleep in between: adds nothing
        self.env.finish(0)
        self.env.tick(self.at(9, 1))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['secs'], 360)
        self.assertRegex((self.env.root / 'runtimes.tsv').read_text(), r'\tt1\tok\t360\t10\t')

    def test_a_run_harvested_again_after_a_failed_save_keeps_its_verdict(self):
        self.env.cfg({'result_text': 'VERDICT: blocking (1) see x.py:1\n'})
        self.start_one()
        self.env.finish(0)

        def full(_fd):
            raise OSError(28, 'No space left on device')

        with mock.patch.object(self.env.dc.os, 'fsync', full):
            self.env.dc.NOW[0] = self.at(6, 31)
            self.env.cli('tick')
        self.env.tick(self.at(6, 32))
        last = self.env.state()['tasks']['t1']['last']
        self.assertEqual((last['outcome'], last.get('verdict')), ('ok', 'blocking'), last)
        self.assertEqual(len(list((self.env.root / 'results' / 't1').iterdir())), 1)

    def test_a_run_folder_that_vanished_is_recorded_lost(self):
        self.start_one()
        shutil.rmtree(self.env.state()['running'][0]['dir'])
        self.env.cfg({'status_default': 2})
        self.env.tick(self.at(6, 31))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'lost')
        self.assertIsNone(self.env.state()['tasks']['t1'].get('pending'))

    def run_with(self, text, files=1, **kwargs):
        """One task run whose answer file holds `text` (files=0: no answer file); -> the task's state once harvested."""
        self.env.cfg({'result_text': text, 'result_files': files})
        self.start_one(**kwargs)
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        return self.env.state()['tasks']['t1']

    def outcome_of(self, text, **kwargs):
        self.setUp()  # a fresh home for each case
        return self.run_with(text, **kwargs)['last']['outcome']

    def test_a_full_disk_at_the_copy_keeps_a_good_answer_for_a_later_tick_and_runs_nothing_twice(self):
        self.start_one(cron='30 6 * * 2')
        self.env.finish(0)
        full = OSError(errno.ENOSPC, 'No space left on device')
        with mock.patch.object(self.env.dc, 'copy_results', side_effect=full):
            self.env.tick(self.at(6, 31))
            st = self.env.state()
            self.assertEqual([r['id'] for r in st['running']], ['t1'], 'the run is looked at again')
            self.assertEqual(st['running'][0]['copy_tries'], 1)
            self.assertEqual(st['tasks']['t1']['last']['outcome'], 'started')  # not recorded as an outcome yet
            self.env.tick(self.at(6, 37))  # still full: no second run of the fire either
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(6, 40))  # space again
        st = self.env.state()
        self.assertEqual((st['running'], st['tasks']['t1']['last']['outcome']), ([], 'ok'))
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_copy_that_keeps_failing_ends_as_no_result_after_a_few_ticks(self):
        self.start_one(cron='30 6 * * 2')
        self.env.finish(0)
        full = OSError(errno.ENOSPC, 'No space left on device')
        with mock.patch.object(self.env.dc, 'copy_results', side_effect=full):
            for minute in (31, 32):
                self.env.tick(self.at(6, minute))
                self.assertEqual([r['id'] for r in self.env.state()['running']], ['t1'])
            self.env.tick(self.at(6, 33))
        st = self.env.state()
        self.assertEqual((st['running'], st['tasks']['t1']['last']['outcome']), ([], 'no-result'))

    def test_a_copy_that_fails_part_way_leaves_no_half_written_result_folder(self):
        self.env.cfg({'result_text': 'VERDICT: clean\n', 'result_files': 1})
        self.start_one(cron='30 6 * * 2')
        self.env.finish(0)
        full = OSError(errno.ENOSPC, 'No space left on device')
        with mock.patch.object(self.env.dc, 'copy_findings', side_effect=full):
            self.env.tick(self.at(6, 31))
            self.env.tick(self.at(6, 32))
        folder = self.env.root / 'results' / 't1'
        self.assertEqual(list(folder.iterdir()) if folder.exists() else [], [])
        self.env.tick(self.at(6, 33))  # space again
        self.assertEqual(len(list(folder.iterdir())), 1)
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'ok')

    def test_an_empty_result_is_no_result_not_ok(self):
        st = self.run_with('')
        self.assertEqual(st['last']['outcome'], 'no-result')
        folder = next((self.env.root / 'results' / 't1').iterdir())
        self.assertTrue((folder / 'outcome').read_text().startswith('no-result\n'))
        self.assertIn('no-result', self.env.log())

    def test_a_blank_result_is_no_result(self):
        self.assertEqual(self.run_with('\n  \n')['last']['outcome'], 'no-result')

    def test_a_run_with_no_answer_file_is_no_result(self):
        self.assertEqual(self.run_with('x', files=0)['last']['outcome'], 'no-result')

    def test_a_pointer_instead_of_a_verdict_is_no_result(self):
        self.assertEqual(self.run_with('The findings are in /home/x/findings.md\n')['last']['outcome'], 'no-result')

    def test_the_verdict_may_follow_blank_lines_and_wear_markdown(self):
        for text in ('VERDICT: clean\n', '\n\n**VERDICT: blocking**\nmore\n', '# VERDICT: minor\n'):
            self.assertEqual(self.outcome_of(text), 'ok', text)

    def test_verdict_must_be_on_the_first_line_and_exact(self):
        for text in ('Summary\nVERDICT: clean\n', 'verdict clean\n', 'See VERDICT: clean\n', 'verdict: clean\n'):
            self.assertEqual(self.outcome_of(text), 'no-result', text)

    def test_expect_any_takes_any_text_but_not_nothing(self):
        self.assertEqual(self.outcome_of('1. a finding\n', expect='any'), 'ok')
        self.assertEqual(self.outcome_of('', expect='any'), 'no-result')

    def test_an_answer_of_only_invisible_characters_is_no_result(self):
        # a crashed write leaves NULs; a byte-order mark, zero-width spaces or bytes that are not UTF-8 are no answer either
        for text in ('\x00\x00\x00\n', '\ufeff\n', '\u200b \u200b\n\u2060', '\ufeff\n\x00\n', '\x1b\x07\r\n'):
            self.assertEqual(self.outcome_of(text, expect='any'), 'no-result', repr(text))
        ok = self.env.dc.result_ok
        self.assertFalse(ok('any', [b'\xff\xfe\xfd\n']))
        self.assertFalse(ok('any', [b'\xef\xbb\xbf\x00']))
        self.assertTrue(ok('any', ['\ufeff1. a finding\n'.encode()]))

    def test_a_verdict_after_a_byte_order_mark_is_ok(self):
        self.assertEqual(self.outcome_of('\ufeffVERDICT: clean\n'), 'ok')

    def test_a_verdict_after_a_zero_width_mark_is_ok(self):
        for mark in ('\u200b', '\u2060', '\u200e', '\u200b\u200b**', '**\u200b'):
            self.assertEqual(self.outcome_of(mark + 'VERDICT: clean\n', expect='verdict'), 'ok', repr(mark))
            self.setUp()
            last = self.run_with(mark + 'VERDICT: minor (1)\n', expect='verdict')['last']
            self.assertEqual((last['outcome'], last.get('verdict')), ('ok', 'minor'), repr(mark))  # status shows the same word

    def test_an_answer_saying_the_run_failed_is_no_result_whatever_is_expected(self):
        for expect in ('any', 'verdict'):
            for text in ('**FAILED:** the checkout is missing\n', '**FAILED**: the checkout is missing\n'):
                self.assertEqual(self.outcome_of(text, expect=expect), 'no-result', (expect, text))

    def test_expect_is_validated(self):
        self.env.write_catalog([task(expect='verdict'), task('t2', expect='maybe')], sign=False)
        code, out, err = self.env.cli('validate')
        self.assertEqual(code, 1)
        self.assertIn('expect must be one of verdict, any', out + err)

    def test_no_result_counts_toward_backoff_and_ok_clears_it(self):
        self.env.write_catalog([task(cron='* * * * *')])
        t = self.at(6, 0)
        self.env.tick(t)
        self.env.cfg({'result_text': '', 'status_default': 0})
        self.env.tick(t + 60)  # starts one
        self.env.tick(t + 120)  # harvests it: no-result
        st = self.env.state()['tasks']['t1']
        self.assertEqual((st['last']['outcome'], st['bad']), ('no-result', 1))
        self.assertGreaterEqual(st['next_try'], t + 120 + 300)
        starts = len(self.env.runs())
        self.env.tick(t + 180)  # inside the 5 minute backoff: nothing starts
        self.assertEqual(len(self.env.runs()), starts)
        self.env.cfg({'result_text': None})
        self.env.tick(t + 120 + 301)  # starts again
        self.env.tick(t + 120 + 361)  # harvests: ok clears the count
        self.assertEqual(self.env.state()['tasks']['t1']['bad'], 0)

    def test_a_verdict_is_shown_by_status_and_results_as_one_of_three_words(self):
        for text, word in (('VERDICT: blocking (2) see x.py:1\n', 'blocking'), ('**VERDICT:** minor, 1\n', 'minor'),
                           ('VERDICT: BLOCKING (1)\n', 'blocking'),
                           ('\n`VERDICT: clean` nothing\n', 'clean'), ('VERDICT: ok %s\n' % MARKER, None)):
            self.setUp()
            self.env.cfg({'result_text': text})
            self.start_one()
            self.env.finish(0)
            self.env.tick(self.at(6, 31))
            self.assertEqual(self.env.state()['tasks']['t1']['last'].get('verdict'), word, text)
            shown = self.env.cli('status')[1] + self.env.cli('results')[1] + self.env.cli('results', 't1')[1]
            self.assertEqual(shown.count('verdict'), 3 if word else 0, shown)
            self.assertIn('ok, verdict %s' % word if word else 'last ok (', shown)
            self.assertNotIn('see x.py', shown)
            self.assertNotIn(MARKER, shown)
            self.env.tick(self.at(6, 32))  # kept by the state as it is read back
            self.assertEqual(json.loads(self.env.cli('status', '--json')[1])['tasks']['t1']['last'].get('verdict'), word)

    def test_a_failed_run_has_no_verdict_whatever_it_wrote(self):
        self.env.cfg({'result_text': 'VERDICT: blocking (1)\n'})
        self.start_one()
        self.env.finish(1)
        self.env.tick(self.at(6, 31))
        self.assertNotIn('verdict', self.env.state()['tasks']['t1']['last'])

    def test_the_worst_of_several_answers_is_the_verdict(self):
        self.assertEqual(self.env.dc.worst_verdict([b'VERDICT: minor', b'VERDICT: blocking (1)', b'VERDICT: clean']), 'blocking')

    def test_results_lists_paths_not_text(self):

        self.start_one()
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        code, out, err = self.env.cli('results', 't1')
        self.assertEqual(code, 0)
        self.assertIn(str(self.env.root / 'results' / 't1'), out)
        self.assertIn('1.md', out)
        self.assertNotIn('result of', out)
        self.assertIn('no results for nothing', self.env.cli('results', 'nothing')[1])

    def test_a_missing_or_unreadable_answer_file_is_not_hidden_by_another_that_is_fine(self):
        for damage in ('missing', 'link', 'unreadable'):
            self.setUp()
            self.start_one()
            rundir = Path(self.env.state()['running'][0]['dir'])
            if damage == 'missing':
                (rundir / '2.status').write_text('ok\n')  # a second answer was started: its answer file never came
            elif damage == 'link':
                (rundir / '2.md').symlink_to(self.env.tmp / 'elsewhere.md')
            else:
                (rundir / '2.md').write_text('VERDICT: clean\n')
                os.chmod(rundir / '2.md', 0)
            self.env.finish(0)
            self.env.tick(self.at(6, 31))
            self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'no-result', damage)
            os.chmod(rundir, 0o700)
            if (rundir / '2.md').exists() and not (rundir / '2.md').is_symlink():
                os.chmod(rundir / '2.md', 0o600)

    def test_every_answer_file_that_is_there_and_good_is_ok(self):
        self.start_one()
        rundir = Path(self.env.state()['running'][0]['dir'])
        (rundir / '2.md').write_text('VERDICT: minor\n')
        (rundir / '2.status').write_text('ok\n')
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'ok')

    def test_stuck_and_lost_runs_back_the_task_off_like_a_failure(self):
        self.start_one(timeout_min=10)
        for minute in range(4, 32, 4):
            self.env.tick(self.at(6, 30) + minute * 60)
        self.env.tick(self.at(7, 1))
        st = self.env.state()['tasks']['t1']
        self.assertEqual((st['last']['outcome'], st['bad']), ('stuck', 1))
        self.assertGreaterEqual(st['next_try'], self.at(7, 1) + 300)
        self.setUp()
        self.start_one()
        shutil.rmtree(self.env.state()['running'][0]['dir'])
        self.env.cfg({'status_default': 2})
        self.env.tick(self.at(6, 31))
        st = self.env.state()['tasks']['t1']
        self.assertEqual((st['last']['outcome'], st['bad']), ('lost', 1))
        self.assertGreaterEqual(st['next_try'], self.at(6, 31) + 300)

    def test_pruning_removes_only_folders_this_script_made(self):
        folder = self.env.root / 'results' / 't1'
        folder.mkdir(parents=True, mode=0o700)
        for i in range(45):
            (folder / ('20260101T0000%02dZ' % i)).mkdir()
        (folder / '0-precious').mkdir()  # sorts before every stamp: the oldest
        (folder / '0-precious' / 'notes.txt').write_text('mine')
        (folder / '20260101T000000Z.keep').mkdir()
        (folder / 'not-a-stamp-20260101T000001Z').mkdir()
        self.start_one()
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        names = sorted(p.name for p in folder.iterdir())
        stamps = [n for n in names if re.match(r'^\d{8}T\d{6}Z(-\d+)?$', n)]
        self.assertEqual(len(stamps), 40)
        self.assertEqual((folder / '0-precious' / 'notes.txt').read_text(), 'mine')
        for kept in ('20260101T000000Z.keep', 'not-a-stamp-20260101T000001Z'):
            self.assertIn(kept, names)

    def test_results_for_an_id_that_is_not_a_task_id_is_refused(self):
        victim = self.env.tmp / 'victim'
        victim.mkdir()
        (victim / 'x.md').write_text('secret')
        for bad in ('../../../../victim', '/etc', 'A B', ''):
            code, out, err = self.env.cli('results', bad) if bad else (1, 'x', 'x')
            self.assertEqual(code, 1, bad)
            self.assertNotIn('secret', out)


# ---- checkouts -----------------------------------------------------------------------------------------------------------

# ---- failures that pass ------------------------------------------------------------------------------------------------


class LaunchStateTests(unittest.TestCase):
    def test_adoption_clears_start_failures_before_the_next_save(self):
        dc = load()
        for item in (None, 'daily'):
            ctx = dc.Ctx({'home': '/unused', 'catalog_dir': '/unused'})
            st = {'fails': 4, 'start_try': 1, 'next_try': 2}
            res = dict(id='test', elastic=False, item=item, at=100, staged=None, timeout_min=30,
                       prompt='p', expect='verdict')
            ctx.state = {'tasks': {'test': st}, 'running': [], 'launching': [res]}
            with mock.patch.object(dc, 'find_launched', return_value=('/run', 101)), mock.patch.object(ctx, 'log'):
                dc.reconcile_launches(ctx)
            self.assertEqual(st['fails'], 0)
            self.assertEqual((st['start_try'], st['next_try']), (0, 2) if item else (1, 0))
            self.assertEqual(st['last'].get('item'), item)

    def test_busy_manual_run_saves_harvest(self):
        dc = load()
        cat = mock.Mock(max_runs=1)
        for task_id, reason in (('busy', 'already has a run'), ('other', 'max_runs 1')):
            ctx = mock.Mock()
            ctx.state = {'running': [{'id': 'busy'}], 'launching': []}
            cat.task.return_value = {'id': task_id}
            with self.subTest(task_id=task_id), mock.patch.object(dc, 'Ctx', return_value=ctx), mock.patch.object(dc, 'Lock'), \
                    mock.patch.object(dc, 'trust_error', return_value=(cat, None)), mock.patch.object(dc, 'harvest') as harvest:
                with self.assertRaisesRegex(dc.CronError, reason):
                    dc.cmd_run(types.SimpleNamespace(id=task_id), {})
                harvest.assert_called_once_with(ctx)
                ctx.save_state.assert_called_once()

    def test_status_pause_scope(self):
        dc = load()
        for paused, expected in ((True, 'paused: yes'), (False, 'paused: elastic only')):
            data = dict(trust='ok', paused=paused, paused_elastic=True, last_tick=None, running=[], launching=0,
                        tasks={}, elastic_enabled=True, elastic={})
            with mock.patch.object(dc, 'status_data', return_value=data), contextlib.redirect_stdout(io.StringIO()) as out:
                dc.cmd_status(types.SimpleNamespace(json=False), {})
            self.assertIn(expected, out.getvalue().splitlines())

    def test_status_reports_disabled_filler_and_unconfirmed_launch(self):
        dc = load()
        data = dict(trust='ok', paused=False, paused_elastic=False, last_tick=None, running=[], launching=1,
                    tasks={}, elastic_enabled=False, elastic={'index': 1})
        with mock.patch.object(dc, 'status_data', return_value=data), contextlib.redirect_stdout(io.StringIO()) as out:
            dc.cmd_status(types.SimpleNamespace(json=False), {})
        for line in ('elastic: off', 'launching: 1'):
            with self.subTest(line=line):
                self.assertIn(line, out.getvalue())


class ReviewTests(Base):
    def setUp(self):
        super().setUp()
        self.dc = self.env.dc
        self.ctx = self.dc.Ctx(self.env.settings)
        self.ctx.prepare()
        self.ctx.load_state()
        self.fire = self.at(6, 30)

    def fetching(self, others=(), name='subm-open-prs'):
        spec = {'fetcher': name}
        if name == 'jira-issues':
            spec['projects'] = ['ABC']
        self.env.write_catalog([task(prefetch=spec, content='internal'), *others])
        self.env.tick(self.at(6, 0))
        pf = self.dc.prefetch_module()

        def fetch(env, name, spec, state, root, owner, limit):
            path = os.path.join(root, 'daily')
            os.makedirs(path)
            ops = [{'state': 'prefetch/t1/seen.json', 'data': {'cover': ['a/b#1@abc']}}]
            return pf.Result([pf.Item('daily', path, ops)])

        patch = mock.patch.object(pf, 'run_fetcher', side_effect=fetch)
        self.addCleanup(patch.stop)
        return patch.start()

    def test_linked_mirror_root_and_unrelated_repos_survive(self):
        root = Path(self.ctx.state_dir) / self.dc.MIRRORS_FOLDER
        outside = self.env.tmp / 'outside'
        for path in (outside / 'a__b.git', outside / 'mine.git'):
            path.mkdir(parents=True)
            (path / 'f').write_text('x')
            os.utime(path, (1, 1))
        root.symlink_to(outside)
        with mock.patch.object(self.dc, 'MIRRORS_MAX', 0):
            self.dc.prune_caches(self.ctx, self.fire)
            self.assertTrue((outside / 'a__b.git').exists())
            root.unlink()
            outside.rename(root)
            self.ctx.state['logged'].clear()
            self.dc.prune_caches(self.ctx, self.fire)
            self.assertEqual(os.listdir(root), ['mine.git'])

    def test_linked_stamp_neither_granted_nor_deleted(self):
        self.fetching()
        with mock.patch.object(self.dc, 'process_queues'):
            self.env.tick(self.fire)
        stamp = Path(self.env.state()['tasks']['t1']['queue'][0]['snap']).parent
        outside = self.env.tmp / 'outside'
        stamp.rename(outside)
        stamp.symlink_to(outside)
        self.env.tick(self.fire + 60)
        self.dc.drop_cache(self.ctx, str(stamp / 'daily'))
        self.assertTrue((outside / 'daily').exists())
        self.assertFalse(self.env.runs())

    def test_snapshot_swapped_during_preparation_is_not_granted(self):
        self.fetching()
        outside = self.env.tmp / 'outside'

        def swap(*args):
            stamp = next((Path(self.ctx.snap_dir) / 't1').iterdir())
            stamp.rename(outside)
            stamp.symlink_to(outside)

        with mock.patch.object(self.dc, 'checkout_copies', swap):
            self.env.tick(self.fire)
        self.assertFalse(self.env.runs())
        self.assertTrue((outside / 'daily').exists())

    def test_state_io_and_failed_quarantine_preserve_state(self):
        self.start_one()
        path = Path(self.ctx.state_file())
        original = os.open

        def denied(name, *args, **kwargs):
            if str(name) == str(path):
                raise PermissionError(errno.EACCES, 'denied')
            return original(name, *args, **kwargs)

        with mock.patch.object(os, 'open', denied), self.assertRaises(OSError):
            self.ctx.load_state()
        self.assertEqual(len(self.env.state()['running']), 1)
        path.write_text('{')
        with mock.patch.object(os, 'replace', side_effect=OSError), self.assertRaises(OSError):
            self.ctx.load_state()
        self.assertEqual(path.read_text(), '{')

    def test_bad_metadata_does_not_block_next_task(self):
        self.env.cfg({'result_text': 'VERDICT: MİNOR', 'status_text': '[' * 2000 + ']' * 2000})
        self.env.write_catalog([task(), task('other', '31 6 * * *')])
        self.env.tick(self.fire - 60)
        self.env.tick(self.fire)
        self.env.finish()
        self.env.tick(self.fire + 60)
        self.assertEqual(self.env.state()['running'][0]['id'], 'other')
        self.assertIsNone(self.dc.worst_verdict([b'VERDICT: M\xc4\xb0NOR']))

    def test_fetch_consumes_fire_in_same_save(self):
        fetch = self.fetching()
        with mock.patch.object(self.dc, 'process_queues', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.env.tick(self.fire)
        st = self.env.state()['tasks']['t1']
        self.assertTrue(st['queue'])
        self.assertIsNone(st.get('pending'))
        self.assertEqual(st['last_fired'], self.fire // 60)
        self.env.tick(self.fire + 60)
        self.env.finish()
        self.env.tick(self.fire + 120)
        self.assertEqual(fetch.call_count, 1)

    def test_manual_reuses_waiting_snapshot(self):
        fetch = self.fetching()
        with mock.patch.object(self.dc, 'process_queues'):
            self.env.tick(self.fire)
        snap = self.env.state()['tasks']['t1']['queue'][0]['snap']
        self.assertEqual(self.env.cli('run', 't1')[0], 0)
        self.assertEqual(self.env.state()['running'][0]['snap'], snap)
        self.assertEqual(fetch.call_count, 1)

    def test_signalled_launcher_is_adopted(self):
        call = self.dc.delegate_call

        def signal(settings, argv, *args, **kwargs):
            result = call(settings, argv, *args, **kwargs)
            return (-15, '', '') if '--prompt-file' in argv else result

        with mock.patch.object(self.dc, 'delegate_call', signal):
            self.start_one()
        self.assertEqual(len(self.env.state()['launching']), 1)
        self.env.tick(self.fire + 60)
        self.assertEqual(len(self.env.state()['running']), 1)
        self.assertEqual(len(self.env.runs()), 1)

    def test_unconfirmed_item_retries_after_grace_and_backoff(self):
        fetch = self.fetching()
        with mock.patch.object(self.dc, 'scheduled_refusal', return_value=None), \
                mock.patch.object(self.dc, 'delegate_call', return_value=(-1, '', 'timed out')):
            code, out, _ = self.env.cli('run', 't1')
        self.assertEqual(code, 1)
        self.assertIn('unconfirmed', out)
        self.assertTrue(self.env.state()['tasks']['t1']['queue'])
        self.edit_state(lambda st: st['launching'][0].update(real=1))
        self.env.tick(self.fire - 60)
        retry = self.env.state()['tasks']['t1']['start_try']
        self.assertFalse(self.env.runs())
        self.env.tick(retry)
        self.assertEqual(len(self.env.runs()), 1)
        self.assertEqual(fetch.call_count, 1)

    def test_coverage_survives_harvest_replay(self):
        self.fetching()
        self.env.tick(self.fire)
        run = self.env.state()['running'][0]
        folder = Path(self.dc.staging_run_dir(self.ctx, run['artifacts']))
        (folder / 'cursor.txt').write_text('covered: a/b#1@abc\n')
        self.env.finish()
        with mock.patch.object(self.dc.Ctx, 'save_state', side_effect=OSError), self.assertRaises(OSError):
            self.env.tick(self.fire + 60)
        seen = Path(self.ctx.state_dir) / 'prefetch/t1/seen.json'
        self.assertEqual(json.loads(seen.read_text())['keys'], ['a/b#1@abc'])
        self.env.tick(self.fire + 120)
        self.assertEqual(json.loads(seen.read_text())['keys'], ['a/b#1@abc'])

    def test_broken_snapshot_only_backs_off_its_task(self):
        self.fetching([task('other')])
        (Path(self.ctx.snap_dir) / 't1').touch()
        self.env.tick(self.fire)
        self.assertEqual(self.env.state()['running'][0]['id'], 'other')
        self.assertGreater(self.env.state()['tasks']['t1']['next_try'], self.fire)

    def test_copy_retry_keeps_next_fire(self):
        self.start_one(cron='30,31 6 * * *')
        self.env.finish()
        with mock.patch.object(self.dc, 'copy_results', side_effect=OSError):
            self.env.tick(self.fire + 60)
        self.env.tick(self.fire + 120)
        self.assertEqual(len(self.env.runs()), 2)

    def test_deadline_after_preparation(self):
        with mock.patch.object(self.dc, 'checkout_copies', side_effect=lambda ctx, *a: setattr(ctx, 'deadline', 0)):
            self.start_one()
        self.assertFalse(self.env.runs())
        self.assertTrue(self.env.state()['tasks']['t1']['pending'])

    def test_no_more_checkout_probes_after_deadline(self):
        self.ctx.deadline = time.monotonic() + 60

        def classify(*args):
            self.ctx.deadline = 0
            return 'open'

        with mock.patch.object(self.dc, 'checkout_identity', return_value='a/b') as identity, \
                mock.patch.object(self.dc, 'checkout_class', classify), self.assertRaises(self.dc.Later):
            self.dc.checkout_copies(self.ctx, {'first': '/a', 'second': '/b'}, 'open')
        self.assertEqual(identity.call_count, 1)

    def test_account_wait_from_refusal(self):
        self.env.cfg({'run_codes': [3]})
        with mock.patch.object(self.dc, 'checkout_copies', side_effect=lambda *a: self.dc.NOW.__setitem__(0, self.fire + 90)):
            self.start_one()
        self.assertEqual(self.env.state()['tasks']['t1']['next_try'], self.fire + 390)

    def test_elastic_promotion_saves_rotation_and_cooldown(self):
        self.env.write_catalog([], settings={'max_runs': 3, 'elastic': {'enabled': True, 'workers': 2}},
                               elastic={'a.txt': 'A', 'b.txt': 'B'})
        self.env.cfg({'pick': GO})
        with mock.patch.object(self.dc, 'prune_snapshots', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.env.tick(self.fire)
        self.env.tick(self.fire + 15)
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.fire + 60)
        self.assertTrue(self.env.state()['running'][-1]['prompt'].endswith('b.txt'))

    def test_elastic_adoption_rotates_once(self):
        self.env.write_catalog([], settings={'max_runs': 3, 'elastic': {'enabled': True, 'workers': 2}},
                               elastic={'a.txt': 'A', 'b.txt': 'B'})
        self.env.cfg({'pick': GO, 'run_output': 'unconfirmed'})
        self.env.tick(self.fire)
        self.env.tick(self.fire + 60)
        self.assertEqual(len(self.env.runs()), 1)
        self.assertEqual(self.env.state()['elastic']['index'], 1)
        self.assertEqual(self.env.state()['elastic']['cooldown_until'], self.fire + 120)

    def test_short_catalog_write(self):
        self.env.write_catalog(sign=False)
        cat = self.dc.load_catalog(self.env.settings, signature=False)
        write = os.write
        with mock.patch.object(os, 'write', lambda fd, data: write(fd, data[:12])):
            newer = self.dc.bump_generation(self.env.settings, cat)
        self.assertEqual(newer.raw, cat.raw.replace(b'generation: 1', b'generation: 2'))
        with mock.patch.object(os, 'write', lambda fd, data: write(fd, data[:3])), mock.patch.object(sys, 'stdin', io.StringIO('dummy-token')):
            self.assertEqual(self.env.cli('token-set')[0], 0)
        self.assertEqual(self.ctx.read_token(), 'dummy-token')

    def test_token_permissions_and_links(self):
        token = self.env.root / self.dc.TOKEN_FILE
        token.write_text('abc123456')
        for mode in (0o644, 0o640):
            token.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(self.dc.CronError):
                self.ctx.read_token()
        token.rename(token.with_suffix('.real'))
        token.symlink_to(token.with_suffix('.real'))
        with self.assertRaises(self.dc.CronError):
            self.ctx.read_token()

    @unittest.skipIf(sys.platform == 'darwin', 'Jira is Linux only')
    def test_jira_ignores_bad_github_token(self):
        fetch = self.fetching(name='jira-issues')
        token = self.env.root / self.dc.TOKEN_FILE
        token.touch()
        token.chmod(0o666)
        self.env.tick(self.fire)
        fetch.assert_called_once()
        self.assertIsNone(fetch.call_args.args[0].token)

    def test_fixed_minutes_do_not_repeat_three_hours_west(self):
        self.env.write_catalog([task(cron='0-59 0-23 * * *')], sign=False)
        cat = self.dc.load_catalog(self.env.settings, signature=False)
        for hour in range(6, 13):
            self.dc.scan_clock(self.ctx, cat, self.at(hour, 0))
        self.ctx.task_state('t1')['pending'] = None
        self.ctx.save_state()
        self.ctx.load_state()
        after = self.at(12, 1)
        os.environ['TZ'] = 'UTC3'
        time.tzset()
        self.dc.scan_clock(self.ctx, cat, after)
        self.assertIsNone(self.ctx.task_state('t1').get('pending'))

    def test_sleep_excluded_from_estimated_runtime(self):
        secs, _, hit = self.dc.run_time({'started': 0, 'asleep': 28800}, 'failed', 28800, [0])
        self.assertEqual(secs, 0)
        self.assertFalse(hit)

    def test_invalid_elastic_folder_is_not_inspected(self):
        for folder in ([], '../outside'):
            self.env.write_catalog(settings={'elastic': {'enabled': True, 'prompts': folder}}, sign=False)
            with mock.patch.object(self.dc, 'list_in_dir', return_value=[]) as listing:
                errors = self.dc.validate(self.dc.load_catalog(self.env.settings, signature=False), self.env.settings).errors
            self.assertTrue(errors)
            listing.assert_not_called()

    def test_task_ids_fit_artifacts_and_results(self):
        for name in ('-a', 'elastic'):
            with self.subTest(name=name):
                self.env.write_catalog([task(name)], sign=False)
                self.assertTrue(self.dc.validate(self.dc.load_catalog(self.env.settings, signature=False), self.env.settings).errors)


class PassingFailureTests(Base):
    def once(self, name, number, match):
        """Patch dc.os.<name> to fail once with that errno on the first path `match` accepts."""
        real, left = getattr(self.env.dc.os, name), [1]

        def call(path, *args, **kwargs):
            if left and match(str(path)):
                left.pop()
                raise OSError(number, os.strerror(number), str(path))
            return real(path, *args, **kwargs)
        return mock.patch.object(self.env.dc.os, name, call)

    def test_a_run_folder_or_answer_that_cannot_be_read_just_now_is_copied_later_not_run_again(self):
        for name, match in (('listdir', lambda p: p.startswith(str(self.env.home / '.cache/delegate/runs') + '/')),
                            ('open', lambda p: p.endswith('/1.md'))):
            with self.subTest(name):
                env = self.env = Env()
                self.addCleanup(env.close)
                self.start_one()
                env.finish(0)
                with self.once(name, errno.EIO, match):
                    env.tick(self.at(6, 31))
                self.assertEqual(len(env.state()['running']), 1)
                env.tick(self.at(6, 32))
                self.assertEqual(env.state()['running'], [])
                self.assertEqual(env.state()['tasks']['t1']['last']['outcome'], 'ok')
                self.assertEqual(len(env.runs()), 1)

    def test_a_failed_run_that_cannot_be_read_keeps_what_can_be_read_in_the_end(self):
        for lasts, ticks in ((False, 2), (True, 3)):
            with self.subTest(lasts=lasts):
                env = self.env = Env()
                self.addCleanup(env.close)
                self.start_one()
                env.finish(1)
                real, failed = env.dc.os.open, []

                def call(path, *args, **kwargs):
                    if str(path).endswith('/1.md') and (lasts or not failed):
                        failed.append(path)
                        raise OSError(errno.EIO, 'x', str(path))
                    return real(path, *args, **kwargs)
                with mock.patch.object(env.dc.os, 'open', call):
                    for minute in range(31, 31 + ticks):
                        env.tick(self.at(6, minute))
                self.assertEqual(env.state()['running'], [])
                last = env.state()['tasks']['t1']['last']
                self.assertEqual(last['outcome'], 'failed')
                self.assertTrue(last['results'])

    def test_an_answer_whose_read_fails_at_the_last_try_leaves_the_others_kept(self):
        self.start_one()
        run = Path(self.env.state()['running'][0]['dir'])
        (run / '2.md').write_text('VERDICT: ok, the second\n')
        self.env.finish(1)
        real = self.env.dc._read_fd

        def flaky(fd, cap, label):
            if str(label).endswith('/1.md'):
                raise OSError(errno.EIO, 'x')
            return real(fd, cap, label)
        with mock.patch.object(self.env.dc, '_read_fd', flaky):
            for minute in (31, 32, 33):
                self.env.tick(self.at(6, minute))
        last = self.env.state()['tasks']['t1']['last']
        self.assertEqual(last['outcome'], 'failed')
        self.assertTrue((Path(last['results']) / '2.md').exists())

    def test_a_run_folder_is_lost_only_when_surely_gone(self):
        gone = self.env.dc.run_folder_gone
        self.assertTrue(gone(str(self.env.root / 'nowhere')))
        self.assertFalse(gone(str(self.env.root)))
        with mock.patch.object(self.env.dc.os, 'stat', side_effect=OSError(errno.EIO, 'x')):
            self.assertFalse(gone(str(self.env.root)))

    def test_a_state_file_that_cannot_be_read_just_now_is_kept_for_the_next_tick(self):
        self.start_one()
        path = self.env.root / 'state' / 'state.json'
        before = path.read_bytes()
        with self.once('open', errno.EMFILE, lambda p: p.endswith('/state.json')), self.assertRaises(OSError):
            self.env.tick(self.at(6, 31))  # `tick` in the unit logs it and tries again
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.glob('state.json.bad-*')), [])

    def test_a_huge_time_in_a_reservation_does_not_stop_the_tick(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.edit_state(lambda s: s['launching'].append(
            {'nonce': 'a' * 12, 'id': 't1', 'at': int(self.at(6, 0)), 'real': 10 ** 350, 'sha': 'a' * 64, 'size': 1,
             'timeout_min': 30, 'elastic': False, 'prompt': 'p', 'expect': 'verdict'}))
        self.assertEqual(self.env.tick(self.at(6, 1)), 0)

    def test_a_run_plan_whose_start_is_not_a_time_is_not_adopted(self):
        self.start_one()
        run = Path(self.env.state()['running'][0]['dir'])
        ctx = self.env.dc.Ctx(self.env.settings)
        body = (run / 'prompt.md').read_bytes()
        reservation = {'real': 0, 'size': len(body), 'sha': hashlib.sha256(body).hexdigest()}
        self.assertIsNotNone(self.env.dc.find_launched(ctx, reservation, set()))
        plan = json.loads((run / 'plan.json').read_text())
        for bad in (float('nan'), float('inf'), 10 ** 350):
            (run / 'plan.json').write_text(json.dumps(dict(plan, started=bad)))
            self.assertIsNone(self.env.dc.find_launched(ctx, reservation, set()), bad)

    def test_an_elastic_pause_outlives_a_damaged_state(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cli('pause', '--elastic')
        (self.env.root / 'state' / 'state.json').write_text('{')
        self.env.tick(self.at(6, 1))
        status = json.loads(self.env.cli('status', '--json')[1])
        self.assertEqual((status['paused'], status['paused_elastic']), (False, True))
        for resume in (('resume', '--elastic'), ('resume',)):
            self.env.cli('pause', '--elastic')
            self.env.cli(*resume)
            self.assertFalse(json.loads(self.env.cli('status', '--json')[1])['paused_elastic'], resume)

    def test_a_task_due_every_minute_does_not_keep_an_hourly_one_from_the_only_slot(self):
        self.env.write_catalog([task('often', cron='* * * * *'), task('hourly', cron='0 7 * * *')], settings={'max_runs': 1})
        self.env.finish(0)
        for minute in range(58, 64):
            self.env.tick(self.at(6 + minute // 60, minute % 60))
        self.assertIsNotNone(self.env.state()['tasks']['hourly'].get('last_fired'))


class FlagTests(Base):
    def test_a_flag_is_listed_only_when_the_whole_word_is(self):
        lists = self.env.dc.lists_flag
        self.assertTrue(lists('usage: delegate run [--web {on,off}] [--guard DIR]', '--web'))
        self.assertTrue(lists('  --web=on|off  no web', '--web'))
        self.assertFalse(lists('usage: delegate run [--web-search] [--webfetch X]', '--web'))
        self.assertFalse(lists('usage: delegate run [--guarded]', '--guard'))
        self.assertFalse(lists('usage: delegate run [--no-confine]', '--confine'))


class CheckoutTests(Base):
    SETTINGS = {'max_runs': 2, 'checkouts': {'repo': '~/repo'}}
    PROMPT = 'Review the checkout on the `CHECKOUT repo:` line.\n'

    def git(self, *args):
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='a',
                   GIT_AUTHOR_EMAIL='a@example.invalid', GIT_COMMITTER_NAME='a', GIT_COMMITTER_EMAIL='a@example.invalid')
        return subprocess.run(['git', '-C', str(self.src)] + list(args), env=env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def git_in(self, folder, *args):
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
        return subprocess.run(['git', '-C', str(folder)] + list(args), env=env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, name):
        (self.src / name).write_text(name)
        self.git('add', name)
        self.git('commit', '-qm', name)

    def setUp(self):
        super().setUp()
        self.src = self.env.home / 'repo'
        self.src.mkdir()
        self.git('init', '-q', '-b', 'work')
        self.commit('pushed')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.commit('unpushed')
        (self.src / 'config.yml').write_text('private')  # untracked
        self.classify('internal')
        self.online = True  # whether the fetch from GitHub works: the stub marks the copy refreshed, as the real fetch does when it works
        prefetch = self.env.dc.prefetch_module()
        real = prefetch.checkout_snapshot

        self.fetched_for = []  # the repository each grant asked the fetch to take

        def snapshot(*args):
            self.fetched_for.append(args[6] if len(args) > 6 else None)
            if not self.online:
                return real(*args)  # the real fetch fails here too: the folder has no GitHub origin to read
            fetched = (args[1], prefetch.checkout_head(args[0], args[1]))
            with mock.patch.object(prefetch, 'refresh_main', lambda *a, **k: fetched):
                result = real(*args)
            args[4]['refreshed'] = True
            return result
        patch = mock.patch.object(prefetch, 'checkout_snapshot', snapshot)
        patch.start()
        self.addCleanup(patch.stop)
        self.real_identity = self.env.dc.checkout_identity
        self.identity = 'o/a'  # the GitHub repository the folder's origin names (the folder here has no GitHub origin to read)
        self.identity_reads = []
        self.identity_envs = []  # the environment each identity read was given
        patch = mock.patch.object(self.env.dc, 'checkout_identity',
                                  lambda ctx, real, env=None: self.identity_reads.append(real) or self.identity_envs.append(env) or (
                                      self.identity(len(self.identity_reads)) if callable(self.identity) else self.identity))
        patch.start()
        self.addCleanup(patch.stop)

    def classify(self, answer, code=0):
        """The folder classifier agent-start installs: this stub prints `answer` for any folder and exits `code`."""
        helper = self.env.home / self.env.dc.DATA_GROUP_REL
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text('#!/bin/sh\n[ "$1" = --dir ] && [ "$3" = --content ] && [ "$4" = --strict ] || exit 2\n'
                          'echo "$2" >> "%s"\necho "$PWD $HOME $PATH ${SECRET_TEST_VAR-unset} ${DBUS_SESSION_BUS_ADDRESS-unset} ${XDG_RUNTIME_DIR-unset}" >> "%s"\n'
                          '[ -z "%s" ] || echo "%s"\nexit %d\n'
                          % (self.env.home / 'classified', self.env.home / 'classified-env', answer, answer, code))
        helper.chmod(0o755)

    def start(self, tasks=None, settings=None):
        self.env.write_catalog(tasks or [task(content='internal', text=self.PROMPT)], settings=settings or self.SETTINGS)
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))

    def copy_of(self, argv):
        prompt = Path(argv[argv.index('--prompt-file') + 1]).read_text()
        first = prompt.splitlines()[0]
        self.assertTrue(first.startswith('CHECKOUT repo: '), first)
        path = Path(first.split()[2])
        self.assertIn(str(path), [argv[i + 1] for i, a in enumerate(argv) if a == '--allow-read'])
        return path

    def test_a_run_reads_a_copy_of_origin_main_and_nothing_else_of_the_folder(self):
        self.start()
        copy = self.copy_of(self.env.runs()[0]['argv'])
        self.assertEqual(sorted(p.name for p in copy.iterdir()), ['.git', 'pushed'])
        self.src, src = copy, self.src
        self.assertEqual(self.git('log', 'origin/main', '--format=%s'), 'pushed')
        self.assertNotIn('unpushed', self.git('log', '--all', '--format=%s'))
        self.src = src

    def test_a_copy_has_no_trace_of_the_source_path_or_the_host_identity(self):
        self.start()
        copy = self.copy_of(self.env.runs()[0]['argv'])
        self.assertFalse((copy / '.git' / 'FETCH_HEAD').exists())
        self.assertFalse((copy / '.git' / 'logs').exists())
        self.assertEqual(self.git_in(copy, 'log', 'origin/main', '--format=%s'), 'pushed')

    def test_checkout_copies_over_the_total_cap_lose_the_oldest_but_never_one_a_run_may_read(self):
        at = self.at(6, 0)
        root = self.env.root / 'state' / 'checkouts'
        for name, age in (('old', 5 * 3600), ('mid', 4 * 3600), ('busy', 600)):
            copy = root / 'repo' / name
            copy.mkdir(parents=True, mode=0o700)
            (copy / 'blob').write_bytes(b'x' * 300)
            os.utime(copy, (at - age, at - age))
        logged = []
        ctx = types.SimpleNamespace(state_dir=str(self.env.root / 'state'), log=logged.append, state={'logged': {}})
        with mock.patch.object(self.env.dc, 'CHECKOUT_TOTAL_MAX', 700):
            self.env.dc.prune_checkout_total(ctx, at, str(root))
        self.assertEqual(sorted(os.listdir(root / 'repo')), ['busy', 'mid'])  # 900 bytes over 700: only the oldest had to go
        self.assertEqual(len(logged), 1, logged)
        self.assertIn('all copies were over', logged[0])
        with mock.patch.object(self.env.dc, 'CHECKOUT_TOTAL_MAX', 1):  # measured every 30 minutes: not again at once
            self.env.dc.prune_checkout_total(ctx, at + 60, str(root))
        self.assertEqual(sorted(os.listdir(root / 'repo')), ['busy', 'mid'])
        ctx.state['logged'] = {}  # half an hour later
        with mock.patch.object(self.env.dc, 'CHECKOUT_TOTAL_MAX', 1):
            self.env.dc.prune_checkout_total(ctx, at + 4000, str(root))
        self.assertEqual(sorted(os.listdir(root / 'repo')), ['busy'])  # 'busy' is 4600 s old, still inside the two hours a run may read it
        # a removal that fails part way leaves no copy under a commit's name (the folder is renamed out of the way first)
        late = root / 'repo' / 'late'
        late.mkdir(mode=0o700)
        (late / 'blob').write_bytes(b'x' * 300)
        os.utime(late, (at - 9000, at - 9000))
        ctx.state['logged'] = {}
        real_rmtree = self.env.dc.shutil.rmtree
        with mock.patch.object(self.env.dc, 'CHECKOUT_TOTAL_MAX', 1), \
                mock.patch.object(self.env.dc.shutil, 'rmtree', lambda *a, **k: None):  # the removal never happens
            self.env.dc.prune_checkout_total(ctx, at + 4000, str(root))
        self.assertFalse((root / 'repo' / 'late').exists())
        self.assertEqual(sorted(os.listdir(root / 'repo')), ['.gone-late', 'busy'])
        real_rmtree(root / 'repo' / '.gone-late')

    def test_a_run_the_machine_slept_through_keeps_the_copy_it_reads(self):
        self.start()
        copy = self.copy_of(self.env.runs()[0]['argv'])
        os.utime(copy, (self.at(6, 30), self.at(6, 30)))  # the clock of the tests, not the machine's
        monday = self.at(6, 0) + 3 * 86400
        with mock.patch.object(self.env.dc, 'CHECKOUT_TOTAL_MAX', 1):
            self.env.tick(monday)
        self.assertEqual(len(self.env.state()['running']), 1)
        self.assertTrue((copy / 'pushed').is_file())
        self.env.finish(0)
        self.env.tick(monday + 60)  # over: the copy is an old one like any other
        self.assertFalse(copy.exists())

    def test_the_cap_and_the_age_prune_never_follow_a_link_out_of_the_checkouts_folder(self):
        at = self.at(6, 0)
        outside = self.env.root / 'outside'
        (outside / 'keep').mkdir(parents=True)
        (outside / 'keep' / 'blob').write_bytes(b'x' * 300)
        root = self.env.root / 'state' / 'checkouts'
        (root / 'repo').mkdir(parents=True, mode=0o700)
        os.symlink(outside / 'keep', root / 'repo' / 'linked')  # a link as a copy
        os.symlink(outside, root / 'linkedname')  # a link as a repository folder
        (root / 'bad name!').mkdir()
        (root / 'bad name!' / 'old').mkdir()
        (root / 'bad name!' / 'old' / 'blob').write_bytes(b'x' * 300)
        for path in (root / 'repo', root / 'bad name!', root / 'bad name!' / 'old', outside / 'keep', outside, root / 'linkedname'):
            os.utime(path, (at - 90000, at - 90000), follow_symlinks=False)
        os.utime(root / 'repo' / 'linked', (at - 90000, at - 90000), follow_symlinks=False)  # old by every measure
        ctx = types.SimpleNamespace(state_dir=str(self.env.root / 'state'), log=lambda _m: None, state={'logged': {}})
        with mock.patch.object(self.env.dc, 'CHECKOUT_TOTAL_MAX', 1):
            self.env.dc.prune_checkout_total(ctx, at, str(root))
            self.env.dc.prune_checkouts(ctx, at)
        self.assertEqual(sorted(p.name for p in (outside / 'keep').iterdir()), ['blob'])  # a link is never followed
        self.assertTrue((root / 'repo' / 'linked').is_symlink())
        self.assertTrue((root / 'linkedname').is_symlink())
        self.assertTrue((root / 'bad name!' / 'old' / 'blob').is_file())  # a name that is no repository folder is left alone

    def test_a_copy_that_was_not_just_fetched_from_github_is_never_given(self):
        self.online = False
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertIn('could not be refreshed', self.env.log())

    def test_a_copy_whose_first_fetch_had_no_time_waits_and_counts_no_failure(self):
        prefetch = self.env.dc.prefetch_module()

        def short(*args):
            args[4].update(refreshed=False, short=True)
            return str(self.src), '0' * 40
        with mock.patch.object(prefetch, 'checkout_snapshot', short):
            self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertIn('too little of the tick', self.env.log())
        self.assertNotIn('could not be refreshed', self.env.log())
        self.start()  # the next tick has the time
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_refreshed_copy_names_its_commit_and_says_it_is_from_github(self):
        self.start()
        prompt = Path(self.env.runs()[0]['argv'][self.env.runs()[0]['argv'].index('--prompt-file') + 1]).read_text()
        self.assertRegex(prompt.splitlines()[0], r'\(origin/main [0-9a-f]{12}\)$')
        self.assertIn('main from GitHub, fetched at the start of this scheduler pass', prompt)
        self.assertNotIn('not refreshed', prompt)

    def test_a_run_gets_only_the_checkouts_its_prompt_names(self):
        other = self.env.home / 'other'
        other.mkdir()
        subprocess.run(['git', '-C', str(other), 'init', '-q', '-b', 'main'], check=True)  # no origin/main: unusable
        settings = {'max_runs': 2, 'checkouts': {'repo': '~/repo', 'other': '~/other'}}
        self.start(settings=settings)
        argv = self.env.runs()[0]['argv']
        reads = [argv[i + 1] for i, a in enumerate(argv) if a == '--allow-read']
        self.assertEqual(len([r for r in reads if '/checkouts/' in r]), 1, reads)
        self.assertEqual(self.env.state()['tasks']['t1'].get('fails', 0), 0)
        self.assertFalse((self.env.root / 'state' / 'checkouts' / 'other').exists())

    def test_a_checkout_of_a_stricter_class_than_the_task_is_never_copied(self):
        for folder, content in (('internal', 'open'), ('personal', 'open'), ('personal', 'internal'),
                                ('internal', 'personal')):
            with self.subTest(folder=folder, task=content):
                self.classify(folder)
                self.start(tasks=[task(content=content, text=self.PROMPT)])
                self.assertEqual(self.env.runs(), [])
                self.assertFalse((self.env.root / 'state' / 'checkouts' / 'repo').exists())
                self.assertIn('holds %s data' % folder, self.env.log())
                self.assertNotIn('nothing is copied', self.env.log())
                self.setUp()  # a fresh home for the next case

    def test_a_checkout_of_the_tasks_own_class_or_an_open_one_is_copied_when_it_was_just_fetched(self):
        for folder, content in (('internal', 'internal'), ('personal', 'personal'), ('open', 'open'), ('open', 'internal'),
                                ('open', 'personal')):
            with self.subTest(folder=folder, task=content):
                self.setUp()  # a fresh home for each case
                self.classify(folder)
                self.start(tasks=[task(content=content, text=self.PROMPT)])
                self.assertEqual(len(self.env.runs()), 1)
        for folder, content in (('internal', 'internal'), ('personal', 'personal'), ('open', 'open'), ('open', 'personal')):
            with self.subTest(offline=folder, task=content):
                self.setUp()
                self.online = False  # whatever the class, a copy that could not be fetched is a ref of unknown history
                self.classify(folder)
                self.start(tasks=[task(content=content, text=self.PROMPT)])
                self.assertEqual(self.env.runs(), [])
                self.assertIn('could not be refreshed', self.env.log())

    def test_an_offline_checkout_is_not_given_after_its_class_changes_whatever_the_path_or_ref(self):
        self.start(tasks=[task(content='internal', text=self.PROMPT)])
        self.assertEqual(len(self.env.runs()), 1)  # internal, fetched
        self.env.finish()
        self.env.tick(self.at(6, 45))
        self.online = False
        self.classify('personal')  # the folder's origin was re-pointed to a personal remote, and the fetch fails
        self.env.write_catalog([task(content='personal', text=self.PROMPT)], settings=self.SETTINGS)
        link = self.env.home / 'alias'
        os.symlink(self.src, link)
        for label, settings in (('same path', self.SETTINGS), ('another spelling', {'max_runs': 2, 'checkouts': {'repo': '~/alias'}}),
                                ('another name', {'max_runs': 2, 'checkouts': {'other': '~/alias'}})):
            with self.subTest(label):
                text = self.PROMPT.replace('repo', 'other') if 'other' in settings['checkouts'] else self.PROMPT
                self.env.write_catalog([task(content='personal', text=text)], settings=settings)
                self.env.tick(self.at(6, 30) + 86400 * (1 + len(label)))
                self.assertEqual(len(self.env.runs()), 1, self.env.log())
                self.git_in(self.src, 'update-ref', 'refs/remotes/origin/main', 'HEAD')  # a ref that moved is no proof either
                self.env.tick(self.at(6, 30) + 86400 * (2 + len(label)))
                self.assertEqual(len(self.env.runs()), 1, self.env.log())
        self.online = True  # the fetch from the new remote works: the run goes
        self.env.tick(self.at(6, 30) + 86400 * 40)
        self.assertEqual(len(self.env.runs()), 2)
        self.assertNotIn('checkout_class', self.env.state())  # no record of the folder is kept

    def test_a_copy_cached_for_one_remote_is_not_given_once_the_folder_names_another(self):
        # two tasks of one tick: the folder is re-pointed between them, so the first task's internal copy must not reach the open one
        dc = self.env.dc
        ctx = dc.Ctx(self.env.settings)
        ctx.prepare()
        ctx.load_state()
        dc.checkout_copies(ctx, {'repo': '~/repo'}, 'internal')
        dc.checkout_copies(ctx, {'repo': '~/repo'}, 'internal')
        self.assertEqual(self.fetched_for, ['o/a'])  # the same remote: fetched once
        self.identity = 'o/b'
        self.classify('open')
        dc.checkout_copies(ctx, {'repo': '~/repo'}, 'open')
        self.assertEqual(self.fetched_for, ['o/a', 'o/b'])

    def test_the_class_and_the_copy_are_bound_to_the_remote_the_folder_names(self):
        home = self.env.home
        ctx = types.SimpleNamespace(settings={'home': str(home)}, checkout_class={}, deadline=None, prefetch_env=lambda: {})
        real = os.path.realpath(self.src)
        self.assertEqual(self.env.dc.checkout_class(ctx, 'repo', real, 'o/a'), 'internal')
        self.env.dc.checkout_class(ctx, 'repo', real, 'o/a')
        self.assertEqual((home / 'classified').read_text().split(), [real])  # asked once for the same remote
        self.classify('personal')
        self.identity = 'o/b'
        self.assertEqual(self.env.dc.checkout_class(ctx, 'repo', real, 'o/b'), 'personal')  # re-pointed in place: asked again
        self.assertEqual((home / 'classified').read_text().split(), [real, real])

    def test_a_deadline_passing_while_the_folder_is_classified_is_tried_later_not_a_failure(self):
        dc = self.env.dc
        ctx = dc.Ctx(self.env.settings)
        ctx.prepare()

        def classify(ctx, *_args):
            ctx.deadline = time.monotonic() - 1
            return 'open'
        with mock.patch.object(dc, 'checkout_class', classify), \
                mock.patch.object(dc, 'checkout_identity', lambda *_a: 'o/a'), self.assertRaises(dc.Later):
            dc.checkout_copies(ctx, {'repo': str(self.src)}, 'open')
        self.assertEqual(ctx.checkout_cache, {})

    def test_a_remote_that_changes_while_the_copy_is_made_is_not_given(self):
        self.identity = lambda n: 'o/a' if n <= 2 else 'o/b'  # read before the class, after it, then at the grant
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertIn('remote of the folder changed while it was copied', self.env.log())

    def test_a_remote_that_changes_while_the_class_is_read_is_not_given(self):
        self.identity = lambda n: 'o/a' if n == 1 else 'o/b'  # internal then, open (and then internal again) by the time the answer came
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertEqual(self.fetched_for, [])
        self.assertIn('remote of the folder changed while its class was read', self.env.log())

    def test_the_fetch_takes_the_repository_the_grant_was_authorized_for_not_the_origin_read_again(self):
        self.start()
        self.assertEqual(self.fetched_for, ['o/a'])  # the folder's origin names no GitHub repository here: only the identity authorizes it
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_folder_with_no_readable_github_remote_is_never_fetched_or_given(self):
        self.identity = ''  # a non-GitHub origin, or one that could not be read
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertEqual(self.fetched_for, [])  # nothing to bind a fetch to: the origin is not read again to choose one
        self.assertIn('names no readable GitHub remote', self.env.log())
        code, out, err = self.env.cli('check')
        self.assertIn('FAIL  checkout repo: the folder names no readable GitHub remote', out)
        self.assertEqual(code, 1)

    def test_check_reads_the_remote_before_and_after_the_class_with_one_read_only_environment(self):
        self.env.write_catalog([task(content='internal', text=self.PROMPT)], settings=self.SETTINGS)
        self.identity_envs.clear()
        code, out, err = self.env.cli('check')
        self.assertIn('PASS  checkout repo holds internal data', out)
        self.assertGreaterEqual(len(self.identity_envs), 2)
        self.assertNotIn(None, self.identity_envs)  # never the scheduler's own state folder (which a read-only check must not make)

    def test_the_remote_recheck_after_the_class_is_read_through_the_real_git_reader_agrees_with_the_first_read(self):
        self.git('remote', 'add', 'origin', 'https://github.com/o/a')
        prefetch = self.env.dc.prefetch_module()
        real = os.path.realpath(self.src)
        ctx = types.SimpleNamespace(settings={'home': str(self.env.home)}, checkout_class={}, deadline=None, prefetch_env=lambda: {})
        env = prefetch.Env()
        self.assertEqual(self.real_identity(ctx, real, env), 'o/a')
        with mock.patch.object(self.env.dc, 'checkout_identity', self.real_identity):
            self.assertEqual(self.env.dc.checkout_class(ctx, 'repo', real, 'o/a', env), 'internal')  # not "changed": same reader, same env
            self.assertEqual(self.env.dc.checkout_class(types.SimpleNamespace(settings={'home': str(self.env.home)}, checkout_class={}, deadline=None,
                                                                              prefetch_env=lambda: {}), 'repo', real, 'o/a', env), 'internal')
            with self.assertRaises(self.env.dc.CronError):
                self.env.dc.checkout_class(types.SimpleNamespace(settings={'home': str(self.env.home)}, checkout_class={}, deadline=None,
                                                                 prefetch_env=lambda: {}), 'repo', real, 'o/b', env)

    def test_no_folder_is_fetched_when_another_checkout_of_the_task_has_no_github_remote(self):
        other = self.env.home / 'zother'
        other.mkdir()
        self.identity = lambda n: 'o/a'
        real_other = os.path.realpath(other)
        reads = self.identity_reads
        with mock.patch.object(self.env.dc, 'checkout_identity',
                               lambda ctx, real, env=None: reads.append(real) or ('' if real == real_other else 'o/a')):
            self.env.write_catalog([task(content='internal', text=self.PROMPT + 'CHECKOUT zother: x\n')],
                                   settings=dict(self.SETTINGS, checkouts={'repo': '~/repo', 'zother': '~/zother'}))
            self.env.tick(self.at(6, 0))
            self.env.tick(self.at(6, 30))
        self.assertEqual(self.env.runs(), [])
        self.assertEqual(self.fetched_for, [])  # the folder that does have a remote was not fetched first

    def test_check_does_not_follow_an_elastic_prompts_setting_that_is_not_a_plain_folder_name(self):
        self.classify('personal')
        outside = self.env.root / 'outside'
        outside.mkdir(parents=True, exist_ok=True)
        (outside / 'x.txt').write_text(self.PROMPT)  # a prompt that names the checkout, outside prompts/
        for bad in (7, '../outside', ['x']):
            settings = dict(self.SETTINGS, elastic={'enabled': True, 'workers': 1, 'prompts': bad, 'content': 'open'})
            self.env.write_catalog([task(content='internal', text='No checkout here.\n')], settings=settings, sign=False)
            code, out, err = self.env.cli('check')
            self.assertNotIn('Traceback', out + err)
            self.assertNotIn('x.txt', out)  # never scanned

    def test_check_asks_about_checkouts_of_an_unsigned_catalog_and_of_elastic_prompts(self):
        settings = dict(self.SETTINGS, elastic={'enabled': True, 'workers': 1, 'prompts': 'elastic', 'content': 'open'})
        self.env.write_catalog([task(content='internal', text='No checkout here.\n')], settings=settings, sign=False)
        el = self.env.root / 'prompts' / 'elastic'
        el.mkdir(parents=True, exist_ok=True)
        (el / 'e1.txt').write_text(self.PROMPT)
        self.classify('personal')
        code, out, err = self.env.cli('check')
        self.assertIn('FAIL  elastic prompt e1.txt (open content) names checkout repo, which holds personal data', out)
        self.assertEqual(code, 1)
        self.assertIn('catalog is not trusted', out)  # unsigned, and still asked

    def test_a_task_that_would_never_get_its_checkout_is_found_by_check_not_after_signing(self):
        self.env.write_catalog([task(content='internal', text=self.PROMPT)], settings=self.SETTINGS)
        code, out, err = self.env.cli('check')
        self.assertIn('PASS  checkout repo holds internal data', out)
        self.assertNotIn('FAIL', out)
        for folder, text in (('personal', 'task t1 (internal content) names checkout repo, which holds personal data'),
                             ('open', None)):
            self.classify(folder)
            code, out, err = self.env.cli('check')
            if text:
                self.assertIn('FAIL  ' + text, out)
                self.assertEqual(code, 1)
            else:
                self.assertNotIn('FAIL', out)  # open data may be read by any task
        self.classify('internal', 4)
        code, out, err = self.env.cli('check')
        self.assertIn('FAIL  checkout repo: its folder class is not confirmed', out)
        self.assertEqual(code, 1)
        (self.env.home / self.env.dc.DATA_GROUP_REL).unlink()
        code, out, err = self.env.cli('check')
        self.assertIn('FAIL  checkout repo: the folder class could not be read', out)
        # a checkout no prompt names is not asked about
        self.env.write_catalog([task(content='internal', text='No checkout here.\n')], settings=self.SETTINGS)
        code, out, err = self.env.cli('check')
        self.assertNotIn('FAIL', out)

    def test_a_slow_classifier_is_waited_for_up_to_three_minutes_then_a_clear_failure(self):
        # a cold classifier on a busy machine took over 60 s: `check` (fleet-sign's second check) must wait for it, not fail
        self.env.write_catalog([task(content='internal', text=self.PROMPT)], settings=self.SETTINGS)
        real = subprocess.run
        waits = []

        def slow(secs):
            def run(argv, *args, **kw):
                if '--strict' not in argv:
                    return real(argv, *args, **kw)
                waits.append(kw.get('timeout'))
                if kw.get('timeout') is None or kw['timeout'] < secs:  # the helper would still be working at the deadline
                    raise subprocess.TimeoutExpired(argv, kw.get('timeout'))
                return real(argv, *args, **kw)
            return run
        with mock.patch.object(self.env.dc.subprocess, 'run', slow(120)):
            code, out, err = self.env.cli('check')
        self.assertIn('PASS  checkout repo holds internal data', out)
        self.assertNotIn('FAIL', out)
        self.assertEqual(set(waits), {180})
        with mock.patch.object(self.env.dc.subprocess, 'run', slow(200)):
            code, out, err = self.env.cli('check')
        self.assertIn('FAIL  checkout repo: the folder class could not be read', out)
        self.assertEqual(code, 1)

    def test_check_makes_nothing_under_the_catalog_folder(self):
        self.start(tasks=[task(content='internal', text=self.PROMPT)])
        root = Path(self.env.settings['catalog_dir'])
        shutil.rmtree(root / 'state' / 'git-home')
        before = sorted(str(p.relative_to(root)) for p in root.rglob('*') if p.name != 'log')
        code, out, err = self.env.cli('check')
        self.assertIn('checkout repo is at origin/main', out)
        self.assertEqual(sorted(str(p.relative_to(root)) for p in root.rglob('*') if p.name != 'log'), before)

    def test_a_classifier_that_fails_is_asked_once_a_tick_and_not_after_the_tick_deadline(self):
        ctx = self.env.dc.Ctx(self.env.settings)
        ident = 'o/r'
        calls = []

        def run(argv, **kwargs):
            calls.append(kwargs['timeout'])
            raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
        helper = self.env.home / self.env.dc.DATA_GROUP_REL
        with mock.patch.object(self.env.dc.subprocess, 'run', run):
            for _ in range(2):
                with self.assertRaises(self.env.dc.CronError):
                    self.env.dc.checkout_class(ctx, 'repo', str(self.src), ident)
            self.assertEqual(calls, [180])
            ctx.deadline = time.monotonic() + 1
            with self.assertRaises(self.env.dc.CronError):
                self.env.dc.checkout_class(ctx, 'other', str(self.src), ident)
            self.assertTrue(0 < calls[1] <= 1)
            ctx.deadline = time.monotonic() - 1
            with self.assertRaises(self.env.dc.CronError):
                self.env.dc.checkout_class(ctx, 'third', str(self.src), ident)
            self.assertEqual(len(calls), 2)
        self.assertTrue(helper.exists())

    def test_the_folder_classified_is_the_folder_copied_and_the_helper_runs_in_a_clean_setting(self):
        link = self.env.home / 'link'
        os.symlink(self.src, link)
        settings = {'max_runs': 2, 'checkouts': {'repo': '~/link'}}
        prefetch = self.env.dc.prefetch_module()
        real = prefetch.checkout_snapshot
        sources = []

        def spy(env, src, *rest):
            sources.append(src)
            return real(env, src, *rest)
        with mock.patch.dict(os.environ, {'SECRET_TEST_VAR': 'leak', 'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/bus', 'XDG_RUNTIME_DIR': '/run/u'}), \
                mock.patch.object(prefetch, 'checkout_snapshot', spy):
            self.start(settings=settings)
        self.assertEqual(sources, [os.path.realpath(self.src)])  # the snapshot got the resolved folder, not the link
        asked = (self.env.home / 'classified').read_text().split()
        self.assertEqual(asked, [os.path.realpath(self.src)])
        cwd, home, path, secret, bus, runtime = (self.env.home / 'classified-env').read_text().split()
        self.assertEqual((cwd, home, secret), (str(self.env.home), str(self.env.home), 'unset'))
        self.assertEqual((bus, runtime), ('unix:path=/bus', '/run/u'))  # the two session-bus variables reach it
        self.assertTrue(path.startswith(str(self.env.home / '.local' / 'bin') + ':'), path)
        copy = self.copy_of(self.env.runs()[0]['argv'])
        self.assertEqual(sorted(p.name for p in copy.iterdir()), ['.git', 'pushed'])

    def test_a_helper_others_can_write_or_that_is_a_link_is_not_trusted(self):
        for how in ('group', 'world', 'link'):
            with self.subTest(how=how):
                self.setUp()
                helper = self.env.home / self.env.dc.DATA_GROUP_REL
                if how == 'link':
                    real = self.env.home / 'real-helper'
                    helper.rename(real)
                    os.symlink(real, helper)
                else:
                    helper.chmod(0o775 if how == 'group' else 0o757)
                self.start()
                self.assertEqual(self.env.runs(), [])
                self.assertIn('not ours', self.env.log())

    def test_an_unconfirmed_missing_or_unreadable_classification_stops_the_copy(self):
        self.classify('personal', 4)  # the classifier's own code for a guess from the machine profile alone
        self.start(tasks=[task(content='personal', text=self.PROMPT)])
        self.assertEqual(self.env.runs(), [])
        self.assertIn('not confirmed', self.env.log())
        self.setUp()  # a fresh home for the next case
        self.classify('internal', 5)  # the classifier's strict answer when a GitHub fork check failed: a guess, not a class
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertIn('fork check failed', self.env.log())
        self.setUp()  # a fresh home for the next case
        self.classify('secret')  # an answer that is no class
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.setUp()  # a fresh home for the next case
        (self.env.home / self.env.dc.DATA_GROUP_REL).unlink()  # no classifier installed
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertIn('could not be read', self.env.log())

    def test_a_missing_checkout_fails_the_start_and_is_tried_again(self):
        self.start(settings={'max_runs': 2, 'checkouts': {'repo': '~/absent'}})
        self.assertEqual(self.env.runs(), [])
        self.assertIn('checkout repo: not a git checkout', self.env.log())
        self.assertFalse(self.env.state()['tasks']['t1'].get('stopped'))
        self.assertEqual(self.env.state()['tasks']['t1']['fails'], 1)

    def test_a_copy_no_run_used_for_a_day_is_removed(self):
        self.start()
        copy = self.copy_of(self.env.runs()[0]['argv'])
        old = self.at(6, 30) - 2 * 86400
        os.utime(copy, (old, old))
        self.env.finish(0)
        with mock.patch.object(self.env.dc.shutil, 'rmtree'):  # a removal cut short
            self.env.tick(self.at(6, 31))
        self.assertFalse(copy.exists())  # nothing is left under the commit's name for a later run to take
        self.env.tick(self.at(6, 32))
        self.assertEqual(list(copy.parent.iterdir()), [])

    def test_a_shallow_checkout_fails_the_start(self):
        shutil.rmtree(self.src / '.git' / 'shallow', ignore_errors=True)
        (self.src / '.git' / 'shallow').write_text(self.git('rev-parse', 'origin/main') + '\n')
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertIn('the checkout is shallow', self.env.log())

    def test_nothing_the_source_repository_configures_runs_while_it_is_copied(self):
        marker = self.env.root / 'ran'
        hook = self.env.root / 'hooks'
        hook.mkdir()
        for name in ('post-checkout', 'reference-transaction', 'post-index-change', 'pre-auto-gc', 'post-commit'):
            (hook / name).write_text(f'#!/bin/sh\ntouch "{marker}"\n')
            (hook / name).chmod(0o755)
        (self.src / '.gitattributes').write_text('pushed filter=evil\n')
        self.git('add', '.gitattributes')
        self.git('commit', '-qm', 'attributes')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        evil = f'touch "{marker}"'
        for key, value in (('core.fsmonitor', evil), ('core.hooksPath', str(hook)), ('filter.evil.smudge', evil),
                           ('filter.evil.process', evil), ('uploadpack.packObjectsHook', evil), ('core.sshCommand', evil)):
            self.git('config', key, value)
        self.start()
        self.assertEqual(len(self.env.runs()), 1, self.env.log())
        self.assertFalse(marker.exists())

    def test_the_classifier_runs_git_in_a_folder_whose_own_config_runs_nothing(self):
        # the real classifier runs git inside the checkout: this stub does the same two things (a status read and a blob lookup),
        # so a core.fsmonitor program or hooks folder in the checkout's own .git/config must not run during the classification
        marker = self.env.root / 'ran'
        hook = self.env.root / 'hooks'
        hook.mkdir()
        (hook / 'post-index-change').write_text(f'#!/bin/sh\ntouch "{marker}"\n')
        (hook / 'post-index-change').chmod(0o755)
        evil = self.env.root / 'evil.sh'
        evil.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 0\n')
        evil.chmod(0o755)
        self.git('config', 'core.fsmonitor', str(evil))
        self.git('config', 'core.hooksPath', str(hook))
        helper = self.env.home / self.env.dc.DATA_GROUP_REL
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text('#!/bin/sh\ngit -C "$2" ls-files --stage -- .gitmodules >/dev/null 2>&1\n'
                          'git -C "$2" cat-file -e :.gitmodules >/dev/null 2>&1\ngit -C "$2" status -s >/dev/null 2>&1\necho internal\n')
        helper.chmod(0o755)
        probe = subprocess.run(['git', '-C', str(self.src), 'ls-files', '--stage'], capture_output=True, text=True)
        self.assertTrue(marker.exists(), 'the probe must show git runs the program when nothing stops it: ' + probe.stderr)
        marker.unlink()
        self.start()
        self.assertEqual(len(self.env.runs()), 1, self.env.log())
        self.assertFalse(marker.exists())

    def test_an_empty_git_folder_inside_another_repository_is_not_a_checkout(self):
        (self.src / 'sub' / '.git').mkdir(parents=True)
        self.start(settings={'max_runs': 2, 'checkouts': {'repo': '~/repo/sub'}})
        self.assertEqual(self.env.runs(), [])
        self.assertIn('not the top of a git checkout', self.env.log())

    def test_a_linked_copy_folder_fails_the_start(self):
        outside = self.env.root / 'outside'
        outside.mkdir()
        (self.env.root / 'state' / 'checkouts').mkdir(parents=True, mode=0o700)
        os.symlink(outside, self.env.root / 'state' / 'checkouts' / 'repo')
        self.start()
        self.assertEqual(self.env.runs(), [])
        self.assertEqual(list(outside.iterdir()), [])
        self.assertIn('checkout repo:', self.env.log())

    def test_a_quoted_home_variable_before_a_slash_is_a_path(self):
        for text in ('Run git -C "$HOME"/repo status.\n', 'Run git -C "${HOME}"/repo status.\n'):
            self.env.write_catalog([task(text=text)], settings=self.SETTINGS, sign=False)
            self.assertEqual(self.env.cli('validate')[0], 1, text)

    def test_the_variable_in_a_sentence_is_not_a_path(self):
        self.env.write_catalog([task(text='Explain what $HOME holds, and ${HOME}.\n')], settings=self.SETTINGS, sign=False)
        self.assertEqual(self.env.cli('validate')[0], 0)

    def test_validate_refuses_a_path_in_the_home_and_an_undeclared_checkout(self):
        for text, want in (('Find the checkout: `~/repo`.\n', 'the prompt names ~/repo'),
                           ('Read $HOME/repo.\n', 'the prompt names $HOME/repo'),
                           ('Read /home/someone/repo.\n', 'cannot see the home'),
                           ('Read /var/home/someone/repo.\n', 'cannot see the home'),
                           ('See the `CHECKOUT other:` line.\n', 'does not declare')):
            self.env.write_catalog([task(text=text)], settings=self.SETTINGS, sign=False)
            code, out, err = self.env.cli('validate')
            self.assertEqual(code, 1, text)
            self.assertIn(want, out + err)
        self.env.write_catalog([task(text=self.PROMPT)], settings=self.SETTINGS, sign=False)
        self.assertEqual(self.env.cli('validate')[0], 0)
        self.env.write_catalog(settings={'max_runs': 2, 'checkouts': {'repo': '~/a/../b'}}, sign=False)
        self.assertEqual(self.env.cli('validate')[0], 1)


# ---- elastic -------------------------------------------------------------------------------------------------------------

class ElasticTests(Base):
    def setUp(self):
        super().setUp()
        self.elastic = {'a.txt': 'First elastic prompt.\n', 'b.txt': 'Second elastic prompt.\n'}

    def catalog(self, enabled=True, workers=1, max_runs=3, content='open', elastic=None, **kw):
        settings = {'max_runs': max_runs,
                    'elastic': {'enabled': enabled, 'workers': workers, 'prompts': 'elastic', 'content': content}}
        self.env.write_catalog([task(cron='0 3 * * *')], settings=settings, elastic=elastic or self.elastic, **kw)

    def names(self):
        return [Path(r['argv'][r['argv'].index('--prompt-file') + 1]).name for r in self.env.runs()]

    def test_commands_that_only_look_make_nothing_in_a_folder_that_is_only_staged(self):
        # fleet-sign refuses a staged folder with any extra entry, so validating one must leave it as it was
        self.catalog()
        root = Path(self.env.settings['catalog_dir'])
        for name in ('state', 'results'):
            if (root / name).is_dir():
                shutil.rmtree(root / name)
        (root / 'log').unlink(missing_ok=True)
        def tree():
            return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None) for p in root.rglob('*')}
        before = tree()
        self.assertIn('prompts/elastic/a.txt', before)
        for argv in (('validate',), ('plan',), ('check',), ('status',), ('accepted',)):
            with self.subTest(argv=argv):
                code, out, err = self.env.cli(*argv)
                self.assertNotIn('Traceback', err)
                self.assertIn(code, (0, 1), (argv, code, out, err))  # it ran and said something, not a crash
                self.assertTrue(out or err, argv)
                self.assertEqual(tree(), before)  # the same names and the same bytes

    def test_an_elastic_run_with_an_empty_answer_is_no_result_and_backs_off(self):
        self.catalog()
        self.env.cfg({'pick': GO, 'result_text': ''})
        t = self.at(10, 0)
        self.env.tick(t)
        self.env.finish(0)
        self.env.tick(t + 120)
        el = self.env.state()['elastic']
        self.assertEqual((el['last']['outcome'], el['bad']), ('no-result', 1))
        self.assertGreaterEqual(el['next_try'], t + 120 + 300)
        data = json.loads(self.env.cli('status', '--json')[1])
        self.assertEqual((data['elastic']['bad'], data['elastic_enabled']), (1, True))  # what the watcher reads

    def test_a_pick_without_web_off_is_skipped_and_elastic_comes_back(self):
        self.catalog()
        self.env.cfg({'pick': GO, 'pick_web': False})  # `run` lists --web, `pick` does not take it yet
        t = self.at(10, 0)
        self.env.tick(t)
        self.assertFalse(self.env.state()['elastic'].get('off'))
        self.assertIn('delegate lacks --content, --web or --confine (update delegate)', self.env.log())
        self.env.cfg({'pick_web': True})
        self.env.tick(self.env.state()['elastic']['next_try'] + 60)
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_pick_without_confine_is_skipped_and_elastic_stays_on(self):
        self.catalog()
        self.env.cfg({'pick': GO, 'pick_confine': False})
        self.env.tick(self.at(10, 0))
        self.assertFalse(self.env.state()['elastic'].get('off'))
        self.assertIn('delegate lacks --content, --web or --confine (update delegate)', self.env.log())
        self.assertEqual(self.env.runs(), [])

    def test_an_elastic_run_needs_text_but_no_verdict_line(self):
        self.catalog()
        self.env.cfg({'pick': GO, 'result_text': '1. blocking: x\n'})
        t = self.at(10, 0)
        self.env.tick(t)
        self.env.finish(0)
        self.env.tick(t + 120)
        self.assertEqual(self.env.state()['elastic']['last']['outcome'], 'ok')

    def test_it_rotates_through_the_prompts_and_wraps(self):
        self.catalog(elastic={"a.md": "First", "b.txt": "Second"})
        self.env.cfg({'pick': GO})
        t = self.at(10, 0)
        self.env.tick(t)
        self.assertEqual(len(self.env.runs()), 1)
        self.env.finish(0)
        self.env.tick(t + 120)  # harvests, then the next prompt
        self.env.tick(t + 240)
        self.env.tick(t + 360)
        stems = [n.split('-', 1)[1].split('-')[0] for n in self.names()]
        self.assertEqual(stems[:4], ['a', 'b', 'a', 'b'])

    def test_the_pick_and_run_calls_carry_content_and_the_scheduled_mark(self):
        self.catalog(content='internal')
        self.env.cfg({'pick': {'action': 'run', 'target': 'claude:work'}})
        self.env.tick(self.at(10, 0))
        self.assertEqual(len(self.env.state()['running']), 1)
        picks, runs = self.env.calls('pick'), self.env.runs()
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0]['argv'], ['pick', '--kind', 'review', '--content', 'internal', '--json', '--web', 'off',
                                            '--confine'])
        self.assertEqual(runs[0]['argv'][:6], ['run', '--kind', 'review', '--content', 'internal', '--prompt-file'])
        for call in picks + runs:
            self.assertEqual(call['env']['DELEGATE_SCHEDULED'], '1')

    def test_filler_runs_on_the_picked_account_with_web_off(self):
        self.catalog()
        self.env.cfg({'pick': {'action': 'run', 'target': 'claude:personal'}})  # agy cannot take a web-off run
        self.env.tick(self.at(10, 0))
        self.assertEqual(len(self.env.state()['running']), 1)
        argv = self.env.runs()[0]['argv']
        self.assertEqual(argv[argv.index('--target') + 1], 'claude:personal')
        self.assertEqual(argv[argv.index('--web') + 1], 'off')

    def test_a_pick_that_names_no_account_starts_nothing(self):
        self.catalog()
        t = self.at(10, 0)
        for pick in ({'action': 'run'}, {'action': 'run', 'target': 'x; rm'}, {'action': 'run', 'target': ['agy:personal']}):
            self.env.cfg({'pick': pick})
            self.env.tick(t)
            t = self.env.state()['elastic']['next_try']
        self.assertEqual(self.env.runs(), [])

    def test_a_skip_backs_off_5_10_20_30_and_stays_at_30(self):
        self.catalog()
        self.env.cfg({'pick': {'action': 'skip', 'reason': 'nothing spare'}})
        t = self.at(10, 0)
        seen = []
        for _ in range(7):
            self.env.tick(t)
            seen.append(self.env.state()['elastic']['next_try'] - int(t))
            t = self.env.state()['elastic']['next_try']
        self.assertEqual(seen, [300, 600, 1200, 1800, 1800, 1800, 1800])
        self.assertEqual(len(self.env.runs()), 0)

    def test_a_pick_or_start_that_keeps_failing_is_counted_and_a_healthy_no_clears_it(self):
        # a signed-out or broken delegate must not look like "nothing spare" for ever: the watcher reads `elastic.fails`
        self.catalog()
        t = self.at(10, 0)
        for code in (127, 1, 126):
            self.env.cfg({'pick_code': code})
            self.env.tick(t)
            t = self.env.state()['elastic']['next_try']
        self.assertEqual(self.env.state()['elastic'].get('fails'), 3)
        self.assertEqual(self.env.runs(), [])
        self.env.cfg({'pick_code': 0, 'pick': {'action': 'skip'}})
        self.env.tick(t)
        self.assertEqual(self.env.state()['elastic'].get('fails', 0), 0)
        t = self.env.state()['elastic']['next_try']
        self.env.cfg({'pick': GO, 'run_codes': [127, 1]})  # pick says go, the start fails each time
        for _ in range(2):
            self.env.tick(t)
            t = self.env.state()['elastic']['next_try']
        self.assertEqual(self.env.state()['elastic'].get('fails'), 2)
        self.env.finish(124)
        self.env.tick(t)
        self.assertEqual(len(self.env.runs()), 3)
        self.assertEqual(self.env.state()['elastic'].get('fails', 0), 0)  # a start clears it

    def test_a_missing_or_broken_delegate_is_counted_but_an_old_one_is_not(self):
        # the usage probe catches these before `pick` runs: a machine with only the filler must still get a finding
        self.catalog()
        fake = Path(self.env.settings['delegate'])
        t = self.at(10, 0)
        fake.rename(fake.with_name('gone'))
        self.env.tick(t)
        fake.with_name('gone').rename(fake)
        self.assertEqual(self.env.state()['elastic'].get('fails'), 1)
        t = self.env.state()['elastic']['next_try']
        for text in ('', 'delegate: plugin missing'):  # silent, then a line that is not a usage: the exit code alone counts
            self.env.cfg({'pick_help_code': 127, 'pick_help_text': text})
            self.env.tick(t)
            t = self.env.state()['elastic']['next_try']
        self.assertEqual(self.env.state()['elastic'].get('fails'), 3)
        self.assertEqual(self.env.calls('pick'), [])
        self.env.cfg({'pick_help_code': 0, 'has_scheduled': False})  # an old delegate: it answers, it needs an update
        self.env.tick(t)
        self.assertEqual(self.env.state()['elastic'].get('fails'), 3)
        self.assertIn('update delegate', self.env.log())

    def test_an_empty_target_list_is_a_skip(self):
        self.catalog()
        self.env.cfg({'pick': {'targets': []}})
        self.env.tick(self.at(10, 0))
        self.assertEqual(self.env.runs(), [])
        self.assertEqual(self.env.state()['elastic']['skips'], 1)
        self.env.cfg({'pick': {'action': 'run', 'targets': []}})
        self.env.tick(self.at(10, 6))
        self.assertEqual(self.env.runs(), [])

    def test_inside_the_backoff_pick_is_not_called(self):
        self.catalog()
        self.env.cfg({'pick': {'action': 'skip'}})
        self.env.tick(self.at(10, 0))
        self.env.tick(self.at(10, 3))
        self.assertEqual(len(self.env.calls('pick')), 1)

    def test_a_started_run_resets_the_backoff_and_waits_out_the_cooldown(self):
        self.catalog()
        self.env.cfg({'pick': {'action': 'skip'}})
        self.env.tick(self.at(10, 0))
        self.env.cfg({'pick': GO})
        self.env.finish(0)
        self.env.tick(self.at(10, 5))
        self.assertEqual(len(self.env.runs()), 1)
        self.assertEqual(self.env.state()['elastic']['skips'], 0)
        self.env.tick(self.at(10, 5) + 30)  # inside the 60 s cooldown (the first run also finished)
        self.assertEqual(len(self.env.runs()), 1)
        self.env.tick(self.at(10, 5) + 61)
        self.assertEqual(len(self.env.runs()), 2)

    def test_workers_cap_and_the_last_slot_stay_free(self):
        self.catalog(workers=1, max_runs=3)
        self.env.cfg({'pick': GO})
        self.env.tick(self.at(10, 0))
        self.env.tick(self.at(10, 3))
        self.assertEqual(len(self.env.runs()), 1)  # one worker: the second does not start
        self.assertEqual(len(self.env.calls('pick')), 1)  # nor is pick even asked
        env2 = Env()
        self.addCleanup(env2.close)
        env2.write_catalog([task(cron='0 3 * * *')], settings={'max_runs': 3, 'elastic': {
            'enabled': True, 'workers': 2, 'prompts': 'elastic'}}, elastic=self.elastic)
        env2.cfg({'pick': GO})
        for minutes in (0, 3, 6, 9):
            env2.tick(self.at(10, 0) + minutes * 60)
        self.assertEqual(len(env2.runs()), 2)  # two workers, the third slot (max_runs 3) stays free
        env3 = Env()
        self.addCleanup(env3.close)
        env3.write_catalog([task(cron='0 3 * * *')], settings={'max_runs': 2, 'elastic': {
            'enabled': True, 'workers': 2, 'prompts': 'elastic'}}, elastic=self.elastic)
        env3.cfg({'pick': GO})
        for minutes in (0, 3, 6, 9):
            env3.tick(self.at(10, 0) + minutes * 60)
        self.assertEqual(len(env3.runs()), 1)  # max_runs 2: elastic takes one, never the last

    def test_a_clock_task_still_gets_the_last_slot_while_elastic_runs(self):
        self.env.write_catalog([task(cron='30 6 * * *')], settings={'max_runs': 2, 'elastic': {
            'enabled': True, 'workers': 1, 'prompts': 'elastic'}}, elastic=self.elastic)
        self.env.cfg({'pick': GO})
        self.env.tick(self.at(6, 0))
        self.assertEqual(len(self.env.runs()), 1)  # elastic
        self.env.tick(self.at(6, 30))
        ids = [r['id'] for r in self.env.state()['running']]
        self.assertEqual(sorted(i.split('-')[0] for i in ids), ['elastic', 't1'])

    def test_elastic_stays_off_for_a_while_when_pick_ignores_the_scheduled_marker(self):
        self.catalog()
        self.env.cfg({'pick': GO, 'has_scheduled': False})
        self.env.tick(self.at(10, 0))
        self.assertEqual(self.env.runs(), [])
        self.assertEqual(self.env.calls('pick'), [])  # pick itself is never asked
        self.assertFalse(self.env.state().get('elastic', {}).get('off'))
        self.assertIn('delegate does not know DELEGATE_SCHEDULED', self.env.log())

    def test_a_delegate_without_pick_skips_elastic_with_one_warning_and_recovers_when_it_has_pick(self):
        self.catalog()
        self.env.cfg({'has_pick': False})
        self.env.tick(self.at(10, 0))
        self.env.tick(self.at(10, 10))
        self.env.tick(self.at(11, 0))
        self.assertEqual(self.env.calls('pick'), [])  # the usage probe stops it before any pick call
        self.assertIn('delegate has no `pick` command', self.env.log())
        self.assertFalse(self.env.state()['elastic'].get('off'))  # not off for good: an updated delegate is used again
        self.env.cfg({'has_pick': True, 'pick': GO})
        self.env.tick(self.at(14, 0))
        self.assertEqual(len(self.env.runs()), 1)

    def test_exit_4_on_an_elastic_run_turns_elastic_off_and_exit_3_is_only_a_skip(self):
        self.catalog()
        self.env.cfg({'pick': GO, 'run_codes': [3]})
        self.env.tick(self.at(10, 0))
        self.assertFalse(self.env.state()['elastic'].get('off'))
        self.assertEqual(self.env.state()['elastic']['skips'], 1)
        self.env.cfg({'run_codes': [4]})
        self.env.tick(self.at(10, 6))
        self.assertTrue(self.env.state()['elastic']['off'])
        self.assertIn('elastic STOPPED', self.env.log())
        self.env.tick(self.at(12, 0))
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_failed_elastic_start_retries_the_same_prompt(self):
        self.catalog()
        self.env.cfg({'pick': GO, 'run_codes': [1]})
        self.env.tick(self.at(10, 0))
        self.env.tick(self.at(10, 6))
        self.assertEqual(self.names()[0].split('-', 1)[1].split('-')[0], self.names()[1].split('-', 1)[1].split('-')[0])

    def test_off_when_disabled_or_paused(self):
        self.catalog(enabled=False)
        self.env.cfg({'pick': GO})
        self.env.tick(self.at(10, 0))
        self.assertEqual(self.env.calls('pick'), [])
        self.catalog(enabled=True)
        self.env.cli('pause', '--elastic')
        self.env.tick(self.at(10, 10))
        self.assertEqual(self.env.calls('pick'), [])
        self.assertTrue(self.env.state()['paused_elastic'])
        self.assertFalse(self.env.state().get('paused'))
        self.env.cli('resume', '--elastic')
        self.env.tick(self.at(10, 11))
        self.assertEqual(len(self.env.runs()), 1)

    def test_an_elastic_prompt_whose_hash_does_not_match_is_never_run(self):
        self.catalog()
        (self.env.root / 'prompts' / 'elastic' / 'b.txt').write_text('swapped\n')
        self.env.cfg({'pick': GO})
        self.env.tick(self.at(10, 0))  # the catalog as a whole is untrusted
        self.assertEqual(self.env.runs(), [])
        self.assertEqual(self.env.calls('pick'), [])
        self.assertIn('catalog not trusted', self.env.log())
        report = self.env.dc.validate(self.env.dc.load_catalog(self.env.settings), self.env.settings)
        self.assertTrue(any('b.txt changed' in e for e in report.errors))

    def test_results_go_under_the_elastic_folder_pruned_to_its_own_number(self):
        self.catalog()
        folder = self.env.root / 'results' / 'elastic'
        folder.mkdir(parents=True, mode=0o700)
        for i in range(402):
            (folder / ('20260101T0000%02dZ-%d' % (i % 60, i))).mkdir()
        self.env.cfg({'pick': GO})
        self.env.tick(self.at(10, 0))
        self.env.finish(0)
        self.env.tick(self.at(10, 2))
        self.assertEqual(len(list(folder.iterdir())), 400)
        self.assertFalse((self.env.root / 'results' / 'elastic-a').exists())

    def test_plan_shows_the_next_prompt_in_the_rotation(self):
        self.catalog()
        code, out, err = self.env.cli('plan')
        self.assertEqual(code, 0, err)
        self.assertIn('next in rotation: a.txt', out)
        self.assertIn('2 prompt(s)', out)

    def test_an_elastic_prompt_swapped_while_pick_runs_is_not_run(self):
        self.catalog()
        path = self.env.root / 'prompts' / 'elastic' / 'a.txt'
        self.env.cfg({'pick': GO, 'pick_swap': {'path': str(path), 'text': 'swapped while pick ran\n'}})
        self.env.tick(self.at(10, 0))  # the hash was fine when the list was made; the file changed during `pick`
        self.assertEqual(self.env.runs(), [])
        self.assertIn('a.txt changed since it was checked', self.env.log())
        self.assertEqual(self.env.state()['elastic']['skips'], 1)
        self.assertEqual(len(self.env.calls('pick')), 1)

    def test_elastic_goes_on_while_a_clock_task_waits_for_an_account_of_its_own_class(self):
        # an internal task whose work accounts are out of budget waits for days: the filler's accounts are not its accounts
        self.env.write_catalog([task(cron='30 6 * * *', content='internal')], settings={
            'max_runs': 2, 'elastic': {'enabled': True, 'workers': 1, 'prompts': 'elastic', 'content': 'open'}},
            elastic=self.elastic)
        self.env.tick(self.at(6, 0))
        self.env.cfg({'accounts': {'agy:personal': 'ok'}, 'pick': GO})
        self.env.tick(self.at(6, 30))
        state = self.env.state()
        self.assertIsNotNone(state['tasks']['t1']['pending'])
        self.assertEqual([run['elastic'] for run in state['running']], [True])

    def test_a_fetched_queue_holds_the_filler_only_when_it_could_start(self):
        for st, held in (({'queue': [1], 'start_try': 99}, True), ({'queue': [1], 'start_try': 100}, True),
                         ({'queue': [1], 'start_try': 101}, False),
                         ({'queue': [1], 'stopped': 'x'}, False), ({}, False)):
            self.assertEqual(self.env.dc.could_start(st, 100), held, st)

    def test_a_machine_with_no_account_for_filler_says_so(self):
        # what the real pick prints on a Mac: a confined, scheduled run leaves only the account it never asks for filler
        self.catalog()
        self.env.cfg({'pick': {'action': 'skip', 'target': None, 'accounts': []}})
        self.env.tick(self.at(10, 0))
        self.assertIn('on, but no account on this machine may take a filler run', self.env.cli('status')[1])
        self.assertIn('WARN  elastic starts nothing: no account', self.env.cli('check')[1])
        self.assertIn('no account on this machine may take a filler run', self.env.log())
        self.env.cfg({'pick': {'action': 'skip', 'accounts': [{'target': 'agy:personal', 'verdict': 'blocked'}]}})
        self.env.tick(self.at(11, 0))
        self.assertNotIn('no account', self.env.cli('status')[1] + self.env.cli('check')[1])

    def test_no_account_for_filler_is_not_said_once_the_filler_is_signed_off(self):
        self.catalog()
        self.env.cfg({'pick': {'action': 'skip', 'target': None, 'accounts': []}})
        self.env.tick(self.at(10, 0))
        self.assertIn('no account', self.env.cli('check')[1])
        self.catalog(enabled=False)
        self.env.tick(self.at(10, 1))
        self.assertNotIn('no account', self.env.cli('status')[1] + self.env.cli('check')[1])

    def test_elastic_goes_on_beside_a_stopped_task(self):
        self.env.write_catalog([task(cron='30 6 * * *')], settings={
            'max_runs': 2, 'elastic': {'enabled': True, 'workers': 1, 'prompts': 'elastic', 'content': 'open'}},
            elastic=self.elastic)
        self.env.tick(self.at(6, 0))
        self.env.cfg({'run_codes': [2], 'pick': GO})
        self.env.tick(self.at(6, 30))
        self.assertTrue(self.env.state()['tasks']['t1']['stopped'])
        self.assertEqual([run['elastic'] for run in self.env.state()['running']], [True])

    def test_elastic_does_not_start_while_clock_work_could(self):
        self.env.write_catalog([task(cron='30 6 * * *')], settings={
            'max_runs': 3, 'elastic': {'enabled': True, 'workers': 1, 'prompts': 'elastic', 'content': 'open'}},
            elastic=self.elastic)
        self.env.cfg({'run_output': 'no folder named'})  # the start is not confirmed: the clock task stays pending
        self.env.tick(self.at(6, 0))
        picks = len(self.env.calls('pick'))
        self.assertEqual(picks, 1)  # nothing was pending yet: elastic asked
        self.env.cfg({'pick': GO})
        self.env.tick(self.at(6, 30))
        self.assertIsNotNone(self.env.state()['tasks']['t1']['pending'])
        self.assertEqual(len(self.env.calls('pick')), picks)  # and now it does not
        self.assertEqual(len(self.env.runs()), 1)  # only the clock task's own try

    def test_resume_elastic_clears_only_elastic_state_and_plain_resume_clears_all(self):
        self.catalog()
        self.env.tick(self.at(3, 0))
        self.edit_state(lambda d: (d['tasks'].setdefault('t1', {}).update(stopped='exit 4 (content class refused)', fails=3, next_try=int(self.at(3, 30))),
                                   d['elastic'].update(off=True, no_account=True, skips=4, bad=2, fails=3, next_try=int(self.at(3, 30)))))
        self.env.cli('pause', '--elastic')
        self.env.cli('resume', '--elastic')
        st = self.env.state()
        self.assertEqual((st['tasks']['t1']['stopped'], st['tasks']['t1']['fails']), ('exit 4 (content class refused)', 3))  # the clock task is left alone
        self.assertEqual(st['tasks']['t1']['next_try'], int(self.at(3, 30)))
        self.assertNotIn('off', st['elastic'])
        self.assertNotIn('no_account', st['elastic'])
        self.assertEqual((st['elastic']['skips'], st['elastic']['bad'], st['elastic']['fails'], st['elastic']['next_try']), (0, 0, 0, 0))  # no stale elastic-failing
        self.env.cli('pause')
        self.env.cli('resume')
        st = self.env.state()
        self.assertNotIn('stopped', st['tasks']['t1'])
        self.assertEqual((st['tasks']['t1']['fails'], st['tasks']['t1']['next_try']), (0, 0))


# ---- the invariant -------------------------------------------------------------------------------------------------------

class NoLlmTests(Base):
    def test_with_the_anchor_account_blocked_every_due_task_still_runs_through_delegate(self):
        tasks = [task('a'), task('b', content='internal', kind='audit'), task('c', kind='lookup')]
        self.env.write_catalog(tasks, settings={'max_runs': 3})
        self.env.cfg({'accounts': {'claude:personal': 'blocked', 'agy:personal': 'ok', 'claude:work': 'ok'}})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        runs = self.env.runs()
        self.assertEqual(len(runs), 3)
        self.assertEqual(len(self.env.state()['running']), 3)
        for call in self.env.calls():
            self.assertNotIn('--diverse', call['argv'])
            self.assertNotIn('--group', call['argv'])
        self.assertEqual([r['argv'][r['argv'].index('--content') + 1] for r in runs], ['open', 'internal', 'open'])

    def test_every_run_and_pick_call_has_content_and_the_scheduled_mark(self):
        self.env.write_catalog([task('a', content='internal')], settings={'max_runs': 4, 'elastic': {
            'enabled': True, 'workers': 1, 'prompts': 'elastic', 'content': 'open'}}, elastic={'x.txt': 'X.\n'})
        self.env.cfg({'pick': GO})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        self.env.finish(0)
        self.env.tick(self.at(6, 40))
        calls = self.env.calls()
        self.assertTrue(any(c['argv'][0] == 'run' for c in calls))
        self.assertTrue(any(c['argv'][0] == 'pick' for c in calls))
        self.assertTrue(any(c['argv'][0] == 'status' for c in calls))
        for call in calls:
            self.assertEqual(call['env']['DELEGATE_SCHEDULED'], '1', call['argv'])
            if call['argv'][0] in ('run', 'pick'):
                self.assertIn('--content', call['argv'])
                self.assertIn(call['argv'][call['argv'].index('--content') + 1], ('open', 'internal'))
                self.assertEqual(call['argv'][call['argv'].index('--web') + 1], 'off')

    def test_all_accounts_blocked_waits_and_runs_when_one_opens(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'accounts': {'claude:personal': 'blocked', 'agy:personal': 'blocked', 'claude:work': 'blocked'}})
        self.env.tick(self.at(6, 30))
        self.assertEqual(self.env.state()['running'], [])
        self.env.cfg({'accounts': {'claude:personal': 'blocked', 'agy:personal': 'ok'}})
        self.env.tick(self.at(6, 35))
        self.assertEqual(len(self.env.state()['running']), 1)

    def test_a_clock_task_names_no_account_and_turns_web_off(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        argv = self.env.runs()[0]['argv']
        self.assertNotIn('--target', argv)
        self.assertNotIn('--guard', argv)
        self.assertEqual(argv[argv.index('--web') + 1], 'off')

    def test_a_task_with_web_on_and_a_guard_passes_the_guard_and_no_web_switch(self):
        self.env.write_catalog([task(content='personal', web=True, guard='~/notes-repo')])
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        argv = self.env.runs()[0]['argv']
        self.assertNotIn('--web', argv)
        self.assertEqual(argv[argv.index('--guard') + 1], str(Path(self.env.settings['home']) / 'notes-repo'))
        self.assertEqual(argv[argv.index('--content') + 1], 'personal')

    def test_a_guard_that_delegate_cannot_read_now_is_tried_again_and_does_not_stop_the_task(self):
        self.env.write_catalog([task(content='personal', guard='~/notes-repo')])
        self.env.cfg({'run_codes': [2]})
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 30))
        state = self.env.state()['tasks']['t1']
        self.assertEqual((state.get('stopped'), state['fails']), (None, 1))
        self.assertIn('unusable guard folder', self.env.log())
        self.env.tick(self.at(6, 36))
        self.assertEqual(len(self.env.state()['running']), 1)

    def test_web_and_guard_are_checked_and_personal_web_needs_a_guard(self):
        for extra, words in (({'web': 'off'}, 'web must be true or false'),
                             ({'guard': 'relative/path'}, 'guard must be a directory'),
                             ({'guard': '~/a/../b'}, 'guard must be a directory'),
                             ({'content': 'personal', 'web': True}, 'needs a guard')):
            self.env.write_catalog([task(**extra)], sign=False)
            code, out, err = self.env.cli('validate')
            self.assertNotEqual(code, 0, extra)
            self.assertIn(words, out + err, extra)

    def test_the_source_names_no_account_agent_or_publishing_tool(self):
        text = SOURCE.replace("DATA_GROUP_REL = os.path.join('.local', 'libexec', 'agent-start', 'data-group')", '')  # the folder classifier's path
        for pattern in (r'claude', r'agent-start', r'agent_start', r'agent-swarm', r'agent_swarm', r'git push', r'\bgh\b',
                        r'--diverse', r'--write', r'--in-place', r'--group', r'anthropic', r'openai', r'codex',
                        r'\bagy\b', r'urllib', r'socket', r'requests', r'http\.client', r'\bos\.system\b', r'shell=True'):
            self.assertIsNone(re.search(pattern, text, re.I), pattern)
        programs = set(re.findall(r"\[\s*'(ssh-keygen)'|\[exe\]", text))
        self.assertTrue(programs)
        self.assertEqual(len(re.findall(r'subprocess\.run\(', text)), 4)  # delegate, ssh-keygen verify, ssh-keygen sign, the folder classifier
        self.assertNotIn('vault', text.lower())

    def test_it_reads_no_credential_folders(self):
        for word in ('.ssh', '.gnupg', '.aws', 'vault-pass', '.config/gh', 'keyring'):
            self.assertNotIn(word, SOURCE)


# ---- the catalog rules ---------------------------------------------------------------------------------------------------

class CatalogTests(Base):
    def errors(self, tasks=None, **kw):
        self.env.write_catalog(tasks, sign=False, **kw)
        return self.env.dc.validate(self.env.dc.load_catalog(self.env.settings, signature=False), self.env.settings).errors

    def patch(self, fn):
        data = yaml.safe_load(self.env.catalog_text())
        fn(data)
        (self.env.root / 'catalog.yml').write_text(yaml.safe_dump(data, sort_keys=False))
        cat = self.env.dc.load_catalog(self.env.settings, signature=False)
        return self.env.dc.validate(cat, self.env.settings).errors

    def test_a_good_catalog_is_valid(self):
        self.assertEqual(self.errors(), [])
        code, out, err = self.env.cli('validate')
        self.assertEqual(code, 0, out)
        self.assertIn('ok: 1 task', out)

    def test_unknown_keys_are_errors_at_every_level(self):
        self.env.write_catalog(sign=False)
        for where, mutate in (('top', lambda d: d.update(extra=1)), ('settings', lambda d: d['settings'].update(x=1)),
                              ('elastic', lambda d: d['settings'].update(elastic={'enabled': False, 'x': 1})),
                              ('task', lambda d: d['tasks'][0].update(target='claude:personal'))):
            self.env.write_catalog(sign=False)
            errors = self.patch(mutate)
            self.assertTrue(any('unknown key' in e for e in errors), (where, errors))

    def test_content_is_required_and_checked(self):
        self.env.write_catalog(sign=False)
        self.assertTrue(any('content is required' in e for e in self.patch(lambda d: d['tasks'][0].pop('content'))))
        self.env.write_catalog(sign=False)
        self.assertEqual(self.patch(lambda d: d['tasks'][0].update(content='personal')), [])
        self.env.write_catalog(sign=False)
        self.assertTrue(any('content must' in e for e in self.patch(lambda d: d['tasks'][0].update(content='secret'))))
        self.env.write_catalog(sign=False)
        errors = self.patch(lambda d: d['settings'].update(elastic={'enabled': False, 'content': 'secret'}))
        self.assertTrue(any('content must' in e for e in errors))

    def test_field_rules(self):
        cases = {
            'id': lambda t: t.update(id='Bad_Id'), 'long id': lambda t: t.update(id='a' * 41), 'kind': lambda t: t.update(kind='deep'),
            'cron': lambda t: t.update(cron='mon * * * *'), 'sha': lambda t: t.update(sha256='abc'),
            'upper sha': lambda t: t.update(sha256='A' * 64), 'timeout low': lambda t: t.update(timeout_min=4),
            'timeout high': lambda t: t.update(timeout_min=61), 'timeout bool': lambda t: t.update(timeout_min=True),
            'prompt dotdot': lambda t: t.update(prompt='prompts/../catalog.yml'),
            'prompt absolute': lambda t: t.update(prompt='/etc/passwd'),
            'prompt outside': lambda t: t.update(prompt='other/x.txt'), 'prompt dot': lambda t: t.update(prompt='prompts/./x'),
            'prompt trailing': lambda t: t.update(prompt='prompts/x/'),
        }
        for name, fn in cases.items():
            self.env.write_catalog(sign=False)
            errors = self.patch(lambda d: fn(d['tasks'][0]))
            self.assertTrue(errors, name)

    def test_top_level_rules(self):
        self.env.write_catalog(sign=False)
        self.assertTrue(self.patch(lambda d: d.update(version=2)))
        self.env.write_catalog(sign=False)
        self.assertTrue(self.patch(lambda d: d['settings'].update(max_runs=5)))
        self.env.write_catalog(sign=False)
        self.assertTrue(self.patch(lambda d: d['settings'].update(max_runs=0)))
        self.env.write_catalog(sign=False)
        self.assertTrue(self.patch(lambda d: d['settings'].update(catchup_hours=2)))  # gone: an unknown setting
        self.env.write_catalog(sign=False)
        self.assertTrue(self.patch(lambda d: d['settings'].update(elastic={'enabled': True, 'workers': 3})))
        self.env.write_catalog(sign=False)
        self.assertTrue(self.patch(lambda d: d.update(tasks=[dict(t) for t in d['tasks']] + [dict(t) for t in d['tasks']])))  # duplicate id
        self.env.write_catalog(sign=False)
        self.assertTrue(any('at most 60' in e for e in self.patch(
            lambda d: d.update(tasks=[dict(d['tasks'][0], id='t%d' % i) for i in range(61)]))))
        self.env.write_catalog(sign=False)
        self.assertTrue(self.patch(lambda d: d.update(tasks='x')))

    def test_sixty_tasks_are_fine(self):
        tasks = [task('t%d' % i) for i in range(60)]
        self.assertEqual(self.errors(tasks), [])

    def test_yaml_hazards_are_refused(self):
        for text in ('version: 1\ntasks: &a []\n', 'version: 1\nx: *a\n', 'version: 1\nversion: 1\n', '%YAML 1.1\n---\nversion: 1\n',
                     'version: 1\ntasks: !!python/object:os.system x\n', '---\nversion: 1\n---\nversion: 1\n', '- a\n',
                     'version: 1\n<<: {a: 1}\n', 'version: 1\n' + 'x: ' + '[' * 40 + ']' * 40 + '\n', '\xff\xfe'):
            self.env.write_catalog(sign=False)
            raw = text.encode('latin-1') if text == '\xff\xfe' else text.encode()
            (self.env.root / 'catalog.yml').write_bytes(raw)
            with self.assertRaises(self.env.dc.CronError, msg=text):
                self.env.dc.load_catalog(self.env.settings, signature=False)

    def test_prompt_file_rules(self):
        self.env.write_catalog(sign=False)
        path = self.env.root / 'prompts' / 't1.txt'

        def errs():
            return self.env.dc.validate(self.env.dc.load_catalog(self.env.settings, signature=False), self.env.settings).errors

        self.assertEqual(errs(), [])
        os.chmod(path, 0o666)
        self.assertTrue(any('writable by group or others' in e for e in errs()))
        os.chmod(path, 0o620)
        self.assertTrue(any('writable by group or others' in e for e in errs()))
        os.chmod(path, 0o644)
        self.assertEqual(errs(), [])
        path.unlink()
        self.assertTrue(any('t1' in e for e in errs()))
        (self.env.root / 'elsewhere.txt').write_text('Review things for t1.\n')
        os.symlink(str(self.env.root / 'elsewhere.txt'), str(path))
        self.assertTrue(any('symbolic link' in e for e in errs()))
        path.unlink()
        path.write_text('x' * 100001)
        self.assertTrue(any('over the 100000-byte cap' in e for e in errs()))
        path.unlink()
        os.mkfifo(str(path))
        self.assertTrue(any('not a regular file' in e for e in errs()))
        path.unlink()
        path.mkdir()
        self.assertTrue(errs())

    def test_a_prompt_folder_that_is_a_link_is_refused(self):
        self.env.write_catalog(sign=False)
        real = self.env.root / 'real-prompts'
        real.mkdir()
        shutil.copy(self.env.root / 'prompts' / 't1.txt', real / 't1.txt')
        shutil.rmtree(self.env.root / 'prompts')
        os.symlink(str(real), str(self.env.root / 'prompts'))
        report = self.env.dc.validate(self.env.dc.load_catalog(self.env.settings, signature=False), self.env.settings)
        self.assertTrue(any('symbolic link' in e for e in report.errors))

    def test_a_prompt_owned_by_another_user_is_refused(self):
        self.env.write_catalog(sign=False)
        real = os.geteuid
        with mock.patch.object(self.env.dc.os, 'geteuid', lambda: real() + 1):
            with self.assertRaises(self.env.dc.CronError):
                self.env.dc.open_dir_nofollow(str(self.env.root))

    def test_a_catalog_folder_that_is_a_link_or_writable_is_refused(self):
        self.env.write_catalog()
        link = self.env.home / 'link'
        os.symlink(str(self.env.root), str(link))
        settings = dict(self.env.settings, catalog_dir=str(link))
        with self.assertRaises(self.env.dc.CronError):
            self.env.dc.load_catalog(settings)
        os.chmod(self.env.root, 0o770)
        with self.assertRaises(self.env.dc.CronError):
            self.env.dc.load_catalog(self.env.settings)
        os.chmod(self.env.root, 0o700)
        os.chmod(self.env.root.parent, 0o777)
        with self.assertRaises(self.env.dc.CronError):
            self.env.dc.load_catalog(self.env.settings)
        os.chmod(self.env.root.parent, 0o755)

    def test_a_symlinked_catalog_file_is_refused(self):
        self.env.write_catalog()
        real = self.env.root / 'real.yml'
        shutil.copy(self.env.root / 'catalog.yml', real)
        (self.env.root / 'catalog.yml').unlink()
        os.symlink(str(real), str(self.env.root / 'catalog.yml'))
        with self.assertRaises(self.env.dc.CronError):
            self.env.dc.load_catalog(self.env.settings)
        self.assertEqual(self.env.cli('verify')[0], 1)

    def test_elastic_rules(self):
        s = {'max_runs': 2, 'elastic': {'enabled': True, 'workers': 1, 'prompts': 'elastic'}}
        self.env.write_catalog(settings=s, sign=False)  # enabled, no prompts
        self.assertTrue(any('holds no *.txt prompt' in e or 'elastic' in e for e in self.env.dc.validate(
            self.env.dc.load_catalog(self.env.settings, signature=False), self.env.settings).errors))
        self.env.write_catalog(settings=s, elastic={'a.txt': 'A\n'}, sign=False)
        self.assertEqual(self.env.dc.validate(self.env.dc.load_catalog(self.env.settings, signature=False),
                                              self.env.settings).errors, [])
        (self.env.root / 'prompts' / 'elastic' / 'extra.txt').write_text('no hash\n')
        errors = self.env.dc.validate(self.env.dc.load_catalog(self.env.settings, signature=False), self.env.settings).errors
        self.assertTrue(any('extra.txt has no entry in elastic_sha256' in e for e in errors))
        (self.env.root / 'prompts' / 'elastic' / 'extra.txt').unlink()
        (self.env.root / 'prompts' / 'elastic' / 'a.txt').write_text('changed\n')
        errors = self.env.dc.validate(self.env.dc.load_catalog(self.env.settings, signature=False), self.env.settings).errors
        self.assertTrue(any('a.txt changed' in e for e in errors))

    def test_hashes_lists_every_prompt(self):
        self.env.write_catalog([task('a'), task('b')], settings={'max_runs': 2}, elastic={'x.txt': 'X\n'}, sign=False)
        code, out, err = self.env.cli('hashes')
        self.assertEqual(code, 0, err)
        self.assertIn('%s  prompts/a.txt' % hashlib.sha256(b'Review things for a.\n').hexdigest(), out)
        self.assertIn('%s  prompts/elastic/x.txt' % hashlib.sha256(b'X\n').hexdigest(), out)


# ---- signing -------------------------------------------------------------------------------------------------------------

class SigningTests(Base):
    def verify(self):
        return self.env.cli('verify')

    def test_unsigned_then_signed_then_stale_after_an_edit(self):
        self.env.write_catalog(sign=False)
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn('has no catalog.yml.sig', out)
        self.env.sign()
        code, out, err = self.verify()
        self.assertEqual(code, 0, out)
        self.assertIn('ok signed catalog', out)
        (self.env.root / 'catalog.yml').write_text(self.env.catalog_text().replace('max_runs: 2', 'max_runs: 3'))
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn('NOT TRUSTED', out)

    def test_a_task_whose_content_class_alone_changes_is_not_the_signed_catalog(self):
        self.env.write_catalog([task(content='internal')])
        self.assertEqual(self.verify()[0], 0)
        signed = (self.env.root / 'catalog.yml').read_text()
        self.assertIn('content: internal', signed)
        (self.env.root / 'catalog.yml').write_text(signed.replace('content: internal', 'content: open'))
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn('NOT TRUSTED', out)

    def test_a_tampered_prompt_fails_verify_though_the_signature_is_intact(self):
        self.env.write_catalog()
        self.assertEqual(self.verify()[0], 0)
        (self.env.root / 'prompts' / 't1.txt').write_text('now says something else\n')
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn('prompts/t1.txt changed', out)

    def test_a_signature_by_a_key_that_is_not_pinned_fails(self):
        other = self.env.tmp / 'other'
        self.env.make_key(other)
        self.env.write_catalog(sign=False)
        self.env.sign(key=other)
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn('NOT TRUSTED', out)
        self.env.pin(other, mode='a')  # now pinned too
        self.assertEqual(self.verify()[0], 0)

    def test_a_signature_in_another_namespace_fails(self):
        self.env.write_catalog(sign=False)
        cat = self.env.dc.load_catalog(self.env.settings, signature=False)
        run = subprocess.run([SSH_KEYGEN, '-Y', 'sign', '-f', str(self.env.key), '-n', 'agent-swarm'],
                             input=self.env.dc.signed_message(cat.digest, cat.generation), capture_output=True)
        (self.env.root / 'catalog.yml.sig').write_bytes(run.stdout)
        self.assertEqual(self.verify()[0], 1)

    def test_sign_refuses_an_invalid_catalog_and_writes_nothing(self):
        self.env.write_catalog(sign=False)
        text = self.env.catalog_text().replace('content: open', 'content: secret')
        (self.env.root / 'catalog.yml').write_text(text)
        code, out, err = self.env.cli('sign', '--key', str(self.env.key))
        self.assertEqual(code, 1)
        self.assertIn('content must be one of', out)
        self.assertFalse((self.env.root / 'catalog.yml.sig').exists())

    def test_sign_refuses_a_missing_key(self):
        self.env.write_catalog(sign=False)
        code, out, err = self.env.cli('sign', '--key', str(self.env.tmp / 'no-key'))
        self.assertEqual(code, 1)
        self.assertFalse((self.env.root / 'catalog.yml.sig').exists())

    def test_sign_tells_a_missing_signature_from_a_refusal(self):
        self.env.write_catalog(sign=False)
        for result, want, says in ((mock.Mock(returncode=255, stdout=b''), 3, 'sign failed (exit 255)'),
                                   (subprocess.TimeoutExpired('ssh-keygen', 120), 3, 'waited 120 seconds'),
                                   (OSError(13, 'Permission denied'), 1, 'could not run')):
            with mock.patch.object(self.env.dc.subprocess, 'run', side_effect=[result]):
                code, _out, err = self.env.cli('sign', '--key', str(self.env.key))
            self.assertEqual(code, want, err)
            self.assertIn(says, err)
        self.assertFalse((self.env.root / 'catalog.yml.sig').exists())

    def test_sign_notices_a_catalog_edited_while_the_key_waits(self):
        self.env.write_catalog(sign=False)
        real = subprocess.run

        def edit_then_sign(*a, **k):
            (self.env.root / 'catalog.yml').write_text(self.env.catalog_text() + '# edited during the touch\n')
            return real(*a, **k)

        with mock.patch.object(self.env.dc.subprocess, 'run', edit_then_sign):
            code, out, err = self.env.cli('sign', '--key', str(self.env.key))
        self.assertEqual(code, 1)
        self.assertIn('changed while it was being signed', err)
        self.assertFalse((self.env.root / 'catalog.yml.sig').exists())

    def test_sign_expecting_a_digest_signs_only_the_catalog_that_was_read(self):
        self.env.write_catalog(sign=False)
        key, sig = str(self.env.key), self.env.root / 'catalog.yml.sig'
        read = hashlib.sha256((self.env.root / 'catalog.yml').read_bytes()).hexdigest()
        (self.env.root / 'catalog.yml').write_text(self.env.catalog_text() + '# swapped in after the owner read it\n')
        with mock.patch.object(self.env.dc.subprocess, 'run', side_effect=AssertionError('no touch may be asked for')):
            code, out, err = self.env.cli('sign', '--key', key, '--expect-sha256', read)
        self.assertEqual(code, 1, out + err)
        self.assertIn(read, err)
        self.assertIn('nothing is signed', err)
        self.assertFalse(sig.exists())
        now = hashlib.sha256((self.env.root / 'catalog.yml').read_bytes()).hexdigest()
        code, out, err = self.env.cli('sign', '--key', key, '--expect-sha256', now.upper())
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.env.cli('verify')[0], 0)

    def test_sign_refuses_an_expected_digest_it_cannot_hold_to(self):
        self.env.write_catalog(sign=False)
        before = self.env.catalog_text()
        key = str(self.env.key)
        now = hashlib.sha256((self.env.root / 'catalog.yml').read_bytes()).hexdigest()
        for extra, why in (([''], 'not 64 hex'), ([now[:-1]], 'not 64 hex'), ([now + '0'], 'not 64 hex'),
                           (['', '--expect-sha256', now], 'more than once'), ([now, '--bump'], 'cannot go with --bump')):
            code, out, err = self.env.cli('sign', '--key', key, '--expect-sha256', *extra)
            self.assertEqual(code, 1, extra)
            self.assertIn(why, err)
        self.assertFalse((self.env.root / 'catalog.yml.sig').exists())
        self.assertEqual(self.env.catalog_text(), before)

    def test_the_signature_file_is_not_world_writable_and_a_writable_one_is_refused(self):
        self.env.write_catalog()
        sig = self.env.root / 'catalog.yml.sig'
        self.assertEqual(stat.S_IMODE(sig.stat().st_mode), 0o600)
        os.chmod(sig, 0o666)
        with self.assertRaises(self.env.dc.CronError):
            self.env.dc.load_catalog(self.env.settings)

    def test_verify_writes_its_scratch_files_only_as_new_files_never_through_an_existing_one_or_a_link(self):
        self.env.write_catalog()
        cat = self.env.dc.load_catalog(self.env.settings)
        victim = self.env.tmp / 'victim'

        class Prepared(object):
            """A scratch folder that is not empty, as a hostile one would be."""
            def __init__(self, prepare):
                self.path = tempfile.mkdtemp(dir=str(self.env_tmp))
                prepare(self.path)

            def __enter__(self):
                return self.path

            def __exit__(self, *exc):
                shutil.rmtree(self.path, ignore_errors=True)

        Prepared.env_tmp = self.env.tmp
        for name in ('allowed_signers', 'catalog.sig'):
            for kind in ('file', 'link'):
                victim.write_text('untouched\n')

                def prepare(folder, name=name, kind=kind):
                    target = os.path.join(folder, name)
                    if kind == 'file':
                        Path(target).write_text('untouched\n')
                        shutil.copy(target, str(victim))
                    else:
                        os.symlink(str(victim), target)

                with mock.patch.object(self.env.dc.tempfile, 'TemporaryDirectory', lambda prefix=None: Prepared(prepare)):
                    with self.assertRaises(OSError):
                        self.env.dc.verify_signature(cat, self.env.settings)
                self.assertEqual(victim.read_text(), 'untouched\n', (name, kind))

    def test_the_signed_message_binds_the_catalog_digest(self):
        dc = self.env.dc
        self.assertEqual(dc.signed_message('ab' * 32, 7), b'delegate-cron-catalog-v2 gen:7 sha256:' + b'ab' * 32 + b'\n')
        self.assertNotEqual(dc.signed_message('ab' * 32, 7), dc.signed_message('ab' * 32, 8))

    def test_without_the_test_widening_only_touch_keys_are_pinned(self):
        dc = load()
        dc._HOME['path'] = str(self.env.home)
        self.assertEqual(dc.ALLOWED_KEY_TYPES, (SK,))
        with self.assertRaisesRegex(dc.CronError, 'not a touch key'):
            dc.allowed_signers_lines(str(self.env.signers))  # the software key pinned for these tests
        for bad in ('delegate-cron namespaces="delegate-cron",no-touch-required %s AAAAC3NzaC1lZDI1NTE5AAAAIA\n' % SK,
                    'agent-swarm namespaces="agent-swarm" %s AAAAC3NzaC1lZDI1NTE5AAAAIA\n' % SK,
                    'delegate-cron namespaces="delegate-cron" %s notbase64\n' % SK, '# only a comment\n', ''):
            self.env.signers.write_text(bad)
            with self.assertRaises(dc.CronError, msg=bad):
                dc.allowed_signers_lines(str(self.env.signers))
        self.env.signers.write_text('delegate-cron namespaces="delegate-cron" %s AAAAC3NzaC1lZDI1NTE5AAAAIA\n' % SK)
        self.assertEqual(len(dc.allowed_signers_lines(str(self.env.signers))), 1)

    @unittest.skipIf(Ed25519PrivateKey is None, 'needs the cryptography package')
    def test_a_security_key_signature_needs_the_touch_flag(self):
        dc = self.env.dc
        _, touched = sk_sign(b'm', 0x01)
        _, untouched = sk_sign(b'm', 0x00)
        _, foreign = sk_sign(b'm', 0x01, namespace=b'agent-swarm')
        self.assertIsNone(dc.signature_touch_error(touched))
        self.assertIn('no user presence', dc.signature_touch_error(untouched))
        self.assertIn('not a delegate-cron signature', dc.signature_touch_error(foreign))
        self.assertIn('not an SSH signature', dc.signature_touch_error(b'junk'))
        self.assertIn('unreadable', dc.signature_touch_error(
            b'-----BEGIN SSH SIGNATURE-----\n' + base64.b64encode(b'SSHSIG\x00\x00\x00\x01').rstrip(b'=') + b'\n-----END SSH SIGNATURE-----\n'))

    @unittest.skipUnless(Ed25519PrivateKey, 'needs the cryptography package')
    def test_verify_and_tick_refuse_a_catalog_signed_without_a_touch(self):
        # ssh-keygen -Y verify accepts such a signature by a pinned key: only the flag tells that nobody touched the key
        self.env.write_catalog([task()], sign=False)
        cat = self.env.dc.load_catalog(self.env.settings, signature=False)
        for flags, code, started in ((0x00, 1, 0), (0x01, 0, 1)):
            with self.subTest(flags=flags):
                pub, sig = sk_sign(self.env.dc.signed_message(cat.digest, cat.generation), flags)
                self.env.signers.write_text('delegate-cron namespaces="delegate-cron" %s\n' % pub)
                (self.env.root / 'catalog.yml.sig').write_bytes(sig)
                got, out, _ = self.env.cli('verify')
                self.assertEqual(got, code, out)
                self.assertEqual('not made with a touch' in out, not started, out)
                self.env.tick(self.at(6, 0))
                self.env.tick(self.at(6, 30))
                self.assertEqual(len(self.env.runs()), started)

    def test_a_signed_catalog_is_what_tick_trusts(self):
        self.env.write_catalog()
        cat, why = self.env.dc.trust_error(self.env.settings)
        self.assertIsNone(why)
        self.assertEqual(cat.digest, hashlib.sha256(self.env.catalog_text().encode()).hexdigest())
        os.chmod(self.env.signers, 0o666)
        cat, why = self.env.dc.trust_error(self.env.settings)
        self.assertIsNone(cat)
        self.assertIn('writable by group or others', why)


class TrustTests(Base):
    """A signed catalog is only as good as its freshness (generation), the tool that checks it, and what it may touch."""

    def every_minute(self):
        self.env.write_catalog([task(cron='* * * * *')])
        self.env.finish(0)

    def snapshot(self):
        return [(self.env.root / n).read_bytes() for n in ('catalog.yml', 'catalog.yml.sig')]

    def restore(self, snap):
        for name, data in zip(('catalog.yml', 'catalog.yml.sig'), snap):
            (self.env.root / name).write_bytes(data)
            os.chmod(self.env.root / name, 0o600)

    def test_accepted_prints_the_generation_and_digest_the_scheduler_holds_and_null_before_any(self):
        self.every_minute()
        self.assertEqual(json.loads(self.env.cli('accepted')[1]), {'generation': None, 'gen_digest': None})
        self.env.tick(self.at(6, 0))
        held = json.loads(self.env.cli('accepted')[1])
        self.assertEqual(held['generation'], self.env.state()['generation'])
        self.assertEqual(held['gen_digest'], self.env.state()['gen_digest'])
        self.assertRegex(held['gen_digest'], r'\A[0-9a-f]{64}\Z')

    def test_an_older_signed_catalog_put_back_is_refused(self):
        self.every_minute()
        old = self.snapshot()  # generation 1
        self.env.tick(self.at(6, 0))
        self.env.write_catalog([task(cron='*/5 * * * *')])  # generation 2, the owner's current one
        self.env.tick(self.at(6, 1))
        self.assertEqual(self.env.state()['generation'], 2)
        runs = len(self.env.runs())
        self.restore(old)  # someone with the owner's account puts the earlier, validly signed catalog back
        self.assertEqual(self.env.dc.load_catalog(self.env.settings).generation, 1)
        self.env.tick(self.at(6, 2))
        self.env.tick(self.at(6, 3))
        self.assertEqual(len(self.env.runs()), runs)
        self.assertIn('catalog not trusted', self.env.log())
        self.assertIn('generation 1 is older than the 2 accepted before', self.env.log())
        self.assertEqual(self.env.state()['generation'], 2)

    def test_the_same_signed_catalog_put_back_is_still_accepted(self):
        self.every_minute()
        snap = self.snapshot()
        self.env.tick(self.at(6, 0))
        (self.env.root / 'catalog.yml').write_text('broken: [\n')
        self.env.tick(self.at(6, 1))
        self.assertIn('catalog not trusted', self.env.log())
        self.restore(snap)
        self.env.tick(self.at(6, 2))
        self.assertEqual(len(self.env.runs()), 1)

    def test_a_different_catalog_at_a_generation_already_in_use_is_refused(self):
        self.every_minute()
        self.env.tick(self.at(6, 0))
        self.env.generation -= 1  # the owner signs another catalog without raising the generation
        self.env.write_catalog([task(cron='*/2 * * * *')])
        self.env.tick(self.at(6, 2))
        self.assertEqual(self.env.runs(), [])
        self.assertIn('generation 1 is already used by another catalog', self.env.log())

    def test_a_signature_over_another_generation_does_not_verify(self):
        self.env.write_catalog(sign=False)
        cat = self.env.dc.load_catalog(self.env.settings, signature=False)
        run = subprocess.run([SSH_KEYGEN, '-Y', 'sign', '-f', str(self.env.key), '-n', 'delegate-cron'],
                             input=self.env.dc.signed_message(cat.digest, cat.generation + 1), capture_output=True)
        (self.env.root / 'catalog.yml.sig').write_bytes(run.stdout)
        code, out, err = self.env.cli('verify')
        self.assertEqual(code, 1)
        self.assertIn('NOT TRUSTED', out)
        run = subprocess.run([SSH_KEYGEN, '-Y', 'sign', '-f', str(self.env.key), '-n', 'delegate-cron'],
                             input=self.env.dc.signed_message(cat.digest, cat.generation), capture_output=True)
        (self.env.root / 'catalog.yml.sig').write_bytes(run.stdout)
        self.assertEqual(self.env.cli('verify')[0], 0)

    def test_a_generation_that_is_missing_or_not_a_whole_number_in_range_is_invalid(self):
        for value in (0, -1, '5', True, 1.5, 10 ** 9 + 1, None):
            self.env.write_catalog(sign=False, extra={'generation': value})
            code, out, err = self.env.cli('validate')
            self.assertEqual(code, 1, repr(value))
            self.assertIn('generation', out, repr(value))
        text = re.sub(r'^generation:.*\n', '', self.env.catalog_text(), flags=re.M)
        (self.env.root / 'catalog.yml').write_text(text)
        code, out, err = self.env.cli('validate')
        self.assertEqual(code, 1)
        self.assertIn('generation', out)
        for value in (1, 10 ** 9):
            self.env.write_catalog(sign=False, extra={'generation': value})
            self.assertEqual(self.env.cli('validate')[0], 0, value)

    def test_verify_and_check_refuse_what_a_tick_refuses(self):
        self.every_minute()
        self.env.tick(self.at(6, 0))
        self.assertEqual(self.env.cli('verify')[0], 0)
        self.env.generation -= 1  # a different catalog at the generation in use
        self.env.write_catalog([task(cron='*/2 * * * *')])
        code, out, err = self.env.cli('verify')
        self.assertEqual(code, 1)
        self.assertIn('NOT TRUSTED: generation 1 is already used by another catalog', out)
        self.edit_state(lambda d: d.update(generation=9))  # an earlier signed catalog put back
        code, out, err = self.env.cli('verify')
        self.assertEqual(code, 1)
        self.assertIn('NOT TRUSTED: generation 1 is older than the 9', out)
        code, out, err = self.env.cli('check')
        self.assertIn('is not trusted: generation 1 is older than the 9', out)

    def test_verify_reads_the_state_as_a_tick_does_whatever_its_mode(self):
        self.every_minute()
        self.env.tick(self.at(6, 0))
        self.edit_state(lambda d: d.update(generation=9))
        (self.env.root / 'state' / 'state.json').chmod(0o664)
        code, out, err = self.env.cli('verify')
        self.assertEqual(code, 1, out + err)
        self.assertIn('older than the 9', out)

    def test_a_task_timeout_is_the_limit_delegate_is_given(self):
        self.env.write_catalog([task(cron='* * * * *', timeout_min=5)])
        self.env.tick(self.at(6, 0))
        self.env.tick(self.at(6, 1))
        self.assertEqual(self.env.runs()[0]['env']['DELEGATE_TIMEOUT'], '300')

    def test_an_unexpected_error_in_a_tick_reaches_the_log(self):
        self.env.write_catalog()
        with mock.patch.object(self.env.dc, 'tick', side_effect=TypeError('boom')):
            with self.assertRaises(TypeError):
                self.env.cli('tick')
        self.assertIn('tick failed: TypeError', self.env.log())

    def test_commands_that_only_look_leave_a_damaged_state_for_the_tick(self):
        self.every_minute()
        self.env.tick(self.at(6, 0))
        state = self.env.root / 'state' / 'state.json'
        state.write_text('{half a st')
        before = self.env.log()
        code, out, err = self.env.cli('status', '--json')
        self.assertEqual(code, 0, out + err)
        self.assertIn('unreadable', json.loads(out)['state_error'])
        for argv in (['status'], ['check'], ['plan']):
            self.env.cli(*argv)
        self.assertEqual(state.read_text(), '{half a st')
        self.assertEqual(list(state.parent.glob('state.json.bad-*')), [])
        self.assertEqual(self.env.log(), before)
        self.env.tick(self.at(6, 1))
        self.assertEqual(len(list(state.parent.glob('state.json.bad-*'))), 1)

    def test_a_fifo_as_the_state_hangs_no_command(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        state = self.env.root / 'state' / 'state.json'
        state.unlink()
        os.mkfifo(state)
        self.assertIn('unreadable', json.loads(self.env.cli('status', '--json')[1])['state_error'])
        self.assertEqual(self.env.cli('verify')[0], 0)

    def test_a_log_that_cannot_be_written_does_not_stop_a_tick(self):
        self.every_minute()
        self.env.tick(self.at(6, 0))
        log = self.env.root / 'log'
        if log.exists():
            log.unlink()
        log.mkdir()
        with mock.patch.object(sys, 'stderr', new_callable=io.StringIO) as err:
            self.env.tick(self.at(6, 1))
        self.assertIn('cannot write the log', err.getvalue())
        self.assertEqual(self.env.state()['seen'], self.at(6, 1) // 60)
        with mock.patch.object(sys, 'stderr') as gone:  # and with stderr gone as well
            gone.write.side_effect = BrokenPipeError()
            self.env.tick(self.at(6, 2))
        self.assertEqual(self.env.state()['seen'], self.at(6, 2) // 60)

    def test_status_makes_no_folder(self):
        self.env.write_catalog()
        self.assertEqual(self.env.cli('status')[0], 0)
        self.assertFalse((self.env.root / 'state').exists())

    def test_commands_that_only_look_never_record_a_generation(self):
        self.every_minute()
        self.env.tick(self.at(6, 0))
        self.assertEqual(self.env.state()['generation'], 1)
        self.env.write_catalog([task(cron='* * * * *')])  # generation 2
        for argv in (['status'], ['status', '--json'], ['verify'], ['check'], ['plan']):
            self.env.cli(*argv)
        self.assertEqual(self.env.state()['generation'], 1)
        self.env.tick(self.at(6, 1))
        self.assertEqual(self.env.state()['generation'], 2)

    def test_sign_bump_goes_one_above_the_catalog_and_the_machine_and_changes_only_that_line(self):
        self.every_minute()
        self.env.tick(self.at(6, 0))
        self.edit_state(lambda d: d.update(generation=9))
        before = self.env.catalog_text()
        code, out, err = self.env.cli('sign', '--key', str(self.env.key), '--bump')
        self.assertEqual(code, 0, out + err)
        after = self.env.catalog_text()
        self.assertEqual(after, re.sub(r'^generation: \d+$', 'generation: 10', before, flags=re.M))
        self.assertEqual(self.env.cli('verify')[0], 0)
        self.assertEqual(self.env.dc.load_catalog(self.env.settings).generation, 10)
        self.env.cli('sign', '--key', str(self.env.key), '--bump')
        self.assertEqual(self.env.dc.load_catalog(self.env.settings).generation, 11)

    def test_sign_bump_needs_one_generation_line_and_leaves_the_file_alone_without_it(self):
        self.env.write_catalog(sign=False)
        text = re.sub(r'^generation:.*\n', '', self.env.catalog_text(), flags=re.M)
        (self.env.root / 'catalog.yml').write_text(text)
        code, out, err = self.env.cli('sign', '--key', str(self.env.key), '--bump')
        self.assertEqual(code, 1)
        self.assertIn('generation', err + out)
        self.assertEqual(self.env.catalog_text(), text)
        self.assertFalse((self.env.root / 'catalog.yml.sig').exists())

    def test_signing_below_what_the_machine_accepted_warns_without_bump(self):
        self.every_minute()
        self.env.tick(self.at(6, 0))
        self.edit_state(lambda d: d.update(generation=9))
        code, out, err = self.env.cli('sign', '--key', str(self.env.key))
        self.assertEqual(code, 0)
        self.assertRegex(err, r'WARN.*generation 1 is below the 9')

    def test_an_ssh_keygen_found_through_path_is_never_run(self):
        marker = self.env.tmp / 'ran-the-fake'
        bin_dir = self.env.tmp / 'fakebin'
        bin_dir.mkdir()
        (bin_dir / 'ssh-keygen').write_text('#!/bin/sh\ntouch %s\nexit 1\n' % marker)
        os.chmod(bin_dir / 'ssh-keygen', 0o755)
        path = '%s:%s' % (bin_dir, os.environ['PATH'])
        self.env.write_catalog(sign=False)
        code, out, err = run_cli(self.env.dc, ['--config', str(self.env.settings_path), 'sign', '--key', str(self.env.key)],
                                 env={'PATH': path})
        self.assertEqual(code, 0, out + err)
        code, out, err = run_cli(self.env.dc, ['--config', str(self.env.settings_path), 'verify'], env={'PATH': path})
        self.assertEqual(code, 0, out + err)
        self.assertFalse(marker.exists())

    def test_verify_runs_a_system_ssh_keygen_by_absolute_path_with_a_fixed_environment(self):
        self.env.write_catalog()
        seen = []
        real = subprocess.run

        def spy(argv, *a, **k):
            seen.append((argv, k.get('env')))
            return real(argv, *a, **k)
        with mock.patch.object(self.env.dc.subprocess, 'run', spy), mock.patch.dict(os.environ, {'SSH_AUTH_SOCK': '/s', 'LD_PRELOAD': '/x'}):
            self.assertEqual(self.env.cli('verify')[0], 0)
        self.assertEqual(len(seen), 1)
        self.assertIn(seen[0][0][0], self.env.dc.SSH_KEYGEN_PATHS)
        self.assertEqual(seen[0][1], {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})

    def trusted(self, path, sign=False):
        dc = self.env.dc
        with mock.patch.object(dc, 'SSH_KEYGEN_PATHS', (str(path),)), mock.patch.object(dc, 'SSH_KEYGEN_SIGN_EXTRA', ()):
            return dc.trusted_ssh_keygen(sign=sign)

    def test_only_a_safe_regular_executable_is_a_trusted_ssh_keygen(self):
        dc = self.env.dc
        good = self.env.tmp / 'ssh-keygen'
        good.write_text('#!/bin/sh\n')
        os.chmod(good, 0o755)
        self.assertEqual(self.trusted(good, sign=True), str(good))  # the owner's own copy may sign (a package manager's)
        if os.getuid() != 0:
            with self.assertRaises(dc.CronError):
                self.trusted(good)  # but never verifies: only root-owned programs decide what is trusted
        os.chmod(good, 0o775)
        with self.assertRaises(dc.CronError):
            self.trusted(good, sign=True)
        os.chmod(good, 0o757)
        with self.assertRaises(dc.CronError):
            self.trusted(good, sign=True)
        os.chmod(good, 0o644)
        with self.assertRaises(dc.CronError):
            self.trusted(good, sign=True)  # not executable
        for bad in (self.env.tmp, self.env.tmp / 'missing'):
            with self.assertRaises(dc.CronError):
                self.trusted(bad, sign=True)

    def test_signing_on_macos_prefers_a_package_managers_ssh_keygen(self):
        dc = self.env.dc
        system, packaged = self.env.tmp / 'system-keygen', self.env.tmp / 'packaged-keygen'
        for path in (system, packaged):
            path.write_text('#!/bin/sh\n')
            os.chmod(path, 0o755)
        with mock.patch.object(dc, 'SSH_KEYGEN_PATHS', (str(system),)), \
                mock.patch.object(dc, 'SSH_KEYGEN_SIGN_EXTRA', (str(packaged),)), \
                mock.patch.object(dc, 'TRUSTED_UIDS', (os.getuid(),)):
            for platform, signer in (('darwin', packaged), ('linux', system)):
                with mock.patch.object(dc.sys, 'platform', platform):
                    self.assertEqual(dc.trusted_ssh_keygen(sign=True), str(signer))
                    self.assertEqual(dc.trusted_ssh_keygen(), str(system))  # verifying never leaves the system copy
            with mock.patch.object(dc.sys, 'platform', 'darwin'):
                system.rename(self.env.tmp / 'gone')
                with self.assertRaises(dc.CronError):
                    dc.trusted_ssh_keygen()  # no fallback to the package manager's copy
                (self.env.tmp / 'gone').rename(system)
                packaged.unlink()
                self.assertEqual(dc.trusted_ssh_keygen(sign=True), str(system))

    def test_the_real_system_paths_name_system_locations_only(self):
        dc = self.env.dc
        for path in dc.SSH_KEYGEN_PATHS:
            self.assertRegex(path, r'^/(usr/)?bin/ssh-keygen$')
        for path in dc.SSH_KEYGEN_SIGN_EXTRA:
            self.assertRegex(path, r'^/(opt/homebrew|usr/local)/bin/ssh-keygen$')
        self.assertEqual(dc.TRUSTED_UIDS, (0,))


# ---- commands ------------------------------------------------------------------------------------------------------------

class CommandTests(Base):
    def test_run_starts_one_task_now_and_respects_overlap_and_the_cap(self):
        self.env.write_catalog([task('a'), task('b'), task('c')], settings={'max_runs': 2})
        code, out, err = self.env.cli('run', 'a')
        self.assertEqual(code, 0, out + err)
        self.assertIn('started', out)
        argv = self.env.runs()[0]['argv']
        self.assertEqual(argv[:6], ['run', '--kind', 'review', '--content', 'open', '--prompt-file'])
        self.assertEqual(self.env.runs()[0]['env']['DELEGATE_SCHEDULED'], '1')
        code, out, err = self.env.cli('run', 'a')
        self.assertEqual(code, 1)
        self.assertIn('already has a run going', err)
        self.assertEqual(self.env.cli('run', 'b')[0], 0)
        code, out, err = self.env.cli('run', 'c')
        self.assertEqual(code, 1)
        self.assertIn('max_runs 2', err)
        code, out, err = self.env.cli('run', 'nope')
        self.assertEqual(code, 1)
        self.assertIn('no task nope', err)
        self.assertEqual(len(self.env.runs()), 2)

    def test_a_tick_that_hangs_ends_itself_says_where_and_frees_the_lock(self):
        self.env.write_catalog([task()])
        self.env.tick(self.at(6, 0))
        pipe, trace = os.pipe(), self.env.tmp / 'stderr'

        def hung_read(_ctx):
            os.read(pipe[0], 1)

        pid = os.fork()
        if pid == 0:  # the tick, as launchd would start it: nothing outside it has a time limit
            try:
                os.dup2(os.open(trace, os.O_WRONLY | os.O_CREAT, 0o600), 2)
                self.env.dc.UNIT_TIMEOUT, self.env.dc.harvest = 1, hung_read
                self.env.dc.cmd_tick(None, self.env.settings)
            finally:
                os._exit(0)
        end = time.monotonic() + 20
        while os.waitpid(pid, os.WNOHANG) == (0, 0):
            if time.monotonic() > end:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
                self.fail('the tick still hangs')
            time.sleep(0.1)
        self.assertIn('in hung_read', trace.read_text())
        self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.runs()), 1)

    def test_run_refuses_an_untrusted_catalog(self):
        self.env.write_catalog(sign=False)
        code, out, err = self.env.cli('run', 't1')
        self.assertEqual(code, 1)
        self.assertEqual(self.env.runs(), [])
        self.assertIn('not trusted', err)

    def test_run_reports_a_waiting_delegate(self):
        self.env.write_catalog()
        self.env.cfg({'accounts': {'claude:personal': 'blocked'}})
        code, out, err = self.env.cli('run', 't1')
        self.assertEqual(code, 1)
        self.assertIn('waiting', out)

    def test_plan_prints_the_next_fire_of_every_task(self):
        self.env.write_catalog([task('a', cron='30 6 * * 1-5'), task('b', cron='0 5 * * 1', kind='audit')])
        self.env.dc.NOW[0] = self.at(7, 0, (2026, 12, 18))  # a Friday
        code, out, err = self.env.cli('plan')
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r'a +next 2026-12-21 06:30')
        self.assertRegex(out, r'b +next 2026-12-21 05:00')
        self.assertIn('elastic: off', out)

    def test_plan_of_an_invalid_catalog_reports_the_errors(self):
        self.env.write_catalog(sign=False)
        (self.env.root / 'catalog.yml').write_text(self.env.catalog_text().replace('review', 'deep'))
        code, out, err = self.env.cli('plan')
        self.assertEqual(code, 1)
        self.assertIn('kind must be one of', out)

    def test_status_json_and_text(self):
        self.start_one()
        code, out, err = self.env.cli('status', '--json')
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data['trust'], 'ok')
        self.assertEqual(len(data['running']), 1)
        self.assertEqual(data['tasks']['t1']['last']['outcome'], 'started')
        self.assertIs(data['elastic_enabled'], False)  # the watcher lets an old elastic streak rest when the filler is gone
        text = self.env.cli('status')[1]
        self.assertIn('catalog: ok', text)
        self.assertIn('running: t1', text)

    def test_status_json_shows_repeated_start_failures_and_when_the_task_became_due(self):
        self.env.write_catalog()
        self.env.tick(self.at(6, 0))
        self.env.cfg({'run_codes': [1, 1, 1]})
        for m in (30, 36, 47):  # inside each back-off the start is not tried again
            self.env.tick(self.at(6, m))
        task = json.loads(self.env.cli('status', '--json')[1])['tasks']['t1']
        self.assertEqual(task['fails'], 3)
        self.assertTrue(task['pending'])
        self.assertEqual(task['pending_since'], int(self.at(6, 30)))
        self.env.tick(self.at(7, 10))
        task = json.loads(self.env.cli('status', '--json')[1])['tasks']['t1']
        self.assertEqual((task['fails'], task['pending_since']), (0, None))

    def test_status_of_an_untrusted_catalog_says_why(self):
        self.env.write_catalog(sign=False)
        self.assertIn('has no catalog.yml.sig', self.env.cli('status')[1])

    def test_pause_and_resume_are_recorded(self):
        self.env.write_catalog()
        self.env.cli('pause')
        self.assertTrue(self.env.state()['paused'])
        self.assertIn('paused: yes', self.env.cli('status')[1])
        self.env.cli('resume')
        self.assertFalse(self.env.state()['paused'])
        self.assertIn('paused by hand', self.env.log())

    def test_check_prints_pass_and_warn_lines(self):
        self.env.write_catalog()
        self.env.cfg({'pick': GO})
        self.env.tick(self.at(6, 0))
        self.env.dc.NOW[0] = self.at(6, 1)
        code, out, err = self.env.cli('check')
        self.assertEqual(code, 0)
        for line in out.splitlines():
            self.assertRegex(line, r'^(PASS|WARN|FAIL) ')
        self.assertIn('PASS  catalog folder', out)
        self.assertIn('PASS  delegate at', out)
        self.assertIn('PASS  delegate run has --content', out)
        self.assertIn('PASS  delegate run has --confine', out)
        self.assertIn('PASS  delegate pick available', out)
        self.assertIn('PASS  delegate pick has --confine', out)
        self.assertIn('PASS  catalog is signed, valid and its prompts match', out)
        self.assertIn('PASS  last tick 60 s ago', out)

    def test_check_fails_when_delegate_ignores_the_scheduled_marker(self):
        self.env.write_catalog()
        self.env.cfg({'pick': GO})
        code, out, err = self.env.cli('check')
        self.assertIn('PASS  delegate run knows DELEGATE_SCHEDULED', out)
        self.assertIn('PASS  delegate pick knows DELEGATE_SCHEDULED', out)
        self.env.cfg({'pick': GO, 'has_scheduled': False})
        code, out, err = self.env.cli('check')
        self.assertEqual(code, 1)
        self.assertIn('FAIL  delegate run does not know DELEGATE_SCHEDULED (update delegate: nothing is started)', out)
        self.assertIn('FAIL  delegate pick does not know DELEGATE_SCHEDULED (update delegate: elastic is skipped until then)', out)

    def test_check_only_warns_when_delegate_prints_no_usage_at_all(self):
        # first provision: the installed wrapper has no plugin behind it yet; fleet-sign must go on to its other steps
        self.env.write_catalog()
        self.env.cfg({'pick': GO, 'no_usage': True})
        code, out, err = self.env.cli('check')
        self.assertEqual(code, 0)
        self.assertIn('WARN  delegate gives no usage text (exit 127)', out)
        self.assertNotIn('FAIL', out)
        self.env.cfg({'pick': GO, 'alt_usage': True})  # a usage that cannot be read is not the same as none: it stops fleet-sign
        code, out, err = self.env.cli('check')
        self.assertEqual(code, 1)
        self.assertIn('FAIL  delegate run prints a usage this cannot read', out)

    def test_check_warns_when_pick_lacks_confine(self):
        self.env.write_catalog()
        self.env.cfg({'pick': GO, 'pick_confine': False})
        code, out, err = self.env.cli('check')
        self.assertEqual(code, 0)
        self.assertIn('PASS  delegate pick available', out)
        self.assertIn('WARN  delegate pick lacks (update delegate: elastic stays off) --confine', out)

    def test_check_warns_about_every_problem_and_still_exits_0(self):
        self.env.write_catalog(sign=False)
        self.env.cfg({'has_content': False, 'has_pick': False})
        os.chmod(self.env.root, 0o750)
        self.env.cli('pause')
        self.env.tick(self.at(6, 0))
        self.env.dc.NOW[0] = self.at(9, 0)
        code, out, err = self.env.cli('check')
        self.assertEqual(code, 0)
        for text in ('WARN  catalog folder', 'WARN  delegate run lacks (update delegate) --content'.replace(
                'lacks (update delegate) --content', 'lacks (update delegate)'), 'WARN  delegate pick missing', 'WARN  catalog is not trusted',
                     'WARN  the last tick was', 'WARN  paused'):
            self.assertIn(text, out)
        self.assertNotIn('FAIL', out)

    def test_check_without_a_catalog_folder_and_without_delegate(self):
        shutil.rmtree(self.env.root)
        code, out, err = self.env.cli('check')
        self.assertEqual(code, 0)
        self.assertIn('WARN  catalog folder', out)
        self.env.root.mkdir(mode=0o700)
        settings = dict(self.env.settings, delegate=str(self.env.tmp / 'missing'))
        path = self.env.tmp / 'settings2.json'
        path.write_text(json.dumps(settings))
        code, out, err = run_cli(self.env.dc, ['--config', str(path), 'check'])
        self.assertEqual(code, 0)
        self.assertIn('WARN  delegate is not installed', out)

    def test_the_script_runs_on_its_own_and_reports_usage(self):
        run = subprocess.run([sys.executable, '-I', str(SCRIPT), '--help'], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        for word in ('validate', 'plan', 'sign', 'verify', 'tick', 'run', 'status', 'results', 'pause', 'resume', 'check'):
            self.assertIn(word, run.stdout)
        self.assertEqual(subprocess.run([sys.executable, '-I', str(SCRIPT)], capture_output=True).returncode, 2)
        self.assertEqual(subprocess.run([sys.executable, '-I', str(SCRIPT), 'bogus'], capture_output=True).returncode, 2)
        for cmd in ('tick', 'sign', 'run'):
            sub = subprocess.run([sys.executable, '-I', str(SCRIPT), cmd, '--help'], capture_output=True, text=True)
            self.assertEqual(sub.returncode, 0)

    def test_config_is_refused_when_settings_sit_beside_the_script(self):
        with mock.patch.object(self.env.dc.os.path, 'lexists', lambda p: True):
            code, out, err = self.env.cli('status')
        self.assertEqual(code, 2)
        self.assertIn('--config is for tests', err)

    def test_the_cli_in_a_subprocess_with_a_real_config(self):
        self.env.write_catalog(sign=False)
        run = subprocess.run([sys.executable, '-I', str(SCRIPT), '--config', str(self.env.settings_path), 'validate'],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(self.env.root / 'catalog.yml').st_mode), 0o600)

    def test_settings_must_be_complete(self):
        for bad in ('{}', '[]', 'nope', json.dumps({'catalog_dir': 'rel', 'allowed_signers': '/x', 'home': '/h'}),
                    json.dumps({'catalog_dir': '/a', 'allowed_signers': '/x', 'home': '/h', 'delegate': 'rel'})):
            path = self.env.tmp / 'bad.json'
            path.write_text(bad)
            os.chmod(path, 0o600)
            code, out, err = run_cli(self.env.dc, ['--config', str(path), 'status'])
            self.assertEqual(code, 1, bad)
            self.assertIn('delegate-cron:', err)


# ---- the example catalog and the role --------------------------------------------------------------------------------------

class ExampleTests(unittest.TestCase):
    def test_the_example_catalog_is_what_the_generator_makes_from_the_lapse_prompts(self):
        run = subprocess.run([sys.executable, '-I', str(GENERATOR), '--stdout'], capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, EXAMPLE.read_text(), 'run: python3 scripts/gen-delegate-cron-example.py')

    def test_the_example_catalog_validates_against_the_lapse_prompts_copied_beside_it(self):
        tmp = Path(tempfile.mkdtemp(prefix='dc-example-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        os.chmod(tmp, 0o700)
        home = tmp / 'home'
        root = home / 'dc'
        (root / 'prompts' / 'elastic').mkdir(parents=True, mode=0o700)
        os.chmod(home, 0o700)
        source = ROOT / 'roles/claude/files/lapse-prompts'
        data = yaml.safe_load(EXAMPLE.read_text())
        for t in data['tasks']:
            shutil.copy(source / Path(t['prompt']).name.split('--')[-1], root / t['prompt'])
        for name in data['elastic_sha256']:
            shutil.copy(source / name, root / 'prompts' / 'elastic' / name)
        shutil.copy(EXAMPLE, root / 'catalog.yml')
        for p in root.rglob('*'):
            os.chmod(p, 0o700 if p.is_dir() else 0o600)
        dc = load()
        dc._HOME['path'] = str(home)
        settings = {'catalog_dir': str(root), 'allowed_signers': str(tmp / 'x'), 'home': str(home)}
        report = dc.validate(dc.load_catalog(settings, signature=False), settings)
        self.assertEqual(report.errors, [])
        self.assertEqual(data['generation'], 1)  # the first catalog; sign --bump raises it
        self.assertEqual(len(data['tasks']), 6)
        self.assertEqual([t['id'] for t in data['tasks']], ['merges-laptop-setup', 'merges-claude-skills', 'security-claims',
                                                            'vault-scripts', 'macos-branches', 'agent-launchers'])
        self.assertTrue(all(t['content'] == 'personal' for t in data['tasks']))  # every one names a CHECKOUT line
        self.assertEqual(data['settings']['max_runs'], 2)
        self.assertNotIn('catchup_hours', data['settings'])
        self.assertTrue(data['settings']['elastic']['enabled'])


class FirstCatalogTests(unittest.TestCase):
    FIRST = ROOT / 'roles/claude/files/delegate-cron-example/catalog.first.yml.example'

    def test_the_first_catalog_is_what_the_generator_makes(self):
        run = subprocess.run([sys.executable, '-I', str(GENERATOR), '--first', '--stdout'], capture_output=True, text=True,
                             cwd=str(ROOT))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, self.FIRST.read_text(), 'run: python3 scripts/gen-delegate-cron-example.py --first')

    def test_the_first_catalog_validates_with_just_its_two_prompts_and_needs_no_token(self):
        tmp = Path(tempfile.mkdtemp(prefix='dc-first-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        home = tmp / 'home'
        root = home / 'dc'
        (root / 'prompts').mkdir(parents=True, mode=0o700)
        for d in (tmp, home, root, root / 'prompts'):
            os.chmod(d, 0o700)
        data = yaml.safe_load(self.FIRST.read_text())
        for t in data['tasks']:
            shutil.copy(ROOT / 'roles/claude/files/lapse-prompts' / Path(t['prompt']).name, root / t['prompt'])
            os.chmod(root / t['prompt'], 0o600)
        shutil.copy(self.FIRST, root / 'catalog.yml')
        os.chmod(root / 'catalog.yml', 0o600)
        dc = load()
        dc._HOME['path'] = str(home)
        settings = {'catalog_dir': str(root), 'allowed_signers': str(tmp / 'x'), 'home': str(home)}
        report = dc.validate(dc.load_catalog(settings, signature=False), settings)
        self.assertEqual(report.errors, [])
        self.assertEqual([t['id'] for t in data['tasks']], ['merges-laptop-setup', 'merges-claude-skills'])
        self.assertTrue(all('prefetch' not in t for t in data['tasks']))
        self.assertNotIn('elastic', data['settings'])
        self.assertEqual(data['generation'], 1)

    def test_the_role_deploys_it_and_the_doc_names_it(self):
        self.assertIn('delegate-cron-example/catalog.first.yml.example', (ROOT / 'roles/claude/tasks/delegate_cron.yml').read_text())
        self.assertIn('catalog.first.yml.example', (ROOT / 'docs/delegate-cron.md').read_text())


class ExamplesSignAndCheckTests(Base):
    """Each shipped example, copied as an owner would, with its prompts, then signed (a throwaway key) and checked: validate
    alone passed catalogs that `check` refused (an open task naming a personal checkout); `expect` is tied to the prompt below."""
    DIR = ROOT / 'roles/claude/files/delegate-cron-example'
    PROMPTS = ROOT / 'roles/claude/files/lapse-prompts'

    def install_and_check(self, example, edit=None):
        text = (self.DIR / example).read_text()
        data = yaml.safe_load(text)
        (self.env.root / 'prompts').mkdir(exist_ok=True, mode=0o700)
        for t in data['tasks']:
            shutil.copy(self.PROMPTS / Path(t['prompt']).name, self.env.root / t['prompt'])
        for name in data.get('elastic_sha256', {}):
            (self.env.root / 'prompts' / 'elastic').mkdir(exist_ok=True, mode=0o700)
            shutil.copy(self.PROMPTS / name, self.env.root / 'prompts' / 'elastic' / name)
        (self.env.root / 'catalog.yml').write_text(edit(text) if edit else text)
        for path in (self.env.root / 'prompts').rglob('*'):
            os.chmod(path, 0o700 if path.is_dir() else 0o600)
        os.chmod(self.env.root / 'catalog.yml', 0o600)
        code, out, err = self.env.cli('validate')
        self.assertEqual(code, 0, out + err)
        self.env.sign()
        for name, answer in (('checkout_identity', 'o/a'), ('checkout_class', 'personal')):  # the folder is no real clone
            patch = mock.patch.object(self.env.dc, name, lambda *args, answer=answer, **kwargs: answer)
            patch.start()
            self.addCleanup(patch.stop)
        return self.env.cli('check')

    def assert_passes(self, example):
        code, out, err = self.install_and_check(example)
        self.assertNotIn('FAIL', out)
        self.assertIn('PASS  catalog is signed, valid and its prompts match', out)
        self.assertIn('PASS  checkout laptop-setup holds personal data', out)
        self.assertEqual(code, 0, out + err)

    def test_the_full_example_validates_signs_and_passes_check(self):
        self.assert_passes('catalog.yml.example')

    def test_the_first_example_validates_signs_and_passes_check(self):
        self.assert_passes('catalog.first.yml.example')

    def test_an_open_task_that_names_a_checkout_fails_check_so_the_test_can_fail(self):
        code, out, err = self.install_and_check('catalog.first.yml.example',
                                                edit=lambda text: text.replace('content: personal', 'content: open', 1))
        self.assertIn('(open content) names checkout laptop-setup, which holds personal data', out)
        self.assertEqual(code, 1)

    def test_every_example_task_expects_a_verdict_where_its_prompt_asks_for_one(self):
        for example in ('catalog.yml.example', 'catalog.first.yml.example'):
            for t in yaml.safe_load((self.DIR / example).read_text())['tasks']:
                asks = 'VERDICT:' in (self.PROMPTS / Path(t['prompt']).name).read_text()
                self.assertEqual(t['expect'], 'verdict' if asks else 'any', '%s %s' % (example, t['id']))


VARS_FILES = ['default.config.yml', 'group_vars/all/vars.yml', 'roles/dotfiles/defaults/main.yml',
              'roles/claude/defaults/main.yml']
HOME = pwd.getpwuid(os.getuid()).pw_dir
SK_KEY = base64.b64encode(b''.join(struct.pack('>I', len(part)) + part for part in (
    SK.encode(), bytes(range(32)), b'ssh:'))).decode()


def play(out, tasks, vars_=None):
    book = [{'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['min'],
             'vars_files': [str(ROOT / p) for p in VARS_FILES], 'vars': vars_ or {}, 'tasks': tasks}]
    path = Path(out) / ('play-%d.yml' % time.monotonic_ns())
    path.write_text(yaml.safe_dump(book))
    return subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(path)], cwd=str(ROOT),
                          env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'),
                                   ANSIBLE_ROLES_PATH=str(ROOT / 'roles')),
                          capture_output=True, text=True, timeout=300)


class RoleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = Path(tempfile.mkdtemp(prefix='dc-role-')).resolve()
        cls.tasks = yaml.safe_load(TASKS.read_text())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.out, ignore_errors=True)

    def render(self, name, vars_=None):
        dest = self.out / name
        result = play(self.out, [{'ansible.builtin.template': {
            'src': str(ROOT / 'roles/claude/templates' / name), 'dest': str(dest), 'mode': '0644'}}], vars_)
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        return dest.read_text()

    def test_the_chunk_is_wired_into_the_role_and_is_off_by_default(self):
        main = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        hits = [t for t in main if isinstance(t.get('ansible.builtin.include_tasks'), dict)
                and t['ansible.builtin.include_tasks'].get('file') == 'delegate_cron.yml']
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['tags'], ['delegate_cron'])
        self.assertEqual(hits[0]['ansible.builtin.include_tasks']['apply']['tags'], ['delegate_cron'])
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        self.assertIs(defaults['delegate_cron_enabled'], False)
        self.assertIn('delegate_cron_enabled', (ROOT / 'default.config.yml').read_text())

    def test_every_template_and_file_the_tasks_name_exists(self):
        text = TASKS.read_text()
        for name in ('delegate-cron.j2', 'delegate-cron.service', 'delegate-cron.timer', 'delegate-cron.plist.j2'):
            self.assertIn(name, text)
        for rel in ('templates/delegate-cron.j2', 'templates/delegate-cron.service.j2', 'templates/delegate-cron.timer.j2',
                    'templates/delegate-cron.plist.j2', 'files/delegate-cron.py',
                    'files/delegate-cron-example/catalog.yml.example', 'files/lapse-prompts'):
            self.assertTrue((ROOT / 'roles/claude' / rel).exists(), rel)

    def test_the_enable_tasks_ignore_units_that_check_mode_only_reports(self):
        # In `make plan` the unit files are only "would create": enabling a unit that does not exist fails and warns falsely;
        # a skipped enable has no `failed`, so the warning after it stays quiet without a condition of its own
        def named(prefix):
            found = [t for t in self.walk(self.tasks) if t.get('name', '').startswith(prefix)]
            self.assertEqual(len(found), 1, prefix)
            return found[0]
        timer = named('Enable the delegate-cron timer (Linux)')
        watcher = named('Enable the delegate-cron watcher timer (Linux)')
        for enable, registered in ((timer, '_cron_units'), (watcher, '_cron_watch_units')):
            guard = str(enable.get('when'))
            self.assertIn('ansible_check_mode', guard)
            self.assertIn('%s is changed' % registered, guard)

    def test_the_unit_files_tick_every_minute(self):
        timer = self.render('delegate-cron.timer.j2')
        service = self.render('delegate-cron.service.j2')
        self.assertIn('OnUnitActiveSec=60', timer)
        self.assertIn('OnActiveSec=30s', timer)
        self.assertNotIn('Persistent', timer)  # it applies to OnCalendar only: with monotonic timers it would mislead
        self.assertIn('WantedBy=timers.target', timer)
        self.assertIn('Type=oneshot', service)
        self.assertIn('ExecStart=%h/.local/bin/delegate-cron tick', service)
        self.assertIn('TimeoutStartSec=600', service)
        self.assertNotRegex(timer + service, r'(?i)claude|agent-start|vault')

    def test_the_launch_agent_ticks_every_minute(self):
        import plistlib
        result = play(self.out, [{'ansible.builtin.template': {
            'src': str(ROOT / 'roles/claude/templates/delegate-cron.plist.j2'), 'dest': str(self.out / 'x.plist'), 'mode': '0644'}}])
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        plist = plistlib.loads((self.out / 'x.plist').read_bytes())
        self.assertEqual(plist['Label'], 'com.laptop-setup.delegate-cron')
        self.assertEqual(plist['StartInterval'], 60)
        args = plist['ProgramArguments']
        self.assertEqual((args[0], args[-1], len(args)), ('/usr/bin/env', 'tick', 3))  # a system program (macOS alerts otherwise)
        self.assertTrue(args[1].endswith('/.local/bin/delegate-cron'))
        self.assertNotIn('RunAtLoad', plist)

    def test_the_wrapper_renders_and_passes_shellcheck(self):
        text = self.render('delegate-cron.j2')
        self.assertIn('exec "$PY" -I "$LIBEXEC/delegate-cron.py" "$@"', text)
        self.assertIn('/.local/libexec/delegate-cron', text)
        self.assertNotIn('--config', text)
        if shutil.which('shellcheck'):
            check = subprocess.run(['shellcheck', '-s', 'bash', str(self.out / 'delegate-cron.j2')], capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stdout)

    def run_wrapper(self, python_body):
        """Render the wrapper with its PY line pointing at a fake python3; -> the completed process."""
        text = re.sub(r'(?m)^PY=.*$', lambda m: 'PY=%s' % (self.out / 'fake-python3'), self.render('delegate-cron.j2'))
        fake = self.out / 'fake-python3'
        fake.write_text('#!/bin/sh\n' + python_body)
        fake.chmod(0o755)
        wrapper = self.out / 'delegate-cron-wrapped'
        wrapper.write_text(text)
        wrapper.chmod(0o755)
        return subprocess.run([str(wrapper), 'tick'], capture_output=True, text=True, timeout=30,
                              env=dict(os.environ, PATH='/usr/bin:/bin'))

    def test_the_wrapper_names_the_chunk_when_its_python_has_no_pyyaml(self):
        result = self.run_wrapper('case "$*" in *"-I -c import yaml"*) exit 1;; esac\necho started "$@"\n')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('has no PyYAML: run make apply CHUNK=delegate_cron', result.stderr)
        self.assertNotIn('started', result.stdout)

    def test_the_wrapper_starts_the_script_when_its_python_has_pyyaml(self):
        result = self.run_wrapper('case "$*" in *"-I -c import yaml"*) exit 0;; esac\necho started "$@"\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r'started -I .*/delegate-cron\.py tick')

    GOOD = {'delegate_cron_enabled': True, 'delegate_cron_dir': '~/.config/laptop-setup/delegate-cron',
            'agent_swarm_allowed_signers': ['%s %s owner@example' % (SK, SK_KEY)]}
    BAD = [
        ('enabled', {'delegate_cron_enabled': 'maybe'}),
        ('dir relative', {'delegate_cron_dir': 'cron'}),
        ('dir dotdot', {'delegate_cron_dir': '~/a/../b'}),
        ('dir double slash', {'delegate_cron_dir': '/a//b'}),
        ('dir space', {'delegate_cron_dir': '~/a b'}),
        # the catalog folder holds state and logs, and turning the chunk off deletes files in sibling places
        ('dir root', {'delegate_cron_dir': '/'}),
        ('dir home sign', {'delegate_cron_dir': '~'}),
        ('dir home sign slash', {'delegate_cron_dir': '~/'}),
        ('dir home', {'delegate_cron_dir': HOME}),
        ('dir home slash', {'delegate_cron_dir': HOME + '/'}),
        ('dir etc', {'delegate_cron_dir': '/etc'}),
        ('dir etc below', {'delegate_cron_dir': '/etc/delegate-cron/'}),
        ('dir usr below', {'delegate_cron_dir': '/usr/local/share/x'}),
        ('dir var lib', {'delegate_cron_dir': '/var/lib'}),
        ('dir root home itself', {'delegate_cron_dir': '/root'}),
        ('signer software key', {'agent_swarm_allowed_signers': ['ssh-ed25519 %s' % SK_KEY]}),
        ('signer option', {'agent_swarm_allowed_signers': ['no-touch-required %s %s' % (SK, SK_KEY)]}),
        ('signer newline', {'agent_swarm_allowed_signers': ['%s %s a\nx' % (SK, SK_KEY)]}),
        ('signers string', {'agent_swarm_allowed_signers': '%s %s' % (SK, SK_KEY)}),
    ]

    def test_the_guards_refuse_each_bad_setting(self):
        book = []
        cases = ([('good', {}, True), ('dir below var cache', {'delegate_cron_dir': '/var/cache/dc'}, True),
                  ('dir like a system folder', {'delegate_cron_dir': '/etcetera/dc'}, True),
                  ('dir below root home', {'delegate_cron_dir': '/root/.config/laptop-setup/delegate-cron'}, True),
                  ('dir below home', {'delegate_cron_dir': HOME + '/dc'}, True)]
                 + [(name, change, False) for name, change in self.BAD])
        for i, (name, change, passes) in enumerate(cases):
            values = dict(self.GOOD, **change)
            book.append({'name': name, 'block': [
                dict(t, vars=dict(values, **t.get('vars', {}))) for t in self.tasks[:3]] + [
                {'ansible.builtin.copy': {'content': 'x', 'mode': '0600', 'dest': str(self.out / ('passed-%d' % i))}}],
                'rescue': [{'ansible.builtin.meta': 'clear_host_errors'}]})
        result = play(self.out, book)
        self.assertEqual(result.returncode, 0, result.stdout[-3000:] + result.stderr[-3000:])
        for i, (name, _change, passes) in enumerate(cases):
            with self.subTest(case=name):
                self.assertEqual((self.out / ('passed-%d' % i)).exists(), passes)

    def test_the_tasks_write_the_signers_with_the_delegate_cron_principal_and_namespace(self):
        text = TASKS.read_text()
        self.assertIn('delegate-cron namespaces="delegate-cron" {{ key }}', text)
        self.assertNotIn('agent-swarm namespaces', text)
        settings = [t for t in self.walk(self.tasks) if t.get('name') == "Write delegate-cron's settings"][0]
        self.assertEqual(sorted(settings['vars']['_cron_settings']), 
                         ['allowed_signers', 'artifacts_account', 'catalog_dir', 'delegate', 'drive_root', 'home'])
        self.assertIn('.local/bin/delegate"', settings['vars']['_cron_settings']['delegate'] + '"')

    def walk(self, tasks):
        for task in tasks:
            yield task
            for inner in task.get('block', []):
                yield inner

    def test_nothing_in_the_chunk_needs_root_or_a_touch(self):
        text = TASKS.read_text()
        self.assertNotRegex(text, r'become:|sudo:|ssh-keygen|gh_review|vault_')

    def test_the_example_files_are_deployed_and_the_catalog_folder_survives_removal(self):
        text = TASKS.read_text()
        self.assertIn('delegate-cron-example/catalog.yml.example', text)
        self.assertIn('lapse-prompts/', text)
        tail = text.split('- name: Remove delegate-cron when it is off', 1)[1]
        self.assertIn('_cron_libexec', tail)
        self.assertNotIn('_cron_catalog', tail)  # the owner's catalog, state and results are never deleted

    def test_the_burner_is_not_installed_while_delegate_cron_is_on(self):
        burner = yaml.safe_load((ROOT / 'roles/claude/tasks/delegate_lapse_burner.yml').read_text())
        self.assertIn('not (_cron_verified | default(false) | bool)', [t.get('when') for t in burner][3])
        self.assertTrue(any(t.get('vars', {}).get('_launchd_enabled') is False and '_cron_verified' in t.get('when', '')
                            for t in burner))

    def test_the_burner_stays_until_the_catalog_verifies(self):
        # On but unsigned, delegate-cron starts nothing: removing the burner then leaves a lapsing account with no spender
        for name in ('delegate_lapse_burner.yml', 'delegate_cron.yml'):
            text = (ROOT / 'roles/claude/tasks' / name).read_text()
            self.assertIn('delegate_cron_verified.yml', text, name)
            self.assertNotRegex(text, r"burner[^\n]*\n(?:[^\n]*\n){0,6}[^\n]*when: _cron_on\b", name)
        probe = yaml.safe_load((ROOT / 'roles/claude/tasks/delegate_cron_verified.yml').read_text())
        self.assertEqual(probe[0]['ansible.builtin.command']['argv'][-1], 'verify')
        self.assertIs(probe[0]['failed_when'], False)  # a missing command or an unsigned catalog means "not verified", not an error
        self.assertIn('== 0', probe[1]['ansible.builtin.set_fact']['_cron_verified'])


    def test_the_service_lets_a_started_run_outlive_the_tick(self):
        service = self.render('delegate-cron.service.j2')
        self.assertIn('KillMode=process', service)  # the default would kill delegate's background workers with the tick

    def test_the_launch_agent_lets_a_started_run_outlive_the_tick(self):
        import plistlib
        result = play(self.out, [{'ansible.builtin.template': {
            'src': str(ROOT / 'roles/claude/templates/delegate-cron.plist.j2'), 'dest': str(self.out / 'y.plist'), 'mode': '0644'}}])
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        self.assertIs(plistlib.loads((self.out / 'y.plist').read_bytes())['AbandonProcessGroup'], True)

    def test_the_chunk_resolves_in_the_rollout_registry(self):
        config = self.out / 'empty-config.yml'
        config.write_text('')
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/rollout.py'), 'chunk-args', '--config', str(config),
                                 '--no-sudo', '--no-key', 'delegate_cron'], capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--tags common,delegate_cron', result.stdout)
        spec = yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())
        chunk = spec['rollout_catalog']['delegate_cron']
        self.assertIs(chunk['sudo'], False)
        self.assertIs(chunk['secrets'], False)
        self.assertEqual(chunk['requires'], ['packages', 'agents'])

    def burner_removal(self, stub_body):
        """Run the chunk's burner-removal task with a launchctl stub; -> (ansible result, burner plist, other plist, call log)."""
        wrapper = [t for t in self.tasks if t.get('name') == 'Run delegate-cron (macOS)'][0]
        self.assertEqual(wrapper['when'], 'is_macos')
        removal = [t for t in wrapper['block'] if t.get('name', '').startswith('Remove the delegate lapse burner')]
        self.assertEqual(len(removal), 1)
        task_ = dict(removal[0])
        self.assertEqual(task_['when'], '_cron_verified | bool')
        home = self.out / ('home-%d' % time.monotonic_ns())
        agents = home / '.local/share/laptop-setup/launchd'
        agents.mkdir(parents=True)
        burner = agents / 'com.laptop-setup.delegate-lapse-burner.plist'
        burner.write_text('<plist/>')
        keep = agents / 'com.laptop-setup.delegate-cron.plist'
        keep.write_text('<plist/>')
        stubs = home / 'stubs'
        stubs.mkdir()
        log = home / 'launchctl.log'
        (stubs / 'launchctl').write_text('#!/bin/sh\necho "$*" >> %s\n%s' % (log, stub_body))
        os.chmod(stubs / 'launchctl', 0o755)
        include = task_.pop('ansible.builtin.include_tasks')
        self.assertEqual(include, 'launchd_cleanup.yml')
        task_['ansible.builtin.include_tasks'] = {'file': str(ROOT / 'roles/claude/tasks' / include),
                                                  'apply': {'tags': ['delegate_cron']}}
        task_['tags'] = ['delegate_cron']
        book = [{'hosts': 'localhost', 'gather_facts': False, 'tasks': [task_], 'vars': {
            '_cron_on': True, '_cron_verified': True,
            'ansible_facts': {'user_dir': str(home), 'user_uid': '4294967294'}}}]
        (home / 'play.yml').write_text(yaml.safe_dump(book))
        env = dict(os.environ, PATH='%s:%s' % (stubs, os.environ['PATH']), ANSIBLE_NOCOLOR='1',
                   ANSIBLE_ROLES_PATH=str(ROOT / 'roles'), ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', '--tags', 'delegate_cron', str(home / 'play.yml')],
                                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180)
        return result, burner, keep, log

    def test_the_macos_burner_is_removed_under_the_chunks_own_tag(self):
        result, burner, keep, log = self.burner_removal('')
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        self.assertFalse(burner.exists())
        self.assertTrue(keep.exists())
        self.assertIn('bootout gui/4294967294/com.laptop-setup.delegate-lapse-burner', log.read_text())
        self.assertNotIn('delegate-cron.plist', log.read_text())

    def test_a_burner_that_was_never_loaded_is_still_removed_when_bootout_fails(self):
        result, burner, keep, log = self.burner_removal('case "$1" in bootout) exit 3;; print) exit 113;; esac\n')
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        self.assertFalse(burner.exists())

    def test_a_burner_that_is_loaded_and_will_not_unload_stops_the_apply_and_keeps_the_plist(self):
        result, burner, keep, log = self.burner_removal('case "$1" in bootout) exit 5;; esac\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('is still loaded', result.stdout)
        self.assertTrue(burner.exists())

    def test_a_burner_whose_loaded_state_cannot_be_read_stops_the_apply_and_keeps_the_plist(self):
        result, burner, keep, log = self.burner_removal('case "$1" in bootout) exit 5;; print) exit 1;; esac\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('is still loaded', result.stdout)
        self.assertTrue(burner.exists())


if __name__ == '__main__':
    unittest.main()
