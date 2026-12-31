#!/usr/bin/env python3
"""delegate-cron-watch (roles/claude/files/delegate-cron-watch.py): the real script against a fake `delegate-cron status
--json` and a fake `todo-here`: each finding, the once-only alerts log, todo-here add and done with their retries, a dead
delegate-cron, the two-looks rule, the waiting-time memory (awake time only), hostile status and state files, the folder and
log safety."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/delegate-cron-watch.py'
NOW = 1_800_000_000
DAY = 86400
SIGN = 'cd ~/laptop-setup && make fleet-sign'


def status(**over):
    base = {'paused': False, 'paused_elastic': False, 'last_tick': NOW - 60, 'running': [], 'launching': 0, 'trust': 'ok',
            'elastic': {}, 'tasks': {'merges': {'next': 'x', 'last': {'outcome': 'ok', 'at': NOW - 3600}, 'stopped': None,
                                                'pending': False}}}
    base.update(over)
    return base


def waiting(**over):
    view = {'next': 'x', 'last': None, 'stopped': None, 'pending': True, 'fails': 0, 'pending_since': NOW}
    view.update(over)
    return view


class Watch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.cron = self.dir / 'cron'
        self.todo = self.dir / 'todo'
        self.calls = self.dir / 'todo-calls'
        self.refuse = self.dir / 'todo-refuses'  # while this file exists the fake todo-here fails
        self.todo.write_text('#!%s\nimport json, os, sys\nif os.path.exists(%r):\n    sys.exit(1)\n'
                             'open(%r, "a").write(json.dumps(sys.argv[1:]) + "\\n")\n'
                             % (sys.executable, str(self.refuse), str(self.calls)))
        self.todo.chmod(0o755)
        self.state = self.dir / 'state'
        self.set_status(status())

    def set_status(self, data, code=0, raw=None):
        body = raw if raw is not None else json.dumps(data)
        (self.dir / 'body').write_text(body)
        # the real command line: `delegate-cron status --json`; anything else is an error
        self.cron.write_text('#!/bin/sh\n[ "$1" = status ] && [ "$2" = --json ] && [ "$#" = 2 ] || exit 9\ncat %s\nexit %d\n'
                             % (self.dir / 'body', code))
        self.cron.chmod(0o755)

    def run_watch(self, now=NOW, *args, cron=None):
        body = self.dir / 'body'
        try:  # a live clock: unless a test sets its own last_tick, the last tick is a minute old at every look
            data = json.loads(body.read_text())
            if isinstance(data, dict) and data.get('last_tick') == NOW - 60:
                data['last_tick'] = now - 60
                body.write_text(json.dumps(data))
        except (OSError, ValueError, RecursionError):
            pass
        env = dict(os.environ, DCW_CRON=str(cron or self.cron), DCW_TODO=str(self.todo), DCW_STATE=str(self.state),
                   DCW_NOW=str(now))
        return subprocess.run([sys.executable, '-I', str(SCRIPT)] + list(args), env=env, capture_output=True, text=True,
                              timeout=60)

    def twice(self, now=NOW):
        self.run_watch(now)
        return self.run_watch(now + 600)

    def after_the_agents(self, now=NOW):
        """Every finding on record has stood just under the time agents have to repair it; the look that passes it."""
        state = self.saved()
        state['stood'] = {k: {'awake': 6 * 3600 - 600, 'seen': now - 600} for k in state['findings']}
        (self.state / 'state.json').write_text(json.dumps(state))
        return self.run_watch(now)

    def alerts(self):
        path = self.state / 'alerts.log'
        return path.read_text().splitlines() if path.exists() else []

    def todo_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def saved(self):
        return json.loads((self.state / 'state.json').read_text())

    def prime(self, **state):
        self.state.mkdir(exist_ok=True)
        (self.state / 'state.json').write_text(json.dumps(state))

    def test_interrupted_add_can_be_closed(self):
        self.set_status(status(trust='unsigned'))
        with self.todo.open('a') as handle:
            handle.write('if sys.argv[1] == "add": os.kill(os.getppid(), 9)\n')
        self.assertEqual(self.run_watch().returncode, -9)
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 0)
        self.assertEqual(self.todo_calls()[-1], ['done', 'delegate-cron-untrusted'])

    def test_removal_preserves_invalid_state(self):
        self.prime(todos='bad')
        self.assertNotEqual(self.run_watch(NOW, '--close-todos').returncode, 0)
        self.assertFalse((self.state / 'closed').exists())

    def test_pipes_do_not_block(self):
        self.state.mkdir()
        os.mkfifo(self.state / 'state.json')
        self.assertNotEqual(self.run_watch(NOW, '--close-todos').returncode, 0)
        (self.state / 'state.json').unlink()
        os.mkfifo(self.state / 'alerts.log')
        self.set_status(status(trust='unsigned'))
        self.assertEqual(self.run_watch().returncode, 1)
        os.mkfifo(self.state / 'closed')
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 0)
        self.assertTrue((self.state / 'closed').is_file())

    def test_all_well(self):
        done = self.run_watch()
        self.assertEqual((done.returncode, done.stdout.strip()), (0, 'delegate-cron: all well'))
        self.assertEqual((self.alerts(), self.todo_calls()), ([], []))
        self.assertEqual(self.run_watch(NOW, '--quiet').stdout, '')

    def test_untrusted_catalog_adds_one_todo_with_every_field_and_clears_it(self):
        self.set_status(status(trust='signature does not match'))
        done = self.run_watch()
        self.assertEqual(done.returncode, 1)
        self.assertIn('untrusted: catalog is not trusted: signature does not match', done.stdout)
        self.assertEqual(self.todo_calls(), [[
            'add', 'delegate-cron-untrusted', '--needs', 'YubiKey touch', '--what',
            'Sign the delegate-cron catalog again (catalog is not trusted: signature does not match)', '--command',
            SIGN, '--why',
            'scheduled runs are off until the catalog is signed and trusted', '--by', 'delegate-cron-watch']])
        self.run_watch()  # still wrong: no second log line or todo
        self.assertEqual((len(self.alerts()), len(self.todo_calls())), (1, 1))
        self.set_status(status())
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(self.todo_calls()[-1], ['done', 'delegate-cron-untrusted'])
        self.assertTrue(self.alerts()[-1].endswith('CLEAR untrusted'))

    def test_the_sign_step_is_the_owner_action_and_never_signs_an_unseen_catalog(self):
        # `delegate-cron sign --bump` signs whatever the installed catalog now holds: an edit nobody approved would get the touch
        actions = (ROOT / 'scripts/owner-actions.yml').read_text()
        step = actions[actions.index('  delegate-cron-sign:'):]
        listed = step[step.index('command: ') + len('command: '):].split('\n')[0]
        self.assertEqual(SIGN, 'cd ~/laptop-setup && ' + listed)  # the same command, so owner-todo shows one step
        data = status(trust='signature does not match')
        self.set_status(data)
        self.run_watch()
        data = status()
        data['tasks']['merges']['stopped'] = 'delegate refused: usage error'
        self.set_status(data)
        self.run_watch()
        self.after_the_agents()
        commands = [c[c.index('--command') + 1] for c in self.todo_calls() if c[0] == 'add']
        self.assertEqual(commands, [SIGN, 'agent-swarm status; logins'])  # an unfixed catalog is never offered for signing

    def test_a_task_that_fails_every_run_keeps_the_time_it_has_stood(self):
        failed, running = status(), status()
        failed['tasks']['merges']['last'] = {'outcome': 'failed'}
        running['tasks']['merges']['last'] = {'outcome': 'started'}
        for look, data in enumerate((failed, failed, running, running, failed, failed)):
            self.set_status(data)
            self.run_watch(NOW + 600 * look)
        self.assertEqual(self.saved()['stood']['failed:merges']['awake'], 1800)
        self.set_status(status())  # a good run ends it
        self.run_watch(NOW + 3600)
        self.assertNotIn('failed:merges', self.saved()['stood'])

    def test_an_item_of_an_older_watcher_is_taken_back_until_agents_had_their_time(self):
        data = status()
        data['tasks']['merges']['stopped'] = 'refused'
        self.set_status(data)
        self.prime(findings={'stopped:merges': 'x'}, todos={'stopped:merges': 0})
        self.run_watch()
        self.assertEqual(self.todo_calls(), [['done', 'delegate-cron-stopped-merges']])
        self.after_the_agents(NOW + 600)
        self.assertEqual(self.todo_calls()[-1][:2], ['add', 'delegate-cron-stopped-merges'])

    def test_untrusted_for_a_catalog_never_installed_adds_no_todo(self):
        self.set_status(status(trust='catalog.yml: No such file or directory'))
        done = self.run_watch()
        self.assertEqual(done.returncode, 1)
        self.assertIn('untrusted: catalog is not trusted: catalog.yml: No such file or directory', done.stdout)
        self.assertEqual((len(self.alerts()), self.todo_calls()), (1, []))  # the delegate-cron-sign owner step covers it

    def test_catalog_that_appears_but_is_still_untrusted_then_gets_the_sign_step(self):
        self.set_status(status(trust='catalog.yml: No such file or directory'))
        self.run_watch(NOW)
        self.assertEqual(self.todo_calls(), [])
        self.set_status(status(trust='catalog.yml.sig: sign it'))
        self.run_watch(NOW + 600)
        calls = self.todo_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][calls[0].index('--command') + 1], SIGN)

    def test_untrusted_for_another_missing_file_keeps_the_sign_step(self):
        for trust in ('/home/u/.config/allowed_signers: No such file or directory', '01-a.txt: No such file or directory'):
            self.calls.unlink(missing_ok=True)
            self.set_status(status(trust=trust))
            self.run_watch(NOW)
            calls = self.todo_calls()
            self.assertEqual(len(calls), 1, trust)
            self.assertEqual(calls[0][calls[0].index('--command') + 1], SIGN, trust)
            self.set_status(status())
            self.run_watch(NOW)

    def test_stale_clock_is_said_on_the_second_look_in_a_row(self):
        self.set_status(status(last_tick=NOW - 11 * 60))
        first = self.run_watch()  # a machine that has just woken runs its timers in any order
        self.assertEqual((first.returncode, first.stdout.strip()), (0, 'delegate-cron: all well'))
        self.assertEqual((self.alerts(), self.todo_calls()), ([], []))
        self.set_status(status(last_tick=NOW + 540))  # the tick came and went: the next look is clean
        self.assertEqual(self.run_watch(NOW + 600).returncode, 0)
        self.set_status(status(last_tick=NOW - 11 * 60))
        self.run_watch(NOW)
        done = self.run_watch(NOW + 600)  # now two looks in a row with no new tick
        self.assertEqual(done.returncode, 1)
        self.assertIn('stale-clock: the last tick was 21 min ago', done.stdout)
        self.assertEqual(self.todo_calls(), [])  # an agent repairs a timer: not the owner's yet
        self.after_the_agents(NOW + 600)
        self.assertEqual(self.todo_calls()[0][:5], ['add', 'delegate-cron-stale-clock', '--needs', 'in person', '--what'])
        self.set_status(status(last_tick=NOW + 1170))
        self.assertEqual(self.run_watch(NOW + 1200).returncode, 0)
        self.assertEqual(self.todo_calls()[-1], ['done', 'delegate-cron-stale-clock'])

    def test_the_stale_clock_edge_is_ten_minutes(self):
        self.set_status(status(last_tick=NOW - 600))
        self.assertEqual(self.run_watch().returncode, 0)  # exactly 10 minutes old is not stale
        self.set_status(status(last_tick=NOW - 601))
        self.assertEqual(self.run_watch().returncode, 0)  # first look only
        self.assertEqual(self.run_watch(NOW + 1).returncode, 1)

    def test_a_tick_that_never_came_or_a_clock_that_cannot_be_read_is_stale(self):
        for value in (None, True, 'x', [1]):
            self.set_status(status(last_tick=value))
            self.assertIn('stale-clock: no tick has ever run', self.twice().stdout, value)
            self.setUp()
        self.set_status(status(last_tick=NOW + 3600))
        self.assertIn('min in the future', self.twice().stdout)

    def test_a_stopped_task_is_an_agents_for_six_watched_hours_and_clears_with_a_done(self):
        data = status()
        data['tasks']['merges']['stopped'] = 'delegate refused: usage error'
        self.set_status(data)
        done = self.run_watch()
        self.assertIn('stopped:merges: task merges is stopped: delegate refused: usage error', done.stdout)
        for look in range(1, 36):  # 5 h 50 min
            self.run_watch(NOW + 600 * look)
        self.run_watch(NOW + 21000 + 86400)  # a day asleep is no time for an agent
        self.assertEqual(self.todo_calls(), [])
        self.run_watch(NOW + 21000 + 86400 + 600)
        self.assertEqual(self.todo_calls()[0][:5], ['add', 'delegate-cron-stopped-merges', '--needs', 'in person', '--what'])
        self.set_status(status())
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(self.todo_calls()[-1], ['done', 'delegate-cron-stopped-merges'])

    def test_failed_outcomes_are_logged_but_not_a_todo(self):
        for outcome in ('failed', 'no-result', 'stuck', 'lost', 'expired', 'fetch-failed'):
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
            self.set_status(status(tasks={'merges': waiting(fails=fails)}))
            done = self.run_watch()
            self.assertEqual('failing:merges' in done.stdout, flagged, (fails, done.stdout))

    def test_an_elastic_filler_whose_runs_keep_failing_is_named_from_the_third_bad_run(self):
        # elastic runs record their outcome only in status `elastic.bad` (no task entry): failed or empty runs must not pass quietly
        for bad, flagged in ((0, False), (2, False), (3, True), (7, True), ('3', False), (True, False)):
            self.set_status(status(elastic={'bad': bad}))
            done = self.run_watch()
            self.assertEqual('elastic-failing:' in done.stdout, flagged, (bad, done.stdout))
            self.assertEqual(done.returncode, 1 if flagged else 0, bad)
        self.assertEqual(self.todo_calls(), [])
        self.assertEqual(sum('elastic-failing' in line for line in self.alerts()), 2)  # appearing and clearing: one line each

    def test_an_elastic_filler_whose_pick_or_start_keeps_failing_is_named_too(self):
        # a signed-out or broken delegate makes `pick` or `run` fail before any run exists: `elastic.fails`, not `bad`
        for fails, flagged in ((0, False), (2, False), (3, True), (8, True), ('3', False), (True, False)):
            self.set_status(status(elastic={'fails': fails}))
            done = self.run_watch()
            self.assertEqual('elastic-failing:' in done.stdout, flagged, (fails, done.stdout))
        self.set_status(status(elastic={'fails': 5}, paused_elastic=True))
        self.assertNotIn('elastic-failing', self.run_watch().stdout)

    def test_an_elastic_streak_is_not_shown_while_the_filler_is_off_paused_or_gone_from_the_catalog(self):
        for how in (dict(elastic={'bad': 5, 'off': True}), dict(elastic={'bad': 5}, paused_elastic=True),
                    dict(elastic={'bad': 5}, paused=True), dict(elastic={'bad': 5}, elastic_enabled=False)):
            self.set_status(status(**how))
            self.assertNotIn('elastic-failing', self.run_watch().stdout, how)
        self.set_status(status(elastic={'bad': 5}, elastic_enabled=True))
        self.assertIn('elastic-failing', self.run_watch().stdout)

    def test_fails_of_a_wrong_type_are_ignored(self):
        for fails in ('3', True, -1, None, 3.5, [3]):
            self.set_status(status(tasks={'merges': waiting(fails=fails)}))
            self.assertNotIn('failing:', self.run_watch().stdout, fails)

    # --- the waiting-time memory: awake time the watcher saw, never the status field, never a sleep ---

    def test_a_task_waiting_for_a_day_of_watched_time_is_starved(self):
        self.set_status(status(tasks={'merges': waiting()}))
        self.prime(pending={'merges': {'awake': DAY - 601, 'seen': NOW - 600}})  # 24 h minus one second after this look
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(self.saved()['pending']['merges'], {'awake': DAY - 1, 'seen': NOW})
        self.prime(pending={'merges': {'awake': DAY - 600, 'seen': NOW - 600}})
        done = self.run_watch()
        self.assertIn('starved:merges: task merges has been due for 24 h of watched time and has not started', done.stdout)
        self.assertEqual(self.todo_calls(), [])  # a log line, not a step for the owner

    def test_a_queue_that_keeps_starting_items_is_progress_not_starvation(self):
        def at(now, started):
            view = waiting(pending=False, queued=['a'], last={'outcome': 'started', 'at': started})
            self.set_status(status(tasks={'merges': view}))
            return self.run_watch(now)

        self.prime(pending={'merges': {'awake': DAY - 600, 'seen': NOW - 600, 'at': NOW - 3000}})
        self.assertEqual(at(NOW, NOW - 3000).returncode, 1)  # no new start since the last look: starved
        self.prime(pending={'merges': {'awake': DAY - 600, 'seen': NOW - 600, 'at': NOW - 3000}})
        self.assertEqual(at(NOW, NOW - 100).returncode, 0)  # a new item started: the clock restarts
        self.assertEqual(self.saved()['pending']['merges'], {'awake': 0, 'seen': NOW, 'at': NOW - 100})

    def test_a_start_the_scheduler_recorded_between_looks_is_progress(self):
        """`last_started_at` outlives the harvest that turns last=started into the run's result, so a start and its finish
        between two looks still restart the clock."""
        self.prime(pending={'merges': {'awake': DAY - 600, 'seen': NOW - 600, 'at': NOW - 3000}})
        view = waiting(pending=False, queued=['a'], last={'outcome': 'ok', 'at': NOW - 50}, last_started_at=NOW - 400)
        self.set_status(status(tasks={'merges': view}))
        self.assertEqual(self.run_watch(NOW).returncode, 0)
        self.assertEqual(self.saved()['pending']['merges'], {'awake': 0, 'seen': NOW, 'at': NOW - 400})
        self.set_status(status(tasks={'merges': dict(view, last_started_at=NOW - 400)}))  # the same start again: no progress
        self.prime(pending={'merges': {'awake': DAY - 600, 'seen': NOW - 600, 'at': NOW - 400}})
        self.assertEqual(self.run_watch(NOW).returncode, 1)

    def test_a_long_task_id_gets_a_todo_id_todo_here_accepts(self):
        """A 40-character task id (the longest allowed) must not make an id over todo-here's 48 characters."""
        a = 'a' * 40
        b = 'a' * 39 + 'b'
        self.set_status(status(tasks={a: dict(waiting(pending=False), stopped='by the owner'),
                                      b: dict(waiting(pending=False), stopped='by the owner')}))
        self.run_watch()
        self.after_the_agents()
        added = [c[1] for c in self.todo_calls() if c[0] == 'add']
        self.assertEqual(len(added), 2)
        for todo_id in added:
            self.assertLessEqual(len(todo_id), 48)
            self.assertRegex(todo_id, r'^[a-z0-9][a-z0-9-]{0,47}\Z')
        self.assertEqual(len(set(added)), 2)  # two long ids that start alike stay apart
        self.set_status(status())
        self.run_watch(NOW + 1200)
        self.assertEqual(sorted(c[1] for c in self.todo_calls() if c[0] == 'done'), sorted(added))  # the same ids close

    def test_a_long_task_id_works_against_the_real_todo_here(self):
        spool = self.dir / 'spool'
        spool.mkdir(mode=0o755)
        wrapper = self.dir / 'real-todo'
        wrapper.write_text('#!/bin/sh\nTODO_HERE_DIR=%s exec %s -I %s "$@"\n'
                           % (spool, sys.executable, ROOT / 'roles/claude/files/todo-here.py'))
        wrapper.chmod(0o755)
        self.todo = wrapper
        long_id = 'x' * 40
        self.set_status(status(tasks={long_id: dict(waiting(pending=False), stopped='by the owner')}))
        self.run_watch()
        self.after_the_agents()
        self.assertEqual(self.saved()['todos'], {'stopped:' + long_id: 0})  # the real add took it
        listing = subprocess.run([str(wrapper), 'list'], capture_output=True, text=True, timeout=30).stdout
        self.assertIn('delegate-cron-stopped-', listing)
        self.set_status(status())
        self.run_watch(NOW + 1200)
        self.assertEqual(self.saved()['todos'], {})  # and the real done closed it
        self.assertNotIn('delegate-cron-stopped-', subprocess.run([str(wrapper), 'list'], capture_output=True, text=True,
                                                                  timeout=30).stdout)

    def test_removals_run_before_adds_so_a_full_account_can_recover(self):
        """With the account full, every add is refused; the removals that would make room must not wait behind them."""
        log = self.dir / 'all-calls'
        self.todo.write_text('#!%s\nimport json, sys\nopen(%r, "a").write(json.dumps(sys.argv[1:]) + "\\n")\n'
                             'sys.exit(1 if sys.argv[1] == "add" else 0)\n' % (sys.executable, str(log)))
        old = {'stopped:old%d' % i: 0 for i in range(5)}
        self.prime(findings={k: 'x' for k in old}, todos=old,
                   stood={'stopped:new%d' % i: {'awake': 6 * 3600, 'seen': NOW - 600} for i in range(12)})
        self.set_status(status(tasks={'new%d' % i: dict(waiting(pending=False), stopped='by the owner') for i in range(12)}))
        self.run_watch()
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([c[0] for c in calls[:5]], ['done'] * 5)  # all five removals first
        self.assertEqual(len(calls), 12)  # the 12-call budget is spent: 5 removals and 7 refused adds
        self.assertEqual(list(self.saved()['todos'].values()), [-1] * 7)

    def test_close_todos_closes_what_is_open_and_forgets_it(self):
        self.prime(findings={'untrusted': 'x'}, todos={'untrusted': 0, 'stopped:merges': 0})
        done = self.run_watch(NOW, '--close-todos')
        self.assertEqual((done.returncode, done.stdout), (0, ''))
        self.assertEqual(sorted(c[1] for c in self.todo_calls() if c[0] == 'done'),
                         ['delegate-cron-stopped-merges', 'delegate-cron-untrusted'])
        self.assertEqual(self.saved()['todos'], {})
        self.assertEqual(sum('CLOSE' in line for line in self.alerts()), 2)

    def test_close_todos_keeps_a_todo_todo_here_refuses_to_close(self):
        self.prime(findings={'untrusted': 'x'}, todos={'untrusted': 0})
        self.refuse.write_text('')
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 1)
        self.assertEqual(self.saved()['todos'], {'untrusted': 1})

    def test_close_todos_with_no_state_folder_only_leaves_its_guard(self):
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 0)
        self.assertEqual(self.todo_calls(), [])
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ['closed', 'lock'])  # the guard for a run in flight

    def test_a_shortened_todo_id_never_equals_an_unshortened_one(self):
        """The first finding shortens to a 48-character id; one that looks like that id (a real task id ending in a dash and
        8 hex digits) is under 48 characters unshortened, so the two never share a todo."""
        import importlib.util
        spec = importlib.util.spec_from_file_location('dcw', SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        todo_id = module.todo_id
        long_id = 'stopped:' + 'a' * 40
        look_alike = 'stopped:aaaaaaaaaaaaaaaaa-1b55bd2e'  # a valid task id
        ids = [todo_id(f) for f in (long_id, look_alike, 'stopped:' + 'a' * 39 + 'b', 'untrusted')]
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual([len(i) for i in ids[:1] + ids[2:3]], [48, 48])
        for f in ('stopped:' + 'a' * 25, 'failing:' + 'b' * 10):  # the 47-character edge and well under it
            self.assertLessEqual(len(todo_id(f)), 47)

    def test_the_macos_stderr_log_keeps_its_file_when_it_is_cut(self):
        log = self.dir / 'stderr.log'
        log.write_text(''.join('traceback line %06d\n' % i for i in range(20000)))
        inode = log.stat().st_ino
        with unittest.mock.patch.dict(os.environ, {'DCW_STDERR_LOG': str(log)}):
            self.run_watch()
        self.assertEqual(log.stat().st_ino, inode)  # a process holding the file open still writes to this one

    def test_a_stderr_log_that_cannot_be_cut_does_not_stop_the_run(self):
        log = self.dir / 'stderr.log'
        log.write_text('x' * 300000)
        log.chmod(0o400)
        with unittest.mock.patch.dict(os.environ, {'DCW_STDERR_LOG': str(log)}):
            self.assertEqual(self.run_watch().returncode, 0)

    def test_close_todos_refuses_a_state_folder_that_is_a_symlink(self):
        real = self.dir / 'elsewhere'
        real.mkdir()
        (real / 'state.json').write_text(json.dumps({'findings': {'untrusted': 'x'}, 'todos': {'untrusted': 0}}))
        self.state.symlink_to(real)
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 3)
        self.assertEqual(self.todo_calls(), [])

    def test_a_huge_integer_start_time_falls_back_instead_of_crashing(self):
        self.prime(pending={'merges': {'awake': 100, 'seen': NOW - 600, 'at': NOW - 3000}})
        view = waiting(pending=False, queued=['a'], last={'outcome': 'ok', 'at': NOW - 50}, last_started_at=10 ** 400)
        self.set_status(status(tasks={'merges': view}))
        self.assertNotEqual(self.run_watch(NOW).returncode, 3)  # the old code crashed here

    def hold_lock(self):
        import fcntl
        self.state.mkdir(exist_ok=True)
        fd = os.open(str(self.state / 'lock'), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_a_run_finding_the_lock_taken_does_nothing_and_says_so(self):
        fd = self.hold_lock()
        self.addCleanup(os.close, fd)
        done = self.run_watch()
        self.assertEqual((done.returncode, done.stdout, self.todo_calls()), (0, '', []))
        self.assertIn('another run is in progress', done.stderr)
        self.assertEqual(self.run_watch(NOW, '--quiet').stderr, '')

    def test_close_todos_waits_for_a_run_going_and_then_closes(self):
        import threading
        self.prime(findings={'untrusted': 'x'}, todos={'untrusted': 0})
        fd = self.hold_lock()
        threading.Timer(1.5, lambda: os.close(fd)).start()
        done = self.run_watch(NOW, '--close-todos')
        self.assertEqual(done.returncode, 0)
        self.assertEqual([c[0] for c in self.todo_calls()], ['done'])
        self.assertEqual(self.saved()['todos'], {})

    def test_a_run_that_waited_behind_close_todos_adds_nothing_after_it(self):
        self.set_status(status(tasks={'m': dict(waiting(pending=False), stopped='x')}))
        self.prime(findings={'untrusted': 'x'}, todos={'untrusted': 0})
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 0)
        self.assertTrue((self.state / 'closed').exists())
        calls = len(self.todo_calls())
        self.assertEqual(self.run_watch(NOW).returncode, 0)  # the look is skipped, quietly
        self.assertEqual(len(self.todo_calls()), calls)
        import time
        old = time.time() - 1000
        os.utime(self.state / 'closed', (old, old))  # long ago: the chunk was turned on again, runs look again
        self.assertEqual(self.run_watch(NOW).returncode, 1)

    def test_a_lock_error_that_is_not_contention_is_a_crash(self):
        import errno
        import importlib.util
        import fcntl
        spec = importlib.util.spec_from_file_location('dcw', SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.state.mkdir(exist_ok=True)

        def broken(fd, op):
            raise OSError(errno.ENOLCK, 'no locks available')
        with unittest.mock.patch.object(fcntl, 'flock', broken):
            with self.assertRaises(OSError):
                module.take_lock(str(self.state), 1)

    def test_close_todos_logs_a_given_up_step_as_given_up_not_closed(self):
        self.prime(findings={'untrusted': 'x'}, todos={'untrusted': 4})
        self.refuse.write_text('')
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 0)
        self.assertEqual([('GIVE-UP' in line, 'CLOSE' in line) for line in self.alerts()], [(True, False)])

    def test_close_todos_lets_a_todo_go_after_five_failed_tries(self):
        self.prime(findings={'untrusted': 'x'}, todos={'untrusted': 3})
        self.refuse.write_text('')
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 1)
        self.assertEqual(self.saved()['todos'], {'untrusted': 4})
        self.assertEqual(self.run_watch(NOW, '--close-todos').returncode, 0)  # the fifth try: no watcher is kept for it
        self.assertEqual(self.saved()['todos'], {})

    def test_a_signal_during_a_todo_call_still_records_the_todo_it_opened(self):
        import signal
        import time
        slow = self.dir / 'slow-todo'
        slow.write_text('#!%s\nimport json, sys, time\nopen(%r, "a").write(json.dumps(sys.argv[1:]) + "\\n")\ntime.sleep(1.5)\n'
                        % (sys.executable, str(self.calls)))
        slow.chmod(0o755)
        self.todo = slow
        self.set_status(status(tasks={'a': dict(waiting(pending=False), stopped='x'), 'b': dict(waiting(pending=False), stopped='x')}))
        self.prime(stood={'stopped:' + task: {'awake': 6 * 3600, 'seen': NOW} for task in 'ab'})
        env = dict(os.environ, DCW_CRON=str(self.cron), DCW_TODO=str(slow), DCW_STATE=str(self.state), DCW_NOW=str(NOW))
        proc = subprocess.Popen([sys.executable, '-I', str(SCRIPT)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        for _ in range(100):  # the first add is under way
            if self.calls.exists():
                break
            time.sleep(0.05)
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=30)
        saved = self.saved()
        self.assertEqual(len(saved['todos']), 1)  # the add that was going is recorded; the second one never started
        self.assertEqual(len(self.todo_calls()), 1)

    def test_each_todo_that_was_added_is_on_record_before_the_next_call(self):
        # a run killed outright between two calls: the todo already added must be known, or nobody ever closes it
        import importlib.util
        spec = importlib.util.spec_from_file_location('dcw', SCRIPT)
        dcw = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dcw)
        found = {'untrusted': 'catalog is not trusted: x', 'stopped:merges': 'task merges is stopped: y'}
        recorded, at_call = {}, []

        def todo(*args):
            at_call.append(dict(recorded))
            return 0

        def persist(todos):
            recorded.clear()
            recorded.update(todos)
        with unittest.mock.patch.object(dcw, 'todo', todo):
            self.assertEqual(dcw.sync_todos(found, {}, {k: {'awake': 6 * 3600, 'seen': 0} for k in found}, persist), {k: 0 for k in found})
        self.assertEqual([len(r) for r in at_call], [1, 2])
        self.assertEqual(recorded, {k: 0 for k in found})

    def test_the_macos_stderr_log_is_cut_when_it_passes_the_limit(self):
        log = self.dir / 'stderr.log'
        log.write_text(''.join('traceback line %06d\n' % i for i in range(20000)))  # about 440 kB
        with unittest.mock.patch.dict(os.environ, {'DCW_STDERR_LOG': str(log)}):
            self.assertEqual(self.run_watch().returncode, 0)
        size = log.stat().st_size
        self.assertLess(size, 150000)
        self.assertGreater(size, 50000)
        self.assertTrue(log.read_text().endswith('traceback line 019999\n'))  # the newest lines stay
        self.assertTrue(log.read_text().startswith('traceback line '))  # and the cut is on a line

    def test_an_old_state_file_still_gets_the_unavailable_todo(self):
        self.prime(findings={'unavailable': 'x', 'untrusted': 'y'})
        self.set_status(None, code=1)
        self.run_watch()
        self.after_the_agents()
        self.assertEqual(self.saved()['todos'], {'untrusted': 0, 'unavailable': 0})
        self.assertEqual([c[1] for c in self.todo_calls()], ['delegate-cron-unavailable'])  # added now; untrusted had its todo

    def test_a_status_field_that_moves_forward_with_each_fire_hides_nothing(self):
        self.set_status(status(tasks={'merges': waiting(pending_since=NOW)}))  # a newer fire replaced the pending one just now
        self.prime(pending={'merges': {'awake': DAY - 600, 'seen': NOW - 600}})
        self.assertIn('starved:merges', self.run_watch().stdout)

    def test_a_status_field_that_is_old_does_not_start_the_alarm_early(self):
        self.set_status(status(tasks={'merges': waiting(pending_since=NOW - 30 * 3600)}))  # a machine that slept through it
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(self.saved()['pending']['merges'], {'awake': 0, 'seen': NOW})

    def test_time_the_machine_slept_does_not_count(self):
        self.set_status(status(tasks={'merges': waiting()}))
        self.prime(pending={'merges': {'awake': 23 * 3600, 'seen': NOW - 30 * 3600}})  # last looked at 30 hours ago
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(self.saved()['pending']['merges'], {'awake': 23 * 3600, 'seen': NOW})
        done = self.run_watch(NOW + 600)  # looks ten minutes apart count again
        self.assertEqual(self.saved()['pending']['merges']['awake'], 23 * 3600 + 600)
        self.assertEqual(done.returncode, 0)

    def test_the_gap_edge_is_25_minutes(self):
        self.set_status(status(tasks={'merges': waiting()}))
        self.prime(pending={'merges': {'awake': 0, 'seen': NOW - 25 * 60}})
        self.run_watch()
        self.assertEqual(self.saved()['pending']['merges']['awake'], 25 * 60)
        self.prime(pending={'merges': {'awake': 0, 'seen': NOW - 25 * 60 - 1}})
        self.run_watch()
        self.assertEqual(self.saved()['pending']['merges']['awake'], 0)

    def test_fetched_work_waiting_in_the_queue_counts_like_a_pending_fire(self):
        self.set_status(status(tasks={'merges': waiting(pending=False, queued=['a'])}))
        self.prime(pending={'merges': {'awake': DAY, 'seen': NOW - 600}})
        self.assertIn('starved:merges', self.run_watch().stdout)

    def test_a_start_resets_the_clock(self):
        self.prime(pending={'merges': {'awake': DAY - 600, 'seen': NOW - 600}})
        self.set_status(status())  # pending false, nothing queued
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(self.saved()['pending'], {})

    def test_a_first_look_at_a_stale_tick_does_not_clear_a_starved_finding(self):
        self.set_status(status(tasks={'merges': waiting()}))
        self.prime(pending={'merges': {'awake': DAY, 'seen': NOW - 600}})
        self.assertIn('starved:merges', self.run_watch().stdout)
        self.set_status(status(last_tick=NOW + 600 - 601, tasks={'merges': waiting()}))
        done = self.run_watch(NOW + 600)  # the tick is 601 s old: only a first look at a stale clock
        self.assertIn('starved:merges', done.stdout)
        self.assertNotIn('stale-clock', done.stdout)
        self.assertEqual([line for line in self.alerts() if 'CLEAR' in line], [])

    def test_sixty_hostile_task_ids_do_not_crowd_out_a_real_task(self):
        data = status()
        data['tasks'] = {'!!%02d' % n: {'stopped': 'x'} for n in range(60)}
        data['tasks']['merges'] = {'stopped': 'real'}
        self.set_status(data)
        self.assertEqual(self.run_watch().stdout.strip(), 'stopped:merges: task merges is stopped: real')

    def test_a_wait_with_no_ticks_is_the_stale_clock_not_starvation(self):
        self.set_status(status(last_tick=NOW - 3600, tasks={'merges': waiting()}))
        self.prime(pending={'merges': {'awake': DAY, 'seen': NOW - 600}}, suspects={'stale-clock': 1})
        out = self.run_watch().stdout
        self.assertIn('stale-clock', out)
        self.assertNotIn('starved', out)
        self.assertEqual(self.saved()['pending']['merges']['awake'], DAY)  # and the stalled time adds nothing

    def test_an_untrusted_catalog_does_not_wipe_what_was_known(self):
        data = status()
        data['tasks']['merges']['stopped'] = 'refused'
        self.set_status(data)
        self.run_watch()
        self.after_the_agents()
        state = self.saved()
        state['pending'] = {'other': {'awake': 5000, 'seen': NOW}}
        self.prime(**state)
        self.set_status(status(trust='edited since the touch', tasks={}))  # an untrusted catalog lists no tasks
        done = self.run_watch(NOW + 600)
        self.assertIn('stopped:merges', done.stdout)
        self.assertIn('untrusted:', done.stdout)
        self.assertEqual(self.saved()['pending']['other']['awake'], 5000)
        self.assertNotIn(['done', 'delegate-cron-stopped-merges'], self.todo_calls())
        self.set_status(status())  # trusted again and the task is fine: both clear
        self.run_watch(NOW + 1200)
        self.assertIn(['done', 'delegate-cron-stopped-merges'], self.todo_calls())

    def test_paused_and_elastic_off(self):
        self.set_status(status(paused=True, paused_elastic=True, elastic={'off': True}))
        done = self.run_watch()
        self.assertIn('paused: delegate-cron is paused (elastic too)', done.stdout)
        self.assertIn('elastic-off:', done.stdout)

    # --- delegate-cron itself dead ---

    def test_dead_delegate_cron_is_said_on_the_second_look_and_keeps_earlier_findings(self):
        self.set_status(status(trust='unsigned'))
        self.run_watch()
        self.assertEqual(len(self.todo_calls()), 1)
        for how in (dict(code=1), dict(code=0, raw='not json'), dict(code=0, raw='[]'), dict(code=0, raw='{"tasks": 3}')):
            self.set_status(None, **how)
            self.setUp_state_unavailable()
            self.run_watch(NOW + 1)  # the first look: only the old finding
            done = self.run_watch(NOW + 2)
            self.assertEqual(done.returncode, 1)
            self.assertIn('unavailable:', done.stdout)
            self.assertIn('untrusted:', done.stdout)  # not forgotten, not cleared, no todo "done"
        self.after_the_agents(NOW + 2)
        self.assertEqual({c[1] for c in self.todo_calls() if c[0] == 'add'},
                         {'delegate-cron-untrusted', 'delegate-cron-unavailable'})
        self.assertEqual([line for line in self.alerts() if 'CLEAR' in line], [])
        self.set_status(status())  # it recovers: both clear
        self.assertEqual(self.run_watch().returncode, 0)
        self.assertEqual(sum('CLEAR' in line for line in self.alerts()), 2)
        self.assertEqual(self.todo_calls()[-2:], [['done', 'delegate-cron-unavailable'], ['done', 'delegate-cron-untrusted']])

    def setUp_state_unavailable(self):
        state = self.saved()
        state['findings'].pop('unavailable', None)
        state['suspects'] = {}
        state['todos'].pop('unavailable', None)
        self.prime(**state)

    def test_a_dead_delegate_cron_from_a_healthy_start_reaches_the_owner(self):
        self.set_status(status())
        self.assertEqual(self.run_watch().returncode, 0)
        self.set_status(None, code=1)
        self.assertEqual(self.run_watch(NOW + 600).returncode, 0)  # one look is not enough
        done = self.run_watch(NOW + 1200)
        self.assertEqual(done.returncode, 1)
        self.assertIn('unavailable: delegate-cron status exited 1', done.stdout)
        self.assertEqual(self.todo_calls(), [])
        self.after_the_agents(NOW + 1200)
        self.assertEqual(self.todo_calls()[0][:5], ['add', 'delegate-cron-unavailable', '--needs', 'in person', '--what'])

    def test_missing_delegate_cron(self):
        self.run_watch(cron=self.dir / 'nothing-here')
        done = self.run_watch(NOW + 1, cron=self.dir / 'nothing-here')
        self.assertEqual(done.returncode, 1)
        self.assertIn('unavailable: delegate-cron is not installed at', done.stdout)

    def test_status_values_that_are_not_json_are_unavailable_and_never_crash(self):
        for raw in ('{"tasks": {}, "last_tick": NaN}', '{"tasks": {}, "last_tick": -Infinity}', '[' * 200000 + ']' * 200000,
                    '\xff\xfe{', '{"tasks": {}}' + ' ' * 3000000):
            self.set_status(None, raw=raw)
            self.setUp_state_unavailable_fresh()
            self.run_watch()
            done = self.run_watch(NOW + 1)
            self.assertEqual(done.returncode, 1, raw[:30])
            self.assertIn('unavailable:', done.stdout)
            self.assertEqual(done.stderr, '')

    def setUp_state_unavailable_fresh(self):
        if self.state.exists():
            for name in ('state.json', 'alerts.log'):
                path = self.state / name
                if path.exists():
                    path.unlink()

    # --- todo-here ---

    def test_a_todo_that_could_not_be_added_is_added_on_a_later_run(self):
        self.refuse.write_text('x')
        self.set_status(status(trust='unsigned'))
        self.assertEqual(self.run_watch().returncode, 1)
        self.assertEqual(self.todo_calls(), [])
        self.refuse.unlink()
        self.run_watch(NOW + 600)
        self.assertEqual(self.todo_calls()[0][:2], ['add', 'delegate-cron-untrusted'])
        self.run_watch(NOW + 1200)
        self.assertEqual(len(self.todo_calls()), 1)  # and once is enough
        self.assertEqual(len([line for line in self.alerts() if 'NEW' in line]), 1)

    def test_a_todo_that_could_not_be_closed_is_closed_on_a_later_run_and_given_up_after_five(self):
        self.set_status(status(trust='unsigned'))
        self.run_watch()
        self.refuse.write_text('x')
        self.set_status(status())
        self.run_watch(NOW + 600)
        self.refuse.unlink()
        self.run_watch(NOW + 1200)
        self.assertEqual(self.todo_calls()[-1], ['done', 'delegate-cron-untrusted'])
        self.set_status(status(trust='unsigned'))
        self.run_watch(NOW + 1800)
        self.refuse.write_text('x')
        self.set_status(status())
        for step in range(4):  # four failed tries: still held, and counted
            self.run_watch(NOW + 2400 + 600 * step)
            self.assertEqual(self.saved()['todos'], {'untrusted': step + 1})
        self.run_watch(NOW + 2400 + 600 * 4)  # the fifth failure lets it go
        self.assertEqual(self.saved()['todos'], {})

    def test_missing_todo_here_does_not_break_the_watch(self):
        self.todo.unlink()
        self.set_status(status(trust='unsigned'))
        done = self.run_watch()
        self.assertEqual(done.returncode, 1)
        self.assertTrue(self.alerts())
        self.assertEqual(self.saved()['todos'], {'untrusted': -1})

    # --- hostile text, hostile state, folder and log ---

    def test_values_from_status_are_one_clean_line(self):
        data = status()
        data['tasks']['merges']['stopped'] = 'bad\nstopped: forged\x1b[31m ' + 'x' * 400
        self.set_status(data)
        out = self.run_watch().stdout
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertNotIn('\x1b', out)
        self.assertLess(len(out), 220)

    def test_hostile_task_ids_are_skipped_and_the_task_count_is_capped(self):
        data = status()
        data['tasks']['../x\nfailed:forged'] = {'stopped': 'x', 'last': {'outcome': 'failed'}}
        self.set_status(data)
        self.assertEqual(self.run_watch().returncode, 0)
        data['tasks'] = {'t%03d' % n: {'stopped': 'x'} for n in range(200)}
        self.set_status(data)
        self.assertEqual(len(self.run_watch().stdout.strip().splitlines()), 60)

    def test_a_state_file_with_wrong_values_is_rebuilt(self):
        self.set_status(status(trust='unsigned'))
        self.run_watch()
        for body in ('{"findings": [1], "pending": 5', '{"findings": [1], "pending": 5, "todos": "x", "suspects": 3}',
                     '{"findings": {"a\\nCLEAR forged": "x"}, "pending": {"a": Infinity, "b": {"awake": true, "seen": 1}}}',
                     '[' * 200000, '{"findings": {"untrusted": 5}, "todos": {"untrusted": -1}}'):
            (self.state / 'state.json').write_text(body)
            done = self.run_watch()
            self.assertEqual(done.returncode, 1, body[:30])
            self.assertEqual(done.stderr, '')
            self.assertEqual(self.saved()['findings'], {'untrusted': 'catalog is not trusted: unsigned'})
        self.assertFalse([line for line in self.alerts() if 'forged' in line])

    def test_the_state_folder_and_files_are_private(self):
        self.state.mkdir(mode=0o755)
        self.state.chmod(0o755)
        self.set_status(status(trust='unsigned'))
        self.run_watch()
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        for name in ('state.json', 'alerts.log'):
            self.assertEqual((self.state / name).stat().st_mode & 0o777, 0o600, name)

    def test_a_state_folder_that_is_a_symlink_is_refused_with_a_crash_code_not_findings(self):
        real = self.dir / 'real'
        real.mkdir()
        self.state.symlink_to(real)
        self.set_status(status(trust='unsigned'))
        done = self.run_watch()
        self.assertEqual(done.returncode, 3)
        self.assertIn('is not a folder of this user', done.stderr)
        self.assertEqual(list(real.iterdir()), [])

    def test_an_alerts_log_that_is_a_symlink_is_not_followed(self):
        target = self.dir / 'precious'
        target.write_text('keep\n')
        self.state.mkdir()
        (self.state / 'alerts.log').symlink_to(target)
        self.set_status(status(trust='unsigned'))
        done = self.run_watch()
        self.assertEqual(done.returncode, 1)  # the finding is still said, on stdout
        self.assertEqual(target.read_text(), 'keep\n')
        self.assertIn('cannot write', done.stderr)

    def test_a_log_with_bytes_that_are_not_text_does_not_stop_the_watch(self):
        self.state.mkdir()
        (self.state / 'alerts.log').write_bytes(b'\xff\xfe broken\n')
        self.set_status(status(trust='unsigned'))
        self.assertEqual(self.run_watch().returncode, 1)
        self.assertTrue((self.state / 'alerts.log').read_bytes().endswith(b'untrusted: catalog is not trusted: unsigned\n'))

    def test_a_crash_is_exit_3_not_findings(self):
        self.state.mkdir()
        (self.state / 'state.json').mkdir()  # cannot be replaced by a file: the save fails
        self.set_status(status(trust='unsigned'))
        done = self.run_watch()
        self.assertEqual(done.returncode, 3)
        self.assertIn('Traceback', done.stderr)
        self.assertEqual([p.name for p in self.state.iterdir() if p.name.startswith('.state.')], [])  # no temp file is left

    def test_bad_usage_exits_2(self):
        self.assertEqual(self.run_watch(NOW, '--nope').returncode, 2)

    def test_alerts_log_is_trimmed(self):
        self.state.mkdir()
        (self.state / 'alerts.log').write_text('2026-01-01 00:00:00 old line\n' * 20000)
        self.set_status(status(trust='unsigned'))
        self.run_watch()
        self.assertLess((self.state / 'alerts.log').stat().st_size, 150000)
        self.assertTrue(self.alerts()[-1].endswith('untrusted: catalog is not trusted: unsigned'))
        self.assertTrue(self.alerts()[0].startswith('2026-01-01'))  # cut at a line boundary


