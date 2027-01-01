#!/usr/bin/env python3
"""Tests for scripts/pr-land.py with a fake `gh` that plays back a script of pull request views."""
import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAND = ROOT / 'scripts/pr-land.py'

FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
state = os.environ['FAKE_GH_STATE']
data = json.load(open(state))
data['calls'].append(sys.argv[1:])
args = sys.argv[1:]
rc = 0
if args[:2] == ['pr', 'view'] and args[args.index('--json') + 1] == 'headRefOid':
    print(json.dumps({'headRefOid': data.get('head_now', 'h2')}))
elif args[:2] == ['pr', 'view']:
    views = data['views']
    if len(data['calls']) == 1:
        view = data.get('initial', views[0])
    else:
        view = views.pop(0) if len(views) > 1 else views[0]
    view['mergeStateStatus'] = data.get('verdict', 'CLEAN')
    print(json.dumps({key: view[key] for key in args[args.index('--json') + 1].split(',')}))
elif args[:1] == ['api'] and '/rules/branches/' in args[1]:
    if data.get('rules_error'):
        print('gh: Not Found (HTTP 404)', file=sys.stderr)
        rc = 1
    else:
        print(json.dumps([data.get('rules', [])]))
elif args[:1] == ['api'] and '/actions/runs' in args[1]:
    page = {'workflow_runs': data.get('runs', [])}
    print(json.dumps([page] if '--slurp' in args else page))
elif args[:1] == ['api']:
    data.update(data['views'][0].get('changes', {}))
    if data.get('api_errors', 0) > 0:
        data['api_errors'] -= 1
        print('gh: API rate limit exceeded (HTTP 403)', file=sys.stderr)
        rc = 1
    elif 'required' in data:
        checks = [{'context': name, 'app_id': data.get('app')} for name in data['required']]
        if '--jq' in args:
            assert args[args.index('--jq') + 1] == '.contexts[]'
            for name in data['required']:
                print(name)
        else:
            print(json.dumps({'contexts': data['required'], 'checks': checks}))
    else:
        print('gh: Branch not protected (HTTP 404)', file=sys.stderr)
        rc = 1
elif args[:2] == ['pr', 'merge']:
    rc = data.get('merge_rc', 0)
    if data.get('policy_refusals', 0) > 0:
        data['policy_refusals'] -= 1
        rc = 1
        print('is not mergeable: the base branch policy prohibits the merge.', file=sys.stderr)
    elif rc:
        print('not mergeable', file=sys.stderr)
