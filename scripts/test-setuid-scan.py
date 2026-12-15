#!/usr/bin/env python3
"""Behaviour of roles/system/files/setuid-scan.sh: first-run baseline, deviation reports and the baseline roll-forward.

The script runs from a copy whose only change is BASELINE_DIR, pointed into a temporary directory, and a findmnt shim
names two temporary filesystem roots, so nothing under /var or outside the fixture is read or written."""
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/system/files/setuid-scan.sh'
BASELINE_LINE = 'BASELINE_DIR=/var/lib/setuid-scan\n'


def setuid(path, mode=0o4755):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!/bin/sh\n')
    path.chmod(mode)
    return str(path)


class SetuidScanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        if subprocess.run(['bash', '-c', 'mapfile -t x < /dev/null'], capture_output=True).returncode:
            self.skipTest('setuid-scan.sh needs bash 4 or later (mapfile)')
        probe = Path(setuid(self.home / 'probe/x'))
        found = subprocess.run(['find', str(probe.parent), '-perm', '/6000', '-type', 'f'],
                               capture_output=True, text=True).stdout.split()
        shutil.rmtree(probe.parent)
        if found != [str(probe)]:
            self.skipTest('find on PATH has no -perm /MODE (the script runs with GNU find on Linux)')
        self.one = self.home / 'fs one'  # a mount point with a space: findmnt -l prints it unescaped
        self.two = self.home / 'fs2'
        self.state = self.home / 'state'
        self.baseline = self.state / 'baseline'
        self.tmpdir = self.home / 'tmp'
        self.tmpdir.mkdir()
        text = SCRIPT.read_text()
        self.assertEqual(text.count(BASELINE_LINE), 1)
        copy = text.replace(BASELINE_LINE, 'BASELINE_DIR=' + shlex.quote(str(self.state)) + '\n')
        self.assertNotIn('/var', text.replace(BASELINE_LINE, ''))  # the copy writes nowhere else
        self.script = self.home / 'setuid-scan.sh'
        self.script.write_text(copy)
        bin_dir = self.home / 'bin'
        bin_dir.mkdir()
        findmnt = bin_dir / 'findmnt'
        log = shlex.quote(str(self.home / 'findmnt-args'))
        # Each root twice: the script deduplicates
        findmnt.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" > {log}\n'
                           f'printf "%s\\n" {shlex.quote(str(self.one))} {shlex.quote(str(self.two))} '
                           f'{shlex.quote(str(self.one))}\n')
        findmnt.chmod(0o700)
        self.env = dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}', TMPDIR=str(self.tmpdir))
        self.su = setuid(self.one / 'usr/bin/su')
        self.wall = setuid(self.two / 'usr/bin/wall', 0o2755)
        (self.one / 'usr/bin/plain').write_text('')
        (self.one / 'usr/bin/plain').chmod(0o755)
        # Image layers hold setuid files and change on every pull: never part of the list
        setuid(self.two / 'var/lib/containers/storage/overlay/l1/usr/bin/sudo')

    def scan(self):
        result = subprocess.run(['bash', str(self.script)], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(self.tmpdir.iterdir()), [], 'the scan list is removed on exit')
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ['baseline'], 'no baseline temp file is left')
        return result.stdout

    def recorded(self):
        return self.baseline.read_text().splitlines()

    def test_first_run_records_the_baseline_in_a_private_directory(self):
        self.state.mkdir(mode=0o755)
        out = self.scan()
        self.assertEqual(out, 'setuid-scan: baseline created — 2 setuid/setgid binaries recorded\n')
        self.assertEqual(sorted(self.recorded()), sorted([self.su, self.wall]))
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual((self.home / 'findmnt-args').read_text(), '-lno TARGET -t btrfs,ext4,xfs\n')

    def test_an_unchanged_system_matches_and_keeps_the_baseline(self):
        self.scan()
        before = self.baseline.stat()
        self.assertEqual(self.scan(), 'setuid-scan: OK — 2 setuid/setgid binaries match baseline\n')
        after = self.baseline.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))

    def test_new_and_removed_binaries_are_reported_then_become_the_baseline(self):
        self.scan()
        added = setuid(self.two / 'opt/tool/bin/helper')
        before = self.baseline.stat().st_ino
        out = self.scan()
        self.assertTrue(out.startswith('setuid-scan: DEVIATION — setuid/setgid binary list changed '
                                       '(3 current vs 2 baseline):\n'), out)
        self.assertIn('> ' + added + '\n', out)
        self.assertNotIn('< ', out)
        self.assertEqual(sorted(self.recorded()), sorted([self.su, self.wall, added]))
        self.assertNotEqual(self.baseline.stat().st_ino, before, 'the baseline is replaced by rename, not rewritten')
        self.assertEqual(self.scan(), 'setuid-scan: OK — 3 setuid/setgid binaries match baseline\n')
        os.chmod(self.su, 0o755)
        out = self.scan()
        self.assertIn('(2 current vs 3 baseline)', out)
        self.assertIn('< ' + self.su + '\n', out)
        self.assertEqual(sorted(self.recorded()), sorted([self.wall, added]))

    def test_a_newline_in_a_file_name_cannot_forge_a_log_line(self):
        self.scan()
        forged = 'x\nsetuid-scan: OK — 0 setuid/setgid binaries match baseline'
        setuid(self.one / forged)
        out = self.scan()
        self.assertIn('DEVIATION', out)
        self.assertFalse(any(line.startswith('setuid-scan: OK') for line in out.splitlines()), out)
        self.assertIn('> ' + str(self.one / forged.replace('\n', '?')) + '\n', out)
        self.assertEqual(len(self.recorded()), 3)

    def test_the_update_replaces_a_symlinked_baseline_instead_of_writing_through_it(self):
        self.scan()
        victim = self.home / 'victim'
        victim.write_text('untouched\n')
        self.baseline.unlink()
        self.baseline.symlink_to(victim)
        out = self.scan()
        self.assertIn('DEVIATION', out)
        self.assertEqual(victim.read_text(), 'untouched\n')
        self.assertFalse(self.baseline.is_symlink())
        self.assertEqual(sorted(self.recorded()), sorted([self.su, self.wall]))

    def test_an_unreadable_directory_does_not_abort_the_scan(self):
        if os.geteuid() == 0:
            self.skipTest('root reads a mode 000 directory')
        locked = self.one / 'locked'
        setuid(locked / 'hidden')
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        self.assertEqual(self.scan(), 'setuid-scan: baseline created — 2 setuid/setgid binaries recorded\n')
        self.assertEqual(sorted(self.recorded()), sorted([self.su, self.wall]))


if __name__ == '__main__':
    unittest.main()
