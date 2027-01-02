#!/usr/bin/env python3
"""Tests for keyring-ctl, which unlocks the login keyring after a gnome-keyring crash while it is armed.

The tools it calls are stubs, so no keyring, key or D-Bus is touched; the real daemon was exercised by hand in a private
PID namespace and session bus (docs/logins.md).
"""

import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CTL = ROOT / 'roles/dotfiles/files/keyring-ctl'
UNIT = ROOT / 'roles/dotfiles/templates/keyring-watch.service.j2'

# `session - sh -c SCRIPT` runs SCRIPT, so the real link/padd/setperm/timeout/unlink sequence goes through these stubs.
KEYCTL = r'''#!/bin/sh
echo "keyctl $*" >> "$STUB_DIR/calls"
case "$1" in
  search) [ -e "$STUB_DIR/armed" ] && echo 42 || exit 1 ;;
  pipe) cat "$STUB_DIR/password" ;;
  unlink) [ "$2" = 42 ] && rm -f "$STUB_DIR/armed" ;;
  session) shift; shift; exec "$@" ;;
  padd) cat > "$STUB_DIR/password"; touch "$STUB_DIR/armed"; echo 42 ;;
esac
exit 0
'''

# The lock flag comes from a file; "status" reports the pid in owner-pid, if any. A "silent" file makes the flag
# unanswerable, as for a daemon that has not finished starting.
BUSCTL = r'''#!/bin/sh
case "$*" in
  *GetAll*) [ ! -e "$STUB_DIR/silent" ] || exit 1; printf 'a{sv} 1 "Locked" %s\n' "$(cat "$STUB_DIR/flag")" ;;
  *status*) [ -s "$STUB_DIR/owner-pid" ] && echo "PID=$(cat "$STUB_DIR/owner-pid")" || exit 1 ;;
esac
'''

DAEMON = r'''#!/bin/sh
echo "daemon $*" >> "$STUB_DIR/calls"
cat > "$STUB_DIR/daemon-stdin"
[ ! -e "$STUB_DIR/unlocks" ] || echo "b false" > "$STUB_DIR/flag"
[ ! -e "$STUB_DIR/slow" ] || touch "$STUB_DIR/silent"
# the name owner is a process that lives on, with --login in its command line (the trailing : stops sh from exec'ing)
if [ -e "$STUB_DIR/stock" ]; then sh -c 'sleep 8; :' stub >/dev/null 2>&1 &  # D-Bus activated it, no password
else sh -c 'sleep 8; :' stub --login >/dev/null 2>&1 & fi
echo $! > "$STUB_DIR/owner-pid"
'''

NOTIFY = '#!/bin/sh\necho "notify $*" >> "$STUB_DIR/calls"\n'

# Prints one ownership change and exits, as dbus-monitor does when the bus goes away.
MONITOR = '#!/bin/sh\necho "signal member=NameOwnerChanged"\n'


