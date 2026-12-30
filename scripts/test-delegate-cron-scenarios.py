#!/usr/bin/env python3
"""delegate-cron scenarios (roles/claude/files/delegate-cron.py, delegate-cron-watch.py): the real scheduler and the real
watcher through days of simulated time against the fake delegate of scripts/test-delegate-cron.py: a week of ticks, accounts
that are blocked or exhausted, a machine that sleeps or has its clock moved, and what the watcher says about the scheduler's
own `status --json` (false alarms and silence that should have been an alarm)."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
BUILDER = Path(os.environ.get('DC_TEST_FILE') or ROOT / 'scripts/test-delegate-cron.py')
WATCH = ROOT / 'roles/claude/files/delegate-cron-watch.py'

spec = importlib.util.spec_from_file_location('dc_builder_tests', str(BUILDER))
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)
Base, task, local_ts = builder.Base, builder.task, builder.local_ts

MIN, HOUR, DAY = 60, 3600, 86400
FAILING = ('failed', 'no-result', 'stuck', 'lost')


class Scenario(Base):
    def watch(self, now):
        """The watcher's verdict on the scheduler's real status JSON at time `now`: (exit code, output)."""
        code, out, _err = self.env.cli('status', '--json')
        self.assertEqual(code, 0)
        folder = Path(tempfile.mkdtemp(prefix='dcw-', dir=str(self.env.tmp)))
        status = folder / 'status.json'
        status.write_text(out)
        cron = folder / 'cron'
        cron.write_text('#!/bin/sh\ncat %s\n' % status)
        cron.chmod(0o755)
        todo = folder / 'todo'
        todo.write_text('#!/bin/sh\nprintf "%%s\\n" "$*" >> %s/todo-calls\n' % self.env.tmp)
        todo.chmod(0o755)
        self.todo_calls = self.env.tmp / 'todo-calls'
        env = dict(os.environ, DCW_CRON=str(cron), DCW_TODO=str(todo), DCW_STATE=str(self.env.tmp / 'dcw-state'),
                   DCW_NOW=str(int(now)))
        done = subprocess.run([sys.executable, '-I', str(WATCH)], env=env, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout

    def tick_every(self, start, end, step=10 * MIN, hook=None):
        t = start
        while t <= end:
            if hook:
                hook(t)
            self.env.tick(t)
            t += step

    def run_dirs(self):
        runs = self.env.home / '.cache' / 'delegate' / 'runs'
        return sorted(os.listdir(runs)) if runs.is_dir() else []


class WeekSoak(Scenario):
    def test_a_week_of_ticks_starts_each_task_once_a_day_and_never_names_an_account(self):
        self.env.write_catalog([task('morning', '30 6 * * *'), task('weekdays', '0 9 * * 1-5'), task('monday', '0 5 * * 1')],
                               settings={'max_runs': 2})
        self.env.finish(0)  # every run is finished by the next tick
        start = local_ts(2026, 12, 14, 0, 0)  # a Monday
        self.tick_every(start, start + 7 * DAY - MIN)
        ids = [row['argv'] for row in self.env.runs()]
        self.assertTrue(all('--target' not in argv for argv in ids), 'no run may name an account')
        self.assertEqual(len(ids), 7 + 5 + 1)  # 7 mornings, Mon-Fri 09:00, one Monday 05:00
        state = self.env.state()
        self.assertEqual(state['running'], [])
        code, out = self.watch(start + 7 * DAY)
        self.assertEqual((code, out.strip()), (0, 'delegate-cron: all well'), out)

    def test_the_week_with_every_account_blocked_for_two_days_runs_the_blocked_fires_once_when_they_return(self):
        self.env.write_catalog([task('morning', '30 6 * * *')], settings={'max_runs': 2})
        self.env.finish(0)
        start = local_ts(2026, 12, 14, 0, 0)
        blocked = {'claude:personal': 'blocked', 'agy:personal': 'blocked', 'claude:work': 'blocked'}
        opened = {'claude:personal': 'ok', 'agy:personal': 'ok', 'claude:work': 'ok'}

        def hook(t):
            self.env.cfg({'accounts': blocked if start + DAY <= t < start + 3 * DAY else opened})

        self.tick_every(start, start + 2 * DAY + 12 * HOUR, hook=hook)  # to the middle of day 3
        self.assertEqual(len(self.run_dirs()), 1)  # Monday's; Tuesday's and Wednesday's 06:30 found no account with room
        code, out = self.watch(start + 2 * DAY + 12 * HOUR)
        self.assertNotIn('missed', out)  # waiting is not a miss: the fire stays pending until it starts
        self.tick_every(start + 2 * DAY + 12 * HOUR + 5 * MIN, start + 4 * DAY, hook=hook)  # accounts back from day 4 00:00
        self.assertEqual(len(self.run_dirs()), 3)  # the two blocked fires ran once between them, then Thursday's own 06:30
        code, out = self.watch(start + 4 * DAY)
        self.assertEqual((code, out.strip()), (0, 'delegate-cron: all well'), out)


class SleepAndClock(Scenario):
    def one_daily(self, **extra):
        self.env.write_catalog([task('t1', '30 6 * * *', **extra)], settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))  # the first trusted tick only sets the starting point

    def carried(self, cron, zones, change, step):
        """The run count after ticks every `step` seconds from 4 h before `change` (the zone moves then) to 12 h after it."""
        self.setUp()
        self.env.write_catalog([task('t1', cron)], settings={'max_runs': 2})
        self.env.finish(0)
        t = change - 4 * HOUR
        while t < change + 12 * HOUR:
            os.environ['TZ'] = zones[t >= change]
            time.tzset()
            self.env.tick(t)
            t += step
        return len(self.run_dirs())

    def test_a_machine_carried_to_another_time_zone_neither_loses_nor_repeats_a_fire(self):
        east, west = ('EST5', 'CET-1'), ('CET-1', 'EST5')
        change = local_ts(2027, 1, 4, 19, 0)  # a Monday, 14:00 EST and 20:00 CET
        for cron in ('0 17 * * 1', '2 17 * * 1'):
            for step in (5 * MIN, 50 * MIN):
                self.assertEqual(self.carried(cron, east, change, step), 1, ('east', cron, step))  # 17:00 was never shown
                self.assertEqual(self.carried(cron, west, change, step), 1, ('west', cron, step))  # 17:00 is shown twice
        self.assertEqual(self.carried('0 13 * * 1', east, change, 5 * MIN), 1)  # ran before the change: not again
        self.assertEqual(self.carried('0 23 * * 1', east, change, 5 * MIN), 1)  # after it: by the new clock

    def test_a_weekly_fire_skipped_by_a_zone_change_during_days_asleep_still_runs(self):
        self.setUp()
        os.environ['TZ'] = 'EST5'
        time.tzset()
        self.env.write_catalog([task('t1', '0 17 * * 1')], settings={'max_runs': 2})
        self.env.finish(0)
        left = local_ts(2027, 1, 4, 14, 0)  # the lid is closed on Monday at 14:00 EST
        self.env.tick(left)
        os.environ['TZ'] = 'CET-1'
        time.tzset()
        for minute in range(3):
            self.env.tick(left + 4 * DAY + minute * MIN)
        self.assertEqual(len(self.run_dirs()), 1)

    def test_a_fire_after_one_that_already_ran_is_kept_when_the_zone_goes_west_and_back(self):
        # 13:00 ran in Warsaw; New York until 12:25 there, and back: 13:00 and 17:00 are skipped, and only the first already ran
        self.setUp()
        self.env.write_catalog([task('t1', '0 13,17 * * *')], settings={'max_runs': 2})
        self.env.finish(0)
        one = local_ts(2027, 1, 4, 12, 0)  # 13:00 in Warsaw
        for zone, minute in (('CET-1', -5), ('CET-1', 0), ('CET-1', 5), ('EST5', 10), ('EST5', 325), ('CET-1', 330), ('CET-1', 331)):
            os.environ['TZ'] = zone
            time.tzset()
            self.env.tick(one + minute * MIN)
        self.assertEqual(len(self.run_dirs()), 2)

    def test_a_weekly_fire_is_not_repeated_after_days_asleep_and_a_zone_further_west(self):
        self.setUp()
        os.environ['TZ'] = 'CET-1'
        time.tzset()
        self.env.write_catalog([task('t1', '30 6 * * 1')], settings={'max_runs': 2})
        self.env.finish(0)
        left = local_ts(2027, 1, 4, 5, 0)
        for minute in (0, 90, 95, 300):  # Monday 06:30 runs; the lid is closed at 10:00
            self.env.tick(left + minute * MIN)
        self.assertEqual(len(self.run_dirs()), 1)
        os.environ['TZ'] = 'EST5'
        time.tzset()
        for minute in range(3):
            self.env.tick(left + 4 * DAY + minute * MIN)
        self.assertEqual(len(self.run_dirs()), 1)

    def test_a_machine_that_sleeps_in_the_middle_of_a_tick_keeps_its_run(self):
        self.one_daily(timeout_min=10)
        self.env.tick(self.at(6, 30))
        self.env.tick(self.at(6, 31))
        prune = self.env.dc.prune_snapshots

        def nap(ctx, ts):  # the lid is closed after this tick looked at the run, and opened eight hours later
            self.env.dc.NOW[0] += 8 * HOUR
            prune(ctx, ts)

        self.env.dc.prune_snapshots = nap
        self.env.tick(self.at(6, 32))
        self.env.dc.prune_snapshots = prune
        self.env.tick(self.at(14, 33))
        self.assertEqual([r['id'] for r in self.env.state()['running']], ['t1'])
        self.env.finish(0)
        self.env.tick(self.at(14, 34))
        self.assertEqual(self.env.state()['tasks']['t1']['last']['outcome'], 'ok')

    def test_a_machine_asleep_over_a_fire_starts_it_once_when_inside_the_window(self):
        self.one_daily()
        self.env.finish(0)
        self.env.tick(self.at(7, 45))
        self.env.tick(self.at(7, 46))
        self.env.tick(self.at(7, 50))
        self.assertEqual(len(self.run_dirs()), 1)
        self.assertEqual(self.watch(self.at(7, 50))[0], 0)

    def test_a_machine_asleep_for_hours_still_starts_the_fire_once_when_it_is_back(self):
        self.one_daily()
        self.env.finish(0)
        self.env.tick(self.at(10, 0))  # three and a half hours late
        self.assertEqual(len(self.run_dirs()), 1)
        self.env.tick(self.at(10, 10))
        self.assertEqual(len(self.run_dirs()), 1)
        self.assertNotIn('MISSED', self.env.log())
        self.assertEqual(self.watch(self.at(10, 10))[0], 0)

    def test_a_machine_that_slept_for_days_with_a_task_waiting_is_not_starved_on_waking(self):
        self.one_daily()
        self.env.cfg({'run_codes': [3] * 50, 'accounts': {'claude:personal': 'blocked', 'agy:personal': 'blocked',
                                                          'claude:work': 'blocked'}})
        for minute in (31, 41, 51):
            self.env.tick(self.at(6, minute))
            self.assertEqual(self.watch(self.at(6, minute))[0], 0)
        wake = local_ts(2026, 12, 19, 9, 0)  # three days later: the watcher's first look and the tick both come late
        self.assertEqual(self.watch(wake)[0], 0)  # a tick not yet run is a first look only
        for step in range(1, 4):
            self.env.tick(wake + step * 10 * MIN - 60)
            code, out = self.watch(wake + step * 10 * MIN)
            self.assertNotIn('starved', out)
        self.assertEqual(code, 0, out)

    def test_a_watcher_that_looks_before_the_tick_after_a_wake_says_nothing(self):
        self.one_daily()
        self.env.finish(0)
        self.env.tick(self.at(6, 31))
        wake = local_ts(2026, 12, 15, 14, 0)
        self.assertEqual(self.watch(wake)[0], 0)  # the last tick is hours old: a first look
        self.env.tick(wake + 30)
        self.assertEqual(self.watch(wake + 10 * MIN)[0], 0)

    def test_a_machine_asleep_for_days_runs_the_task_once_not_once_per_fire(self):
        self.one_daily()
        self.env.finish(0)
        self.env.tick(local_ts(2026, 12, 18, 6, 45))  # three fires later, 15 minutes after the last
        self.assertEqual(len(self.run_dirs()), 1)
        self.assertNotIn('MISSED', self.env.log())

    def test_a_run_finished_while_the_machine_slept_is_collected_on_wake(self):
        self.one_daily()
        self.env.cfg({'status_default': 124})
        self.env.tick(self.at(6, 30))
        self.assertEqual(len(self.env.state()['running']), 1)
        self.env.finish(0)
        self.env.tick(self.at(14, 0))
        self.assertEqual(self.env.state()['running'], [])
        results = list((self.env.root / 'state' / 'results' / 't1').glob('*/outcome')) or list(
            (self.env.root / 'results' / 't1').glob('*/outcome'))
        self.assertEqual(len(results), 1)

    def test_a_run_still_going_after_two_limits_and_ten_minutes_is_stuck_and_reported(self):
        self.one_daily(timeout_min=5)
        self.env.cfg({'status_default': 124})
        self.tick_every(self.at(6, 30), self.at(6, 49), step=2 * MIN)
        self.assertEqual(len(self.env.state()['running']), 1)  # 2 x 5 + 10 minutes are not over yet
        self.env.tick(self.at(6, 51))
        self.assertEqual(self.env.state()['running'], [])
        code, out = self.watch(self.at(6, 51))
        self.assertIn('failed:t1: task t1 last outcome stuck', out)

    def test_a_clock_stepped_back_an_hour_does_not_start_the_same_fire_twice(self):
        self.one_daily()
        self.env.finish(0)
        self.env.tick(self.at(6, 30))
        self.env.tick(self.at(6, 40))
        for minute in range(0, 75, 5):  # the clock steps back to 05:45 and runs forward again through 06:30
            self.env.tick(self.at(5, 45) + minute * MIN)
        self.assertEqual(len(self.run_dirs()), 1)

    def test_two_ticks_in_one_minute_start_one_run(self):
        self.one_daily()
        self.env.tick(self.at(6, 30))
        self.env.tick(self.at(6, 30) + 20)
        self.assertEqual(len(self.run_dirs()), 1)


class WatcherAgainstTheRealStatus(Scenario):
    def setUp(self):
        super().setUp()
        self.env.write_catalog([task('t1', '30 6 * * *')], settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))

    def test_a_healthy_day_is_silent_before_during_and_after_a_run(self):
        self.env.cfg({'status_default': 124})
        for when in ((6, 29), (6, 31), (6, 50)):
            self.env.tick(self.at(*when))
            self.assertEqual(self.watch(self.at(*when))[0], 0, when)
        self.env.finish(0)
        self.env.tick(self.at(7, 0))
        self.assertEqual(self.watch(self.at(7, 0))[0], 0)

    def run_for(self, codes, first, last, accounts=None):
        """Tick and watch every ten minutes from `first` to `last` (minutes after 06:00); minute -> verdict of that moment."""
        self.env.cfg({'run_codes': codes, **({'accounts': accounts} if accounts else {})})
        seen = {}
        for minute in range(first, last + 1, 10):
            self.env.tick(self.at(6, 0) + minute * MIN)
            seen[minute] = self.watch(self.at(6, 0) + minute * MIN)
        return seen

    def test_a_task_the_tool_stops_is_seen_at_once(self):
        for code in (2, 4):
            self.setUp()
            seen = self.run_for([code], 30, 40)
            self.assertEqual(seen[30][0], 1, (code, seen[30]))
            self.assertIn('stopped:t1', seen[30][1])
            self.assertFalse(self.todo_calls.exists(), 'a stopped task is an agent\'s to repair first')

    def test_starts_that_keep_failing_are_flagged_the_same_morning(self):
        seen = self.run_for([1] * 60, 30, 240)
        flagged = [m for m, (code, _out) in seen.items() if code == 1]
        self.assertTrue(flagged, 'a task that never starts is flagged some time')
        self.assertLessEqual(flagged[0], 160)

    def test_starts_that_keep_failing_are_flagged_within_an_hour(self):
        # `fails` in status --json (three failed starts: 06:30, 06:36, 06:47) is what lets the watcher say so early
        seen = self.run_for([1] * 60, 30, 120)
        flagged = [m for m, (code, _out) in seen.items() if code == 1]
        self.assertTrue(flagged and flagged[0] <= 50, flagged[:1])
        self.assertIn('failing:t1', seen[flagged[0]][1])

    def test_a_task_waiting_for_an_account_is_quiet_for_hours_and_starts_when_one_has_room(self):
        blocked = {'claude:personal': 'blocked', 'agy:personal': 'blocked', 'claude:work': 'blocked'}
        seen = self.run_for([3] * 60, 30, 190, accounts=blocked)
        self.assertTrue(all(code == 0 and 'missed' not in out for code, out in seen.values()), seen)  # no window ends it
        self.assertEqual(self.run_dirs(), [])
        self.env.cfg({'accounts': {'claude:personal': 'ok', 'agy:personal': 'ok', 'claude:work': 'ok'}, 'run_codes': []})
        self.env.finish(0)
        self.env.tick(self.at(6, 0) + 200 * MIN)
        self.assertEqual(len(self.run_dirs()), 1)  # started as soon as an account had room, however late
        self.env.tick(self.at(6, 0) + 210 * MIN)
        self.assertEqual(self.watch(self.at(6, 0) + 211 * MIN)[0], 0)

    def test_a_daily_task_blocked_for_a_day_becomes_starved_although_each_fire_replaces_the_last(self):
        self.env.write_catalog([task('daily', '30 6,18 * * *')], settings={'max_runs': 2})  # a fire every 12 h
        self.env.tick(self.at(6, 0))
        seen = self.run_for([3] * 400, 30, 24 * 60 + 150,
                            accounts={'claude:personal': 'blocked', 'agy:personal': 'blocked', 'claude:work': 'blocked'})
        flagged = [m for m, (code, out) in seen.items() if 'starved:daily' in out]
        self.assertTrue(flagged, 'the watcher keeps its own clock: the status field moves with every replacing fire')
        self.assertGreaterEqual(flagged[0], 24 * 60 + 30)  # a day of watched time from the first look at 06:30
        self.assertEqual(self.run_dirs(), [])

    def test_a_weekly_task_that_waits_a_day_for_an_account_becomes_starved(self):
        self.env.write_catalog([task('weekly', '30 6 * * 2')], settings={'max_runs': 2})  # the 15th is a Tuesday
        self.env.tick(self.at(6, 0))
        seen = self.run_for([3] * 400, 30, 24 * 60 + 150,
                            accounts={'claude:personal': 'blocked', 'agy:personal': 'blocked', 'claude:work': 'blocked'})
        flagged = [m for m, (code, out) in seen.items() if 'starved:weekly' in out]
        self.assertTrue(flagged, 'a day with no start is flagged')
        self.assertGreaterEqual(flagged[0], 24 * 60 + 30)  # 24 h of watched time after the first look at 06:30, never before
        self.assertEqual(self.run_dirs(), [])

    def test_an_edited_catalog_is_untrusted_and_the_tick_that_refuses_is_still_a_tick(self):
        text = self.env.catalog_text()
        (self.env.root / 'catalog.yml').write_text(text.replace('max_runs: 2', 'max_runs: 3'))
        self.env.tick(self.at(6, 30))
        code, out = self.watch(self.at(6, 31))
        self.assertEqual(code, 1)
        self.assertIn('untrusted:', out)
        self.assertNotIn('stale-clock', out)

    def test_a_tick_that_never_comes_is_stale(self):
        self.env.tick(self.at(6, 1))
        self.assertEqual(self.watch(self.at(6, 9))[0], 0)
        self.assertEqual(self.watch(self.at(6, 12))[0], 0)  # one look is not enough: a machine just woken runs timers in any order
        code, out = self.watch(self.at(6, 22))
        self.assertIn('stale-clock', out)
        self.assertEqual(code, 1)
        self.assertFalse(self.todo_calls.exists())  # an agent repairs a timer
        for minute in range(30, 400, 10):  # none has in six hours: the owner hears of it
            self.watch(self.at(6, 0) + minute * MIN)
        self.assertIn('add delegate-cron-stale-clock --needs in person', self.todo_calls.read_text())
        self.env.tick(self.at(12, 41))
        self.assertEqual(self.watch(self.at(12, 42))[0], 0)
        self.assertIn('done delegate-cron-stale-clock', self.todo_calls.read_text())

    def test_pause_is_seen_and_resume_clears_it(self):
        self.env.cli('pause')
        self.env.tick(self.at(6, 1))
        self.assertIn('paused:', self.watch(self.at(6, 2))[1])
        self.env.cli('resume')
        self.env.tick(self.at(6, 3))
        self.assertEqual(self.watch(self.at(6, 4))[0], 0)


class Adversarial(Scenario):
    def test_internal_work_with_only_personal_accounts_stays_pending_and_never_starts_anywhere(self):
        self.env.write_catalog([task('int', '30 6 * * *', content='internal')], settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))
        self.env.cfg({'accounts': {'claude:personal': 'ok', 'agy:personal': 'ok'}})
        for minute in range(30, 190, 10):
            self.env.tick(self.at(6, 0) + minute * MIN)
        self.assertTrue(self.env.runs())
        for call in self.env.runs():
            argv = call['argv']
            self.assertEqual(argv[argv.index('--content') + 1], 'internal')
        self.assertEqual(self.run_dirs(), [])  # nothing was started on a personal account
        code, out = self.watch(self.at(9, 10))
        self.assertNotIn('missed', out)
        self.assertEqual(code, 0)  # pending for three hours is not yet a finding; starved:int comes at 24 h

    def test_a_stuck_run_holds_its_slot_until_release(self):
        self.env.write_catalog([task('slow', '*/10 * * * *', timeout_min=20), task('other', '5 * * * *')],
                               settings={'max_runs': 3})
        self.env.tick(self.at(5, 55))
        self.env.cfg({'status_default': 124})  # nothing ever finishes
        seen = []
        for minute in range(0, 120, 5):
            self.env.tick(self.at(6, 0) + minute * MIN)
            starts = [r for r in self.env.runs() if Path(r['argv'][r['argv'].index('--prompt-file') + 1]).name.startswith('slow-')]
            self.assertEqual(len(starts), 1 if minute < 60 else 2, minute)  # released at 55, next due at 60
            seen.append(self.watch(self.at(6, 0) + minute * MIN))
        self.assertTrue(any('stuck' in out for _code, out in seen), 'a run past its timeout is reported')

    def test_the_watcher_survives_a_catalog_with_no_tasks_and_an_empty_state(self):
        self.env.write_catalog([], settings={'max_runs': 2})
        self.env.tick(self.at(6, 0))
        self.assertEqual(self.watch(self.at(6, 1))[0], 0)


if __name__ == '__main__':
    unittest.main()
