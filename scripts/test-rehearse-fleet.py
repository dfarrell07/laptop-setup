#!/usr/bin/env python3
"""scripts/rehearse-fleet.py (make rehearse-fleet): the swarm steps after fleet-sign, run in a throwaway home with fakes.
The rehearsal is the test: every check it makes must pass, and it must leave the real home alone."""
import importlib.util
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
import unittest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('rehearse_fleet', ROOT / 'scripts/rehearse-fleet.py')
rf = importlib.util.module_from_spec(_spec)
sys.modules['rehearse_fleet'] = rf
_spec.loader.exec_module(rf)

# what the owner relies on after the touch: each of these claims must appear among the passed checks
CLAIMS = (
    'a signature without the touch is refused',
    'a software key type is refused',
    'a touch key that is not pinned is refused',
    'verify accepts the touch signature',
    'with the switch off a run is only a plan: disabled, exit 0',
    'make fleet-ensure-on succeeds (also from inside an agent session)',
    'the first timer run exits 0 and starts every standing agent once',
    'the next run starts nothing',
    'after the grace it is stopped (--if-dead --if-swarm) and started once',
    'a vanished session is started at once',
    'a session the swarm did not start is blocked, left alone, and the run fails (exit 1)',
    'a failed start exits 1, is not hidden, and the next agent is still started',
    'the third failure in a day gives up: even a working launcher is not asked again, exit 1',
    'a spec edited after signing no longer verifies',
    'the older, validly signed serial is refused (the floor)',
    'make fleet-ensure-off succeeds and turns the one line to false',
    'the timer no longer runs anything',
    'SIGTERM during the apply: exit 1, the machine is as before, a second apply ran',
    'a second fleet-ensure-on changes nothing in config.yml',
)
# files only the rehearsed steps write (folders such as ~/.local/bin change whenever any other session works): a real home that
# gains, loses or rewrites one of these was reached by the rehearsal
WATCHED = ('.config/systemd/user/agent-swarm-ensure.service', '.config/systemd/user/agent-swarm-ensure.timer',
           '.config/laptop-setup/swarm/swarm.sig', '.local/state/agent-swarm/ensure.json', '.local/state/agent-swarm/ensure-starts.json',
           '.local/state/agent-swarm/applied/current', '.local/libexec/agent-swarm/settings.json')


def stamp(path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_ino)
    except OSError:
        return None


class Rehearsal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = Path(os.path.expanduser('~'))
        cls.before = {w: stamp(home / w) for w in WATCHED}
        cls.home = home
        cls.work = Path(tempfile.mkdtemp(prefix='test-rehearse-fleet-', dir=os.environ.get('TMPDIR')))
        cls.lines = []
        cls.sandbox = rf.Sandbox(cls.work / 'sb')
        cls.rehearsal = rf.Rehearsal(cls.sandbox, out=cls.lines.append)
        cls.ok = cls.rehearsal.run_all()
        cls.after = {w: stamp(home / w) for w in WATCHED}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def test_every_check_passes(self):
        self.assertTrue(self.ok, '\n'.join(line for line in self.lines if line.startswith('FAIL')))
        self.assertGreater(len(self.rehearsal.results), 60)

    def test_the_claims_the_owner_relies_on_were_checked(self):
        passed = {name.split(': ', 1)[1] for ok, name, _ in self.rehearsal.results if ok}
        missing = [c for c in CLAIMS if c not in passed]
        self.assertEqual(missing, [])

    def test_every_stage_ran(self):
        stages = {name.split(':', 1)[0] for _, name, _ in self.rehearsal.results}
        self.assertEqual(stages, {'stage', 'sign', 'off', 'on', 'restart', 'tamper', 'rollback', 'again'})

    def test_the_real_home_was_not_touched(self):
        self.assertEqual(self.before, self.after)

    def test_only_the_sandbox_was_started_in(self):
        sb = self.sandbox
        for call in sb.calls():
            self.assertEqual(call['home'], str(sb.home))
        self.assertTrue(str(sb.home).startswith(str(self.work)))

    def test_no_state_is_left_running(self):
        self.assertFalse((self.sandbox.fake / 'timers.json').exists() and self.sandbox.timer_enabled())


class Plumbing(unittest.TestCase):
    def test_a_failed_check_is_reported_and_fails_the_run(self):
        work = Path(tempfile.mkdtemp(prefix='test-rehearse-fleet-', dir=os.environ.get('TMPDIR')))
        self.addCleanup(shutil.rmtree, work, True)
        lines = []
        rehearsal = rf.Rehearsal(object(), out=lines.append)
        rehearsal.stage('x')
        self.assertTrue(rehearsal.check('fine', True))
        self.assertFalse(rehearsal.check('broken', False, 'detail'))
        self.assertEqual(len(rehearsal.failed), 1)
        self.assertIn('FAIL x: broken', lines[-1])

    def test_a_sandbox_around_the_real_home_is_refused(self):
        with self.assertRaises(SystemExit):
            rf.Sandbox(Path.home())

    def test_a_used_workdir_is_refused(self):
        work = Path(tempfile.mkdtemp(prefix='test-rehearse-fleet-', dir=os.environ.get('TMPDIR')))
        self.addCleanup(shutil.rmtree, work, True)
        (work / 'x').write_text('x')
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(rf.main(['--workdir', str(work)]), 2)
        self.assertIn('not empty', err.getvalue())

    def test_the_touch_signature_has_user_presence_set_and_the_other_does_not(self):
        swarm = rf.load_swarm()
        pub, armored = rf.sk_signature(b'm', flags=1)
        self.assertTrue(pub.startswith(rf.SK_TYPE + ' '))
        self.assertIsNone(swarm.signature_touch_error(armored.encode()))
        _, untouched = rf.sk_signature(b'm', flags=0)
        self.assertTrue(swarm.signature_touch_error(untouched.encode()))
        _, software = rf.sk_signature(b'm', key_type='ssh-ed25519')
        self.assertTrue(swarm.signature_touch_error(software.encode()))


if __name__ == '__main__':
    unittest.main()