json.dump(data, open(state, 'w'))
sys.exit(rc)
'''


def run_check(name, status='COMPLETED', conclusion='SUCCESS', run='100', app=15368):
    return {'name': name, 'status': status, 'conclusion': conclusion,
            'detailsUrl': f'https://github.com/o/r/actions/runs/{run}/job/1' if app == 15368 else 'https://example.org/job/1'}


def pr(state='OPEN', mergeable='MERGEABLE', head='h1', rollup=(), sha=None, base='main'):
    return {'state': state, 'mergeable': mergeable, 'headRefOid': head, 'headRefName': 'topic', 'isCrossRepository': False,
            'headRepository': {'id': 'base'}, 'baseRefName': base, 'statusCheckRollup': list(rollup),
            'mergeCommit': {'oid': sha} if sha else None}


def queued(name):
    return run_check(name, status='QUEUED', conclusion='')


def workflow_run(run, sha, pr_number=7, status='queued', workflow=1, base_repo=1, event='pull_request', conclusion='success', base='main'):
    return {'id': run, 'head_sha': sha, 'status': status, 'conclusion': conclusion, 'workflow_id': workflow, 'event': event, 'repository': {'id': 1},
            'head_branch': 'topic', 'head_repository': {'id': 1},
            'pull_requests': [{'number': pr_number, 'base': {'ref': base, 'repo': {'id': base_repo}}}]}


class PrLandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        (base / 'bin').mkdir()
        gh = base / 'bin/gh'
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.state = base / 'state.json'
        self.env = dict(os.environ, PATH=f'{base / "bin"}:{os.environ["PATH"]}', FAKE_GH_STATE=str(self.state))

    def land(self, views, *extra, **state):
        if '--no-merge' not in extra and '--reviewed-head' not in extra:
            extra += ('--reviewed-head', views[0]['headRefOid'])
            if '--base' not in extra:
                extra += ('--base', 'main')
        if 'runs' not in state:
            ids = {int(item['detailsUrl'].split('/')[-3]) for view in views for item in view['statusCheckRollup']
                   if '/actions/runs/' in item.get('detailsUrl', '')}
            state['runs'] = [workflow_run(run, views[0]['headRefOid'], status='completed', workflow=run, base=views[0]['baseRefName'])
                             for run in ids]
        self.state.write_text(json.dumps(dict(views=views, calls=[], **state)))
        done = subprocess.run([sys.executable, '-I', '-B', str(LAND), '7', '--poll', '0', '--repo', 'o/r', *extra],
                              env=self.env, capture_output=True, text=True, timeout=60)
        calls = json.loads(self.state.read_text())['calls']
        return done, [' '.join(call) for call in calls]

    def merged(self, calls):
        return any(call.startswith('pr merge') for call in calls)

    def test_final_verdict_gates_green_head_even_for_owner(self):
        green = pr(rollup=[run_check('Lint')])
        for verdict in ('CLEAN', 'HAS_HOOKS', 'UNSTABLE', 'BLOCKED', 'DRAFT', 'BEHIND', 'DIRTY', 'UNKNOWN', 'NEW'):
            with self.subTest(verdict=verdict):
                done, calls = self.land([green, pr(state='MERGED', sha='abc')], '--timeout', '0', verdict=verdict)
                allowed = verdict in ('CLEAN', 'HAS_HOOKS', 'UNSTABLE')
                self.assertEqual(self.merged(calls), allowed)
                self.assertEqual(done.returncode == 0, allowed)
                if not allowed:
                    self.assertIn(verdict, done.stdout + done.stderr)

    def test_unknown_then_clean_and_blocked_retry(self):
        green = pr(rollup=[run_check('Lint')])
        views = [dict(green, changes={'verdict': state}) for state in ('UNKNOWN', 'CLEAN', 'BLOCKED')]
        done, calls = self.land(views, policy_refusals=1)
        self.assertEqual(sum(call.startswith('pr merge') for call in calls), 1)
        self.assertIn('BLOCKED', done.stdout + done.stderr)

    def test_new_or_unreadable_requirements_while_waiting(self):
        for changes in ({'required': ['NewGate']}, {'api_errors': 3}, {'rules_error': True}):
            with self.subTest(changes=changes):
                green = pr(rollup=[run_check('NewGate', conclusion='SKIPPED')])
                done, calls = self.land([pr(rollup=[queued('Lint')]), dict(green, changes=changes)],
                                        required=[], merge_rc=1)
                self.assertFalse(self.merged(calls))
                self.assertNotEqual(done.returncode, 0)

    def test_required_success_must_be_current_and_for_this_pr(self):
        run = workflow_run(100, 'h1', status='completed')
        for other in (dict(run, event='workflow_dispatch'), workflow_run(100, 'h1', pr_number=8, status='completed'),
                      dict(run, status='in_progress', run_attempt=2)):
            with self.subTest(other=other):
                done, calls = self.land([pr(rollup=[run_check('Lint')])], '--timeout', '0', required=['Lint'],
                                        runs=[other], merge_rc=1)
                self.assertFalse(self.merged(calls))
                self.assertEqual(done.returncode, 3, done.stdout + done.stderr)

    def test_manual_aggregate_waits_for_pr_run(self):
        manual = workflow_run(100, 'h1', status='completed', event='workflow_dispatch')
        own = workflow_run(200, 'h1', status='completed')
        items = [run_check('All Checks Pass')]
        done, calls = self.land([pr(rollup=items), pr(rollup=items + [run_check('All Checks Pass', run='200')]),
                                 pr(state='MERGED', sha='abc')], runs=[manual, own], required=['All Checks Pass'])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('waiting for: All Checks Pass', done.stdout)
        self.assertTrue(self.merged(calls))

    def test_github_decides_app_pins_including_legacy_statuses(self):
        for item in ({'context': 'Lint', 'state': 'SUCCESS'}, run_check('Lint', app=42)):
            for verdict in ('CLEAN', 'BLOCKED'):
                with self.subTest(item=item, verdict=verdict):
                    done, calls = self.land([pr(rollup=[item]), pr(state='MERGED', sha='abc')],
                                            '--timeout', '0', required=['Lint'], app=42, verdict=verdict)
                    self.assertEqual(self.merged(calls), verdict == 'CLEAN')
                    self.assertEqual(done.returncode == 0, verdict == 'CLEAN')

    def test_required_success_replaced_by_skip_before_clean_verdict(self):
        green = pr(rollup=[run_check('Lint')])
        skipped = pr(rollup=[run_check('Lint', run='200', conclusion='SKIPPED')])
        done, calls = self.land([skipped, skipped, pr(state='MERGED', sha='unexpected')], initial=green,
                                required=['Lint'], runs=[workflow_run(100, 'h1', status='completed')])
        self.assertFalse(self.merged(calls), calls)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('failed: Lint', done.stdout)

    def test_replacement_finishes_before_actions_lookup(self):
        runs = [workflow_run(run, 'h1', status='completed') for run in (100, 200)]
        old = pr(rollup=[run_check('Lint')])
        new = pr(rollup=[run_check('Lint', run='200')])
        done, calls = self.land([new, pr(state='MERGED', sha='abc')], '--timeout', '0', initial=old,
                                required=['Lint'], runs=runs)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.merged(calls))

    def test_replacement_appears_between_actions_and_snapshot(self):
        runs = [workflow_run(run, 'h1', status='completed') for run in (100, 200)]
        jobs = [run_check('Lint'), run_check('Other', run='200')]
        for order in (jobs, jobs[::-1]):
            for reports_lint in (False, True):
                with self.subTest(order=order, reports_lint=reports_lint):
                    refreshed = order + ([run_check('Lint', run='200')] if reports_lint else [])
                    views = [pr(rollup=order), dict(pr(rollup=refreshed), changes={'runs': runs}),
                             pr(state='MERGED', sha='abc')]
                    done, calls = self.land(views, '--timeout', '0', required=['Lint'], runs=runs[:1])
                    self.assertEqual(self.merged(calls), reports_lint, calls)
                    self.assertEqual(done.returncode, 0 if reports_lint else 1, done.stdout + done.stderr)
                    self.assertEqual(sum('statusCheckRollup' in call for call in calls), 2)

    def test_unknown_run_after_refresh_blocks_merge(self):
        view = pr(rollup=[run_check('Lint'), run_check('Other', run='200')])
        done, calls = self.land([view], '--timeout', '0', required=['Lint'],
                                runs=[workflow_run(100, 'h1', status='completed')])
        self.assertFalse(self.merged(calls))
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertIn('200', done.stdout)

    def test_required_run_without_a_pr_explains_timeout(self):
        run = dict(workflow_run(100, 'h1', status='completed'), pull_requests=[])
        done, calls = self.land([pr(rollup=[run_check('Lint')])], '--timeout', '0', required=['Lint'], runs=[run])
        self.assertFalse(self.merged(calls))
        self.assertEqual(done.returncode, 3)
        self.assertIn('run 100 lists no pull request', done.stdout)

    def test_superseded_required_success_needs_a_new_success(self):
        old = workflow_run(100, 'h1', status='completed')
        rollup = [run_check('Lint'), run_check('Other', run='200')]
        for status, conclusion, rc in [('in_progress', None, 3), ('completed', 'success', 1), ('completed', 'failure', 1)]:
            with self.subTest(status=status, conclusion=conclusion):
                new = workflow_run(200, 'h1', status=status, conclusion=conclusion)
                done, calls = self.land([pr(rollup=rollup), pr(state='MERGED', sha='unexpected')],
                                        '--timeout', '0', required=['Lint'], runs=[old, new])
                self.assertFalse(self.merged(calls))
                self.assertEqual(done.returncode, rc, done.stdout + done.stderr)

    def test_only_actions_jobs_can_be_replaced(self):
        runs = [workflow_run(run, 'h1', status='completed') for run in (100, 200)]
        status = {'context': 'Lint', 'state': 'FAILURE', 'targetUrl': run_check('Lint')['detailsUrl']}
        for item in (status, run_check('Lint', conclusion='FAILURE', app=42)):
            with self.subTest(item=item):
                rollup = [item, run_check('Lint', run='200')]
                done, calls = self.land([pr(rollup=rollup), pr(state='MERGED', sha='unexpected')], required=['Lint'], runs=runs)
                self.assertFalse(self.merged(calls))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_branch_rules_and_classic_protection_both_apply(self):
        rules = [{'type': 'required_status_checks', 'parameters': {
            'required_status_checks': [{'context': 'Build', 'integration_id': 15368}]}}]
        for classic in ({}, {'required': ['Lint']}):
            with self.subTest(classic=classic):
                rollup = [run_check('Lint'), run_check('Build', conclusion='SKIPPED')]
                done, calls = self.land([pr(rollup=rollup), pr(state='MERGED', sha='unexpected')], rules=rules, **classic)
                self.assertFalse(self.merged(calls))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        done, calls = self.land([pr(rollup=[run_check('Build')]), pr(state='MERGED', sha='unexpected')],
                                '--timeout', '0', rules=rules, required=['Lint'])
        self.assertEqual(done.returncode, 3)
        self.assertFalse(self.merged(calls))

    def test_replacement_success_satisfies_the_requirement(self):
        runs = [workflow_run(run, 'h1', status='completed') for run in (100, 200)]
        rollup = [run_check('Lint', conclusion='SKIPPED'), run_check('Lint', run='200')]
        done, calls = self.land([pr(rollup=rollup), pr(state='MERGED', sha='abc')], '--timeout', '0',
                                required=['Lint'], app=15368, runs=runs)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.merged(calls))

    def test_unknown_rules_block_merge(self):
        done, calls = self.land([pr(rollup=[run_check('Lint')])] * 3 + [pr(state='MERGED', sha='oops')], rules_error=True)
        self.assertFalse(self.merged(calls))
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)

    def test_confirmation_checks_what_already_merged(self):
        for change in (dict(base='release', sha='abc'), dict(head='h2', sha='abc'), dict(base='release')):
            with self.subTest(change=change):
                done, calls = self.land([pr(rollup=[run_check('Lint')]), pr(state='MERGED', **change),
                                         pr(state='MERGED', sha='later')], '--base', 'main')
                self.assertTrue(self.merged(calls))
                self.assertEqual(done.returncode, 1)
                self.assertNotIn('MERGED', done.stdout)
                self.assertIn('already merged', done.stdout + done.stderr)
                self.assertIn(change.get('base', 'h2'), done.stdout + done.stderr)

    def test_no_checks_requires_explicit_opt_in_and_no_requirements(self):
        for flags, state, rc in [((), {}, 3), (('--allow-no-checks',), {}, 0),
                                 (('--allow-no-checks',), {'required': ['Lint']}, 3)]:
            with self.subTest(flags=flags, state=state):
                done, calls = self.land([pr(), pr(state='MERGED', sha='abc')], '--timeout', '0', *flags, **state)
                self.assertEqual(done.returncode, rc, done.stdout + done.stderr)
                self.assertEqual(self.merged(calls), rc == 0)

    def test_green_pr_is_merged_and_the_sha_is_printed(self):
        done, calls = self.land([pr(rollup=[run_check('a'), run_check('All Checks Pass')]),
                                 pr(state='MERGED', sha='abc123')])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines()[-1], 'MERGED o/r#7 abc123')
        self.assertIn('pr merge 7 --rebase --match-head-commit h1 --repo o/r', calls)

    def test_it_waits_for_pending_checks(self):
        done, calls = self.land([pr(rollup=[run_check('a', status='IN_PROGRESS', conclusion='')]),
                                 pr(rollup=[run_check('a')]), pr(state='MERGED', sha='s1')])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.merged(calls))

    def test_a_flaky_failure_is_rerun_then_merged(self):
        for job, aggregate in [('Repository Guards', 'All Checks Pass'), ('Molecule', 'All Molecule Checks Pass')]:
            with self.subTest(aggregate=aggregate):
                bad = pr(rollup=[run_check(name, conclusion='FAILURE', run='555') for name in (job, aggregate)])
                green = pr(rollup=[run_check(name, run='555') for name in (job, aggregate)])
                done, calls = self.land([bad, green, pr(state='MERGED', sha='s2')], required=[aggregate])
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn('run rerun 555 --failed --repo o/r', calls)
                self.assertTrue(self.merged(calls))

    def test_a_failure_in_a_run_that_a_newer_one_replaced_does_not_count(self):
        # a PR closed and reopened: GitHub keeps the checks of both runs on the commit
        rollup = [run_check('Node Lint', conclusion='FAILURE', run='100'), run_check('Node Lint', run='200')]
        old, new = workflow_run(100, 'h1', status='completed'), workflow_run(200, 'h1', status='completed')
        done, calls = self.land([pr(rollup=rollup), pr(state='MERGED', sha='s3')], runs=[old, new])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.merged(calls))
        # still to come, not failed: the newer run has not reported this job yet
        done, calls = self.land([pr(rollup=rollup)], '--timeout', '0', runs=[old, dict(new, status='in_progress')])
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertFalse(self.merged(calls))
        # the newer run ended badly before its job showed in the rollup: the old failure stands, nothing is merged
        for conclusion in ('failure', 'cancelled', 'startup_failure'):
            done, calls = self.land([pr(rollup=rollup[:1])], runs=[old, dict(new, conclusion=conclusion)])
            self.assertEqual(done.returncode, 1, conclusion + done.stdout + done.stderr)
            self.assertFalse(self.merged(calls))
        # the newer run failed in another job: the old run's failure of a job it passed there is not shown, nor rerun
        other = run_check('Molecule', conclusion='FAILURE', run='200')
        done, calls = self.land([pr(rollup=rollup + [other])], '--reruns', '0', runs=[old, dict(new, conclusion='failure')])
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn('Node Lint', done.stdout)
        # a rerun goes to the newer run only: the replaced run's failure of the same job is neither shown nor rerun
        both = [run_check('Molecule', conclusion='FAILURE', run='100'), run_check('Molecule', conclusion='FAILURE', run='200')]
        done, calls = self.land([pr(rollup=both)], '--reruns', '1', runs=[old, dict(new, conclusion='failure')])
        self.assertIn('run rerun 200 --failed --repo o/r', calls)
        self.assertNotIn('run rerun 100 --failed --repo o/r', calls)
        # a run by hand skips what only a pull request's run checks, and another workflow checks other things
        for other in ({'event': 'workflow_dispatch'}, {'workflow_id': 2}):
            done, calls = self.land([pr(rollup=rollup)], runs=[old, dict(new, **other)])
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertFalse(self.merged(calls))

    def test_newer_pr_run_waits_even_with_no_link_or_multiple_links(self):
        old = workflow_run(100, 'h1', status='completed')
        new = workflow_run(200, 'h1', status='in_progress', conclusion=None)
        for prs in ([], workflow_run(200, 'h1', pr_number=8)['pull_requests'] + new['pull_requests']):
            with self.subTest(prs=prs):
                done, calls = self.land([pr(rollup=[run_check('Lint')])], '--timeout', '0', required=['Lint'],
                                        runs=[old, dict(new, pull_requests=prs)], merge_rc=1)
                self.assertFalse(self.merged(calls))
                self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
                self.assertIn('Lint', done.stdout)

    def test_unlinked_success_cannot_displace_required_pr_result(self):
        old = workflow_run(100, 'h1', status='completed')
        push = dict(old, id=150, event='push', pull_requests=[])
        new = dict(old, id=200, pull_requests=[])
        for result in ('SKIPPED', 'NEUTRAL'):
            with self.subTest(result=result):
                jobs = [run_check('Lint', conclusion=result), run_check('Lint', run=150), run_check('Lint', run=200)]
                done, calls = self.land([pr(rollup=jobs), pr(state='MERGED', sha='abc')], '--timeout', '0',
                                        required=['Lint'], runs=[old, push, new])
                self.assertFalse(self.merged(calls))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_completed_unlinked_run_leaves_linked_success_alone(self):
        old = workflow_run(100, 'h1', status='completed')
        new = dict(old, id=200, pull_requests=[])
        for run, job, result in [(new, 'Other', 'SUCCESS'), (new, 'Lint', 'SUCCESS'),
                                 (new, 'Lint', 'FAILURE'), (dict(new, head_branch='other'), 'Lint', 'SUCCESS')]:
            with self.subTest(run=run, job=job, result=result):
                jobs = [run_check('Lint'), run_check(job, run=200, conclusion=result)]
                done, calls = self.land([pr(rollup=jobs), pr(state='MERGED', sha='abc')], '--timeout', '0',
                                        required=['Lint'], runs=[old, run])
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertTrue(self.merged(calls))

    def test_other_pr_heads_do_not_hold_required_checks_pending(self):
        old = workflow_run(100, 'h1', status='completed')
        for links in ([], old['pull_requests']):
            new = dict(workflow_run(200, 'h1'), pull_requests=links)
            for other in (dict(new, head_branch='other'), dict(new, head_repository={'id': 2})):
                with self.subTest(other=other):
                    done, calls = self.land([pr(rollup=[run_check('Lint')]), pr(state='MERGED', sha='abc')],
                                            '--timeout', '0', required=['Lint'], runs=[old, other])
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                    self.assertTrue(self.merged(calls))

    def test_fork_pr_checks_match_the_fork_repository(self):
        view = dict(pr(rollup=[run_check('Lint')]), isCrossRepository=True, headRepository={'id': 'fork'})
        old = dict(workflow_run(100, 'h1', status='completed'), head_repository={'id': 2, 'node_id': 'fork'})
        other = dict(workflow_run(200, 'h1'), head_repository={'id': 3, 'node_id': 'other'}, pull_requests=[])
        done, _ = self.land([view], '--no-merge', '--timeout', '0', required=['Lint'], runs=[old, other])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_multiple_links_can_replace_required_result(self):
        old = workflow_run(100, 'h1', status='completed')
        links = old['pull_requests'] + workflow_run(200, 'h1', pr_number=8)['pull_requests']
        jobs = [run_check('Lint', conclusion='SKIPPED'), run_check('Lint', run=200)]
        done, _ = self.land([pr(rollup=jobs)], '--no-merge', '--timeout', '0', required=['Lint'],
                            runs=[old, dict(old, id=200, pull_requests=links)])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_success_on_another_base_cannot_replace_skipped_lint(self):
        runs = [workflow_run(100, 'h1', status='completed'), workflow_run(200, 'h1', status='completed', base='release')]
        jobs = [run_check('Lint', conclusion='SKIPPED'), run_check('Lint', run='200')]
        done, calls = self.land([pr(rollup=jobs)], '--timeout', '0', required=['Lint'], runs=runs, merge_rc=1)
        self.assertFalse(self.merged(calls))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('failed: Lint', done.stdout)

    def test_required_push_on_pr_branch(self):
        push = dict(workflow_run(100, 'h1', status='completed', event='push'), pull_requests=[],
                    head_branch='topic', head_repository={'id': 1})
        green = pr(rollup=[run_check('Lint')])
        done, calls = self.land([green, pr(state='MERGED', sha='abc')], '--timeout', '0', required=['Lint'], runs=[push])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.merged(calls))
        for view, run in ((green, dict(push, head_branch='other')), (green, dict(push, head_repository={'id': 2})),
                          (dict(green, isCrossRepository=True), push)):
            with self.subTest(view=view, run=run):
                done, calls = self.land([view], '--timeout', '0', required=['Lint'], runs=[run], merge_rc=1)
                self.assertFalse(self.merged(calls))
                self.assertEqual(done.returncode, 3, done.stdout + done.stderr)

    def test_push_and_pr_runs_keep_separate_required_jobs(self):
        old = workflow_run(100, 'h1', status='completed')
        push = dict(old, id=200, event='push', pull_requests=[], head_branch='topic', head_repository={'id': 1})
        for result, job, rc in [('SKIPPED', 'Lint', 1), ('SUCCESS', 'Build', 0)]:
            with self.subTest(result=result):
                jobs = [run_check('Lint', conclusion=result), run_check(job, run='200')]
                done, calls = self.land([pr(rollup=jobs), pr(state='MERGED', sha='abc')], '--timeout', '0',
                                        required=['Lint', job], runs=[old, push])
                self.assertEqual(self.merged(calls), rc == 0)
                self.assertEqual(done.returncode, rc, done.stdout + done.stderr)

    def test_required_job_waits_for_either_event_regardless_of_run_id(self):
        pr_run = workflow_run(200, 'h1', status='completed')
        push = dict(pr_run, event='push', pull_requests=[], head_branch='topic', head_repository={'id': 1})
        for green, waiting in [(push, pr_run), (pr_run, push)]:
            for active in (dict(waiting, id=100), dict(waiting, id=300)):
                with self.subTest(event=active['event'], run=active['id']):
                    jobs = [run_check('Lint', run=200)]
                    queued_run = dict(active, status='queued', conclusion=None)
                    skipped = run_check('Lint', run=active['id'], conclusion='SKIPPED')
                    final = dict(pr(rollup=jobs + [skipped]), changes={'runs': [green, active]})
                    done, calls = self.land([pr(rollup=jobs), final], required=['Lint'], runs=[green, queued_run], merge_rc=1)
                    self.assertFalse(self.merged(calls))
                    self.assertIn('waiting for: Lint', done.stdout)
                    self.assertIn('failed: Lint', done.stdout)
                    self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_only_ignored_checks_leave_the_rollup_empty(self):
        old = workflow_run(100, 'h1', status='completed')
        queued_run = workflow_run(200, 'h1', workflow=2)
        views = [pr(rollup=[run_check('Lint')]), pr(state='MERGED', sha='abc')]
        for runs in ([workflow_run(100, 'h1', pr_number=8, status='completed'), queued_run],
                     [dict(old, pull_requests=[]), queued_run],
                     [old, dict(old, id=200, conclusion='failure')]):
            with self.subTest(runs=runs):
                done, calls = self.land(views, '--timeout', '0', runs=runs)
                self.assertFalse(self.merged(calls))
                self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
                done, calls = self.land(views, '--allow-no-checks', '--timeout', '0', runs=runs)
                self.assertTrue(self.merged(calls))
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_another_pr_does_not_add_an_aggregate_requirement(self):
        runs = [workflow_run(100, 'h1', status='completed'), workflow_run(200, 'h1', pr_number=8, status='completed')]
        jobs = [run_check('Lint'), run_check('All Checks Pass', run='200')]
        done, calls = self.land([pr(rollup=jobs), pr(state='MERGED', sha='abc')], '--timeout', '0',
                                required=['Lint'], runs=runs)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.merged(calls))

    def test_unrelated_runs_neither_replace_nor_block(self):
        old = workflow_run(100, 'h1', status='completed')
        new = workflow_run(200, 'h1', status='completed')
        for other in (workflow_run(200, 'h1', pr_number=8), workflow_run(200, 'h1', base_repo=2),
                      dict(new, pull_requests=[{'number': 7}]), dict(new, event='schedule'),
                      dict(new, event='push', head_branch='other', head_repository={'id': 1})):
            with self.subTest(other=other):
                jobs = [run_check('Lint'), run_check('Lint', conclusion='FAILURE', run='200')]
                done, _ = self.land([pr(rollup=jobs)], '--no-merge', '--timeout', '0', required=['Lint'], runs=[old, other])
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_unexplained_aggregate_failure_stops_the_merge(self):
        rollup = [run_check('script-tests', conclusion='SKIPPED'), run_check('All Checks Pass', conclusion='FAILURE')]
        done, _ = self.land([pr(rollup=rollup)], '--no-merge', required=['All Checks Pass'])
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn('failed: All Checks Pass', done.stdout)

    def test_merge_needs_confirmation(self):
        for state, rc in [('OPEN', 3), ('CLOSED', 4)]:
            with self.subTest(state=state):
                done, calls = self.land([pr(rollup=[run_check('Lint')]), pr(state=state)])
                self.assertTrue(self.merged(calls))
                self.assertEqual(done.returncode, rc, done.stdout)
                self.assertNotIn('MERGED', done.stdout)

    def test_a_deterministic_failure_is_not_rerun_nor_merged(self):
        done, calls = self.land([pr(rollup=[run_check('Node Lint', conclusion='FAILURE')])])
        self.assertEqual(done.returncode, 1)
        self.assertIn('Node Lint', done.stdout)
        self.assertFalse(any(call.startswith('run rerun') for call in calls))
        self.assertFalse(self.merged(calls))

    def test_reruns_run_out(self):
        bad = pr(rollup=[run_check('Molecule (macOS)', conclusion='TIMED_OUT', run='9')])
        running = pr(rollup=[run_check('Molecule (macOS)', status='IN_PROGRESS', conclusion='', run='9')])
        done, calls = self.land([bad, running, bad, running, bad], '--reruns', '2')
        self.assertEqual(done.returncode, 1)
        self.assertEqual(sum(call.startswith('run rerun') for call in calls), 2)
        self.assertFalse(self.merged(calls))

    def test_a_conflict_stops_it(self):
        done, calls = self.land([pr(mergeable='CONFLICTING', rollup=[run_check('a')])])
        self.assertEqual(done.returncode, 2)
        self.assertFalse(self.merged(calls))

    def test_a_closed_pr_is_reported(self):
        done, _ = self.land([pr(state='CLOSED')])
        self.assertEqual(done.returncode, 4)

    def test_an_already_merged_pr_just_prints_the_sha(self):
        done, calls = self.land([pr(state='MERGED', sha='old9')])
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout.strip(), 'MERGED o/r#7 old9')
        self.assertFalse(self.merged(calls))

    def test_a_merge_of_another_head_than_the_reviewed_one_is_not_reported_as_success(self):
        done, calls = self.land([pr(state='MERGED', head='h2', sha='new1')], '--reviewed-head', 'h1', '--base', 'main')
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn('MERGED o/r', done.stdout)

    def test_an_old_aggregate_failure_waits_while_its_run_is_rerunning(self):
        stale = run_check('All Checks Pass', conclusion='FAILURE', run='555')
        running = run_check('Repository Guards', status='IN_PROGRESS', conclusion='', run='555')
        done, calls = self.land([pr(rollup=[running, stale]), pr(rollup=[run_check('Repository Guards')]),
                                 pr(state='MERGED', sha='s5')])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.merged(calls))

    def test_no_merge_only_waits(self):
        done, calls = self.land([pr(rollup=[run_check('a')])], '--no-merge')
        self.assertEqual(done.returncode, 0)
        self.assertFalse(self.merged(calls))

    def test_timeout_names_the_pending_checks(self):
        done, _ = self.land([pr(rollup=[run_check('Molecule (macOS)', status='IN_PROGRESS', conclusion='')])],
                            '--timeout', '0')
        self.assertEqual(done.returncode, 3)
        self.assertIn('Molecule (macOS)', done.stdout)

    def test_a_refused_merge_is_reported(self):
        done, _ = self.land([pr(rollup=[run_check('a')])], merge_rc=1)
        self.assertEqual(done.returncode, 1)
        self.assertIn('merge refused', done.stdout)

    def test_a_policy_refusal_waits_for_a_late_required_check(self):
        done, calls = self.land([pr(rollup=[run_check('a')]), pr(rollup=[run_check('a')]),
                                 pr(state='MERGED', sha='s4')], policy_refusals=1)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(sum(call.startswith('pr merge') for call in calls), 2)
        self.assertEqual(done.stdout.splitlines()[-1], 'MERGED o/r#7 s4')

    def test_a_policy_refusal_that_never_clears_gives_up(self):
        done, calls = self.land([pr(rollup=[run_check('a')])], policy_refusals=99)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(sum(call.startswith('pr merge') for call in calls), 11)

    def test_an_empty_rollup_is_not_green(self):
        done, calls = self.land([pr(rollup=[]), pr(rollup=[run_check('a')]), pr(state='MERGED', sha='s3')])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn('pr merge', ' '.join(calls[:1]))
        self.assertEqual(sum('statusCheckRollup' in call for call in calls), 2)

    def test_a_required_check_not_yet_registered_is_waited_for(self):
        # right after a push only the link check has registered; the main workflow is still queued
        done, calls = self.land([pr(rollup=[run_check('Check Markdown Links')]),
                                 pr(rollup=[run_check('Check Markdown Links'), run_check('All Checks Pass')]),
                                 pr(state='MERGED', sha='s5')], required=['All Checks Pass', 'Check Markdown Links'])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        merge = next(i for i, call in enumerate(calls) if call.startswith('pr merge'))
        self.assertEqual(sum(call.startswith('pr view') for call in calls[:merge]), 3)
        for field in ('baseRefName', 'headRefOid', 'statusCheckRollup', 'mergeStateStatus'):
            self.assertIn(field, calls[merge - 1])
        self.assertEqual(sum('/protection/required_status_checks' in call for call in calls), 2)
        self.assertIn('api repos/o/r/branches/main/protection/required_status_checks --jq .contexts[]', calls)

    def test_a_failed_required_check_lookup_is_retried_not_skipped(self):
        done, calls = self.land([pr(rollup=[run_check('Check Markdown Links')]),
                                 pr(rollup=[run_check('Check Markdown Links')]),
                                 pr(rollup=[run_check('Check Markdown Links'), run_check('All Checks Pass')]),
                                 pr(state='MERGED', sha='s6')], required=['All Checks Pass'], api_errors=1)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        merge = next(i for i, call in enumerate(calls) if call.startswith('pr merge'))
        self.assertEqual(sum(call.startswith('pr view') for call in calls[:merge]), 4)
        self.assertEqual(sum('/protection/required_status_checks' in call for call in calls), 3)

    def test_a_required_check_that_never_shows_times_out(self):
        done, calls = self.land([pr(rollup=[run_check('a')])], '--timeout', '0', required=['All Checks Pass'])
        self.assertEqual(done.returncode, 3)
        self.assertIn('All Checks Pass', done.stdout)
        self.assertFalse(self.merged(calls))

    def test_a_required_check_needs_its_own_success_in_a_replacement_run(self):
        rollup = [run_check('Lint', conclusion='SKIPPED', run='100'), run_check('Other', run='200')]
        runs = [workflow_run(run, 'h1', status='completed') for run in (100, 200)]
        done, calls = self.land([pr(rollup=rollup), pr(state='MERGED', sha='unexpected')], required=['Lint'], runs=runs)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertFalse(self.merged(calls))

    def test_required_checks_that_cannot_be_read_prevent_merging(self):
        done, calls = self.land([pr(rollup=[run_check('a')])] * 3 + [pr(state='MERGED', sha='s7')], api_errors=99)
        self.assertFalse(self.merged(calls))
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertEqual(sum('/protection/required_status_checks' in call for call in calls), 3)
        self.assertIn('cannot read the required checks', done.stdout)

    def test_failed_aggregate_blocks_merge(self):
        done, calls = self.land([pr(rollup=[run_check('All Checks Pass', conclusion='FAILURE')]), pr(state='MERGED')])
        self.assertIn('All Checks Pass', done.stdout)
        self.assertFalse(self.merged(calls))

    def test_required_checks_and_aggregates_need_a_success_conclusion(self):
        for name, required in [('Lint', ['Lint']), ('All Checks Pass', ['All Checks Pass']),
                               ('All Molecule Checks Pass', [])]:
            for conclusion in ('SKIPPED', 'NEUTRAL', 'STALE', None, ''):
                with self.subTest(name=name, conclusion=conclusion):
                    rollup = [run_check('Another Check'), run_check(name, conclusion=conclusion)]
                    done, calls = self.land([pr(rollup=rollup), pr(state='MERGED', sha='unexpected')], required=required)
                    self.assertFalse(self.merged(calls), calls)
                    self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                    self.assertIn(name, done.stdout)

    def test_docs_only_pr_passes_with_skipped_optional_jobs(self):
        required = ['All Checks Pass', 'All Molecule Checks Pass', 'Check Markdown Links']
        rollup = [run_check(name) for name in required] + [run_check('Molecule', conclusion='SKIPPED'),
                                                          run_check('Create Issue on Failure', conclusion='SKIPPED')]
        done, calls = self.land([pr(rollup=rollup), pr(state='MERGED', sha='docs')], required=required, app=15368)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.merged(calls))

    def test_merge_requires_reviewed_head(self):
        done = subprocess.run([sys.executable, '-I', '-B', str(LAND), '7', '--base', 'main'],
                              env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn('--reviewed-head', done.stderr)

    def test_merge_requires_reviewed_base(self):
        green = pr(base='release', rollup=[run_check('Lint')])
        done, calls = self.land([green, pr(base='release', state='MERGED')], '--reviewed-head', 'h1')
        self.assertFalse(self.merged(calls), calls)
        self.assertEqual(done.returncode, 2)
        self.assertIn('--base', done.stderr)

    def test_reviewed_head_must_still_match(self):
        done, calls = self.land([pr(rollup=[queued('a')]), pr(head='h2', rollup=[run_check('a')]), pr(state='MERGED')])
        self.assertIn('review', done.stdout)
        self.assertFalse(self.merged(calls))

    def test_base_change_while_waiting_stops_merge(self):
        done, calls = self.land([pr(rollup=[queued('Lint')]), pr(base='release', rollup=[run_check('Lint')]),
                                 pr(base='release', state='MERGED')], required=['Lint'])
        self.assertFalse(self.merged(calls), calls)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('main', done.stderr)
        self.assertIn('release', done.stderr)

    def test_base_is_rechecked_immediately_before_merging(self):
        done, calls = self.land([pr(base='release', rollup=[run_check('Lint')])], initial=pr())
        self.assertFalse(self.merged(calls), calls)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('release', done.stderr)

    def test_base_can_be_pinned_to_the_branch_seen_at_review(self):
        green = pr(base='release', rollup=[run_check('Lint')])
        done, calls = self.land([green], '--base', 'main', required=['Lint'])
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('release', done.stderr)
        self.assertFalse(self.merged(calls))
        done, calls = self.land([green, pr(base='release', state='MERGED')], '--base', 'release', required=['Lint'])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self.merged(calls))
        self.assertIn('api repos/o/r/branches/release/protection/required_status_checks --jq .contexts[]', calls)

    def test_squash_checked_pr(self):
        done, calls = self.land([pr(rollup=[run_check('a')]), pr(state='MERGED', sha='s')], '--method', 'squash')
        self.assertIn('pr merge 7 --squash --match-head-commit h1 --repo o/r', calls)

    def test_unknown_mergeability_waits(self):
        done, calls = self.land([pr(mergeable='UNKNOWN', rollup=[run_check('a')]), pr(rollup=[run_check('a')]),
                                 pr(state='MERGED', sha='s4')])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        views = [call for call in calls if not call.startswith('api ')]
        self.assertEqual(views[0].split()[1], 'view')
        self.assertEqual(views[1].split()[1], 'view')

    def test_a_stale_failure_after_a_rerun_does_not_use_up_the_reruns(self):
        bad = pr(rollup=[run_check('Repository Guards', conclusion='FAILURE', run='5')])
        done, calls = self.land([bad, bad, bad, pr(rollup=[run_check('Repository Guards')]),
                                 pr(state='MERGED', sha='s5')])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(sum(call.startswith('run rerun') for call in calls), 1)

    def test_a_hard_failure_does_not_wait_for_pending_checks(self):
        done, calls = self.land([pr(rollup=[run_check('Node Lint', conclusion='FAILURE'),
                                            run_check('Molecule (macOS)', status='IN_PROGRESS', conclusion='')])])
        self.assertEqual(done.returncode, 1)
        self.assertFalse(self.merged(calls))

    def test_commit_statuses_count_too(self):
        status = {'context': 'ci/legacy', 'state': 'FAILURE', 'targetUrl': ''}
        done, calls = self.land([pr(rollup=[status])])
        self.assertEqual(done.returncode, 1)
        self.assertFalse(self.merged(calls))

    def test_progress_reaches_a_pipe_before_it_exits(self):
        self.state.write_text(json.dumps({'views': [pr(rollup=[queued('a')])], 'calls': [],
                                          'runs': [workflow_run(100, 'h1')]}))
        cmd = [sys.executable, '-I', '-B', str(LAND), '7', '--no-merge', '--poll', '60', '--repo', 'o/r']
        with subprocess.Popen(cmd, env=self.env, stdout=subprocess.PIPE) as proc:
            try:  # read while it sleeps between looks: a buffered line would be lost when it is killed
                ready = select.select([proc.stdout], [], [], 30)[0]
                line = os.read(proc.stdout.fileno(), 100) if ready else b''
            finally:
                proc.kill()
        self.assertEqual(line, b'waiting for: a (queued)\n')

    def test_it_prints_what_it_waits_for_once_and_marks_the_queued_jobs(self):
        waiting = pr(rollup=[queued('Molecule (macOS)'), run_check('Node Lint', status='IN_PROGRESS', conclusion='')])
        done, _ = self.land([waiting, waiting, pr(rollup=[run_check('a')]), pr(state='MERGED', sha='s8')])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([line for line in done.stdout.splitlines() if line.startswith('waiting')],
                         ['waiting for: Molecule (macOS) (queued), Node Lint'])

    def test_a_queued_job_is_waited_for_not_rerun(self):
        rollup = [queued('Molecule (macOS)'), run_check('Repository Guards', conclusion='FAILURE', run='5')]
        done, calls = self.land([pr(rollup=rollup)], '--timeout', '0')
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertFalse(any(call.startswith('run ') for call in calls))

    def cancelled(self, runs, *extra, **state):
        runs = runs + [workflow_run(100, 'h2', workflow=3, status='completed')]
        waiting = pr(head='h2', rollup=[queued('Molecule (macOS)')])
        done, calls = self.land([waiting, waiting, pr(head='h2', rollup=[run_check('a')]), pr(state='MERGED', head='h2', sha='s9')],
                                *extra, runs=runs, **state)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return [call.split()[2] for call in calls if call.startswith('run cancel')]

    def test_a_superseded_run_of_this_pr_is_cancelled_once(self):
        self.assertEqual(self.cancelled([workflow_run(20, 'h2'), workflow_run(10, 'h1')]), ['10'])

    def test_no_other_run_is_cancelled(self):
        runs = [workflow_run(20, 'h2'),
                workflow_run(9, 'h1', pr_number=8),  # another PR
                workflow_run(8, 'h1', base_repo=2),  # the same number on another repository (GitHub lists those too)
                workflow_run(10, 'h1', status='completed'),
                workflow_run(11, 'h1', workflow=2),  # the current head has no newer run of that workflow
                workflow_run(30, 'h3')]  # newer than the current head's: a push the PR does not show yet
        self.assertEqual(self.cancelled(runs), [])

    def test_the_head_is_read_after_the_runs_are_listed(self):
        # a push between the last look and the listing: what was the head is superseded, the new head stays
        runs = [workflow_run(30, 'h3'), workflow_run(20, 'h2')]
        self.assertEqual(self.cancelled(runs, head_now='h3'), ['20'])

    def test_no_merge_cancels_nothing(self):
        waiting = pr(head='h2', rollup=[queued('a')])
        done, calls = self.land([waiting, pr(head='h2', rollup=[run_check('a')])], '--no-merge',
                                runs=[workflow_run(20, 'h2'), workflow_run(10, 'h1'), workflow_run(100, 'h2', workflow=3)])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(any(call.startswith('run cancel') for call in calls))


if __name__ == '__main__':
    unittest.main()
