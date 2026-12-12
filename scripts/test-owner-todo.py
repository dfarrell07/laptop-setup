#!/usr/bin/env python3
"""owner-todo lists only a YubiKey touch, the root password or a login, with exact commands and real chunk names."""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


todo = load('owner-todo')
rollout = load('rollout')
CATALOG, _ = rollout.load_catalog()


def chunk(name, state='APPLIED', root=False, secret=False, checks=None, stamp=None):
    why = lambda flag: 'owned' if flag is True else (flag or None)
    return {'name': name, 'state': state, 'root_pending': bool(root), 'secret_pending': bool(secret),
            'root_why': why(root), 'key_why': why(secret),
            'checks': {n: {'status': st, 'detail': ''} for n, st in (checks or {}).items()}, 'stamp': stamp}


def build(chunks, logins=(), enabled=None):
    return todo.build({'chunks': chunks}, {'logins': list(logins)}, CATALOG, enabled or list(CATALOG), rollout)


DONE = {'last_success': {'nosudo': False, 'nokey': False, 'time': '2026-12-01T09:00:00Z', 'sha': 'b' * 40}}


class OwnerTodoTests(unittest.TestCase):
    def names(self, result):
        return [item['name'] for item in result['items']]

    def test_the_dnf_automatic_chunk_is_listed_by_its_real_name(self):
        result = build([chunk('sys_time_dns', 'DIRTY', root=True)])
        self.assertEqual(result['items'][0]['command'], 'make apply CHUNK=sys_time_dns')
        self.assertEqual(result['items'][0]['needs'], 'root password')
        self.assertNotIn('CHUNK=system ', todo.render(result) + ' ')

    def test_every_listed_command_names_a_chunk_that_exists(self):
        every = [chunk(name, 'PENDING', root=True, secret=True) for name in CATALOG]
        for item in build(every)['items']:
            self.assertIn(item['command'].split('CHUNK=')[1], CATALOG)

    def test_what_an_agent_can_apply_itself_is_not_listed(self):
        self.assertEqual(self.names(build([chunk('dotfiles', 'DIRTY', root=True, checks={'x': 'FAIL'}), chunk('distrobox', 'PENDING')])), [])

    def test_applied_and_unknown_chunks_are_not_tasks_and_unknown_ones_are_named(self):
        result = build([chunk('sys_usbguard', 'APPLIED', stamp=DONE), chunk('sys_mounts', 'UNKNOWN')])
        self.assertEqual(result['items'], [])
        self.assertEqual(result['unknown_chunks'], ['sys_mounts'])
        self.assertIn('Nothing needs you', todo.render(result))
        self.assertIn("Can't tell", todo.render(result))
        self.assertIn('sys_mounts', todo.render(result))

    def test_an_unknown_chunk_with_a_recorded_pending_step_is_listed(self):
        # A chunk with no no-root check stays UNKNOWN after a NOSUDO=1 or NOKEY=1 apply; the stamp still says what is left.
        result = build([chunk('desktop', 'UNKNOWN', root=True), chunk('repos', 'UNKNOWN', secret=True)])
        self.assertEqual({i['name']: i['needs'] for i in result['items']},
                         {'desktop': 'root password', 'repos': 'YubiKey touch'})
        self.assertEqual(result['unknown_chunks'], [])

    def test_a_failing_live_check_lists_the_chunk_and_names_the_check(self):
        result = build([chunk('sys_mounts', 'PENDING', checks={'shm-hardening': 'FAIL', 'tmp-hardening': 'WARN', 'ok': 'PASS'})])
        self.assertEqual(result['items'][0]['evidence'], 'failing: shm-hardening, tmp-hardening')
        self.assertIn('failing: shm-hardening', todo.render(result))

    def test_drift_alone_does_not_list_a_chunk_the_stamps_say_is_done(self):
        # DIRTY from a changed file, but the last apply with root is current (root_pending false): an agent's NOSUDO apply
        # after the owner's full one must not bring the chunk back.
        self.assertEqual(build([chunk('sys_time_dns', 'DIRTY', checks={'a': 'PASS'}, stamp=DONE)])['items'], [])

    def test_full_passing_checks_clear_a_chunk_only_when_the_catalog_says_they_cover_it(self):
        catalog = dict(CATALOG, sys_time_dns=dict(CATALOG['sys_time_dns'], owner_checks_full=['linux', 'macos']))
        row = chunk('sys_time_dns', 'APPLIED', root=True, checks={'a': 'PASS', 'b': 'N/A'})
        self.assertEqual(todo.build({'chunks': [row]}, {'logins': []}, catalog, list(catalog), rollout)['items'], [])
        self.assertEqual(self.names(build([row])), ['sys_time_dns'])
        failing = chunk('sys_time_dns', 'APPLIED', root=True, checks={'a': 'PASS', 'b': 'FAIL'})
        self.assertEqual(self.names(todo.build({'chunks': [failing]}, {'logins': []}, catalog, list(catalog), rollout)),
                         ['sys_time_dns'])
        root_only = chunk('sys_time_dns', 'APPLIED', root=True, checks={'a': 'ROOT-UNKNOWN'})
        self.assertEqual(self.names(todo.build({'chunks': [root_only]}, {'logins': []}, catalog, list(catalog), rollout)),
                         ['sys_time_dns'])

    def test_the_evidence_says_when_the_root_part_was_last_applied(self):
        stamp = {'last_success': {'nosudo': True, 'time': '2026-12-01T10:00:00Z', 'sha': 'a' * 40},
                 'last_root_success': {'nosudo': False, 'time': '2026-12-01T09:00:00Z', 'sha': 'b' * 40}}
        item = build([chunk('sys_time_dns', 'DIRTY', root=True, stamp=stamp)])['items'][0]
        self.assertEqual(item['evidence'], 'changed since the apply with root on 2026-12-01 (bbbbbbb)')
        never = build([chunk('sys_time_dns', 'DIRTY', root='never', stamp={'last_success': stamp['last_success']})])['items'][0]
        self.assertEqual(never['evidence'], 'no complete apply with root here yet')

    def test_secret_and_root_flags_say_what_is_needed(self):
        got = {i['name']: i['needs'] for i in build([chunk('agents', 'DIRTY', root=True, secret=True),
                                                    chunk('repos', 'APPLIED', secret=True),
                                                    chunk('chrome', 'APPLIED', root=True)])['items']}
        self.assertEqual(got, {'agents': 'root password and YubiKey touch', 'repos': 'YubiKey touch',
                               'chrome': 'root password'})

    def test_a_secret_step_of_a_root_chunk_asks_for_both(self):
        # Applied with sudo and NOKEY=1: only the secret step is left, but make apply asks for the password again.
        result = build([chunk('sys_optional', 'UNKNOWN', secret=True, stamp=DONE)])
        self.assertEqual(result['items'][0]['needs'], 'root password and YubiKey touch')

    def test_a_failed_owner_apply_keeps_the_chunk_listed_and_says_why(self):
        item = build([chunk('sys_time_dns', 'DIRTY', root='never', stamp=DONE)])['items'][0]
        self.assertIn('did not finish', item['evidence'])

    def test_a_chunk_never_applied_here_with_one_passing_check_is_unknown_not_hidden(self):
        result = build([chunk('sys_mounts', 'APPLIED', checks={'a': 'PASS'})])
        self.assertEqual((result['items'], result['unknown_chunks']), ([], ['sys_mounts']))

    def test_a_secret_only_step_does_not_claim_the_root_part_changed(self):
        item = build([chunk('sys_optional', 'DIRTY', secret=True, stamp=DONE)])['items'][0]
        self.assertNotIn('with root', item['evidence'])
        self.assertIn('with key', item['evidence'])

    def test_a_change_to_a_file_every_chunk_shares_does_not_relist_a_chunk_whose_checks_pass(self):
        self.assertEqual(build([chunk('sys_time_dns', 'DIRTY', root='shared', checks={'a': 'PASS'}, stamp=DONE)])['items'], [])
        self.assertEqual(self.names(build([chunk('sys_time_dns', 'DIRTY', root='shared', stamp=DONE)])), ['sys_time_dns'])
        self.assertEqual(self.names(build([chunk('sys_time_dns', 'DIRTY', root='owned', checks={'a': 'PASS'}, stamp=DONE)])),
                         ['sys_time_dns'])

    def test_checks_that_all_came_back_unknown_are_called_out(self):
        row = chunk('sys_mounts', 'UNKNOWN', checks={'a': 'UNKNOWN', 'b': 'UNKNOWN'})
        self.assertFalse(build([row])['checks_ran'])
        self.assertIn('did not run', todo.render(build([row])))
        self.assertTrue(build([chunk('sys_mounts', 'UNKNOWN', checks={'a': 'PASS'})])['checks_ran'])

    def test_full_checks_count_only_on_the_platforms_the_catalog_names(self):
        entry = dict(CATALOG['sys_time_dns'], owner_checks_full=['macos'])
        self.assertTrue(rollout.checks_are_full(entry, linux=False))
        self.assertFalse(rollout.checks_are_full(entry, linux=True))
        self.assertFalse(rollout.checks_are_full(CATALOG['sys_time_dns'], linux=False))

    def test_a_login_and_the_check_that_reports_it_are_listed_once(self):
        rows = [{'name': 'registry-redhat-machine', 'title': 'Registry', 'state': 'missing', 'fix': 'podman login'}]
        row = chunk('containers', 'DIRTY', checks={'podman-machine-registry-login': 'FAIL'}, stamp=DONE)
        self.assertEqual([i['name'] for i in build([row], rows)['items']], ['registry-redhat-machine'])
        other = chunk('containers', 'DIRTY', checks={'podman-machine-registry-login': 'FAIL', 'x': 'FAIL'}, stamp=DONE)
        self.assertEqual(build([other], rows)['items'][0]['evidence'], 'failing: x')

    def test_a_failed_smoke_run_is_called_out_even_when_no_check_reads_unknown(self):
        state = {'chunks': [chunk('sys_mounts', 'UNKNOWN', checks={'a': 'N/A'})], 'smoke_failed': True}
        self.assertIn('did not run', todo.render(todo.build(state, {'logins': []}, CATALOG, list(CATALOG), rollout)))

    def test_high_risk_and_reboot_chunks_carry_a_note(self):
        notes = {i['name']: i['note'] for i in build([chunk('sys_lockdown', 'PENDING', checks={'k': 'FAIL'}), chunk('sys_mounts', 'PENDING', checks={'m': 'FAIL'})])['items']}
        self.assertIn('type the chunk name', notes['sys_mounts'])
        self.assertIn('reboot', notes['sys_lockdown'])

    def test_a_chunk_that_is_not_enabled_is_skipped(self):
        self.assertEqual(self.names(build([chunk('sys_time_dns', 'DIRTY', root=True)], enabled=['dotfiles'])), [])

    def test_only_a_login_that_needs_the_owner_is_listed_with_its_fix(self):
        rows = [{'name': 'gh', 'title': 'GitHub CLI', 'state': 'ok', 'fix': 'gh auth login'},
                {'name': 'acli', 'title': 'Jira', 'state': 'missing', 'fix': 'make acli-login', 'detail': 'not logged in'},
                {'name': 'netbird', 'title': 'NetBird', 'state': 'unknown', 'fix': 'netbird-login'}]
        result = build([], rows)
        self.assertEqual([(i['name'], i['command']) for i in result['items']], [('acli', 'make acli-login')])

    def test_command_line_reads_files_and_prints_json(self):
        with tempfile.TemporaryDirectory() as directory:
            state, logins = Path(directory) / 's.json', Path(directory) / 'l.json'
            state.write_text(json.dumps({'chunks': [chunk('sys_time_dns', 'DIRTY', root=True)]}))
            logins.write_text(json.dumps({'logins': []}))
            out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/owner-todo.py'), '--json', '--state', str(state),
                                  '--logins', str(logins)], capture_output=True, text=True, timeout=120)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)['items'][0]['command'], 'make apply CHUNK=sys_time_dns')


if __name__ == '__main__':
    unittest.main()
