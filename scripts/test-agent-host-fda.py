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

import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('agent_host_fda', ROOT / 'scripts/agent-host-fda.py')
fda = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fda)

REAL_RUN = subprocess.run  # the probe's subprocess.run is patched to the fake below
PATHS = {'tmux': '/bin/tmux-stub', 'python': sys.executable}


class FakeLaunchd:
    """Runs the probe payload at submit, as the host would, unless that host does not answer; `fail` makes submit raise."""

    def __init__(self, silent=(), fail=False):
        self.silent, self.fail, self.jobs, self.calls = set(silent), fail, {}, []

    def run(self, argv, **_kwargs):
        self.calls.append(argv)
        if argv[:2] == ['launchctl', 'submit']:
            if self.fail:
                raise subprocess.TimeoutExpired(argv, 1)
            label, command = argv[3], argv[5:]
            self.jobs[label] = command
            if label.split('.')[3] not in self.silent:
                at = command.index(fda.PAYLOAD)
                REAL_RUN([sys.executable, '-I', '-c', *command[at:]], check=True, capture_output=True,
                         env={'PATH': '/nonexistent'})  # its own launchctl remove fails quietly
        elif argv[:2] == ['launchctl', 'remove']:
            self.jobs.pop(argv[2], None)
        return subprocess.CompletedProcess(argv, 0, '', '')


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: REAL_RUN(['rm', '-rf', str(self.home)], check=False))
        self.addCleanup(lambda: REAL_RUN(['chmod', '-R', 'u+rwx', str(self.home)], check=False))

    def probe(self, launchd):
        with mock.patch.object(fda.subprocess, 'run', launchd.run), mock.patch.object(fda, 'WAIT_SECONDS', 0.5):
            return fda.probe(PATHS, self.home)

    def test_a_readable_folder_is_granted_and_nothing_is_left_behind(self):
        (self.home / 'Library/Mail').mkdir(parents=True)
        launchd = FakeLaunchd()
        self.assertEqual(self.probe(launchd), {'tmux': 0, 'python': 0})
        self.assertEqual(launchd.jobs, {})
        submit = next(c for c in launchd.calls if c[:2] == ['launchctl', 'submit'] and '.tmux.' in c[3])
        tmux = submit[5:]
        socket = tmux[2]
        self.assertEqual(tmux[:7], [PATHS['tmux'], '-L', socket, '-f', '/dev/null', 'new-session', '-d'])
        self.assertEqual(tmux[7:11], [os.path.realpath(sys.executable), '-I', '-c', fda.PAYLOAD])  # no shell between
        self.assertIn([PATHS['tmux'], '-L', socket, 'kill-server'], launchd.calls)  # the same server is killed

    def test_a_denied_folder_is_no_grant(self):
        mail = self.home / 'Library/Mail'
        mail.mkdir(parents=True)
        mail.chmod(0)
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

    def test_a_failing_submit_still_cleans_up(self):
        launchd = FakeLaunchd(fail=True)
        self.assertEqual(self.probe(launchd), {'tmux': None, 'python': None})
        removed = [c[2] for c in launchd.calls if c[:2] == ['launchctl', 'remove']]
        self.assertEqual(len(removed), 2)
        self.assertTrue(any(c[-1] == 'kill-server' for c in launchd.calls))


class MainTests(unittest.TestCase):
    def main(self, results, platform='darwin', paths=PATHS, argv=()):
        with mock.patch.object(fda.sys, 'platform', platform), mock.patch.object(fda, 'host_paths', return_value=dict(paths)), \
                mock.patch.object(fda, 'probe', return_value=results), contextlib.redirect_stdout(io.StringIO()) as out:
            return fda.main(list(argv)), out.getvalue()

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

    def test_an_unexpected_error_is_cannot_tell(self):
        with mock.patch.object(fda.sys, 'platform', 'darwin'), mock.patch.object(fda, 'host_paths', side_effect=RuntimeError), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(fda.main([]), 2)

    def test_open_names_tmux_the_launcher_and_python_app(self):
        with tempfile.TemporaryDirectory() as directory:
            version = Path(directory) / 'Versions/3.15'
            (version / 'bin').mkdir(parents=True)
            (version / 'Resources/Python.app').mkdir(parents=True)
            launcher = version / 'bin/python3.15'
            launcher.touch()
            opened = []
            with mock.patch.object(fda.subprocess, 'run', lambda argv, **_: opened.append(argv)):
                code, out = self.main({}, paths={'tmux': '/bin/sh', 'python': str(launcher)}, argv=['--open'])
            self.assertEqual(code, 0)
            app = os.path.realpath(version / 'Resources/Python.app')
            for target in (os.path.realpath('/bin/sh'), os.path.realpath(launcher), app):
                self.assertIn(target, out)
                self.assertIn(['open', '-R', target], opened)
            self.assertIn(['open', fda.PANE], opened)

    def test_python_is_found_on_the_launch_agents_path(self):
        with mock.patch.object(fda.shutil, 'which', side_effect=lambda name, path=None: f'{name}:{path}') as which:
            self.assertTrue(fda.host_paths()['python'].startswith('python3:' + os.path.expanduser('~/.local/bin')))
        self.assertTrue(which.called)

    def test_the_probe_fits_owner_todos_timeout(self):
        text = (ROOT / 'scripts/owner-todo.py').read_text()
        limit = float(text.split('\nPROBE_SECONDS = ', 1)[1].split()[0])
        self.assertLess(fda.BUDGET_SECONDS + 0.5, limit)  # interpreter start-up and the result reads
        self.assertLessEqual(fda.WAIT_SECONDS + 5 * fda.CALL_SECONDS, fda.BUDGET_SECONDS)

    def test_the_step_is_registered_for_macos_with_this_probe(self):
        entry = yaml.safe_load((ROOT / 'scripts/owner-actions.yml').read_text())['owner_actions']['agent-host-fda']
        self.assertEqual(entry['platform'], 'macos')
        self.assertEqual(entry['probe'], {'argv': ['scripts/agent-host-fda.py'], 'python': True})
        self.assertIn('scripts/agent-host-fda.py --open', entry['command'])


if __name__ == '__main__':
    unittest.main()
