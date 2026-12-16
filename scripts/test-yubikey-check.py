#!/usr/bin/env python3
"""Tests for scripts/yubikey-check.py (make yubikey-check): stubbed ykman, age-plugin-yubikey and gh, a temporary home.

No YubiKey, PIN, touch or network is used, and the real ~/.ssh and config.yml are never read. Every run of the script has
PATH set to the stub directory alone (stubs use /bin/sh builtins only) and YUBIKEY_CHECK_NO_BREW=1, so no real tool on the
host (Homebrew's ykman, gh, age-plugin-yubikey) can be reached.
"""
import base64
import collections
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts/yubikey-check.py'
BLOB_A = 'AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
BLOB_B = 'AAAAC3NzaC1lZDI1NTE5AAAAIBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB'
BLOB_S = 'AAAAC3NzaC1lZDI1NTE5AAAAISSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSS'


def bech32(hrp, data):
    """A valid bech32 string (the checksum is computed here, independently of the script's validator)."""
    charset = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l'
    gen = (0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)

    def polymod(values):
        chk = 1
        for v in values:
            top, chk = chk >> 25, ((chk & 0x1ffffff) << 5) ^ v
            for i in range(5):
                if (top >> i) & 1:
                    chk ^= gen[i]
        return chk
    values = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp] + [charset.index(c) for c in data]
    mod = polymod(values + [0] * 6) ^ 1
    return hrp + '1' + data + ''.join(charset[(mod >> 5 * (5 - i)) & 31] for i in range(6))




def wire(*fields):
    """An SSH public key blob: length-prefixed strings."""
    return base64.b64encode(b''.join(len(f).to_bytes(4, 'big') + f for f in fields)).decode()


ED = wire(b'ssh-ed25519', bytes(32))
RSA = wire(b'ssh-rsa', b'\x01\x00\x01', b'\x00' + bytes([200]) * 255)
REC = {'111': bech32('age1yubikey', 'ppppppppqqqqqqqq'), '222': bech32('age1yubikey', 'qqqqqqqqzzzzzzzz')}
TAG = {'111': bech32('age1tag', 'ppppppppqqqqqqqq'), '222': bech32('age1tag', 'qqqqqqqqzzzzzzzz')}
PIN_OK = 'PIN: 8 attempt(s) remaining'
ALL_ROWS = ['piv-age', 'recipients:laptop-secrets', 'recipients:health', 'recipients:house', 'fido-pin', 'ssh-sk',
            'github-auth', 'github-signing', 'git-signers', 'fleet-signer', 'otp-slot2', 'hardware']
NAMES = ('laptop-secrets', 'health', 'house')


def printing(lines):
    """Shell text that prints the lines using only builtins."""
    return "printf '%s\\n' " + ' '.join(shlex.quote(line) for line in lines) if lines else ':'


