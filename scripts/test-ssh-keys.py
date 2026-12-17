#!/usr/bin/env python3
"""Behavioral PTY tests for scripts/ssh-keys.sh using scripted ykman and ssh-keygen shims.

Covers non-TTY refusal, hand-made key refusal, device-count and duplicate-serial handling,
PIN states (unset, blocked, must-change, short min-length), backup filename progression, and ssh-keygen failure."""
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


def run_pty(cmd, env, responses=(), timeout=20):
    try:
        master, slave = pty.openpty()
    except OSError as exc:
        raise unittest.SkipTest(f'no pty available: {exc}') from None
    proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)
    buf = bytearray()
    idx = 0
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            r, _, _ = select.select([master], [], [], 0.05)
            if r:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while idx < len(responses):
                    needle, reply = responses[idx]
                    if needle.encode() in buf:
                        os.write(master, (reply + '\n').encode())
                        idx += 1
                    else:
                        break
            elif proc.poll() is not None:
                break
        if proc.poll() is None:
            proc.kill()
        rc = proc.wait(timeout=5)
    finally:
        os.close(master)
    return rc, buf.decode('utf-8', 'replace')


class SshKeysTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        (self.repo / 'scripts').mkdir(parents=True)
        (self.repo / 'secrets').mkdir(parents=True)
        for name in ('ssh-keys.sh', 'vault-path.sh', 'github-ssh-keys.sh'):
            shutil.copy2(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        (self.repo / 'secrets/vault.yml').write_text("---\nvault_ssh_auth_key_pub: ''\n")
        git_env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, env=git_env, check=True)
        subprocess.run(['git', 'add', 'secrets/vault.yml'], cwd=self.repo, env=git_env, check=True)
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false',
                        'commit', '-qm', 'init'], cwd=self.repo, env=git_env, check=True)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.state = self.root / 'state'
        self.state.mkdir()
        ykman = self.bin / 'ykman'
        ykman.write_text(f'''#!/bin/sh
S="{self.state}"
echo "$*" >> "$S/ykman.log"
if [ "$1" = "list" ] && [ "$2" = "--serials" ]; then
  n=$(cat "$S/serial.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$S/serial.n"
  [ -f "$S/serial.$n" ] && cat "$S/serial.$n"
  exit 0
fi
if [ "$1" = "list" ]; then
  n=$(cat "$S/list.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$S/list.n"
  [ -f "$S/list.$n" ] && cat "$S/list.$n"
  exit 0
fi
if [ "$1" = "fido" ] && [ "$2" = "info" ]; then
  n=$(cat "$S/fido.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$S/fido.n"
  if [ -f "$S/fido.$n" ]; then cat "$S/fido.$n"; else printf "PIN: 8 attempts remaining\\nMinimum PIN length: 6\\n"; fi
  exit 0
fi
exit 0
''')
        ykman.chmod(0o700)
        keygen = self.bin / 'ssh-keygen'
        keygen.write_text(f'''#!/bin/sh
S="{self.state}"
echo "$*" >> "$S/keygen.log"
if [ -f "$S/keygen.fail" ]; then exit 1; fi
comment="" out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -C) comment=$2; shift 2 ;;
    -f) out=$2; shift 2 ;;
    *) shift ;;
  esac
done
printf 'PRIVATE %s\\n' "$comment" > "$out"
printf 'sk-ssh-ed25519@openssh.com AAAA %s\\n' "$comment" > "$out.pub"
''')
        keygen.chmod(0o700)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(HOME=str(self.home), PATH=f'{self.bin}:{os.environ["PATH"]}', HOSTNAME='testbox', TERM='dumb')

    def test_refuses_non_tty_and_handmade_key(self):
        res = subprocess.run(['bash', str(self.repo / 'scripts/ssh-keys.sh')],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, env=self.env, timeout=15)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('stdin is not a terminal', res.stderr)
        ssh = self.home / '.ssh'
        ssh.mkdir(mode=0o700)
        (ssh / 'id_ed25519_sk.pub').write_text('sk-ssh-ed25519@openssh.com AAAA handmade@host\n')
        rc, out = run_pty(['bash', str(self.repo / 'scripts/ssh-keys.sh')], self.env)
        self.assertNotEqual(rc, 0, out)
        self.assertIn('was not made by make ssh-keys', out)

    def test_blocked_and_must_change_pin_states_refused(self):
        for label, fido_out, expected in [
            ('blocked', 'PIN: Blocked\n', "PIN state is 'Blocked'"),
            ('must-change', 'PIN: 8 attempts remaining (must be changed)\nMinimum PIN length: 6\n', 'must change its FIDO2 PIN'),
            ('temp-blocked', 'PIN: 8 attempts remaining (temporarily blocked)\nMinimum PIN length: 6\n', 'temporarily blocked'),
        ]:
            with self.subTest(label=label):
                for p in self.state.iterdir():
                    p.unlink()
                (self.state / 'list.1').write_text('YubiKey 5C\n')
                (self.state / 'serial.1').write_text('10001\n')
                (self.state / 'fido.1').write_text(fido_out)
                rc, out = run_pty(['bash', str(self.repo / 'scripts/ssh-keys.sh')], self.env,
                                  responses=[('Insert one YubiKey', '')])
                self.assertNotEqual(rc, 0, out)
                self.assertIn(expected, out)

    def test_unset_pin_backup_naming_and_duplicate_or_multiple_devices(self):
        # Pass 1: 2 keys -> warn; Pass 2: serial 10001 (PIN Not set -> set-min-length 6 + change-pin);
        # Pass 3: duplicate 10001 -> warn; Pass 4: serial 20002 (existing PIN) -> _backup;
        # Pass 5: serial 30003 (min length 4 -> warn) -> _backup2; Pass 6: none -> done, answer 'n' to GitHub
        (self.state / 'list.1').write_text('YK1\nYK2\n')
        (self.state / 'serial.1').write_text('10001\n20002\n')
        (self.state / 'list.2').write_text('YK1\n')
        (self.state / 'serial.2').write_text('10001\n')
        (self.state / 'fido.1').write_text('PIN: Not set\n')
        (self.state / 'list.3').write_text('YK1\n')
        (self.state / 'serial.3').write_text('10001\n')
        (self.state / 'list.4').write_text('YK2\n')
        (self.state / 'serial.4').write_text('20002\n')
        (self.state / 'list.5').write_text('YK3\n')
        (self.state / 'serial.5').write_text('30003\n')
        (self.state / 'fido.3').write_text('PIN: 8 attempts remaining\nMinimum PIN length: 4\n')
        rc, out = run_pty(['bash', str(self.repo / 'scripts/ssh-keys.sh')], self.env,
                          responses=[('Insert one YubiKey', ''),
                                     ('more than one YubiKey', ''),
                                     ('id_ed25519_sk', ''),
                                     ('YubiKey 10001 is done', ''),
                                     ('id_ed25519_sk_backup', ''),
                                     ('id_ed25519_sk_backup2', ''),
                                     ('Add the new public keys to GitHub', 'n')])
        self.assertEqual(rc, 0, out)
        ssh = self.home / '.ssh'
        for name, serial in [('id_ed25519_sk.pub', '10001'), ('id_ed25519_sk_backup.pub', '20002'),
                             ('id_ed25519_sk_backup2.pub', '30003')]:
            self.assertIn(f'yubikey-{serial}', (ssh / name).read_text())
        yklog = (self.state / 'ykman.log').read_text()
        self.assertIn('fido access set-min-length 6', yklog)
        self.assertIn('fido access change-pin', yklog)
        self.assertIn('PIN may be shorter than 6', out)

    def test_ssh_keygen_failure_exits_nonzero(self):
        (self.state / 'list.1').write_text('YK1\n')
        (self.state / 'serial.1').write_text('10001\n')
        (self.state / 'keygen.fail').write_text('1\n')
        rc, out = run_pty(['bash', str(self.repo / 'scripts/ssh-keys.sh')], self.env,
                          responses=[('Insert one YubiKey', '')])
        self.assertNotEqual(rc, 0, out)
        self.assertIn('ssh-keygen failed on YubiKey 10001', out)

    def test_under_yubikey_sync_no_github_offer_and_only_the_approved_key(self):
        script = ['bash', str(self.repo / 'scripts/ssh-keys.sh')]
        # the approved key is set up, and the GitHub upload offer is left to make yubikey-sync
        (self.state / 'list.1').write_text('YK1\n')
        (self.state / 'serial.1').write_text('10001\n')
        env = {**self.env, 'YUBIKEY_SYNC': '1', 'YUBIKEY_SYNC_SERIAL': '10001'}
        rc, out = run_pty(script, env, responses=[('Insert one YubiKey', ''), ('made', '')])
        self.assertEqual(rc, 0, out)
        self.assertNotIn('Add the new public keys to GitHub', out)
        self.assertIn('make yubikey-sync does it next', out)
        self.assertTrue((self.home / '.ssh/id_ed25519_sk.pub').exists())
        # without the variable the offer is still made
        for p in self.state.iterdir():
            p.unlink()
        (self.home / '.ssh/id_ed25519_sk.pub').unlink()
        (self.home / '.ssh/id_ed25519_sk').unlink()
        (self.state / 'list.1').write_text('YK1\n')
        (self.state / 'serial.1').write_text('10001\n')
        rc, out = run_pty(script, self.env, responses=[('Insert one YubiKey', ''), ('made', ''),
                                                       ('Add the new public keys to GitHub', 'n')])
        self.assertEqual(rc, 0, out)
        self.assertIn('Add the new public keys to GitHub', out)

    def test_a_different_key_than_the_approved_one_is_refused_before_anything_is_made(self):
        (self.state / 'list.1').write_text('YK2\n')
        (self.state / 'serial.1').write_text('20002\n')
        env = {**self.env, 'YUBIKEY_SYNC': '1', 'YUBIKEY_SYNC_SERIAL': '10001'}
        rc, out = run_pty(['bash', str(self.repo / 'scripts/ssh-keys.sh')], env, responses=[('Insert one YubiKey', '')])
        self.assertNotEqual(rc, 0, out)
        self.assertIn('approved only 10001', out)
        self.assertFalse((self.state / 'keygen.log').exists())
        self.assertFalse(any((self.home / '.ssh').glob('id_ed25519_sk*')))
        self.assertNotIn('fido access', (self.state / 'ykman.log').read_text())

    def test_a_different_card_after_the_approved_key_was_made_ends_the_loop_without_failing(self):
        (self.state / 'list.1').write_text('YK1\n')
        (self.state / 'serial.1').write_text('10001\n')
        (self.state / 'list.2').write_text('YK2\n')
        (self.state / 'serial.2').write_text('20002\n')
        env = {**self.env, 'YUBIKEY_SYNC': '1', 'YUBIKEY_SYNC_SERIAL': '10001'}
        rc, out = run_pty(['bash', str(self.repo / 'scripts/ssh-keys.sh')], env,
                          responses=[('Insert one YubiKey', ''), ('id_ed25519_sk', ''), ('not the one make yubikey-sync approved', '')])
        self.assertEqual(rc, 0, out)
        self.assertIn('yubikey-10001', (self.home / '.ssh/id_ed25519_sk.pub').read_text())
        self.assertEqual(len(list((self.home / '.ssh').glob('id_ed25519_sk*.pub'))), 1)
        self.assertEqual((self.state / 'keygen.log').read_text().count('\n'), 1)
        self.assertNotIn('Add the new public keys to GitHub', out)


    def github_stub(self):
        gh = self.bin / 'gh'
        gh.write_text(f'''#!/bin/sh
S="{self.state}"
echo "$*" >> "$S/gh.log"
case "$*" in
  "auth status"*) exit 0 ;;
  *"--jq .login"*) echo me ;;
  *"-i user"*) printf 'HTTP/2 200\\r\\nx-oauth-scopes: admin:public_key, admin:ssh_signing_key\\r\\n\\r\\n' ;;
  "ssh-key add"*) exit 0 ;;
  *) exit 0 ;;
esac
''')
        gh.chmod(0o700)

    def test_github_upload_refuses_a_file_outside_the_yubikey_sync_allowlist_and_reads_a_bracketed_home_literally(self):
        self.github_stub()
        home = self.root / 'home[ab]'  # a bracket is not glob syntax in HOME
        (home / '.ssh').mkdir(parents=True)
        for name, blob in (('id_ed25519_sk', 'AAAA1'), ('id_ed25519_sk_backup', 'AAAA2'), ('id_ed25519_sk_signing', 'AAAA3')):
            (home / '.ssh' / f'{name}.pub').write_text(f'sk-ssh-ed25519@openssh.com {blob} yubikey-1\n')
        script = ['bash', str(self.repo / 'scripts/github-ssh-keys.sh')]
        env = {**self.env, 'HOME': str(home)}
        gh_log = self.state / 'gh.log'

        def run(**extra):
            gh_log.unlink(missing_ok=True)
            r = subprocess.run(script, env={**env, **extra}, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
            return r, gh_log.read_text() if gh_log.exists() else ''

        # the backup file appeared after the plan: nothing is added, not even the allowed files
        entry = {'id_ed25519_sk.pub': 'AAAA1 ', 'id_ed25519_sk_backup.pub': 'AAAA2 ', 'id_ed25519_sk_signing.pub': 'AAAA3 '}
        names = ['id_ed25519_sk.pub', 'id_ed25519_sk_backup.pub', 'id_ed25519_sk_signing.pub']
        r, log = run(YUBIKEY_SYNC_ALLOW='\n'.join(entry[n] + n for n in (names[0], names[2])))
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn('did not list it', r.stderr)
        self.assertIn('id_ed25519_sk_backup.pub', r.stderr)
        self.assertNotIn('ssh-key add', log)
        # an empty allowlist allows nothing
        r, log = run(YUBIKEY_SYNC_ALLOW='')
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn('ssh-key add', log)
        # every file named: all three are added (the backup is found in a bracketed HOME)
        # a name alone, or a file whose key is not the one named, allows nothing
        r, log = run(YUBIKEY_SYNC_ALLOW='\n'.join(names))
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn('ssh-key add', log)
        r, log = run(YUBIKEY_SYNC_ALLOW='\n'.join(['AAAA9 ' + n for n in names]))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('its key changed', r.stderr)
        self.assertNotIn('ssh-key add', log)
        r, log = run(YUBIKEY_SYNC_ALLOW='\n'.join(entry[n] + n for n in names))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(log.count('ssh-key add'), 3)
        # no allowlist (make github-ssh-keys by hand): unchanged
        r, log = run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(log.count('ssh-key add'), 3)

if __name__ == '__main__':
    unittest.main()
