#!/usr/bin/env python3
"""scripts/accept-post-sign.py: the post-sign check, against a made-up home with stub delegate-cron, agent-swarm, todo-here,
systemctl and launchctl. A signed and installed machine passes; each broken thing makes its own check fail; nothing is started,
signed or cleared (the stubs log every call)."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parent.parent
try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False
_spec = importlib.util.spec_from_file_location('accept_post_sign', ROOT / 'scripts/accept-post-sign.py')
aps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(aps)

CATALOG = 'generation: 3\ntasks:\n  - id: alpha\n  - id: beta\n'
SWARM = 'agents: []\n'
DIGEST = hashlib.sha256(b'the swarm digest').hexdigest()
PROBE_LINES = 'PASS  delegate run knows DELEGATE_SCHEDULED\nPASS  delegate pick knows DELEGATE_SCHEDULED\n'
# the stubs answer from files in $STUB: <command>.<first argument>.out / .code, else <command>.out / .code
STUB = '#!/bin/sh\necho "$(basename "$0") $*" >> "$STUB/calls"\nf="$STUB/$(basename "$0").$1"\n' \
       '[ -f "$f.out" ] || [ -f "$f.code" ] || f="$STUB/$(basename "$0")"\n' \
       '[ -f "$f.out" ] && cat "$f.out"\n[ -f "$f.code" ] && exit "$(cat "$f.code")"\nexit 0\n'
BURNER_ABSENT = '#!/bin/sh\necho "launchctl $*" >> "$STUB/calls"\ncase "$*" in *lapse-burner*) exit 113;; esac\nexit 0\n'


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def squash(text):
    """The report with every run of blanks one space, so a message is matched whatever the column padding."""
    return '\n'.join(' '.join(line.split()) for line in text.splitlines())


def plan(result, standing=0, started=0):
    return json.dumps(dict(plan=True, result=result, spec=standing, started=started,
                           agents=[dict(name='a', state='running')] * standing))


class Case(unittest.TestCase):
    platform = 'linux'

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='accept-post-sign-test.')).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / 'home'
        self.stub = self.tmp / 'stub'
        self.bin = self.tmp / 'bin'
        for d in (self.stub, self.bin):
            d.mkdir(parents=True)
        for name in ('delegate-cron', 'agent-swarm', 'todo-here', 'systemctl', 'launchctl'):
            (self.bin / name).write_text(STUB)
            (self.bin / name).chmod(0o755)
        self.cat = self.home / '.config/laptop-setup/delegate-cron'
        self.stage = self.home / '.local/state/fleet-staging/delegate-cron'
        self.swarm = self.home / '.config/laptop-setup/swarm'
        self.stage_swarm = self.home / '.local/state/fleet-staging/swarm'
        for base in (self.cat, self.stage):
            (base / 'prompts').mkdir(parents=True)
            (base / 'catalog.yml').write_text(CATALOG)
            (base / 'prompts/p.txt').write_text('prompt\n')
        (self.cat / 'catalog.yml.sig').write_text('sig')
        os.utime(self.cat / 'catalog.yml.sig', (time.time() - 1200, time.time() - 1200))
        (self.cat / 'state').mkdir()  # installed-only files must not matter
        (self.cat / 'state/lock').write_text('')
        for base in (self.swarm, self.stage_swarm):
            base.mkdir(parents=True)
            (base / 'swarm.yml').write_text(SWARM)
        (self.swarm / 'swarm.sig').write_text('sig')
        repo = self.tmp / 'repo'
        (repo / 'scripts').mkdir(parents=True)
        (repo / 'scripts/stage-delegate-cron.py').write_text('raise SystemExit(0)\n')
        self.put('delegate-cron.verify', 'ok signed catalog sha256 %s\n' % sha(CATALOG))
        self.status()
        self.put('delegate-cron.check', 'PASS  confine present\nPASS  delegate flags\n' + PROBE_LINES)
        self.plan_for(CATALOG)
        self.put('agent-swarm.verify', 'ok signature digest=%s\n' % DIGEST)
        self.put('agent-swarm.status', json.dumps({'verified': True, 'errors': [], 'serial': 4, 'applied': DIGEST}))
        self.put('agent-swarm.ensure', plan('disabled', 0, 0))
        self.put('systemctl', 'active\n')
        self.todos([{'id': 'login-konflux'}])
        patches = [mock.patch.object(aps, 'HOME', self.home), mock.patch.object(aps, 'REPO', repo),
                   mock.patch.object(aps, 'TICK_WAIT', 0), mock.patch.object(aps.time, 'sleep', lambda s: None),
                   mock.patch.object(aps.sys, 'platform', self.platform), mock.patch.object(aps.os, 'getuid', lambda: 1000),
                   mock.patch.dict(os.environ, {'PATH': '%s:/usr/bin:/bin' % self.bin, 'STUB': str(self.stub)})]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        aps.RESULTS.clear()

    def plan_for(self, catalog):
        """The plan of a scheduler that read this catalog: it names the catalog's first 12 digits."""
        self.put('delegate-cron.plan', 'catalog sha256 %s, max_runs 2\n  alpha   next Mon 05:00\n  beta    next Wed 05:00\n' % sha(catalog)[:12])

    def put(self, name, out, code=None):
        (self.stub / (name + '.out')).write_text(out)
        if code is not None:
            (self.stub / (name + '.code')).write_text(str(code))

    def status(self, **over):
        data = {'trust': 'ok', 'paused': False, 'tasks': {'alpha': {}, 'beta': {}}, 'last_tick': int(time.time()) - 5}
        data.update(over)
        self.put('delegate-cron.status', json.dumps(data) + '\n')

    def todos(self, items):
        self.put('todo-here.list', json.dumps({'items': items}))

    def run_check(self, *extra, catalog=sha(CATALOG), swarm=DIGEST):
        out = io.StringIO()
        argv = ['accept-post-sign', '--expect-catalog', catalog, '--expect-swarm', swarm, *extra]
        with mock.patch.object(sys, 'argv', argv), contextlib.redirect_stdout(out):
            code = aps.main()
        return code, out.getvalue()

    def failed(self, text):
        return ' | '.join(line for line in text.splitlines() if line.startswith('FAIL'))

    def calls(self):
        return (self.stub / 'calls').read_text()


