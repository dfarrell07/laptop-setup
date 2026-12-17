#!/usr/bin/env python3
"""scripts/accept-fleet-sign.py: a python without PyYAML must stop with a message naming the interpreter that works, not a
traceback out of delegate-cron.py's import."""
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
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


if __name__ == '__main__':
    unittest.main()
