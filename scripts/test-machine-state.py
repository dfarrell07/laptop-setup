#!/usr/bin/env python3
"""Machine state classification, on-disk format, and rollout integration."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location('machine_state', ROOT / 'scripts/machine-state.py')
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)
host = state.host_probes


class ClassificationTests(unittest.TestCase):
    def test_signals(self):
        # Include unmapped, partly missing and root-only checks with and without an apply.
        cases = [
            (False, [],             'UNKNOWN', 'no no-root check'),
            (False, ['PASS'],       'APPLIED', 'inferred from checks (no apply stamp)'),
            (False, ['FAIL'],       'PENDING', 'failed checks'),
            (False, ['WARN'],       'PENDING', 'warning checks'),
            (False, ['UNKNOWN'],    'UNKNOWN', 'unavailable'),
            (False, ['ROOT-UNKNOWN'], 'UNKNOWN', 'sudo scripts/smoke-test.sh --system-only --only c0'),
            (False, ['PASS', 'UNKNOWN'], 'UNKNOWN', 'unavailable'),
            (False, ['PASS', 'ROOT-UNKNOWN'], 'UNKNOWN', '--only c1'),
            (False, ['PASS', 'FAIL', 'ROOT-UNKNOWN'], 'PENDING', 'failed checks'),
            (False, ['UNKNOWN', 'ROOT-UNKNOWN'], 'UNKNOWN', 'make plan'),
            (True, [],              'UNKNOWN', 'last applied'),
            (True, ['PASS'],        'APPLIED', 'checks passed'),
            (True, ['FAIL'],        'DIRTY', 'failed checks'),
            (True, ['WARN'],        'DIRTY', 'warning checks'),
            (True, ['UNKNOWN'],     'UNKNOWN', 'unavailable'),
            (True, ['ROOT-UNKNOWN'], 'UNKNOWN', 'last applied'),
            (True, ['PASS', 'ROOT-UNKNOWN', 'ROOT-UNKNOWN'], 'APPLIED', '2 checks need root'),
            (True, ['UNKNOWN', 'ROOT-UNKNOWN'], 'UNKNOWN', 'unavailable'),
            (True, ['PASS', 'UNKNOWN', 'FAIL', 'WARN'], 'DIRTY', 'warning checks'),
        ]
        for stamped, statuses, expected, reason in cases:
            with self.subTest(stamped=stamped, statuses=statuses):
                checks = {f'c{i}': dict(status=status, detail='') for i, status in enumerate(statuses)}
                stamp = {'last_success': {'time': '2026-01-01T00:00:00Z', 'sha': '12345678'}} if stamped else None
                actual, evidence, command = state.classify('sys_mounts', stamp, checks, [], False)
                self.assertEqual(actual, expected)
                self.assertIn(reason, evidence)
                if actual in ('PENDING', 'DIRTY'):
                    self.assertEqual(command, 'make plan CHUNK=sys_mounts then make apply CHUNK=sys_mounts')
                else:
                    self.assertEqual(bool(command), actual == 'UNKNOWN')

    def test_smoke_fixture(self):
        details = ('requires root', 'needs root (see docs)', 'Re-run as root', 'unreadable: re-run with sudo',
                   'skipped — /etc/sudoers.d/ is mode 0440 (run with sudo for full check)',
                   'root-owned config missing', 're-run as rootless user')
        rows = [dict(name=str(i), status='WARN', detail=d) for i, d in enumerate(details)]
        rows += [dict(name=s.lower(), status=s, detail='needs root') for s in ('PASS', 'FAIL', 'SKIP')]
        proc = subprocess.CompletedProcess([], 1, json.dumps({'results': rows}))
        with mock.patch.object(state, 'run_group', return_value=proc) as run:
            names = [r['name'] for r in rows]
            statuses = state.smoke_checks(state.smoke_results(ROOT, names))
        self.assertEqual([c['status'] for c in statuses.values()], ['ROOT-UNKNOWN'] * 5 + ['WARN'] * 2 + ['PASS', 'ROOT-UNKNOWN', 'UNKNOWN'])
        self.assertEqual(run.call_args.args[0], [str(ROOT / 'scripts/smoke-test.sh'), '--json',
                                                 '--only', ','.join(names)])
        for code, output in [(2, '{}'), (0, 'unparseable')]:
            with self.subTest(code=code), mock.patch.object(state, 'run_group',
                    return_value=subprocess.CompletedProcess([], code, output)), self.assertRaises((ValueError, state.StateError)):
                state.smoke_results(ROOT, ['x'])

    def test_run_group_returns_the_output(self):
        handlers = [signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)]
        proc = state.run_group(['sh', '-c', 'cat; echo out; echo err >&2; exit 1'], 10)  # stdin is empty, not ours
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (1, 'out\n', 'err\n'))
        self.assertEqual([signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)], handlers)

    def test_smoke_timeout_stops_the_whole_run(self):
        # A timed-out smoke run must not leave its children running, nor wait on them for the pipe to close
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'scripts').mkdir()
            script = root / 'scripts/smoke-test.sh'
            script.write_text('#!/bin/sh\nsleep 60 &\necho $! > "$1.pid"\nwait\n'.replace('$1', directory + '/child'))
            script.chmod(0o755)
            started = time.monotonic()
            with mock.patch.object(state, 'SMOKE_TIMEOUT', 1), self.assertRaises(subprocess.TimeoutExpired):
                state.smoke_results(root, ['x'])
            self.assertLess(time.monotonic() - started, 15)
            pid = int((root / 'child.pid').read_text())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, 9)
                self.fail('the smoke run left its child running')

    def test_group_term_reaches_the_smoke_run(self):
        # The auto-apply job stops its work with a TERM to the process group; the smoke run's own group must stop too
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'smoke.sh'
            script.write_text(f'#!/bin/sh\nsleep 60 &\necho $! > {directory}/child.pid\nwait\n')
            script.chmod(0o755)
            caller = ('import importlib.util, sys\n'
                      'spec = importlib.util.spec_from_file_location("s", sys.argv[1])\n'
                      's = importlib.util.module_from_spec(spec); spec.loader.exec_module(s)\n'
                      's.run_group([sys.argv[2]], 60)\n')
            proc = subprocess.Popen([sys.executable, '-I', '-c', caller, str(ROOT / 'scripts/machine-state.py'),
                                     str(script)], start_new_session=True)
            self.addCleanup(lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL))
            pid_file = Path(directory) / 'child.pid'
            deadline = time.monotonic() + 10
            while not pid_file.exists() or not pid_file.read_text().strip():
                self.assertLess(time.monotonic(), deadline, 'the smoke run did not start')
                time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=10), 128 + signal.SIGTERM)
            pid = int(pid_file.read_text())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
                self.fail('a TERM to the caller left the smoke run going')

    def test_login_checks_remain_evidence_in_one_normal_smoke_run(self):
        catalog = {'dotfiles': {'verify': ['git-token-guard']},
                   'drive_sync': {'verify': ['drive-sync-auth', 'drive-sync-push', 'git-token-guard']}}
        names = ['git-token-guard', 'drive-sync-auth', 'drive-sync-push']
        payload = {'results': [dict(name=name, status='PASS', detail='') for name in names]}
        proc = subprocess.CompletedProcess([], 0, json.dumps(payload))
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(state.rollout, 'host_is_linux', return_value=True), \
                mock.patch.object(state, 'run_group', return_value=proc) as run:
            rows = state.chunk_rows(ROOT, Path(directory), catalog, list(catalog), 'abc', None, state.utc_now(), False)
        run.assert_called_once_with([str(ROOT / 'scripts/smoke-test.sh'), '--json', '--only', ','.join(names)],
                                    state.SMOKE_TIMEOUT)
        self.assertEqual([row['state'] for row in rows], ['APPLIED', 'APPLIED'])
        self.assertTrue(all(check['status'] == 'PASS' for row in rows for check in row['checks'].values()))

    def test_off_na_scope_and_missing_in_full_report(self):
        entry = {'verify': ['shared']}
        catalog = {'off': entry, 'na': {'linux_only': True, 'verify': ['linux']}, 'a': entry,
                   'b': {'verify': ['shared'], 'verify_macos': ['mac'], 'paths': []}}
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(state.rollout, 'host_is_linux', return_value=False), \
                mock.patch.object(state, 'smoke_results', return_value={'results': [{'name': 'shared', 'status': 'PASS'}]}) as smoke:
            rows = state.chunk_rows(ROOT, Path(directory), catalog, ['na', 'a', 'b'], 'abc', None, 'now', False)
        smoke.assert_called_once()
        self.assertEqual(list(smoke.call_args.args[1]), ['shared', 'mac'])
        self.assertEqual([r['state'] for r in rows], ['OFF', 'N/A', 'APPLIED', 'APPLIED'])
        self.assertEqual({n: c['status'] for n, c in rows[-1]['checks'].items()}, {'shared': 'PASS', 'mac': 'N/A'})
        self.assertIn('APPLIED (inferred from checks)', state.text_row(rows[2]))
        self.assertTrue(rows[2]['inferred'])
        self.assertTrue(all(r['next'] == '' for r in rows[:3]))

    def test_next_apply_uses_per_os_sudo_requirement(self):
        catalog = {'user': {'sudo': False, 'verify': ['check']},
                   'mixed': {'sudo': True, 'sudo_macos': False, 'verify': ['check']},
                   'root': {'sudo': True, 'verify': ['check']}}
        payload = {'results': [dict(name='check', status='FAIL', detail='missing')]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(state, 'smoke_results', return_value=payload):
            for linux in (False, True):
                with self.subTest(linux=linux), mock.patch.object(state.rollout, 'host_is_linux', return_value=linux):
                    rows = state.chunk_rows(ROOT, Path(tmp), catalog, list(catalog), 'abc', None, state.utc_now(), False)
                    for row in rows:
                        suffix = ' NOSUDO=1' if row['name'] == 'user' or (row['name'] == 'mixed' and not linux) else ''
                        with self.subTest(chunk=row['name']):
                            self.assertEqual(row['next'], f"make plan CHUNK={row['name']} then make apply CHUNK={row['name']}" + suffix)

    def test_linux_only_is_na_even_when_disabled_on_macos(self):
        catalog = {'enabled': {'linux_only': True, 'verify': ['linux']},
                   'disabled': {'linux_only': True, 'verify': ['linux']}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(state.rollout, 'host_is_linux', return_value=False), \
                mock.patch.object(state, 'smoke_results', return_value={'results': []}) as smoke:
            rows = state.chunk_rows(ROOT, Path(tmp), catalog, ['enabled'], 'abc', None, state.utc_now(), False)
        smoke.assert_called_once_with(ROOT, {})
        self.assertEqual([row['state'] for row in rows], ['N/A', 'N/A'])
        for row in rows:
            self.assertEqual(row['state'], 'N/A')
            self.assertIn('N/A (Linux-only)', state.text_row(row))
            self.assertEqual(row['next'], '')

    def test_absent_checks_are_not_proof(self):
        catalog = {'demo': {'verify': ['absent']}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(state, 'smoke_results', return_value={'results': []}):
            for linux, expected in [(False, 'N/A'), (True, 'UNKNOWN')]:
                with self.subTest(linux=linux), mock.patch.object(state.rollout, 'host_is_linux', return_value=linux):
                    row, = state.chunk_rows(ROOT, Path(tmp), catalog, ['demo'], 'abc', None, state.utc_now(), False)
                    self.assertEqual(row['state'], 'UNKNOWN')
                    self.assertEqual({n: c['status'] for n, c in row['checks'].items()}, {'absent': expected})

    def test_returned_skip_remains_unknown_on_macos(self):
        smoke = {'results': [dict(name='explicit', status='SKIP', detail='not checked')]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(state.rollout, 'host_is_linux', return_value=False), \
                mock.patch.object(state, 'smoke_results', return_value=smoke):
            row, = state.chunk_rows(ROOT, Path(tmp), {'demo': {'verify': ['absent', 'explicit']}}, ['demo'],
                                    'abc', None, state.utc_now(), False)
            self.assertEqual(row['state'], 'UNKNOWN')
            self.assertEqual({n: c['status'] for n, c in row['checks'].items()}, {'explicit': 'UNKNOWN', 'absent': 'N/A'})

    def test_na_passes_keep_details_and_cannot_infer_applied(self):
        details = ['not applicable (Tailscale not installed)', 'N/A', 'Chrome not installed', 'skipped by policy']
        payload = {'results': [dict(name=str(i), status='PASS', detail=d) for i, d in enumerate(details)]}
        checks = state.smoke_checks(payload)
        self.assertEqual([c['detail'] for c in checks.values()], details)
        self.assertTrue(all(c['status'] != 'PASS' for c in checks.values()))
        catalog = {'packages': {'verify': list(checks)}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(state.rollout, 'host_is_linux', return_value=True), \
                mock.patch.object(state, 'smoke_results', return_value=payload):
            row, = state.chunk_rows(ROOT, Path(tmp), catalog, ['packages'], 'abc', None, state.utc_now(), False)
        self.assertEqual(row['state'], 'N/A')
        self.assertFalse(row['inferred'])

    def test_fresh_fedora_with_only_na_passes_is_not_applied(self):
        catalog = {'packages': {'verify': ['tailscale-trusted-zone']},
                   'chrome': {'verify': ['chrome-profiles', 'chrome-extensions', 'chrome-policy']}}
        payload = {'results': [dict(name=n, status='PASS', detail='not applicable (not installed)')
                               for entry in catalog.values() for n in entry['verify']]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(state.rollout, 'host_is_linux', return_value=True), \
                mock.patch.object(state, 'smoke_results', return_value=payload):
            rows = state.chunk_rows(ROOT, Path(tmp), catalog, list(catalog), 'abc', None, state.utc_now(), False)
        self.assertEqual([row['state'] for row in rows], ['N/A', 'N/A'])
        self.assertTrue(all(not row['inferred'] for row in rows))

    def test_all_not_applicable_checks_are_na_with_evidence(self):
        payload = {'results': [dict(name=name, status='PASS', detail='not applicable (no drive_sync_accounts)')
                               for name in ('drive-sync-auth', 'drive-sync-push')]}
        catalog = {'drive_sync': {'verify': ['drive-sync-auth', 'drive-sync-push']}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(state.rollout, 'host_is_linux', return_value=False), \
                mock.patch.object(state, 'smoke_results', return_value=payload):
            for quick in (False, True):
                with self.subTest(quick=quick):
                    rows = state.chunk_rows(ROOT, Path(tmp), catalog, list(catalog), 'abc', None, state.utc_now(), quick)
                    row, = rows
                    self.assertEqual(row['state'], 'N/A')
                    self.assertIn('nothing configured: not applicable (no drive_sync_accounts)', row['evidence'])
                    self.assertEqual(row['next'], '')
                    self.assertEqual(state.summary_text(rows, state.Counter(r['state'] for r in rows)), 'laptop-setup: 1 n/a')

    def test_denied_queries_are_unknown_but_negative_answers_fail(self):
        rows = [dict(name='denied', status='WARN', detail='firewalld query requires root (authorization denied)'),
                dict(name='negative', status='FAIL', detail='port 722/tcp not open in drop zone')]
        checks = state.smoke_checks({'results': rows})
        self.assertEqual(checks['denied']['status'], 'ROOT-UNKNOWN')
        self.assertEqual(checks['negative']['status'], 'FAIL')

    def test_user_authorization_warnings_remain_warnings(self):
        details = ['not authorized on this machine: owner (drive-sync auth <account>)',
                   'authorization failed', 'access denied', 'permission denied', 'NotAuthorizedException']
        checks = state.smoke_checks({'results': [dict(name=str(i), status='WARN', detail=detail)
                                                for i, detail in enumerate(details)]})
        self.assertEqual([c['status'] for c in checks.values()], ['WARN'] * len(details))
        result, _, _ = state.classify('drive_sync', None, checks, [], False)
        self.assertEqual(result, 'PENDING')

    def test_target_scopes(self):
        catalog, _ = state.selection(ROOT)
        names = list(catalog)
        def select(target, enabled=names, linux=True, tags=(), skipped=()):
            return state.targets_for(target, [], catalog, enabled, linux, set(tags), set(skipped))
        for target in ('all', 'update', 'offline'):
            self.assertEqual(select(target), names)
            self.assertEqual(select(target, ['packages', 'agents']), ['packages', 'agents'])
        self.assertEqual(set(select('minimal', tags=['common', 'ssh', 'dotfiles', 'git_repos'], skipped=['become'])), {'ssh_client', 'ssh_authorized_keys', 'dotfiles', 'repos'})
        self.assertEqual(select('desktop', linux=False, tags=['desktop']), ['desktop', 'chrome'])
        self.assertEqual(select('system', tags=['system']), [n for n in names if n.startswith('sys_')])
        self.assertEqual(select('system', linux=False, tags=['system']), [])
        self.assertEqual(select('ssh', ['ssh_client'], tags=['ssh']), ['ssh_client'])
        self.assertEqual(select('ssh', tags=['ssh'], skipped=['ssh_authorized_keys']), ['ssh_client'])
        self.assertEqual(select('system', tags=['system'], skipped=['become']), [])
        self.assertNotIn('repos', select('all', skipped=['repos']))
        with self.assertRaises(state.rollout.RolloutError):
            state.targets_for('apply', ['invalid'], catalog, names, True, set(), set())

    def test_root_refusal_precedes_access(self):
        with mock.patch.object(os, 'geteuid', return_value=0), mock.patch.object(state, 'state_dir') as directory, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            for args in (['report'], ['summary'], ['stamp', '--target', 'all', '--exit-code', '0']):
                self.assertEqual(state.main(args), 2)
        directory.assert_not_called()
        self.assertIn('own user', stderr.getvalue())


class StateFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'checkout'
        self.directory = Path(self.tmp.name) / 'state/laptop-setup'
        linux = mock.patch.object(state.rollout, 'host_is_linux', return_value=True)  # checks read as on Linux whatever runs the test
        linux.start()
        self.addCleanup(linux.stop)
        # the fixture chunk selects no real vault field: a chunk marked secrets needs the key here unless a test says not
        self.key = mock.patch.object(state.rollout, 'needs_key', side_effect=lambda catalog, enabled, name, *a: bool(
            catalog[name].get('secrets', False)))
        self.key.start()
        self.addCleanup(self.key.stop)
        registry = self.root / 'group_vars/all'
        registry.mkdir(parents=True)
        self.registry = registry / 'rollout.yml'
        self.registry.write_text('rollout_catalog:\n  demo: {desc: Demo, risk: low, paths: [owned/**], verify: [one]}\n')
        env = mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                              PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])
        env.start()
        self.addCleanup(env.stop)
        self.cmd('init', '-q')
        self.cmd('config', 'user.name', 'Fixture')
        self.cmd('config', 'user.email', 'fixture@example.invalid')
        self.cmd('config', 'core.hooksPath', os.devnull)
        self.commit()
        self.sha = state.head(self.root)

    def cmd(self, *args):
        subprocess.run(['git', *args], cwd=self.root, check=True, capture_output=True)

    def commit(self):
        self.cmd('add', '.')
        self.cmd('commit', '-qm', 'fixture')

    def stamp(self, rc=0):
        state.write_stamps(self.root, self.directory, 'apply', rc, ['demo'])
        return state.read_json(self.directory / 'applied/demo.json')

    def report(self, quick=True, checks=None):
        with mock.patch.object(state, 'smoke_results', return_value={'results': [dict(name=n, status=s) for n, s in (checks or {}).items()]}) as smoke, \
                mock.patch.object(host, 'host_notes', return_value=[]) as notes:
            report = state.report(self.root, self.directory, quick)
            if quick:
                smoke.assert_not_called()
            notes.assert_called_once()
            return report

    def test_quick_stamp_and_private_files(self):
        unknown = self.report()
        self.assertEqual(unknown['chunks'][0]['state'], 'UNKNOWN')
        self.assertEqual(unknown['chunks'][0]['evidence'], 'not checked (quick)')
        with mock.patch.dict(os.environ, NOSUDO='1'):
            stamp = self.stamp()
        attempt = stamp['last_success']
        self.assertEqual(attempt, stamp['last_attempt'])
        self.assertTrue(attempt['nosudo'])
        self.assertEqual(attempt['sha'], self.sha)
        self.assertIsNone(attempt['config_sha256'])
        self.assertFalse(attempt['dirty_tree'])
        (self.root / 'untracked').touch()
        result = self.report()
        self.assertEqual((result['schema'], result['mode']), (1, 'quick'))
        self.assertTrue(result['repo']['dirty_tree'])
        self.assertEqual(result['counts']['UNKNOWN'], 1)
        self.assertEqual(state.read_json(self.directory / 'state.json'), result)
        row = result['chunks'][0]
        self.assertTrue(row['root_pending'])
        self.assertFalse(row['inferred'])
        self.assertIn('root tasks pending (no complete apply with root yet: the last ones ran without it or failed, or ran at a commit this checkout no longer has)',
                      row['evidence'])
        self.assertIn('UNKNOWN (root tasks pending)', state.text_row(row))
        self.assertIn('UNKNOWN (root tasks pending)', (self.directory / 'state.md').read_text())
        for path in (self.directory, self.directory / 'applied'):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        for path in ('state.json', 'state.md', 'applied/demo.json'):
            self.assertEqual(stat.S_IMODE((self.directory / path).stat().st_mode), 0o600)
        with mock.patch.dict(os.environ, NOSUDO='0'):
            self.stamp()
        self.assertFalse(self.report(False, {'one': 'PASS'})['chunks'][0]['root_pending'])

    def test_a_nosudo_apply_after_a_full_one_keeps_the_root_part_done(self):
        """The auto-apply and agents apply with NOSUDO=1 and NOKEY=1; that must not mark the owner's full apply as pending."""
        self.registry.write_text(self.registry.read_text().replace('risk: low,', 'risk: low, secrets: true,'))
        self.commit()
        self.stamp()
        with mock.patch.dict(os.environ, NOSUDO='1', NOKEY='1'):
            stamp = self.stamp()
        self.assertTrue(stamp['last_success']['nosudo'])
        self.assertFalse(stamp['last_root_success']['nosudo'])
        self.assertFalse(stamp['last_key_success']['nokey'])
        row = self.report(False, {'one': 'PASS'})['chunks'][0]
        self.assertFalse(row['root_pending'])
        self.assertFalse(row['secret_pending'])

    def row(self):
        return self.report(False, {'one': 'PASS'})['chunks'][0]

    def test_a_failed_apply_with_root_after_a_good_one_puts_the_root_part_back(self):
        self.stamp()
        self.assertIsNone(self.row()['root_why'])
        self.stamp(rc=1)
        self.assertEqual(self.row()['root_why'], 'never')
        with mock.patch.dict(os.environ, NOSUDO='1'):
            self.stamp(rc=1)  # a failed agent apply says nothing about the root tasks
        self.assertEqual(self.row()['root_why'], 'never')
        self.stamp()
        self.assertIsNone(self.row()['root_why'])

    def test_a_chunk_nobody_applied_yet_is_flagged_for_its_first_root_apply(self):
        row = self.row()
        self.assertTrue(row['root_unapplied'])
        self.assertEqual(row['verify_checks'], 1)  # from the catalog, not the cache
        self.assertFalse(row['root_pending'])  # unknown, not pending: owner-todo and the counts stay as they were
        self.stamp()
        self.assertFalse(self.row()['root_unapplied'])

    def test_a_chunk_whose_every_apply_failed_is_pending_not_hidden(self):
        self.stamp(rc=1)
        self.assertEqual(self.row()['root_why'], 'never')

    def test_a_stamp_rewritten_by_an_older_checkout_keeps_the_root_part_done_only_if_it_recorded_it(self):
        self.stamp()
        path = self.directory / 'applied/demo.json'
        old = state.read_json(path)
        legacy = dict(old, last_success=dict(old['last_success'], nosudo=True, nokey=True))
        for field in ('last_root_success', 'last_key_success'):
            legacy.pop(field)
        path.write_text(json.dumps(legacy))
        self.assertEqual(self.row()['root_why'], 'never')
        legacy['last_success'].pop('nosudo')  # no flag: counts as skipped, so listed rather than hidden
        path.write_text(json.dumps(legacy))
        self.assertEqual(self.row()['root_why'], 'never')

    def test_a_change_to_a_file_only_tasks_without_root_read_leaves_the_root_part_done(self):
        self.registry.write_text(self.registry.read_text().replace('paths: [owned/**]', 'paths: [owned/**], user_paths: [owned/bar/**]'))
        (self.root / 'owned/bar').mkdir(parents=True)
        (self.root / 'owned/bar/x.j2').write_text('x\n')
        self.commit()
        self.stamp()
        (self.root / 'owned/bar/x.j2').write_text('y\n')
        self.commit()
        self.assertIsNone(self.row()['root_why'])
        self.assertEqual(self.row()['state'], 'DIRTY')  # the chunk itself still wants an (agent) apply
        (self.root / 'owned/root.yml').write_text('x\n')
        self.commit()
        self.assertEqual(self.row()['root_why'], 'owned')

    def test_the_reason_tells_a_chunk_change_from_a_change_to_a_shared_file_and_a_config_change(self):
        self.stamp()
        (self.root / 'common').mkdir()
        (self.root / 'common/x.yml').write_text('x\n')
        self.commit()
        self.stamp()
        (self.root / 'common/x.yml').write_text('y\n')
        self.commit()
        self.assertEqual(self.row()['root_why'], 'shared')
        self.assertEqual(self.row()['shared_files'], {'root': ['common/x.yml'], 'key': []})
        self.registry.write_text(self.registry.read_text() + '# catalog metadata\n')
        self.commit()
        self.assertEqual(self.row()['shared_files']['root'], ['common/x.yml'])  # the catalog never counts as a shared change
        (self.root / 'owned').mkdir()
        (self.root / 'owned/file.yml').write_text('x\n')
        self.commit()
        self.assertEqual(self.row()['root_why'], 'owned')
        self.assertEqual(self.row()['shared_files'], {'root': [], 'key': []})

    def test_the_shared_file_names_are_taken_per_part_at_each_parts_own_commit(self):
        self.registry.write_text(self.registry.read_text().replace('risk: low,', 'risk: low, secrets: true,'))
        self.commit()
        (self.root / 'common').mkdir()
        (self.root / 'common/a.yml').write_text('x\n')
        self.commit()
        path = self.directory / 'applied/demo.json'
        self.stamp()
        early = state.read_json(path)['last_root_success']['sha']
        (self.root / 'common/b.yml').write_text('x\n')
        self.commit()
        self.stamp()  # root and key both applied here: only what comes later counts for both
        (self.root / 'common/c.yml').write_text('x\n')
        self.commit()
        stamp = state.read_json(path)
        stamp['last_root_success']['sha'] = early  # the root apply sits at an older commit than the key apply
        path.write_text(json.dumps(stamp))
        row = self.row()
        self.assertEqual((row['root_why'], row['key_why']), ('shared', 'shared'))
        self.assertEqual(row['shared_files'], {'root': ['common/b.yml', 'common/c.yml'], 'key': ['common/c.yml']})

    def test_a_config_change_does_not_hide_a_change_to_the_chunks_own_file(self):
        (self.root / 'config.yml').write_text('a: 1\n')  # gitignored in the real checkout: only its hash counts
        self.stamp()
        self.assertIsNone(self.row()['root_why'])
        (self.root / 'config.yml').write_text('a: 2\n')
        self.assertEqual(self.row()['root_why'], 'config')
        (self.root / 'owned').mkdir()
        (self.root / 'owned/file.yml').write_text('x\n')
        self.commit()
        self.assertEqual(self.row()['root_why'], 'owned')  # owner-todo clears 'config' for a passing chunk, never 'owned'

    def test_a_path_most_chunks_list_is_shared_not_owned_by_each_of_them(self):
        others = ''.join(f'  c{i}: {{desc: C, risk: low, paths: [common/x.yml, pre.yml], verify: [one]}}\n' for i in range(3))
        self.registry.write_text('rollout_catalog:\n  demo: {desc: Demo, risk: low, paths: [owned/**, common/x.yml, pre.yml],'
                                 ' verify: [one]}\n' + others)
        self.stamp()
        (self.root / 'common').mkdir()
        (self.root / 'common/x.yml').write_text('x\n')
        self.commit()
        self.stamp()
        (self.root / 'common/x.yml').write_text('y\n')
        (self.root / 'pre.yml').write_text('y\n')
        self.commit()
        self.assertEqual(self.row()['root_why'], 'shared')  # four chunks list both files: neither is the demo chunk's own
        (self.root / 'owned').mkdir()
        (self.root / 'owned/file.yml').write_text('x\n')
        self.commit()
        self.assertEqual(self.row()['root_why'], 'owned')

    def test_the_paths_most_chunks_list_in_the_real_catalog_are_the_shared_files_and_nothing_else(self):
        catalog = yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())['rollout_catalog']
        common = state.common_claims(catalog)
        self.assertIn('site.yml', common)
        self.assertIn('common/tasks/pre_flight_checks.yml', common)
        self.assertNotIn('default.config.yml', common)  # a tracked default changes the effective config: the chunk's own
        self.assertEqual([p for p in common if p.startswith('roles/') and p != 'roles/common/tasks/main.yml'], [])

    def test_a_run_of_part_of_the_chunk_does_not_clear_an_owner_failure(self):
        self.stamp()
        self.stamp(rc=1)
        self.assertEqual(self.row()['root_why'], 'never')
        with mock.patch.object(state, 'selected', return_value=({'demo': {}}, ['demo'], {'claude'}, set(), True)):
            state.write_stamps(self.root, self.directory, 'claude', 0, [])  # covers demo, but not as a whole chunk
        self.assertEqual(self.row()['root_why'], 'never')
        self.stamp()
        self.assertIsNone(self.row()['root_why'])

    def test_a_file_the_chunk_claims_is_owned_even_when_other_chunks_share_it(self):
        self.stamp()
        (self.root / 'site.yml').write_text('x\n')
        self.commit()
        self.assertEqual(self.row()['root_why'], 'shared')
        self.registry.write_text(self.registry.read_text().replace('paths: [owned/**]', 'paths: [owned/**, site.yml]'))
        self.commit()
        self.stamp()
        (self.root / 'site.yml').write_text('y\n')
        self.commit()
        self.assertEqual(self.row()['root_why'], 'owned')

    def owner_run(self, status):
        with mock.patch.object(state, 'smoke_results', return_value={'results': [dict(name='one', status=status, detail='d')]}), \
                mock.patch.object(host, 'host_notes', return_value=[]):
            return state.report(self.root, self.directory, True, owner=True)

    def quick_check(self):
        with mock.patch.object(state, 'smoke_results') as smoke, mock.patch.object(host, 'host_notes', return_value=[]):
            report = state.report(self.root, self.directory, True, save=False)
            smoke.assert_not_called()
        return report['chunks'][0]['checks'].get('one', {}).get('status')

    def test_the_quick_view_uses_the_owner_run_while_no_stamp_has_changed_and_not_after(self):
        self.stamp()
        self.owner_run('FAIL')
        self.assertEqual(self.quick_check(), 'FAIL')  # without owner-smoke.json this read as no result at all
        self.stamp()  # an apply since the owner run: its result no longer counts
        self.assertIsNone(self.quick_check())

    def test_a_newer_saved_smoke_run_beats_an_older_owner_run(self):
        self.stamp()
        self.owner_run('FAIL')
        cache = state.read_json(self.directory / 'owner-smoke.json')
        cache['time'] = '2026-01-01T00:00:00Z'
        state.atomic_write(self.directory / 'owner-smoke.json', json.dumps(cache))
        with mock.patch.dict(os.environ, MACHINE_STATE_SMOKE_MAX_AGE='99999999'):
            self.assertEqual(self.quick_check(), 'FAIL')  # only the owner run exists
            self.report(False, {'one': 'PASS'})  # make state afterwards: newer, so it wins over the older owner run
            self.assertEqual(self.quick_check(), 'PASS')

    def test_an_apply_after_a_saved_smoke_run_makes_that_chunk_unchecked_in_the_quick_view(self):
        self.report(False, {'one': 'PASS'})
        self.assertEqual(self.quick_check(), 'PASS')
        self.stamp()  # stamped right after the smoke run, even in the same second: the run says nothing about the chunk now
        self.assertFalse(self.report()['checks_cached'])  # nothing valid is left to read
        self.assertIsNone(self.quick_check())

    def test_an_owner_cache_that_is_not_an_object_is_a_miss(self):
        self.stamp()
        self.owner_run('PASS')
        (self.directory / 'owner-smoke.json').write_text('[]')
        self.assertIsNone(self.quick_check())
        self.assertEqual(self.owner_run('PASS')['chunks'][0]['name'], 'demo')

    def test_a_corrupt_owner_cache_or_stamp_is_a_miss_not_a_crash(self):
        self.stamp()
        self.owner_run('PASS')
        (self.directory / 'owner-smoke.json').write_text('{torn')
        self.assertIsNone(self.quick_check())
        self.assertEqual(self.owner_run('PASS')['chunks'][0]['name'], 'demo')
        (self.directory / 'applied/demo.json').write_text('{torn')
        self.assertEqual(self.owner_run('PASS')['chunks'][0]['name'], 'demo')
        self.assertIsNone(state.read_stamp(self.directory / 'applied/demo.json'))
        self.stamp()  # the next apply replaces it
        self.assertIsNotNone(state.read_stamp(self.directory / 'applied/demo.json'))

    def test_a_failed_owner_smoke_run_is_flagged(self):
        with mock.patch.object(state, 'smoke_results', side_effect=state.StateError('smoke-test.sh exited 2')), \
                mock.patch.object(host, 'host_notes', return_value=[]):
            self.assertTrue(state.report(self.root, self.directory, True, owner=True)['smoke_failed'])
        with mock.patch.object(state, 'smoke_results', return_value={'results': []}), \
                mock.patch.object(host, 'host_notes', return_value=[]):
            self.assertFalse(state.report(self.root, self.directory, True, owner=True)['smoke_failed'])

    def test_a_change_to_the_chunk_after_the_full_apply_makes_the_root_part_pending_again(self):
        self.stamp()
        with mock.patch.dict(os.environ, NOSUDO='1'):
            self.stamp()
        (self.root / 'owned').mkdir()
        (self.root / 'owned/file.yml').write_text('x\n')
        self.commit()
        with mock.patch.dict(os.environ, NOSUDO='1'):
            self.stamp()
        self.assertTrue(self.report(False, {'one': 'PASS'})['chunks'][0]['root_pending'])
        self.stamp()
        self.assertFalse(self.report(False, {'one': 'PASS'})['chunks'][0]['root_pending'])

    def test_a_failed_full_apply_does_not_count_and_old_stamps_are_read_by_their_flags(self):
        with mock.patch.dict(os.environ, NOSUDO='1'):
            self.stamp()
        self.assertIsNone(self.stamp(rc=1)['last_root_success'])
        stamp = self.stamp()
        self.assertFalse(stamp['last_root_success']['nosudo'])
        legacy = dict(stamp, last_success=dict(stamp['last_success'], nosudo=False))
        for field in ('last_root_success', 'last_key_success'):
            legacy.pop(field)
        self.assertIs(state.capability_success(legacy, 'last_root_success'), legacy['last_success'])
        legacy['last_success']['nosudo'] = True
        self.assertIsNone(state.capability_success(legacy, 'last_root_success'))
        self.assertIsNone(state.capability_success(None, 'last_root_success'))

    def test_owner_report_runs_fresh_checks_once_a_minute_and_leaves_the_saved_state_alone(self):
        self.stamp()
        saved = {'results': [dict(name='one', status='FAIL', detail='bad')]}
        with mock.patch.object(state, 'smoke_results', return_value=saved) as smoke, \
                mock.patch.object(host, 'host_notes', return_value=[]):
            first = state.report(self.root, self.directory, True, owner=True)
            state.report(self.root, self.directory, True, owner=True)
            self.assertEqual(smoke.call_count, 1)
            self.assertEqual(first['mode'], 'owner')
            self.assertEqual(first['chunks'][0]['checks']['one']['status'], 'FAIL')
            self.assertEqual(first['chunks'][0]['state'], 'DIRTY')
            self.assertFalse((self.directory / 'state.json').exists())
            self.stamp()  # an apply changes the stamp: the next look is fresh
            state.report(self.root, self.directory, True, owner=True)
            self.assertEqual(smoke.call_count, 2)

    def test_owner_report_reads_a_failed_check_run_as_unknown(self):
        for linux in (True, False):  # macOS reads a check a good run did not return as N/A, not one of a failed run
            with self.subTest(linux=linux), mock.patch.object(state.rollout, 'host_is_linux', return_value=linux), \
                    mock.patch.object(state, 'smoke_results', side_effect=state.StateError('smoke-test.sh exited 2')), \
                    mock.patch.object(host, 'host_notes', return_value=[]):
                row = state.report(self.root, self.directory, True, owner=True)['chunks'][0]
                self.assertEqual(row['checks']['one']['status'], 'UNKNOWN')

    def test_empty_toolbox_lock_is_not_dirty(self):
        """The checkout guard allows Fedora's toolbox/migrate.lock, so it must not mark an apply dirty."""
        lock = self.root / 'toolbox/migrate.lock'
        lock.parent.mkdir()
        lock.touch()
        self.assertFalse(self.stamp()['last_success']['dirty_tree'])
        self.assertFalse(self.report()['repo']['dirty_tree'])
        (self.root / 'untracked').touch()
        self.assertTrue(self.report()['repo']['dirty_tree'])
        (self.root / 'untracked').unlink()
        lock.write_text('x')
        self.assertTrue(self.report()['repo']['dirty_tree'])
        lock.write_text('')
        (lock.parent / 'other').touch()
        self.assertTrue(self.report()['repo']['dirty_tree'])

    def test_untracked_agent_state_is_not_dirty(self):
        """The checkout guard allows untracked files in .claude/, so they must not mark an apply dirty either."""
        (self.root / '.claude/skills').mkdir(parents=True)
        note = self.root / '.claude/skills/note.md'
        note.write_text('x')
        self.assertFalse(self.stamp()['last_success']['dirty_tree'])
        self.assertFalse(self.report()['repo']['dirty_tree'])
        (self.root / '.claudex').touch()
        self.assertTrue(self.report()['repo']['dirty_tree'])
        (self.root / '.claudex').unlink()
        self.cmd('add', '.claude')
        self.assertTrue(self.report()['repo']['dirty_tree'])
        # beside tracked files git lists each untracked one, and quotes a name with a space
        self.cmd('commit', '-qm', 'track agent files')
        (self.root / '.claude/a b.md').write_text('x')
        self.assertFalse(self.report()['repo']['dirty_tree'])

    def change(self, path, text, subject=None, authored=1000, committed=2000):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.cmd('add', '.')
        with mock.patch.dict(os.environ, GIT_AUTHOR_DATE=f'@{authored} +0000', GIT_COMMITTER_DATE=f'@{committed} +0000'):
            self.cmd('commit', '-qm', subject or f'{path}: {text.strip()}')

    def lacking(self, *wrapper_args):
        return state.undone_by_apply(self.root, self.directory, 'apply', ['demo'], wrapper_args)

    def applied_branch(self, path='owned/a', text='two\n', rc=0):
        """Apply a branch commit, then return to the commit it started from."""
        self.change('owned/a', 'one\n')
        self.cmd('branch', 'base')
        self.cmd('switch', '-qc', 'feature')
        self.change(path, text)
        self.stamp(rc)
        self.cmd('switch', '-q', 'base')

    def test_guard_refuses_a_checkout_without_the_applied_change(self):
        self.applied_branch()
        self.assertEqual([(name, files) for name, _, files in self.lacking()], [('demo', ['owned/a'])])
        self.change('elsewhere', 'x\n')
        self.assertTrue(self.lacking())
        self.assertEqual(self.lacking('--check'), [])
        with mock.patch.object(state, 'ROOT', self.root), mock.patch.object(state, 'state_dir', return_value=self.directory):
            argv = ['guard', '--target', 'apply', 'demo', '--wrapper-args', '--tags', 'common,demo']
            with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(state.main(argv), 3)
            self.assertIn('owned/a', err.getvalue())
            self.assertIn('ALLOW_OLDER=1', err.getvalue())
            with mock.patch.dict(os.environ, ALLOW_OLDER='1'), mock.patch('sys.stderr', new_callable=io.StringIO):
                self.assertEqual(state.main(argv), 0)

    def test_guard_refuses_a_patch_with_different_indentation(self):
        self.applied_branch('owned/settings.yml', 'parent:\n  enabled: true\n')
        self.change('owned/settings.yml', 'parent:\nenabled: true\n', 'different nesting')
        self.assertEqual([files for _, _, files in self.lacking()], [['owned/settings.yml']])

    def test_guard_checks_indentation_even_when_the_commit_metadata_matches(self):
        self.applied_branch('owned/a', '  enabled: true\n')
        self.change('owned/a', 'enabled: true\n')
        self.assertEqual([files for _, _, files in self.lacking()], [['owned/a']])

    def test_guard_accepts_the_change_after_a_rebase_merge(self):
        self.applied_branch()
        self.change('elsewhere', 'x\n')
        self.cmd('cherry-pick', 'feature')
        self.assertEqual(self.lacking(), [])
        self.change('owned/a', 'three\n')
        self.assertEqual(self.lacking(), [])

    def test_guard_accepts_the_same_content_from_an_amended_commit(self):
        self.applied_branch()
        (self.root / 'unrelated-test').write_text('added in review\n')
        self.change('owned/a', 'two\n', 'another subject', authored=1500)
        self.assertEqual(self.lacking(), [])

    def test_guard_accepts_a_later_revision_of_the_applied_commit(self):
        self.applied_branch()
        self.change('owned/a', 'two, revised\n', 'owned/a: two', committed=3000)
        self.assertEqual(self.lacking(), [])

    def test_guard_accepts_an_amended_commit_in_the_same_worktree(self):
        self.applied_branch()
        self.cmd('switch', '-q', 'feature')
        (self.root / 'owned/a').write_text('two, amended\n')
        with mock.patch.dict(os.environ, GIT_COMMITTER_DATE='@3000 +0000'):
            self.cmd('commit', '-qa', '--amend', '--no-edit')
        self.assertEqual(self.lacking(), [])

    def test_guard_refuses_an_older_revision_or_another_commit_with_that_subject(self):
        self.applied_branch()
        self.change('owned/a', 'first draft\n', 'owned/a: two', committed=1500)
        self.assertTrue(self.lacking())
        self.change('owned/a', 'unrelated\n', 'owned/a: two', authored=1700, committed=3000)
        self.assertTrue(self.lacking())

    def test_guard_counts_failed_and_partial_runs(self):
        self.applied_branch(rc=1)
        self.assertTrue(self.lacking())

    def test_guard_is_satisfied_after_a_deliberate_rollback(self):
        self.applied_branch()
        self.stamp(1)
        self.assertEqual(self.lacking(), [])

    def test_guard_refuses_when_git_cannot_merge(self):
        self.change('owned/a', 'one\n')
        self.cmd('branch', 'base')
        self.cmd('switch', '-q', '--orphan', 'unrelated')
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text('rollout_catalog:\n  demo: {desc: Demo, risk: low, paths: [owned/**], verify: [one]}\n')
        self.change('owned/a', 'two\n')
        self.stamp()
        self.cmd('switch', '-q', 'base')
        self.assertEqual([files for _, _, files in self.lacking()], [['owned/a']])

    def test_guard_ignores_changes_outside_the_chunk(self):
        self.applied_branch('elsewhere', 'x\n')
        self.assertEqual(self.lacking(), [])

    def test_a_chunk_whose_apply_reads_no_vault_field_here_has_no_secret_part(self):
        # agents on a personal profile: marked secrets, but this machine's settings select no field, so no touch
        self.registry.write_text(self.registry.read_text().replace('risk: low,', 'risk: low, secrets: true,'))
        self.commit()
        with mock.patch.dict(os.environ, NOKEY='1'):
            self.stamp()
        with mock.patch.object(state.rollout, 'needs_key', return_value=False):
            row = self.report(False, {'one': 'PASS'})['chunks'][0]
        self.assertEqual((row['key_needed'], row['secret_pending'], row['key_why']), (False, False, None))
        self.assertNotIn('secret tasks pending', row['evidence'])

    def test_a_comment_edit_to_the_default_config_is_no_change(self):
        self.registry.write_text(self.registry.read_text().replace('paths: [owned/**]', 'paths: [owned/**, default.config.yml]'))
        (self.root / 'default.config.yml').write_text('a: 1  # one\n')
        self.commit()
        self.stamp()
        (self.root / 'default.config.yml').write_text('# about a\na: 1  # still one\n')
        self.commit()
        self.assertIsNone(self.row()['root_why'])
        self.assertNotIn('changed since apply', self.row()['evidence'])
        (self.root / 'default.config.yml').write_text('a: 2\n')  # a value: a change, committed or not
        self.assertEqual(self.row()['root_why'], 'owned')
        self.assertIn('changed since apply: default.config.yml', self.row()['evidence'])
        (self.root / 'default.config.yml').write_text('a: [\n')  # unparsable: a change
        self.assertEqual(self.row()['root_why'], 'owned')
        (self.root / 'default.config.yml').write_text('a: true\n')  # equal to 1 in Python, not to Ansible: a change
        self.assertEqual(self.row()['root_why'], 'owned')
        (self.root / 'default.config.yml').write_text('a: 1.0\n')
        self.assertEqual(self.row()['root_why'], 'owned')

    def test_guard_cannot_judge_an_unknown_commit_and_says_so(self):
        stamp = self.stamp()
        stamp['last_attempt']['sha'] = 'f' * 40
        state.atomic_write(self.directory / 'applied/demo.json', json.dumps(stamp))
        with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(self.lacking(), [])
        self.assertIn('unknown to git', err.getvalue())

    def test_nokey_stamp_reports_secret_pending_and_clears_on_full_apply(self):
        self.registry.write_text(self.registry.read_text().replace('risk: low,', 'risk: low, secrets: true,'))
        self.commit()
        with mock.patch.dict(os.environ, NOKEY='1'):
            self.stamp()
        report = self.report(False, {'one': 'PASS'})
        row = report['chunks'][0]
        self.assertTrue(row['secret_pending'])
        self.assertIn('secret tasks pending (no complete apply with key yet', row['evidence'])
        self.assertTrue(row['key_needed'])
        self.assertIn('(secret tasks pending)', state.text_row(row))
        self.assertIn('with secret tasks pending', report['summary'])
        self.assertIn('generated_at', report)
        self.assertIn('head', report['repo'])
        with mock.patch.dict(os.environ, NOKEY='0'):
            self.stamp()
        self.assertFalse(self.report(False, {'one': 'PASS'})['chunks'][0]['secret_pending'])

    def test_stamp_records_nokey_from_environment_and_selector(self):
        for value, expected in [('0', False), ('1', True)]:
            with self.subTest(value=value), mock.patch.dict(os.environ, NOKEY=value):
                self.assertIs(self.stamp()['last_success']['nokey'], expected)
        with mock.patch.dict(os.environ, NOKEY='0'):
            state.write_stamps(self.root, self.directory, 'apply', 0, ['demo'], ['--skip-tags', 'secret'])
        self.assertTrue(state.read_json(self.directory / 'applied/demo.json')['last_success']['nokey'])

    def test_stamp_interface_and_covered_chunks(self):
        self.registry.write_text(self.registry.read_text() + '  other: {desc: Other, risk: low}\n')
        state.write_stamps(self.root, self.directory, 'all', 0, [])
        for name in ['demo', 'other']:
            stamp = state.read_json(self.directory / f'applied/{name}.json')
            self.assertEqual(set(stamp), {'schema', 'chunk', 'last_attempt', 'last_success', 'last_root_success', 'last_key_success',
                                    'last_root_failure', 'last_key_failure'})
            self.assertEqual((stamp['schema'], stamp['chunk']), (1, name))
            attempt = stamp['last_attempt']
            self.assertEqual(set(attempt), {'time', 'sha', 'host', 'os', 'dirty_tree', 'config_sha256',
                                           'ansible_core', 'target', 'exit_code', 'nosudo', 'nokey', 'covered'})
            self.assertRegex(attempt['time'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
            self.assertEqual(attempt['covered'], ['demo', 'other'])
            self.assertEqual(attempt, stamp['last_success'])
        original = stamp['last_success']
        state.write_stamps(self.root, self.directory, 'all', 42, [], ['site.yml', '--skip-tags', 'demo'])
        updated = state.read_json(self.directory / 'applied/other.json')
        self.assertEqual(updated['last_success'], original)
        self.assertEqual(updated['last_attempt']['covered'], ['other'])
        self.assertEqual(updated['last_attempt']['exit_code'], 42)
        self.assertEqual(state.read_json(self.directory / 'applied/demo.json')['last_attempt'], original)

    def test_legacy_success_survives_failure_with_published_fields(self):
        path = self.directory / 'applied/demo.json'
        success = self.stamp()['last_success']
        legacy = dict(success)
        legacy['hostname'] = legacy.pop('host')
        legacy.pop('covered')
        legacy['time'] = legacy['time'].replace('Z', '+00:00')
        state.atomic_write(path, json.dumps({'last_success': legacy, 'last_attempt': legacy}))
        self.assertEqual(self.stamp(1)['last_success'], success)

    def test_legacy_success_without_hostname(self):
        path = self.directory / 'applied/demo.json'
        legacy = self.stamp()['last_success']
        legacy.pop('host')
        legacy.pop('covered')
        state.atomic_write(path, json.dumps({'last_success': legacy, 'last_attempt': legacy}))
        result = self.stamp(1)
        self.assertEqual(result['last_success']['host'], 'unknown')
        self.assertEqual(result['last_attempt']['exit_code'], 1)

    def test_partial_runs_only_update_last_attempt(self):
        catalog, enabled = state.selection(ROOT)
        self.registry.write_text(yaml.safe_dump({'rollout_catalog': catalog, 'rollout_enable': 'all'}, sort_keys=False))
        cases = [('claude', ['--tags', 'common,claude'], ['agents', 'agents_swarm', 'delegate_cron']),
                 ('codex', ['--tags', 'common,codex'], ['agents']),
                 ('notes', ['--tags', 'common,notes'], ['repos']),
                 ('repos', ['--tags', 'common,git_repos'], ['repos']),
                 ('minimal', ['--tags', 'common,dotfiles,ssh,git_repos', '--skip-tags', 'become'],
                  ['dotfiles', 'ssh_client', 'ssh_authorized_keys', 'repos']),
                 ('repos-personal', ['--tags', 'common,git_repos', '-e', 'repo_category=personal',
                                     '--skip-tags', 'become'], ['repos']),
                 ('offline', ['-e', 'packages_install_binaries=false'], ['packages', 'agents', 'distrobox'])]
        cases += [(target, [], partial) for target, _, partial in cases]
        with mock.patch.object(state.rollout, 'host_is_linux', return_value=True):
            for target, args, partial in cases:
                with self.subTest(target=target):
                    for name in partial:
                        (self.directory / 'applied' / (name + '.json')).unlink(missing_ok=True)
                    state.write_stamps(self.root, self.directory, target, 0, [], args)
                    for name in partial:
                        stamp = state.read_json(self.directory / 'applied' / (name + '.json'))
                        self.assertIsNone(stamp['last_success'])
                        self.assertEqual(stamp['last_attempt']['target'], target)
                    state.write_stamps(self.root, self.directory, 'all', 0, [])
                    successes = {n: state.read_json(self.directory / 'applied' / (n + '.json'))['last_success'] for n in partial}
                    state.write_stamps(self.root, self.directory, target, 0, [], args)
                    for name in partial:
                        self.assertEqual(state.read_json(self.directory / 'applied' / (name + '.json'))['last_success'], successes[name])
            self.assertIsNotNone(state.read_json(self.directory / 'applied/desktop.json')['last_success'])

    def test_partial_attempt_still_labels_check_only_inference(self):
        state.write_stamps(self.root, self.directory, 'minimal', 0, [], ['--tags', 'demo'])
        row = self.report(False, {'one': 'PASS'})['chunks'][0]
        self.assertEqual(row['state'], 'APPLIED')
        self.assertTrue(row['inferred'])

    def test_working_tree_and_dirty_stamp_drift(self):
        owned = self.root / 'owned/input'
        owned.parent.mkdir()
        owned.write_text('initial')
        self.commit()
        self.stamp()
        for staged in (False, True):
            owned.write_text('changed')
            if staged:
                self.cmd('add', 'owned/input')
            row = self.report()['chunks'][0]
            self.assertEqual(row['state'], 'DIRTY')
            self.assertIn('owned/input', row['evidence'])
        self.cmd('reset', '--hard', 'HEAD')
        (self.root / 'owned/untracked').touch()
        self.assertIn('owned/untracked', self.report()['chunks'][0]['evidence'])
        self.stamp()
        self.commit()
        row = self.report()['chunks'][0]
        self.assertEqual(row['state'], 'DIRTY')
        self.assertIn('applied from a dirty tree', row['evidence'])

    def test_stamp_alone_never_proves_applied(self):
        self.registry.write_text('rollout_catalog:\n' + ''.join(
            '  ' + n + ': {desc: Fixture, risk: low}\n' for n in ('redhat', 'repos_dnf', 'desktop')))
        self.commit()
        state.write_stamps(self.root, self.directory, 'all', 0, [])
        for quick in (False, True):
            for row in self.report(quick)['chunks']:
                self.assertEqual(row['state'], 'UNKNOWN')
                success = row['stamp']['last_success']
                self.assertIn('last applied ' + success['time'] + ' at ' + success['sha'][:8] + '; no no-root check', row['evidence'])
                self.assertEqual(row['next'], 'make plan CHUNK=' + row['name'])

    def test_config_hash_unreadable_is_unknown(self):
        for error in (PermissionError(), OSError('unavailable')):
            with self.subTest(error=error), mock.patch.object(Path, 'read_bytes', side_effect=error):
                self.assertIsNone(state.config_hash(self.root))

    def test_cache_requires_matching_head_config_and_checkout(self):
        for key, value in [('sha', '1' * 40), ('config_sha256', 'changed'), ('path', '/other/checkout')]:
            with self.subTest(key=key):
                self.report(False, {'one': 'PASS'})
                path = self.directory / 'smoke.json'
                cache = state.read_json(path)
                cache[key] = value
                state.atomic_write(path, json.dumps(cache))
                row = self.report()['chunks'][0]
                self.assertEqual(row['checks'], {})
                self.assertEqual(row['state'], 'UNKNOWN')

    def test_shared_inputs_and_exclusions(self):
        for path in ('common/new/subtask.yml', 'site.yml', 'group_vars/all/new.yml', 'ansible.cfg',
                     'collections-dist/nested/archive', 'group_vars/all/rollout.yml', 'group_vars/all/vault.yml',
                     'secrets/vault.yml',
                     'group_vars/all/nested/private.yml'):
            with self.subTest(path=path):
                self.stamp()
                file = self.root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                with file.open('a') as stream:
                    stream.write('# fixture\n')
                self.commit()
                row = self.report()['chunks'][0]
                shared = path not in ('group_vars/all/rollout.yml', 'group_vars/all/vault.yml', 'secrets/vault.yml',
                                      'group_vars/all/nested/private.yml')
                self.assertEqual(row['state'], 'DIRTY' if shared else 'UNKNOWN')
                if shared:
                    self.assertIn('shared: ' + path, row['evidence'])

    def test_quick_reuses_only_fresh_smoke(self):
        full = self.report(False, {'one': 'PASS'})
        path = self.directory / 'smoke.json'
        cache = state.read_json(path)
        self.assertIsNotNone(cache)
        self.assertEqual(cache['sha'], self.sha)
        self.assertEqual(cache['smoke'], {'results': [{'name': 'one', 'status': 'PASS'}]})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with mock.patch.dict(os.environ, MACHINE_STATE_SMOKE_MAX_AGE='30'):
            quick = self.report()
            self.assertEqual(quick['chunks'][0]['checks'], full['chunks'][0]['checks'])
            self.assertIn('checks from ', quick['chunks'][0]['evidence'])
        with mock.patch.dict(os.environ, MACHINE_STATE_SMOKE_MAX_AGE='0'):
            self.assertEqual(self.report()['chunks'][0]['checks'], {})
        cache['time'] = '2000-01-01T00:00:00Z'
        state.atomic_write(path, json.dumps(cache))
        self.assertEqual(self.report()['chunks'][0]['evidence'], 'not checked (quick)')
        state.atomic_write(path, '{')
        self.assertEqual(self.report()['chunks'][0]['checks'], {})

    def test_junk_smoke_max_age_falls_back_to_the_default(self):
        """A junk or nan MACHINE_STATE_SMOKE_MAX_AGE reads as the 30 minute default; inf stays unlimited."""
        self.report(False, {'one': 'PASS'})
        fresh = self.report()['chunks'][0]['checks']
        self.assertIn('one', fresh)
        for junk in ('junk', '', 'nan', '1e'):
            with self.subTest(value=junk), mock.patch.dict(os.environ, MACHINE_STATE_SMOKE_MAX_AGE=junk):
                self.assertEqual(state.smoke_max_age_seconds(), 1800.0)
                self.assertEqual(self.report()['chunks'][0]['checks'], fresh)
        with mock.patch.dict(os.environ, MACHINE_STATE_SMOKE_MAX_AGE='inf'):
            self.assertEqual(state.smoke_max_age_seconds(), float('inf'))
            self.assertEqual(self.report()['chunks'][0]['checks'], fresh)

    def test_cache_boundary_and_new_selection(self):
        with mock.patch.object(state, 'utc_now', return_value='2026-01-01T01:00:00Z'):
            self.report(False, {'one': 'PASS'})
        self.registry.write_text(self.registry.read_text().replace('[one]', '[one, new]'))
        with mock.patch.object(state.rollout, 'host_is_linux', return_value=False), \
                mock.patch.object(state, 'utc_now', return_value='2026-01-01T01:30:00Z'):
            self.assertEqual(self.report()['chunks'][0]['checks'], {})
            with mock.patch.dict(os.environ, MACHINE_STATE_SMOKE_MAX_AGE='31'):
                row, = self.report()['chunks']
                self.assertEqual({n: c['status'] for n, c in row['checks'].items()}, {'one': 'PASS', 'new': 'UNKNOWN'})
                self.assertEqual(row['checked_at'], '2026-01-01T01:00:00Z')
                self.assertIn('checks from 30m ago', row['evidence'])

    def test_agents_existing_fingerprint(self):
        self.registry.write_text('rollout_catalog:\n  agents: {desc: Agents, risk: low, verify: [agent-config-sync]}\n')
        home = self.root.parent / 'home'
        sync = home / '.config/laptop-setup/agent-sync'
        sync.mkdir(parents=True)
        with mock.patch.dict(os.environ, HOME=str(home)):
            for quick in (False, True):
                for status, dirty in [('stale abc 1 targets; main changed since the last apply of: claude', True),
                                      ('ok abc 1 targets', False)]:
                    (sync / 'status').write_text(status)
                    row = self.report(quick, {'agent-config-sync': 'PASS'})['chunks'][0]
                    self.assertEqual(row['state'] == 'DIRTY', dirty)
                    if dirty:
                        self.assertIn('agent-config-sync fingerprint', row['evidence'])
            (sync / 'status').unlink()
            (sync / 'targets.d').mkdir()
            (sync / 'targets.d/claude').write_text('#watch=roles/claude\n#applied=dirty\n')
            self.assertIn('recorded dirty for claude', self.report()['chunks'][0]['evidence'])

    def test_agents_reports_the_marketplace_clone_age_without_making_the_chunk_pending(self):
        self.registry.write_text('rollout_catalog:\n  agents: {desc: Agents, risk: low, verify: [agent-config-sync]}\n'
                                 '  demo: {desc: Demo, risk: low, paths: [owned/**], verify: [one]}\n')
        home = self.root.parent / 'home'
        git_dir = home / '.claude/plugins/marketplaces/claude-skills/.git'
        now = '2026-01-01T12:00:00Z'
        epoch = state.datetime.fromisoformat(now.replace('Z', '+00:00')).timestamp()

        def rows():
            with mock.patch.dict(os.environ, HOME=str(home)), mock.patch.object(state, 'utc_now', return_value=now):
                return {row['name']: row for row in self.report(False, {'agent-config-sync': 'PASS', 'one': 'PASS'})['chunks']}
        agents = rows()['agents']  # no clone: nothing said
        self.assertNotIn('claude-skills clone', agents['evidence'])
        base_state = agents['state']
        git_dir.mkdir(parents=True)
        (git_dir / 'HEAD').write_text('ref: refs/heads/main\n')
        os.utime(git_dir / 'HEAD', (epoch - 7200, epoch - 7200))  # a checkout long ago, no fetch yet
        self.assertIn('claude-skills clone last fetched 2h ago', rows()['agents']['evidence'])
        self.assertNotIn('stale', rows()['agents']['evidence'])  # exactly 2 hours is not older than 2 hours
        (git_dir / 'FETCH_HEAD').write_text('')
        os.utime(git_dir / 'FETCH_HEAD', (epoch - 720, epoch - 720))  # the newer of the two counts
        agents = rows()['agents']
        self.assertIn('claude-skills clone last fetched 12m ago', agents['evidence'])
        self.assertNotIn('stale', agents['evidence'])
        os.utime(git_dir / 'FETCH_HEAD', (epoch - 3 * 3600, epoch - 3 * 3600))
        os.utime(git_dir / 'HEAD', (epoch - 5 * 3600, epoch - 5 * 3600))
        agents = rows()['agents']
        self.assertIn('claude-skills clone last fetched 3h ago (stale: the 30-minute claude-marketplace-refresh', agents['evidence'])
        self.assertEqual(agents['state'], base_state)  # informational only: never pending or dirty for it
        self.assertNotIn('claude-skills clone', rows()['demo']['evidence'])  # only the agents chunk says it
        # a clone in the future (clock skew) reads as fresh, not as a negative age
        os.utime(git_dir / 'FETCH_HEAD', (epoch + 600, epoch + 600))
        os.utime(git_dir / 'HEAD', (epoch + 600, epoch + 600))
        self.assertIn('claude-skills clone last fetched 0s ago', rows()['agents']['evidence'])

    def test_the_stale_marketplace_note_names_the_job_of_this_os_and_ignores_a_disabled_refresh(self):
        home = self.root.parent / 'home'
        git_dir = home / '.claude/plugins/marketplaces/claude-skills/.git'
        git_dir.mkdir(parents=True)
        (git_dir / 'HEAD').write_text('ref: refs/heads/main\n')
        now = '2026-01-01T12:00:00Z'
        epoch = state.datetime.fromisoformat(now.replace('Z', '+00:00')).timestamp()
        os.utime(git_dir / 'HEAD', (epoch - 5 * 3600, epoch - 5 * 3600))

        def note(settings, linux):
            with mock.patch.dict(os.environ, HOME=str(home)), mock.patch.object(Path, 'home', return_value=home):
                return state.marketplace_clone_note(now, settings, linux)
        self.assertIn('the 30-minute claude-marketplace-refresh.timer should keep it', note({}, True))
        self.assertIn('the 30-minute claude-marketplace-refresh LaunchAgent should keep it', note({}, False))
        self.assertIn('the 30-minute claude-marketplace-refresh.timer', note(None, True))  # unreadable settings: the default is on
        self.assertIn('the 30-minute claude-marketplace-refresh.timer', note({'claude_marketplace_refresh_enabled': True}, True))
        for on in ('true', 'Yes', 'on', 1, '{{ some_var }}'):  # a template string reads as on: it cannot be resolved here
            self.assertIn('the 30-minute claude-marketplace-refresh.timer', note({'claude_marketplace_refresh_enabled': on}, True))
        for off in (False, 'false', 'no', 'off', 0, 'n', 'y', None, ''):  # anything the role's `| bool` reads as false
            with self.subTest(off=off):
                text = note({'claude_marketplace_refresh_enabled': off}, True)
                self.assertIn('last fetched 5h ago', text)
                self.assertIn('claude_marketplace_refresh_enabled is off', text)
                self.assertNotIn('stale', text)
        # a fresh clone says only its age whatever the setting
        os.utime(git_dir / 'HEAD', (epoch - 600, epoch - 600))
        self.assertEqual(note({'claude_marketplace_refresh_enabled': False}, True), 'claude-skills clone last fetched 10m ago')

    def test_the_refresh_setting_is_read_from_config_yml_into_the_report(self):
        self.registry.write_text('rollout_catalog:\n  agents: {desc: Agents, risk: low, verify: [agent-config-sync]}\n')
        home = self.root.parent / 'home'
        git_dir = home / '.claude/plugins/marketplaces/claude-skills/.git'
        git_dir.mkdir(parents=True)
        (git_dir / 'HEAD').write_text('ref: refs/heads/main\n')
        now = '2026-01-01T12:00:00Z'
        epoch = state.datetime.fromisoformat(now.replace('Z', '+00:00')).timestamp()
        os.utime(git_dir / 'HEAD', (epoch - 5 * 3600, epoch - 5 * 3600))
        (self.root / 'default.config.yml').write_text('claude_marketplace_refresh_enabled: true\n')

        def evidence():
            with mock.patch.dict(os.environ, HOME=str(home)), mock.patch.object(state, 'utc_now', return_value=now):
                rows = {row['name']: row for row in self.report(False, {'agent-config-sync': 'PASS', 'one': 'PASS'})['chunks']}
            return rows['agents']['evidence']
        self.assertIn('stale: the 30-minute', evidence())  # the default is on
        (self.root / 'config.yml').write_text('claude_marketplace_refresh_enabled: false\n')
        text = evidence()
        self.assertIn('claude_marketplace_refresh_enabled is off', text)
        self.assertNotIn('stale', text)

    def test_commit_and_config_drift(self):
        self.stamp()
        (self.root / 'unrelated').touch()
        self.commit()
        self.assertEqual(self.report(False, {'one': 'PASS'})['chunks'][0]['state'], 'APPLIED')
        (self.root / 'owned').mkdir()
        for name in ('a', 'b', 'c', 'd'):
            (self.root / 'owned' / name).touch()
        self.commit()
        row = self.report()['chunks'][0]
        self.assertEqual(row['state'], 'DIRTY')
        self.assertIn('owned/a, owned/b, owned/c', row['evidence'])
        self.assertNotIn('owned/d', row['evidence'])
        config = self.root / 'config.yml'
        config.write_text('literal: !unsafe value\n')
        self.assertIn('config.yml changed since apply', self.report()['chunks'][0]['evidence'])
        attempt = self.stamp()['last_success']
        self.assertEqual(attempt['config_sha256'], state.config_hash(self.root))
        self.assertTrue(attempt['dirty_tree'])
        config.unlink()
        self.assertIn('config.yml changed since apply', self.report()['chunks'][0]['evidence'])

    def test_unknown_sha(self):
        stamp = self.stamp()
        stamp['last_success']['sha'] = '1' * 40
        state.atomic_write(self.directory / 'applied/demo.json', json.dumps(stamp))
        row = self.report(False, {'one': 'PASS'})['chunks'][0]
        self.assertEqual(row['state'], 'DIRTY')
        self.assertIn('unknown to git', row['evidence'])

    def test_failure_preserves_last_success_including_first_failure(self):
        first = self.stamp(3)
        self.assertIsNone(first['last_success'])
        for quick in (True, False):
            row = self.report(quick, {'one': 'PASS'})['chunks'][0]
            self.assertEqual(row['state'], 'DIRTY')
            self.assertIn('apply failed at ' + self.sha[:7] + ' rc=3', row['evidence'])
        success = self.stamp()['last_success']
        second = self.stamp(4)
        self.assertEqual(second['last_success'], success)
        self.assertEqual(second['last_attempt']['exit_code'], 4)
        self.assertEqual(self.report()['chunks'][0]['state'], 'DIRTY')
        self.stamp()
        self.assertEqual(self.report(False, {'one': 'PASS'})['chunks'][0]['state'], 'APPLIED')

    def test_filtered_repos_present_without_reading_remotes(self):
        home = self.root.parent / 'home'
        defaults = self.root / 'roles/git_repos/defaults/main.yml'
        defaults.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / 'roles/git_repos/defaults/main.yml', defaults)
        self.registry.write_text('rollout_catalog:\n  repos: {desc: Repos, risk: low}\n')
        vars_dir = self.registry.parent
        (vars_dir / 'repos.yml').write_text(yaml.safe_dump({
            'git_repos_list': '{{ git_repos_public + (git_repos_local | default([])) }}',
            'git_repos_public': [
                dict(dest='{{ dotfiles_github_user }}/one', category='personal'),
                dict(dest='team/disabled', category='personal', enabled=False),
                dict(dest='team/toggle', category='personal', enabled='{{ repo_optional | bool }}'),
                dict(dest='team/work', category='downstream'),
            ]}))
        (vars_dir / 'local_repos.yml').write_text(yaml.safe_dump({'git_repos_local': [
            dict(dest='private/two', url='ssh://sensitive.invalid/private/two', category='personal')]}))
        (self.root / 'default.config.yml').write_text('repo_optional: true\ndotfiles_github_user: fixture\n')
        config = self.root / 'config.yml'
        config.write_text('profile: personal\nrepo_optional: false\n')
        base = home / 'src'
        (base / 'fixture/one/.git').mkdir(parents=True)
        (base / 'private/two').mkdir(parents=True)  # a directory without .git is missing
        with mock.patch.dict(os.environ, HOME=str(home)):
            row = self.report(False)['chunks'][0]
            self.assertEqual(row['state'], 'PENDING')
            self.assertIn('1/2 repos present; missing: two', row['evidence'])
            self.assertNotIn('sensitive.invalid', str(row))
            self.assertNotIn('private/', str(row))
            marker = base / 'private/two/.git'
            gitdir = home / 'worktrees/two'
            gitdir.mkdir(parents=True)
            for invalid in ('', 'not a gitdir\n', 'gitdir: \n', 'gitdir: missing\n',
                            'gitdir: missing\ngitdir: ' + str(gitdir) + '\n'):
                marker.write_text(invalid)
                self.assertEqual(state.repos_present(self.root), ('FAIL', '1/2 repos present; missing: two'))
            target_file = home / 'not-a-directory'
            target_file.touch()
            marker.write_text('gitdir: ' + str(target_file) + '\n')
            self.assertEqual(state.repos_present(self.root), ('FAIL', '1/2 repos present; missing: two'))
            for valid in ('gitdir: ' + str(gitdir) + '\n', 'gitdir: ../../../worktrees/two\n'):
                marker.write_text(valid)
                self.assertEqual(state.repos_present(self.root), ('PASS', '2/2 repos present'))
            row = self.report(False)['chunks'][0]
            self.assertEqual(row['state'], 'APPLIED')
            self.assertTrue(row['inferred'])
            self.assertIn('2/2 repos present', row['evidence'])
            config.write_text('profile: work\ngit_repos_work_categories: [downstream]\n')
            self.assertEqual(state.repos_present(self.root), ('FAIL', '0/1 repos present; missing: work'))
            config.write_text('repo_category: personal\n')
            self.assertEqual(state.repos_present(self.root), ('FAIL', '2/3 repos present; missing: toggle'))
            config.write_text('git_repos_base_dir: ' + str(home / 'alt') + '\nrepo_category: downstream\n')
            (home / 'alt/team/work/.git').mkdir(parents=True)
            self.assertEqual(state.repos_present(self.root), ('PASS', '1/1 repos present'))
            config.write_text("git_repos_category_filter: '{{ unsupported }}'\n")
            status, evidence = state.repos_present(self.root)
            self.assertEqual(status, 'UNKNOWN')
            self.assertIn('missing:', evidence)
            config.write_text('git_repos_list: []\n')
            self.assertEqual(state.repos_present(self.root), ('UNKNOWN', '0/0 repos present'))

    def test_notes_destination_is_included_only_when_enabled(self):
        home = self.root.parent / 'home'
        for role in ('git_repos', 'notes'):
            defaults = self.root / f'roles/{role}/defaults/main.yml'
            defaults.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / f'roles/{role}/defaults/main.yml', defaults)
        (self.root / 'default.config.yml').write_text('git_repos_list: []\n')
        config = self.root / 'config.yml'
        with mock.patch.dict(os.environ, HOME=str(home)):
            for disabled in ('false', '"false"'):
                config.write_text('notes_enabled: ' + disabled + '\n')
                self.assertEqual(state.repos_present(self.root), ('UNKNOWN', '0/0 repos present'))
            config.write_text('notes_enabled: true\n')
            self.assertEqual(state.repos_present(self.root), ('FAIL', '0/1 repos present; missing: notes'))
            (home / 'notes/.git').mkdir(parents=True)
            self.assertEqual(state.repos_present(self.root), ('PASS', '1/1 repos present'))
            config.write_text('notes_enabled: true\nnotes_repo_name: journal\n')
            self.assertEqual(state.repos_present(self.root), ('FAIL', '0/1 repos present; missing: journal'))
            custom = home / 'elsewhere/journal'
            (custom / '.git').mkdir(parents=True)
            config.write_text(yaml.safe_dump(dict(notes_enabled=True, notes_repo_path=str(custom))))
            self.assertEqual(state.repos_present(self.root), ('PASS', '1/1 repos present'))
            config.write_text('notes_enabled: true\nnotes_repo_path: "{{ unsupported }}"\n')
            status, evidence = state.repos_present(self.root)
            self.assertEqual(status, 'UNKNOWN')
            self.assertIn('unresolved', evidence)

    def test_private_acli_site_is_absent_from_json_and_saved_details(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        snippet = source[source.index('# Jira through acli'):source.index('unset _acli_site\n')]
        home = self.root.parent / 'home'
        marker = home / '.config/laptop-setup/acli-token-configured'
        marker.parent.mkdir(parents=True)
        marker.touch()
        site = 'jira.private-site.invalid'
        script = ('record() { printf "%s\\t%s\\t%s\\n" "$1" "$2" "${3:-}"; }\n'
                  'acli() { return 1; }; busctl() { echo "b false"; }\n' + snippet)
        proc = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                              env=dict(os.environ, HOME=str(home), _acli_site=site, CONTAINER='',
                                       IS_LINUX='true', _timeout_bin=''))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        name, status, detail = proc.stdout.rstrip('\n').split('\t')
        self.assertEqual((name, status), ('acli-auth', 'WARN'))
        self.assertIn('make acli-token', detail)
        self.registry.write_text('rollout_catalog:\n  demo: {desc: Demo, risk: low, verify: [acli-auth]}\n')
        payload = {'results': [dict(name=name, status=status, detail=detail)]}
        with mock.patch.object(state, 'smoke_results', return_value=payload), \
                mock.patch.object(host, 'host_notes', return_value=[]), \
                mock.patch.object(state.socket, 'gethostname', return_value='fixture'), \
                mock.patch.object(state, 'ROOT', self.root), \
                mock.patch.object(state, 'state_dir', return_value=self.directory), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(state.main(['report', '--json']), 0)
        self.assertNotIn(site, stdout.getvalue())
        for filename in ('state.json', 'state.md', 'smoke.json'):
            self.assertNotIn(site, (self.directory / filename).read_text())

    def test_make_repo_group_records_a_partial_attempt(self):
        scripts = self.root / 'scripts'
        scripts.mkdir()
        shutil.copyfile(ROOT / 'Makefile', self.root / 'Makefile')
        (scripts / 'machine-state.py').write_text(
            'import json, sys\nfrom pathlib import Path\n'
            'Path("argv.json").write_text(json.dumps(sys.argv[1:]))\n')
        wrapper = scripts / 'verify-ansible-args.sh'
        wrapper.write_text('#!/bin/sh\nexit 0\n')
        wrapper.chmod(0o700)
        # The wrapper is a stub; pin the CI vault script anyway so no real helper can ever run.
        env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'))
        run = subprocess.run(['make', '--no-print-directory', 'repos-personal'], cwd=self.root,
                             capture_output=True, text=True, env=env)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(state.read_json(self.root / 'argv.json'),
                         ['stamp', '--target', 'repos-personal', '--exit-code', '0', '--wrapper-args',
                          'ansible-playbook', 'site.yml', '--tags', 'common,git_repos', '-e',
                          'repo_category=personal', '--skip-tags', 'become'])

    def test_atomic_replace_leaves_old_file_on_failure(self):
        self.directory.mkdir(parents=True)
        output = self.directory / 'state.json'
        state.atomic_write(output, 'first')
        with output.open() as old:
            state.atomic_write(output, 'second')
            self.assertEqual(old.read(), 'first')
        with mock.patch.object(os, 'replace', side_effect=OSError('failure')), self.assertRaises(OSError):
            state.atomic_write(output, 'third')
        self.assertEqual(output.read_text(), 'second')
        self.assertEqual(list(self.directory.iterdir()), [output])

    def test_saved_summary(self):
        with mock.patch.object(state, 'head', side_effect=AssertionError):
            self.assertEqual(state.saved_summary(self.root, self.directory),
                             'laptop-setup: state never checked; run make state')
        self.report()
        saved = state.read_json(self.directory / 'state.json')
        saved['summary'] = 'laptop-setup: 20 pending (' + ', '.join('long_chunk_' + str(i) for i in range(20)) + '), 2 dirty'
        saved['repo']['head'] = '1' * 40
        saved['generated_at'] = '2020-01-01T00:00:00Z'
        state.atomic_write(self.directory / 'state.json', json.dumps(saved))
        with mock.patch.object(state, 'selection', side_effect=AssertionError), \
                mock.patch.object(state, 'repo_info', side_effect=AssertionError):
            line = state.saved_summary(self.root, self.directory)
        self.assertIn('20 pending (long_chunk_0,', line)
        self.assertIn('...), 2 dirty; checked ', line)
        self.assertTrue(line.endswith('ago at 11111111 (repo now ' + self.sha[:8] + ')'))
        self.assertLessEqual(len(line), 200)
        self.assertEqual(len(line.splitlines()), 1)

    def test_wrong_path_type_and_config_symlink(self):
        self.registry.write_text('rollout_catalog:\n  demo: {desc: Demo, risk: low, paths: oops}\n')
        with self.assertRaisesRegex(state.rollout.RolloutError, 'paths must be a list'):
            state.selection(self.root)
        (self.root / 'config.yml').symlink_to(self.root / 'unknown')
        with self.assertRaisesRegex(state.StateError, 'symlinked config'):
            self.report()

    @unittest.skipIf(os.geteuid() == 0, 'the CLI refuses root')
    def test_make_works_in_dirty_checkout_without_bootstrap(self):
        # A stand-in host module avoids any real host queries. There is no
        # venv, provision wrapper or smoke script in this checkout.
        for file in ('Makefile', 'scripts/machine-state.py', 'scripts/rollout.py', 'scripts/parse-config.py'):
            dest = self.root / file
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(ROOT / file, dest)
        (self.root / 'scripts/machine_state_host.py').write_text('def host_notes(): return []\n')
        self.registry.write_text(self.registry.read_text() + '# tracked modification\n')
        env = dict(os.environ, XDG_STATE_HOME=str(self.directory.parent),
                   PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])
        for target, args in [('state', ['QUICK=1', 'JSON=1']), ('state-summary', [])]:
            run = subprocess.run(['make', '--no-print-directory', target, *args], cwd=self.root, env=env,
                                 capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            if target == 'state':
                result = json.loads(run.stdout)
                self.assertEqual(result, state.read_json(self.directory / 'state.json'))
                self.assertEqual(result['mode'], 'quick')
                self.assertTrue(result['repo']['dirty_tree'])
            else:
                self.assertIn('laptop-setup: 1 unknown; checked ', run.stdout)
        self.assertFalse((self.root / '.venv').exists())

    @unittest.skipIf(os.geteuid() == 0, 'the CLI refuses root before checking dependencies')
    def test_import_error_is_a_single_actionable_message(self):
        run = subprocess.run([sys.executable, '-I', '-S', str(ROOT / 'scripts/machine-state.py'), 'report'],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(len(run.stderr.splitlines()), 1)
        self.assertIn('PyYAML', run.stderr)

    def test_summary_without_yaml_for_cli_and_make(self):
        scripts = self.root / 'scripts'
        scripts.mkdir()
        for filename in ('machine-state.py', 'machine_state_host.py', 'rollout.py'):
            shutil.copyfile(ROOT / 'scripts' / filename, scripts / filename)
        shutil.copyfile(ROOT / 'Makefile', self.root / 'Makefile')
        python = self.root / '.venv/bin/python3'
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\nexec ' + sys.executable + ' -S "$@"\n')
        python.chmod(0o700)
        self.report()
        # No interpreter on the path has PyYAML either (a Mac before bootstrap): the summary still runs.
        nopkgs = self.root / 'nopkgs'
        nopkgs.mkdir()
        shutil.copyfile(python, nopkgs / 'python3')
        (nopkgs / 'python3').chmod(0o700)
        env = dict(os.environ, XDG_STATE_HOME=str(self.directory.parent),
                   PATH=str(nopkgs) + os.pathsep + os.environ['PATH'])
        for command in ([str(python), '-I', str(scripts / 'machine-state.py'), 'summary'],
                        ['make', '--no-print-directory', 'state-summary']):
            run = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn('laptop-setup: 1 unknown; checked', run.stdout)

    def test_make_prefers_isolated_venv_python(self):
        shutil.copyfile(ROOT / 'Makefile', self.root / 'Makefile')
        python = self.root / '.venv/bin/python3'
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        python.chmod(0o700)
        run = subprocess.run(['make', '--no-print-directory', 'state', 'QUICK=1'], cwd=self.root,
                             check=True, capture_output=True, text=True)
        self.assertEqual(run.stdout.splitlines(), ['-I', 'scripts/machine-state.py', 'report', '--quick'])

    def test_make_retains_caller_python_after_macos_path_prepend(self):
        scripts = self.make_stamp_fixture()
        recorder = scripts / 'machine-state.py'
        recorder.write_text('import yaml\n' + recorder.read_text())
        # Replace only the Darwin prefix's directories, so the actual ordering
        # of caller capture versus PATH export remains under test on Linux CI.
        makefile = self.root / 'Makefile'
        prefix = '/opt/homebrew/opt/coreutils/libexec/gnubin:/usr/local/opt/coreutils/libexec/gnubin:/opt/homebrew/bin:/usr/local/bin:'
        source = makefile.read_text()
        self.assertIn('export PATH := ' + prefix, source)
        brew = self.root / 'brew'
        caller = self.root / 'caller'
        brew.mkdir()
        caller.mkdir()
        makefile.write_text(source.replace('export PATH := ' + prefix, 'export PATH := ' + str(brew) + ':') +
                            '\nexercise:\n\t@$(RUN_AND_STAMP) --tags common,ssh\n')
        for path, body in [(caller / 'uname', 'echo Darwin'),
                           (caller / 'python3', 'test "$1" = -I || exit 98\nexec ' + shlex.quote(sys.executable) + ' "$@"'),
                           (brew / 'python3', 'exec ' + shlex.quote(sys.executable) + ' -S "$@"')]:
            path.write_text('#!/bin/sh\n' + body + '\n')
            path.chmod(0o700)
        env = dict(os.environ, FIXTURE_RC='0', PATH=str(caller) + os.pathsep + os.environ['PATH'])
        python = self.root / '.venv/bin/python3'
        for unusable_venv in (False, True):
            if unusable_venv:
                python.parent.mkdir(parents=True)
                shutil.copyfile(brew / 'python3', python)
                python.chmod(0o700)
            for target, expected in [('state', ['report']), ('state-summary', ['summary']),
                                     ('exercise', ['stamp', '--target', 'exercise', '--exit-code', '0',
                                                   '--wrapper-args', '--tags', 'common,ssh'])]:
                if unusable_venv and target == 'state-summary':
                    continue  # the summary needs no PyYAML, so a yaml-less venv is the right pick for it
                with self.subTest(unusable_venv=unusable_venv, target=target):
                    output = self.root / 'argv.json'
                    output.unlink(missing_ok=True)
                    run = subprocess.run(['make', '--no-print-directory', target], cwd=self.root,
                                         capture_output=True, text=True, env=env, timeout=10)
                    # The fixture records its invocation then exits 2; stamping
                    # must preserve the successful wrapper's status instead.
                    self.assertEqual(run.returncode, 0 if target == 'exercise' else 2, run.stderr)
                    self.assertTrue(output.exists(), run.stderr)
                    self.assertEqual(state.read_json(output), expected)
        # If neither the venv nor the caller has yaml, plain python3 in the
        # recipe PATH is still a valid final fallback.
        good = (caller / 'python3').read_text()
        (caller / 'python3').write_text((brew / 'python3').read_text())
        (brew / 'python3').write_text(good)
        (self.root / 'argv.json').unlink()
        run = subprocess.run(['make', '--no-print-directory', 'state'], cwd=self.root,
                             capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(state.read_json(self.root / 'argv.json'), ['report'])

    def make_stamp_fixture(self):
        scripts = self.root / 'scripts'
        scripts.mkdir()
        shutil.copyfile(ROOT / 'Makefile', self.root / 'Makefile')
        (scripts / 'machine-state.py').write_text(
            'import json, os, sys\nfrom pathlib import Path\n'
            'if sys.argv[1] == "guard": sys.exit(int(os.environ.get("FIXTURE_GUARD", "2")))\n'
            'Path("argv.json").write_text(json.dumps(sys.argv[1:]))\nsys.exit(2)\n')
        wrapper = scripts / 'verify-ansible-args.sh'
        wrapper.write_text('#!/bin/sh\nexit "$FIXTURE_RC"\n')
        wrapper.chmod(0o700)
        return scripts

    def test_real_apply_recipe_stamps_and_preserves_status(self):
        scripts = self.make_stamp_fixture()
        (scripts / 'rollout.py').write_text(
            'import sys\n'
            'if sys.argv[1] == "chunk-args": print("--tags common,x --skip-tags become")\n')
        python = self.root / '.venv/bin/python3'
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        # Only prerequisites are replaced. The actual apply recipe is copied verbatim.
        stub = self.root / 'fixture.mk'
        stub.write_text('guard-not-root: ; @:\n.venv: ; @:\nrequirements-test.lock: ; @:\n')
        for rc in (0, 42, 125):
            with self.subTest(rc=rc):
                output = self.root / 'argv.json'
                output.unlink(missing_ok=True)
                run = subprocess.run(['make', '--no-print-directory', '-f', 'Makefile', '-f', 'fixture.mk',
                                      'apply', 'CHUNK=x'], cwd=self.root, capture_output=True, text=True,
                                     env=dict(os.environ, FIXTURE_RC=str(rc)))
                self.assertEqual(run.returncode == 0, rc == 0, run.stderr)
                if rc:
                    self.assertIn('Error ' + str(rc), run.stderr)
                if rc == 125:
                    self.assertFalse(output.exists())
                    self.assertNotIn('not found', run.stderr)
                else:
                    self.assertEqual(state.read_json(output), ['stamp', '--target', 'apply', '--exit-code', str(rc),
                                     'x', '--wrapper-args', '--tags', 'common,x', '--skip-tags', 'become'])
        (self.root / 'argv.json').unlink(missing_ok=True)
        run = subprocess.run(['make', '--no-print-directory', '-f', 'Makefile', '-f', 'fixture.mk', 'apply', 'CHUNK=x'],
                             cwd=self.root, capture_output=True, text=True,
                             env=dict(os.environ, FIXTURE_RC='0', FIXTURE_GUARD='3'))
        self.assertIn('Error 125', run.stderr)
        self.assertFalse((self.root / 'argv.json').exists())

    def test_stamping_uses_venv_created_during_same_make_run(self):
        self.make_stamp_fixture()
        (self.root / 'late-python').write_text('#!/bin/sh\nprintf "%s\\n" "$@" > python-args\n')
        (self.root / 'Makefile').write_text((self.root / 'Makefile').read_text() +
            '\nexercise: fixture-bootstrap\n\t@$(RUN_AND_STAMP) --tags common,ssh\n'
            'fixture-bootstrap:\n\tmkdir -p .venv/bin\n'
            '\tcp late-python .venv/bin/python3\n\tchmod +x .venv/bin/python3\n')
        run = subprocess.run(['make', 'exercise'], cwd=self.root, capture_output=True, text=True,
                             env=dict(os.environ, FIXTURE_RC='0'))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.root / 'python-args').read_text().splitlines()[:3],
                         ['-I', 'scripts/machine-state.py', 'stamp'])

    def test_missing_stamping_dependency_warns_once_and_preserves_status(self):
        self.make_stamp_fixture()
        python = self.root / '.venv/bin/python3'
        python.parent.mkdir(parents=True)
        # Explicitly disable site packages in both candidates; PATH ordering cannot make yaml importable.
        for path in (python, self.root / 'bin/python3'):
            path.parent.mkdir(exist_ok=True)
            path.write_text('#!/bin/sh\nexec ' + sys.executable + ' -S "$@"\n')
            path.chmod(0o700)
        (self.root / 'Makefile').write_text((self.root / 'Makefile').read_text() +
            '\nexercise:\n\t@$(RUN_AND_STAMP) --tags common,ssh\n')
        for rc in (0, 42):
            run = subprocess.run(['make', '--no-print-directory', 'exercise'], cwd=self.root,
                capture_output=True, text=True, env=dict(os.environ, FIXTURE_RC=str(rc),
                PATH=str(self.root / 'bin') + os.pathsep + os.environ['PATH']))
            self.assertEqual(run.returncode == 0, rc == 0, run.stderr)
            warnings = [line for line in run.stderr.splitlines() if line.startswith('WARN:')]
            self.assertEqual(len(warnings), 1, run.stderr)
            self.assertIn('PyYAML', warnings[0])
            self.assertFalse((self.root / 'argv.json').exists())
        run = subprocess.run(['make', '--no-print-directory', 'state'], cwd=self.root,
            capture_output=True, text=True, env=dict(os.environ,
            PATH=str(self.root / 'bin') + os.pathsep + os.environ['PATH']))
        self.assertEqual(run.returncode, 2, run.stderr)
        errors = [line for line in run.stderr.splitlines() if line.startswith('ERROR:')]
        self.assertEqual(len(errors), 1, run.stderr)
        self.assertIn('PyYAML', errors[0])
        self.assertNotIn('Traceback', run.stderr)

    def test_make_records_the_original_status_even_if_stamp_fails(self):
        # Exercise the recipe's status handling with a fixture command; there
        # is no provisioner in this checkout. GNU make reports the recipe's rc.
        (self.root / 'scripts').mkdir()
        (self.root / 'scripts/machine-state.py').write_text(
            'import json, os, sys\nfrom pathlib import Path\n'
            'if sys.argv[1] == "guard": sys.exit(int(os.environ.get("FIXTURE_GUARD", "2")))\n'
            'Path("argv.json").write_text(json.dumps(sys.argv[1:]))\nsys.exit(2)\n')
        wrapper = self.root / 'scripts/verify-ansible-args.sh'
        wrapper.write_text('#!/bin/sh\nexit "$FIXTURE_RC"\n')
        wrapper.chmod(0o700)
        makefile = (ROOT / 'Makefile').read_text()
        (self.root / 'Makefile').write_text(makefile + '\nexercise:\n\t@$(RUN_AND_STAMP) --tags common,ssh --skip-tags become\n')
        for rc in (0, 42, 125):
            with self.subTest(rc=rc):
                run = subprocess.run(['make', 'exercise'], cwd=self.root, capture_output=True, text=True,
                                     env=dict(os.environ, FIXTURE_RC=str(rc)))
                self.assertEqual(run.returncode == 0, rc == 0)
                if rc:
                    self.assertIn('Error ' + str(rc), run.stderr)
                if rc == 125:
                    self.assertEqual(state.read_json(self.root / 'argv.json')[4], '42')
                    continue
                self.assertEqual(state.read_json(self.root / 'argv.json'),
                                 ['stamp', '--target', 'exercise', '--exit-code', str(rc), '--wrapper-args',
                                  '--tags', 'common,ssh', '--skip-tags', 'become'])


class CatalogPathTests(unittest.TestCase):
    @staticmethod
    def tracked(*paths):
        # Use Git pathspec semantics, as in the drift query. In particular roles/foo/** includes nested files.
        result = subprocess.check_output(['git', 'ls-files', '-z', '--', *paths], cwd=ROOT)
        return {os.fsdecode(path) for path in result.split(b'\0') if path}

    @classmethod
    def setUpClass(cls):
        cls.catalog = yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())['rollout_catalog']
        cls.owners = {}
        cls.patterns = {}
        for chunk, entry in cls.catalog.items():
            for path in entry.get('paths', []):
                if path not in cls.patterns:
                    cls.patterns[path] = cls.tracked(path)
                for match in cls.patterns[path]:
                    cls.owners.setdefault(match, set()).add(chunk)

    def test_agent_chunks_track_preflight_inputs(self):
        for chunk in ('agents', 'agents_swarm', 'delegate_cron'):
            for script in ('parse-config.py', 'rollout.py', 'verify-ansible-args.sh', 'secret-vars.json'):
                with self.subTest(chunk=chunk, script=script):
                    self.assertIn(chunk, self.owners.get('scripts/' + script, set()))

    def test_every_chunk_has_paths_that_match_tracked_files(self):
        for chunk, entry in self.catalog.items():
            with self.subTest(chunk=chunk):
                self.assertIsInstance(entry.get('paths'), list)
                self.assertTrue(entry['paths'])
                for path in entry['paths']:
                    self.assertTrue(self.patterns[path], f'{chunk}: {path!r} matches no tracked files')

    def test_every_role_directory_maps_to_a_chunk(self):
        roles = {path.name for path in (ROOT / 'roles').iterdir() if path.is_dir()}
        owned = {p.split('/')[1] for p in self.owners if p.startswith('roles/')}
        self.assertEqual(roles - owned, set())

    def test_every_tracked_role_and_play_task_has_an_owner(self):
        # Include role defaults, handlers, plugins, templates and assets. No role files are exempt.
        expected = self.tracked('roles/', 'site.yml', 'common/tasks/')
        # Also cover a play-level include if a task is moved outside today's roles/ or common/tasks/.
        nodes = [yaml.safe_load((ROOT / 'site.yml').read_text())]
        while nodes:
            node = nodes.pop()
            if isinstance(node, list):
                nodes.extend(node)
            elif isinstance(node, dict):
                for key, value in node.items():
                    if key.rsplit('.', 1)[-1] in {'import_playbook', 'import_tasks', 'include_tasks'}:
                        path = value['file'] if isinstance(value, dict) else value
                        expected.add(path.removeprefix('{{ common_project_root }}/').removeprefix('{{ playbook_dir }}/'))
                    else:
                        nodes.append(value)
        self.assertEqual(sorted(expected - self.owners.keys()), [])

    def test_tagged_system_imports_belong_to_their_chunks(self):
        for filename in ('main.yml', 'hardening_core.yml'):
            tasks = yaml.safe_load((ROOT / 'roles/system/tasks' / filename).read_text())
            for task in tasks:
                child = task.get('ansible.builtin.import_tasks') or task.get('ansible.builtin.include_tasks')
                for chunk in set(task.get('tags', ())) & self.catalog.keys():
                    if child:
                        with self.subTest(chunk=chunk, child=child):
                            self.assertIn(chunk, self.owners.get(f'roles/system/tasks/{child}', set()))

    def test_shared_files_and_separately_appliable_features(self):
        expected = {
            'roles/desktop/tasks/main.yml': {'desktop', 'login_shell', 'chrome'},
            'roles/desktop/tasks/chrome.yml': {'chrome'},
            'roles/claude/tasks/main.yml': {'agents', 'agents_swarm', 'delegate_cron'},
            'roles/claude/tasks/agent_swarm.yml': {'agents', 'agents_swarm'},
            'roles/claude/tasks/delegate_cron.yml': {'agents', 'delegate_cron'},
            'roles/ssh/tasks/main.yml': {'ssh_client', 'ssh_authorized_keys'},
            'roles/ssh/tasks/keyscan_host.yml': {'ssh_client'},
            'roles/common/tasks/rootless_podman.yml': {'sys_signin', 'containers'},
            **dict.fromkeys(('roles/common/tasks/launchd-agent.yml', 'roles/common/tasks/launchd-setup.yml',
                             'roles/common/files/laptop-launchd-load.sh', 'roles/common/templates/launchd-launcher.plist.j2'),
                            {'agents', 'agents_swarm', 'containers', 'delegate_cron', 'desktop', 'dotfiles', 'drive_sync',
                             'packages'}),
            'roles/claude/files/agent_artifacts.py': {'agents', 'agents_swarm', 'delegate_cron'},
            'roles/claude/files/lapse-prompts/01-laptop-setup-recent-merges.txt': {'agents', 'delegate_cron'},
            'roles/claude/tasks/delegate_cron_verified.yml': {'agents', 'delegate_cron'},
            'roles/claude/tasks/launchd_cleanup.yml': {'agents', 'agents_swarm', 'delegate_cron'},
            'roles/drive_sync/defaults/main.yml': {'agents_swarm', 'delegate_cron', 'drive_sync'},
            'roles/system/tasks/mounts.yml': {'sys_mounts'},
            'roles/system/tasks/kernel_modules_lockdown.yml': {'sys_sysctl', 'sys_optional'},
        }
        for path, chunks in expected.items():
            with self.subTest(path=path):
                self.assertEqual(self.owners.get(path), chunks)


