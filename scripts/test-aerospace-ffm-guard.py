#!/usr/bin/env python3
"""aerospace-ffm-guard: leaves native fullscreen only for a floating window that stays focused and off screen."""
import importlib.util
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('ffm_guard', ROOT / 'roles/desktop/files/aerospace-ffm-guard.py')
ffm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ffm)

AS = '/bin/aerospace'


class Fake:
    """Runner answering list-windows --focused from a queue of focus lines and recording the other calls."""

    def __init__(self, focus, fullscreen_rc=0):
        self.focus, self.calls, self.fullscreen_rc = list(focus), [], fullscreen_rc

    def __call__(self, argv):
        self.calls.append(argv)
        if 'list-windows' in argv:
            line = self.focus.pop(0) if len(self.focus) > 1 else self.focus[0]
            return (1, '') if line is None else (0, line + '\n')
        return self.fullscreen_rc, ''

    def fullscreen_calls(self):
        return [c for c in self.calls if 'macos-native-fullscreen' in c]


class GuardTests(unittest.TestCase):
    def run_guard(self, runner, visible=frozenset()):
        lines = []
        done = ffm.guard(AS, runner, lambda: set(visible), lambda s: None, lines.append)
        return done, lines

    def test_tiled_window_is_left_alone(self):
        fake = Fake(['7|h_tiles|Chrome'])
        self.assertFalse(self.run_guard(fake)[0])
        self.assertEqual(fake.fullscreen_calls(), [])

    def test_floating_window_on_screen_is_left_alone(self):
        fake = Fake(['7|floating|Chrome'])
        self.assertFalse(self.run_guard(fake, {'7'})[0])
        self.assertEqual(fake.fullscreen_calls(), [])

    def test_floating_off_screen_window_leaves_fullscreen_and_is_logged(self):
        fake = Fake(['7|floating|Google Chrome'])
        done, lines = self.run_guard(fake, {'8'})
        self.assertTrue(done)
        self.assertEqual(fake.fullscreen_calls(), [[AS, 'macos-native-fullscreen', '--window-id', '7', '--fail-if-noop', 'off']])
        self.assertEqual(len(lines), 1)
        self.assertIn('Google Chrome', lines[0])
        self.assertIn('7', lines[0])

    def test_focus_changing_during_the_wait_does_nothing(self):
        fake = Fake(['7|floating|Chrome', '9|h_tiles|Terminal'])
        self.assertFalse(self.run_guard(fake)[0])
        self.assertEqual(fake.fullscreen_calls(), [])

    def test_a_window_that_is_not_fullscreen_is_not_logged(self):
        fake = Fake(['7|floating|Chrome'], fullscreen_rc=1)
        done, lines = self.run_guard(fake)
        self.assertFalse(done)
        self.assertEqual(lines, [])

    def test_unknown_on_screen_list_does_nothing(self):
        fake = Fake(['7|floating|Chrome'])
        self.assertFalse(ffm.guard(AS, fake, lambda: None, lambda s: None, None))
        self.assertEqual(fake.fullscreen_calls(), [])

    def test_main_exits_zero_when_aerospace_fails(self):
        with tempfile.TemporaryDirectory() as name:
            fake = Fake([None])
            self.assertEqual(ffm.main(['--aerospace', AS], fake, lambda: set(), lambda s: None, Path(name) / 'lock'), 0)
            self.assertEqual(fake.fullscreen_calls(), [])

    def test_main_exits_zero_on_bad_arguments_and_exceptions(self):
        self.assertEqual(ffm.main([]), 0)

        def boom(argv):
            raise RuntimeError('x')
        with tempfile.TemporaryDirectory() as name:
            self.assertEqual(ffm.main(['--aerospace', AS], boom, lambda: set(), lambda s: None, Path(name) / 'lock'), 0)

    def test_main_does_nothing_when_another_instance_holds_the_lock(self):
        import fcntl
        with tempfile.TemporaryDirectory() as name:
            lock = Path(name) / 'lock'
            with lock.open('w') as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fake = Fake(['7|floating|Chrome'])
                self.assertEqual(ffm.main(['--aerospace', AS], fake, lambda: set(), lambda s: None, lock), 0)
                self.assertEqual(fake.calls, [])

    def test_main_checks_a_window_focused_while_the_first_was_settling(self):
        # 7 is focused, then 9 takes focus during 7's settle (its own instance found the lock held and exited)
        fake = Fake(['7|floating|Chrome', '7|floating|Chrome', '9|floating|Safari', '9|floating|Safari',
                     '9|floating|Safari', '9|floating|Safari'])
        with tempfile.TemporaryDirectory() as name, patch.object(ffm, 'LOG', Path(name) / 'events'):
            self.assertEqual(ffm.main(['--aerospace', AS], fake, lambda: set(), lambda s: None, Path(name) / 'lock'), 0)
            self.assertIn('Safari', ffm.LOG.read_text())
        self.assertEqual([c[3] for c in fake.fullscreen_calls()], ['9'])

    @unittest.skipUnless(sys.platform == 'darwin', 'CoreGraphics is macOS only')
    def test_on_screen_ids_lists_numeric_window_ids_on_macos(self):
        ids = ffm.on_screen_ids()
        self.assertIsNotNone(ids)
        self.assertTrue(ids and all(i.isdigit() and i != '0' for i in ids))

    @unittest.skipIf(sys.platform == 'darwin', 'checks the fallback off macOS')
    def test_on_screen_ids_is_none_without_coregraphics(self):
        self.assertIsNone(ffm.on_screen_ids())


if __name__ == '__main__':
    unittest.main()