class Linux(Case):
    def test_incomplete_watcher(self):
        self.put('todo-here.list', json.dumps(dict(items=[], ignored=1, notes=['bad file'])))
        self.assertIn('SKIP  watcher', self.run_check()[1])

    def test_plan_requires_handover(self):
        self.put('agent-swarm.ensure', json.dumps(dict(result='ok', spec=1, started=0, plan=True,
                 agents=[dict(name='a', state='running', why='runs an older definition than the applied one')],
                 dropped=[dict(name='old', session='former')])))
        text = self.failed(self.run_check()[1])
        for command in ('agentd stop a', 'agent-start stop former'):
            self.assertIn(command, text)


    def test_signed_machine_passes_and_changes_nothing(self):
        code, text = self.run_check()
        self.assertEqual((code, self.failed(text)), (0, ''), text)
        self.assertIn('next: close the owner', text)
        calls = self.calls()
        for word in ('delegate-cron run', 'delegate-cron tick', 'todo-here done', 'sign', 'apply'):
            self.assertNotIn(word, calls)
        self.assertIn('ensure --plan --expect-applied %s' % DIGEST, calls)

    def test_delegate_cron_check_gets_time_for_a_slow_folder_classifier(self):
        # `check` asks the folder classifier about each named checkout, up to CLASSIFY_TIMEOUT (180 s) each
        real, seen = aps.run, {}

        def spy(argv, *args, **kw):
            seen[tuple(argv)] = kw.get('timeout', args[0] if args else None)
            return real(argv, *args, **kw)
        with mock.patch.object(aps, 'run', spy):
            code, text = self.run_check()
        self.assertEqual((code, self.failed(text)), (0, ''), text)
        self.assertGreaterEqual(seen[('delegate-cron', 'check')] or 0, 900)

    def test_a_check_that_times_out_fails_with_its_reason(self):
        real = aps.run

        def timed_out(argv, *args, **kw):
            return (127, 'delegate-cron: TimeoutExpired') if tuple(argv) == ('delegate-cron', 'check') else real(argv, *args, **kw)
        with mock.patch.object(aps, 'run', timed_out):
            code, text = self.run_check()
        self.assertEqual(code, 1, text)
        self.assertIn('FAIL  check', text)
        self.assertIn('exit 127: delegate-cron: TimeoutExpired', text)

    def test_the_swarm_file_sha_is_not_the_shown_value(self):
        code, text = self.run_check(swarm=sha(SWARM))
        self.assertEqual(code, 1, text)
        self.assertIn('FAIL  swarm verify', text)
        self.assertIn('the signing digest, not the swarm.yml file hash', text)

    def test_the_same_yaml_with_changed_prompt_bytes_is_not_what_the_owner_approved(self):
        # the spec file is the one staged and shown, but the signed set (prompts included) has another digest
        self.put('agent-swarm.verify', 'ok signature digest=%s\n' % hashlib.sha256(b'the swarm with another prompt').hexdigest())
        for shown in (DIGEST, sha(SWARM)):
            code, text = self.run_check(swarm=shown)
            self.assertEqual(code, 1, text)
            self.assertIn('FAIL  swarm verify', text)

    def test_both_shown_values_are_required(self):
        for argv in ([], ['--expect-catalog', sha(CATALOG)], ['--expect-catalog', 'abc', '--expect-swarm', DIGEST]):
            with mock.patch.object(sys, 'argv', ['accept-post-sign', *argv]), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    aps.main()
            self.assertEqual(ctx.exception.code, 2)

    def test_wrong_shown_hash_fails(self):
        code, text = self.run_check(catalog='0' * 64)
        self.assertEqual(code, 1)
        self.assertIn('FAIL  catalog sha256', text)

    def test_raw_staging_may_differ_when_the_shown_hash_matches(self):
        (self.stage / 'catalog.yml').write_text('generation: 2\ntasks:\n  - id: alpha\n  - id: beta\n')
        code, text = self.run_check()
        self.assertEqual((code, self.failed(text)), (0, ''), text)
        self.assertIn('raw staging differs', text)

    def test_catalog_line_endings_are_not_a_generation_bump(self):
        (self.stage / 'catalog.yml').write_bytes(CATALOG.replace('\n', '\r\n').encode())
        self.assertIn('FAIL  catalog vs staged', self.run_check()[1])

    def test_generation_bump_stops_at_nine_digits(self):
        self.assertTrue(aps.same_but_generation(b'generation: 1', b'generation: 999999999'))
        self.assertFalse(aps.same_but_generation(b'generation: 1', b'generation: 1000000000'))
        self.assertFalse(aps.same_but_generation(b'generation: 1234567890', b'generation: 2234567890'))

    def test_plan_names_capped_agents_even_alongside_a_blocked_one(self):
        data = json.loads(plan('ok', 2))
        data.update(enabled=True, start_possible=False, agents=[
            dict(name='worker', state='running', starts_left=0), dict(name='stuck', state='dead', starts_left=0)])
        for blocked in (False, True):
            if blocked:
                data['agents'].append(dict(name='held', state='blocked', starts_left=1))
                data['spec'] += 1
            self.put('agent-swarm.ensure', json.dumps(data))
            code, text = self.run_check()
            self.assertEqual(code, 1, text)
            self.assertIn('starts_left=0: worker, stuck', self.failed(text))
            if blocked:
                self.assertIn('held is blocked', self.failed(text))

    def test_enabled_but_unable_to_start(self):
        data = json.loads(plan('ok', 1))
        data.update(enabled=True, start_possible=False)
        self.put('agent-swarm.ensure', json.dumps(data))
        code, text = self.run_check()
        self.assertEqual(code, 1, text)
        self.assertIn('start_possible', self.failed(text))

    def test_placeholder_left_fails(self):
        left = CATALOG + '# @LIVE_PROOF@\n'
        (self.cat / 'catalog.yml').write_text(left)
        _code, text = self.run_check(catalog=sha(left))
        self.assertIn('FAIL  catalog placeholders', text)

    def test_prompt_differing_from_staged_fails(self):
        (self.cat / 'prompts/p.txt').write_text('edited\n')
        code, text = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn('FAIL  catalog prompts', text)

    def test_a_pass_with_the_switch_off_names_the_step_that_starts_the_standing_agents(self):
        for state, standing, named in (('disabled', 2, True), ('disabled', 0, False), ('ok', 2, False)):
            self.put('agent-swarm.ensure', plan(state, standing))
            text = self.run_check()[1]
            self.assertIn('next: close the owner', text)
            self.assertEqual('make fleet-ensure-on' in text, named, text)

    def test_nothing_staged_fails_instead_of_passing_on_nothing(self):
        shutil.rmtree(self.stage / 'prompts')
        shutil.rmtree(self.stage_swarm)
        _code, text = self.run_check()
        self.assertIn('FAIL  catalog prompts', text)
        self.assertIn('FAIL  swarm files', text)

    def test_missing_installed_catalog_fails_and_the_rest_still_runs(self):
        (self.cat / 'catalog.yml').unlink()
        code, text = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn('FAIL  catalog ', text)
        self.assertIn('PASS  swarm verify', text)  # an independent check still ran
        self.assertIn('FAIL  plan', text)

    def test_installed_only_files_do_not_fail(self):
        (self.cat / 'log').write_text('x')
        (self.swarm / 'meta.json').write_text('{}')
        _code, text = self.run_check()
        self.assertEqual(self.failed(text), '', text)

    def test_unsigned_fails_with_the_owner_step(self):
        (self.cat / 'catalog.yml.sig').unlink()
        self.put('delegate-cron.verify', 'NOT TRUSTED: no catalog.yml.sig\n', 1)
        code, text = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn('FAIL  signature file', text)
        self.assertIn('make fleet-sign', text)

    def test_stopped_task_paused_and_stale_tick_fail(self):
        self.status(paused=True, tasks={'alpha': {'stopped': 'x'}, 'beta': {}}, last_tick=int(time.time()) - 900)
        _code, text = self.run_check()
        line = [x for x in text.splitlines() if x.startswith('FAIL  status')][0]
        for word in ('paused', 'STOPPED'):
            self.assertIn(word, line)

    def test_a_tick_from_before_the_signature_does_not_count(self):
        os.utime(self.cat / 'catalog.yml.sig', None)  # signed just now
        self.status(last_tick=int(time.time()) - 60)
        _code, text = self.run_check()
        self.assertIn('no tick since the signature', self.failed(text))

    def test_one_tick_just_after_the_signature_is_not_enough(self):
        # that tick may have begun before the new catalog was installed: it records its time even for a catalog it rejected
        os.utime(self.cat / 'catalog.yml.sig', (time.time() - 60, time.time() - 60))
        self.status(last_tick=int(time.time()) - 10)
        code, text = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn('only one tick since the signature', self.failed(text))
        self.assertIn('FAIL  check', text)  # not run: nothing has prepared the scheduler's folders yet
        self.assertNotIn('delegate-cron check', self.calls())

    def test_a_second_tick_after_the_signature_settles_it(self):
        os.utime(self.cat / 'catalog.yml.sig', (time.time() - 60, time.time() - 60))
        self.status(last_tick=int(time.time()) - 10)
        later = lambda seconds: self.status(last_tick=int(time.time()) - 1)
        with mock.patch.object(aps.time, 'sleep', later), mock.patch.object(aps, 'TICK_WAIT', 30):
            code, text = self.run_check()
        self.assertEqual((code, self.failed(text)), (0, ''), text)

    def test_task_ids_must_match_the_catalog(self):
        self.status(tasks={'alpha': {}})
        _code, text = self.run_check()
        self.assertIn('FAIL  status', text)

    def test_unreadable_catalog_or_prompt_is_a_failure_not_a_crash(self):
        real = Path.read_bytes

        def refuse(path):
            if path.name == 'catalog.yml':
                raise PermissionError(path)
            return real(path)
        with mock.patch.object(Path, 'read_bytes', refuse):
            _code, text = self.run_check()
        self.assertIn('FAIL  catalog ', text)
        self.assertIn('PASS  swarm verify', text)
        (self.cat / 'prompts/p.txt').chmod(0)
        try:
            _code, text = self.run_check()
        finally:
            (self.cat / 'prompts/p.txt').chmod(0o644)
        if os.geteuid() != 0:
            self.assertIn('FAIL  catalog prompts', text)

    def test_a_notice_on_stderr_is_no_difference(self):
        stager = aps.REPO / 'scripts/stage-delegate-cron.py'  # --check exits 1 on any difference
        stager.write_text("import sys\nprint('no folder x: using the public prompts', file=sys.stderr)\n")
        _code, text = self.run_check()
        self.assertIn('PASS  staged vs repo', text)
        self.assertIn('PASS  catalog vs repo', text)

    def test_any_difference_of_the_installed_catalog_from_the_repository_fails(self):
        repo = aps.REPO  # the stager renders at the installed generation, so the bump fleet-sign made is no difference
        (repo / 'scripts/stage-delegate-cron.py').write_text(
            "import sys\nif '--dir' not in sys.argv:\n    print('differs: catalog.yml')\n    sys.exit(1)\n")
        _code, text = self.run_check()
        self.assertIn('FAIL  catalog vs repo', text)
        self.assertIn('differs: catalog.yml', text)
        (repo / 'scripts/stage-delegate-cron.py').write_text(
            "import sys\nif '--dir' not in sys.argv:\n    print('differs: prompts/p.txt')\n    sys.exit(1)\n")
        _code, text = self.run_check()
        self.assertIn('FAIL  catalog vs repo', text)
        self.assertIn('prompts/p.txt', text)
        (repo / 'scripts/stage-delegate-cron.py').write_text('import sys\nif "--dir" not in sys.argv:\n    sys.exit(1)\n')  # failing with nothing to say is no pass
        _code, text = self.run_check()
        self.assertIn('FAIL  catalog vs repo', text)

    def test_check_warning_fails(self):
        self.put('delegate-cron.check', 'PASS  a\nWARN  catalog is not trusted\n')
        _code, text = self.run_check()
        self.assertIn('FAIL  check', text)

    def test_plan_row_must_be_the_whole_task_id(self):
        self.put('delegate-cron.plan', '  alpha-extra   next Mon 05:00\n  beta    next Wed\n')
        _code, text = self.run_check()
        self.assertIn('FAIL  plan', text)
        self.assertIn('alpha', self.failed(text))

    def test_a_plan_that_read_another_catalog_with_the_same_task_ids_is_not_a_pass(self):
        rows = '  alpha   next Mon 05:00\n  beta    next Wed 05:00\n'
        for head in ('catalog sha256 %s, max_runs 2\n' % sha('an older catalog')[:12], 'max_runs 2\n'):
            self.put('delegate-cron.plan', head + rows)
            _code, text = self.run_check()
            self.assertIn('FAIL  plan', text, head)
            self.assertIn('the plan reads', self.failed(text), head)
        self.put('delegate-cron.plan', 'catalog sha256 %s, max_runs 2\n' % sha(CATALOG)[:12] + rows)
        self.assertNotIn('FAIL  plan', self.run_check()[1])

    def test_open_watcher_todo_fails_the_fleet_sign_one_is_a_note_and_nothing_is_cleared(self):
        self.todos([{'id': 'fleet-sign-thinkpad'}, {'id': 'login-konflux', 'what': 'mentions delegate-cron in passing'}])
        code, text = self.run_check()
        self.assertEqual((code, self.failed(text)), (0, ''), text)
        self.assertIn('to close once this passes: fleet-sign-thinkpad', text)
        self.todos([{'id': 'delegate-cron-untrusted'}])
        _code, text = self.run_check()
        self.assertIn('delegate-cron-untrusted', self.failed(text))
        self.assertNotIn('todo-here done', self.calls())

    def test_probe_json_of_the_wrong_shape_is_a_failure_or_skip_not_a_crash(self):
        self.put('delegate-cron.status', '[]')
        _code, text = self.run_check()
        self.assertIn('FAIL  status', text)
        self.status()
        self.put('todo-here.list', '{"items": null}')
        code, text = self.run_check()
        self.assertIn('SKIP  watcher', text)
        self.todos([])
        self.put('agent-swarm.status', '[1]')
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm status', text)

    def test_healthy_json_with_a_failing_exit_is_not_a_pass(self):
        self.put('delegate-cron.status', (self.stub / 'delegate-cron.status.out').read_text(), 1)
        self.put('agent-swarm.status', (self.stub / 'agent-swarm.status.out').read_text(), 1)
        self.put('todo-here.list', (self.stub / 'todo-here.list.out').read_text(), 1)
        _code, text = self.run_check()
        for name in ('FAIL  status', 'FAIL  swarm status', 'SKIP  watcher'):
            self.assertIn(name, text)

    def test_more_wrong_shapes_and_a_staged_tree_that_differs_from_the_repository(self):
        self.status(tasks={'alpha': None, 'beta': {}})
        _code, text = self.run_check()
        self.assertIn('alpha: no status row', text)
        self.status()
        self.put('todo-here.list', '{"items": {}}')
        _code, text = self.run_check()
        self.assertIn('SKIP  watcher', text)
        self.todos([])
        (aps.REPO / 'scripts/stage-delegate-cron.py').write_text('import sys\nprint("differs: prompts/p.txt") if "--dir" in sys.argv else 0\n'
                                                                  'sys.exit(1 if "--dir" in sys.argv else 0)\n')
        _code, text = self.run_check()
        self.assertIn('FAIL  staged vs repo', text)

    @unittest.skipUnless(HAVE_YAML, 'PyYAML is in .venv, not in the system python')
    def test_a_run_record_needs_a_clean_status_exit_and_an_outcome(self):
        rundir = '%s/.cache/delegate/runs/20261217T010101-1' % self.home
        self.put('delegate-cron.run', 'started: %s\n' % rundir)
        good = {'tasks': {'alpha': {'last': {'outcome': 'ok', 'run': rundir}}, 'beta': {}}}
        no_outcome = {'tasks': {'alpha': {'last': {'run': rundir}}}}
        other = {'tasks': {'alpha': {'last': {'outcome': 'ok', 'run': rundir + 'x'}}}}
        started = {'tasks': {'alpha': {'last': {'outcome': 'started', 'run': rundir}}}}
        catalog = 'generation: 3\ntasks:\n  - id: alpha\n  - id: beta\n'
        for status, code, passes in ((good, 0, True), (good, 1, False), (no_outcome, 0, False), (other, 0, False), (started, 0, False)):
            aps.RESULTS.clear()
            self.put('delegate-cron.status', json.dumps(status), code)
            out = io.StringIO()
            with mock.patch.object(aps.time, 'sleep', lambda _s: None), contextlib.redirect_stdout(out):
                aps.check_run('alpha', ['alpha', 'beta'], 1, catalog)
            self.assertEqual('PASS  run alpha' in out.getvalue(), passes, (status, code, out.getvalue()))

    def test_an_item_without_an_id_is_not_an_empty_list(self):
        self.put('todo-here.list', '{"items": [{}]}')
        _code, text = self.run_check()
        self.assertIn('SKIP  watcher', text)

    def test_a_staged_catalog_that_differs_from_the_repository_fails_even_with_a_placeholder_added_by_hand(self):
        stager = aps.REPO / 'scripts/stage-delegate-cron.py'
        stager.write_text('import sys\nif "--dir" in sys.argv:\n    print("differs: catalog.yml")\n    sys.exit(1)\n')
        staged = self.home / '.local/state/fleet-staging/delegate-cron/catalog.yml'
        staged.write_text(staged.read_text() + '# @LIVE_PROOF@\n')
        _code, text = self.run_check()
        self.assertIn('FAIL  staged vs repo', text)
        self.assertIn('hand-edited', text)

    def test_a_tick_time_in_the_future_proves_nothing(self):
        self.status(last_tick=int(time.time()) + 3600)
        _code, text = self.run_check()
        self.assertIn('FAIL  status', text)

    def test_two_unreadable_copies_do_not_compare_equal(self):
        real = aps.sha256

        def refuse(path):
            if Path(path).name == 'p.txt':
                raise PermissionError(path)
            return real(path)
        with mock.patch.object(aps, 'sha256', refuse):
            _code, text = self.run_check()
        self.assertIn('FAIL  catalog prompts', text)

    def test_the_installed_catalog_must_equal_the_staged_one_but_for_the_generation(self):
        staged = 'generation: 3\ntasks:\n  - id: alpha\n    cron: "55 3 17 12 *"\n  - id: beta\n'
        signed = staged.replace('generation: 3', 'generation: 4')
        (self.stage / 'catalog.yml').write_text(staged)
        (self.cat / 'catalog.yml').write_text(signed)
        self.put('delegate-cron.verify', 'ok signed catalog sha256 %s\n' % sha(signed))
        self.plan_for(signed)
        code, text = self.run_check(catalog=sha(signed))
        self.assertEqual((code, self.failed(text)), (0, ''), text)
        edited = signed.replace('  - id: beta\n', '  - id: beta\n    cron: "0 0 * * *"\n')
        (self.cat / 'catalog.yml').write_text(edited)
        self.put('delegate-cron.verify', 'ok signed catalog sha256 %s\n' % sha(edited))
        _code, text = self.run_check(catalog=sha(edited))
        self.assertIn('FAIL  catalog vs staged', text)
        self.assertNotIn('the generation fleet-sign sets', text)
        aps.RESULTS.clear()
        (self.stage / 'catalog.yml').write_text(edited.replace('generation: 4', 'generation: 5'))
        self.assertIn('FAIL  catalog vs staged', self.run_check(catalog=sha(edited))[1])

    def test_unreadable_todo_list_is_a_skip(self):
        self.put('todo-here.list', 'spool missing\n', 2)
        code, text = self.run_check()
        self.assertEqual(code, 3, text)
        self.assertIn('SKIP  watcher', text)

    def test_json_with_a_warning_on_stderr_still_reads(self):
        (self.bin / 'todo-here').write_text('#!/bin/sh\necho "spool warning" >&2\necho \'{"items":[{"id":"fleet-sign-x"}]}\'\n')
        _code, text = self.run_check()
        self.assertIn('to close once this passes: fleet-sign-x', text)

    def test_an_empty_swarm_status_fails(self):
        self.put('agent-swarm.status', '{}')
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm status', text)

    def test_a_staged_swarm_without_its_spec_fails(self):
        (self.stage_swarm / 'swarm.yml').unlink()
        (self.stage_swarm / 'note.txt').write_text('x')
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm files', text)

    def test_unverified_swarm_fails(self):
        self.put('agent-swarm.verify', 'no swarm.sig\n', 1)
        self.put('agent-swarm.status', json.dumps({'verified': False, 'errors': [], 'signature': 'none', 'applied': None}))
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm verify', text)
        self.assertIn('FAIL  swarm status', text)

    def test_an_older_applied_snapshot_fails(self):
        self.put('agent-swarm.status', json.dumps({'verified': True, 'errors': [], 'serial': 3, 'applied': '1' * 64}))
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm status', text)

    def test_a_signed_digest_other_than_the_shown_one_fails(self):
        _code, text = self.run_check(swarm='2' * 64)
        self.assertIn('FAIL  swarm verify', text)

    def test_swarm_spec_differing_from_staged_fails(self):
        (self.stage_swarm / 'swarm.yml').write_text('agents: [x]\n')
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm files', text)

    def test_timer_not_active_fails(self):
        self.put('systemctl', 'inactive\n', 3)
        _code, text = self.run_check()
        self.assertIn('FAIL  timers', text)

    def test_a_timer_probe_that_fails_while_printing_active_is_not_a_pass(self):
        self.put('systemctl', 'active\n', 3)
        _code, text = self.run_check()
        self.assertIn('FAIL  timers', text)
        self.assertNotIn('PASS  timers', text)

    def test_run_needs_clean_checks(self):
        self.put('delegate-cron.check', 'WARN  x\n')
        _code, text = self.run_check('--run', 'alpha')
        self.assertIn('not started: an earlier check failed or was skipped', text)
        self.assertNotIn('delegate-cron run', self.calls())

    def test_run_is_not_started_after_a_skip(self):
        self.put('todo-here.list', 'spool missing\n', 2)
        code, text = self.run_check('--run', 'alpha')
        self.assertEqual(code, 1, text)
        self.assertNotIn('delegate-cron run', self.calls())

    @unittest.skipUnless(HAVE_YAML, 'PyYAML is in .venv, not in the system python')
    def test_a_prefetch_task_is_not_started_however_the_key_is_spelled(self):
        for key in ('prefetch:', 'prefetch :', '"prefetch":'):
            text_ = 'generation: 3\ntasks:\n  - id: alpha\n    %s\n      source: x\n  - id: beta\n' % key
            for base in (self.cat, self.stage):
                (base / 'catalog.yml').write_text(text_)
            self.put('delegate-cron.verify', 'ok signed catalog sha256 %s\n' % sha(text_))
            self.plan_for(text_)
            aps.RESULTS.clear()
            _code, text = self.run_check('--run', 'alpha', catalog=sha(text_))
            self.assertIn('prefetch task', text, key)
            self.assertNotIn('delegate-cron run', self.calls())
            # the scan the YAML parser is skipped for
            with mock.patch.dict(sys.modules, {'yaml': None}):  # cannot show a task does not prefetch: refuse
                self.assertTrue(aps.has_prefetch(text_, 'beta'), key)
            self.assertFalse(aps.has_prefetch(text_, 'beta'), key)
        spelled = 'generation: 3\ntasks:\n  - id: alpha\n    "prefet\\u0063h": {}\n'
        self.assertTrue(aps.has_prefetch(spelled, 'alpha'))

    @unittest.skipUnless(HAVE_YAML, 'PyYAML is in .venv, not in the system python')
    def test_run_waits_for_the_harvest_and_never_ticks(self):
        (self.bin / 'delegate-cron').write_text(STUB.replace('exit 0', 'if [ "$1" = run ]; then echo warning >&2; fi\nexit 0'))
        rundir = '%s/.cache/delegate/runs/20261217T010101-1' % self.home
        self.put('delegate-cron.run', 'started: %s\n' % rundir)
        self.status(tasks={'alpha': {'last': {'outcome': 'ok', 'run': rundir}}, 'beta': {}})
        code, text = self.run_check('--run', 'alpha', '--run-wait', '30')
        self.assertEqual((code, self.failed(text)), (0, ''), text)
        self.assertIn('PASS  run alpha', text)
        self.assertNotIn('delegate-cron tick', self.calls())

    def test_a_run_that_started_no_run_folder_fails(self):
        self.put('delegate-cron.run', 'started: fetched 3 items\n')
        _code, text = self.run_check('--run', 'alpha')
        self.assertIn('FAIL  run alpha', text)

    def test_a_task_outside_the_catalog_is_refused_before_starting(self):
        _code, text = self.run_check('--run', 'gamma')
        self.assertIn('not a task of the catalog', text)
        self.assertNotIn('delegate-cron run', self.calls())


    def test_ensure_plan_without_a_signed_digest_or_a_snapshot_is_not_a_pass(self):
        self.put('agent-swarm.verify', 'NOT SIGNED: no swarm.sig\n', 1)
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm ensure --plan', text)
        self.put('agent-swarm.verify', 'ok signature digest=%s\n' % DIGEST)
        self.put('agent-swarm.ensure', plan('no-snapshot', 0, 0))
        aps.RESULTS.clear()
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm ensure --plan', text)
        self.assertIn('no-snapshot', text)
        for odd in (plan('ok', 1, 1), '', 'something else\n', 'ensure host: failed (0 standing)\n', 'ensure host: unverified (0 standing)\n',
                    'ensure host: disabled\n', 'ensure host: ok\n'):
            self.put('agent-swarm.ensure', odd)
            aps.RESULTS.clear()
            _code, text = self.run_check()
            self.assertIn('FAIL  swarm ensure --plan', text, odd)
        self.put('agent-swarm.ensure', plan('ok', 1, 0))
        aps.RESULTS.clear()
        self.put('systemctl', 'active\n')
        _code, text = self.run_check()
        self.assertIn('PASS  swarm ensure --plan', text)

    def test_elastic_off_fails_the_status(self):
        self.status(elastic={'off': True})
        _code, text = self.run_check()
        self.assertIn('FAIL  status', text)
        self.assertIn('elastic', text)

    def test_the_ensure_timer_is_required_when_ensure_is_on_and_not_when_it_is_off(self):
        self.put('agent-swarm.ensure', plan('ok', 1, 0))
        (self.bin / 'systemctl').write_text('#!/bin/sh\necho "$*" >> "$STUB/calls"\ncase "$*" in *agent-swarm-ensure*) echo inactive; exit 3;; esac\n'
                                            'echo active\n')
        _code, text = self.run_check()
        self.assertIn('FAIL  timers', text)
        self.assertIn('agent-swarm-ensure.timer', text)
        self.put('agent-swarm.ensure', plan('disabled', 0, 0))
        aps.RESULTS.clear()
        _code, text = self.run_check()
        self.assertIn('PASS  timers', text)

    def test_an_unsigned_machine_skips_the_watcher_and_a_check_with_no_output_fails(self):
        (self.cat / 'catalog.yml.sig').unlink()
        self.put('delegate-cron.verify', 'NOT TRUSTED: no catalog.yml.sig\n', 1)
        code, text = self.run_check()
        self.assertEqual(code, 1)
        self.assertNotIn('PASS  watcher', text)
        self.assertNotIn('after the signature', text)
        self.assertIn('FAIL  status', text)
        self.put('delegate-cron.verify', 'ok signed catalog sha256 %s\n' % sha(CATALOG))
        (self.cat / 'catalog.yml.sig').write_text('sig')
        os.utime(self.cat / 'catalog.yml.sig', (time.time() - 1200, time.time() - 1200))
        self.put('delegate-cron.check', '')
        aps.RESULTS.clear()
        _code, text = self.run_check()
        self.assertIn('FAIL  check', text)

    def test_the_scheduled_probe_lines_are_required_of_every_scheduler(self):
        self.put('delegate-cron.check', 'PASS  confine present\nPASS  delegate flags\n')  # an engine too old to print the probe lines
        _code, text = self.run_check()
        self.assertIn('FAIL  check', text)
        self.assertIn('DELEGATE_SCHEDULED', text)
        both = 'PASS  confine present\n' + PROBE_LINES
        for output, passes in ((both, True), (both.replace('PASS  delegate pick knows DELEGATE_SCHEDULED\n', ''), False),
                               (both.replace('PASS  delegate run', 'FAIL  delegate run'), False),
                               (both.replace('SCHEDULED\n', 'SCHEDULEDX\n', 1), False),  # a longer word is not the variable
                               (both.replace('PASS  delegate run', 'x PASS  delegate run'), False)):  # a line starts with the verdict
            self.put('delegate-cron.check', output)
            aps.RESULTS.clear()
            _code, text = self.run_check()
            self.assertEqual('PASS  check' in text, passes, output)
        self.put('delegate-cron.check', 'PASS  delegate runner and delegate pickup know DELEGATE_SCHEDULED\n')  # one line naming both is no result
        aps.RESULTS.clear()
        _code, text = self.run_check()
        self.assertIn('FAIL  check', text)

    def test_verified_must_be_true_not_just_truthy(self):
        self.put('agent-swarm.status', json.dumps({'verified': 'no', 'errors': [], 'serial': 4, 'applied': DIGEST}))
        _code, text = self.run_check()
        self.assertIn('FAIL  swarm status', text)

    def test_a_venv_python_that_cannot_be_run_does_not_crash_the_run(self):
        venv = aps.REPO / '.venv/bin'
        venv.mkdir(parents=True)
        (venv / 'python3').write_text('')
        with mock.patch.dict(sys.modules, {'yaml': None}), mock.patch.object(aps.os, 'execv', side_effect=PermissionError('x')):
            os.environ.pop('ACCEPT_POST_SIGN_REEXEC', None)
            aps.reexec_for_yaml(['accept-post-sign', '--run', 'alpha'])  # no exception

    def test_a_run_re_executes_under_the_venv_python_when_pyyaml_is_missing(self):
        venv = aps.REPO / '.venv/bin'
        venv.mkdir(parents=True)
        (venv / 'python3').write_text('')
        (venv / 'python3').chmod(0o755)
        with mock.patch.dict(sys.modules, {'yaml': None}), mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(aps.os, 'execv') as execv:
            os.environ.pop('ACCEPT_POST_SIGN_REEXEC', None)
            aps.reexec_for_yaml(['accept-post-sign', '--run', 'alpha'])
        execv.assert_called_once()
        self.assertEqual(execv.call_args[0][0], str(venv / 'python3'))
        with mock.patch.dict(sys.modules, {'yaml': None}), mock.patch.dict(os.environ, {'ACCEPT_POST_SIGN_REEXEC': '1'}), \
                mock.patch.object(aps.os, 'execv') as execv:
            aps.reexec_for_yaml(['accept-post-sign', '--run', 'alpha'])  # once only: no loop
        execv.assert_not_called()

    def test_a_catalog_without_its_signature_fails_with_the_owner_step_while_the_signed_swarm_passes(self):
        (self.cat / 'catalog.yml.sig').unlink()
        self.put('delegate-cron.verify', 'NOT TRUSTED: no catalog.yml.sig\n', 1)
        code, text = self.run_check('--run', 'alpha')
        self.assertEqual(code, 1, text)
        self.assertIn('FAIL signature file no catalog.yml.sig: `make fleet-sign` has not signed this machine', squash(text))
        self.assertIn('FAIL verify exit 1: NOT TRUSTED: no catalog.yml.sig', squash(text))
        self.assertIn('PASS swarm verify signed digest %s' % DIGEST, squash(text))
        self.assertNotIn('delegate-cron run', self.calls())

    def test_a_swarm_without_its_signature_fails_while_the_signed_catalog_passes_and_no_plan_runs(self):
        (self.swarm / 'swarm.sig').unlink()
        self.put('agent-swarm.verify', 'agent-swarm: swarm.yml has no swarm.sig: sign it (agent-swarm sign --key KEY)\n', 1)
        self.put('agent-swarm.status', json.dumps({'verified': False, 'errors': [], 'signature': 'none', 'applied': None}))
        code, text = self.run_check('--run', 'alpha')
        flat = squash(text)
        self.assertEqual(code, 1, text)
        self.assertIn('PASS signature file catalog.yml.sig present', flat)
        self.assertIn('PASS verify ok signed catalog sha256 %s' % sha(CATALOG), flat)
        self.assertIn('FAIL swarm verify exit 1: agent-swarm: swarm.yml has no swarm.sig: sign it (agent-swarm sign --key KEY)', flat)
        self.assertIn('FAIL swarm ensure --plan not run: there is no signed digest to expect applied', flat)
        self.assertNotIn('ensure --plan', self.calls())
        self.assertNotIn('delegate-cron run', self.calls())

    def test_a_catalog_edited_after_it_was_signed_fails_verify_even_when_the_edited_hash_is_shown(self):
        edited = CATALOG + '  - id: gamma\n'
        for base in (self.cat, self.stage):
            (base / 'catalog.yml').write_text(edited)  # staged alike, and the plan reads it: the verifier is the only one that can say no
        self.plan_for(edited)
        reason = 'NOT TRUSTED: the signature does not match this catalog and generation by a pinned key (edited since it was signed)'
        self.put('delegate-cron.verify', reason + '\n', 1)
        code, text = self.run_check('--run', 'alpha', catalog=sha(edited))
        flat = squash(text)
        self.assertEqual(code, 1, text)
        self.assertIn('PASS signature file catalog.yml.sig present', flat)  # the file is there: only its content check says no
        self.assertIn('PASS catalog sha256 %s' % sha(edited), flat)  # so the failure below is the verifier's alone
        self.assertIn('FAIL verify exit 1: %s' % reason, flat)
        self.assertNotIn('delegate-cron run', self.calls())

    def test_a_verify_that_exits_0_for_another_catalog_or_exits_1_for_this_one_is_not_a_pass(self):
        self.put('delegate-cron.verify', 'ok signed catalog sha256 %s\n' % sha('an older catalog'))
        _code, text = self.run_check()
        self.assertIn('FAIL verify exit 0: ok signed catalog sha256 %s' % sha('an older catalog'), squash(text))
        self.put('delegate-cron.verify', 'ok signed catalog sha256 %s\n' % sha(CATALOG), 1)
        aps.RESULTS.clear()
        _code, text = self.run_check()
        self.assertIn('FAIL verify exit 1:', squash(text))

    def test_a_swarm_spec_edited_after_it_was_signed_fails_verify_and_runs_no_plan(self):
        (self.swarm / 'swarm.yml').write_text('agents: [x]\n')
        (self.stage_swarm / 'swarm.yml').write_text('agents: [x]\n')  # staging agrees: only the signature can say no
        reason = 'agent-swarm: the signature does not match this spec by a pinned key: Signature verification failed'
        self.put('agent-swarm.verify', reason + '\n', 1)
        self.put('agent-swarm.status', json.dumps({'verified': False, 'errors': [], 'signature': 'bad', 'spec': 'ok', 'applied': DIGEST}))
        code, text = self.run_check()
        flat = squash(text)
        self.assertEqual(code, 1, text)
        self.assertIn('PASS swarm files 1 staged file(s) equal their installed copies', flat)
        self.assertIn('FAIL swarm verify exit 1: %s' % reason, flat)
        self.assertIn('FAIL swarm status verified=False applied=%s (verify says None) signature=bad spec=ok' % DIGEST[:12], flat)
        self.assertIn('FAIL swarm ensure --plan not run: there is no signed digest to expect applied', flat)
        self.assertNotIn('ensure --plan', self.calls())

    def test_the_exact_messages_of_a_wrong_shown_catalog_hash_and_swarm_digest(self):
        _code, text = self.run_check(catalog='0' * 64, swarm='2' * 64)
        flat = squash(text)
        self.assertIn('FAIL catalog sha256 installed %s, the owner was shown %s' % (sha(CATALOG), '0' * 64), flat)
        self.assertIn('FAIL swarm verify the signed digest is %s, the owner was shown %s (the signing digest, not the swarm.yml file hash)'
                      % (DIGEST, '2' * 64), flat)

    def test_a_status_with_no_applied_snapshot_and_an_unverified_plan_names_both(self):
        self.put('agent-swarm.status', json.dumps({'verified': False, 'errors': ['no applied snapshot: nothing was applied here'],
                                                   'serial': None, 'applied': None, 'signature': 'ok', 'spec': 'ok'}))
        self.put('agent-swarm.ensure', plan('unverified', 0, 0), 1)
        code, text = self.run_check('--run', 'alpha')
        flat = squash(text)
        self.assertEqual(code, 1, text)
        self.assertIn('FAIL swarm status verified=False applied=None (verify says %s) signature=ok spec=ok errors=[\'no applied snapshot' % DIGEST[:12], flat)
        self.assertIn('FAIL swarm ensure --plan exit 1, result unverified (needs ok, or disabled while the switch is off)', flat)
        self.assertIn('ensure --plan --expect-applied %s' % DIGEST, self.calls())
        self.assertNotIn('delegate-cron run', self.calls())

    def test_a_snapshot_below_the_serial_floor_fails_even_when_it_names_the_signed_digest(self):
        floor = 'applied snapshot: serial 3 is below serial 5, the highest applied here'
        self.put('agent-swarm.status', json.dumps({'verified': False, 'errors': [floor], 'serial': 3, 'applied': DIGEST,
                                                   'signature': 'ok', 'spec': 'ok'}))
        self.put('agent-swarm.ensure', plan('unverified', 0, 0), 1)
        code, text = self.run_check()
        self.assertEqual(code, 1, text)
        self.assertIn('FAIL swarm status verified=False applied=%s' % DIGEST[:12], squash(text))
        self.assertIn(floor, squash(text))  # short enough to survive the 80-character cut: the reason is visible
        self.assertIn('FAIL swarm ensure --plan exit 1, result unverified', squash(text))
        self.put('agent-swarm.status', json.dumps({'verified': True, 'errors': [floor], 'serial': 3, 'applied': DIGEST}))
        aps.RESULTS.clear()
        _code, text = self.run_check()  # errors alone fail, whatever else the status says
        self.assertIn('FAIL swarm status verified=True', squash(text))

    def test_a_changed_posture_file_fails_the_status_and_the_plan(self):
        posture = 'the draft-only posture file p/posture.yml differs from the shipped one (edited after the chunk wrote it)'
        self.put('agent-swarm.status', json.dumps({'verified': False, 'errors': [posture], 'serial': 4, 'applied': DIGEST,
                                                   'signature': 'ok', 'spec': 'ok'}))
        self.put('agent-swarm.ensure', plan('failed', 1, 0), 1)
        code, text = self.run_check('--run', 'alpha')
        flat = squash(text)
        self.assertEqual(code, 1, text)
        self.assertIn('the draft-only posture file p/posture.yml differs from the shipped one', flat)
        self.assertIn('FAIL swarm ensure --plan exit 1, result failed', flat)
        self.assertNotIn('delegate-cron run', self.calls())

    def test_a_missing_timer_unit_or_one_with_no_answer_is_named_and_the_others_are_not(self):
        (self.bin / 'systemctl').write_text('#!/bin/sh\necho "$*" >> "$STUB/calls"\ncase "$*" in *delegate-cron-watch*) echo unknown; exit 4;; esac\n'
                                            'echo active\n')
        code, text = self.run_check()
        flat = squash(text)
        self.assertEqual(code, 1, text)
        self.assertIn('FAIL timers not running: delegate-cron-watch.timer (unknown)', flat)
        (self.bin / 'systemctl').write_text('#!/bin/sh\ncase "$*" in *is-active\\ delegate-cron.timer) exit 1;; esac\necho active\n')
        aps.RESULTS.clear()
        _code, text = self.run_check()
        self.assertIn('FAIL timers not running: delegate-cron.timer (no answer)', squash(text))

    def test_a_unit_that_is_not_yet_active_is_not_a_pass_even_with_a_zero_exit(self):
        self.put('systemctl', 'activating\n', 0)
        _code, text = self.run_check()
        self.assertIn('FAIL timers not running: delegate-cron-watch.timer (activating), delegate-cron.timer (activating)', squash(text))


