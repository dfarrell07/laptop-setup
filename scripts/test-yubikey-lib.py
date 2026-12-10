#!/usr/bin/env python3
"""Tests for scripts/yubikey-lib.sh (which YubiKey a vault step uses) and the legacy HMAC helper's key choice.

Stubbed ykman and age-plugin-yubikey stand in for the keys: no YubiKey, PIN or touch is needed.
"""
import os
from pathlib import Path
import pty
import select
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / 'scripts/yubikey-lib.sh'
SHELLS = [s for s in ('sh', 'bash', 'dash') if shutil.which(s)]  # the helper's /bin/sh and the scripts' bash

STUB_A, STUB_B, STRANGER = ('AGE-PLUGIN-YUBIKEY-1AAAAAAAAAAAAA', 'AGE-PLUGIN-YUBIKEY-1BBBBBBBBBBBBB',
                            'AGE-PLUGIN-YUBIKEY-1STRANGERSTRAN')
REC_A, REC_B, REC_S = 'age1yubikey1aaaaaaaa', 'age1yubikey1bbbbbbbb', 'age1yubikey1ssssssss'
PLAIN = 'AGE-SECRET-KEY-1PLAINPLAINPLAIN'


def plugin_block(serial, rec, stub):
    """What age-plugin-yubikey --identity prints for one plugged-in key."""
    return (f'#       Serial: {serial}, Slot: 1\n#         Name: age identity x\n#    Recipient: {rec}\n{stub}\n\n')


