#!/usr/bin/env python3
"""The owner-todo probe for Full Disk Access of the agents' hosts (scripts/agent-host-fda.py), with launchctl stubbed."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('agent_host_fda', ROOT / 'scripts/agent-host-fda.py')
fda = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fda)

REAL_RUN = subprocess.run  # the probe's subprocess.run is patched to the fake below
PATHS = {'tmux': '/bin/tmux-stub', 'python': sys.executable}


class FakeLaunchd:
    """Runs the probe payload at submit, as the host would, unless that host does not answer."""

    def __init__(self, silent=()):
        self.silent, self.jobs, self.calls = set(silent), {}, []

    def run(self, argv, **_kwargs):
        self.calls.append(argv)
        if argv[:2] == ['launchctl', 'submit']:
            label, command = argv[3], argv[5:]
            self.jobs[label] = command
            host = label.split('.')[3]
            if host not in self.silent:
                payload_at = command.index('-c')
                REAL_RUN([sys.executable, '-I', *command[payload_at:]], check=True)
        elif argv[:2] == ['launchctl', 'remove']:
            self.jobs.pop(argv[2], None)
        return subprocess.CompletedProcess(argv, 0, '', '')


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: REAL_RUN(['chmod', '-R', 'u+rwx', str(self.home)], check=False))
        self.addCleanup(lambda: REAL_RUN(['rm', '-rf', str(self.home)], check=False))

    def probe(self, launchd):
        with mock.patch.object(fda.subprocess, 'run', launchd.run), mock.patch.object(fda, 'WAIT_SECONDS', 0.5):
            return fda.probe(PATHS, self.home)

    def test_a_readable_folder_is_granted_and_the_jobs_are_removed(self):
        (self.home / 'Library/Mail').mkdir(parents=True)
        launchd = FakeLaunchd()
        self.assertEqual(self.probe(launchd), {'tmux': 0, 'python': 0})
        self.assertEqual(launchd.jobs, {})
        self.assertIn([PATHS['tmux'], '-L'], [call[:2] for call in launchd.calls])  # the throwaway server is killed

    def test_a_denied_folder_is_no_grant(self):
        mail = self.home / 'Library/Mail'
        mail.mkdir(parents=True)
        mail.chmod(0)
        self.addCleanup(mail.chmod, 0o700)
        if os.access(mail, os.R_OK):
            self.skipTest('running as root')
        self.assertEqual(self.probe(FakeLaunchd()), {'tmux': 1, 'python': 1})

    def test_a_later_folder_is_tried_when_the_first_is_missing(self):
        (self.home / 'Library/Messages').mkdir(parents=True)
        self.assertEqual(self.probe(FakeLaunchd()), {'tmux': 0, 'python': 0})

    def test_no_folder_or_no_answer_is_cannot_tell(self):
        self.assertEqual(self.probe(FakeLaunchd()), {'tmux': 3, 'python': 3})
        (self.home / 'Library/Mail').mkdir(parents=True)
        launchd = FakeLaunchd(silent={'tmux'})
        self.assertEqual(self.probe(launchd), {'tmux': None, 'python': 0})
        self.assertEqual(launchd.jobs, {})


class MainTests(unittest.TestCase):
    def main(self, results, platform='darwin', paths=PATHS):
        with mock.patch.object(fda.sys, 'platform', platform), mock.patch.object(fda, 'host_paths', return_value=dict(paths)), \
                mock.patch.object(fda, 'probe', return_value=results), contextlib.redirect_stdout(io.StringIO()) as out:
            return fda.main([]), out.getvalue()

    def test_exit_codes(self):
        self.assertEqual(self.main({'tmux': 0, 'python': 0}), (0, ''))
        code, out = self.main({'tmux': 1, 'python': 0})
        self.assertEqual(code, 1)
        self.assertIn('tmux', out)
        self.assertNotIn('python', out)
        self.assertEqual(self.main({'tmux': 1, 'python': None})[0], 1)  # a known lack wins over an unknown
        self.assertEqual(self.main({'tmux': 0, 'python': None})[0], 2)
        self.assertEqual(self.main({'tmux': 3, 'python': 0})[0], 2)
        self.assertEqual(self.main({'tmux': 0, 'python': 0}, platform='linux')[0], 2)
        self.assertEqual(self.main({}, paths={'tmux': None, 'python': sys.executable})[0], 2)

    def test_the_step_is_registered_for_macos_with_this_probe(self):
        import yaml
        entry = yaml.safe_load((ROOT / 'scripts/owner-actions.yml').read_text())['owner_actions']['agent-host-fda']
        self.assertEqual(entry['platform'], 'macos')
        self.assertEqual(entry['probe'], {'argv': ['scripts/agent-host-fda.py'], 'python': True})
        self.assertIn('scripts/agent-host-fda.py --open', entry['command'])


if __name__ == '__main__':
    unittest.main()