class Check(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / 'home'
        (self.home / '.ssh').mkdir(parents=True)
        (self.home / '.config/git').mkdir(parents=True)
        self.bin = self.tmp / 'bin'
        self.bin.mkdir()
        # a copy of the script in a scratch checkout, so this repository's own chrome-bookmarks/recipients is not read
        self.repo = self.tmp / 'repo'
        (self.repo / 'scripts').mkdir(parents=True)
        self.script = self.repo / 'scripts/yubikey-check.py'
        shutil.copy(SCRIPT, self.script)
        self.config = self.tmp / 'config.yml'
        self.config.write_text('')
        self.ykman_log, self.gh_log = self.tmp / 'ykman.log', self.tmp / 'gh.log'
        self.age_calls = self.tmp / 'age-calls'
        self.pin = collections.defaultdict(lambda: PIN_OK)
        self.slot2 = collections.defaultdict(lambda: 'programmed')
        self.serials = ['111', '222']
        self.plugged(['111', '222'])
        self.age({'111': [REC['111']], '222': [REC['222']]})
        self.gh({'keys': [], 'ssh_signing_keys': []})
        self.dirs = {}
        self.env_extra = {}
        self.explicit = True  # False: no YUBIKEY_SYNC_RECIPIENTS, the script searches ~/src and the vault checkout itself
        self.proc = self.tmp / 'proc'  # a stand-in for /proc: no scdaemon or yubikey-agent runs unless a test adds one
        self.proc.mkdir()
        self.process('1', 'systemd')  # a real /proc always lists something; an empty listing counts as unknown

    def process(self, pid, comm):
        (self.proc / pid).mkdir()
        (self.proc / pid / 'comm').write_text(comm + '\n')

    # stubs ---------------------------------------------------------------------------------------------------------

    def tool(self, name, body):
        path = self.bin / name
        path.write_text(f'#!/bin/sh\n{body}\n')
        path.chmod(0o755)

    def plugged(self, serials):
        self.serials = serials
        cases = ''.join(
            f'  "{s} fido") {printing(self.pin[s].split(chr(10)))};;\n  "{s} otp") {printing(["Slot 2: " + self.slot2[s]])};;\n'
            f'  "{s} info") {printing(["Device type: YubiKey 5C NFC", "Firmware version: 5.7.4"])};;\n' for s in serials)
        self.tool('ykman', f'''printf '%s\\n' "$*" >> {self.ykman_log}
if [ "$1 $2" = "list --serials" ]; then {printing(serials)}; exit 0; fi
[ "$1" = --device ] || exit 1
case "$2 $3" in
{cases}  *) exit 1;;
esac''')

    def age(self, recs):
        lines = []
        for s, rs in recs.items():
            for r in rs:
                lines += [f'# Serial: {s}, Slot: 1', '#   Name: age identity x', r, '']
        self.age_raw(lines)

    def age_raw(self, lines, rc=0):
        self.tool('age-plugin-yubikey', f'printf x >> {self.age_calls}\n{printing(lines)}\nexit {rc}')

    def gh(self, lists, raw=None):
        outs = {kind: [f'sk-ssh-ed25519@openssh.com {b}' for b in blobs] for kind, blobs in lists.items()}
        if raw is not None:
            outs = {kind: raw for kind in outs}
        cases = ''.join(f'  {shlex.quote(f"api --hostname github.com user/{kind} --paginate --jq .[].key")}) {printing(lines)};;\n'
                        for kind, lines in outs.items())
        self.tool('gh', f'''printf '%s\\n' "$*" >> {self.gh_log}
case "$*" in
{cases}  *) exit 1;;
esac''')

    def stub(self, name, serial, blob, comment=None):
        comment = f'yubikey-{serial}' if comment is None else comment
        (self.home / '.ssh' / f'{name}.pub').write_text(f'sk-ssh-ed25519@openssh.com {blob} {comment}\n'.replace(' \n', '\n'))

    def recipients(self, name, text, parent='o'):
        d = self.home / 'src' / parent / name
        d.mkdir(parents=True, exist_ok=True)
        (d / 'recipients').write_text(text)
        self.dirs.setdefault(name, []).append(str(d / 'recipients'))

    # runs ----------------------------------------------------------------------------------------------------------

    def run_check(self, *args, as_json=True):
        files = [p for paths in self.dirs.values() for p in paths]
        env = {'PATH': str(self.bin), 'HOME': str(self.home), 'YUBIKEY_CHECK_NO_BREW': '1', 'YUBIKEY_CHECK_PLATFORM': 'linux',
               'YUBIKEY_CHECK_PROC_DIR': str(self.proc), **self.env_extra}
        if self.explicit:
            env['YUBIKEY_SYNC_RECIPIENTS'] = ':'.join(files)
        return subprocess.run([sys.executable, '-I', str(self.script), *(['--json'] if as_json else []), '--home', str(self.home),
                               '--config', str(self.config), *args], capture_output=True, text=True, env=env, timeout=60)

    def rows(self, *args):
        r = self.run_check(*args)
        return r.returncode, (json.loads(r.stdout) if r.stdout.strip() else {}), r.stderr

    def statuses(self, data, row):
        return {s: v['status'] for s, v in data['rows'][row].items()}

    def everything(self):
        """Both keys equal on every row; 111 holds the single signing key."""
        listing = f'# YubiKey 111\n{REC["111"]}\n# YubiKey 222\n{REC["222"]}\n'
        self.dirs = {}
        for name in NAMES:
            self.recipients(name, listing)
        self.stub('id_ed25519_sk', '111', BLOB_A)
        self.stub('id_ed25519_sk_backup', '222', BLOB_B)
        self.stub('id_ed25519_sk_signing', '111', BLOB_S)
        self.gh({'keys': [BLOB_A, BLOB_B], 'ssh_signing_keys': [BLOB_S]})
        (self.home / '.config/git/allowed_signers').write_text(
            f'# me sk-ssh-ed25519@openssh.com {BLOB_B}\nme namespaces="git" sk-ssh-ed25519@openssh.com {BLOB_S}\n')
        self.config.write_text('agent_swarm_allowed_signers:\n'
                               f'  - "sk-ssh-ed25519@openssh.com {BLOB_A} a"\n  - "sk-ssh-ed25519@openssh.com {BLOB_B} b"\nother: 1\n')

    # tests ---------------------------------------------------------------------------------------------------------

    def test_equivalent_keys_exit_zero_with_the_exact_row_set(self):
        self.everything()
        code, data, _ = self.rows()
        self.assertEqual((code, data['differ'], data['unchecked']), (0, [], []))
        self.assertEqual(data['serials'], ['111', '222'])
        self.assertEqual(list(data['rows']), ALL_ROWS)
        for row in ALL_ROWS:
            expected = {'111': 'info', '222': 'info'} if row == 'hardware' else (
                {'111': 'yes', '222': 'n/a'} if row in ('github-signing', 'git-signers') else {'111': 'yes', '222': 'yes'})
            self.assertEqual(self.statuses(data, row), expected, row)
        self.assertIn('held by 111', data['rows']['git-signers']['222']['detail'])

    def test_nothing_real_is_reachable_and_an_absent_ykman_exits_three(self):
        shutil.rmtree(self.bin)
        self.bin.mkdir()
        r = self.run_check()
        self.assertEqual(r.returncode, 3)
        self.assertIn('ykman is not installed', r.stderr)
        # Homebrew's directory is appended last, and not at all with YUBIKEY_CHECK_NO_BREW=1
        spec = importlib.util.spec_from_file_location('yubikey_check', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        probe = [sys.executable, '-c', 'import os; print(os.environ["PATH"])']
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(PATH='/first:/second')
        os.environ.pop('YUBIKEY_CHECK_NO_BREW', None)
        self.assertEqual(mod.run(probe)[1].strip(), '/first:/second:/opt/homebrew/bin')
        os.environ['YUBIKEY_CHECK_NO_BREW'] = '1'
        self.assertEqual(mod.run(probe)[1].strip(), '/first:/second')

    def test_a_key_missing_from_one_recipients_file_and_the_signing_key_not_on_github(self):
        self.everything()
        self.recipients('health', f'# YubiKey 111\n{REC["111"]}\n')
        self.dirs['health'] = [str(self.home / 'src/o/health/recipients')]
        self.gh({'keys': [BLOB_A, BLOB_B], 'ssh_signing_keys': []})
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertEqual(set(data['differ']), {'recipients:health', 'github-signing'})
        self.assertEqual(data['problems']['recipients:health'], 'differs: missing on 222')
        self.assertEqual(data['problems']['github-signing'], 'missing on 111')
        self.assertIn('make github-ssh-keys', data['fix']['github-signing'])

    def test_a_missing_fido_pin_and_ssh_key_differ_and_hide_dependent_rows(self):
        self.everything()
        (self.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
        self.pin['222'] = 'PIN: Not set'
        self.plugged(['111', '222'])
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertTrue({'fido-pin', 'ssh-sk', 'github-auth', 'fleet-signer'} <= set(data['differ']))
        self.assertIn('no SSH key file', data['rows']['github-auth']['222']['detail'])

    def test_both_keys_missing_a_required_row_is_a_problem_but_an_optional_one_is_not(self):
        self.everything()
        self.pin['111'] = self.pin['222'] = 'PIN: Not set'
        self.slot2['111'] = self.slot2['222'] = 'empty'
        self.config.write_text('')
        self.plugged(['111', '222'])
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertEqual(data['differ'], ['fido-pin'])
        self.assertEqual(data['problems']['fido-pin'], 'missing on all keys')
        self.assertEqual(self.statuses(data, 'fleet-signer'), {'111': 'NO', '222': 'NO'})
        self.assertEqual(self.statuses(data, 'otp-slot2'), {'111': 'NO', '222': 'NO'})

    def test_otp_slot_is_optional_and_mixed_means_a_difference(self):
        self.everything()
        self.slot2['222'] = 'empty'
        self.plugged(['111', '222'])
        code, data, _ = self.rows()
        self.assertEqual((code, data['differ']), (1, ['otp-slot2']))
        self.assertIn('occupancy only', data['rows']['otp-slot2']['111']['detail'])
        self.assertEqual(data['rows']['hardware']['111']['detail'], 'YubiKey 5C NFC fw 5.7.4')

    def test_otp_is_skipped_on_macos_unless_asked(self):
        self.everything()
        self.env_extra['YUBIKEY_CHECK_PLATFORM'] = 'darwin'
        code, data, _ = self.rows()
        self.assertEqual((code, data['unchecked']), (2, ['otp-slot2']))
        self.assertIn('Input Monitoring', data['rows']['otp-slot2']['111']['detail'])
        self.assertNotIn(' otp ', self.ykman_log.read_text())
        code, data, _ = self.rows('--otp')
        self.assertEqual((code, data['unchecked']), (0, []))
        self.assertIn(' otp ', self.ykman_log.read_text())

    def test_swarm_signer_list_stops_at_the_next_key_and_skips_comments(self):
        self.everything()
        self.config.write_text(f'agent_swarm_allowed_signers:\n  - "sk-ssh-ed25519@openssh.com {BLOB_A} a"\n'
                               f'  # - "sk-ssh-ed25519@openssh.com {BLOB_B} b"\nother:\n  - "sk-ssh-ed25519@openssh.com {BLOB_B} b"\n')
        code, data, _ = self.rows()
        self.assertEqual((code, data['differ']), (1, ['fleet-signer']))
        self.assertEqual(self.statuses(data, 'fleet-signer'), {'111': 'yes', '222': 'NO'})

    def test_swarm_signer_flow_lists_are_read(self):
        self.everything()
        a, b = f'sk-ssh-ed25519@openssh.com {BLOB_A} a', f'sk-ssh-ed25519@openssh.com {BLOB_B} b'
        for text in (f'agent_swarm_allowed_signers: ["{a}", "{b}"]\n', f"agent_swarm_allowed_signers: ['{a}', '{b}']  # both\n",
                     f'agent_swarm_allowed_signers: [\n  "{a}",\n  "{b}",\n]\nother: 1\n'):
            self.config.write_text(text)
            code, data, _ = self.rows()
            self.assertEqual((code, data['differ']), (0, []), text)
        self.config.write_text(f'agent_swarm_allowed_signers: ["{a}"]\n')
        self.assertEqual(self.rows()[1]['differ'], ['fleet-signer'])

    def test_a_commented_out_allowed_signers_entry_does_not_count(self):
        self.everything()
        (self.home / '.config/git/allowed_signers').write_text(f'# me sk-ssh-ed25519@openssh.com {BLOB_S}\n')
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(data, 'git-signers'), {'111': 'NO', '222': 'n/a'})

    def test_unreadable_gh_is_unknown_not_missing_and_the_gh_arguments_are_pinned(self):
        self.everything()
        self.tool('gh', 'exit 1')
        code, data, _ = self.rows()
        self.assertEqual((code, data['differ']), (2, []))
        self.assertEqual(set(data['unchecked']), {'github-auth', 'github-signing'})
        self.gh({'keys': [BLOB_A, BLOB_B], 'ssh_signing_keys': [BLOB_S]})
        self.rows()
        calls = self.gh_log.read_text().splitlines()
        self.assertIn('api --hostname github.com user/keys --paginate --jq .[].key', calls)
        self.assertIn('api --hostname github.com user/ssh_signing_keys --paginate --jq .[].key', calls)
        self.gh({'keys': [], 'ssh_signing_keys': []}, raw=['<html>rate limited</html>'])
        code, data, _ = self.rows()
        self.assertEqual((code, set(data['unchecked']) >= {'github-auth', 'github-signing'}), (2, True))
        self.config.unlink()
        self.gh({'keys': [BLOB_A, BLOB_B], 'ssh_signing_keys': [BLOB_S]})
        self.assertIn('fleet-signer', self.rows()[1]['unchecked'])

    def test_a_missing_tool_makes_only_its_rows_unchecked(self):
        self.everything()
        (self.bin / 'gh').unlink()
        (self.bin / 'age-plugin-yubikey').unlink()
        code, data, _ = self.rows()
        self.assertEqual(code, 2)
        self.assertEqual(set(data['unchecked']), {'piv-age', 'recipients:laptop-secrets', 'recipients:health',
                                                  'recipients:house', 'github-auth', 'github-signing'})
        self.assertEqual(self.statuses(data, 'fido-pin'), {'111': 'yes', '222': 'yes'})

    def test_unreadable_ssh_directory_leaves_the_ssh_rows_unchecked(self):
        self.everything()
        if os.geteuid() == 0:
            self.skipTest('root can read everything')
        (self.home / '.ssh').chmod(0)
        self.addCleanup((self.home / '.ssh').chmod, 0o700)
        code, data, _ = self.rows()
        self.assertEqual(code, 2)
        self.assertTrue({'ssh-sk', 'github-auth', 'github-signing', 'fleet-signer'} <= set(data['unchecked']))

    def test_a_key_with_no_age_slot_differs(self):
        self.everything()
        self.age({'111': [REC['111']]})
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertIn('piv-age', data['differ'])
        self.assertIn('recipients:house', data['differ'])

    def test_a_busy_card_or_failed_plugin_makes_the_age_rows_unchecked_and_kills_nothing(self):
        self.everything()
        for lines, rc in ((['Error: Failed to connect to the card: Sharing violation'], 1),
                          (['# Serial: 111, Slot: 1', 'age1yubikey1aaaaaaaaaa', 'Failed to open the reader'], 0),
                          (['the reader is busy'], 0), (['no header at all'], 0)):
            self.age_raw(lines, rc)
            code, data, _ = self.rows()
            self.assertEqual(code, 2, lines)
            self.assertEqual(set(data['unchecked']), {'piv-age', 'recipients:laptop-secrets', 'recipients:health',
                                                      'recipients:house'}, lines)
            self.assertEqual(data['rows']['piv-age']['111']['status'], '?')
            self.assertIn('gpgconf --kill scdaemon', data['rows']['piv-age']['111']['detail'])
            self.assertEqual(data['differ'], [])

    def test_an_empty_listing_means_the_card_answered_and_every_key_lacks_an_identity(self):
        self.everything()
        self.age_raw([])
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(data, 'piv-age'), {'111': 'NO', '222': 'NO'})
        self.assertEqual(data['problems']['piv-age'], 'missing on all keys')

    def test_the_plugin_is_never_run_while_scdaemon_or_yubikey_agent_runs(self):
        self.everything()
        for pid, comm in (('4242', 'scdaemon'), ('4343', 'yubikey-agent')):
            self.process(pid, comm)
            code, data, _ = self.rows()
            self.assertFalse(self.age_calls.exists(), comm)
            self.assertEqual(code, 2)
            self.assertEqual(set(data['unchecked']), {'piv-age', 'recipients:laptop-secrets', 'recipients:health',
                                                      'recipients:house'})
            for serial in ('111', '222'):
                self.assertEqual(data['rows']['piv-age'][serial]['status'], '?')
                self.assertIn('scdaemon/yubikey-agent is running; the plugin would signal it',
                              data['rows']['piv-age'][serial]['detail'])
                self.assertIn('--force-piv', data['rows']['recipients:house'][serial]['detail'])
            shutil.rmtree(self.proc / pid)
        self.process('4444', 'bash')  # other processes do not matter
        self.assertEqual(self.rows()[0], 0)
        self.assertTrue(self.age_calls.exists())

    def test_force_piv_runs_the_plugin_anyway(self):
        self.everything()
        self.process('4242', 'scdaemon')
        code, data, _ = self.rows('--force-piv')
        self.assertEqual((code, data['unchecked']), (0, []))
        self.assertEqual(self.age_calls.read_text(), 'x')

    def test_without_proc_the_lookup_uses_pgrep(self):
        self.everything()
        self.env_extra['YUBIKEY_CHECK_PROC_DIR'] = str(self.tmp / 'no-such-proc')
        self.tool('pgrep', 'exit 1')
        self.assertEqual(self.rows()[0], 0)
        self.age_calls.unlink()
        self.tool('pgrep', '[ "$2" = scdaemon ]')
        code, data, _ = self.rows()
        self.assertEqual((code, data['rows']['piv-age']['111']['status']), (2, '?'))
        self.assertFalse(self.age_calls.exists())
        (self.bin / 'pgrep').unlink()  # cannot look: assume it runs
        self.assertEqual(self.rows()[0], 2)
        self.assertFalse(self.age_calls.exists())

    def test_an_unreadable_process_listing_counts_as_an_agent_that_may_be_running(self):
        self.everything()
        if os.geteuid() == 0:
            self.skipTest('root can read everything')
        self.process('4242', 'scdaemon')
        self.proc.chmod(0)
        try:
            code, data, _ = self.rows()
        finally:
            self.proc.chmod(0o755)
        self.assertFalse(self.age_calls.exists())
        self.assertEqual((code, data['rows']['piv-age']['111']['status']), (2, '?'))
        self.assertIn('--force-piv', data['rows']['piv-age']['111']['detail'])

    def test_a_comm_file_that_cannot_be_read_counts_as_an_agent_that_may_be_running(self):
        self.everything()
        if os.geteuid() == 0:
            self.skipTest('root can read everything')
        self.process('4242', 'scdaemon')
        (self.proc / '4242/comm').chmod(0)
        code, data, _ = self.rows()
        self.assertFalse(self.age_calls.exists())
        self.assertEqual((code, data['rows']['piv-age']['111']['status']), (2, '?'))
        # a process that ended between the listing and the read (its directory is gone too) is not a reason to refuse
        shutil.rmtree(self.proc / '4242')
        self.assertEqual(self.rows()[0], 0)
        self.assertTrue(self.age_calls.exists())

    def test_a_listed_process_whose_name_cannot_be_told_may_be_an_agent(self):
        self.everything()
        for name, write in (('empty comm', lambda: (self.proc / '4242/comm').write_text('')),
                            ('no comm', lambda: (self.proc / '4242/comm').unlink())):
            self.process('4242', 'bash')
            write()
            code, data, _ = self.rows()
            self.assertFalse(self.age_calls.exists(), name)
            self.assertEqual((code, data['rows']['piv-age']['111']['status']), (2, '?'), name)
            shutil.rmtree(self.proc / '4242')  # gone for good: not a reason to refuse
            self.assertEqual(self.rows()[0], 0, name)
            self.age_calls.unlink()

    def test_an_empty_process_listing_is_not_a_clean_one(self):
        self.everything()
        shutil.rmtree(self.proc / '1')
        code, data, _ = self.rows()
        self.assertFalse(self.age_calls.exists())
        self.assertEqual((code, data['rows']['piv-age']['111']['status']), (2, '?'))
        self.assertEqual(self.rows('--force-piv')[0], 0)

    def test_run_survives_a_timeout_subprocess_cannot_take(self):
        spec = importlib.util.spec_from_file_location('yubikey_check_run', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with mock.patch.object(mod.subprocess, 'run', side_effect=OverflowError('timestamp too large')):
            self.assertEqual(mod.run(['true'], timeout=1e308), (None, ''))

    def test_a_process_that_ends_during_the_scan_is_not_an_agent(self):
        spec = importlib.util.spec_from_file_location('yubikey_check_proc', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.process('4242', 'bash')
        real = Path.read_bytes

        def read(path):
            if path.parent.name == '4242':
                shutil.rmtree(path.parent)  # the process is gone
                raise ProcessLookupError(3, 'No such process')  # ESRCH, what /proc gives for a task that just exited
            return real(path)
        with mock.patch.dict(os.environ, {'YUBIKEY_CHECK_PROC_DIR': str(self.proc)}), mock.patch.object(Path, 'read_bytes', read):
            self.assertFalse(mod.agents_running())
        # gone only when the stat says ENOENT: any other answer (EACCES, success) leaves it unknown
        for failure in (PermissionError(13, 'denied'), None):
            self.process('4242', 'bash')
            real_stat = os.stat

            def stat(path, *args, **kwargs):
                if str(path).endswith('/4242'):
                    if failure:
                        raise failure
                    return real_stat(self.proc)  # it still exists
                return real_stat(path, *args, **kwargs)
            with mock.patch.dict(os.environ, {'YUBIKEY_CHECK_PROC_DIR': str(self.proc)}), mock.patch.object(Path, 'read_bytes', read), \
                    mock.patch.object(mod.os, 'stat', stat):
                self.assertTrue(mod.agents_running(), failure)

    def test_an_infinite_or_nan_timeout_falls_back_to_the_default(self):
        self.everything()
        for value in ('inf', '-inf', 'nan', '0', '-3', '1e308', '1e10', '3601', '1e999'):
            self.env_extra['YUBIKEY_CHECK_AGE_TIMEOUT'] = value
            code, data, err = self.rows()
            self.assertEqual((code, err, data['unchecked']), (0, '', []), value)

    def test_a_non_numeric_timeout_falls_back_to_the_default(self):
        self.everything()
        self.env_extra['YUBIKEY_CHECK_AGE_TIMEOUT'] = 'soon'
        self.assertEqual(self.rows()[0], 0)

    def test_a_hanging_plugin_times_out_as_unchecked(self):
        self.everything()
        self.tool('age-plugin-yubikey', 'while :; do :; done')
        self.env_extra['YUBIKEY_CHECK_AGE_TIMEOUT'] = '1'
        code, data, _ = self.rows()
        self.assertEqual((code, data['rows']['piv-age']['222']['status']), (2, '?'))

    def test_the_age_probe_runs_once(self):
        self.everything()
        self.tool('age-plugin-yubikey', f'printf x >> {self.tmp}/age-calls\n{printing(["# Serial: 111, Slot: 1", REC["111"], "# Serial: 222, Slot: 1", REC["222"]])}')
        self.rows()
        self.assertEqual((self.tmp / 'age-calls').read_text(), 'x')

    def test_plugin_0_6_0_tagged_recipients_and_comment_aliases(self):
        self.everything()
        out = ['# Serial: 111, Slot: 1', '#   Name: age identity x', '#   Recipient: ' + REC['111'], TAG['111'], '',
               '# Serial: 222, Slot: 1', '#   Name: age identity y', TAG['222'], '']
        self.age_raw(out)
        # the files list the older recipient for 111 and the tagged one for 222
        listing = f'{REC["111"]}\n# YubiKey 222\n{TAG["222"]}\n\n'
        self.dirs = {}
        for name in NAMES:
            self.recipients(name, listing)
        code, data, _ = self.rows()
        self.assertEqual((code, data['differ'], data['unchecked']), (0, [], []))
        self.assertEqual(self.statuses(data, 'recipients:house'), {'111': 'yes', '222': 'yes'})

    def test_a_recipient_comment_inside_an_identity_name_does_not_count(self):
        self.everything()
        self.age_raw(['# Serial: 111, Slot: 1', REC['111'], '',
                      '# Serial: 222, Slot: 1', '#   Name: Old Recipient: ' + REC['111'], REC['222'], ''])
        self.dirs = {}
        for name in NAMES:
            self.recipients(name, f'{REC["111"]}\n')
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(data, 'recipients:house'), {'111': 'yes', '222': 'NO'})

    def test_unicode_and_lone_cr_line_breaks_in_a_name_cannot_forge_a_recipient_line(self):
        self.everything()
        self.dirs = {}
        for name in NAMES:
            self.recipients(name, f'{REC["111"]}\n')
        for sep in ('\u2028', '\u2029', '\x85', '\x0b', '\x0c', '\r', '\x1c'):
            self.age_raw(['# Serial: 111, Slot: 1', REC['111'], '',
                          '# Serial: 222, Slot: 1', f'#   Name: x{sep}#   Recipient: {REC["111"]}', REC['222'], ''])
            code, data, _ = self.rows()
            self.assertEqual((code, self.statuses(data, 'recipients:house')), (1, {'111': 'yes', '222': 'NO'}), repr(sep))
            # a forged bare recipient line after the break is no more than the name that holds it
            self.age_raw(['# Serial: 111, Slot: 1', REC['111'], '', '# Serial: 222, Slot: 1', f'#   Name: x{sep}{REC["111"]}', ''])
            self.assertEqual(self.statuses(self.rows()[1], 'piv-age')['222'], 'NO', repr(sep))

    def test_an_invalid_recipient_in_the_plugin_listing_makes_that_key_unknown(self):
        self.everything()
        broken = REC['222'][:-1] + ('q' if REC['222'][-1] != 'q' else 'p')
        for bad in ('age1garbage', broken, 'age1yubikey1', 'age1 spaced', bech32('age1Tag', 'ppppppppqqqqqqqq'),
                    bech32('age1yubikey', 'ppppppppqqqqqqqqq'), bech32('age', 'z' * 51 + 'q')[:-1]):
            for lines in (['# Serial: 111, Slot: 1', REC['111'], '', '# Serial: 222, Slot: 1', bad, ''],
                          ['# Serial: 111, Slot: 1', REC['111'], '', '# Serial: 222, Slot: 1', '#   Recipient: ' + bad, ''],
                          # a valid recipient beside an invalid one does not rescue the key
                          ['# Serial: 111, Slot: 1', REC['111'], '', '# Serial: 222, Slot: 1', REC['222'], bad, '']):
                self.age_raw(lines)
                code, data, _ = self.rows()
                self.assertEqual(code, 2, (bad, lines))
                self.assertEqual(self.statuses(data, 'piv-age'), {'111': 'yes', '222': '?'}, (bad, lines))
                self.assertEqual(data['rows']['piv-age']['222']['detail'], 'listing recipient not valid')
                self.assertEqual(data['rows']['recipients:house']['222']['detail'], 'listing recipient not valid')
                self.assertEqual(data['rows']['recipients:house']['111']['status'], 'yes')
        # valid ones, old and tagged, still count
        self.age_raw(['# Serial: 111, Slot: 1', REC['111'], '', '# Serial: 222, Slot: 1', TAG['222'], REC['222'], ''])
        self.assertEqual(self.statuses(self.rows()[1], 'piv-age'), {'111': 'yes', '222': 'yes'})

    def test_bech32_validation_matches_the_published_vectors(self):
        spec = importlib.util.spec_from_file_location('yubikey_check_bech32', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for good in ('abcdef1qpzry9x8gf2tvdw0s3jn54khce6mua7lmqqqxw', 'a12uel5l', '?1ezyfcl'):
            self.assertTrue(mod.bech32_valid(good), good)
        for bad in ('A12UEL5L', 'a12uel5m', 'abcdef1qpzry9x8gf2tvdw0s3jn54khce6mua7lmqqqxx', '1qqqqqqq', 'a1qqqqq', 'x', 'a1b1', ''):
            self.assertFalse(mod.bech32_valid(bad), bad)
        self.assertTrue(mod.bech32_valid(REC['111']) and mod.bech32_valid(TAG['222']))

    def check_recipients_house(self, text, bad, ssh=False):
        if isinstance(text, str):
            text = text.encode()
        self.recipients('house', '', parent='o')
        (self.home / 'src/o/house/recipients').write_bytes(text)
        self.dirs['house'] = [str(self.home / 'src/o/house/recipients')]
        code, data, _ = self.rows()
        row = data['rows']['recipients:house']
        if bad:
            self.assertEqual(code, 2, text[:200])
            self.assertEqual(self.statuses(data, 'recipients:house'), {'111': '?', '222': '?'}, text[:200])
            self.assertIn(f': {bad}' if bad > 0 else 'far beyond any real recipients file', row['111']['detail'], text[:200])
            if ssh:
                self.assertIn('SSH recipient lines, which are not evaluated', row['111']['detail'])
        else:
            self.assertEqual((code, self.statuses(data, 'recipients:house')), (0, {'111': 'yes', '222': 'yes'}), text[:200])

    def test_a_recipients_file_is_understood_or_unknown(self):
        self.everything()
        broken = REC['222'][:-1] + ('q' if REC['222'][-1] != 'q' else 'p')  # a checksum that does not match
        for text, bad in ((f'{REC["111"]}\n{REC["222"]} # trailing text\n', 2), (f'{REC["111"]}\nnot a recipient\n', 2),
                          (f'{REC["111"]}\n   \n{REC["222"]}\n', 2),  # a whitespace-only line
                          (f'{REC["111"]}\n  # indented comment\n{REC["222"]}\n', 2),
                          (f'{REC["111"]}\n {REC["222"]}\n', 2), (f'{REC["111"]}\n{REC["222"]} \n', 2),
                          (f'{REC["111"]}\nage1bad!\n{REC["222"]}\n', 2), (f'{REC["111"]}\n{broken}\n', 2),
                          (f'{REC["111"]}\nAGE1{REC["222"][4:].upper()}\n', 2),
                          (f'{REC["111"]}\n{REC["222"]}\r\r{REC["222"]}\n', 2),  # a lone CR is no line break
                          (f'{REC["111"]}\n{REC["222"]}\u2028{REC["222"]}\n', 2),
                          (f'# a comment\n\n{REC["111"]}\r\n{REC["222"]}\n', None),
                          # a plain age1 recipient (hrp exactly age) carries 32 bytes: 52 data characters
                          (f'{REC["111"]}\n{bech32("age", "z" * 51 + "q")}\n{REC["222"]}\n', None),
                          (f'{REC["111"]}\n{bech32("age", "z" * 51)}\n{REC["222"]}\n', 2),
                          (f'{REC["111"]}\n{bech32("age", "z" * 53)}\n{REC["222"]}\n', 2),
                          (f'{REC["111"]}\n{bech32("age", "z" * 52)}\n{REC["222"]}\n', 2),  # padding bits not zero
                          # a plugin recipient: a name of [a-z0-9+._-], whole bytes, zero padding
                          (f'{REC["111"]}\n{bech32("age1ta_g.x+y-z", "qpzry9x8gf2tvdw0")}\n{REC["222"]}\n', None),
                          (f'{REC["111"]}\n{bech32("age1ta!g", "qpzry9x8gf2tvdw0")}\n', 2),
                          (f'{REC["111"]}\n{bech32("age1", "qpzry9x8gf2tvdw0")}\n', 2),
                          (f'{REC["111"]}\n{bech32("age1Tag", "qpzry9x8gf2tvdw0")}\n', 2),
                          (f'{REC["111"]}\n{bech32("age1tag", "qpzry9x8gf2tvdw0q")}\n', 2),  # 85 bits: five leftover bits
                          (f'{REC["111"]}\n{bech32("age1tag", "qpzry9x8gf2tvdw0z")}\n', 2),  # 85 bits, leftover bits not zero
                          (f'{REC["111"]}\n{bech32("age1tag", "qpzry9x8gf2tvdw0qp")}\n', 2),  # 90 bits, leftover bits 01
                          (f'{REC["111"]}\n{bech32("age1tag", "qpzry9x8gf2tvdw0qq")}\n{REC["222"]}\n', None),  # 90 bits, bits 00
                          # a line over 8192 bytes, of any kind, makes the file unknown; a long line under it does not
                          (f'{REC["111"]}\n# {"c" * 8192}\n{REC["222"]}\n', 2),
                          (f'{REC["111"]}\n{REC["222"]}\n\n# {"c" * 8000}\n', None),
                          (f'{REC["111"]}\n{REC["222"]}\n# {chr(233) * 4100}\n', 3)):  # 8203 bytes in 4102 characters
            self.check_recipients_house(text, bad)

    def test_ssh_recipient_lines_are_not_evaluated_and_make_the_file_unknown(self):
        self.everything()
        for line in (f'ssh-ed25519 {ED} me@example', f'ssh-rsa {RSA}', f'sk-ssh-ed25519@openssh.com {BLOB_A} me',
                     f'ecdsa-sha2-nistp256 {BLOB_A}', f'ssh-dss {BLOB_A}', 'ssh-ed25519 A', 'ssh-ed25519', 'ecdsa-x b@d!'):
            self.check_recipients_house(f'{REC["111"]}\n{line}\n{REC["222"]}\n', 2, ssh=True)
        self.check_recipients_house(f'{REC["111"]}\n{REC["222"]}\n # ssh-ed25519 {ED}\n', 3)  # an indented comment is no comment
        self.check_recipients_house(f'{REC["111"]}\n{REC["222"]}\n# ssh-ed25519 {ED}\n', None)

    def test_a_huge_recipients_file_is_unknown_without_being_read_as_lines(self):
        self.everything()
        line = f'{REC["222"]}\n'
        text = f'{REC["111"]}\n' + line * ((1 << 20) // len(line) + 1)
        self.assertGreater(len(text), 1 << 20)
        self.check_recipients_house(text, -1)
        self.check_recipients_house(f'{REC["111"]}\n' + f'{REC["222"]}\n' * 100, None)

    def test_invalid_utf8_is_unchecked_never_a_traceback(self):
        self.everything()
        (self.home / 'src/o/house/recipients').write_bytes(b'\xff\xfe' + REC['111'].encode() + b'\n')
        (self.home / '.config/git/allowed_signers').write_bytes(b'\xff\xfe\n')
        self.config.write_bytes(b'agent_swarm_allowed_signers: \xff\n')
        code, data, err = self.rows()
        self.assertEqual((code, err), (2, ''))
        self.assertEqual(self.statuses(data, 'recipients:house'), {'111': '?', '222': '?'})
        self.assertIn('UTF-8', data['rows']['recipients:house']['111']['detail'])
        self.assertEqual(set(data['unchecked']), {'recipients:house', 'git-signers', 'fleet-signer'})
        (self.home / '.ssh/id_ed25519_sk_backup.pub').write_bytes(b'\xff\xfe\n')
        self.assertEqual(self.rows()[0], 1)  # a key file nobody can read is a missing SSH key, still no traceback

    def test_an_unexpected_exception_exits_three_not_one(self):
        spec = importlib.util.spec_from_file_location('yubikey_check_inproc', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.plugged_serials = lambda: ['1', '2']

        def boom(*args, **kwargs):
            raise RuntimeError('boom')
        mod.collect = boom
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(mod.main(['--home', str(self.home)]), 3)
        self.assertIn('ERROR: RuntimeError: boom', err.getvalue())

    def test_required_recipients_files_never_vanish(self):
        self.everything()
        self.dirs['health'] = [str(self.home / 'src/o/health/missing-recipients')]
        (self.home / 'src/o/house/recipients').write_text('# nothing enrolled\n')
        code, data, _ = self.rows()
        self.assertEqual(code, 2)
        self.assertEqual(data['differ'], [])
        self.assertEqual(list(data['rows']), ALL_ROWS)
        for row, detail in (('recipients:health', 'recipients file not found'), ('recipients:house', 'recipients file lists no recipient')):
            self.assertEqual(self.statuses(data, row), {'111': '?', '222': '?'}, row)
            self.assertEqual(data['rows'][row]['111']['detail'], detail, row)
        self.dirs = {name: paths for name, paths in self.dirs.items() if name == 'laptop-secrets'}
        code, data, _ = self.rows()
        self.assertEqual(self.statuses(data, 'recipients:health'), {'111': '?', '222': '?'})

    def searching(self):
        """No YUBIKEY_SYNC_RECIPIENTS: the script finds health and house under ~/src/*/ and the vault checkout itself.
        The vault checkout is alice's (dotfiles_github_user), plus a stale clone of another owner that must be ignored."""
        self.everything()
        self.explicit = False
        self.config.write_text(self.config.read_text() + "dotfiles_github_user: 'alice'  # me\n")
        listing = f'{REC["111"]}\n{REC["222"]}\n'
        for name in ('health', 'house'):
            self.recipients(name, listing)
        self.recipients('laptop-secrets', f'{REC["111"]}\n', parent='stale')  # lists only 111
        self.recipients('laptop-secrets', listing, parent='alice')

    def test_laptop_secrets_is_the_vaults_own_checkout_not_any_clone_of_that_name(self):
        self.searching()
        code, data, _ = self.rows()
        self.assertEqual((code, data['differ'], data['unchecked']), (0, [], []))
        self.assertEqual(self.statuses(data, 'recipients:laptop-secrets'), {'111': 'yes', '222': 'yes'})
        # SECRETS_DIR wins over dotfiles_github_user
        other = self.tmp / 'vault'
        other.mkdir()
        (other / 'recipients').write_text(f'{REC["111"]}\n')
        self.env_extra['SECRETS_DIR'] = str(other)
        data = self.rows()[1]
        self.assertEqual(self.statuses(data, 'recipients:laptop-secrets'), {'111': 'yes', '222': 'NO'})
        del self.env_extra['SECRETS_DIR']
        # with no user and no SECRETS_DIR only the unrelated clones exist: not found
        self.config.write_text('')
        code, data, _ = self.rows()
        self.assertEqual((code, data['unchecked']), (2, ['recipients:laptop-secrets']))
        self.assertEqual(self.statuses(data, 'recipients:laptop-secrets'), {'111': '?', '222': '?'})
        self.assertIn('vault checkout not found', data['rows']['recipients:laptop-secrets']['111']['detail'])
        # a user whose checkout is absent: a stale clone elsewhere does not stand in for it
        self.config.write_text("dotfiles_github_user: carol\n")
        self.assertIn('vault checkout not found', self.rows()[1]['rows']['recipients:laptop-secrets']['111']['detail'])
        # a placeholder user is no user
        self.config.write_text("dotfiles_github_user: CHANGE_ME\n")
        self.assertIn('vault checkout not found', self.rows()[1]['rows']['recipients:laptop-secrets']['111']['detail'])

    def test_health_and_house_found_by_name_but_two_matches_are_ambiguous(self):
        self.searching()
        self.recipients('health', f'{REC["111"]}\n', parent='elsewhere')
        code, data, _ = self.rows()
        self.assertEqual(code, 2)
        self.assertEqual(self.statuses(data, 'recipients:health'), {'111': '?', '222': '?'})
        self.assertIn('ambiguous', data['rows']['recipients:health']['111']['detail'])
        self.assertEqual(self.statuses(data, 'recipients:house'), {'111': 'yes', '222': 'yes'})

    def test_an_unreadable_signing_key_is_unchecked_a_missing_one_is_not_applicable(self):
        self.everything()
        if os.geteuid() == 0:
            self.skipTest('root can read everything')
        path = self.home / '.ssh/id_ed25519_sk_signing.pub'
        path.chmod(0)
        code, data, _ = self.rows()
        self.assertEqual(code, 2)
        self.assertEqual(self.statuses(data, 'github-signing'), {'111': '?', '222': '?'})
        self.assertEqual(self.statuses(data, 'git-signers'), {'111': '?', '222': '?'})
        path.chmod(0o600)
        path.write_text('this is not a public key\n')
        self.assertEqual(self.statuses(self.rows()[1], 'git-signers'), {'111': '?', '222': '?'})
        path.unlink()
        self.assertEqual(self.statuses(self.rows()[1], 'git-signers'), {'111': 'n/a', '222': 'n/a'})

    def test_two_files_with_the_same_directory_name_are_ambiguous(self):
        self.everything()
        self.recipients('house', f'{REC["111"]}\n{REC["222"]}\n', parent='other')
        code, data, _ = self.rows()
        self.assertEqual((code, data['differ']), (2, []))
        self.assertEqual(self.statuses(data, 'recipients:house'), {'111': '?', '222': '?'})
        self.assertIn('ambiguous', data['rows']['recipients:house']['111']['detail'])

    def test_chrome_bookmarks_of_this_checkout_is_found_when_searching(self):
        self.searching()
        self.assertNotIn('recipients:chrome-bookmarks', self.rows()[1]['rows'])
        (self.repo / 'chrome-bookmarks').mkdir()
        (self.repo / 'chrome-bookmarks/recipients').write_text(f'{REC["111"]}\n')
        data = self.rows()[1]
        self.assertEqual(self.statuses(data, 'recipients:chrome-bookmarks'), {'111': 'yes', '222': 'NO'})
        self.assertIn('make chrome-bookmarks-keys SERIAL=', data['fix']['recipients:chrome-bookmarks'])

    def test_chrome_bookmarks_is_an_extra_row_only_when_its_file_exists(self):
        self.everything()
        self.recipients('chrome-bookmarks', f'{REC["111"]}\n{REC["222"]}\n')
        code, data, _ = self.rows()
        self.assertEqual((code, 'recipients:chrome-bookmarks' in data['rows']), (0, True))

    def test_a_known_problem_is_never_hidden_by_an_unchecked_row(self):
        self.everything()
        self.pin['222'] = 'PIN: Not set'
        self.plugged(['111', '222'])
        self.tool('gh', 'exit 1')
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertEqual(data['differ'], ['fido-pin'])
        self.assertEqual(set(data['unchecked']), {'github-auth', 'github-signing'})
        text = self.run_check(as_json=False).stdout
        self.assertIn('fido-pin', text)
        self.assertIn('not checked', text)

    def test_a_third_key_that_is_unchecked_does_not_hide_a_known_difference(self):
        self.everything()
        self.pin['222'] = 'PIN: Not set'
        self.pin['333'] = 'surprise'
        self.plugged(['111', '222', '333'])
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertIn('fido-pin', data['differ'])
        self.assertIn('fido-pin', data['unchecked'])

    def test_fido_pin_states(self):
        self.everything()
        disabled = 'NOTE: The FIDO PIN is disabled and must be changed before it can be used!'
        blocked = 'PIN is temporarily blocked. Remove and re-insert the YubiKey to unblock.'
        # ykman 5.x prints the attempts on the PIN line and the warnings on separate lines
        for text, status, detail in (
                ('PIN: Not set', 'NO', 'PIN not set'), ('PIN: 0 attempt(s) remaining', 'NO', '0 attempt(s) remaining'),
                ('Version: 5.7.4\nPIN: 8 attempt(s) remaining\n\n' + disabled, 'NO', disabled),
                ('PIN: 3 attempt(s) remaining\n' + blocked, 'NO', blocked),
                ('PIN: 8 attempt(s) remaining\nEnterprise Attestation: Disabled', 'yes', '8 attempt(s) remaining'),
                # anything but the exact shapes is unknown, not a guess either way
                ('PIN: Blocked', '?', ''), ('PIN: Disabled', '?', ''), ('PIN: Not supported', '?', ''), ('PIN: mysterious', '?', ''),
                ('PIN: 8 attempt(s) remaining, change required', '?', ''), ('PIN: 8 attempts remaining', '?', ''),
                ('PIN: 8 attempt(s) remaining soon', '?', ''), ('PIN: -1 attempt(s) remaining', '?', ''),
                ('PIN: 8 attempt(s) remaining\nPIN: 0 attempt(s) remaining', '?', ''), ('PIN is 8 attempt(s) remaining', '?', ''),
                ('nothing useful', '?', '')):
            self.pin['222'] = text
            self.plugged(['111', '222'])
            code, data, _ = self.rows()
            self.assertEqual(data['rows']['fido-pin']['222']['status'], status, text)
            if detail:
                self.assertEqual(data['rows']['fido-pin']['222']['detail'], detail, text)
            if status == 'NO':
                self.assertIn('fido-pin', data['differ'])

    def test_the_ykman_warnings_are_whole_lines(self):
        self.everything()
        for text, status in (('PIN: 8 attempt(s) remaining\n  NOTE: The FIDO PIN is disabled and must be changed before it can be used!', 'NO'),
                             ('PIN: 8 attempt(s) remaining\nPIN is temporarily blocked. Remove and re-insert the YubiKey to unblock.', 'NO'),
                             ('PIN: 8 attempt(s) remaining\nNOTE: The FIDO PIN is temporarily blocked.', 'NO'),
                             ('PIN: 8 attempt(s) remaining\nPIN is blocked.', 'NO'),
                             ('PIN: 8 attempt(s) remaining\nNOTE: The FIDO PIN is temporarily blocked by a simulator only.', 'yes'),
                             ('PIN: 8 attempt(s) remaining\nPIN is temporarily blocked. Re-insert the key.', 'yes'),
                             ('PIN: 8 attempt(s) remaining\nOld note: PIN is temporarily blocked', 'yes'),
                             ('PIN: 8 attempt(s) remaining\nSet to must be changed or PIN is blocked soon', 'yes'),
                             ('PIN: 8 attempt(s) remaining\nThe PIN is disabled and must be changed (policy)', 'yes'),
                             ('PIN: 8 attempt(s) remaining\nPIN complexity: Disabled', 'yes'),
                             ('PIN complexity: Disabled\nPIN: 8 attempt(s) remaining', 'yes'),
                             ('PIN: 8 attempt(s) remaining\nPIN policy: locked down', 'yes'),
                             ('PIN: 8 attempt(s) remaining\nUser Presence: Disabled', 'yes')):
            self.pin['222'] = text
            self.plugged(['111', '222'])
            self.assertEqual(self.rows()[1]['rows']['fido-pin']['222']['status'], status, text)

    def test_signing_is_one_key_by_design(self):
        self.everything()
        # the holder is the other key: the rows swap
        self.stub('id_ed25519_sk_signing', '222', BLOB_S)
        data = self.rows()[1]
        self.assertEqual(self.statuses(data, 'github-signing'), {'111': 'n/a', '222': 'yes'})
        self.assertEqual(data['differ'], [])
        # a holder that is not plugged in
        self.stub('id_ed25519_sk_signing', '999', BLOB_S)
        code, data, _ = self.rows()
        self.assertEqual((code, self.statuses(data, 'git-signers')), (0, {'111': 'n/a', '222': 'n/a'}))

    def test_an_unknown_signing_holder_is_unchecked_and_the_record_file_resolves_it(self):
        self.everything()
        self.stub('id_ed25519_sk_signing', '111', BLOB_S, comment='')
        code, data, _ = self.rows()
        self.assertEqual(code, 2)
        self.assertEqual(self.statuses(data, 'github-signing'), {'111': '?', '222': '?'})
        record = self.home / '.config/laptop-setup/signing-yubikeys'
        record.parent.mkdir(parents=True)
        record.write_text('111\n222\n')
        self.assertEqual(self.rows()[0], 2)
        record.write_text('111\n')
        code, data, _ = self.rows()
        self.assertEqual((code, self.statuses(data, 'github-signing')), (0, {'111': 'yes', '222': 'n/a'}))

    def test_no_signing_key_here_is_not_applicable_and_not_a_problem(self):
        self.everything()
        (self.home / '.ssh/id_ed25519_sk_signing.pub').unlink()
        code, data, _ = self.rows()
        self.assertEqual((code, self.statuses(data, 'git-signers')), (0, {'111': 'n/a', '222': 'n/a'}))
        self.assertIn('make vault-signing-key', data['rows']['github-signing']['111']['detail'])

    def test_the_signing_key_is_not_taken_for_an_authentication_key(self):
        self.everything()
        (self.home / '.ssh/id_ed25519_sk_backup.pub').unlink()
        self.stub('id_ed25519_sk_signing', '222', BLOB_S)
        data = self.rows()[1]
        self.assertEqual(self.statuses(data, 'ssh-sk'), {'111': 'yes', '222': 'NO'})

    def test_usage_errors_exit_three(self):
        self.everything()
        self.plugged(['111'])
        code, _, err = self.rows()
        self.assertEqual(code, 3)
        self.assertIn('plugged in: 111', err)
        self.plugged(['111', '222'])
        for args in (['111', '999'], ['111'], ['111', '111'], ['111', 'x'], ['--nonsense']):
            self.assertEqual(self.rows(*args)[0], 3, args)
        self.tool('ykman', 'exit 1')
        self.assertEqual(self.rows()[0], 3)

    def test_three_keys_are_compared_together(self):
        self.everything()
        self.plugged(['111', '222', '333'])
        self.age({'111': [REC['111']], '222': [REC['222']]})  # the third has no age slot
        code, data, _ = self.rows()
        self.assertEqual(code, 1)
        self.assertIn('piv-age', data['differ'])
        self.assertEqual(data['serials'], ['111', '222', '333'])

    def test_the_text_report_names_problem_rows_and_their_fix(self):
        self.everything()
        self.pin['222'] = 'PIN: Not set'
        self.plugged(['111', '222'])
        r = self.run_check(as_json=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn('fido-pin', r.stdout)
        self.assertIn('<- differs: missing on 222', r.stdout)
        self.assertIn('make ssh-keys', r.stdout)
        self.assertNotIn(BLOB_A, r.stdout)

    def test_a_clean_report_says_so(self):
        self.everything()
        r = self.run_check(as_json=False)
        self.assertEqual(r.returncode, 0)
        self.assertIn('The keys are equivalent.', r.stdout)


if __name__ == '__main__':
    unittest.main()
