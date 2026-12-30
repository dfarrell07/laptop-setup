#!/usr/bin/env python3
"""Tests for scripts/yubikey-sync.py (make yubikey-sync): stubbed make, ykman, age-plugin-yubikey and gh, a temporary home.

No YubiKey, PIN, touch, network or real make target is used. The check runs for real (a scratch copy of
scripts/yubikey-check.py) against stub tools whose answers come from files, so a fake fix is a file change and the re-check
sees it. Every run of the check has PATH set to the stub directory alone and YUBIKEY_CHECK_NO_BREW=1 (the one real-recipe test
puts the stubs first). The walk is driven in-process with a fake runner and scripted answers; "plugging" a key in or out is a
change to the stub's serial list made when the matching prompt is answered. One test drives the real script on a
pseudo-terminal with a stub make.
"""
import importlib.util
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / 'scripts'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CHECKTEST = load('test_yubikey_check', SCRIPTS / 'test-yubikey-check.py')
REC, BLOB_A, BLOB_B, BLOB_S, NAMES = CHECKTEST.REC, CHECKTEST.BLOB_A, CHECKTEST.BLOB_B, CHECKTEST.BLOB_S, CHECKTEST.NAMES
BLOB_X = 'AAAAC3NzaC1lZDI1NTE5AAAAIXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX'
SENTINEL_PIN = 'SENTINEL-PIN-8675309'
PIN_OK = 'PIN: 8 attempt(s) remaining'
BOTH = '111\n222\n'

# builtin-only shell: print a state file ($1) line by line
SHOW = 'show() { while IFS= read -r l || [ -n "$l" ]; do printf "%s\\n" "$l"; done < "$1"; }'
YKMAN = f'''{SHOW}
if [ "$1 $2" = "list --serials" ]; then show "$STATE/serials"; exit 0; fi
[ "$1" = --device ] || exit 1
case "$3" in
  info) printf '%s\\n' 'Device type: YubiKey 5C NFC' 'Firmware version: 5.7.4';;
  fido) show "$STATE/pin-$2";;
  otp) printf 'Slot 2: %s\\n' programmed;;
  *) exit 1;;
esac'''
AGE = f'{SHOW}\nshow "$STATE/age"'
GH = f'''{SHOW}
case "$*" in
  *user/keys*) show "$STATE/gh-keys";;
  *user/ssh_signing_keys*) show "$STATE/gh-signing";;
  *) exit 1;;
esac'''
# a stub make for the pseudo-terminal test: reads a PIN with echo off, never prints it, runs the target's effect file
MAKE = f'''#!{sys.executable}
import os, runpy, sys, termios
state = os.environ['STATE']
seen = ' '.join(k + '=' + ('set' if k in os.environ else 'unset') for k in ('MAKEFLAGS', 'MAKEFILES', 'GNUMAKEFLAGS', 'MAKELEVEL'))
seen += ' sync=' + os.environ.get('YUBIKEY_SYNC', '') + ' serial=' + os.environ.get('YUBIKEY_SYNC_SERIAL', '')
with open(state + '/make.log', 'a') as log:
    log.write(' '.join(sys.argv[1:]) + ' | ' + seen + '\\n')
if sys.argv[1] == 'ssh-keys':
    fd = 0
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[3] &= ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSADRAIN, new)
    sys.stdout.write('Enter the PIN: ')
    sys.stdout.flush()
    pin = sys.stdin.readline().strip()
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
    sys.stdout.write('\\nthe stub received a PIN of %d characters\\n' % len(pin))
    with open(state + '/pin-length', 'w') as f:
        f.write(str(len(pin)))
effect = state + '/effect-' + sys.argv[1] + '.py'
if os.path.exists(effect):
    runpy.run_path(effect)
sys.exit(int(open(state + '/rc').read()) if os.path.exists(state + '/rc') else 0)
'''


def run_tty(cmd, env, timeout=30, cwd=None):
    """(exit code, output) of cmd with a pseudo-terminal as stdin, stdout and stderr (cwd: its working directory)."""
    master, slave = pty.openpty()
    proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True, cwd=cwd)
    os.close(slave)
    out = bytearray()
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out.extend(chunk)
            elif proc.poll() is not None:
                break
        # EOF or EIO only says the slave was closed: a child may close it just before it exits, so wait for it until the
        # deadline and kill it only then
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
        return proc.wait(timeout=5), out.decode(errors='replace')
    finally:
        os.close(master)


class World:
    """Two keys (111, 222) and a home, with stub tools reading their answers from files."""

    def __init__(self, test):
        self.tmp = Path(tempfile.mkdtemp())
        test.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / 'home'
        (self.home / '.ssh').mkdir(parents=True)
        (self.home / '.config/git').mkdir(parents=True)
        self.bin, self.state = self.tmp / 'bin', self.tmp / 'state'
        self.bin.mkdir()
        self.state.mkdir()
        # a scratch checkout, so this repository's own chrome-bookmarks/recipients is not read
        self.repo = self.tmp / 'repo'
        (self.repo / 'scripts').mkdir(parents=True)
        for name in ('yubikey-check.py', 'yubikey-sync.py'):
            shutil.copy(SCRIPTS / name, self.repo / 'scripts' / name)
        self.config = self.tmp / 'config.yml'
        self.config.write_text('')
        self.proc = self.tmp / 'proc'
        self.proc.mkdir()
        self.process('1', 'systemd')
        for name, body in (('ykman', YKMAN), ('age-plugin-yubikey', AGE), ('gh', GH)):
            tool = self.bin / name
            tool.write_text(f'#!/bin/sh\n{body}\n')
            tool.chmod(0o755)
        self.files = []
        self.good()

    def process(self, pid, comm):
        (self.proc / pid).mkdir()
        (self.proc / pid / 'comm').write_text(comm + '\n')

    def put(self, name, text):
        (self.state / name).write_text(text)

    def plug(self, text):
        self.put('serials', text)

    def age(self, recs):
        lines = []
        for serial, recipients in recs.items():
            for r in recipients:
                lines += [f'# Serial: {serial}, Slot: 1', r, '']
        self.put('age', '\n'.join(lines) + '\n')

    def gh(self, keys, signing):
        for name, blobs in (('gh-keys', keys), ('gh-signing', signing)):
            self.put(name, ''.join(f'sk-ssh-ed25519@openssh.com {b}\n' for b in blobs))

    def ssh(self, name, serial, blob):
        (self.home / '.ssh' / f'{name}.pub').write_text(f'sk-ssh-ed25519@openssh.com {blob} yubikey-{serial}\n')

    def recipients(self, name, serials):
        d = self.home / 'src' / 'o' / name
        d.mkdir(parents=True, exist_ok=True)
        (d / 'recipients').write_text(''.join(f'{REC[s]}\n' for s in serials))
        self.files = [f for f in self.files if f != str(d / 'recipients')] + [str(d / 'recipients')]

    def swarm(self, *blobs):
        self.config.write_text('agent_swarm_allowed_signers:\n' + ''.join(f'  - "sk-ssh-ed25519@openssh.com {b} k"\n' for b in blobs))

    def good(self):
        """Both keys equal on every row; 111 holds the signing key."""
        self.plug(BOTH)
        self.put('pin-111', PIN_OK + '\n')
        self.put('pin-222', PIN_OK + '\n')
        self.age({'111': [REC['111']], '222': [REC['222']]})
        self.files = []
        for name in NAMES:
            self.recipients(name, ['111', '222'])
        self.ssh('id_ed25519_sk', '111', BLOB_A)
        self.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.ssh('id_ed25519_sk_signing', '111', BLOB_S)
        self.gh([BLOB_A, BLOB_B], [BLOB_S])
        (self.home / '.config/git/allowed_signers').write_text(f'me namespaces="git" sk-ssh-ed25519@openssh.com {BLOB_S}\n')
        self.swarm(BLOB_A, BLOB_B)

    def env(self, **extra):
        return {'PATH': str(self.bin), 'HOME': str(self.home), 'STATE': str(self.state), 'YUBIKEY_CHECK_NO_BREW': '1',
                'YUBIKEY_CHECK_PLATFORM': 'linux', 'YUBIKEY_CHECK_PROC_DIR': str(self.proc),
                'YUBIKEY_SYNC_RECIPIENTS': ':'.join(self.files), **extra}

    def argv(self, *args):
        return [sys.executable, '-I', str(self.repo / 'scripts/yubikey-sync.py'), '--home', str(self.home),
                '--config', str(self.config), *args]