@unittest.skipUnless(sys.platform == 'linux', 'keyring-ctl is installed on Linux only')
class KeyringCtl(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        for name, body in (('keyctl', KEYCTL), ('busctl', BUSCTL), ('daemon', DAEMON),
                           ('notify-send', NOTIFY), ('dbus-monitor', MONITOR)):
            (self.dir / name).write_text(body)
            (self.dir / name).chmod(0o755)
        self.flag('b true')
        (self.dir / 'password').write_text('secret')

    def flag(self, value):
        (self.dir / 'flag').write_text(value + '\n')

    def run_ctl(self, *args, stdin=''):
        env = {
            'PATH': f'{self.dir}:/usr/bin:/bin',
            'STUB_DIR': str(self.dir),
            'XDG_RUNTIME_DIR': str(self.dir),
            'KEYRING_CTL_TEST': '1',
            'KEYRING_CTL_DAEMON': str(self.dir / 'daemon'),
        }
        return subprocess.run(['bash', str(CTL), *args], env=env, input=stdin, text=True,
                              capture_output=True, timeout=60)

    def calls(self):
        path = self.dir / 'calls'
        return path.read_text() if path.exists() else ''

    def arm_state(self, armed=True, unlocks=True):
        if armed:
            (self.dir / 'armed').touch()
        if unlocks:
            (self.dir / 'unlocks').touch()

    def test_recover_does_nothing_when_not_armed(self):
        result = self.run_ctl('recover')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('daemon', self.calls())

    def test_recover_does_nothing_when_unlocked(self):
        self.arm_state()
        self.flag('b false')
        self.assertEqual(self.run_ctl('recover').returncode, 0)
        self.assertNotIn('daemon', self.calls())

    def test_an_unanswerable_lock_state_is_reported_as_unknown_and_left_alone(self):
        self.arm_state()
        (self.dir / 'flag').unlink()
        result = self.run_ctl('recover')
        self.assertEqual(result.returncode, 0)
        self.assertIn('unknown', result.stderr)
        self.assertNotIn('daemon', self.calls())

    def test_armed_and_locked_starts_the_daemon_with_the_password_on_stdin(self):
        self.arm_state()
        result = self.run_ctl('recover')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('daemon --login --daemonize', self.calls())
        self.assertEqual((self.dir / 'daemon-stdin').read_text(), 'secret')
        self.assertIn('unlocked again', result.stderr)
        self.assertNotIn('secret', result.stdout + result.stderr + self.calls())

    def test_only_the_users_gnome_keyring_daemon_is_killed(self):
        # A process that is not gnome-keyring-daemon owns the name: it is left alone.
        sleeper = subprocess.Popen(['sleep', '60'])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        (self.dir / 'owner-pid').write_text(str(sleeper.pid))
        self.arm_state()
        self.assertEqual(self.run_ctl('recover').returncode, 0)
        self.assertIsNone(sleeper.poll())
        # The real one, named as the kernel shows it (15 characters), is stopped before the new daemon starts.
        fake = self.dir / 'gnome-keyring-d'
        shutil.copy('/usr/bin/sleep', fake)
        # Started from a shell that exits, so init reaps it (a child of this test would linger as a zombie).
        started = subprocess.run(['sh', '-c', f'{fake} 60 >/dev/null 2>&1 & echo $!'], capture_output=True, text=True)
        victim = int(started.stdout)
        self.addCleanup(lambda: subprocess.run(['kill', str(victim)], capture_output=True))
        (self.dir / 'owner-pid').write_text(str(victim))
        self.flag('b true')
        self.assertEqual(self.run_ctl('recover').returncode, 0)
        deadline = time.time() + 5
        while Path(f'/proc/{victim}').exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(Path(f'/proc/{victim}').exists(), 'the old keyring daemon was not stopped')

    def test_a_slow_start_is_not_taken_for_a_wrong_password(self):
        self.arm_state()
        (self.dir / 'slow').touch()
        result = self.run_ctl('recover')
        self.assertEqual(result.returncode, 1)
        self.assertIn('left armed', result.stderr)
        self.assertTrue((self.dir / 'armed').exists())
        self.assertNotIn('notify', self.calls())

    def test_an_old_daemon_that_will_not_die_is_not_a_wrong_password(self):
        fake = self.dir / 'gnome-keyring-d'
        fake.write_text("#!/bin/sh\ntrap '' TERM\nwhile :; do sleep 1; done\n")
        fake.chmod(0o755)
        started = subprocess.run(['sh', '-c', f'{fake} >/dev/null 2>&1 & echo $!'], capture_output=True, text=True)
        victim = int(started.stdout)
        self.addCleanup(lambda: subprocess.run(['kill', '-9', str(victim)], capture_output=True))
        (self.dir / 'owner-pid').write_text(str(victim))
        self.arm_state(unlocks=False)
        result = self.run_ctl('recover')
        self.assertEqual(result.returncode, 1)
        self.assertIn('left armed', result.stderr)
        self.assertTrue((self.dir / 'armed').exists())
        self.assertNotIn('daemon --login', self.calls())
        self.assertNotIn('notify', self.calls())

    def test_a_stock_daemon_started_in_the_gap_is_not_a_wrong_password(self):
        self.arm_state(unlocks=False)
        (self.dir / 'stock').touch()
        result = self.run_ctl('recover')
        self.assertEqual(result.returncode, 1)
        self.assertIn('left armed', result.stderr)
        self.assertTrue((self.dir / 'armed').exists())
        self.assertNotIn('notify', self.calls())

    def test_two_recoveries_never_run_at_once(self):
        import fcntl
        self.arm_state()
        with open(self.dir / 'keyring-ctl.lock', 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = self.run_ctl('recover')
        self.assertEqual(result.returncode, 1)
        self.assertIn('another recovery is running', result.stderr)
        self.assertNotIn('daemon --login', self.calls())

    def test_a_password_that_fails_disarms_and_notifies_without_the_secret(self):
        self.arm_state(unlocks=False)
        result = self.run_ctl('recover')
        self.assertEqual(result.returncode, 1)
        self.assertIn('disarmed', result.stderr)
        self.assertFalse((self.dir / 'armed').exists())
        self.assertEqual(self.calls().count('daemon --login'), 3)
        self.assertIn('notify -u critical', self.calls())
        self.assertNotIn('secret', self.calls().split('notify', 1)[1])
        # Disarmed, so the watcher's next event restarts nothing: no loop on a bad password.
        before = self.calls().count('daemon --login')
        self.assertEqual(self.run_ctl('recover', '--quiet').returncode, 0)
        self.assertEqual(self.calls().count('daemon --login'), before)

    def test_arm_stores_the_password_with_the_documented_permissions_and_time(self):
        self.flag('b false')
        (self.dir / 'password').unlink()
        result = self.run_ctl('arm', '--stdin', '--hours', '3', stdin='hunter2\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dir / 'password').read_text(), 'hunter2')
        self.assertIn('armed for 3 hours', result.stderr)
        calls = self.calls()
        for expected in ('keyctl link @u @s', 'keyctl setperm 42 0x3f0b0000', 'keyctl timeout 42 10800'):
            self.assertIn(expected, calls)
        self.assertNotIn('hunter2', result.stdout + result.stderr + calls)

    def test_arm_unlocks_a_locked_keyring_at_once(self):
        self.arm_state(armed=False)
        result = self.run_ctl('arm', '--stdin', stdin='secret\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dir / 'daemon-stdin').read_text(), 'secret')

    def test_a_signal_at_either_password_prompt_ends_the_command_with_echo_restored(self):
        env = {'PATH': f'{self.dir}:/usr/bin:/bin', 'STUB_DIR': str(self.dir), 'XDG_RUNTIME_DIR': str(self.dir),
               'KEYRING_CTL_TEST': '1', 'KEYRING_CTL_DAEMON': str(self.dir / 'daemon')}
        for typed, prompt in [('', b'Login password'), ('typed-once\n', b'Again:')]:
            for number in [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]:
                with self.subTest(prompt=prompt, signal=number.name):
                    master, slave = pty.openpty()
                    process = subprocess.Popen(['bash', str(CTL), 'arm'], env=env, stdin=slave, stdout=slave,
                                               stderr=slave, start_new_session=True)
                    try:
                        os.write(master, typed.encode())
                        output, deadline = b'', time.monotonic() + 30
                        while time.monotonic() < deadline:
                            if select.select([master], [], [], .1)[0]:
                                output += os.read(master, 4096)
                            if prompt in output and not termios.tcgetattr(slave)[3] & termios.ECHO:
                                break
                        self.assertIn(prompt, output)
                        self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
                        os.killpg(process.pid, number)
                        self.assertEqual(process.wait(timeout=30), 130)
                        self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
                        self.assertNotIn('padd', self.calls())
                    finally:
                        if process.poll() is None:
                            os.killpg(process.pid, signal.SIGKILL)
                            process.wait()
                        os.close(master)
                        os.close(slave)

    def test_arm_rejects_bad_input(self):
        cases = (
            (('--stdin', '--hours', '0'), 'x\n'), (('--stdin', '--hours', '00'), 'x\n'),
            (('--stdin', '--hours', '08'), 'x\n'), (('--stdin', '--hours', '09'), 'x\n'),
            (('--stdin', '--hours', '01'), 'x\n'), (('--stdin', '--hours', '010'), 'x\n'),
            (('--stdin', '--hours', 'abc'), 'x\n'),
            (('--stdin', '--hours'), 'x\n'), (('--stdin', '--hours', '721'), 'x\n'),
            (('--stdin', '--bogus'), 'x\n'), (('--stdin',), '\n'),
            ((), 'x\n'),  # no terminal and no --stdin: a typed password would echo over ssh without -t
        )
        for args, stdin in cases:
            result = self.run_ctl('arm', *args, stdin=stdin)
            self.assertEqual(result.returncode, 2, (args, result.stderr))
        self.assertFalse((self.dir / 'armed').exists())

    def test_arm_rejects_leading_zero_hours_without_disarming(self):
        self.flag('b false')
        for hours in ('00', '08', '09', '010'):
            with self.subTest(hours=hours):
                self.arm_state(armed=True, unlocks=True)
                result = self.run_ctl('arm', '--stdin', '--hours', hours, stdin='x\n')
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertTrue((self.dir / 'armed').exists(), f'--hours {hours} disarmed the existing key')
                self.assertNotIn('keyctl unlink', self.calls())
                self.assertNotIn('keyctl timeout', self.calls())

    def test_disarm_and_status(self):
        self.arm_state()
        self.assertIn('armed: yes', self.run_ctl('status').stdout)
        self.run_ctl('disarm')
        status = self.run_ctl('status').stdout
        self.assertIn('armed: no', status)
        self.assertIn('login keyring: locked', status)

    def test_watch_recovers_at_start_and_fails_when_the_monitor_ends(self):
        self.arm_state()
        result = self.run_ctl('watch')
        # The stub monitor reports one ownership change and exits: systemd must see a failure and start it again.
        self.assertEqual(result.returncode, 1)
        self.assertIn('daemon --login', self.calls())

    def test_unknown_command_prints_usage(self):
        result = self.run_ctl('nope')
        self.assertEqual(result.returncode, 2)
        self.assertIn('usage: keyring-ctl', result.stderr)

    def test_test_hooks_are_ignored_without_the_test_switch(self):
        text = CTL.read_text()
        self.assertIn('if [ "${KEYRING_CTL_TEST:-}" = 1 ]; then', text)
        self.assertIn('daemon=/usr/bin/gnome-keyring-daemon', text)

    def test_the_watcher_unit_keeps_the_restarted_daemon_alive_and_comes_back(self):
        unit = UNIT.read_text()
        for line in ('ExecStart=%h/.local/bin/keyring-ctl watch', 'KillMode=process', 'Restart=always',
                     'StandardInput=null', 'UMask=0077', 'WantedBy=default.target'):
            self.assertIn(line, unit)


if __name__ == '__main__':
    unittest.main()