class HostNoteTests(unittest.TestCase):
    def test_nonmatching_kernel_release(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / 'boot/vmlinuz-6.9.2'
            image.parent.mkdir()
            image.touch()
            accepted = host.re.fullmatch(r'.*', '6.9.2')
            with mock.patch.object(host.re, 'fullmatch', side_effect=[accepted, None]):
                self.assertEqual(host._installed_kernel(Path(directory)), '6.9.2')

    def test_reboot_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for subdir in ('etc/kernel', 'proc', 'boot', 'usr/lib/modules'):
                (root / subdir).mkdir(parents=True)
            current_args = root / 'proc/cmdline'
            next_args = root / 'etc/kernel/cmdline'
            current_args.write_text('BOOT_IMAGE=/vmlinuz root=private quiet console=a console=b initrd=boot.img')
            next_args.write_text('quiet console=a console=b root=private')
            (root / 'boot/vmlinuz-6.9.2').touch()
            (root / 'boot/vmlinuz-6.9.2-rc1').touch()
            (root / 'boot/vmlinuz-0-rescue-abc').touch()
            (root / 'usr/lib/modules/8.0-headers').mkdir()
            with mock.patch.object(host.os, 'uname') as uname:
                uname.return_value.release = '6.9.2'
                self.assertEqual(host._reboot_note('Linux', root)['state'], 'OK')
                image = root / 'usr/lib/modules/6.10.1-12/vmlinuz'
                image.parent.mkdir()
                image.touch()
                pending = host._reboot_note('Linux', root)
                self.assertEqual(pending['state'], 'ACTION')
                self.assertIn('6.10.1-12', pending['evidence'])
                uname.return_value.release = '6.10.1-12'
                next_args.write_text('root=private quiet console=b console=a')
                pending = host._reboot_note('Linux', root)
                self.assertEqual(pending['state'], 'ACTION')
                self.assertNotIn('private', str(pending))
                next_args.write_text('invalid="quote')
                self.assertEqual(host._reboot_note('Linux', root)['state'], 'UNKNOWN')
                next_args.unlink()
                self.assertEqual(host._reboot_note('Linux', root)['state'], 'OK')
                self.assertEqual(host._reboot_note('Linux', root / 'missing')['state'], 'UNKNOWN')

    def test_macos_avoids_linux_sources(self):
        with mock.patch.object(host, '_installed_kernel', side_effect=AssertionError), \
                mock.patch.object(host, '_kernel_args', side_effect=AssertionError), \
                mock.patch.object(host.subprocess, 'run', side_effect=FileNotFoundError):
            notes = host.host_notes(system='Darwin')
        self.assertEqual([n['name'] for n in notes], ['reboot-pending', 'tailscale'])
        self.assertTrue(all(n['state'] == 'OK' and 'n/a' in n['evidence'] for n in notes))

    def test_local_tailscale_state_and_redaction(self):
        for backend, rc, expected in [('Running', 0, 'OK'), ('Stopped', 1, 'ACTION'),
                                      ('NeedsLogin', 0, 'ACTION'), ('NeedsMachineAuth', 0, 'ACTION'),
                                      ('NoState', 0, 'UNKNOWN'), ('Starting', 0, 'UNKNOWN'),
                                      ('untrusted-private-value', 0, 'UNKNOWN'), ('Running', 1, 'UNKNOWN')]:
            with self.subTest(backend=backend, rc=rc):
                payload = '{"BackendState":"' + backend + '","Peer":{"private-peer":{}}}'
                with mock.patch.object(host.subprocess, 'run', return_value=subprocess.CompletedProcess(
                        [], rc, payload.encode())) as run:
                    note = host._tailscale_note()
                self.assertEqual(note['state'], expected)
                self.assertNotIn('private', str(note))
                self.assertEqual(run.call_args.args[0], ['tailscale', 'status', '--json'])
                self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
                self.assertLessEqual(run.call_args.kwargs['timeout'], 2)

    def test_unavailable_tailscale_status(self):
        for result in [subprocess.TimeoutExpired([], 2), PermissionError(), b'private error message',
                       b'[]', b'{"BackendState":{}}']:
            with self.subTest(result=result):
                with mock.patch.object(host.subprocess, 'run') as run:
                    if isinstance(result, Exception):
                        run.side_effect = result
                    else:
                        run.return_value = subprocess.CompletedProcess([], 1, result)
                    note = host._tailscale_note()
                self.assertEqual(note['state'], 'UNKNOWN')
                self.assertNotIn('private', str(note))


if __name__ == '__main__':
    unittest.main()