class Base(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.sync = load('yubikey_sync', self.w.repo / 'scripts/yubikey-sync.py')
        self.check = load('yubikey_check', self.w.repo / 'scripts/yubikey-check.py')
        self.calls, self.lines, self.prompts, self.events, self.extras = [], [], [], [], []
        self.answers = []
        self.fixes = {}
        self.rc = {}
        self.sim_plugging = True  # answering the unplug/plug-back prompts changes the stub's serial list

    # in-process walk -----------------------------------------------------------------------------------------------

    def runner(self, argv, extra=None):
        self.calls.append(argv)
        self.extras.append(extra)
        self.events.append('run')
        fix = self.fixes.get(tuple(argv))
        if fix:
            fix()
        return self.rc.get(tuple(argv), 0)

    def ask(self, prompt):
        self.prompts.append(prompt)
        self.events.append('ask:' + prompt.split()[0])
        if self.sim_plugging and prompt.startswith('Unplug every key but'):
            self.w.plug(prompt.split('but ')[1].split(',')[0] + '\n')
        elif self.sim_plugging and prompt.startswith('Plug the other key(s) back in'):
            self.w.plug(BOTH)
        return self.answers.pop(0) if self.answers else 'q'

    def sync_run(self, *args, tty=True, answers=(), busy=False):
        self.answers = list(answers)
        parsed = self.sync.parse(['--home', str(self.w.home), '--config', str(self.w.config), *args])

        def agents():
            self.events.append('busy-check')
            return busy

        with mock.patch.dict(os.environ, self.w.env(), clear=True), \
                mock.patch.object(self.sync, 'CHECK', self.w.repo / 'scripts/yubikey-check.py'), \
                mock.patch.object(self.check, 'agents_running', side_effect=agents):
            code = self.sync.Sync(parsed, runner=self.runner, ask=self.ask, tty=lambda: tty, out=self.lines.append,
                                  check=self.check).run()
        return code, '\n'.join(self.lines)

    def commands(self):
        return [shlex.join(c) for c in self.calls]

    # fixtures -------------------------------------------------------------------------------------------------------

    def data(self, details=None, **rows):
        """The check's JSON for two keys: rows given as row=(status111, status222); every other row the check always emits is
        yes on both keys (hardware: info). A NO cell gets details[row], else the fido-pin text "PIN not set". differ and
        unchecked come from the check's own compare, not from this script's."""
        details = details or {}
        given = {row.replace('__', ':'): v for row, v in rows.items()}
        out = {}
        for name in (*self.sync.MANDATORY_ROWS, *given):
            a, b = given.get(name, ('info', 'info') if name == 'hardware' else ('yes', 'yes'))
            detail = details.get(name, 'PIN not set' if name == 'fido-pin' else '')
            out[name] = {s: {'status': st, 'detail': detail if st == 'NO' else ''} for s, st in (('111', a), ('222', b))}
        tupled = {r: {s: (c['status'], c['detail']) for s, c in v.items()} for r, v in out.items()}
        problems, unchecked = self.check.compare(tupled, ['111', '222'])
        return {'serials': ['111', '222'], 'rows': out, 'differ': list(problems), 'unchecked': unchecked}

    def plan(self, details=None, **rows):
        with mock.patch.dict(os.environ, self.w.env(), clear=True):  # github_uploads asks the stub gh, never a real one
            return self.sync.build_plan(self.data(details, **rows), self.check, self.w.home)

    def names(self, plan):
        return [(' '.join(s.argv) if s.argv else 'manual', s.serials) for s in plan]


class Plan(Base):
    def test_each_row_type_maps_to_its_make_target_and_key(self):
        cases = {
            'ssh-sk': ('make ssh-keys', ['222']),
            'github-auth': ('make github-ssh-keys', ['222']), 'github-signing': ('make github-ssh-keys', ['222']),
            'piv-age': ('make vault-add-key', ['222']), 'recipients__laptop-secrets': ('make vault-add-key', ['222']),
            'recipients__chrome-bookmarks': ('make chrome-bookmarks-keys SERIAL=222', ['222']),
            'recipients__health': ('manual', ['222']), 'recipients__house': ('manual', ['222']),
            'otp-slot2': ('manual', ['222']),
        }
        for row, expected in cases.items():
            self.assertEqual(self.names(self.plan(**{row: ('yes', 'NO')})), [expected], row)
        self.assertEqual(self.names(self.plan(**{'git-signers': ('NO', 'n/a')})),
                         [('make vault-signing-key', ['111']), ('make ssh dotfiles', ['111'])])

    def test_a_fido_pin_is_set_by_ssh_keys_only_when_it_is_not_set_and_the_key_has_no_ssh_file(self):
        both = self.plan(**{'fido-pin': ('yes', 'NO'), 'ssh-sk': ('yes', 'NO')})
        self.assertEqual([(s.argv, s.rows) for s in both], [(['make', 'ssh-keys'], ['fido-pin', 'ssh-sk'])])
        for row, detail, command in (('PIN not set', 'file', 'fido access change-pin'),
                                     ('PIN is temporarily blocked.', 'blocked', 'fido reset'), ('PIN is blocked', 'dead', 'fido reset'),
                                     ('0 attempt(s) remaining', 'zero', 'fido reset'),
                                     ('NOTE: The FIDO PIN is disabled and must be changed before it can be used!', 'changed',
                                      'fido access change-pin')):
            (step,) = self.plan({'fido-pin': row}, **{'fido-pin': ('yes', 'NO'), 'ssh-sk': ('yes', 'yes')})
            self.assertIsNone(step.argv, detail)
            self.assertIn(f'ykman --device 222 {command}', step.text)
            if command == 'fido reset':  # a blocked PIN cannot be changed: the text says what the reset costs
                self.assertIn('wipes ALL of its FIDO2 credentials', step.text)
                self.assertIn('only a block that stays needs', step.text)  # a re-insert and a new reading come first
                self.assertIn('fido info', step.text)
                self.assertNotIn('change-pin', step.text)
        # blocked PIN and no key file: the manual PIN step, and ssh-keys still runs for the missing file
        steps = self.plan({'fido-pin': 'PIN is blocked'}, **{'fido-pin': ('yes', 'NO'), 'ssh-sk': ('yes', 'NO')})
        self.assertEqual([(s.argv, s.rows) for s in steps if s.argv is not None], [(['make', 'ssh-keys'], ['ssh-sk'])])
        self.assertEqual(len([s for s in steps if s.argv is None]), 1)
        # a PIN the check could not read (? for "PIN: Blocked" or an inline "must be changed") is not known to be usable either
        steps = self.plan(**{'fido-pin': ('yes', '?'), 'ssh-sk': ('yes', 'NO')})
        self.assertEqual([s.id for s in steps], [('manual', 'fido-pin', '222'), ('ssh-keys', '222')])
        self.assertIn('blocked until the FIDO2 PIN of key 222 is usable', '\n'.join(steps[1].describe()))

    def test_a_signing_key_held_by_a_key_outside_the_selected_ones_makes_the_github_step_manual(self):
        self.w.gh([BLOB_A], [])  # github-auth differs for 222; the signing key is not on GitHub either
        self.w.ssh('id_ed25519_sk_signing', '333', BLOB_S)  # held by a key that is not among 111/222
        (step,) = self.plan(**{'github-auth': ('yes', 'NO')})
        self.assertIsNone(step.argv)
        self.assertIn('id_ed25519_sk_signing.pub', step.text)
        # on GitHub already: nothing outside goes up
        self.w.gh([BLOB_A], [BLOB_S])
        (step,) = self.plan(**{'github-auth': ('yes', 'NO')})
        self.assertEqual(step.argv, ['make', 'github-ssh-keys'])
        # held by a selected key, not on GitHub: the step adds it and says so
        self.w.ssh('id_ed25519_sk_signing', '111', BLOB_S)
        self.w.gh([BLOB_A], [])
        (step,) = self.plan(**{'github-auth': ('yes', 'NO'), 'github-signing': ('NO', 'n/a')})
        self.assertEqual(step.argv, ['make', 'github-ssh-keys'])
        self.assertIn('as a signing key', '\n'.join(step.describe()))
        # a holder nobody can name is not a selected key either
        self.w.ssh('id_ed25519_sk_signing', '111', BLOB_S)
        (self.w.home / '.ssh/id_ed25519_sk_signing.pub').write_text(f'sk-ssh-ed25519@openssh.com {BLOB_S} nobody\n')
        (step,) = self.plan(**{'github-auth': ('yes', 'NO')})
        self.assertIsNone(step.argv)

    def test_the_adds_list_names_the_signing_key_when_githubs_signing_list_cannot_be_read(self):
        self.w.gh([BLOB_A], [])
        self.w.ssh('id_ed25519_sk_signing', '111', BLOB_S)
        (self.w.state / 'gh-signing').unlink()  # gh cannot say: the github-signing cell reads "?"
        (step,) = self.plan(**{'github-auth': ('yes', 'NO'), 'github-signing': ('?', 'n/a')})
        self.assertEqual(step.argv, ['make', 'github-ssh-keys'])
        self.assertIn('id_ed25519_sk_signing.pub as a signing key if GitHub lacks it (key 111)', '\n'.join(step.describe()))
        # readable and listed: no signing line
        self.w.gh([BLOB_A], [BLOB_S])
        (step,) = self.plan(**{'github-auth': ('yes', 'NO')})
        self.assertNotIn('signing key', '\n'.join(step.describe()))

    def test_a_blocked_pin_with_no_key_file_gets_a_manual_step_first_and_the_ssh_keys_step_says_it_waits(self):
        steps = self.plan({'fido-pin': 'PIN is temporarily blocked.'}, **{'fido-pin': ('yes', 'NO'), 'ssh-sk': ('yes', 'NO')})
        self.assertEqual([s.id for s in steps], [('manual', 'fido-pin', '222'), ('ssh-keys', '222')])
        self.assertIn('blocked until the FIDO2 PIN of key 222 is usable', '\n'.join(steps[1].describe()))

    def test_the_ssh_keys_step_says_how_to_run_it_and_to_decline_the_github_offer(self):
        (step,) = self.plan(**{'ssh-sk': ('yes', 'NO')})
        text = '\n'.join(step.describe())
        self.assertIn('needs exactly key 222 plugged in', text)
        self.assertIn('it makes no GitHub upload offer here', text)
        self.assertEqual(step.plug, 'only')
        self.assertFalse(step.card)

    def test_age_steps_are_card_steps_that_need_all_keys_and_vault_add_key_never_asks_for_only_one_key(self):
        for row in ('piv-age', 'recipients__chrome-bookmarks'):
            (step,) = self.plan(**{row: ('yes', 'NO')})
            self.assertEqual((step.plug, step.card), ('all', True), row)
            self.assertNotIn('only', '\n'.join(step.describe()).replace('exactly the keys named', ''))
        signing = self.plan(**{'git-signers': ('NO', 'n/a')})
        self.assertEqual([(s.card, s.plug, s.touches) for s in signing], [(True, 'all', 'up to 2')] * 2)
        (add,) = self.plan(**{'piv-age': ('yes', 'NO')})
        self.assertIn('keep every key plugged in', '\n'.join(add.describe()))

    def test_vault_add_key_steps_follow_the_order_the_script_picks_its_key(self):
        # an age slot whose recipient is not listed comes first, then keys without a slot, each by lowest serial
        plan = self.plan(**{'piv-age': ('NO', 'yes'), 'recipients__laptop-secrets': ('NO', 'NO')})
        self.assertEqual([s.serials for s in plan], [['222'], ['111']])
        plan = self.plan(**{'piv-age': ('NO', 'NO')})
        self.assertEqual([s.serials for s in plan], [['111'], ['222']])

    def test_the_fleet_sign_row_is_gated_by_a_typed_name_and_setup_yubikeys_is_never_run(self):
        (fleet,) = self.plan(**{'fleet-signer': ('yes', 'NO')})
        self.assertEqual(fleet.argv, ['make', 'fleet-sign', f'KEY={self.w.home}/.ssh/id_ed25519_sk_backup.pub'])
        self.assertEqual((fleet.typed, fleet.touches), ('fleet-signer', '2'))
        (setup,) = self.plan(**{'otp-slot2': ('yes', 'NO')})
        self.assertIsNone(setup.argv)
        self.assertIsNone(setup.typed)
        self.assertIn('make setup-yubikeys', setup.text)
        self.assertIn('prints the derived vault password', setup.text)
        (plain,) = self.plan(**{'github-auth': ('yes', 'NO')})
        self.assertIsNone(plain.typed)

    def test_fleet_sign_without_a_key_file_is_shown_not_run(self):
        (self.w.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
        (step,) = self.plan(**{'fleet-signer': ('yes', 'NO')})
        self.assertIsNone(step.argv)
        self.assertIn('make ssh-keys first', step.text)

    def test_a_key_path_with_characters_make_could_misread_is_shown_not_run(self):
        data = self.data(**{'fleet-signer': ('yes', 'NO')})
        home = Path('/h/a b$(x)')
        check = types.SimpleNamespace(auth_key_files=lambda h: [h / '.ssh/id_ed25519_sk.pub'], ssh_stub=lambda *a: 'line',
                                      fix_for=lambda r: '')
        (step,) = self.sync.build_plan(data, check, home)
        self.assertIsNone(step.argv)
        self.assertIn('will not pass', step.text)
        self.assertTrue(self.sync.SAFE_PATH.fullmatch('/home/dfarrell/.ssh/id_ed25519_sk.pub'))
        for bad in ('/a b/k.pub', '/a$b/k.pub', '/a;b', '/a`b`', '/a\nb', '/a"b', "/a'b", ''):
            self.assertFalse(self.sync.SAFE_PATH.fullmatch(bad), bad)

    def test_a_non_digit_serial_in_the_data_builds_no_step(self):
        data = self.data(**{'recipients__chrome-bookmarks': ('yes', 'NO')})
        data['serials'] = ['111', '2 2']
        self.assertEqual(self.sync.build_plan(data, self.check, self.w.home), [])

    def test_rows_that_are_yes_na_or_unchecked_are_skipped(self):
        data = self.data(**{'fido-pin': ('yes', 'yes'), 'git-signers': ('yes', 'n/a'), 'github-auth': ('?', 'yes'),
                            'piv-age': ('yes', '?')})
        data['differ'] = list(data['rows'])  # even when a caller lists them, only a NO makes a step
        self.assertEqual(self.sync.build_plan(data, self.check, self.w.home), [])

    def test_rows_fixed_by_one_target_share_one_step_and_a_key_gets_its_own(self):
        plan = self.plan(**{'fido-pin': ('NO', 'NO'), 'ssh-sk': ('NO', 'NO'), 'github-auth': ('NO', 'NO'),
                            'github-signing': ('NO', 'n/a'), 'piv-age': ('NO', 'yes')})
        shape = [(s.argv[1], s.serials, s.rows) for s in plan]
        self.assertEqual(shape, [('ssh-keys', ['111'], ['fido-pin', 'ssh-sk']), ('ssh-keys', ['222'], ['fido-pin', 'ssh-sk']),
                                 ('github-ssh-keys', ['111', '222'], ['github-auth', 'github-signing']),
                                 ('vault-add-key', ['111'], ['piv-age'])])

    def test_order_follows_the_dependencies(self):
        everything = {r: ('NO', 'NO') for r in ('fido-pin', 'ssh-sk', 'github-auth', 'github-signing', 'git-signers', 'piv-age',
                                                'recipients__laptop-secrets', 'recipients__chrome-bookmarks', 'recipients__health',
                                                'fleet-signer', 'otp-slot2')}
        order = [s.argv[1] if s.argv else 'manual' for s in self.plan(**everything)]
        for earlier, later in (('ssh-keys', 'github-ssh-keys'), ('github-ssh-keys', 'vault-signing-key'),
                               ('vault-signing-key', 'ssh'), ('ssh', 'vault-add-key'), ('vault-add-key', 'chrome-bookmarks-keys'),
                               ('chrome-bookmarks-keys', 'manual')):
            self.assertLess(order.index(earlier), order.index(later), order)

    def test_the_github_step_lists_what_it_would_add_and_refuses_a_key_outside_the_named_ones(self):
        self.w.gh([BLOB_A], [])
        (self.w.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        (step,) = self.plan(**{'github-auth': ('yes', 'NO'), 'github-signing': ('NO', 'n/a')})
        text = '\n'.join(step.describe())
        self.assertIn(f'adds {self.w.home}/.ssh/id_ed25519_sk_backup.pub to GitHub as an authentication key (key 222)', text)
        self.assertIn(f'adds {self.w.home}/.ssh/id_ed25519_sk_signing.pub as a signing key', text)
        self.assertIn('every local key file GitHub lacks', text)
        # a file no named key explains, which GitHub lacks, would go up too: the step is only shown
        self.w.ssh('id_ed25519_sk_backup2', '333', BLOB_X)
        (step,) = self.plan(**{'github-auth': ('yes', 'NO')})
        self.assertIsNone(step.argv)
        self.assertIn('id_ed25519_sk_backup2.pub', step.text)
        # the same file already on GitHub: nothing extra goes up
        self.w.gh([BLOB_A, BLOB_X], [])
        (step,) = self.plan(**{'github-auth': ('yes', 'NO')})
        self.assertEqual(step.argv, ['make', 'github-ssh-keys'])
        # gh that cannot answer: the unknown file is assumed to go up
        (self.w.bin / 'gh').write_text('#!/bin/sh\nexit 1\n')
        (step,) = self.plan(**{'github-auth': ('yes', 'NO')})
        self.assertIsNone(step.argv)

    def test_the_plan_names_the_touches_of_every_step(self):
        code, text = self.sync_run()
        self.assertEqual(code, 0)  # no difference: nothing to say about touches yet
        self.w.put('pin-222', 'PIN: Not set\n')
        (self.w.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
        self.w.gh([BLOB_A], [BLOB_S])
        code, text = self.sync_run()
        self.assertEqual(code, 1)
        self.assertIn('touches: 1', text)
        self.assertIn('touches counted above:', text)
        self.assertIn('Plan only: nothing was run', text)


class Validation(Base):
    """The check's answer is validated before anything is planned: a wrong shape is exit 2 (unreadable), never a traceback."""

    def good_data(self):
        return self.data(**{'github-auth': ('yes', 'NO')})

    def answer(self, payload, code, stdout=None):
        import json
        out = json.dumps(payload) if stdout is None else stdout
        done = subprocess.CompletedProcess([], code, stdout=out, stderr='')
        parsed = self.sync.parse(['--home', str(self.w.home)])
        sync = self.sync.Sync(parsed, runner=self.runner, ask=self.ask, tty=lambda: True, out=self.lines.append, check=self.check)
        with mock.patch.object(self.sync.subprocess, 'run', return_value=done), mock.patch('sys.stderr'):
            return sync.run_check(), sync

    def test_a_well_formed_answer_is_accepted(self):
        (code, data), _ = self.answer(self.good_data(), 1)
        self.assertEqual(code, 1)
        self.assertEqual(data['serials'], ['111', '222'])

    def test_every_wrong_shape_is_exit_two_not_a_crash(self):
        good = self.good_data()

        def mutate(fn):
            d = self.good_data()
            fn(d)
            return d

        bad = {
            'a list': [], 'a string': 'x', 'an empty object': {}, 'no rows': {'serials': ['111', '222']},
            'no serials': {'rows': good['rows'], 'differ': [], 'unchecked': []},
            'rows is a list': mutate(lambda d: d.update(rows=[])),
            'a bad serial': mutate(lambda d: d.update(serials=['111', '22x'])),
            'a unicode digit serial': mutate(lambda d: d.update(serials=['111', '٢٢٢'])),
            'one serial': mutate(lambda d: d.update(serials=['111'])),
            'a duplicate serial': mutate(lambda d: d.update(serials=['111', '111'])),
            'a serial that is a number': mutate(lambda d: d.update(serials=[111, 222])),
            'an unknown row': mutate(lambda d: d['rows'].update({'rm -rf': d['rows']['github-auth']})),
            'an unknown status': mutate(lambda d: d['rows']['github-auth']['222'].update(status='MAYBE')),
            'a status that is a list': mutate(lambda d: d['rows']['github-auth']['222'].update(status=['NO'])),
            'a cell for a missing key': mutate(lambda d: d['rows']['github-auth'].pop('222')),
            'a cell for another key': mutate(lambda d: d['rows']['github-auth'].update({'333': d['rows']['github-auth']['111']})),
            'a cell that is a string': mutate(lambda d: d['rows']['github-auth'].update({'222': 'NO'})),
            'differ names an unknown row': mutate(lambda d: d.update(differ=['nope'])),
            'differ names a row with no NO': mutate(lambda d: d.update(differ=['github-auth', 'fido-pin'])),
            'rows missing but listed in differ': mutate(lambda d: d['rows'].pop('fido-pin')),
            'unchecked names a row with no ?': mutate(lambda d: d.update(unchecked=['github-auth'])),
            'differ is not a list': mutate(lambda d: d.update(differ='github-auth')),
            'unchecked is missing': mutate(lambda d: d.pop('unchecked')),
        }
        for name, payload in bad.items():
            (code, data), _ = self.answer(payload, 1)
            self.assertEqual((code, data), (2, None), name)

    def test_the_mandatory_rows_are_required_and_both_summaries_are_derived_by_the_checks_rules(self):
        good = self.good_data()
        only_hardware = {'serials': ['111', '222'], 'differ': [], 'unchecked': [],
                         'rows': {'hardware': {s: {'status': 'info', 'detail': ''} for s in ('111', '222')}}}
        self.assertEqual(self.answer(only_hardware, 0)[0], (2, None))
        for row in self.sync.MANDATORY_ROWS:
            d = self.good_data()
            d['rows'].pop(row)
            d['differ'] = [r for r in d['differ'] if r != row]
            self.assertEqual(self.answer(d, 1)[0], (2, None), row)
        # exit 0 and empty summaries with a required NO cell, or a ? cell, are not believed
        d = self.data(**{'github-auth': ('yes', 'NO')})
        d['differ'] = []
        self.assertEqual(self.answer(d, 0)[0], (2, None))
        d = self.data(**{'github-auth': ('yes', '?')})
        d['unchecked'] = []
        self.assertEqual(self.answer(d, 0)[0], (2, None))
        # a summary that names the wrong rows, or leaves one out, is not believed either
        d = self.data(**{'github-auth': ('yes', 'NO'), 'ssh-sk': ('NO', 'yes')})
        d['differ'] = ['github-auth']
        self.assertEqual(self.answer(d, 1)[0], (2, None))
        d['differ'] = ['github-auth', 'ssh-sk', 'fido-pin']
        self.assertEqual(self.answer(d, 1)[0], (2, None))
        # the check's own rule for an optional row: all keys without it is not a problem; one without it is
        d = self.data(**{'otp-slot2': ('NO', 'NO')})
        self.assertEqual((d['differ'], self.answer(d, 0)[0][0]), ([], 0))
        d = self.data(**{'otp-slot2': ('NO', 'yes')})
        self.assertEqual((d['differ'], self.answer(d, 1)[0][0]), (['otp-slot2'], 1))
        # the chrome-bookmarks row is only there when its file exists
        d = self.data(**{'recipients__chrome-bookmarks': ('yes', 'NO')})
        self.assertEqual(self.answer(d, 1)[0][0], 1)

    def test_derive_agrees_with_the_checks_own_compare_for_every_cell_combination(self):
        statuses = ('yes', 'NO', '?', 'n/a')
        for row in ('github-auth', 'otp-slot2'):
            for a in statuses:
                for b in statuses:
                    d = self.data(**{row: (a, b)})
                    tupled = {r: {s: (c['status'], c['detail']) for s, c in v.items()} for r, v in d['rows'].items()}
                    problems, unchecked = self.check.compare(tupled, ['111', '222'])
                    self.assertEqual(self.sync.derive(d['rows'], ['111', '222']), (list(problems), unchecked), (row, a, b))

    def test_the_exit_status_must_match_the_content(self):
        good = self.good_data()
        for code in (0, 2):
            self.assertEqual(self.answer(good, code)[0], (2, None), code)  # a difference with exit 0 or 2
        clean = self.data(**{'github-auth': ('yes', 'yes')})
        for code in (1, 2):
            self.assertEqual(self.answer(clean, code)[0], (2, None), code)
        self.assertEqual(self.answer(clean, 0)[0][0], 0)
        unchecked = self.data(**{'github-auth': ('yes', '?')})
        unchecked['unchecked'] = ['github-auth']
        self.assertEqual(self.answer(unchecked, 2)[0][0], 2)
        for code in (0, 1):
            self.assertEqual(self.answer(unchecked, code)[0], (2, None), code)

    def test_no_output_or_not_json_or_a_strange_exit_status_is_exit_two_and_three_is_usage(self):
        self.assertEqual(self.answer(None, 1, stdout='')[0], (2, None))
        self.assertEqual(self.answer(None, 0, stdout='not json')[0], (2, None))
        self.assertEqual(self.answer(self.good_data(), 7)[0], (2, None))
        self.assertEqual(self.answer(None, 3, stdout='')[0], (3, None))

    def test_run_maps_an_unreadable_answer_to_two_and_runs_nothing(self):
        for payload in ([], {'differ': ['fido-pin']}, {'serials': ['1', '2'], 'rows': {}, 'differ': ['x']}):
            self.lines.clear()
            (code, data), sync = self.answer(payload, 1)
            with mock.patch.object(sync, 'run_check', return_value=(code, data)):
                self.assertEqual(sync.run(), 2)
        self.assertEqual(self.calls, [])

    def test_a_recheck_must_name_exactly_the_pinned_keys(self):
        other = self.good_data()
        other['serials'] = ['111', '333']
        for row in other['rows'].values():
            row['333'] = row.pop('222')
        other['differ'] = []
        for row in other['rows'].values():
            for cell in row.values():
                cell['status'] = 'yes'
        (code, data), sync = self.answer(other, 0)
        self.assertEqual((code, data), (0, other))  # unpinned: whatever the check was asked about
        done = subprocess.CompletedProcess([], 0, stdout=__import__('json').dumps(other), stderr='')
        with mock.patch.object(self.sync.subprocess, 'run', return_value=done) as run, mock.patch('sys.stderr'):
            self.assertEqual(sync.run_check(['111', '222']), (3, None))
            self.assertEqual(run.call_args[0][0][-2:], ['111', '222'])  # the pinned serials are what the check is asked about


class Walk(Base):
    def broken(self):
        """Key 222 has no FIDO2 PIN and no SSH key file: ssh-keys, then github-ssh-keys fix it."""
        self.w.put('pin-222', 'PIN: Not set\n')
        (self.w.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
        self.w.gh([BLOB_A], [BLOB_S])
        self.fixes[('make', 'ssh-keys')] = lambda: (self.w.put('pin-222', PIN_OK + '\n'),
                                                    self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B))
        self.fixes[('make', 'github-ssh-keys')] = lambda: self.w.gh([BLOB_A, BLOB_B], [BLOB_S])

    def test_nothing_to_do_exits_zero_and_runs_nothing(self):
        code, text = self.sync_run()
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn('nothing to do', text)
        code, text = self.sync_run('--apply')
        self.assertEqual((code, self.calls), (0, []))

    def test_the_plan_alone_exits_one_and_runs_nothing(self):
        self.broken()
        code, text = self.sync_run()
        self.assertEqual((code, self.calls, self.prompts), (1, [], []))
        self.assertIn('make ssh-keys', text)
        self.assertIn('make github-ssh-keys', text)
        self.assertIn('needs exactly key 222 plugged in', text)

    def test_apply_walks_the_steps_rechecks_each_and_a_second_run_has_nothing_to_do(self):
        self.broken()
        code, text = self.sync_run('--apply', answers=['y', '', '', 'y'])
        self.assertEqual(code, 0, text)
        self.assertEqual(self.commands(), ['make ssh-keys', 'make github-ssh-keys'])
        self.assertIn('fixed: fido-pin, ssh-sk (key 222)', text)
        self.assertIn('fixed: github-auth (key 222)', text)
        self.assertIn('every step is done: the keys are equivalent', text)
        self.assertEqual([p for p in self.prompts if p.startswith('run?')], ['run? [y/N/q] '] * 2)
        self.assertTrue(self.prompts[1].startswith('Unplug every key but 222'))
        self.assertTrue(self.prompts[2].startswith('Plug the other key(s) back in'))
        self.calls.clear()
        self.lines.clear()
        code, text = self.sync_run('--apply')
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn('nothing to do', text)

    def test_a_single_key_step_runs_only_when_exactly_that_key_is_plugged_in(self):
        self.broken()
        self.sim_plugging = False  # the user answers Enter without unplugging anything
        code, text = self.sync_run('--apply', answers=['y', ''])
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('refused: plugged in: 111 222; this step needs exactly: 222', text)
        self.assertIn('make yubikey-sync SERIALS="111 222" APPLY=1', text)
        # the wrong key alone is no better
        self.lines.clear()
        self.w.plug('111\n')
        code, text = self.sync_run('--apply', '111', '222', answers=['y', ''])
        self.assertEqual(code, 3)  # the check itself needs both keys: nothing is run
        self.assertEqual(self.calls, [])

    def test_ssh_keys_gets_the_sync_variables_and_the_approved_serial_and_the_others_get_only_the_flag(self):
        self.broken()
        self.assertEqual(self.sync_run('--apply', answers=['y', '', '', 'y'])[0], 0)
        allow = f'{BLOB_B} id_ed25519_sk_backup.pub'  # the one file GitHub lacks, with the key shown, nothing else
        self.assertEqual(self.extras, [{'YUBIKEY_SYNC': '1', 'YUBIKEY_SYNC_SERIAL': '222'},
                                       {'YUBIKEY_SYNC': '1', 'YUBIKEY_SYNC_ALLOW': allow}])

    def test_ssh_keys_is_blocked_for_a_key_whose_fido_pin_is_not_usable_and_so_are_its_dependents(self):
        for detail, command in (('PIN is temporarily blocked.', 'fido reset'),
                                ('NOTE: The FIDO PIN is disabled and must be changed before it can be used!', 'fido access change-pin')):
            self.w.good()
            self.w.put('pin-222', detail + '\n')
            (self.w.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
            self.w.gh([BLOB_A], [BLOB_S])
            self.calls.clear()
            self.lines.clear()
            self.prompts.clear()
            code, text = self.sync_run('--apply', answers=['y', 'y', 'y'])
            self.assertEqual((code, self.calls), (1, []), detail)
            self.assertEqual(self.prompts, [], detail)  # nothing was even offered
            self.assertIn('blocked: the FIDO2 PIN of key 222 is not usable yet', text)
            self.assertIn(f'ykman --device 222 {command}', text)

    def test_a_pin_the_real_check_reads_as_a_question_mark_keeps_ssh_keys_from_running(self):
        for reading in ('PIN: Blocked', 'PIN: 8 attempt(s) remaining, must be changed'):
            self.w.good()
            self.w.put('pin-222', reading + '\n')
            (self.w.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
            self.w.gh([BLOB_A], [BLOB_S])
            self.calls.clear()
            self.lines.clear()
            self.prompts.clear()
            code, text = self.sync_run('--apply', answers=['y', 'y', 'y'])
            self.assertEqual((code, self.calls), (1, []), reading)
            self.assertEqual([p for p in self.prompts if p.startswith('run?')], [], reading)
            # the reading says nothing of the cause: the step names how to read it and both remedies
            for part in ('ykman --device 222 fido info', 'ykman --device 222 fido access change-pin', 'ykman --device 222 fido reset'):
                self.assertIn(part, text, reading)
            self.assertIn('blocked until the FIDO2 PIN of key 222 is usable', text)

    def test_the_github_step_passes_a_blob_and_a_name_for_each_file_its_lines_name_and_for_no_other(self):
        self.broken()
        code, text = self.sync_run('--apply', answers=['y', '', '', 'y'])
        self.assertEqual(code, 0, text)
        # key 222's backup is the only file GitHub lacked: the one line shown and the one entry passed are the same file
        self.assertEqual(self.extras[-1]['YUBIKEY_SYNC_ALLOW'], f'{BLOB_B} id_ed25519_sk_backup.pub')
        self.assertIn(f'adds {self.w.home}/.ssh/id_ed25519_sk_backup.pub to GitHub as an authentication key (key 222)', text)

    def test_a_backup_file_in_a_home_with_brackets_is_found_literally(self):
        home = self.w.tmp / 'home[ab]'
        (home / '.ssh').mkdir(parents=True)
        for name in ('id_ed25519_sk', 'id_ed25519_sk_backup', 'id_ed25519_sk_backup2'):
            (home / '.ssh' / f'{name}.pub').write_text(f'sk-ssh-ed25519@openssh.com {BLOB_B} yubikey-333\n')
        self.assertEqual([p.name for p in self.check.auth_key_files(home)],
                         ['id_ed25519_sk.pub', 'id_ed25519_sk_backup.pub', 'id_ed25519_sk_backup2.pub'])
        # make github-ssh-keys would add them: a key outside the named ones is shown for the user, never run
        data = {'serials': ['111', '222']}
        with mock.patch.object(self.check, 'github_blobs', return_value=set()):
            lines, outside, allow = self.sync.github_uploads(data, self.check, home)
        self.assertEqual([Path(p).name for p in outside], ['id_ed25519_sk.pub', 'id_ed25519_sk_backup.pub', 'id_ed25519_sk_backup2.pub'])
        self.assertEqual(allow, [])

    def test_declining_a_vault_add_key_step_blocks_the_next_one_because_the_target_picks_the_key_itself(self):
        self.w.age({})  # no key has an age identity: two vault-add-key steps, in the order the target picks them
        code, text = self.sync_run('--apply', answers=['n', 'y', 'y'])
        self.assertEqual((code, self.calls), (1, []))
        self.assertEqual([p for p in self.prompts if p.startswith('run?')], ['run? [y/N/q] '])
        self.assertIn('blocked: make vault-add-key was not done, and this step depends on it', text)

    def test_the_second_vault_add_key_step_is_offered_only_after_the_first_succeeded(self):
        self.w.age({})
        self.w.recipients('laptop-secrets', [])

        def enrol(serial):
            def run():
                have = {s: [REC[s]] for s in ('111', '222') if s == serial or (self.w.state / f'age-{s}').exists()}
                (self.w.state / f'age-{serial}').write_text('1')
                self.w.age(have)
            return run

        self.fixes[('make', 'vault-add-key')] = enrol('111')
        code, text = self.sync_run('--apply', answers=['y', 'q'])
        self.assertEqual(self.commands(), ['make vault-add-key'])
        self.assertEqual([p for p in self.prompts if p.startswith('run?')], ['run? [y/N/q] '] * 2)  # the second after the first ran

    def test_github_checks_only_the_pairs_uploaded(self):
        self.w.gh([BLOB_A], [])
        self.fixes[('make', 'github-ssh-keys')] = lambda: self.w.gh([BLOB_A, BLOB_B], [BLOB_S])
        code, text = self.sync_run('--apply', answers=['y'])
        self.assertEqual((code, self.commands()), (0, ['make github-ssh-keys']), text)

    def test_the_hardware_is_checked_after_its_prompt_and_the_busy_card_just_before_the_run(self):
        self.w.age({'111': [REC['111']]})  # key 222 has no age identity
        self.fixes[('make', 'vault-add-key')] = lambda: self.w.age({'111': [REC['111']], '222': [REC['222']]})
        code, text = self.sync_run('--apply', answers=['y'])
        self.assertEqual((code, self.commands()), (0, ['make vault-add-key']), text)
        self.assertEqual(self.extras[0]['YUBIKEY_SYNC_SERIAL'], '222')
        self.assertEqual(self.events[:3], ['ask:run?', 'busy-check', 'run'])  # no plug prompt: all keys stay plugged in
        self.assertFalse([p for p in self.prompts if 'Unplug' in p or 'only' in p])

    def test_vault_add_key_is_refused_when_a_key_that_was_not_named_is_also_plugged_in(self):
        self.w.age({'111': [REC['111']]})
        self.w.plug('111\n222\n333\n')
        code, text = self.sync_run('--apply', '111', '222', answers=['y'])
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('refused: plugged in: 111 222 333; this step needs exactly: 111 222', text)

    def test_a_busy_card_refuses_every_step_that_opens_the_vault_after_the_prompt_and_never_signals(self):
        self.w.age({'111': [REC['111']]})
        code, text = self.sync_run('--apply', answers=['y'], busy=True)
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('refused: scdaemon or yubikey-agent is running', text)
        self.assertEqual(self.events, ['ask:run?', 'busy-check'])
        self.w.good()
        (self.w.home / '.config/git/allowed_signers').write_text('')
        self.events.clear()
        self.lines.clear()
        code, text = self.sync_run('--apply', answers=['y'], busy=True)  # make vault-signing-key opens the vault too
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('refused: scdaemon', text)
        self.w.good()
        self.broken()
        self.lines.clear()
        code, text = self.sync_run('--apply', answers=['y', '', '', 'y'], busy=True)  # ssh-keys and gh do not use the plugin
        self.assertEqual((code, self.commands()), (0, ['make ssh-keys', 'make github-ssh-keys']))

    def test_a_failed_step_stops_the_walk_with_the_exact_command_to_retry(self):
        self.broken()
        self.rc[('make', 'ssh-keys')] = 5
        code, text = self.sync_run('--apply', answers=['y', '', ''])
        self.assertEqual(code, 1)
        self.assertEqual(self.commands(), ['make ssh-keys'])
        self.assertIn('FAILED: make ssh-keys exited 5', text)
        self.assertIn('retry: make ssh-keys', text)
        self.assertIn('make yubikey-sync SERIALS="111 222" APPLY=1', text)  # the keys of the first check, even when not named

    def test_ctrl_c_in_a_step_stops_the_walk_with_130_and_asks_nothing_more(self):
        self.broken()
        self.rc[('make', 'ssh-keys')] = 130
        code, text = self.sync_run('--apply', answers=['y', '', ''])
        self.assertEqual(code, 130)
        self.assertEqual(self.commands(), ['make ssh-keys'])
        self.assertIn('interrupted: make ssh-keys was stopped', text)
        self.assertFalse([p for p in self.prompts if p.startswith('Plug the other')], self.prompts)
        self.assertNotIn('FAILED', text)

    def test_a_step_that_succeeds_but_leaves_the_row_differing_stops_the_walk(self):
        self.broken()
        self.fixes[('make', 'ssh-keys')] = lambda: None
        code, text = self.sync_run('--apply', answers=['y', '', ''])
        self.assertEqual(code, 1)
        self.assertEqual(self.commands(), ['make ssh-keys'])
        self.assertIn('not confirmed after make ssh-keys', text)
        self.assertIn('fido-pin key 222: NO', text)

    def test_declining_skips_a_step_and_quitting_stops(self):
        self.w.gh([BLOB_A], [BLOB_S])  # only github-auth differs for 222
        code, text = self.sync_run('--apply', answers=['n'])
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('Left for you (not run)', text)
        self.assertIn('make github-ssh-keys', text.split('Left for you')[1])
        code, text = self.sync_run('--apply', answers=['q'])
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('stopped: nothing further was run', text)

    def test_a_step_whose_prerequisite_was_declined_is_blocked_and_never_offered(self):
        self.broken()
        code, text = self.sync_run('--apply', answers=['n', 'y'])
        self.assertEqual((code, self.calls), (1, []))
        self.assertEqual([p for p in self.prompts if p.startswith('run?')], ['run? [y/N/q] '])  # github was not even asked
        self.assertIn('blocked: make ssh-keys was not done, and this step depends on it', text)
        left = text.split('Left for you')[1]
        self.assertIn('make ssh-keys', left)
        self.assertIn('make github-ssh-keys', left)

    def test_a_declined_github_step_blocks_the_signing_steps_and_a_declined_vault_signing_key_blocks_ssh_dotfiles(self):
        (self.w.home / '.config/git/allowed_signers').write_text('')
        self.w.gh([BLOB_A], [BLOB_S])  # github-auth differs for 222; the signer list lacks the signing key
        code, text = self.sync_run('--apply', answers=['n', 'y', 'y'])
        self.assertEqual((code, self.calls), (1, []))
        self.assertEqual(text.count('blocked:'), 2)
        self.w.good()
        (self.w.home / '.config/git/allowed_signers').write_text('')
        self.lines.clear()
        code, text = self.sync_run('--apply', answers=['n', 'y'])
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('blocked: make vault-signing-key was not done', text)

    def test_a_manual_fido_pin_blocks_the_github_step(self):
        self.w.put('pin-222', 'PIN is temporarily blocked.\n')
        self.w.gh([BLOB_A], [BLOB_S])
        code, text = self.sync_run('--apply', answers=['y'])
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('ykman --device 222 fido reset', text)

    def test_end_of_input_counts_as_quit(self):
        with mock.patch('builtins.input', side_effect=EOFError):
            self.assertEqual(self.sync.Sync.read_line('x'), 'q')

    def test_the_typed_name_gate_runs_only_on_the_exact_row_name(self):
        self.w.swarm(BLOB_A)
        for answer in ('y', 'yes', 'fleet-sign', 'FLEET-SIGNER', ''):
            code, text = self.sync_run('--apply', answers=[answer])
            self.assertEqual((code, self.calls), (1, []), answer)
            self.assertIn('type the row name to run it (fleet-signer)', self.prompts[-1])
            self.assertIn('Left for you', text)
        key = f'KEY={self.w.home}/.ssh/id_ed25519_sk_backup.pub'
        self.fixes[('make', 'fleet-sign', key)] = lambda: self.w.swarm(BLOB_A, BLOB_B)
        code, text = self.sync_run('--apply', answers=['fleet-signer'])
        self.assertEqual((code, self.commands()), (0, [f'make fleet-sign {key}']))

    def test_setup_yubikeys_is_never_run_and_never_asked(self):
        slot = self.w.bin / 'ykman'
        slot.write_text(slot.read_text().replace("printf 'Slot 2: %s\\n' programmed",
                                                 '[ "$2" = 111 ] && printf "Slot 2: programmed\\n" || printf "Slot 2: empty\\n"'))
        code, text = self.sync_run('--apply', answers=['y', 'otp-slot2', 'y'])
        self.assertEqual((code, self.calls, self.prompts), (1, [], []))
        self.assertIn('make setup-yubikeys', text.split('Left for you')[1])
        self.assertIn('not run here: do it yourself', text)

    def test_recipients_of_other_repositories_are_left_for_the_owner(self):
        self.w.recipients('health', ['111'])
        self.w.recipients('house', ['111'])
        code, text = self.sync_run('--apply')
        self.assertEqual((code, self.calls, self.prompts), (1, [], []))
        self.assertIn('in your health repository, with only key 222 plugged in: make add-yubikey', text)
        self.assertIn('in your house repository', text)

    def test_apply_without_a_terminal_is_refused_before_anything_runs(self):
        self.broken()
        code, text = self.sync_run('--apply', tty=False)
        self.assertEqual((code, self.calls, self.prompts, text), (3, [], [], ''))
        r = subprocess.run(self.w.argv('--apply'), capture_output=True, text=True, env=self.w.env(), stdin=subprocess.DEVNULL,
                           timeout=60)
        self.assertEqual(r.returncode, 3)
        self.assertIn('APPLY=1 needs a terminal', r.stderr)
        self.assertFalse((self.w.state / 'make.log').exists())

    def test_a_running_scdaemon_leaves_the_age_rows_unchecked_so_no_age_step_is_planned(self):
        self.w.age({'111': [REC['111']]})
        self.w.process('4242', 'scdaemon')
        code, text = self.sync_run('--apply')
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn('some rows could not be checked', text)

    def test_the_check_exiting_two_or_three_is_reported_and_nothing_is_guessed(self):
        self.w.put('serials', '111\n')
        code, text = self.sync_run('--apply')
        self.assertEqual((code, self.calls), (3, []))
        self.w.good()
        (self.w.bin / 'gh').write_text('#!/bin/sh\nexit 1\n')
        code, text = self.sync_run('--apply')
        self.assertEqual((code, self.calls), (2, []))
        self.assertIn('some rows could not be checked', text)
        self.assertNotIn('nothing to do', text)

    def test_named_serials_are_the_only_keys_compared(self):
        self.w.put('serials', '111\n222\n333\n')
        self.w.put('pin-333', 'PIN: Not set\n')
        self.assertEqual(self.sync_run()[0], 1)  # all three plugged in: 333 differs
        self.assertEqual(self.sync_run('111', '222')[0], 0)  # 333 is not asked about
        self.assertEqual(self.sync_run('111', '999')[0], 3)  # not plugged in: usage

    # rechecks pinned to the first check's keys -----------------------------------------------------------------------

    def test_a_recheck_that_finds_other_keys_never_calls_the_step_fixed(self):
        """The probe of the review: keys 111/222 first, then 111/333 (222 unplugged, a good 333 in), which once printed fixed."""
        self.w.gh([BLOB_A], [BLOB_S])  # github-auth differs for 222
        self.fixes[('make', 'github-ssh-keys')] = lambda: self.w.plug('111\n333\n')
        code, text = self.sync_run('--apply', answers=['y'])
        self.assertEqual(self.commands(), ['make github-ssh-keys'])
        self.assertEqual(code, 3, text)
        self.assertNotIn('fixed', text)
        self.assertNotIn('equivalent', text.replace('not confirmed equivalent', ''))
        self.assertIn('nothing is confirmed', text)

    def test_a_recheck_is_always_run_for_the_serials_of_the_first_check(self):
        self.broken()
        seen = []
        real = self.sync.Sync.run_check

        def spy(sync, pinned=None):
            seen.append(pinned)
            return real(sync, pinned)

        with mock.patch.object(self.sync.Sync, 'run_check', spy):
            self.assertEqual(self.sync_run('--apply', answers=['y', '', '', 'y'])[0], 0)
        self.assertEqual(seen, [None, ['111', '222'], ['111', '222']])

    def run_with_recheck(self, recheck, answers):
        """The real first check, then the given answer to every re-check."""
        self.answers = list(answers)
        parsed = self.sync.parse(['--home', str(self.w.home), '--config', str(self.w.config), '--apply'])
        real = self.sync.Sync.run_check
        calls = []

        def fake(sync, pinned=None):
            calls.append(pinned)
            return real(sync, pinned) if pinned is None else recheck(sync, pinned)

        with mock.patch.dict(os.environ, self.w.env(), clear=True), \
                mock.patch.object(self.sync, 'CHECK', self.w.repo / 'scripts/yubikey-check.py'), \
                mock.patch.object(self.sync.Sync, 'run_check', fake):
            code = self.sync.Sync(parsed, runner=self.runner, ask=self.ask, tty=lambda: True, out=self.lines.append,
                                  check=self.check).run()
        return code, '\n'.join(self.lines)

    def test_a_missing_cell_a_question_mark_or_a_missing_row_in_the_recheck_confirms_nothing(self):
        self.w.gh([BLOB_A], [BLOB_S])
        base = self.data(**{'github-auth': ('yes', 'yes')})
        cases = {
            'a row that is gone': lambda: {**base, 'rows': {'hardware': {'111': {'status': 'info', 'detail': ''},
                                                                          '222': {'status': 'info', 'detail': ''}}}},
            'a question mark': lambda: self.data(**{'github-auth': ('yes', '?')}) | {'unchecked': ['github-auth']},
            'still NO': lambda: self.data(**{'github-auth': ('yes', 'NO')}),
        }
        for name, build in cases.items():
            self.lines.clear()
            code = 1 if name == 'still NO' else (2 if 'question' in name else 0)
            code, text = self.run_with_recheck(lambda sync, pinned, b=build, c=code: (c, b()), ['y'])
            if 'question' in name:  # an unreadable cell is "could not be confirmed" (2), not a failed fix (1)
                self.assertEqual(code, 2, name)
                self.assertIn('could not be confirmed after make github-ssh-keys', text)
            else:
                self.assertEqual(code, 1, name)
                self.assertIn('not confirmed after make github-ssh-keys', text)
            self.assertNotIn('fixed:', text)

    def test_a_real_recheck_where_github_becomes_unreadable_exits_two_and_says_it_could_not_be_confirmed(self):
        self.w.gh([BLOB_A], [BLOB_S])  # key 222's backup file is not on GitHub
        self.fixes[('make', 'github-ssh-keys')] = lambda: (self.w.state / 'gh-keys').unlink()  # then gh cannot answer
        code, text = self.sync_run('--apply', answers=['y'])
        self.assertEqual(code, 2, text)
        self.assertIn('could not be confirmed after make github-ssh-keys', text)
        self.assertIn('github-auth key 222: ?', text)
        self.assertNotIn('fixed:', text)

    def test_a_recheck_that_could_not_run_stops_with_two_or_three_and_confirms_nothing(self):
        self.w.gh([BLOB_A], [BLOB_S])
        for rc in (2, 3):
            self.lines.clear()
            code, text = self.run_with_recheck(lambda sync, pinned, rc=rc: (rc, None), ['y'])
            self.assertEqual(code, rc)
            self.assertIn('nothing is confirmed', text)
            self.assertNotIn('fixed:', text)

    def test_every_step_done_with_rows_still_unchecked_is_exit_two_not_equivalent(self):
        self.broken()
        self.fixes[('make', 'github-ssh-keys')] = lambda: (self.w.gh([BLOB_A, BLOB_B], [BLOB_S]),
                                                           self.w.process('4242', 'scdaemon'))  # the age rows become unknown
        code, text = self.sync_run('--apply', answers=['y', '', '', 'y'])
        self.assertEqual(code, 2, text)
        self.assertIn('partly confirmed: github-auth (key 222) read yes', text)
        self.assertNotIn('fixed: github-auth', text)
        self.assertIn('not confirmed equivalent', text)
        self.assertNotIn('the keys are equivalent.', text)

    # the walks of the other targets ---------------------------------------------------------------------------------------

    def test_vault_add_key_walk_keeps_every_key_plugged_in_and_verifies_both_rows(self):
        self.w.age({'111': [REC['111']]})
        self.fixes[('make', 'vault-add-key')] = lambda: (self.w.age({'111': [REC['111']], '222': [REC['222']]}),
                                                         self.w.recipients('laptop-secrets', ['111', '222']))
        self.w.recipients('laptop-secrets', ['111'])
        code, text = self.sync_run('--apply', answers=['y'])
        self.assertEqual((code, self.commands()), (0, ['make vault-add-key']), text)
        self.assertIn('fixed: piv-age, recipients:laptop-secrets (key 222)', text)
        self.assertFalse([p for p in self.prompts if 'Unplug' in p])
        self.assertNotIn('plug in only', text)

    def test_chrome_bookmarks_keys_walk_passes_the_confirmed_serial(self):
        self.w.recipients('chrome-bookmarks', ['111'])
        self.fixes[('make', 'chrome-bookmarks-keys', 'SERIAL=222')] = lambda: self.w.recipients('chrome-bookmarks', ['111', '222'])
        code, text = self.sync_run('--apply', answers=['y'])
        self.assertEqual((code, self.commands()), (0, ['make chrome-bookmarks-keys SERIAL=222']), text)
        self.assertIn('fixed: recipients:chrome-bookmarks (key 222)', text)

    def test_the_git_signers_pair_runs_in_order_and_the_first_is_not_judged_on_its_own(self):
        signers = self.w.home / '.config/git/allowed_signers'
        signers.write_text('')
        self.fixes[('make', 'ssh', 'dotfiles')] = lambda: signers.write_text(f'me namespaces="git" sk-ssh-ed25519@openssh.com {BLOB_S}\n')
        code, text = self.sync_run('--apply', answers=['y', 'y'])
        self.assertEqual((code, self.commands()), (0, ['make vault-signing-key', 'make ssh dotfiles']), text)
        self.assertIn('done: make vault-signing-key (its rows are fixed by the next step)', text)
        self.assertIn('fixed: git-signers (key 111)', text)
        self.assertEqual(self.events.count('busy-check'), 2)  # both open the vault with age

    def test_the_git_signers_pair_stops_when_the_second_step_changes_nothing(self):
        (self.w.home / '.config/git/allowed_signers').write_text('')
        code, text = self.sync_run('--apply', answers=['y', 'y'])
        self.assertEqual(code, 1)
        self.assertIn('not confirmed after make ssh dotfiles', text)
        self.assertIn('git-signers key 111: NO', text)


GH_UPLOADER = '''#!/bin/sh
echo "$*" >> "$STATE/real-gh.log"
case "$*" in
  "auth status"*) exit 0 ;;
  *"--jq .login"*) echo me ;;
  "auth refresh"*)
    [ -f "$STATE/swap-src" ] && cp "$STATE/swap-src" "$(cat "$STATE/swap-target")"
    cur=$(cat "$STATE/real-scopes")
    case "$*" in
      *--remove-scopes*)
        if [ -f "$STATE/remove-int-group" ]; then  # a terminal Ctrl-C reaches this gh as well as the script, once
          /bin/rm -f "$STATE/remove-int-group"
          kill -INT $PPID
          kill -INT $$
        fi
        n=$(cat "$STATE/remove-fail-count" 2>/dev/null || echo 0)  # the next N removals fail before they change anything
        if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$STATE/remove-fail-count"; echo REMOVAL-FAILED; exit 1; fi
        [ -f "$STATE/remove-fail" ] || printf '%s' "$cur" | sed 's/admin:ssh_signing_key//; s/^, //; s/, , /, /; s/, $//' > "$STATE/real-scopes"
        echo REMOVAL-RETURNED
        : > "$STATE/drop-done"
        [ -f "$STATE/remove-signal" ] && for sig in $(cat "$STATE/remove-signal"); do kill -"$sig" $PPID; done
        [ -f "$STATE/remove-fail" ] && exit 1
        [ -f "$STATE/remove-saved-then-fail" ] && exit 1
        exit 0 ;;
      *)
        all="$*"
        add=$(echo "${all##*--scopes }" | sed 's/,/, /g')
        if [ -n "$cur" ]; then printf '%s, %s' "$cur" "$add"; else printf '%s' "$add"; fi > "$STATE/real-scopes"
        : > "$STATE/granted"
        [ -f "$STATE/grant-signal" ] && for sig in $(cat "$STATE/grant-signal"); do kill -"$sig" $PPID; done
        [ -f "$STATE/grant-fail" ] && exit 1
        exit 0 ;;
    esac ;;
  "ssh-key add"*)
    awk '{ print $2 }' "$3" >> "$STATE/real-uploaded"
    if [ -f "$STATE/add-signal" ]; then sig=$(cat "$STATE/add-signal"); /bin/rm -f "$STATE/add-signal"; kill -"$sig" $PPID; fi  # the first add only
    exit 0 ;;
  *"-i user"*)
    [ -f "$STATE/granted" ] && [ -f "$STATE/api-fail-after-grant" ] && exit 1
    if [ -f "$STATE/no-header" ] || { [ -f "$STATE/granted" ] && [ -f "$STATE/no-header-after-grant" ]; }; then printf 'HTTP/2 200\\r\\n\\r\\n'
    else printf 'HTTP/2 200\\r\\nx-oauth-scopes: %s\\r\\n\\r\\n' "$(cat "$STATE/real-scopes")"; fi ;;
  *users/me/keys*) cat "$STATE/real-keys" ;;
  *users/me/ssh_signing_keys*) cat "$STATE/real-signing" ;;
  *) exit 0 ;;
esac
'''


class RealUploader(Base):
    """The allowlist the sync step builds, enforced by the REAL scripts/github-ssh-keys.sh against a stub gh that logs its calls.

    A refused run has no admin scope on its token, so any scope refresh or upload attempt would show in the log: it must be empty
    of both. The preview (lines) and the allowlist come from one list; the script adds only what both name."""

    def setUp(self):
        super().setUp()
        self.gh_dir = self.w.tmp / 'real-bin'
        self.gh_dir.mkdir()
        gh = self.gh_dir / 'gh'
        gh.write_text(GH_UPLOADER)
        gh.chmod(0o755)
        self.log = self.w.state / 'real-gh.log'

    def github(self, keys, signing):
        """What GitHub lists for the real script (the plan reads the World's own stub: set both with the same lists)."""
        self.w.gh(keys, signing)
        for name, lines in (('real-keys', keys), ('real-signing', signing)):
            self.w.put(name, ''.join(f'sk-ssh-ed25519@openssh.com {b}\n' for b in lines))

    def preview(self):
        """(lines, outside, allow) for keys 111 and 222, as the plan builds them."""
        with mock.patch.dict(os.environ, self.w.env(), clear=True):
            return self.sync.github_uploads({'serials': ['111', '222']}, self.check, self.w.home)

    def upload(self, allow, scopes='', script=None, path_first=None, leftover=False, tmpdir=None, extra_env=None):
        """Run the real script on a pseudo-terminal (so a missing scope WOULD start a refresh and a broken guard would show in the
        log) with YUBIKEY_SYNC_ALLOW=allow (a list of entries; None: the variable is not set); (return code, output, gh calls).
        path_first: a directory put before the others on PATH; leftover: the private copies may stay (a stub rm that fails);
        tmpdir: the TMPDIR value instead of the checked directory; extra_env: more variables (a None value removes one)."""
        self.w.put('real-scopes', scopes)
        self.log.unlink(missing_ok=True)
        for stale in ('real-uploaded', 'granted', 'drop-done'):
            (self.w.state / stale).unlink(missing_ok=True)
        self.snaps = self.w.tmp / 'snaps'
        self.snaps.mkdir(exist_ok=True)
        env = {'PATH': f'{path_first + ":" if path_first else ""}{self.gh_dir}:/usr/bin:/bin', 'HOME': str(self.w.home), 'STATE': str(self.w.state), 'TMPDIR': tmpdir or str(self.snaps), 'GITHUB_SSH_KEYS_RETRY_PAUSE': '0'}
        if allow is not None:
            env['YUBIKEY_SYNC_ALLOW'] = '\n'.join(allow)
        for name, value in (extra_env or {}).items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        rc, out = run_tty(['bash', str(script or SCRIPTS / 'github-ssh-keys.sh')], env, cwd=self.w.tmp)
        if not leftover:
            self.assertEqual(list(self.snaps.iterdir()), [], 'the private copies were not removed')
        return rc, out, self.log.read_text() if self.log.exists() else ''

    def uploaded(self):
        path = self.w.state / 'real-uploaded'
        return path.read_text().split() if path.exists() else []

    def assert_nothing_attempted(self, rc, err, log, named=None):
        self.assertNotEqual(rc, 0, err)
        self.assertIn('did not list it' if named is None else named, err)
        self.assertNotIn('auth refresh', log)
        self.assertNotIn('ssh-key add', log)

    FULL = 'admin:public_key, admin:ssh_signing_key'

    def test_a_file_that_appears_after_the_preview_is_refused_before_any_scope_refresh_or_upload(self):
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.github([BLOB_A], [BLOB_S])
        lines, outside, allow = self.preview()
        self.assertEqual((len(lines), outside, allow), (1, [], [f'{BLOB_B} id_ed25519_sk_backup.pub']))
        self.w.ssh('id_ed25519_sk_backup2', '222', BLOB_X)  # a second key file of the same key, after the preview
        rc, err, log = self.upload(allow)
        self.assert_nothing_attempted(rc, err, log)
        self.assertIn('id_ed25519_sk_backup2.pub', err)
        # nothing refused when the plan and the files agree: the one file previewed is added
        (self.w.home / '.ssh/id_ed25519_sk_backup2.pub').unlink()
        rc, err, log = self.upload(allow, self.FULL)
        self.assertEqual(rc, 0, err)
        self.assertEqual(log.count('ssh-key add'), 1)

    def test_a_file_whose_key_changed_after_the_preview_is_refused(self):
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.github([BLOB_A], [BLOB_S])
        _, _, allow = self.preview()
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_X)  # same name, another key
        rc, err, log = self.upload(allow, self.FULL)  # a token that could add it: a broken guard would upload
        self.assert_nothing_attempted(rc, err, log)
        self.assertEqual(self.uploaded(), [])

    def test_both_missing_files_of_one_key_are_previewed_and_allowed_and_a_third_is_not(self):
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.w.ssh('id_ed25519_sk_backup2', '222', BLOB_X)
        self.github([BLOB_A], [BLOB_S])
        lines, outside, allow = self.preview()
        self.assertEqual(outside, [])
        self.assertEqual(sorted(a.split(' ', 1)[1] for a in allow), ['id_ed25519_sk_backup.pub', 'id_ed25519_sk_backup2.pub'])
        self.assertEqual(len(lines), 2)  # one line for each file of the allowlist, not one per key
        for name in ('id_ed25519_sk_backup.pub', 'id_ed25519_sk_backup2.pub'):
            self.assertEqual(sum(line.startswith(f'adds {self.w.home}/.ssh/{name} ') for line in lines), 1)
        rc, err, log = self.upload(allow, self.FULL)
        self.assertEqual(rc, 0, err)
        self.assertEqual(log.count('ssh-key add'), 2)
        # a file that appears later (a key that is not selected) is refused with the two others allowed
        self.w.ssh('id_ed25519_sk_backup3', '333', BLOB_S)
        self.assert_nothing_attempted(*self.upload(allow))

    def test_a_signing_key_already_on_github_is_not_previewed_and_not_allowed_so_a_changed_list_adds_nothing(self):
        self.github([BLOB_A, BLOB_B], [BLOB_S])  # 111 holds the signing key and GitHub has it
        lines, outside, allow = self.preview()
        self.assertEqual((lines, outside, allow), ([], [], []))
        self.github([BLOB_A, BLOB_B], [])  # GitHub's list changed after the preview
        rc, err, log = self.upload(allow)
        self.assert_nothing_attempted(rc, err, log)
        self.assertIn('id_ed25519_sk_signing.pub', err)

    def test_a_signing_key_github_lacks_is_previewed_and_so_allowed(self):
        self.github([BLOB_A, BLOB_B], [])
        lines, outside, allow = self.preview()
        self.assertEqual((len(lines), outside, allow), (1, [], [f'{BLOB_S} id_ed25519_sk_signing.pub']))
        rc, err, log = self.upload(allow, self.FULL)
        self.assertEqual(rc, 0, err)
        self.assertEqual(log.count('ssh-key add'), 1)

    ENTRIES = [f'{BLOB_X} id_ed25519_sk_backup.pub', f'{BLOB_S} id_ed25519_sk_signing.pub']  # two valid, adjacent entries

    def odd_file(self):
        """A key file whose NAME is the first entry's name, a newline, then the second entry (its blob, a space, its name): with
        the blob of the first entry as content, "BLOB NAME" is the two neighbouring entries joined, and a search in the joined
        list would find it."""
        odd = self.w.home / '.ssh' / f'id_ed25519_sk_backup.pub\n{BLOB_S} id_ed25519_sk_signing.pub'
        odd.write_text(f'sk-ssh-ed25519@openssh.com {BLOB_X} yubikey-222\n')
        self.github([BLOB_A, BLOB_B], [BLOB_S])
        return odd

    def test_a_file_name_with_a_newline_is_never_matched_by_two_neighbouring_entries(self):
        odd = self.odd_file()
        lines, outside, allow = self.preview()
        self.assertEqual((lines, allow), ([], []))  # the sync step does not name it: it is for the user, never run
        self.assertEqual(outside, [str(odd)])
        rc, err, log = self.upload(self.ENTRIES)
        self.assert_nothing_attempted(rc, err, log, named='newline')

    def test_the_exact_match_alone_refuses_a_name_that_is_two_neighbouring_entries_joined(self):
        # the same case with the newline check cut out of a copy of the script: the whole-entry comparison must refuse it by itself
        self.odd_file()
        text = (SCRIPTS / 'github-ssh-keys.sh').read_text()
        guard = [line for line in text.split('\n') if line.lstrip().startswith("[[ $name != *$'\\n'*")]
        self.assertEqual(len(guard), 1)
        mutant = self.w.tmp / 'no-newline-guard.sh'
        mutant.write_text(text.replace(guard[0], ':'))
        rc, err, log = self.upload(self.ENTRIES, self.FULL, script=mutant)
        self.assert_nothing_attempted(rc, err, log)
        self.assertEqual(self.uploaded(), [])
        # and the joined-list search the exact match replaced WOULD have listed it: the fixture is the case it was written for
        self.assertIn(f'{BLOB_X} id_ed25519_sk_backup.pub\n{BLOB_S} id_ed25519_sk_signing.pub', '\n'.join(self.ENTRIES))

    def test_a_file_swapped_during_the_scope_refresh_uploads_the_key_that_was_checked_never_the_replacement(self):
        backup = self.w.home / '.ssh/id_ed25519_sk_backup.pub'
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.github([BLOB_A], [BLOB_S])
        _, _, allow = self.preview()
        (self.w.state / 'swap-src').write_text(f'sk-ssh-ed25519@openssh.com {BLOB_X} yubikey-222\n')
        (self.w.state / 'swap-target').write_text(str(backup))
        rc, out, log = self.upload(allow, '')  # no scope: the browser step runs, and the file is replaced during it
        self.assertEqual(rc, 0, out)
        self.assertIn('auth refresh', log)
        self.assertIn(BLOB_X, backup.read_text())  # the swap did happen
        self.assertEqual(self.uploaded(), [BLOB_B])

    def test_plain_github_ssh_keys_uploads_copies_too_names_with_spaces_included_and_removes_them_after_the_signing_scope_drop(self):
        spaced = self.w.home / '.ssh/id_ed25519_sk_backup my key.pub'
        spaced.write_text(f'sk-ssh-ed25519@openssh.com {BLOB_X} yubikey-222\n')
        self.github([BLOB_A, BLOB_B], [])  # the signing key is missing too: its scope is added and dropped again
        (self.w.state / 'swap-src').write_text(f'sk-ssh-ed25519@openssh.com {BLOB_A} yubikey-222\n')
        (self.w.state / 'swap-target').write_text(str(spaced))
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 0, out)
        self.assertEqual(sorted(self.uploaded()), sorted([BLOB_X, BLOB_S]))
        self.assertIn('--remove-scopes admin:ssh_signing_key', log)
        self.assertIn(BLOB_A, spaced.read_text())

    def test_the_private_copies_are_removed_when_an_upload_fails_and_nothing_else_is_left_in_the_temporary_directory(self):
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_X)
        self.github([BLOB_A], [BLOB_S])
        gh = self.gh_dir / 'gh'
        stub = GH_UPLOADER.replace('''  "ssh-key add"*)
    awk''', '''  "ssh-key add"*) exit 1 ;;
  "ssh-key add-unused"*)
    awk''')
        self.assertNotEqual(stub, GH_UPLOADER)
        gh.write_text(stub)
        rc, out, log = self.upload(None, self.FULL)  # upload() itself asserts the copies are gone
        self.assertNotEqual(rc, 0)
        self.assertIn('failed', out)
        self.assertIn(str(self.w.home / '.ssh/id_ed25519_sk_backup.pub'), out.replace('\r\n', ''))
        self.assertNotIn(str(self.snaps), out)

    def test_a_key_file_without_a_comment_is_titled_by_its_original_name_without_the_extension(self):
        (self.w.home / '.ssh/id_ed25519_sk_backup my key.pub').write_text(f'sk-ssh-ed25519@openssh.com {BLOB_X}\n')
        self.github([BLOB_A, BLOB_B], [BLOB_S])
        rc, out, log = self.upload(None, self.FULL)
        self.assertEqual(rc, 0, out)
        adds = [line for line in log.splitlines() if line.startswith('ssh-key add')]
        self.assertEqual(len(adds), 1, log)
        self.assertTrue(adds[0].endswith('--title id_ed25519_sk_backup my key --type authentication'), adds[0])

    def test_the_allowlist_is_checked_on_the_copies_so_a_change_after_the_copy_cannot_matter(self):
        backup = self.w.home / '.ssh/id_ed25519_sk_backup.pub'
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.github([BLOB_A], [BLOB_S])
        _, _, allow = self.preview()
        (self.w.state / 'swap-src').write_text(f'sk-ssh-ed25519@openssh.com {BLOB_X} yubikey-222\n')
        (self.w.state / 'swap-target').write_text(str(backup))
        text = (SCRIPTS / 'github-ssh-keys.sh').read_text()
        anchor = [line for line in text.split('\n') if line.startswith('if [[ -n $signing_missing ]]; then snapshot')]
        self.assertEqual(len(anchor), 1)  # the line after which every copy exists
        mutant = self.w.tmp / 'swap-after-copy.sh'
        mutant.write_text(text.replace(anchor[0], anchor[0] + '\ncp "$STATE/swap-src" "$(cat "$STATE/swap-target")"'))
        rc, out, log = self.upload(allow, self.FULL, script=mutant)  # the original now holds another key: a check on it would refuse; the check on the copy made before the overwrite accepts
        self.assertEqual(rc, 0, out)
        self.assertIn(BLOB_X, backup.read_text())
        self.assertEqual(self.uploaded(), [BLOB_B])

    def test_a_failing_removal_of_the_copies_never_stops_the_signing_scope_drop_and_is_reported_after_it(self):
        self.github([BLOB_A, BLOB_B], [])  # the signing key is missing: its scope is added and must be dropped again
        stub = self.rm_stub(self.AFTER_DROP + 'echo "rm: stub refuses: $*" >&2\nexit 1')
        rc, out, log = self.upload(None, '', path_first=stub, leftover=True)
        left = list(self.snaps.iterdir())
        try:
            self.assertFalse((self.w.state / 'rm-too-early').exists(), 'the copies were removed before the scope drop')
            self.assertEqual(len(left), 1, 'the stub rm removed nothing: the directory is the one to name')
            self.assertNotEqual(rc, 0, out)
            self.assertIn('--remove-scopes admin:ssh_signing_key', log)
            flat = out.replace('\r\n', '')
            self.assertIn('could not remove the private copies', flat)
            self.assertIn(str(left[0]), flat)
            self.assertLess(flat.index('REMOVAL-RETURNED'), flat.index('could not remove the private copies'))  # the drop call had returned
            self.assertEqual(self.uploaded(), [BLOB_S])
        finally:
            shutil.rmtree(left[0], ignore_errors=True)

    def test_a_failing_removal_fails_a_plain_run_too_with_the_directory_named(self):
        self.github([BLOB_A, BLOB_B], [BLOB_S])
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_X)
        stubs = self.w.tmp / 'rm-bin'
        stubs.mkdir()
        rm = stubs / 'rm'
        rm.write_text('#!/bin/sh\nexit 1\n')
        rm.chmod(0o755)
        rc, out, log = self.upload(None, self.FULL, path_first=str(stubs), leftover=True)
        left = list(self.snaps.iterdir())
        try:
            self.assertNotEqual(rc, 0, out)
            self.assertEqual(self.uploaded(), [BLOB_X])  # the key was added; the run still reports the leftover directory
            self.assertIn(str(left[0]), out.replace('\r\n', ''))
        finally:
            for d in left:
                shutil.rmtree(d, ignore_errors=True)

    def hook(self, name, value='1'):
        (self.w.state / name).write_text(value)

    def rm_stub(self, body, tool='rm'):
        """A directory with a stub of `tool` (default rm) to put first on PATH."""
        stubs = self.w.tmp / f'{tool}-bin'
        stubs.mkdir(exist_ok=True)
        rm = stubs / tool
        rm.write_text(f'#!/bin/sh\n{body}\n')
        rm.chmod(0o755)
        return str(stubs)

    SIGNALS = (('INT', 130), ('TERM', 143), ('HUP', 129))
    # the first lines of an rm stub: refuses (and leaves a trace) when the scope drop has not finished yet
    AFTER_DROP = '[ -f "$STATE/drop-done" ] || { : > "$STATE/rm-too-early"; exit 1; }\n'

    def test_a_signal_after_the_grant_is_saved_but_before_the_refresh_returns_still_drops_the_scope(self):
        for sig, status in self.SIGNALS:
            with self.subTest(sig):
                self.github([BLOB_A, BLOB_B], [])
                self.hook('grant-signal', sig)
                rc, out, log = self.upload(None, '')
                self.assertEqual(rc, status, out)
                self.assertIn('--remove-scopes admin:ssh_signing_key', log)
                self.assertEqual(self.uploaded(), [])
                self.assertNotIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())
                (self.w.state / 'grant-signal').unlink()

    def test_a_refresh_that_fails_after_saving_the_grant_still_drops_the_scope(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('grant-fail')
        rc, out, log = self.upload(None, '')
        self.assertNotEqual(rc, 0, out)
        self.assertIn('--remove-scopes admin:ssh_signing_key', log)
        self.assertNotIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())
        self.assertEqual(self.uploaded(), [])

    def test_a_refresh_that_granted_nothing_needs_no_second_browser_step(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('grant-fail')
        gh = self.gh_dir / 'gh'  # a refresh that fails before it saves anything
        gh.write_text(GH_UPLOADER.replace('printf \'%s, %s\' "$cur" "$add"; else printf \'%s\' "$add"; fi > "$STATE/real-scopes"', ': > /dev/null; fi'))
        rc, out, log = self.upload(None, '')
        self.assertNotEqual(rc, 0, out)
        self.assertNotIn('--remove-scopes', log)

    def test_a_signal_during_the_removal_of_the_copies_comes_after_the_scope_drop_and_keeps_its_status(self):
        for sig, status in self.SIGNALS:
            with self.subTest(sig):
                self.github([BLOB_A, BLOB_B], [])
                stub = self.rm_stub(f'{self.AFTER_DROP}kill -{sig} $PPID\nexec /bin/rm "$@"')
                rc, out, log = self.upload(None, '', path_first=stub)  # upload() asserts the copies are gone too
                self.assertEqual(rc, status, out)
                self.assertIn('--remove-scopes admin:ssh_signing_key', log)
                self.assertFalse((self.w.state / 'rm-too-early').exists(), 'the copies were removed before the scope drop')
                self.assertEqual(self.uploaded(), [BLOB_S])

    def test_a_signal_during_a_failing_removal_still_reports_it_and_keeps_the_status(self):
        # the report comes after the removal: a handler that left the script on a signal would skip it
        for sig, status in self.SIGNALS:
            with self.subTest(sig):
                self.github([BLOB_A, BLOB_B], [])
                stub = self.rm_stub(f'{self.AFTER_DROP}kill -{sig} $PPID\nexit 1')
                rc, out, log = self.upload(None, '', path_first=stub, leftover=True)
                for d in self.snaps.iterdir():
                    shutil.rmtree(d, ignore_errors=True)
                self.assertEqual(rc, status, out)
                self.assertIn('could not remove the private copies', out.replace('\r\n', ''))
                self.assertIn('--remove-scopes admin:ssh_signing_key', log)

    def test_two_signals_in_a_row_still_run_both_cleanup_steps(self):
        # the second signal arrives from INSIDE the cleanup (the scope removal), where a handler that left the script would skip
        # the removal of the copies that comes after it
        self.github([BLOB_A, BLOB_B], [])
        self.hook('grant-signal', 'TERM')
        self.hook('remove-signal', 'HUP')
        rc, out, log = self.upload(None, '')  # the copies are gone (upload asserts it)
        self.assertEqual(rc, 129, out)  # the last signal's status
        self.assertIn('--remove-scopes admin:ssh_signing_key', log)
        self.assertNotIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())
        self.assertEqual(self.uploaded(), [])

    def test_a_signal_during_a_failed_drop_still_prints_the_recovery_message_and_keeps_the_status(self):
        for sig, status in self.SIGNALS:
            with self.subTest(sig):
                self.github([BLOB_A, BLOB_B], [])
                self.hook('remove-signal', sig)
                self.hook('remove-fail')
                rc, out, log = self.upload(None, '')
                self.assertEqual(rc, status, out)
                self.assertIn('could not drop admin:ssh_signing_key', out)
                for name in ('remove-signal', 'remove-fail'):
                    (self.w.state / name).unlink()

    def test_a_failed_drop_without_a_signal_exits_1(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 1, out)
        self.assertIn('could not drop admin:ssh_signing_key', out)

    def test_a_relative_tmpdir_is_refused_before_anything_is_asked_or_added(self):
        self.github([BLOB_A, BLOB_B], [BLOB_S])
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_X)
        rc, out, log = self.upload(None, self.FULL, tmpdir='relative-snaps')
        self.assertNotEqual(rc, 0, out)
        self.assertIn('TMPDIR must be an absolute path', out)
        self.assertNotIn('auth refresh', log)
        self.assertNotIn('ssh-key add', log)

    def test_the_removal_refuses_a_path_that_is_not_an_absolute_snapshot_directory(self):
        self.github([BLOB_A, BLOB_B], [BLOB_S])
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_X)
        text = (SCRIPTS / 'github-ssh-keys.sh').read_text()
        anchor = [line for line in text.split('\n') if line.startswith('snapdir=$(mktemp -d')]
        self.assertEqual(len(anchor), 1)
        mutant = self.w.tmp / 'relative-snapdir.sh'  # the snapshot directory is made under a relative name, as a TMPDIR of . would
        mutant.write_text(text.replace(anchor[0], 'mkdir -p rel && snapdir=$(mktemp -d "rel/github-ssh-keys.XXXXXX")'))
        stub = self.rm_stub('echo "rm was run on: $*" >> "$STATE/rm.log"\nexit 0')
        rc, out, log = self.upload(None, self.FULL, script=mutant, path_first=stub, leftover=True)
        self.assertFalse((self.w.state / 'rm.log').exists())  # rm never ran on the relative path
        self.assertIn('could not remove the private copies', out.replace('\r\n', ''))
        self.assertTrue((self.w.tmp / 'rel').is_dir())  # made in the test's own directory, not in the checkout

    def test_a_response_without_the_scopes_header_after_the_grant_is_an_unknown_state_so_the_drop_is_tried(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('no-header-after-grant')
        rc, out, log = self.upload(None, '')
        self.assertIn('--remove-scopes admin:ssh_signing_key', log)
        self.assertNotIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())
        self.assertEqual(rc, 0, out)

    def test_a_failing_scope_read_after_the_grant_is_an_unknown_state_so_the_drop_is_tried(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('api-fail-after-grant')
        rc, out, log = self.upload(None, '')
        self.assertIn('--remove-scopes admin:ssh_signing_key', log)
        self.assertNotIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())

    def test_a_token_that_holds_the_signing_scope_already_is_not_refreshed_for_it_when_only_an_auth_key_is_added(self):
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_X)
        self.github([BLOB_A, BLOB_B], [BLOB_S])  # the signing key is on GitHub
        rc, out, log = self.upload(None, 'admin:ssh_signing_key')  # held before this run: not this run's to drop
        self.assertEqual(rc, 0, out)
        self.assertIn('auth refresh --hostname github.com --scopes admin:public_key', log)
        self.assertNotIn('--remove-scopes', log)
        self.assertIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())

    def test_a_second_terminal_ctrl_c_that_kills_the_removal_itself_gets_one_more_try_and_the_scope_is_gone(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-int-group')  # the first removal dies of a Ctrl-C before it clears the scope; the script is signalled too
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 130, out)
        self.assertEqual(log.count('--remove-scopes admin:ssh_signing_key'), 2)
        self.assertNotIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())
        self.assertNotIn('could not drop', out)

    def test_a_removal_that_saved_the_token_and_then_failed_is_confirmed_by_a_re_read(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-saved-then-fail')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 0, out)
        self.assertNotIn('could not drop', out)
        self.assertEqual(log.count('--remove-scopes'), 1)

    NOTE = 'github-scope-recovery.txt'

    def note_path(self):
        return self.w.home / '.local/state/laptop-setup' / self.NOTE

    def test_a_failed_drop_leaves_the_recovery_command_in_a_private_file_too(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail')
        old = os.umask(0o022)  # a permissive umask must not make the note readable by others
        try:
            rc, out, log = self.upload(None, '')
        finally:
            os.umask(old)
        note = self.note_path()
        self.assertEqual(rc, 1, out)
        self.assertIn('--remove-scopes admin:ssh_signing_key', note.read_text())
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        self.assertEqual(note.parent.stat().st_mode & 0o777, 0o700)
        self.assertIn(str(note), out.replace('\r\n', ''))  # the error names the file
        self.assertEqual(log.count('--remove-scopes admin:ssh_signing_key'), 3)

    def test_the_recovery_note_replaces_a_symlink_or_a_permissive_file_instead_of_following_or_keeping_it(self):
        note = self.note_path()
        note.parent.mkdir(parents=True)
        victim = self.w.tmp / 'victim.txt'
        victim.write_text('untouched\n')
        note.symlink_to(victim)
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 1, out)
        self.assertEqual(victim.read_text(), 'untouched\n')
        self.assertFalse(note.is_symlink())
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        note.unlink()
        note.write_text('old\n')
        note.chmod(0o666)
        rc, out, log = self.upload(None, '')
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('old', note.read_text())

    def test_a_later_confirmed_drop_removes_the_recovery_note(self):
        note = self.note_path()
        note.parent.mkdir(parents=True)
        note.write_text('stale\n')
        self.github([BLOB_A, BLOB_B], [])
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 0, out)
        self.assertFalse(note.exists())

    def test_a_removal_that_fails_once_for_a_reason_that_is_no_signal_is_tried_again_and_the_scope_is_gone(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail-count', '1')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 0, out)
        self.assertEqual(log.count('--remove-scopes admin:ssh_signing_key'), 2)
        self.assertNotIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())
        self.assertNotIn('could not drop', out)
        self.assertFalse(self.note_path().exists())

    def test_a_failed_removal_followed_by_an_answer_without_the_scopes_header_is_tried_again(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail-count', '1')
        self.hook('no-header-after-grant')  # the re-read after the failure says nothing: unknown, not gone
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 0, out)
        self.assertEqual(log.count('--remove-scopes admin:ssh_signing_key'), 2)
        self.assertNotIn('admin:ssh_signing_key', (self.w.state / 'real-scopes').read_text())

    def test_a_removal_that_fails_twice_still_gets_a_third_try(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail-count', '2')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 0, out)
        self.assertEqual(log.count('--remove-scopes admin:ssh_signing_key'), 3)
        self.assertNotIn('could not drop', out)

    def test_a_removal_that_fails_every_time_ends_with_the_recovery_message_and_the_file(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail-count', '9')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 1, out)
        self.assertEqual(log.count('--remove-scopes admin:ssh_signing_key'), 3)
        self.assertIn('could not drop admin:ssh_signing_key', out)
        self.assertIn('--remove-scopes admin:ssh_signing_key', self.note_path().read_text())

    def test_a_third_removal_that_saves_the_token_and_then_fails_is_confirmed_by_the_re_read_after_the_last_try(self):
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail-count', '2')
        self.hook('remove-saved-then-fail')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 0, out)
        self.assertEqual(log.count('--remove-scopes admin:ssh_signing_key'), 3)
        self.assertNotIn('ERROR', out)
        self.assertFalse(self.note_path().exists())

    def test_the_retry_pause_is_a_short_number_and_anything_else_is_one_second(self):
        stub = self.rm_stub('echo "$*" >> "$STATE/sleep.log"', tool='sleep')
        for value, slept in (('0.5', '0.5'), ('5', '5'), ('9', '1'), ('abc', '1'), ('-1', '1'), ('', '1'), ('1;2', '1'), (None, '1')):
            with self.subTest(value):
                self.github([BLOB_A, BLOB_B], [])
                (self.w.state / 'sleep.log').unlink(missing_ok=True)
                self.hook('remove-fail-count', '1')
                rc, out, log = self.upload(None, '', path_first=stub, extra_env={'GITHUB_SSH_KEYS_RETRY_PAUSE': value})
                self.assertEqual(rc, 0, out)
                self.assertEqual((self.w.state / 'sleep.log').read_text().split(), [slept])

    def test_a_signal_during_the_last_copy_stops_before_the_scope_refresh(self):
        # the bail inside snapshot() comes BEFORE the copy: only the one right before the refresh sees a signal that arrived in it
        self.github([BLOB_A, BLOB_B], [])
        stub = self.rm_stub('kill -TERM $PPID\nexec /bin/cp "$@"', tool='cp')
        rc, out, log = self.upload(None, '', path_first=stub)
        self.assertEqual(rc, 143, out)
        self.assertNotIn('--scopes', log)
        self.assertEqual(self.uploaded(), [])

    def test_a_note_path_that_is_a_directory_or_a_link_to_one_is_refused_and_reported_as_not_written(self):
        note = self.note_path()
        note.parent.mkdir(parents=True)
        elsewhere = self.w.tmp / 'elsewhere'
        for kind in ('dir', 'link'):
            with self.subTest(kind):
                self.github([BLOB_A, BLOB_B], [])
                self.hook('remove-fail')
                if kind == 'dir':
                    note.mkdir()
                else:
                    shutil.rmtree(note, ignore_errors=True)
                    elsewhere.mkdir()
                    note.symlink_to(elsewhere)
                # a link would be deleted by the first read that shows the token without the scope (rm -f of the link itself): an rm
                # stub that does nothing keeps it there, so the write itself is what is tested
                stub = self.rm_stub('exit 0') if kind == 'link' else None
                rc, out, log = self.upload(None, '', path_first=stub, leftover=kind == 'link')
                for d in self.snaps.iterdir():
                    shutil.rmtree(d, ignore_errors=True)
                self.assertEqual(rc, 1, out)
                self.assertIn('could NOT be written', out.replace('\r\n', ''))
                self.assertNotIn('also written', out)
                self.assertEqual(list((note if kind == 'dir' else elsewhere).iterdir()), [])
                if kind == 'dir':
                    note.rmdir()
                else:
                    note.unlink()

    def test_a_note_that_cannot_be_made_is_reported_as_not_written(self):
        (self.w.home / '.local').write_text('a file where the state directory should be\n')
        self.github([BLOB_A, BLOB_B], [])
        self.hook('remove-fail')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 1, out)
        self.assertIn('could NOT be written', out.replace('\r\n', ''))
        self.assertIn('could not drop admin:ssh_signing_key', out)

    def test_a_run_that_reads_the_token_without_the_scope_deletes_an_old_recovery_note_even_with_nothing_to_add(self):
        note = self.note_path()
        note.parent.mkdir(parents=True)
        note.write_text('stale\n')
        self.github([BLOB_A, BLOB_B], [BLOB_S])
        rc, out, log = self.upload(None, 'repo')
        self.assertEqual(rc, 0, out)
        self.assertFalse(note.exists())

    def test_a_token_that_still_holds_the_scope_keeps_the_recovery_note(self):
        note = self.note_path()
        note.parent.mkdir(parents=True)
        note.write_text('still needed\n')
        self.github([BLOB_A, BLOB_B], [BLOB_S])
        rc, out, log = self.upload(None, 'admin:ssh_signing_key')
        self.assertEqual(rc, 0, out)
        self.assertEqual(note.read_text(), 'still needed\n')

    def test_an_unreadable_scope_header_does_not_stop_a_run_that_has_nothing_to_add(self):
        self.github([BLOB_A, BLOB_B], [BLOB_S])
        self.hook('no-header')
        rc, out, log = self.upload(None, '')
        self.assertEqual(rc, 0, out)
        self.assertNotIn('auth refresh', log)
        self.assertNotIn('ssh-key add', log)

    def test_an_unreadable_scope_header_stops_a_run_that_has_a_key_to_add_before_anything_is_asked_or_added(self):
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.github([BLOB_A], [BLOB_S])
        _, _, allow = self.preview()
        self.hook('no-header')
        rc, out, log = self.upload(allow, self.FULL)
        self.assertNotEqual(rc, 0, out)
        self.assertIn('cannot read the gh token', out)
        self.assertNotIn('auth refresh', log)
        self.assertNotIn('ssh-key add', log)

    def test_a_signal_during_the_first_upload_stops_before_the_second(self):
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.w.ssh('id_ed25519_sk_backup2', '222', BLOB_X)
        self.github([BLOB_A], [BLOB_S])
        _, _, allow = self.preview()
        self.hook('add-signal', 'TERM')
        rc, out, log = self.upload(allow, self.FULL)
        self.assertEqual(rc, 143, out)
        self.assertEqual(len(self.uploaded()), 1)
        self.assertEqual(log.count('ssh-key add'), 1)

    def test_the_allowlist_never_names_more_than_the_lines_do(self):
        self.w.ssh('id_ed25519_sk_backup', '222', BLOB_B)
        self.w.ssh('id_ed25519_sk_backup2', '222', BLOB_X)
        self.github([BLOB_A], [])
        lines, _, allow = self.preview()
        shown = '\n'.join(lines)
        self.assertEqual(len(lines), len(allow))
        for entry in allow:
            self.assertIn(f'/.ssh/{entry.split(" ", 1)[1]} ', shown)
        self.assertIn('id_ed25519_sk_signing.pub as a signing key', shown)