class Units(unittest.TestCase):
    """The watcher's unit files, read as text (the tasks render them with Ansible)."""
    TEMPLATES = ROOT / 'roles/claude/templates'

    def text(self, name):
        return (self.TEMPLATES / name).read_text()

    def test_the_service_runs_the_script_isolated_and_counts_only_0_and_1_as_success(self):
        unit = self.text('delegate-cron-watch.service.j2')
        self.assertIn('ExecStart=/usr/bin/env python3 -I %h/.local/bin/delegate-cron-watch --quiet\n', unit)
        self.assertIn('SuccessExitStatus=1\n', unit)
        self.assertIn('Type=oneshot\n', unit)
        self.assertRegex(unit, r'TimeoutStartSec=(\d+)\n')
        self.assertGreaterEqual(int(unit.split('TimeoutStartSec=')[1].split()[0]), 450)  # status 60 s + todo calls 150 s + slack

    def test_the_timer_is_not_persistent_because_monotonic_timers_ignore_it(self):
        timer = self.text('delegate-cron-watch.timer.j2')
        self.assertNotIn('Persistent', timer)
        self.assertIn('OnUnitActiveSec=10min\n', timer)

    def test_a_stop_waits_for_the_todo_call_and_signals_only_the_watcher(self):
        service = self.text('delegate-cron-watch.service.j2')
        self.assertIn('KillMode=mixed', service)
        self.assertRegex(service, r'TimeoutStopSec=1\d\d\b')
        self.assertRegex(self.text('delegate-cron-watch.plist.j2'), r'<key>ExitTimeOut</key>\s*<integer>1\d\d</integer>')

    def test_the_plist_runs_python_isolated_and_keeps_stderr(self):
        plist = self.text('delegate-cron-watch.plist.j2')
        self.assertRegex(plist, r'<string>/usr/bin/env</string>\s*<string>python3</string>\s*<string>-I</string>\s*'
                                r"<string>\{\{ ansible_facts\['user_dir'\] \| e \}\}/.local/bin/delegate-cron-watch</string>")
        self.assertIn('StandardErrorPath', plist)
        self.assertIn('<integer>600</integer>', plist)

    def test_the_tasks_warn_about_both_timers(self):
        tasks = (ROOT / 'roles/claude/tasks/delegate_cron.yml').read_text()
        self.assertIn('systemctl --user enable --now delegate-cron.timer delegate-cron-watch.timer', tasks)
        self.assertIn('register: _cron_watch_timer', tasks)

    def test_turning_it_off_closes_the_owner_todos_before_the_watcher_is_removed(self):
        tasks = (ROOT / 'roles/claude/tasks/delegate_cron.yml').read_text()
        close = tasks.index("- name: Close the delegate-cron watcher's owner todos when it is off")
        remove = tasks.index('- name: Remove delegate-cron when it is off')
        self.assertLess(close, remove)
        step = tasks[close:remove]
        self.assertIn('--close-todos', step)
        self.assertIn('- -I', step)  # isolated, like the unit and the plist
        self.assertIn('when: not _cron_on and not ansible_check_mode', step)  # a dry run closes nothing
        self.assertIn('failed_when: false', step)  # no watcher or no todo-here: nothing to close, not an error
        self.assertIn('removes:', step)  # no watcher installed: nothing to close
        # a close todo-here refused keeps the watcher (and its record) for the next apply; the other files still go
        self.assertIn('_cron_watch_close is skipped or (_cron_watch_close.rc | default(1)) == 0', tasks[remove:])
        self.assertNotIn('delegate-cron-watch"\n    - "{{ _cron_libexec', tasks[remove:])
        # a watcher run already going is stopped before the cleanup
        self.assertLess(tasks.index('delegate-cron-watch.service\n        scope: user\n        state: stopped'), close)


if __name__ == '__main__':
    unittest.main()
