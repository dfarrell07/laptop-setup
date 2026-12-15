#!/usr/bin/env python3
"""Behavioral PTY tests for scripts/setup-yubikeys.sh using a scripted ykman shim.

Covers non-TTY refusal, duplicate/multiple-key guards, slot-2 overwrite refusal, chalresp failure,
touch timeout, key #2 mismatch, single-key quit, and ensuring vault-pass.sh is untouched on failure."""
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
    """Run cmd attached to a PTY, feeding (prompt_substring, reply) pairs as prompts appear."""
    try:
        master, slave = pty.openpty()
    except OSError as exc:
        raise unittest.SkipTest(f'no pty available: {exc}') from None
    proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)
    buf = bytearray()
    pos = 0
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
                    hit = buf.find(needle.encode(), pos)
                    if hit != -1:
                        pos = hit + len(needle.encode())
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


class SetupYubikeysTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        (self.repo / 'scripts').mkdir(parents=True)
        (self.repo / 'secrets').mkdir(parents=True)
        for name in ('setup-yubikeys.sh', 'write-vault-pass.sh', 'vault-path.sh', 'vault-lock.py', 'yubikey-lib.sh'):
            shutil.copy2(ROOT / 'scripts' / name, self.repo / 'scripts' / name)
        (self.repo / 'secrets/vault.yml').write_text("---\nvault_placeholder: 'encrypt-me'\n")
        git_env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, env=git_env, check=True)
        subprocess.run(['git', 'add', 'secrets/vault.yml'], cwd=self.repo, env=git_env, check=True)
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false',
                        'commit', '-qm', 'init'], cwd=self.repo, env=git_env, check=True)
        (self.repo / 'scripts/vault-pass.sh').write_text("#!/bin/sh\necho original-helper\n")
        (self.repo / 'scripts/vault-pass.sh').chmod(0o700)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.state = self.root / 'state'
        self.state.mkdir()
        self.home = self.root / 'home'
        self.home.mkdir()
        # Fake timeout: honors exit code from ykman directly without real sleeps
        timeout_bin = self.bin / 'timeout'
        timeout_bin.write_text('#!/bin/sh\nshift\nexec "$@"\n')
        timeout_bin.chmod(0o700)
        # Scripted ykman driven by files in STATE_DIR
        ykman = self.bin / 'ykman'
        ykman.write_text(f'''#!/bin/sh
S="{self.state}"
echo "$*" >> "$S/ykman.log"
if [ "$1" = "list" ] && [ "$2" = "--serials" ]; then
  n=$(cat "$S/list.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$S/list.n"
  if [ -f "$S/list.$n" ]; then cat "$S/list.$n"; else cat "$S/list.default" 2>/dev/null || true; fi
  exit 0
fi
if [ "$1" = "otp" ] && [ "$2" = "info" ]; then
  n=$(cat "$S/info.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$S/info.n"
  if [ -f "$S/info.$n" ]; then cat "$S/info.$n"; else printf "Slot 1: empty\\nSlot 2: empty\\n"; fi
  exit 0
fi
if [ "$1" = "otp" ] && [ "$2" = "chalresp" ]; then
  cat >/dev/null
  if [ -f "$S/chalresp.fail" ]; then cat "$S/chalresp.fail" >&2; exit 1; fi
  exit 0
fi
if [ "$1" = "otp" ] && [ "$2" = "calculate" ]; then
  n=$(cat "$S/calc.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$S/calc.n"
  if [ -f "$S/calc.$n.rc" ]; then exit "$(cat "$S/calc.$n.rc")"; fi
  if [ -f "$S/calc.$n" ]; then cat "$S/calc.$n"; else echo "deadbeef01234567"; fi
  exit 0
fi
exit 0
''')
        ykman.chmod(0o700)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(HOME=str(self.home), PATH=f'{self.bin}:{os.environ["PATH"]}',
                        CHALRESP_TIMEOUT='1', TERM='dumb')

    def helper_text(self):
        return (self.repo / 'scripts/vault-pass.sh').read_text()

    def test_refuses_non_tty_without_touching_helper(self):
        res = subprocess.run(['bash', str(self.repo / 'scripts/setup-yubikeys.sh')],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, env=self.env, timeout=15)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.helper_text(), '#!/bin/sh\necho original-helper\n')

    def test_chalresp_failure_hints_access_code_and_keeps_helper(self):
        (self.state / 'list.default').write_text('111111\n')
        (self.state / 'chalresp.fail').write_text('BACKEND_ERROR: write error\n')
        rc, out = run_pty(['bash', str(self.repo / 'scripts/setup-yubikeys.sh')], self.env,
                          responses=[('Overwrite it', 'y'), ('Insert your FIRST YubiKey', '')])
        self.assertNotEqual(rc, 0, out)
        self.assertIn('ykman otp delete 2', out)
        self.assertEqual(self.helper_text(), '#!/bin/sh\necho original-helper\n')

    def test_touch_timeout_twice_aborts_and_keeps_helper(self):
        (self.state / 'list.default').write_text('111111\n')
        (self.state / 'calc.1.rc').write_text('124\n')
        (self.state / 'calc.2.rc').write_text('124\n')
        rc, out = run_pty(['bash', str(self.repo / 'scripts/setup-yubikeys.sh')], self.env,
                          responses=[('Overwrite it', 'y'), ('Insert your FIRST YubiKey', '')])
        self.assertNotEqual(rc, 0, out)
        self.assertIn('Timed out waiting for YubiKey #1 touch', out)
        self.assertEqual(self.helper_text(), '#!/bin/sh\necho original-helper\n')

    def test_key2_mismatch_aborts_and_keeps_helper(self):
        (self.state / 'list.1').write_text('111111\n')
        (self.state / 'list.2').write_text('222222\n')
        (self.state / 'list.3').write_text('222222\n')
        (self.state / 'calc.1').write_text('aaaaaaaaaaaaaaaa\n')
        (self.state / 'calc.2').write_text('bbbbbbbbbbbbbbbb\n')
        rc, out = run_pty(['bash', str(self.repo / 'scripts/setup-yubikeys.sh')], self.env,
                          responses=[('Overwrite it', 'y'), ('Insert your FIRST YubiKey', ''),
                                     ('Insert YubiKey #2', '')])
        self.assertNotEqual(rc, 0, out)
        self.assertIn('differs from YubiKey #1', out)
        self.assertEqual(self.helper_text(), '#!/bin/sh\necho original-helper\n')

    def test_slot2_refusal_duplicate_serial_multi_key_and_single_key_quit(self):
        # 1st: two keys -> re-prompt; 2nd: slot 2 programmed -> user says n; 3rd: key 1 programmed;
        # 4th: same serial 111111 -> re-prompt; 5th: no key inserted -> choice q -> aborts cleanly
        (self.state / 'list.1').write_text('111111\n222222\n')
        (self.state / 'list.2').write_text('111111\n')
        (self.state / 'info.1').write_text('Slot 2: programmed\n')
        (self.state / 'list.3').write_text('111111\n')
        (self.state / 'list.4').write_text('111111\n')
        (self.state / 'list.5').write_text('111111\n')
        (self.state / 'list.6').write_text('')
        rc, out = run_pty(['bash', str(self.repo / 'scripts/setup-yubikeys.sh')], self.env,
                          responses=[('Overwrite it', 'y'),
                                     ('Insert your FIRST YubiKey', ''),
                                     ('Insert your FIRST YubiKey', ''),
                                     ('Overwrite slot 2?', 'n'),
                                     ('Insert your FIRST YubiKey', ''),
                                     ('Insert YubiKey #2', ''),
                                     ('Insert YubiKey #2', ''),
                                     ('Choice [1/2/q]:', 'q')])
        self.assertNotEqual(rc, 0, out)
        self.assertIn('Multiple YubiKeys detected', out)
        self.assertIn('Slot 2 left unchanged', out)
        self.assertIn('Same YubiKey still inserted', out)
        self.assertEqual(self.helper_text(), '#!/bin/sh\necho original-helper\n')


if __name__ == '__main__':
    unittest.main()
