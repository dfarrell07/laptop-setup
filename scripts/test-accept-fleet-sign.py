#!/usr/bin/env python3
"""scripts/accept-fleet-sign.py: a python without PyYAML runs again once under the checkout's venv python; with no venv it must
stop with a message naming the interpreter that works, not a traceback out of delegate-cron.py's import."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('accept_fleet_sign', ROOT / 'scripts/accept-fleet-sign.py')
afs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(afs)


class LoadCronTests(unittest.TestCase):
    def test_a_missing_yaml_names_the_venv_python(self):
        with tempfile.TemporaryDirectory() as d:
            cron = Path(d) / 'cron.py'
            cron.write_text('import yaml_missing_for_this_test\n')
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                afs.load_cron(cron)
        self.assertEqual(cm.exception.code, 2)
        msg = err.getvalue()
        self.assertIn('.venv/bin/python3 -I scripts/accept-fleet-sign.py', msg)
        self.assertIn('yaml_missing_for_this_test', msg)

    def test_other_import_errors_are_not_swallowed(self):
        with tempfile.TemporaryDirectory() as d:
            cron = Path(d) / 'cron.py'
            cron.write_text('raise ValueError("boom")\n')
            with self.assertRaises(ValueError):
                afs.load_cron(cron)

    def test_another_missing_module_is_not_blamed_on_the_interpreter(self):
        with tempfile.TemporaryDirectory() as d:
            cron = Path(d) / 'cron.py'
            cron.write_text('import no_such_module_for_this_test\n')
            with self.assertRaises(ModuleNotFoundError):
                afs.load_cron(cron)

    def test_the_hint_names_this_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            cron = Path(d) / 'cron.py'
            cron.write_text('import yaml_missing_for_this_test\n')
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                afs.load_cron(cron)
        self.assertIn('cd %s && ' % ROOT, err.getvalue())

    def test_the_usage_text_names_the_venv_python(self):
        self.assertIn('.venv/bin/python3 -I scripts/accept-fleet-sign.py', afs.__doc__)


class Reexec(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        patch = mock.patch.object(afs, 'REPO', self.repo)
        patch.start()
        self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('ACCEPT_FLEET_SIGN_REEXEC', None)

    def venv(self, executable=True):
        python = self.repo / '.venv/bin/python3'
        python.parent.mkdir(parents=True)
        python.write_text('')
        python.chmod(0o755 if executable else 0o644)
        return python

    def test_it_runs_again_under_the_venv_python_when_pyyaml_is_missing(self):
        python = self.venv()
        os.environ['ACCEPT_FLEET_SIGN_TEST_MARK'] = 'kept'
        with mock.patch.dict(sys.modules, {'yaml': None}), mock.patch.object(afs.os, 'execve') as execv:
            afs.reexec_for_yaml(['accept-fleet-sign.py', 'web', '--target', 'codex:work'])
        execv.assert_called_once()
        self.assertEqual(execv.call_args[0][0], str(python))
        argv = execv.call_args[0][1]
        self.assertEqual(argv[:2], [str(python), '-I'])
        self.assertEqual(argv[3:], ['web', '--target', 'codex:work'])
        self.assertEqual(execv.call_args[0][2]['ACCEPT_FLEET_SIGN_REEXEC'], '1')  # the child's guard against a loop
        self.assertEqual(execv.call_args[0][2]['ACCEPT_FLEET_SIGN_TEST_MARK'], 'kept')  # the rest of the environment goes along
        self.assertNotIn('ACCEPT_FLEET_SIGN_REEXEC', os.environ)  # not set in this process

    def test_the_guard_does_not_reach_what_the_child_runs(self):
        self.venv()
        for modules in ({'yaml': mock.Mock()}, {'yaml': None}):
            os.environ['ACCEPT_FLEET_SIGN_REEXEC'] = '1'  # as the re-exec'd child finds it
            with mock.patch.dict(sys.modules, modules), mock.patch.object(afs.os, 'execve') as execv:
                afs.reexec_for_yaml(['accept-fleet-sign.py'])
            execv.assert_not_called()
            self.assertNotIn('ACCEPT_FLEET_SIGN_REEXEC', os.environ, modules)

    def test_it_does_nothing_when_pyyaml_imports(self):
        self.venv()
        with mock.patch.dict(sys.modules, {'yaml': mock.Mock()}), mock.patch.object(afs.os, 'execve') as execv:
            afs.reexec_for_yaml(['accept-fleet-sign.py'])
        execv.assert_not_called()

    def test_it_runs_again_only_once_and_only_when_a_venv_python_exists(self):
        with mock.patch.dict(sys.modules, {'yaml': None}), mock.patch.object(afs.os, 'execve') as execv:
            afs.reexec_for_yaml(['accept-fleet-sign.py'])  # no .venv: the import error says what is missing
            self.venv()
            os.environ['ACCEPT_FLEET_SIGN_REEXEC'] = '1'
            afs.reexec_for_yaml(['accept-fleet-sign.py'])  # already tried: no loop
        execv.assert_not_called()

    def test_a_venv_python_that_cannot_be_run_does_not_crash(self):
        self.venv(executable=False)
        with mock.patch.dict(sys.modules, {'yaml': None}), mock.patch.object(afs.os, 'execve', side_effect=PermissionError('x')):
            afs.reexec_for_yaml(['accept-fleet-sign.py'])  # carries on to the import, which names PyYAML
        self.assertNotIn('ACCEPT_FLEET_SIGN_REEXEC', os.environ)


if __name__ == '__main__':
    unittest.main()