class MakeRunner(Base):
    """make_runner on Ctrl-C: the child finishes its own INT handler (it may be dropping a token scope) and its status is returned."""

    CHILD = """
import os, signal, sys, time
def on_int(*_):
    time.sleep(0.6)  # the cleanup the parent must wait for
    open(sys.argv[2], 'w').write('cleaned up')
    sys.exit(130)
signal.signal(signal.SIGINT, on_int)
open(sys.argv[1], 'w').write(str(os.getpid()))
time.sleep(30)
"""

    def test_ctrl_c_lets_the_child_finish_its_handler_and_returns_its_status(self):
        import signal
        import threading
        pidfile, done = self.w.tmp / 'child.pid', self.w.tmp / 'child.done'
        before = signal.getsignal(signal.SIGINT)

        def ctrl_c():  # the terminal sends INT to every process of the foreground group
            for _ in range(200):
                if pidfile.exists() and pidfile.read_text():
                    break
                time.sleep(0.05)
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(int(pidfile.read_text()), signal.SIGINT)

        timer = threading.Thread(target=ctrl_c)
        timer.start()
        rc = self.sync.make_runner([sys.executable, '-c', self.CHILD, str(pidfile), str(done)])
        timer.join()
        self.assertEqual(rc, 130)
        self.assertEqual(done.read_text(), 'cleaned up')
        self.assertIs(signal.getsignal(signal.SIGINT), before)  # the handler is put back

    def test_a_child_killed_by_a_signal_is_reported_as_128_plus_the_signal(self):
        self.assertEqual(self.sync.make_runner([sys.executable, '-c', 'import os, signal; os.kill(os.getpid(), signal.SIGTERM)']), 143)

    def test_the_handler_is_restored_even_when_the_previous_one_was_not_a_python_function(self):
        import signal
        before = signal.getsignal(signal.SIGINT)
        self.sync.make_runner([sys.executable, '-c', 'pass'])
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_make_that_re_raises_sigint_after_its_recipe_handled_it_gives_130(self):
        import signal
        import threading
        mk = self.w.tmp / 'Makefile'
        pids, done = self.w.tmp / 'pids', self.w.tmp / 'recipe.done'
        mk.write_text(f"all:\n\t@trap 'sleep 0.5; echo cleaned > {done}; exit 130' INT; echo $$$$ $$PPID > {pids}; "
                      "while :; do sleep 0.1; done\n")

        def ctrl_c():  # the terminal sends INT to make and to its recipe alike
            for _ in range(200):
                if pids.exists() and pids.read_text().strip().count(' ') == 1:
                    break
                time.sleep(0.05)
            recipe, make = (int(x) for x in pids.read_text().split())
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(make, signal.SIGINT)
            os.kill(recipe, signal.SIGINT)

        thread = threading.Thread(target=ctrl_c)
        thread.start()
        with mock.patch.object(self.sync, 'ROOT', self.w.tmp):
            rc = self.sync.make_runner(['make', '-f', str(mk)])
        thread.join()
        self.assertEqual(rc, 130)
        self.assertEqual(done.read_text().strip(), 'cleaned')


