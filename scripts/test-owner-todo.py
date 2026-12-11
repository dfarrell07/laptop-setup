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


def chunk(name, state='APPLIED', root=False, secret=False):
    return {'name': name, 'state': state, 'root_pending': root, 'secret_pending': secret}


def build(chunks, logins=(), enabled=None):
    return todo.build({'chunks': chunks}, {'logins': list(logins)}, CATALOG, enabled or list(CATALOG), rollout)


class OwnerTodoTests(unittest.TestCase):
    def names(self, result):
        return [item['name'] for item in result['items']]

    def test_the_dnf_automatic_chunk_is_listed_by_its_real_name(self):
        result = build([chunk('sys_time_dns', 'DIRTY')])
        self.assertEqual(result['items'][0]['command'], 'make apply CHUNK=sys_time_dns')
        self.assertEqual(result['items'][0]['needs'], 'root password')
        self.assertNotIn('CHUNK=system ', todo.render(result) + ' ')

    def test_every_listed_command_names_a_chunk_that_exists(self):
        every = [chunk(name, 'PENDING', root=True, secret=True) for name in CATALOG]
        for item in build(every)['items']:
            self.assertIn(item['command'].split('CHUNK=')[1], CATALOG)

    def test_what_an_agent_can_apply_itself_is_not_listed(self):
        self.assertEqual(self.names(build([chunk('dotfiles', 'DIRTY'), chunk('distrobox', 'PENDING')])), [])

    def test_applied_and_unknown_chunks_are_not_tasks_and_unknown_ones_are_counted(self):
        result = build([chunk('sys_usbguard', 'APPLIED'), chunk('sys_mounts', 'UNKNOWN')])
        self.assertEqual(result['items'], [])
        self.assertEqual(result['unknown_chunks'], ['sys_mounts'])
        self.assertIn('Nothing needs you', todo.render(result))
        self.assertIn('1 chunks have no recorded state', todo.render(result))

    def test_an_unknown_chunk_with_a_recorded_pending_step_is_listed(self):
        # A chunk with no no-root check stays UNKNOWN after a NOSUDO=1 or NOKEY=1 apply; the stamp still says what is left.
        result = build([chunk('desktop', 'UNKNOWN', root=True), chunk('repos', 'UNKNOWN', secret=True)])
        self.assertEqual({i['name']: i['needs'] for i in result['items']},
                         {'desktop': 'root password', 'repos': 'YubiKey touch'})
        self.assertEqual(result['unknown_chunks'], [])

    def test_secret_and_root_flags_say_what_is_needed(self):
        got = {i['name']: i['needs'] for i in build([chunk('agents', 'DIRTY', root=True, secret=True),
                                                    chunk('repos', 'APPLIED', secret=True),
                                                    chunk('chrome', 'APPLIED', root=True)])['items']}
        self.assertEqual(got, {'agents': 'root password and YubiKey touch', 'repos': 'YubiKey touch',
                               'chrome': 'root password'})

    def test_a_secret_step_of_a_root_chunk_asks_for_both(self):
        # Applied with sudo and NOKEY=1: only the secret step is left, but make apply asks for the password again.
        result = build([chunk('sys_optional', 'UNKNOWN', secret=True)])
        self.assertEqual(result['items'][0]['needs'], 'root password and YubiKey touch')

    def test_high_risk_and_reboot_chunks_carry_a_note(self):
        notes = {i['name']: i['note'] for i in build([chunk('sys_lockdown', 'PENDING'), chunk('sys_mounts', 'PENDING')])['items']}
        self.assertIn('type the chunk name', notes['sys_mounts'])
        self.assertIn('reboot', notes['sys_lockdown'])

    def test_a_chunk_that_is_not_enabled_is_skipped(self):
        self.assertEqual(self.names(build([chunk('sys_time_dns', 'DIRTY')], enabled=['dotfiles'])), [])

    def test_only_a_login_that_needs_the_owner_is_listed_with_its_fix(self):
        rows = [{'name': 'gh', 'title': 'GitHub CLI', 'state': 'ok', 'fix': 'gh auth login'},
                {'name': 'acli', 'title': 'Jira', 'state': 'missing', 'fix': 'make acli-login', 'detail': 'not logged in'},
                {'name': 'netbird', 'title': 'NetBird', 'state': 'unknown', 'fix': 'netbird-login'}]
        result = build([], rows)
        self.assertEqual([(i['name'], i['command']) for i in result['items']], [('acli', 'make acli-login')])

    def test_command_line_reads_files_and_prints_json(self):
        with tempfile.TemporaryDirectory() as directory:
            state, logins = Path(directory) / 's.json', Path(directory) / 'l.json'
            state.write_text(json.dumps({'chunks': [chunk('sys_time_dns', 'DIRTY')]}))
            logins.write_text(json.dumps({'logins': []}))
            out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/owner-todo.py'), '--json', '--state', str(state),
                                  '--logins', str(logins)], capture_output=True, text=True, timeout=120)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)['items'][0]['command'], 'make apply CHUNK=sys_time_dns')


if __name__ == '__main__':
    unittest.main()
