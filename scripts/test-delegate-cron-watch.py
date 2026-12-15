#!/usr/bin/env python3
"""delegate-cron-watch (roles/claude/files/delegate-cron-watch.py): the real script against a fake `delegate-cron status
--json` and a fake `todo-here`: each finding, the once-only alerts log, todo-here add and done, a dead delegate-cron and the
waiting-time memory."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/delegate-cron-watch.py'
NOW = 1_800_000_000


def status(**over):
    base = {'paused': False, 'paused_elastic': False, 'last_tick': NOW - 60, 'running': [], 'launching': 0, 'trust': 'ok',
            'elastic': {}, 'tasks': {'merges': {'next': 'x', 'last': {'outcome': 'ok', 'at': NOW - 3600}, 'stopped': None,
                                                'pending': False}}}
    base.update(over)
    return base


class Watch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.cron = self.dir / 'cron'
        self.todo = self.dir / 'todo'
        self.calls = self.dir / 'todo-calls'
        self.todo.write_text('#!/bin/sh\nprintf "%%s\\n" "$*" >> %s\n' % self.calls)
        self.todo.chmod(0o755)
        self.set_status(status())

    def set_status(self, data, code=0, raw=None):
        body = raw if raw is not None else json.dumps(data)
        self.cron.write_text("#!/bin/sh\ncat <<'EOF'\n%s\nEOF\nexit %d\n" % (body, code))
        self.cron.chmod(0o755)

    def run_watch(self, now=NOW, *args, cron=None):
        env = dict(os.environ, DCW_CRON=str(cron or self.cron), DCW_TODO=str(self.todo), DCW_STATE=str(self.dir / 'state'),
                   DCW_NOW=str(now))
        return subprocess.run([sys.executable, '-I', str(SCRIPT)] + list(args), env=env, capture_output=True, text=True,
                              timeout=60)

    def alerts(self):
        path = self.dir / 'state' / 'alerts.log'
        return path.read_text().splitlines() if path.exists() else []

    def todo_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_all_well(self):
        done = self.run_watch()
        self.assertEqual((done.returncode, done.stdout.strip()), (0, 'delegate-cron: all well'))
        self.assertEqual((self.alerts(), self.todo_calls()), ([], []))
        self.assertEqual(self.run_watch(NOW, '--quiet').stdout, '')

    def test_untrusted_catalog_adds_one_todo_and_clears_it(self):
        self.set_status(status(trust='signature does not match'))
        done = self.run_watch()
        self.assertEqual(done.returncode, 1)
        self.assertIn('untrusted: catalog is not trusted: signature does not match', done.stdout)
        self.assertEqual(len(self.todo_calls()), 1)
        self.assertTrue(self.todo_calls()[0].startswith('add delegate-cron-untrusted --needs YubiKey touch'))
        self.run_watch()  # still wrong: no second log line or todo
        self.assertEqual((len(self.alerts()), len(self.todo_calls())), (1, 1))
        self.set_status(status())
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(self.todo_calls()[-1], 'done delegate-cron-untrusted')
        self.assertTrue(self.alerts()[-1].endswith('CLEAR untrusted'))

    def test_stale_clock_and_never_ticked(self):
        self.set_status(status(last_tick=NOW - 11 * 60))
        done = self.run_watch()
        self.assertIn('stale-clock: the last tick was 11 min ago', done.stdout)
        self.assertIn('add delegate-cron-stale-clock --needs in person', self.todo_calls()[0])
        self.set_status(status(last_tick=None))
        self.assertIn('stale-clock: no tick has ever run', self.run_watch().stdout)
        self.set_status(status(last_tick=NOW - 9 * 60))
        self.assertEqual(self.run_watch().returncode, 0)

    def test_stopped_task_needs_the_owner(self):
        data = status()
        data['tasks']['merges']['stopped'] = 'delegate refused: usage error'
        self.set_status(data)
        done = self.run_watch()
        self.assertIn('stopped:merges: task merges is stopped: delegate refused: usage error', done.stdout)
        self.assertIn('add delegate-cron-stopped-merges --needs YubiKey touch', self.todo_calls()[0])

    def test_failed_outcomes_are_logged_but_not_a_todo(self):
        for outcome in ('failed', 'no-result', 'stuck', 'lost'):
            data = status()
            data['tasks']['merges']['last'] = {'outcome': outcome}
            self.set_status(data)
            done = self.run_watch()
            self.assertIn('failed:merges: task merges last outcome %s' % outcome, done.stdout)
        data['tasks']['merges']['last'] = {'outcome': 'missed'}  # an outcome of an older delegate-cron: not a finding any more
        self.set_status(data)
        self.assertNotIn('missed', self.run_watch().stdout)
        self.assertEqual(self.todo_calls(), [])

    def test_ok_started_and_skipped_overlap_are_quiet(self):
        for outcome in ('ok', 'started', 'skipped-overlap'):
            data = status()
            data['tasks']['merges']['last'] = {'outcome': outcome}
            self.set_status(data)
            self.assertEqual(self.run_watch().returncode, 0, outcome)

    def test_a_task_that_keeps_failing_to_start_is_named_from_the_third_failure(self):
        for fails, flagged in ((0, False), (2, False), (3, True), (9, True)):
            view = {'next': 'x', 'last': None, 'stopped': None, 'pending': True, 'fails': fails, 'pending_since': NOW - 600}
            self.set_status(status(tasks={'merges': view}))
            done = self.run_watch()
            self.assertEqual('failing:merges' in done.stdout, flagged, (fails, done.stdout))

    def test_fails_and_pending_since_of_a_wrong_type_are_ignored(self):
        for fails, since in (('3', 'x'), (True, True), (-1, -5), (None, NOW + 99999), (3.5, [1])):
            view = {'next': 'x', 'last': None, 'stopped': None, 'pending': True, 'fails': fails, 'pending_since': since}
            self.set_status(status(tasks={'merges': view}))
            done = self.run_watch()
            self.assertNotIn('failing:', done.stdout, (fails, since))
            self.assertNotIn('starved:', done.stdout, (fails, since))

    def test_pending_since_from_delegate_cron_counts_even_on_the_first_look(self):
        view = {'next': 'x', 'last': None, 'stopped': None, 'pending': True, 'fails': 0, 'pending_since': NOW - 30 * 3600}
        self.set_status(status(tasks={'merges': view}))
        self.assertIn('starved:merges', self.run_watch().stdout)

    def test_a_task_due_and_not_started_becomes_starved_after_a_day(self):
        def at(now, pending=True):  # a live clock: the last tick is always a minute old
            data = status(last_tick=now - 60)
            data['tasks']['merges']['pending'] = pending
            self.set_status(data)
            return self.run_watch(now)

        self.assertEqual(at(NOW).returncode, 0)
        self.assertEqual(at(NOW + 3 * 3600).returncode, 0)  # hours of waiting (an account is full, the machine just woke) are fine
        self.assertEqual(at(NOW + 24 * 3600 - 60).returncode, 0)
        done = at(NOW + 24 * 3600)
        self.assertIn('starved:merges: task merges has been due for 24 h and has not started', done.stdout)
        self.assertEqual(at(NOW + 24 * 3600 + 120, pending=False).returncode, 0)  # it started: the clock resets
        self.assertEqual(at(NOW + 24 * 3600 + 240).returncode, 0)

    def test_a_reported_due_time_that_keeps_moving_forward_does_not_hide_starvation(self):
        # a daily task blocked for days: each new fire replaces the pending one, so `pending_since` is always recent
        def at(now):
            data = status(last_tick=now - 60)
            data['tasks']['merges']['pending'] = True
            data['tasks']['merges']['pending_since'] = now
            self.set_status(data)
            return self.run_watch(now)

        self.assertEqual(at(NOW).returncode, 0)
        self.assertEqual(at(NOW + 24 * 3600 - 60).returncode, 0)
        self.assertIn('starved:merges', at(NOW + 24 * 3600).stdout)

    def test_a_wait_with_no_ticks_is_the_stale_clock_not_starvation(self):
        view = {'next': 'x', 'last': None, 'stopped': None, 'pending': True, 'fails': 0, 'pending_since': NOW - 30 * 3600}
        self.set_status(status(last_tick=NOW - 3600, tasks={'merges': view}))
        out = self.run_watch().stdout
        self.assertIn('stale-clock', out)
        self.assertNotIn('starved', out)

    def test_paused_and_elastic_off(self):
        self.set_status(status(paused=True, paused_elastic=True, elastic={'off': True}))
        done = self.run_watch()
        self.assertIn('paused: delegate-cron is paused (elastic too)', done.stdout)
        self.assertIn('elastic-off:', done.stdout)

    def test_dead_delegate_cron_keeps_earlier_findings(self):
        self.set_status(status(trust='unsigned'))
        self.run_watch()
        self.assertEqual(len(self.todo_calls()), 1)
        for how in (dict(code=1), dict(code=0, raw='not json'), dict(code=0, raw='[]'), dict(code=0, raw='{"tasks": 3}')):
            self.set_status(None, **how)
            done = self.run_watch()
            self.assertEqual(done.returncode, 1)
            self.assertIn('unavailable:', done.stdout)
            self.assertIn('untrusted:', done.stdout)  # not forgotten, not cleared, no todo "done"
        self.assertEqual(len(self.todo_calls()), 1)
        self.assertEqual([line for line in self.alerts() if 'CLEAR' in line], [])
        self.set_status(status())  # it recovers: both clear
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(sum('CLEAR' in line for line in self.alerts()), 2)

    def test_missing_delegate_cron(self):
        done = self.run_watch(cron=self.dir / 'nothing-here')
        self.assertEqual(done.returncode, 1)
        self.assertIn('unavailable: delegate-cron is not installed at', done.stdout)

    def test_missing_todo_here_does_not_break_the_watch(self):
        self.todo.unlink()
        self.set_status(status(trust='unsigned'))
        done = self.run_watch()
        self.assertEqual(done.returncode, 1)
        self.assertTrue(self.alerts())

    def test_values_from_status_are_one_clean_line(self):
        data = status()
        data['tasks']['merges']['stopped'] = 'bad\nstopped: forged\x1b[31m ' + 'x' * 400
        self.set_status(data)
        out = self.run_watch().stdout
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertNotIn('\x1b', out)
        self.assertLess(len(out), 220)

    def test_hostile_task_ids_are_skipped(self):
        data = status()
        data['tasks']['../x\nfailed:forged'] = {'stopped': 'x', 'last': {'outcome': 'failed'}}
        self.set_status(data)
        self.assertEqual(self.run_watch().returncode, 0)

    def test_corrupt_state_is_rebuilt(self):
        self.set_status(status(trust='unsigned'))
        self.run_watch()
        (self.dir / 'state' / 'state.json').write_text('{"findings": [1], "pending": 5')
        self.assertEqual(self.run_watch().returncode, 1)

    def test_bad_usage_exits_2(self):
        self.assertEqual(self.run_watch(NOW, '--nope').returncode, 2)

    def test_alerts_log_is_trimmed(self):
        folder = self.dir / 'state'
        folder.mkdir()
        (folder / 'alerts.log').write_text('2026-01-01 00:00:00 old line\n' * 20000)
        self.set_status(status(trust='unsigned'))
        self.run_watch()
        self.assertLess((folder / 'alerts.log').stat().st_size, 150000)
        self.assertTrue(self.alerts()[-1].endswith('untrusted: catalog is not trusted: unsigned'))


if __name__ == '__main__':
    unittest.main()