class YubikeyLib(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / 'bin'
        self.bin.mkdir()
        self.calls = self.tmp / 'calls'
        # gpgconf is a no-op here; the real one would stop the user's scdaemon
        self.tool('gpgconf', 'exit 0')
        self.plugged([])

    def tool(self, name, body):
        path = self.bin / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> {self.calls}\n{body}\n')
        path.chmod(0o755)

    def plugged(self, keys):
        """keys: [(serial, recipient, stub)] the fake plugin and ykman report as plugged in."""
        (self.tmp / 'plugin-out').write_text(''.join(plugin_block(*k) for k in keys))
        (self.tmp / 'serials').write_text(''.join(f'{k[0]}\n' for k in keys))
        self.tool('age-plugin-yubikey', f'[ "$1" = --identity ] || exit 1\ncat {self.tmp}/plugin-out')
        self.tool('ykman', f'[ "$1 $2" = "list --serials" ] || exit 1\ncat {self.tmp}/serials')

    def env(self, **extra):
        return dict(os.environ, PATH=f'{self.bin}:/usr/bin:/bin', **extra)

    def lib(self, script, *args, shell='sh', **extra):
        return subprocess.run([shell, '-c', f'. "$0"; {script}', str(LIB), *args], capture_output=True, text=True,
                              env=self.env(**extra), timeout=60)

    def files(self, ids='', recipients=''):
        i, r = self.tmp / 'ids', self.tmp / 'recipients'
        i.write_text(ids)
        r.write_text(recipients)
        return str(i), str(r)

    def test_only_plugged_in_enrolled_keys_in_the_plugins_order(self):
        ids, recs = self.files(f'# enrolled\n\n{STUB_B}\n', f'# YubiKey 36202556, added x\n{REC_A}\n{REC_B}\n')
        self.plugged([('36202556', REC_A, STUB_A), ('36202585', REC_B, STUB_B), ('1', REC_S, STRANGER)])
        for shell in SHELLS:
            # a and b are recipients (b's stub is also here, a's is not), the stranger is neither
            out = self.lib('yk_plugged_ids "$@"', ids, recs, shell=shell)
            self.assertEqual(out.stdout.split(), [STUB_A, STUB_B], shell)
        self.plugged([('36202585', REC_B, STUB_B)])
        self.assertEqual(self.lib('yk_plugged_ids "$@"', ids, recs).stdout.split(), [STUB_B])
        self.plugged([('1', REC_S, STRANGER)])
        self.assertEqual(self.lib('yk_plugged_ids "$@"', ids, recs).stdout, '')

    def test_one_known_and_one_unknown_key_in_every_combination(self):
        # The owner's setup: the work key and an old key with nothing the config knows. Known = enrolled in the
        # recipients (its stub is in the identities file); unknown = neither. A second known key (36202556) may be
        # plugged in too, or not (it usually is at home in a drawer: its stub is still in the identities file).
        ids, recs = self.files(f'{STUB_A}\n{STUB_B}\n', f'# YubiKey 36202556, added x\n{REC_A}\n# YubiKey 36202585, added y\n{REC_B}\n')
        known, other_known, unknown = ('36202585', REC_B, STUB_B), ('36202556', REC_A, STUB_A), ('10479606', REC_S, STRANGER)
        cases = [('one known and one unknown', [unknown, known], [STUB_B]),
                 ('only an unknown', [unknown], []),
                 ('only the known', [known], [STUB_B]),
                 ('both known', [known, other_known], [STUB_B, STUB_A]),  # in the plugin's order
                 ('both known and an unknown', [unknown, known, other_known], [STUB_B, STUB_A]),
                 ('none', [], [])]
        for label, keys, want in cases:
            self.plugged(keys)
            for shell in SHELLS:
                out = self.lib('yk_wait_ids "$@"', ids, recs, shell=shell, YUBIKEY_WAIT='0')
                self.assertEqual(out.stdout.split(), want, f'{label} ({shell}): {out.stderr}')
                self.assertEqual(out.returncode, 0 if want else 1, f'{label} ({shell})')
                # whatever the combination, nothing asks the user to insert, press or choose a key
                for word in ('insert', 'press', 'skip'):
                    self.assertNotIn(word, out.stderr.lower(), f'{label} ({shell}): {out.stderr}')
            # the tools were only asked to list (identities, serials): no call addressed a key by serial or device
            calls = self.calls.read_text() if self.calls.exists() else ''
            for line in calls.splitlines():
                self.assertNotRegex(line, r'--(serial|device)\b|\b10479606\b', f'{label}: {line}')

    def test_a_key_removed_from_the_recipients_no_longer_counts(self):
        # remove-key leaves the key's stub in the identities file: with recipients given, only they decide
        ids, recs = self.files(f'{STUB_A}\n{STUB_B}\n', f'# YubiKey 36202556, added x\n{REC_A}\n')
        self.plugged([('36202585', REC_B, STUB_B)])
        self.assertEqual(self.lib('yk_plugged_ids "$@"', ids, recs).stdout, '')
        self.assertEqual(self.lib('yk_plugged_ids "$@"', ids).stdout.split(), [STUB_B])  # identities alone

    def test_strict_bash_callers_get_empty_output_not_an_abort(self):
        self.tool('age-plugin-yubikey', 'exit 1')
        self.tool('ykman', 'exit 0')
        ids, recs = self.files(f'{STUB_A}\n', f'{REC_A}\n')
        out = self.lib('set -euo pipefail; shopt -s inherit_errexit 2>/dev/null || true; yk_plugged_ids "$@"; yk_plugged_serials; echo ok',
                       ids, recs, shell='bash')
        self.assertEqual(out.stdout, 'ok\n', out.stderr)

    def test_missing_files_are_skipped_and_none_means_no_key(self):
        _, recs = self.files('', f'{REC_A}\n')
        self.plugged([('36202556', REC_A, STUB_A)])
        out = self.lib('yk_plugged_ids "$@"', str(self.tmp / 'missing'), recs)
        self.assertEqual((out.returncode, out.stdout.split()), (0, [STUB_A]))
        out = self.lib('yk_plugged_ids "$@"', str(self.tmp / 'missing'))
        self.assertEqual((out.returncode, out.stdout), (0, ''))

    def test_a_plain_age_key_needs_no_yubikey(self):
        ids, recs = self.files(f'{PLAIN}\n{STUB_A}\n', '')
        out = self.lib('yk_plugged_ids "$@"', ids, recs)
        self.assertEqual(out.stdout.split(), [PLAIN])
        (self.bin / 'age-plugin-yubikey').unlink()  # no plugin at all: the plain key still
        self.assertEqual(self.lib('yk_plugged_ids "$@"', ids, recs).stdout.split(), [PLAIN])

    def test_with_none_plugged_in_and_no_terminal_it_names_the_keys_and_stops(self):
        ids, recs = self.files(f'{STUB_A}\n', f'# YubiKey 36202585, added x\n{REC_B}\n# YubiKey 36202556, added y\n'
                                              f'{REC_A}\n')
        self.plugged([('1', REC_S, STRANGER)])
        start = time.monotonic()
        out = self.lib('yk_wait_ids "$@"', ids, recs)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual((out.returncode, out.stdout), (1, ''))
        self.assertIn('plug in YubiKey 36202556 or 36202585 (plugged in now: 1)', out.stderr)
        self.assertIn('not enrolled', out.stderr)
        self.assertNotIn('press', out.stderr.lower())

    def test_it_waits_on_a_terminal_until_a_key_is_plugged_in(self):
        ids, recs = self.files(f'{STUB_A}\n', f'# YubiKey 36202556, added x\n{REC_A}\n')
        # the plugin lists the key from its third call on
        count = self.tmp / 'count'
        count.write_text('')
        self.tool('age-plugin-yubikey', f'echo x >> {count}\n[ "$(wc -l < {count})" -ge 3 ] || exit 0\n'
                                        f'printf "%s" "{plugin_block("36202556", REC_A, STUB_A)}"')
        primary, secondary = pty.openpty()
        proc = subprocess.Popen(['sh', '-c', '. "$0"; yk_wait_ids "$@"', str(LIB), ids, recs], stdout=subprocess.PIPE,
                                stderr=secondary, env=self.env(YUBIKEY_WAIT='30'), text=True)
        os.close(secondary)
        err, deadline = b'', time.monotonic() + 60
        # read the terminal while it runs: macOS drops what is left in a pseudo-terminal once its last writer exits
        while time.monotonic() < deadline:
            if select.select([primary], [], [], 0.2)[0]:
                try:
                    chunk = os.read(primary, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                err += chunk
            elif proc.poll() is not None:
                break
        out, _ = proc.communicate(timeout=60)
        os.close(primary)
        self.assertEqual((proc.returncode, out.split()), (0, [STUB_A]))
        text = err.decode()
        self.assertEqual(text.count('>>> YubiKey: plug in YubiKey 36202556'), 1, text)
        self.assertIn('Waiting up to 30s', text)
        self.assertIn('found one', text)

    def test_named_serials_come_from_the_recipients_comments(self):
        _, recs = self.files('', f'# YubiKey 36202585, added a\n{REC_B}\n#YubiKey 36202556, added b\n{REC_A}\n'
                                 '# a note\n')
        self.assertEqual(self.lib('yk_named_serials "$1"', recs).stdout, '36202556 36202585')
        self.assertEqual(self.lib('yk_named_serials "$1"', str(self.tmp / 'none')).stdout, '')

    def test_release_survives_a_failing_gpgconf_under_errexit(self):
        self.tool('gpgconf', 'exit 3')
        out = self.lib('set -e; yk_release; echo survived', shell='bash')
        self.assertEqual(out.stdout.strip(), 'survived')


class LegacyHelper(unittest.TestCase):
    """scripts/write-vault-pass.sh's helper (pre-shared vaults): any programmed key, several plugged in or none."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / 'scripts').mkdir()
        shutil.copy(ROOT / 'scripts/write-vault-pass.sh', self.tmp / 'scripts/write-vault-pass.sh')
        subprocess.run(['bash', str(self.tmp / 'scripts/write-vault-pass.sh')], check=True, capture_output=True,
                       timeout=60)
        self.helper = self.tmp / 'scripts/vault-pass.sh'
        self.bin = self.tmp / 'bin'
        self.bin.mkdir()
        self.calls = self.tmp / 'calls'

    def ykman(self, serials, programmed):
        body = ('if [ "$1 $2" = "list --serials" ]; then printf "' + ''.join(f'{s}\\n' for s in serials) +
                '"; exit 0; fi\n'
                'if [ "$3 $4" = "otp info" ]; then case "$2" in ' + ''.join(f'{s}) echo "Slot 1: programmed"; echo "Slot 2: programmed"; exit 0;; ' for s in programmed) +
                '*) echo "Slot 1: empty"; echo "Slot 2: empty"; exit 0;; esac; fi\n'
                f'echo "$*" >> {self.calls}\n'
                '[ "$1" = --device ] || { echo "Multiple YubiKeys" >&2; exit 2; }\n'
                'case "$2" in ' + ''.join(f'{s}) echo password-from-{s}; exit 0;; ' for s in programmed) +
                '*) echo "slot 2 not configured" >&2; exit 1;; esac\n')
        (self.bin / 'ykman').write_text(f'#!/bin/sh\n{body}')
        (self.bin / 'ykman').chmod(0o755)
        for name in ('timeout', 'gtimeout'):
            (self.bin / name).write_text('#!/bin/sh\nshift\nexec "$@"\n')
            (self.bin / name).chmod(0o755)

    def run_helper(self):
        return subprocess.run([str(self.helper)], capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, PATH=f'{self.bin}:/usr/bin:/bin'))

    def test_two_plugged_in_keys_use_the_programmed_one(self):
        self.ykman(['36202585', '36202556'], programmed=['36202585'])
        out = self.run_helper()
        self.assertEqual((out.returncode, out.stdout), (0, 'password-from-36202585\n'), out.stderr)
        # only the programmed key is asked, by --device (never the bare form that fails with several keys), and the
        # other one is passed over without a touch cue
        self.assertEqual([line.split()[1] for line in self.calls.read_text().splitlines()], ['36202585'])
        self.assertNotIn('36202556', out.stderr)

    def test_an_old_key_with_nothing_on_it_is_ignored_silently(self):
        # The live case: the work key (36202585, programmed) and an old one (10479606, empty) plugged in together; the old
        # one has the lower serial, so a helper that tries keys in order would cue and ask it first.
        self.ykman(['10479606', '36202585'], programmed=['36202585'])
        out = self.run_helper()
        self.assertEqual((out.returncode, out.stdout), (0, 'password-from-36202585\n'), out.stderr)
        self.assertEqual([line.split()[1] for line in self.calls.read_text().splitlines()], ['36202585'])
        self.assertNotIn('10479606', out.stderr)
        self.assertNotIn('insert', out.stderr.lower())

    def test_only_an_unprogrammed_key_plugged_in_says_so_and_never_asks_for_a_touch(self):
        self.ykman(['10479606'], programmed=[])
        out = self.run_helper()
        self.assertEqual((out.returncode, out.stdout), (1, ''))
        self.assertIn('none of the plugged-in YubiKeys (10479606) has slot 2 programmed', out.stderr)
        self.assertNotIn('touch it when it blinks', out.stderr)
        self.assertFalse(self.calls.exists())

    def test_both_programmed_uses_the_lowest_serial_only(self):
        self.ykman(['36202585', '36202556'], programmed=['36202585', '36202556'])
        out = self.run_helper()
        self.assertEqual(out.stdout, 'password-from-36202556\n')
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)

    def test_none_plugged_in_without_a_terminal_fails_at_once(self):
        self.ykman([], programmed=[])
        out = self.run_helper()
        self.assertEqual((out.returncode, out.stdout), (1, ''))
        self.assertIn('plug in a YubiKey programmed by make setup-yubikeys', out.stderr)
        self.assertNotIn('exactly one', out.stderr)


if __name__ == '__main__':
    unittest.main()