class Mac(Case):
    platform = 'darwin'

    def test_loaded_timer_jobs_and_an_absent_burner_pass(self):
        (self.bin / 'launchctl').write_text(BURNER_ABSENT)
        code, text = self.run_check()
        self.assertEqual((code, self.failed(text)), (0, ''), text)
        self.assertIn('PASS  burner', text)

    def test_a_launchctl_error_other_than_not_found_proves_nothing(self):
        (self.bin / 'launchctl').write_text(BURNER_ABSENT.replace('exit 113', 'echo "permission denied" >&2; exit 1'))
        _code, text = self.run_check()
        self.assertIn('FAIL  burner', text)
        self.assertIn('cannot be run', text)

    def test_a_timer_job_that_is_not_found_fails(self):
        (self.bin / 'launchctl').write_text('#!/bin/sh\nexit 113\n')
        _code, text = self.run_check()
        self.assertIn('FAIL  timers', text)
        self.assertIn('PASS  burner', text)

    def test_the_ensure_job_is_found_by_its_suffix_when_ensure_is_on(self):
        self.put('agent-swarm.ensure', plan('ok', 1, 0))
        (self.bin / 'launchctl').write_text(BURNER_ABSENT + '')
        (self.bin / 'launchctl').write_text('#!/bin/sh\ncase "$1" in list) echo "123 0 com.dfarrell07.claude-agent-swarm-ensure";; '
                                            'print) case "$*" in *lapse-burner*) exit 113;; esac;; esac\nexit 0\n')
        _code, text = self.run_check()
        self.assertIn('PASS  timers', text)
        (self.bin / 'launchctl').write_text('#!/bin/sh\ncase "$1" in list) echo "1 0 com.apple.other"; echo "warning: x.claude-agent-swarm-ensure" >&2;; print) case "$*" in *lapse-burner*) exit 113;; esac;; esac\nexit 0\n')
        aps.RESULTS.clear()
        _code, text = self.run_check()
        self.assertIn('FAIL  timers', text)
        (self.bin / 'launchctl').write_text('#!/bin/sh\ncase "$1" in list) echo "warning: missing com.example.claude-agent-swarm-ensure"; echo "x"; echo "1 0 com.example"; echo ".claude-agent-swarm-ensure";; print) case "$*" in *lapse-burner*) exit 113;; esac;; esac\nexit 0\n')
        aps.RESULTS.clear()
        _code, text = self.run_check()
        self.assertIn('FAIL  timers', text)

    def listing(self, row):
        """A launchctl whose `list` prints one row and whose `print` finds every job but the lapse burner."""
        (self.bin / 'launchctl').write_text('#!/bin/sh\ncase "$1" in list) printf "PID\\tStatus\\tLabel\\n%%s\\n" "%s";; print) case "$*" in '
                                            '*lapse-burner*) exit 113;; esac;; esac\nexit 0\n' % row)

    def test_a_loaded_idle_interval_job_counts_as_loaded(self):
        self.put('agent-swarm.ensure', plan('ok', 1, 0))
        for row in ('-\t0\tcom.dfarrell07.claude-agent-swarm-ensure', '-       0       com.dfarrell07.claude-agent-swarm-ensure'):
            self.listing(row)
            aps.RESULTS.clear()
            code, text = self.run_check()
            self.assertEqual((code, self.failed(text)), (0, ''), (row, text))
            self.assertIn('PASS timers delegate-cron, delegate-cron-watch, agent-swarm-ensure are loaded', squash(text))

    def test_a_loaded_job_with_a_nonzero_last_exit_still_counts_as_loaded(self):
        # the check pins registration, not the last run's health (the scheduler's own status and check cover that): said here so it is on purpose
        self.put('agent-swarm.ensure', plan('ok', 1, 0))
        for row in ('-\t78\tcom.dfarrell07.claude-agent-swarm-ensure', '4242\t-9\tcom.dfarrell07.claude-agent-swarm-ensure'):
            self.listing(row)
            aps.RESULTS.clear()
            _code, text = self.run_check()
            self.assertIn('PASS timers delegate-cron, delegate-cron-watch, agent-swarm-ensure are loaded', squash(text), row)

    def test_an_idle_row_of_another_job_does_not_stand_in_for_the_ensure_job(self):
        self.put('agent-swarm.ensure', plan('ok', 1, 0))
        self.listing('-\t0\tcom.dfarrell07.claude-agent-swarm-ensure-other')
        _code, text = self.run_check()
        self.assertIn('FAIL timers not running: agent-swarm-ensure', squash(text))

    def test_a_loaded_burner_fails(self):
        _code, text = self.run_check()  # the stub answers 0 for every job, the burner's included
        self.assertIn('FAIL  burner', text)

    def test_launchctl_missing_is_a_failed_probe_not_a_pass(self):
        (self.bin / 'launchctl').unlink()
        _code, text = self.run_check()
        self.assertIn('FAIL  burner', text)
        self.assertIn('cannot be run', text)
        self.assertIn('FAIL  timers', text)


if __name__ == '__main__':
    unittest.main()