class Terminal(Base):
    """The real script on a pseudo-terminal, a stub make that reads a PIN, and a sentinel PIN that must never be echoed."""

    def drive(self, script, env):
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(sys.executable, self.w.argv('--apply'), env)
        full = b''
        out = b''
        deadline = time.time() + 90

        def pump(seconds=1):
            nonlocal full, out
            if select.select([fd], [], [], seconds)[0]:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    return False
                if not chunk:
                    return False
                full += chunk
                out += chunk
            return True

        for expect, send in script:
            while expect.encode() not in out and time.time() < deadline:
                if not pump():
                    break
            self.assertIn(expect.encode(), out, full.decode(errors='replace'))
            out = out[out.index(expect.encode()) + len(expect):]
            text = send() if callable(send) else send
            if text is not None:
                os.write(fd, text.encode() + b'\n')
        while time.time() < deadline:
            if pump():
                continue
            break
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status), full.decode(errors='replace')

    def test_a_pin_typed_into_the_fix_target_never_appears_anywhere_in_the_transcript_or_on_a_command_line(self):
        w = self.w
        w.put('pin-222', 'PIN: Not set\n')
        (w.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
        w.gh([BLOB_A], [BLOB_S])
        make = w.bin / 'make'
        make.write_text(MAKE)
        make.chmod(0o755)
        (w.state / 'effect-ssh-keys.py').write_text(
            'import os\nfrom pathlib import Path\ns = Path(os.environ["STATE"])\n(s / "pin-222").write_text("PIN: 8 attempt(s) remaining\\n")\n'
            f'(Path(os.environ["HOME"]) / ".ssh/id_ed25519_sk_backup.pub").write_text("sk-ssh-ed25519@openssh.com {BLOB_B} yubikey-222\\n")\n')
        (w.state / 'effect-github-ssh-keys.py').write_text(
            'import os\nfrom pathlib import Path\n(Path(os.environ["STATE"]) / "gh-keys").write_text('
            f'"sk-ssh-ed25519@openssh.com {BLOB_A}\\nsk-ssh-ed25519@openssh.com {BLOB_B}\\n")\n')
        env = w.env(MAKEFLAGS='-j3 APPLY=1', MAKELEVEL='1', MAKEFILES='/nonexistent.mk', GNUMAKEFLAGS='-j9')
        code, out = self.drive([('run? [y/N/q]', 'y'),
                                ('Unplug every key but 222', lambda: (w.plug('222\n'), '')[1]),
                                ('Enter the PIN: ', SENTINEL_PIN),
                                ('Plug the other key(s) back in', lambda: (w.plug(BOTH), '')[1]),
                                ('run? [y/N/q]', 'y')], env)
        self.assertEqual(code, 0, out)
        self.assertNotIn(SENTINEL_PIN, out)  # the whole transcript, not only what follows the last prompt
        self.assertEqual((w.state / 'pin-length').read_text(), str(len(SENTINEL_PIN)))  # the stub did receive it
        log = (w.state / 'make.log').read_text()
        self.assertNotIn(SENTINEL_PIN, log)
        unset = 'MAKEFLAGS=unset MAKEFILES=unset GNUMAKEFLAGS=unset MAKELEVEL=unset'
        self.assertEqual(log.splitlines(), [f'ssh-keys | {unset} sync=1 serial=222', f'github-ssh-keys | {unset} sync=1 serial='])
        self.assertIn('every step is done: the keys are equivalent', out)


class Cli(Base):
    def run_cli(self, *args):
        r = subprocess.run(self.w.argv(*args), capture_output=True, text=True, env=self.w.env(), stdin=subprocess.DEVNULL,
                           timeout=120)
        return r.returncode, r.stdout, r.stderr

    def test_exit_codes_of_the_plan(self):
        self.assertEqual(self.run_cli()[0], 0)
        self.assertIn('nothing to do', self.run_cli()[1])
        self.w.put('pin-222', 'PIN: Not set\n')
        code, out, _ = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn('make ssh-keys', out)
        self.assertEqual(self.run_cli('12x')[0], 3)
        self.assertEqual(self.run_cli('111', '999')[0], 3)

    def test_the_idempotent_second_run_after_a_full_fix(self):
        self.w.put('pin-222', 'PIN: Not set\n')
        self.assertEqual(self.run_cli()[0], 1)
        self.w.put('pin-222', PIN_OK + '\n')
        self.assertEqual(self.run_cli()[0], 0)
        self.assertEqual(self.run_cli()[0], 0)

    def make(self, *args, env=None, goal='yubikey-sync'):
        base = {k: v for k, v in os.environ.items() if k not in ('MAKEFLAGS', 'MFLAGS', 'MAKELEVEL', 'MAKEFILES', 'GNUMAKEFLAGS',
                                                                  'SERIALS', 'APPLY')}
        return subprocess.run(['make', '--no-print-directory', '-C', str(ROOT), goal, *args], capture_output=True,
                              text=True, env={**base, **(env or {})}, timeout=120, stdin=subprocess.DEVNULL)

    def test_the_make_target_rejects_bad_serials_and_apply_before_any_recipe(self):
        for args, text in ((['SERIALS=1x'], 'SERIALS takes digits and spaces only'), (['APPLY=2'], 'APPLY takes 0, 1 or nothing'),
                           (['SERIALS=1 2;id'], 'SERIALS takes digits'), (['APPLY=11'], 'APPLY takes 0, 1 or nothing'),
                           (['APPLY=1 1'], 'APPLY takes 0, 1 or nothing'), (['yubikey-check', 'SERIALS=1x'], 'SERIALS takes digits and spaces only')):
            r = self.make(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(text, r.stderr)
            self.assertNotIn('yubikey-sync: exit', r.stdout)  # it stopped in make, before the script
            self.assertNotIn('yubikey-check: exit', r.stdout)

    def test_make_never_expands_a_serials_or_apply_value_it_rejects(self):
        for name in ('SERIALS', 'APPLY'):
            marker = self.w.tmp / f'expanded-{name}'
            payload = f'$(shell touch {marker})'
            r = self.make(f'{name}={payload}')
            self.assertEqual(r.returncode, 2, name)
            self.assertFalse(marker.exists(), f'{name} was expanded on the command line')
            self.assertIn('takes', r.stderr)
            r = self.make(env={name: payload})  # the same value from the environment
            self.assertEqual(r.returncode, 2, name)
            self.assertFalse(marker.exists(), f'{name} was expanded from the environment')
        r = self.make('SERIALS=$$(touch x)')
        self.assertEqual(r.returncode, 2)
        # the same guard covers make yubikey-check, and it is rejected before the check (so before any key is read)
        marker = self.w.tmp / 'expanded-check'
        r = self.make(f'SERIALS=$(shell touch {marker})', goal='yubikey-check')
        self.assertEqual((r.returncode, marker.exists()), (2, False))
        self.assertIn('SERIALS takes digits and spaces only', r.stderr)
        self.assertNotIn('yubikey-check: exit', r.stdout)

    def test_a_caller_cannot_override_the_goals_to_skip_the_guard(self):
        marker = self.w.tmp / 'expanded-goals'
        for args, env in ((['MAKECMDGOALS=other', f'SERIALS=$(shell touch {marker})'], None),
                          ([f'SERIALS=$(shell touch {marker})'], {'MAKECMDGOALS': 'other'})):
            r = self.make(*args, env=env)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn('MAKECMDGOALS must not be set by the caller', r.stderr)
            self.assertFalse(marker.exists())

    def test_bare_make_help_parallel_and_recursive_make_still_work(self):
        for argv in ([], ['help'], ['-j', '2', 'help']):
            r = subprocess.run(['make', '--no-print-directory', '-C', str(ROOT), *argv], capture_output=True, text=True,
                               env=self.clean_env(), timeout=120, stdin=subprocess.DEVNULL)
            self.assertEqual(r.returncode, 0, (argv, r.stderr))
            self.assertIn('Usage:', r.stdout)
        outer = self.w.tmp / 'outer.mk'
        outer.write_text(f'all:\n\t@$(MAKE) --no-print-directory -C {ROOT} help\n')
        r = subprocess.run(['make', '-f', str(outer)], capture_output=True, text=True, env=self.clean_env(), timeout=120,
                           stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Usage:', r.stdout)
        for args, env in ((['MAKECMDGOALS=other'], None), ([], {'MAKECMDGOALS': 'other'})):
            r = subprocess.run(['make', '--no-print-directory', '-C', str(ROOT), 'help', *args], capture_output=True, text=True,
                               env={**self.clean_env(), **(env or {})}, timeout=120, stdin=subprocess.DEVNULL)
            self.assertEqual(r.returncode, 2, (args, env))
            self.assertIn('MAKECMDGOALS must not be set by the caller', r.stderr)

    def clean_env(self):
        return {k: v for k, v in os.environ.items() if k not in ('MAKEFLAGS', 'MFLAGS', 'MAKELEVEL', 'MAKEFILES', 'GNUMAKEFLAGS',
                                                                  'SERIALS', 'APPLY', 'MAKECMDGOALS')}

    def test_an_unrelated_apply_value_does_not_break_yubikey_check(self):
        env = self.w.env(PATH=f'{self.w.bin}:{os.environ["PATH"]}', LAPTOP_SETUP_CONFIG=str(self.w.config), APPLY='2')
        r = self.make('SERIALS=111 222', env=env, goal='yubikey-check')
        self.assertNotIn('APPLY', r.stderr)
        self.assertTrue(r.stdout.splitlines()[-1].startswith('yubikey-check: exit'), r.stdout + r.stderr)
        r = self.make('SERIALS=111 222', env=env)  # the sync target still rejects it
        self.assertIn('APPLY takes 0, 1 or nothing', r.stderr)

    def test_the_real_recipe_wraps_the_exit_code_and_prints_the_script_status_last(self):
        env = self.w.env(PATH=f'{self.w.bin}:{os.environ["PATH"]}', LAPTOP_SETUP_CONFIG=str(self.w.config))
        # the Makefile puts Homebrew's bin first, ahead of the stubs and in front of a real ykman: a command-line PATH wins
        path = f'PATH={env["PATH"]}'
        r = self.make('SERIALS=111 222', path, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1].split(' (')[0], 'yubikey-sync: exit 0')
        self.w.put('pin-222', 'PIN: Not set\n')
        r = self.make('SERIALS=111 222', path, env=env)
        self.assertEqual(r.returncode, 2)  # GNU make wraps the recipe's exit 1
        self.assertEqual(r.stdout.splitlines()[-1].split(' (')[0], 'yubikey-sync: exit 1')
        self.assertIn('make ssh-keys', r.stdout)
        r = self.make('SERIALS=111 999', path, env=env)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout.splitlines()[-1].split(' (')[0], 'yubikey-sync: exit 3')
        r = self.make('APPLY=1', 'SERIALS=111 222', path, env=env)  # no terminal here
        self.assertEqual(r.stdout.splitlines()[-1].split(' (')[0], 'yubikey-sync: exit 3')
        self.assertFalse((self.w.state / 'make.log').exists())


if __name__ == '__main__':
    unittest.main()
