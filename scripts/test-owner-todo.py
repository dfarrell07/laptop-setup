#!/usr/bin/env python3
"""owner-todo lists only a YubiKey touch, the root password or a login, with exact commands and real chunk names."""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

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
    def setUp(self):  # the wording and the checks differ by platform: these tests describe Linux
        patcher = mock.patch.object(rollout, 'host_is_linux', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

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
        self.assertIn('Nothing is confirmed left for you', todo.render(result))  # an unchecked chunk is not 'nothing'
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

    def test_a_root_step_of_a_chunk_whose_key_part_is_done_skips_the_touch(self):
        item = build([chunk('containers', 'DIRTY', root=True, stamp=DONE)])['items'][0]
        self.assertEqual((item['needs'], item['command']), ('root password', 'make apply CHUNK=containers NOKEY=1'))
        # a failing check may be a secret task's: keep the touch
        item = build([chunk('containers', 'DIRTY', root=True, checks={'podman': 'FAIL'}, stamp=DONE)])['items'][0]
        self.assertEqual((item['needs'], item['command']), ('root password and YubiKey touch', 'make apply CHUNK=containers'))
        # a failing check that a listed login covers may be a secret task's too (the registry token): keep the touch
        rows = [{'name': 'registry-redhat-machine', 'title': 'Registry', 'state': 'missing', 'fix': 'make containers'}]
        row = chunk('containers', 'DIRTY', root=True, checks={'podman-machine-registry-login': 'FAIL'}, stamp=DONE)
        item = next(i for i in build([row], rows)['items'] if i['kind'] == 'chunk')
        self.assertEqual(item['command'], 'make apply CHUNK=containers')

    def test_a_chunk_whose_apply_reads_no_vault_field_here_needs_no_touch(self):
        # e.g. agents on a personal profile: machine-state says its apply selects no secret, so an agent applies it
        result = build([dict(chunk('repos', 'DIRTY', secret='never', stamp=DONE), key_needed=False)])
        self.assertEqual(self.names(result), [])
        item = build([dict(chunk('agents', 'DIRTY', root=True, stamp=DONE), key_needed=False)])['items'][0]
        self.assertEqual((item['needs'], item['command']), ('root password', 'make apply CHUNK=agents'))

    def test_a_secret_step_of_a_root_chunk_asks_for_both(self):
        # Applied with sudo and NOKEY=1: only the secret step is left. A system chunk cannot run without sudo, so make
        # apply asks for the password again.
        result = build([chunk('sys_optional', 'UNKNOWN', secret=True, stamp=DONE)])
        self.assertEqual(result['items'][0]['needs'], 'root password and YubiKey touch')
        self.assertEqual(result['items'][0]['command'], 'make apply CHUNK=sys_optional')
        # nor NOKEY=1 for a system chunk whose root part is left: its GRUB tasks are secret and root
        item = build([chunk('sys_optional', 'DIRTY', root=True, secret=True, stamp=DONE)])['items'][0]
        self.assertEqual(item['command'], 'make apply CHUNK=sys_optional')

    def test_a_key_step_of_a_chunk_that_can_run_without_sudo_skips_the_password(self):
        item = build([chunk('containers', 'UNKNOWN', secret=True, stamp=DONE)])['items'][0]
        self.assertEqual((item['needs'], item['command']), ('YubiKey touch', 'make apply CHUNK=containers NOSUDO=1'))
        # a failing check may be a root task's: the full apply
        item = build([chunk('containers', 'DIRTY', secret=True, checks={'podman': 'FAIL'}, stamp=DONE)])['items'][0]
        self.assertEqual((item['needs'], item['command']), ('root password and YubiKey touch', 'make apply CHUNK=containers'))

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

    def test_a_config_change_clears_a_chunk_only_when_its_checks_are_full_and_pass(self):
        # make usb-add writes config.yml: partial checks cannot see a new rule, so they never clear it (they do clear 'shared')
        row = chunk('sys_time_dns', 'DIRTY', root='config', checks={'a': 'PASS'}, stamp=DONE)
        item = build([row])['items'][0]
        self.assertIn('(config.yml)', item['evidence'])
        with mock.patch.object(rollout, 'checks_are_full', return_value=True):
            self.assertEqual(build([row])['items'], [])
            self.assertEqual(build([chunk('sys_time_dns', 'DIRTY', root='config', checks={'a': 'PASS', 'b': 'N/A'}, stamp=DONE)])['items'], [])
            for checks in ({'a': 'FAIL'}, {'a': 'PASS', 'b': 'WARN'}, {}, {'a': 'ROOT-UNKNOWN'}):
                bad = chunk('sys_time_dns', 'DIRTY', root='config', checks=checks, stamp=DONE)
                self.assertEqual(self.names(build([bad])), ['sys_time_dns'], checks)
        # a config reason on the key part is listed too when the checks are partial
        both = chunk('sys_optional', 'DIRTY', root='config', secret='config', checks={'a': 'PASS'}, stamp=DONE)
        self.assertEqual(self.names(build([both])), ['sys_optional'])

    def test_a_chunk_listed_for_a_shared_change_alone_says_so_with_the_file_names(self):
        row = dict(chunk('desktop', 'UNKNOWN', root='shared', stamp=DONE), shared_files={'root': ['common/tasks/x.yml', 'site.yml']})
        evidence = build([row])['items'][0]['evidence']
        self.assertIn('only shared files changed (common/tasks/x.yml, site.yml)', evidence)
        self.assertIn('(bbbbbbb)', evidence)
        many = dict(row, shared_files={'root': [f'common/{n}.yml' for n in 'abcde']})
        self.assertIn('(common/a.yml, common/b.yml, common/c.yml and 2 more)', build([many])['items'][0]['evidence'])
        both = dict(chunk('sys_optional', 'DIRTY', root='shared', secret='shared', stamp=DONE),
                    shared_files={'root': ['site.yml'], 'key': ['ansible.cfg']})
        evidence = build([both])['items'][0]['evidence']
        self.assertIn('with root on 2026-12-01 (bbbbbbb)', evidence)
        self.assertIn('only shared files changed (site.yml) since the apply with root', evidence)
        self.assertIn('only shared files changed (ansible.cfg) since the apply with key', evidence)
        self.assertNotIn('only shared', build([chunk('desktop', 'UNKNOWN', root='owned', stamp=DONE)])['items'][0]['evidence'])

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
        # relogin runs the catalog's fix in a terminal and rechecks it: one short command, however long the fix is
        self.assertEqual([(i['name'], i['command']) for i in result['items']], [('acli', 'relogin acli')])
        self.assertEqual(result['items'][0]['needs'], 'browser/SSO login')
        rows[1]['needs'] = 'YubiKey touch'  # the login catalog says what its fix asks for
        self.assertEqual(build([], rows)['items'][0]['needs'], 'YubiKey touch')

    def test_a_login_that_is_about_to_expire_is_listed_before_everything_else(self):
        rows = [{'name': 'netbird', 'title': 'NetBird', 'state': 'missing', 'fix': 'netbird-login'},
                {'name': 'konflux', 'title': 'Konflux', 'state': 'missing', 'fix': 'konflux-login'},
                {'name': 'ci-registry', 'title': 'CI registry', 'state': 'expiring', 'fix': 'ci-login'}]
        result = build([chunk('sys_time_dns', 'DIRTY', root=True)], rows)
        self.assertEqual([i['name'] for i in result['items']], ['ci-registry', 'sys_time_dns', 'netbird', 'konflux'])

    def test_a_locked_keyring_is_listed_before_an_expiring_login(self):
        rows = [{'name': 'ci-registry', 'title': 'CI registry', 'state': 'expiring', 'fix': 'ci-login'},
                {'name': 'keyring', 'title': 'Keyring', 'state': 'missing', 'fix': 'keyring-login'}]
        self.assertEqual([i['name'] for i in build([], rows)['items']], ['keyring', 'ci-registry'])
        # with no deadline the keyring stays among the other logins, after the chunks
        rows[0]['state'] = 'missing'
        result = build([chunk('sys_time_dns', 'DIRTY', root=True)], rows)
        self.assertEqual([i['name'] for i in result['items']], ['sys_time_dns', 'ci-registry', 'keyring'])

    def test_command_line_reads_files_and_prints_json(self):
        with tempfile.TemporaryDirectory() as directory:
            state, logins = Path(directory) / 's.json', Path(directory) / 'l.json'
            state.write_text(json.dumps({'chunks': [chunk('sys_time_dns', 'DIRTY', root=True)]}))
            logins.write_text(json.dumps({'logins': []}))
            out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/owner-todo.py'), '--json', '--state', str(state),
                                  '--logins', str(logins), '--actions', str(Path(directory) / 'none.yml')], capture_output=True, text=True, timeout=120)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)['items'][0]['command'], 'make apply CHUNK=sys_time_dns')


def act(**kw):
    base = {'needs': 'x', 'command': 'do it', 'why': 'because'}
    base.update(kw)
    return base


class TodoQueueTests(unittest.TestCase):
    """Steps other agents queued with todo-here are listed beside the chunk and login steps."""

    def merged(self, rows, queue):
        return todo.build({'chunks': []}, {'logins': rows}, CATALOG, list(CATALOG), rollout, queue=queue)

    def names(self, result):
        return [item['name'] for item in result['items']]

    @staticmethod
    def step(ident, command, **extra):
        return dict({'id': ident, 'uid': os.geteuid(), 'needs': ['x'], 'what': 'w', 'command': command, 'why': ''}, **extra)

    def test_queued_steps_are_listed_and_a_login_task_is_listed_once(self):
        rows = [{'name': 'acli', 'title': 'Jira', 'state': 'missing'}]
        queue = {'items': [
            {'id': 'login-acli', 'uid': os.geteuid(), 'needs': ['browser login'], 'what': 'Jira', 'command': 'relogin acli', 'why': 'blocks agents'},
            {'id': 'login-netbird', 'needs': ['browser login'], 'what': 'NetBird', 'command': 'netbird-login', 'why': 'blocks VPN'},
            {'id': 'restore-slot', 'needs': ['YubiKey touch', 'in person'], 'what': 'Restore the backup slot',
             'command': 'make setup-yubikeys', 'why': 'spare key'}]}
        result = self.merged(rows, queue)
        self.assertEqual(self.names(result), ['acli', 'login-netbird', 'restore-slot'])
        self.assertEqual(result['items'][2]['needs'], 'YubiKey touch, in person')
        self.assertEqual(result['todo_notes'], [])
        self.assertEqual(self.names(todo.build({'chunks': []}, {'logins': []}, CATALOG, list(CATALOG), rollout)), [])

    def test_a_queued_step_with_the_command_of_a_listed_login_is_shown_once_with_its_words_as_a_note(self):
        rows = [{'name': 'acli', 'title': 'Jira', 'state': 'missing'}]
        queue = {'items': [
            {'id': 'jira-relogin', 'uid': os.geteuid(), 'needs': ['browser login'], 'what': 'Renew Jira', 'command': 'cd ~/laptop-setup && relogin acli',
             'why': 'ends soon'},
            {'id': 'other', 'needs': ['x'], 'what': 'w', 'command': 'relogin acli2', 'why': ''},
            {'id': 'nocmd', 'needs': ['x'], 'what': 'w', 'command': '', 'why': ''}]}
        result = self.merged(rows, queue)
        self.assertEqual(self.names(result), ['acli', 'other', 'nocmd'])
        self.assertTrue(result['items'][0]['note'].startswith('todo-here jira-relogin: '), result['items'][0]['note'])
        self.assertTrue(result['items'][0]['note'].endswith('| ends soon'), result['items'][0]['note'])

    def test_only_a_queued_step_that_runs_exactly_a_listed_logins_fix_here_is_shown_as_that_login(self):
        rows = [{'name': 'ci-registry', 'title': 'CI', 'state': 'missing', 'fix': 'ci-login'}]
        for command in ['ci-login', 'cd ~/laptop-setup && ci-login', 'cd $HOME/laptop-setup && ci-login', 'relogin ci-registry']:
            for ident in ['q', 'login-ci-registry']:
                with self.subTest(command=command, id=ident):
                    result = self.merged(rows, {'items': [self.step(ident, command, why='CI pushes wait')]})
                    self.assertEqual(self.names(result), ['ci-registry'])
                    self.assertIn('CI pushes wait', result['items'][0]['note'])
        cases = [{'command': command} for command in (
            'echo ci-login', '# ci-login', 'ci-login-helper', 'ci-login --help', 'todo-here done ci-login', 'ssh box "ci-login"',
            'test -f x && ci-login', 'cd ~/laptop-setup || ci-login', 'cd ~/house && ci-login', 'DOCKER_CONFIG=~/.agent ci-login',
            'ci-login  # on the Mac mini', 'ci-login (only if the token is old)')]
        cases += [{'what': 'On the Mac: CI login'}, {'why': 'run this on the MacBook'}, {'why': 'the old laptop has no login'},
                  {'uid': os.geteuid() + 1}, {'id': 'login-ci-registry', 'why': 'on the Mac mini, its token expired'}]
        for change in cases:
            with self.subTest(**change):
                result = self.merged(rows, {'items': [dict(self.step('q', 'ci-login'), **change)]})
                self.assertEqual(len(result['items']), 2)
        own = {'items': [self.step('login-ci-registry', 'relogin ci-registry', by='logins', why='expired')]}
        self.assertEqual([i['note'] for i in self.merged(rows, own)['items']], [''])  # queued by `logins --todo`: nothing to add

    def test_commands_that_cannot_be_pasted_are_flagged_on_the_step(self):
        bad = ['', 'make yubikey-sync', 'cd ~/src/dfarrell07/laptop-setup && make x', 'cd ~/laptop-setup && make a (only if not joined)',
               'see docs/foundation.md', 'edit ~/x', 'open the settings page', 'go to github.com', 'make']
        good = ['cd ~/laptop-setup && make yubikey-sync', 'drive-pull auth owner', 'chrome-agents https://github.com/login',
                'open -a Tailscale', 'open https://github.com/login', 'go install example.test/x@v1', 'make  -C ~/laptop-setup x', 'make-it-so now']
        for command in bad:
            self.assertTrue(todo.command_problem(command), command)
        for command in good:
            self.assertEqual(todo.command_problem(command), '', command)
        self.assertEqual(todo.command_problem('open https://gitlab.example/keys and remove it', 'browser login'), '')
        self.assertTrue(todo.command_problem('', 'browser login'))
        queue = {'items': [{'id': 'a', 'needs': ['x'], 'what': 'w', 'command': 'make yubikey-sync', 'why': 'because'}]}
        note = self.merged([], queue)['items'][0]['note']
        self.assertTrue(note.startswith('WARNING, fix the step: make runs'), note)
        self.assertTrue(note.endswith('because'), note)

    def test_a_mirror_for_another_machine_is_not_hidden_behind_a_listed_step(self):
        actions = {'notes': act(probe={'argv': ['p']}, command='make agent-notes-init')}
        probe = lambda p, state: ('todo', '')
        queue = {'items': [{'id': 'notes-mac', 'needs': ['x'], 'what': 'ON THE MAC: set up the notes store', 'uid': os.geteuid(),
                            'command': 'cd ~/laptop-setup && make agent-notes-init', 'why': 'Mac step'}]}
        same = {'items': [dict(queue['items'][0], id='notes-here', what='Set up the notes store', why='first touch')]}
        with mock.patch.object(rollout, 'host_is_linux', return_value=True):
            mac = todo.build({'chunks': []}, {'logins': []}, CATALOG, list(CATALOG), rollout, actions=actions, acks={}, probe=probe, queue=queue)
            here = todo.build({'chunks': []}, {'logins': []}, CATALOG, list(CATALOG), rollout, actions=actions, acks={}, probe=probe, queue=same)
        self.assertEqual(len(mac['items']), 2)
        self.assertEqual(len(here['items']), 1)
        self.assertIn('cd ~/laptop-setup && make agent-notes-init', here['items'][0]['note'])  # its words and command are kept whole
        self.assertIn('Set up the notes store', here['items'][0]['note'])

    def test_two_queued_steps_are_never_shown_as_one(self):
        for one, other in [('cd ~/health && make yubikey-sync', 'cd ~/house && make yubikey-sync'), ('relogin gh', 'relogin gh')]:
            with self.subTest(command=one):
                queue = {'items': [self.step('first', one), self.step('second', other)]}
                self.assertEqual(self.names(self.merged([], queue)), ['first', 'second'])

    def test_a_queued_step_for_another_folder_or_machine_stays_beside_the_listed_step(self):
        actions = {'sync': act(probe={'argv': ['p']}, command='make yubikey-sync')}
        step = self.step('q', 'cd ~/laptop-setup && make yubikey-sync', why='keys changed')
        cases = [({'account': 'daniel', 'by': 'Mac Setup'}, ['sync']), ({'command': 'cd ~/house && make yubikey-sync'}, ['sync', 'q']),
                 ({'command': 'make yubikey-sync'}, ['sync', 'q']),  # which checkout is not said
                 ({'why': 'the Mac mini has the old keys'}, ['sync', 'q'])]
        for change, shown in cases:
            with self.subTest(change=change), mock.patch.object(rollout, 'host_is_linux', return_value=True):
                result = todo.build({'chunks': []}, {'logins': []}, CATALOG, list(CATALOG), rollout, actions=actions, acks={},
                                    probe=lambda p, state: ('todo', ''), queue={'items': [dict(step, **change)]})
                self.assertEqual([name.split(' [')[0] for name in self.names(result)], shown)

    def test_a_second_queued_step_with_the_listed_steps_command_is_shown_on_its_own(self):
        actions = {'sync': act(probe={'argv': ['p']}, command='make yubikey-sync')}
        queue = {'items': [self.step('first', 'cd ~/laptop-setup && make yubikey-sync', why='keys changed'),
                           self.step('second', 'cd ~/laptop-setup && make yubikey-sync', why='keys changed again')]}
        with mock.patch.object(rollout, 'host_is_linux', return_value=True):
            result = todo.build({'chunks': []}, {'logins': []}, CATALOG, list(CATALOG), rollout, actions=actions, acks={},
                                probe=lambda p, state: ('todo', ''), queue=queue)
        self.assertEqual(['sync', 'second'], [name.split(' [')[0] for name in self.names(result)])
        self.assertIn('first', result['items'][0]['note'])
        self.assertNotIn('second', result['items'][0]['note'])

    def test_a_queued_step_with_extra_commands_stays_beside_the_listed_step(self):
        actions = {'notes': act(probe={'argv': ['p']}, command='make agent-notes-init')}
        probe = lambda p, state: ('todo', '')
        queue = {'items': [
            {'id': 'agent-notes-init-thinkpad', 'needs': ['x'], 'what': 'Set up notes', 'uid': os.geteuid(),
             'command': 'cd ~/laptop-setup && make agent-notes-init', 'why': 'first touch'},
            {'id': 'agent-notes-init-mac', 'needs': ['x'], 'what': 'Set up notes on the Mac', 'uid': os.geteuid(),
             'command': 'make vault-join && make agent-notes-init', 'why': 'join first'}]}
        with mock.patch.object(rollout, 'host_is_linux', return_value=True):
            result = todo.build({'chunks': []}, {'logins': []}, CATALOG, list(CATALOG), rollout, actions=actions, acks={}, probe=probe, queue=queue)
        names = [i['name'] for i in result['items']]
        self.assertNotIn('agent-notes-init-thinkpad', names)
        self.assertIn('agent-notes-init-mac', names)
        self.assertEqual(len(names), 2)

    def test_a_long_why_is_shown_whole_and_wrapped(self):
        why = ' '.join(f'word{n:03d}' for n in range(190))[:1500]
        queue = {'items': [{'id': 'held', 'needs': ['x'], 'what': 'w', 'command': 'cd ~/laptop-setup && make yubikey-sync', 'why': why}]}
        result = self.merged([], queue)
        text = todo.render(result)
        lines = text.splitlines()
        lines = lines[next(n for n, line in enumerate(lines) if line.startswith('- held')) + 1:]
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(len(line) <= 110 for line in lines))
        self.assertEqual(' '.join(line.strip() for line in lines), 'w | ' + why)
        longer = self.merged([], {'items': [dict(queue['items'][0], why='x' * 2000)]})['items'][0]['note']
        self.assertEqual(len(longer), 1600)  # todo-here's own cap on a reason

    def test_a_command_copied_into_a_listed_step_is_not_split_across_lines(self):
        glue = todo.wrap_detail('a ' * 60 + '| cd ~/laptop-setup && make agent-notes-init | ' + 'b ' * 60)
        self.assertTrue(any('cd ~/laptop-setup && make agent-notes-init' in line for line in glue), glue)
        self.assertTrue(all(len(line) <= 110 for line in glue))

    def test_make_with_c_is_a_runnable_command_and_a_flagged_step_says_so_on_the_next_line(self):
        self.assertEqual(todo.command_problem('make -C ~/laptop-setup yubikey-sync'), '')
        item = {'kind': 'todo', 'name': 'a', 'command': 'make x', 'why': 'w', 'problem': True}
        self.assertIn('WARNING', todo.next_text(item))
        self.assertNotIn('WARNING', todo.next_text(dict(item, problem=False)))

    def test_a_same_named_task_with_another_command_is_not_hidden(self):
        rows = [{'name': 'acli', 'state': 'missing'}]
        other = {'items': [{'id': 'login-acli', 'needs': ['browser login'], 'what': 'x', 'command': 'something else', 'why': ''}]}
        self.assertEqual(self.names(self.merged(rows, other)), ['acli', 'login-acli'])

    def test_another_accounts_login_task_is_not_hidden_and_names_its_account(self):
        rows = [{'name': 'acli', 'state': 'missing'}]
        other = {'items': [{'id': 'login-acli', 'uid': os.geteuid() + 1, 'account': 'work', 'by': 'logins',
                            'needs': ['browser login'], 'what': 'x', 'command': 'relogin acli', 'why': ''}]}
        result = self.merged(rows, other)
        self.assertEqual(self.names(result), ['acli', 'login-acli [work, logins]'])
        self.assertIn('login-acli [work, logins]', todo.render(result))

    def test_the_label_names_the_account_only_when_it_is_not_the_owners_and_keeps_the_whole_by(self):
        by = 'Old Laptop Backup (ThinkPad) (checked by Todo Auditor).'.ljust(60, '.')  # todo-here's longest `by`
        row = {'needs': ['in person'], 'what': 'w', 'command': 'cd ~/laptop-setup && make x', 'why': '', 'by': by, 'account': 'dfarrell'}
        self.assertEqual(len(by), 60)
        for uid, label in ((os.geteuid(), f'a [{by}]'), (os.geteuid() + 1, f'a [dfarrell, {by}]')):
            with self.subTest(uid=uid):
                self.assertEqual(self.names(self.merged([], {'items': [dict(row, id='a', uid=uid)]})), [label])
        self.assertEqual(self.names(self.merged([], {'items': [dict(row, id='a', uid=os.geteuid(), by=by + 'x')]})), [f'a [{by}]'])

    def test_only_fresh_good_logins_clear_their_generated_reminders(self):
        reminder = self.step('login-claude', 'relogin claude', by='logins')
        queue = {'items': [reminder, dict(reminder, by='manual'), dict(reminder, uid=os.geteuid() + 1, account='work'),
                           dict(reminder, command='another command')]}
        for state in ('ok', 'n/a', 'unknown'):
            logins = {'logins': [{'name': 'claude', 'state': state}]}
            for live in (True, False):
                with self.subTest(state=state, live=live):
                    result = todo.build({'chunks': []}, logins, CATALOG, list(CATALOG), rollout, live=live, queue=queue)
                    self.assertEqual(len(result['items']), 3 if live and state != 'unknown' else 4)
                    self.assertIn('login-claude [work, logins]', self.names(result))
                    self.assertIn('login-claude [manual]', self.names(result))
                    self.assertIn('another command', [item['command'] for item in result['items']])

    def test_brief_uses_a_live_login_answer_even_with_cached_smoke_checks(self):
        queue = {'items': [self.step('login-claude', 'relogin claude', by='logins')]}
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(todo, 'live_todo', return_value=queue), \
                mock.patch.object(todo, 'live_state', return_value={'chunks': []}), mock.patch.object(todo, 'write_count') as write, \
                mock.patch.object(todo, 'live_logins', return_value={'logins': [{'name': 'claude', 'state': 'ok'}]}), \
                contextlib.redirect_stdout(io.StringIO()):
            none = write_registry(directory, 'owner_actions: {}\n')
            todo.main(['--brief', '--actions', str(none)])
        self.assertEqual(self.names(write.call_args.args[0]), [])

    def test_a_queued_login_task_stays_while_the_login_row_is_not_listed(self):
        rows = [{'name': 'acli', 'state': 'ok'}]
        queued = {'items': [{'id': 'login-acli', 'needs': ['browser login'], 'what': 'x', 'command': 'relogin acli', 'why': ''}]}
        self.assertEqual(self.names(self.merged(rows, queued)), ['login-acli'])

    def test_a_queued_name_that_matches_a_step_neither_blocks_nor_waits(self):
        queue = {'items': [{'id': 'reboot', 'needs': ['x'], 'what': 'w', 'command': 'c', 'why': ''},
                           {'id': 'sys_time_dns', 'needs': ['x'], 'what': 'w', 'command': 'c', 'why': ''}]}
        actions = {'prep': act(before='sys_time_dns', probe={'argv': ['p']}, command='do prep'),
                   'reboot': act(before='sys_time_dns', probe={'argv': ['r']}, command='reboot now')}
        probe = lambda p, state: ('todo', '')
        with mock.patch.object(rollout, 'host_is_linux', return_value=True):
            result = todo.build({'chunks': [chunk('sys_time_dns', 'DIRTY', root=True)]}, {'logins': []}, CATALOG, list(CATALOG), rollout,
                                actions=actions, acks={}, probe=probe, queue=queue)
        blocked = {(i['kind'], i['name']): i['blocked_by'] for i in result['items']}
        self.assertEqual(blocked[('chunk', 'sys_time_dns')], ['prep', 'reboot'])  # only the real steps block it, not the queued items
        self.assertEqual(blocked[('action', 'reboot')], [])
        self.assertEqual([i['blocked_by'] for i in result['items'] if i['kind'] == 'todo'], [[], []])

    def test_next_and_brief_name_the_account_of_a_queued_step_and_fall_back_to_what(self):
        queue = {'items': [{'id': 'restore', 'uid': os.geteuid() + 1, 'account': 'work', 'by': 'health', 'needs': ['in person'],
                            'what': 'Restore the slot', 'command': '', 'why': ''}]}
        result = self.merged([], queue)
        label = 'Next (todo-here item restore [work, health]): '
        self.assertIn('Restore the slot', todo.render(result))  # no command: the step is flagged and says what it is
        self.assertTrue(todo.brief(result).endswith('Restore the slot'))
        queue['items'][0]['command'] = 'make x' * 60  # a long command: the label is before it, so the command is the whole end of the line
        self.assertTrue(todo.render(self.merged([], queue)).split('\n')[0].endswith(': ' + 'make x' * 60))

    def test_a_lone_surrogate_in_a_queued_step_cannot_crash_output(self):
        queue = json.loads('{"items": [{"id": "x\\ud800", "needs": ["a\\udfff"], "what": "w\\ud83d", "command": "c\\ud800", "why": "y"}]}')
        result = self.merged([], queue)
        for text in (todo.render(result), todo.steps_text(result), todo.brief(result)):
            text.encode('utf-8')

    def test_stderr_warnings_from_todo_here_become_notes(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(Path, 'home', return_value=Path(directory)):
            tool = Path(directory) / '.local/bin/todo-here'
            tool.parent.mkdir(parents=True)
            tool.write_text('#!/bin/sh\necho "warning: spool is owned by 1234" >&2\necho \'{"items": []}\'\n')
            tool.chmod(0o700)
            result = self.merged([], todo.live_todo())
            self.assertEqual(result['todo_notes'], ['warning: spool is owned by 1234'])
            tool.write_text('#!/bin/sh\necho "ignored: spool/501 is not owned by that account" >&2\n'
                            'echo \'{"items": [], "ignored": 1, "notes": ["ignored: spool/501 is not owned by that account"]}\'\n')
            self.assertEqual(todo.live_todo()['notes'], ['ignored: spool/501 is not owned by that account'])  # not counted twice
            tool.write_text('#!/bin/sh\necho "todo-here: ignored: spool/501 is not owned by that account" >&2\n'
                            'echo "todo-here: ignored 1 spool entries (a top-level file, ...)" >&2\n'
                            'echo "todo-here: warning: spool is owned by 1234" >&2\n'
                            'echo \'{"items": [], "ignored": 1, "notes": ["ignored: spool/501 is not owned by that account"]}\'\n')
            self.assertEqual(todo.live_todo()['notes'], ['ignored: spool/501 is not owned by that account', 'warning: spool is owned by 1234'])

    def test_a_stalled_todo_here_times_out_and_counts_as_unchecked(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(Path, 'home', return_value=Path(directory)):
            tool = Path(directory) / '.local/bin/todo-here'
            tool.parent.mkdir(parents=True)
            tool.write_text('#!/bin/sh\nexec sleep 30\n')
            tool.chmod(0o700)
            answer = todo.live_todo(1)
            self.assertEqual(answer['failed'], 'timed out after 1 s')
            self.assertEqual(todo.unknown_total(self.merged([], answer)), 1)

    def test_the_brief_and_watch_runs_give_todo_here_short_budgets(self):
        with tempfile.TemporaryDirectory() as directory:
            state, logins = Path(directory) / 's.json', Path(directory) / 'l.json'
            state.write_text(json.dumps({'chunks': []}))
            logins.write_text('{"logins": []}')
            none = write_registry(directory, 'owner_actions: {}\n')
            for flag, seconds in (('--brief', todo.BRIEF_TODO_SECONDS), ('--watch', 10), ('--count', 30)):
                with mock.patch.object(todo, 'live_todo', return_value={'items': []}) as live, \
                        mock.patch.object(todo, 'live_state', return_value={'chunks': []}), mock.patch.object(todo, 'write_count'), \
                        mock.patch.object(todo, 'live_logins', return_value={'logins': []}), contextlib.redirect_stdout(io.StringIO()):
                    todo.main([flag, '--actions', str(none)] + (['--rounds', '1'] if flag == '--watch' else []))
                live.assert_called_with(seconds)

    def test_a_link_swapped_in_after_the_stat_is_not_read_through(self):
        with tempfile.TemporaryDirectory() as directory:
            spool, outside = Path(directory) / 'spool', Path(directory) / 'elsewhere'
            (spool / '501').mkdir(parents=True)
            outside.mkdir()
            (outside / 'marker.json').write_text('{}')
            real_open = os.open

            def swap(path, flags, *args, **kwargs):
                if kwargs.get('dir_fd') is not None and path == '501':  # between the walk's stat and its open of the folder
                    os.rmdir(spool / '501')
                    (spool / '501').symlink_to(outside)
                return real_open(path, flags, *args, **kwargs)

            with mock.patch.object(os, 'open', swap):
                rows = [row[0] for row in todo.signature([], [spool])]
            self.assertFalse([name for name in rows if 'marker.json' in name])

    def test_watch_redraws_when_the_queue_changes_and_nothing_else_does(self):
        with tempfile.TemporaryDirectory() as directory:
            state, logins, queue = (Path(directory) / n for n in ('s.json', 'l.json', 't.json'))
            state.write_text(json.dumps({'chunks': []}))
            logins.write_text('{"logins": []}')
            queue.write_text('{"items": []}')
            none = write_registry(directory, 'owner_actions: {}\n')
            row = {'id': 'restore-slot', 'needs': ['in person'], 'what': 'Restore', 'command': 'make -C ~/laptop-setup x', 'why': 'y'}
            steps = iter([{'items': [row]}, {'items': []}])
            def edit(_):
                queue.write_text(json.dumps(next(steps)))
            out = io.StringIO()
            with mock.patch('time.sleep', edit), contextlib.redirect_stdout(out), mock.patch.object(sys.stdout, 'isatty', create=True, return_value=False):
                todo.main(['--watch', '--rounds', '3', '--state', str(state), '--logins', str(logins), '--todo', str(queue), '--actions', str(none)])
            text = out.getvalue()
            self.assertEqual(text.count('Nothing needs you'), 2)
            self.assertEqual(text.count('Next (todo-here item restore-slot): make -C ~/laptop-setup x'), 1)

    def test_the_spool_signature_sees_an_item_added_in_an_account_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            spool = Path(directory) / 'spool'
            (spool / '501').mkdir(parents=True)
            item = spool / '501' / 'restore-slot.json'
            item.write_text('{}')
            before = todo.signature([], [spool])
            for change in (lambda: item.write_text('{"a": 1}'), lambda: os.chmod(spool / '501', 0o777)):  # the folder's own mtime kept
                folder = (spool / '501').stat()
                change()
                os.utime(spool / '501', ns=(folder.st_atime_ns, folder.st_mtime_ns))
                self.assertNotEqual(todo.signature([], [spool]), before)
                before = todo.signature([], [spool])
            outside = Path(directory) / 'elsewhere'
            outside.mkdir()
            (outside / 'x.json').write_text('{}')
            (spool / '502').symlink_to(outside)  # a linked account folder is not followed
            linked = todo.signature([], [spool])
            (outside / 'x.json').write_text('{"changed": true}')
            self.assertEqual(todo.signature([], [spool]), linked)
            (spool / '501').rename(spool / '501-real')  # the account folder swapped for a link: not read through
            (spool / '501').symlink_to(outside)
            self.assertNotIn(str(spool / '501' / 'x.json'), [row[0] for row in todo.signature([], [spool])])
            # ordinary watched inputs are followed through a link: editing the registry behind it is a change
            target, link = Path(directory) / 'real.yml', Path(directory) / 'link.yml'
            target.write_text('a')
            link.symlink_to(target)
            plain = todo.signature([link])
            target.write_text('bb')
            self.assertNotEqual(todo.signature([link]), plain)
            tool = Path(directory) / '.local/bin/todo-here'
            tool.parent.mkdir(parents=True)
            tool.write_text(f'#!/bin/sh\necho {spool}\n')
            tool.chmod(0o700)
            with mock.patch.object(Path, 'home', return_value=Path(directory)):
                self.assertEqual(todo.queue_paths(), ([], [spool]))
                self.assertEqual(todo.queue_paths(canned=True), ([], []))
            self.assertEqual(todo.queue_paths('/x/q.json'), ([Path('/x/q.json')], []))

    def test_malformed_rows_are_skipped_and_counted_without_a_crash(self):
        queue = {'items': [None, 'x', {'id': 3}, {'id': 'nocommand', 'what': 'w', 'command': None}, {'id': 'nowhat', 'what': 7, 'command': 'c'},
                           {'id': 'good', 'needs': [1, 'root password'], 'what': 'w', 'command': 'c', 'why': []}]}
        result = self.merged([], queue)
        self.assertEqual([(i['name'], i['needs'], i['why'], i['command'], i['note']) for i in result['items']],
                         [('good', 'root password', 'w', 'c', '')])
        self.assertEqual(result['todo_notes'], ['5 items skipped: malformed'])
        for bad in ({'items': None}, {'items': 'oops'}, [], None):  # None is a queue that read as JSON null
            result = self.merged([], bad)
            self.assertEqual(result['todo_notes'], ['queue unreadable: unexpected JSON'])
            self.assertNotIn('Nothing needs you', todo.render(result))

    def test_an_unreadable_queue_is_reported_not_taken_for_nothing_to_do(self):
        result = self.merged([], {'items': [], 'failed': 'exited 2'})
        self.assertEqual(result['todo_notes'], ['queue unreadable: exited 2'])
        text = todo.render(result)
        self.assertNotIn('Nothing needs you', text)
        self.assertIn("Can't tell: todo-here (queue unreadable: exited 2)", text)
        self.assertEqual(todo.unknown_total(result), 1)

    def test_todo_here_notes_and_ignored_entries_are_shown_not_swallowed(self):
        result = self.merged([], {'items': [], 'ignored': 2, 'notes': ['account 1001: permission denied']})
        self.assertEqual(result['todo_notes'], ['account 1001: permission denied', 'ignored 2 spool entries'])
        self.assertNotIn('Nothing needs you', todo.render(result))
        many = self.merged([], {'items': [], 'notes': [f'n{i}' for i in range(7)]})
        self.assertEqual(many['todo_notes'][-1], '2 more notes not shown: todo-here list')

    def test_live_todo_reports_a_failing_garbled_or_missing_todo_here(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(Path, 'home', return_value=Path(directory)):
            self.assertEqual(todo.live_todo(), {'items': []})  # no todo-here on this machine: no queue, not a failure
            tool = Path(directory) / '.local/bin/todo-here'
            tool.parent.mkdir(parents=True)
            for script, expect in (('echo not-json', 'no JSON answer'), ('echo \'{"items": []}\'; exit 2', 'exited 2')):
                tool.write_text('#!/bin/sh\n' + script + '\n')
                tool.chmod(0o700)
                self.assertEqual(todo.live_todo()['failed'], expect)
            tool.write_text('#!/bin/sh\necho \'{"items": []}\'\n')
            self.assertEqual(todo.live_todo(), {'items': []})

    def test_control_characters_from_other_agents_never_reach_the_terminal(self):
        evil = {'items': [{'id': 'x\x1b[2J', 'needs': ['root\x07'], 'what': '\x1b[2Jhide', 'command': 'ls\r\u202eevil', 'why': 'a\x07b'}]}
        text = todo.render(self.merged([], evil))
        for char in ('\x1b', '\r', '\x07', '\u202e'):
            self.assertNotIn(char, text)

    def test_command_line_reads_a_queue_file(self):
        with tempfile.TemporaryDirectory() as directory:
            state, logins, queue = (Path(directory) / n for n in ('s.json', 'l.json', 't.json'))
            state.write_text(json.dumps({'chunks': []}))
            logins.write_text(json.dumps({'logins': []}))
            queue.write_text(json.dumps({'items': [{'id': 'restore-slot', 'needs': ['in person'], 'what': 'Restore', 'command': 'make x', 'why': 'y'}]}))
            out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/owner-todo.py'), '--json', '--state', str(state), '--logins',
                                  str(logins), '--todo', str(queue), '--actions', str(Path(directory) / 'none.yml')],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual([i['name'] for i in json.loads(out.stdout)['items']], ['restore-slot'])


def write_registry(directory, text, name='actions.yml'):
    path = Path(directory) / name
    path.write_text(text)
    return path


class ActionTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(rollout, 'host_is_linux', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def build(self, actions, chunks=(), host=(), acks=None, verdicts=None, enabled=None):
        verdicts = verdicts or {}
        probe = lambda p, state: verdicts.get(p.get('host') or p.get('check') or p['argv'][0], ('todo', ''))
        state = {'chunks': list(chunks), 'host': list(host)}
        return todo.build(state, {'logins': []}, CATALOG, enabled or list(CATALOG), rollout, actions=actions, acks=acks or {}, probe=probe)

    def test_the_tracked_registry_loads_and_names_real_chunks(self):
        actions = todo.load_actions((todo.ACTIONS,))
        self.assertIn('usb-add', actions)
        for name, entry in actions.items():
            for key in ('before', 'until'):
                if entry.get(key):
                    self.assertIn(entry[key], CATALOG, f'{name}.{key}')

    def test_a_step_goes_just_before_its_chunk_and_blocks_it(self):
        actions = {'usb-add': act(before='sys_usbguard', probe={'argv': ['usb-add']}, command='make usb-add')}
        result = self.build(actions, [chunk('sys_usbguard', 'PENDING', root=True), chunk('sys_mounts', 'PENDING', root=True)])
        names = [i['name'] for i in result['items']]
        self.assertLess(names.index('usb-add'), names.index('sys_usbguard'))
        self.assertEqual(next(i for i in result['items'] if i['name'] == 'sys_usbguard')['blocked_by'], ['usb-add'])
        self.assertEqual(todo.render(result).splitlines()[0].startswith('Next: '), True)
        self.assertNotIn('[after:', todo.render(result).splitlines()[1])
        self.assertIn('[after: usb-add]', todo.render(result))

    def test_next_is_the_first_step_that_is_not_waiting(self):
        actions = {'usb-add': act(before='sys_usbguard', probe={'argv': ['u']}, command='make usb-add')}
        result = self.build(actions, [chunk('sys_usbguard', 'PENDING', root=True)])
        self.assertEqual(todo.render(result).splitlines()[0], 'Next: make usb-add')
        done = self.build(actions, [chunk('sys_usbguard', 'PENDING', root=True)], verdicts={'u': ('done', '')})
        self.assertEqual(todo.render(done).splitlines()[0], 'Next: make apply CHUNK=sys_usbguard')

    def test_a_done_probe_drops_the_step_and_an_unknown_one_is_called_out(self):
        actions = {'a': act(probe={'argv': ['a']}), 'b': act(probe={'argv': ['b']}, command='run b')}
        result = self.build(actions, verdicts={'a': ('done', ''), 'b': ('unknown', 'no answer')})
        self.assertEqual(result['items'], [])
        self.assertIn("Can't tell: b (no answer); to do it: run b", todo.render(result))

    def test_until_hides_a_step_once_its_chunk_is_applied(self):
        actions = {'usb-add': act(until='sys_usbguard', probe={'argv': ['u']})}
        applied = chunk('sys_usbguard', 'APPLIED', stamp=DONE)
        self.assertEqual(self.build(actions, [applied])['items'], [])
        self.assertIn('usb-add', [i['name'] for i in self.build(actions, [chunk('sys_usbguard', 'PENDING', root=True)])['items']])

    def test_a_step_tied_to_a_chunk_that_is_off_here_is_not_offered_or_counted_unknown(self):
        actions = {'usb-add': act(before='sys_usbguard', until='sys_usbguard', probe={'argv': ['u']}, command='make usb-add'),
                   'quit-chrome': act(before='chrome', **{'for': 'chrome'}, probe={'check': 'chrome-profiles'}, command='quit it')}
        every = [n for n in CATALOG if n != 'sys_usbguard']
        result = self.build(actions, [chunk('sys_usbguard', 'OFF')], enabled=every, verdicts={'u': ('todo', '')})
        self.assertNotIn('usb-add', [i['name'] for i in result['items']])
        self.assertEqual(result['unknown_actions'], [])
        self.assertIn('usb-add', [i['name'] for i in self.build(actions, [chunk('sys_usbguard', 'PENDING', root=True)])['items']])
        # the chunk is enabled but not applicable on this platform: no probe answer exists, and it must not become "can't tell"
        for state in ('N/A', 'OFF'):
            result = self.build({'quit-chrome': actions['quit-chrome']}, [chunk('chrome', state)], verdicts={'chrome-profiles': ('unknown', 'no result')})
            self.assertEqual((result['items'], result['unknown_actions']), ([], []), state)
        listed = self.build({'quit-chrome': actions['quit-chrome']}, [chunk('chrome', 'PENDING', root=True)], verdicts={'chrome-profiles': ('unknown', 'no result')})
        self.assertEqual([u['name'] for u in listed['unknown_actions']], ['quit-chrome'])

    def test_before_only_orders_so_a_step_is_still_listed_when_that_chunk_is_off(self):
        actions = {'reboot': act(before='sys_remote_access', probe={'host': 'reboot-pending'}, command='reboot now')}
        every = [n for n in CATALOG if n != 'sys_remote_access']
        for rows in ([], [chunk('sys_remote_access', 'OFF')], [chunk('sys_remote_access', 'N/A')]):
            result = self.build(actions, rows, enabled=every, verdicts={'reboot-pending': ('todo', 'kernel 1 < 2')})
            self.assertEqual([i['name'] for i in result['items']], ['reboot'])

    def test_the_for_key_is_validated_like_before(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = write_registry(directory, 'owner_actions: {x: {needs: a, command: b, why: c, ask: true, for: [chrome]}}', 'bad.yml')
            with self.assertRaises(todo.RegistryError):
                todo.load_actions((bad,))
            good = write_registry(directory, 'owner_actions: {x: {needs: a, command: b, why: c, ask: true, for: chrome}}', 'good.yml')
            self.assertEqual(todo.load_actions((good,))['x']['for'], 'chrome')
        with self.assertRaises(todo.RegistryError):
            todo.check_names({'x': act(ask=True, **{'for': 'chromee'})}, CATALOG)
        todo.check_names({'x': act(ask=True, **{'for': 'chrome'})}, CATALOG)

    def test_keep_na_is_true_and_goes_with_for(self):
        with tempfile.TemporaryDirectory() as directory:
            for n, text in enumerate(('keep_na: yes-please, for: chrome', 'keep_na: false, for: chrome', 'keep_na: true')):
                bad = write_registry(directory, 'owner_actions: {x: {needs: a, command: b, why: c, ask: true, ' + text + '}}', f'bad{n}.yml')
                with self.assertRaises(todo.RegistryError, msg=text):
                    todo.load_actions((bad,))
            good = write_registry(directory, 'owner_actions: {x: {needs: a, command: b, why: c, ask: true, keep_na: true, for: chrome}}', 'good.yml')
            self.assertTrue(todo.load_actions((good,))['x']['keep_na'])

    def drive_step(self, config, status, chunks=(), enabled=None, code=0):
        """The tracked drive-sync-setup step, probed by the real script against a config.yml text and a stub `drive-sync status`."""
        entry = todo.load_actions((todo.ACTIONS,))['drive-sync-setup']
        with tempfile.TemporaryDirectory() as directory:
            conf = Path(directory) / 'config.yml'
            conf.write_text(config)
            stub = Path(directory) / 'drive-sync'
            # only `status --local` answers: any other call (a Drive query) exits 3 and so reads as "can't tell"
            stub.write_text(f"#!/bin/sh\n[ \"$*\" = 'status --local' ] || exit 3\nprintf '%s\\n' '{status}'\nexit {code}\n")
            stub.chmod(0o700)
            probe = dict(entry['probe'], argv=[*entry['probe']['argv'], '--config', str(conf), '--drive-sync', str(stub)])
            real = lambda p, state: todo.run_probe(probe, state)
            result = todo.build({'chunks': list(chunks), 'host': []}, {'logins': []}, CATALOG, enabled or list(CATALOG), rollout,
                                actions={'drive-sync-setup': entry}, acks={}, probe=real)
        return [i for i in result['items'] if i['name'] == 'drive-sync-setup'], result

    def test_the_drive_sync_step_is_listed_for_a_personal_machine_with_no_accounts(self):
        for config in ('profile: personal\n', 'profile: personal\ndrive_sync_accounts: []\n'):
            items, _ = self.drive_step(config, 'nothing to say')
            self.assertEqual(len(items), 1, config)
            step = items[0]
            self.assertEqual(step['kind'], 'action')
            for word in ('vault', 'drive_sync_accounts', 'drive_sync_host', 'make apply CHUNK=drive_sync', 'drive-sync auth'):
                self.assertIn(word, step['command'] + ' ' + step['why'], word)

    def test_the_drive_sync_step_is_listed_while_status_says_not_authorized(self):
        config = 'profile: personal\ndrive_sync_accounts: [owner]\ndrive_sync_host: mac\n'
        self.assertEqual(len(self.drive_step(config, 'owner: not authorized (drive-sync auth owner)')[0]), 1)
        self.assertEqual(len(self.drive_step(config, 'owner: not set up (no remote drive-owner): make apply CHUNK=drive_sync')[0]), 1)

    def test_the_drive_sync_step_is_hidden_once_status_reports_authorized(self):
        config = 'profile: personal\ndrive_sync_accounts: [owner]\ndrive_sync_host: mac\n'
        items, result = self.drive_step(config, 'owner: token present (not checked with Drive)')
        self.assertEqual((items, result['unknown_actions']), ([], []))

    def test_the_drive_sync_step_is_hidden_on_a_work_profile_whatever_the_config_says(self):
        for config in ('', 'profile: work\n', 'profile: work\ndrive_sync_accounts: [owner]\n'):
            items, result = self.drive_step(config, 'owner: not authorized (drive-sync auth owner)')
            self.assertEqual((items, result['unknown_actions']), ([], []), config)

    def test_the_drive_sync_step_is_hidden_when_the_chunk_is_off_here(self):
        config = 'profile: personal\n'
        self.assertEqual(self.drive_step(config, '', enabled=[n for n in CATALOG if n != 'drive_sync'])[0], [])
        self.assertEqual(self.drive_step(config, '', chunks=[chunk('drive_sync', 'OFF')])[0], [])

    def test_the_drive_sync_step_is_listed_while_the_chunk_reads_not_applicable_for_want_of_accounts(self):
        # machine-state marks drive_sync N/A when no account is configured: exactly the state this step exists for
        for config in ('profile: personal\n', 'profile: personal\ndrive_sync_accounts: []\n'):
            items, _ = self.drive_step(config, 'nothing to say', chunks=[chunk('drive_sync', 'N/A')])
            self.assertEqual([i['name'] for i in items], ['drive-sync-setup'], config)
        self.assertEqual(self.drive_step('profile: work\n', '', chunks=[chunk('drive_sync', 'N/A')])[0], [])
    def test_the_drive_sync_probe_cannot_tell_when_the_config_or_the_command_is_unusable(self):
        items, result = self.drive_step('profile: [\n', '')
        self.assertEqual((items, [u['name'] for u in result['unknown_actions']]), ([], ['drive-sync-setup']))
        items, result = self.drive_step('profile: personal\ndrive_sync_accounts: owner\n', '')
        self.assertEqual([u['name'] for u in result['unknown_actions']], ['drive-sync-setup'])

    def cron_step(self, config, script, chunks=(), enabled=None, swarm='exit 9'):
        """The tracked delegate-cron-sign step, probed by the real script against a config.yml text and stubs of `delegate-cron` and
        `agent-swarm`."""
        entry = todo.load_actions((todo.ACTIONS,))['delegate-cron-sign']
        with tempfile.TemporaryDirectory() as directory:
            conf = Path(directory) / 'config.yml'
            conf.write_text(config)
            argv = [*entry['probe']['argv'], '--config', str(conf)]
            for name, body in (('delegate-cron', script), ('agent-swarm', swarm)):
                stub = Path(directory) / name
                stub.write_text(f"#!/bin/sh\n[ \"$*\" = 'verify' ] || exit 3\n{body}\n")  # only `verify` answers
                stub.chmod(0o700)
                argv += ['--' + name, str(stub)]
            probe = dict(entry['probe'], argv=argv)
            real = lambda p, state: todo.run_probe(probe, state)
            result = todo.build({'chunks': list(chunks), 'host': []}, {'logins': []}, CATALOG, enabled or list(CATALOG), rollout,
                                actions={'delegate-cron-sign': entry}, acks={}, probe=real)
        return [i for i in result['items'] if i['name'] == 'delegate-cron-sign'], result

    def test_the_delegate_cron_step_is_listed_while_verify_says_unsigned_or_stale(self):
        for script in ('echo unsigned; exit 1', 'echo "catalog changed since the signature"; exit 1', 'exit 1'):
            items, result = self.cron_step('delegate_cron_enabled: true\n', script)
            self.assertEqual(len(items), 1, script)
            self.assertEqual(items[0]['kind'], 'action')
            self.assertIn('make fleet-sign', items[0]['command'])
            self.assertEqual(result['unknown_actions'], [], script)

    def test_the_delegate_cron_step_is_hidden_once_signed_current_or_when_off(self):
        items, result = self.cron_step('delegate_cron_enabled: true\n', 'echo signed; exit 0')
        self.assertEqual((items, result['unknown_actions']), ([], []))
        for config in ('', 'delegate_cron_enabled: false\n', 'delegate_cron_enabled: no\n'):
            items, result = self.cron_step(config, 'exit 1')  # the stub would say todo: the probe must not even ask
            self.assertEqual((items, result['unknown_actions']), ([], []), config)

    def test_the_delegate_cron_step_stays_while_the_agent_set_is_not_signed(self):
        both = 'delegate_cron_enabled: true\nagent_swarm_enabled: true\n'  # fleet-sign ended between its two touches
        items, _ = self.cron_step(both, 'exit 0', swarm='echo "swarm.sig is missing"; exit 1')
        self.assertEqual([(i['name'], i['evidence']) for i in items], [('delegate-cron-sign', 'swarm.sig is missing')])
        self.assertEqual(self.cron_step(both, 'exit 0', swarm='exit 0')[0], [])
        items, result = self.cron_step('delegate_cron_enabled: true\nagent_swarm_enabled: false\n', 'exit 0', swarm='exit 1')
        self.assertEqual((items, result['unknown_actions']), ([], []))
        swarm_only = 'delegate_cron_enabled: false\nagent_swarm_enabled: true\n'
        self.assertEqual(len(self.cron_step(swarm_only, 'exit 1', swarm='exit 1')[0]), 1)
        self.assertEqual(self.cron_step(swarm_only, 'exit 1', swarm='exit 0')[0], [])

    def test_the_delegate_cron_step_is_hidden_when_the_chunk_is_off_here(self):
        config = 'delegate_cron_enabled: true\n'
        self.assertEqual(self.cron_step(config, 'exit 1', enabled=[n for n in CATALOG if n != 'delegate_cron'])[0], [])
        self.assertEqual(self.cron_step(config, 'exit 1', chunks=[chunk('delegate_cron', 'OFF')])[0], [])

    def test_the_delegate_cron_probe_is_cannot_tell_for_a_bad_config_a_missing_command_or_an_odd_exit(self):
        for config, script in (('delegate_cron_enabled: [\n', 'exit 0'), ('delegate_cron_enabled: true\n', 'echo broken; exit 2'),
                               ('delegate_cron_enabled: true\n', 'exit 127')):
            items, result = self.cron_step(config, script)
            self.assertEqual((items, [u['name'] for u in result['unknown_actions']]), ([], ['delegate-cron-sign']), (config, script))
        probe = load('delegate-cron-setup')
        with tempfile.TemporaryDirectory() as directory:
            conf = Path(directory) / 'config.yml'
            conf.write_text('delegate_cron_enabled: true\n')
            self.assertEqual(probe.check(conf, Path(directory) / 'missing'), 2)

    WATCHER_STOPPED = {'systemctl': 'echo inactive; exit 3', 'launchctl': 'exit 113'}

    def health_step(self, status, config='delegate_cron_enabled: true\n', verify=0, watcher=None, systemctl=None,
                    launchctl=None, status_delay=0):
        """The tracked delegate-cron-health step: the real script and watcher rules against stubs of `delegate-cron` and of the
        service manager (`systemctl` for Linux, `launchctl` for macOS)."""
        entry = todo.load_actions((todo.ACTIONS,))['delegate-cron-health']
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'config.yml').write_text(config)
            (folder / 'status.json').write_text(json.dumps(status) if isinstance(status, dict) else status)
            stubs = {'delegate-cron': f'case "$*" in "status --json") sleep {status_delay}; cat "{folder}/status.json";; verify) exit {verify};; '
                                      '*) exit 9;; esac',
                     'systemctl': systemctl or 'case "$2" in is-active) echo active;; is-failed) echo inactive; exit 1;; esac',
                     'launchctl': launchctl or 'echo "last exit code = 0"'}
            for name, body in stubs.items():
                (folder / name).write_text(f'#!/bin/sh\n{body}\n')
                (folder / name).chmod(0o700)
            state = folder / 'state'
            state.mkdir()
            (state / 'state.json').write_text(json.dumps(watcher or {}))
            probe = dict(entry['probe'], argv=[*entry['probe']['argv'], '--config', str(folder / 'config.yml'),
                                               '--delegate-cron', str(folder / 'delegate-cron')])
            path = f'{folder}{os.pathsep}{os.environ["PATH"]}'
            with mock.patch.dict(os.environ, {'DCW_STATE': str(state), 'PATH': path}):
                return todo.run_probe(probe, {})

    def cron_status(self, **over):
        now = int(time.time())
        base = {'paused': False, 'last_tick': now, 'trust': 'ok', 'elastic': {},
                'tasks': {'merges': {'last': {'outcome': 'ok', 'at': now - 7200}, 'pending': False}}}
        base.update(over)
        return base

    def swarm_step(self, record, config='agent_swarm_ensure_enabled: true\n', timer='active', config_age=90000):
        entry = todo.load_actions((todo.ACTIONS,))['agent-swarm-health']
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'config.yml').write_text(config)
            os.utime(folder / 'config.yml', (time.time() - config_age,) * 2)
            if isinstance(record, Path):  # the record as a link to it
                (folder / 'ensure.json').symlink_to(record)
            elif record is not None:
                (folder / 'ensure.json').write_text(record if isinstance(record, str) else json.dumps(record))
            listed = '1 0 com.x.claude-agent-swarm-ensure' if timer == 'active' else '1 0 com.x.other'
            for name, body in {'systemctl': f'echo {timer}; [ {timer} = active ]', 'launchctl': f'echo "{listed}"'}.items():
                (folder / name).write_text(f'#!/bin/sh\n{body}\n')
                (folder / name).chmod(0o700)
            probe = dict(entry['probe'], argv=[*entry['probe']['argv'], '--config', str(folder / 'config.yml'),
                                               '--record', str(folder / 'ensure.json')])
            with mock.patch.dict(os.environ, {'PATH': f'{folder}{os.pathsep}{os.environ["PATH"]}'}):
                return todo.run_probe(probe, {})

    def test_the_agent_swarm_health_step_waits_for_the_first_run_after_the_switch(self):
        """make fleet-ensure-on edits config.yml, and the first run records nothing before it has started every agent."""
        for config_age, timer, want in ((60, 'active', 'done'), (7300, 'active', 'todo'), (60, 'inactive', 'todo')):
            self.assertEqual(self.swarm_step(None, config_age=config_age, timer=timer)[0], want, (config_age, timer))
        self.assertEqual(self.swarm_step('not json', config_age=60)[0], 'todo')

    def test_the_agent_swarm_health_step_names_what_keeps_standing_agents_down(self):
        well = {'at': int(time.time()), 'result': 'ok', 'running': 2, 'spec': 2}
        self.assertEqual(self.swarm_step(well), ('done', 'ok: 2 of 2 standing agents running'))
        self.assertEqual(self.swarm_step(None, config='')[0], 'done')
        down = dict(well, result='failed', running=1, bad=1)
        for record, want in (
                (dict(well, running=1), 'ok: 1 of 2 standing agents running (1 down'),
                (dict(well, running=0, spec=0), 'on, but the applied spec has no standing agent'),
                (down, 'one ensure run failed'),
                (dict(down, bad=1, reasons={'offline': 1}), 'one ensure run failed'),
                (dict(down, bad=9, reasons={'start-refused: limit': 1}), 'waiting on a usage limit'),
                (dict(down, bad=9, reasons={'start-refused: limit': 1, 'stalled: limit': 1}), 'waiting on a usage limit'),
                # nine hours asleep: the record is old, the time awake since it is not
                (dict(well, at=int(time.time()) - 32400, awake=int(time.clock_gettime(time.CLOCK_MONOTONIC)) - 60), 'ok: 2 of 2')):
            verdict, line = self.swarm_step(record)
            self.assertEqual(verdict, 'done', (want, line))
            self.assertTrue(line.startswith(want), (want, line))
        for record, timer, want in (
                (dict(down, bad=2, reasons={'start-refused: limit': 1, 'ledger-write-failed': 1}), 'active',
                 'ensure: failed (1 of 2 running): 1 ledger-write-failed, 1 start-refused: limit'),
                (dict(down, bad=2), 'active', 'ensure: failed (1 of 2 running)'),
                (dict(down, running=0, bad=2, reasons={'start-refused: limit': 1}), 'active', 'ensure: failed (0 of 2 running)'),
                (dict(down, bad=2, reasons={'start-refused': 1}), 'active', 'ensure: failed (1 of 2 running): 1 start-refused'),
                (dict(down, running=2, bad=2, reasons={'stalled: limit': 1}), 'active', 'ensure: failed (2 of 2 running): 1 stalled: limit'),
                (dict(down, reasons={'blocked': 1, 'BAD\x1b': 1}), 'active', 'ensure: failed (1 of 2 running): 1 blocked'),
                (dict(down, running=2, bad=2, reasons={'damaged-ledger': 1, 'stalled: limit': 1}), 'active',
                 'ensure: failed (2 of 2 running): 1 damaged-ledger, 1 stalled: limit'),
                (dict(well, at=int(time.time()) + 90000), 'active', 'the record of the last ensure run is dated in the future'),
                (dict(well, result='unverified'), 'active', 'ensure: unverified'),
                (None, 'active', 'no readable record'), ('not json', 'active', 'no readable record'),
                (well, 'inactive', 'the ensure')):
            verdict, line = self.swarm_step(record, timer=timer)
            self.assertEqual(verdict, 'todo', (want, line))
            self.assertTrue(line.startswith(want), (want, line))
        with tempfile.TemporaryDirectory() as directory:
            elsewhere = Path(directory) / 'well.json'
            elsewhere.write_text(json.dumps(well))
            self.assertTrue(self.swarm_step(elsewhere)[1].startswith('no readable record'))

    def test_an_old_agent_swarm_record_is_late_by_the_time_awake_since_it(self):
        spec = importlib.util.spec_from_file_location('agent_swarm_health', ROOT / 'scripts/agent-swarm-health.py')
        health = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, 'dont_write_bytecode', True):
            spec.loader.exec_module(health)
        old = {'at': int(time.time()) - 90000, 'result': 'ok', 'running': 2, 'spec': 2}
        with tempfile.TemporaryDirectory() as directory:
            config, record = Path(directory) / 'config.yml', Path(directory) / 'ensure.json'
            config.write_text('agent_swarm_ensure_enabled: true\n')
            os.utime(config, (time.time() - 90000,) * 2)
            for extra, uptime, status in (({}, 100000, 1), ({}, 60, 0),  # just booted: the timer has had no time yet
                                          # of an earlier boot, whose longer awake time must not be taken from this one's
                                          ({'awake': 99999, 'boot': 1}, 100000, 1)):
                record.write_text(json.dumps(dict(old, **extra)))
                clock = SimpleNamespace(awake_seconds=lambda: uptime, boot_time=lambda: 10**6)
                with mock.patch.object(health, 'load_swarm', return_value=clock), \
                        mock.patch.object(health, 'timer_problem', return_value=None):
                    got, line = health.check(config, record)
                self.assertEqual(got, status, (extra, uptime, line))
                os.utime(config)  # switched on again just now: the first run is still starting its agents
                with mock.patch.object(health, 'load_swarm', return_value=clock), \
                        mock.patch.object(health, 'timer_problem', return_value=None):
                    self.assertEqual(health.check(config, record)[0], 0)
                os.utime(config, (time.time() - 90000,) * 2)

    def test_the_delegate_cron_health_step_is_done_while_runs_work_or_it_is_off(self):
        verdict, line = self.health_step(self.cron_status())
        self.assertEqual((verdict, line), ('done', 'ok: 1 tasks, the latest result or start 2 h ago'))
        self.assertEqual(self.health_step('not json', config='')[0], 'done')
        odd = {'a': {'last': {'outcome': 'ok', 'at': int(time.time()) + 10**6}}, 'b': {'last': {'outcome': 'ok', 'at': 10**400}}}
        self.assertEqual(self.health_step(self.cron_status(tasks=odd)), ('done', 'ok: 2 tasks, no run yet'))

    def test_the_delegate_cron_health_step_names_what_stopped_the_runs(self):
        failed = {'merges': {'last': {'outcome': 'failed', 'at': 1}}, 'skills': {'stopped': 'refused', 'last': None}}
        seen = {'suspects': {'stale-clock': 1, 'unavailable': 1}}  # the watcher's first look
        cases = [(self.cron_status(last_tick=int(time.time()) - 7200), 'stale-clock'),
                 (self.cron_status(tasks=failed), 'failed:merges, stopped:skills'),
                 (self.cron_status(paused=True), 'paused'), ('not json', 'unavailable'),
                 (self.cron_status(last_tick=None, tasks={}, state_error='state.json is unreadable'), 'state:'),
                 (self.cron_status(trust='generation 1 is older than 2', tasks={}), 'untrusted')]
        for status, want in cases:
            verdict, line = self.health_step(status, watcher=seen)
            self.assertEqual(verdict, 'todo', want)
            self.assertTrue(line.startswith(want), (want, line))

    def test_the_delegate_cron_health_step_leaves_a_repair_to_the_agents_first(self):
        failed = self.cron_status(tasks={'merges': {'last': {'outcome': 'failed', 'at': 1}}})
        stopped = self.cron_status(tasks={'merges': {'last': None, 'stopped': 'refused'}})
        for status, finding, hours, want in ((failed, 'failed:merges', 23, 'done'), (failed, 'failed:merges', 24, 'todo'),
                                             (stopped, 'stopped:merges', 5, 'done'), (stopped, 'stopped:merges', 6, 'todo'),
                                             (stopped, 'untrusted', 99, 'done')):  # not recorded yet: it has just begun
            watcher = {'stood': {finding: {'awake': hours * 3600, 'seen': int(time.time())}}}
            verdict, line = self.health_step(status, watcher=watcher)
            self.assertEqual(verdict, want, (finding, hours, line))
            self.assertIn(':merges', line)
        verdict, line = self.health_step(failed, watcher={'stood': {}}, **self.WATCHER_STOPPED)
        self.assertEqual(verdict, 'todo', line)  # a dead watcher counts no time: nothing is held back
        self.assertIn('failed:merges', line)

    def test_the_delegate_cron_health_step_waits_for_a_second_look_as_the_watcher_does(self):
        woken = self.cron_status(last_tick=int(time.time()) - 660)
        self.assertEqual(self.health_step(woken)[0], 'done')
        self.assertEqual(self.health_step('not json')[0], 'unknown')
        confirmed = {'findings': {'stale-clock': 'no tick'}}
        self.assertEqual(self.health_step(woken, watcher=confirmed)[0], 'todo')

    def test_the_delegate_cron_health_step_names_a_task_that_waited_a_day(self):
        status = self.cron_status(tasks={'merges': {'last': None, 'pending': True}})
        for hours, want in ((7, 'done'), (25, 'todo')):  # no account had room for a night: nothing for the owner to do
            watcher = {'pending': {'merges': {'awake': hours * 3600, 'seen': int(time.time()) - 3600}}, 'stood': {}}
            verdict, line = self.health_step(status, watcher=watcher)
            self.assertEqual(verdict, want, (hours, line))
        self.assertTrue(line.startswith('starved:merges'), line)

    def test_the_delegate_cron_health_step_leaves_an_unsigned_catalog_to_the_sign_step(self):
        unsigned = self.cron_status(trust='unsigned', tasks={})
        self.assertEqual(self.health_step(unsigned, verify=1)[0], 'done')
        self.assertEqual(self.health_step(self.cron_status(trust='unsigned', tasks={}, paused=True), verify=1)[0], 'todo')
        verdict, line = self.health_step(unsigned, verify=1, **self.WATCHER_STOPPED)
        self.assertEqual(verdict, 'todo', line)  # a dead watcher is still said while the catalog waits for its signature

    def test_the_delegate_cron_health_step_asks_the_service_manager_about_the_watcher(self):
        linux = sys.platform != 'darwin'
        cases = [self.WATCHER_STOPPED,
                 {'systemctl': 'case "$2" in is-active) echo active;; is-failed) echo failed;; esac',
                  'launchctl': 'echo "    last exit code = 3"'}]
        for stubs in cases:
            verdict, line = self.health_step(self.cron_status(), **stubs)
            self.assertEqual(verdict, 'todo', stubs)
            self.assertTrue(line.startswith('watcher'), line)
        no_bus = 'echo "Failed to connect" >&2; exit 1'
        self.assertEqual(self.health_step(self.cron_status(), systemctl=no_bus, launchctl=no_bus)[0], 'done', linux)
        probe = load('delegate-cron-health')
        for code, out, want in ((0, '\tlast exit code = 0\n', None), (0, '\tlast exit code = 1\n', None),
                                (0, '\tlast exit code = (never exited)\n', None), (0, '\tlast exit code = 2\n', 'crashed'),
                                (0, '\tlast exit code = 13\n', 'crashed'),
                                (0, '\tlast terminating signal = Killed: 9\n', 'crashed'),
                                (113, '', 'not loaded'), (125, '', None), (None, '', None)):
            with mock.patch.object(probe, 'ask', return_value=(code, out)):
                problem = probe.timer_problem('darwin')
            self.assertTrue(problem is None if want is None else want in (problem or ''), (code, out, problem))

    def test_the_delegate_cron_health_step_takes_a_new_start_as_a_moving_queue(self):
        now = int(time.time())
        watcher = {'pending': {'merges': {'awake': 25 * 3600, 'seen': now - 3600, 'at': now - 7 * 3600}}}
        for started, want in ((now - 600, 'done'), (now - 7 * 3600, 'todo')):
            task = {'last': {'outcome': 'ok', 'at': now - 60}, 'queued': 2, 'last_started_at': started}
            verdict, line = self.health_step(self.cron_status(tasks={'merges': task}), watcher=watcher)
            self.assertEqual(verdict, want, (now - started, line))

    def test_the_delegate_cron_health_probe_answers_within_its_time(self):
        slow = 'sleep 5'
        unsigned = self.cron_status(trust='unsigned', tasks={})
        started = time.monotonic()
        # status takes most of its 2.5 s: only the shared deadline keeps the three calls after it (1 s each) under owner-todo's 5
        verdict, line = self.health_step(unsigned, status_delay=2.2, verify='$(sleep 5)1', systemctl=slow, launchctl=slow)
        self.assertEqual((verdict, line), ('unknown', 'delegate-cron verify gave no answer'))
        self.assertLess(time.monotonic() - started, 4.9)
        self.assertEqual(self.health_step(unsigned, verify='$(kill -9 $$)')[0], 'unknown')

    def test_the_delegate_cron_health_probe_cannot_tell_without_an_answer_or_a_config(self):
        probe = load('delegate-cron-health')
        with tempfile.TemporaryDirectory() as directory:
            conf = Path(directory) / 'config.yml'
            conf.write_text('delegate_cron_enabled: true\n')
            self.assertEqual(probe.check(conf, Path(directory) / 'missing')[0], 2)
        self.assertEqual(self.health_step(self.cron_status(), config='delegate_cron_enabled: [\n')[0], 'unknown')

    def test_a_failing_or_unclear_status_is_cannot_tell_never_done(self):
        config = 'profile: personal\ndrive_sync_accounts: [owner]\ndrive_sync_host: mac\n'
        for status, code in (('', 1), ('drive-sync: rclone not found', 1), ('owner: Drive refused the token or is unreachable (drive-sync auth owner)', 0),
                             ('', 0), ('something else entirely', 0)):
            items, result = self.drive_step(config, status, code=code)
            self.assertEqual((items, [u['name'] for u in result['unknown_actions']]), ([], ['drive-sync-setup']), (status, code))
        # a not-authorized line still wins over a nonzero exit
        self.assertEqual(len(self.drive_step(config, 'owner: not authorized (drive-sync auth owner)', code=1)[0]), 1)

    def test_a_status_that_outlasts_the_wait_is_cannot_tell_and_its_process_group_is_killed(self):
        probe = load('drive-sync-setup')
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(probe, 'WAIT_SECONDS', 0.3):
            conf, pidfile, stub = Path(directory) / 'config.yml', Path(directory) / 'pids', Path(directory) / 'drive-sync'
            conf.write_text('profile: personal\ndrive_sync_accounts: [owner]\n')
            stub.write_text(f"#!/bin/sh\nsleep 60 &\necho \"$$ $!\" > '{pidfile}'\nwait\n")  # a child, as bash's rclone is
            stub.chmod(0o700)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = probe.check(conf, stub)
            self.assertEqual(code, 2)
            self.assertIn('no answer in time', out.getvalue())
            for pid in map(int, pidfile.read_text().split()):
                for _ in range(50):  # init reaps the orphaned child a moment after the kill
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.1)
                else:
                    self.fail(f'process {pid} of the status run is still alive')

    def test_the_drive_sync_step_text_names_the_token_copy_and_the_order(self):
        step = todo.load_actions((todo.ACTIONS,))['drive-sync-setup']
        self.assertIn('make vault-drive-token ACCOUNT=<account>', step['why'])
        self.assertLess(step['why'].index('drive-sync auth'), step['why'].index('make vault-drive-token'))

    def test_the_drive_sync_probe_lists_the_step_when_accounts_are_set_but_the_command_is_not_deployed_yet(self):
        script = ROOT / 'scripts' / 'drive-sync-setup.py'
        with tempfile.TemporaryDirectory() as directory:
            conf = Path(directory) / 'config.yml'
            conf.write_text('profile: personal\ndrive_sync_accounts: [owner]\n')
            code = subprocess.run([sys.executable, '-I', str(script), '--config', str(conf), '--drive-sync', str(Path(directory) / 'missing')],
                                  capture_output=True, text=True, check=False).returncode
        self.assertEqual(code, 1)

    def test_a_platform_step_is_skipped_on_the_other_platform(self):
        other = 'macos' if rollout.host_is_linux() else 'linux'
        self.assertEqual(self.build({'x': act(platform=other, probe={'argv': ['x']})})['items'], [])

    def test_covers_drops_the_smoke_check_from_the_chunk(self):
        actions = {'quit-chrome': act(before='chrome', covers=['chrome-profiles'], probe={'check': 'chrome-profiles'})}
        chrome = chunk('chrome', 'DIRTY', root=True, checks={'chrome-profiles': 'WARN'})
        names = [i['name'] for i in self.build(actions, [chrome])['items']]
        self.assertEqual(names.count('quit-chrome'), 1)
        listed = next(i for i in self.build(actions, [chrome])['items'] if i['name'] == 'chrome')
        self.assertNotIn('chrome-profiles', listed['evidence'])
        without = self.build({}, [chrome])['items'][0]
        self.assertIn('chrome-profiles', without['evidence'])

    def test_probe_kinds_read_the_host_row_and_the_check(self):
        state = {'host': [{'name': 'reboot-pending', 'state': 'ACTION', 'evidence': 'kernel 1 < 2'}],
                 'chunks': [chunk('chrome', checks={'chrome-profiles': 'WARN'}), chunk('agents', checks={'k': 'PASS'})]}
        self.assertEqual(todo.run_probe({'host': 'reboot-pending'}, state), ('todo', 'kernel 1 < 2'))
        self.assertEqual(todo.run_probe({'host': 'missing'}, state)[0], 'unknown')
        self.assertEqual(todo.run_probe({'check': 'chrome-profiles'}, state)[0], 'todo')
        self.assertEqual(todo.run_probe({'check': 'k'}, state)[0], 'done')
        self.assertEqual(todo.run_probe({'check': 'nothing'}, state)[0], 'unknown')

    def test_an_argv_probe_maps_exit_codes_and_survives_a_missing_program_and_a_timeout(self):
        run = lambda code: todo.run_probe({'argv': [sys.executable, '-c', f'raise SystemExit({code})']}, {})[0]
        self.assertEqual((run(0), run(1), run(2), run(7)), ('done', 'todo', 'unknown', 'unknown'))
        self.assertEqual(todo.run_probe({'argv': ['/nonexistent/program']}, {})[0], 'unknown')
        original = todo.PROBE_SECONDS
        todo.PROBE_SECONDS = 0.2
        try:
            self.assertEqual(todo.run_probe({'argv': [sys.executable, '-c', 'import time; time.sleep(5)']}, {})[0], 'unknown')
        finally:
            todo.PROBE_SECONDS = original

    def test_a_probe_that_crashes_is_unknown_not_owner_work(self):
        # CPython exits 1 on an uncaught exception, the same code a probe uses for "todo"
        crashed = todo.run_probe({'argv': [sys.executable, '-c', 'raise RuntimeError("boom")']}, {})
        self.assertEqual(crashed[0], 'unknown')
        self.assertEqual(todo.run_probe({'argv': [sys.executable, '-c', 'raise SystemExit(1)']}, {})[0], 'todo')

    def test_an_answer_clears_a_question_until_it_expires(self):
        actions = {'luks-slot0': act(ask=True, expires_days=10)}
        now = datetime.datetime(2026, 12, 12, tzinfo=datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            ack = Path(directory) / 'ack.json'
            self.assertEqual(todo.action_items({}, actions, lambda n: False, todo.load_acks(ack), True, now=now)[0][0]['evidence'],
                             'no answer recorded')
            todo.record_ack('luks-slot0', actions, path=ack, now=now - datetime.timedelta(days=3))
            acks = todo.load_acks(ack)
            self.assertEqual(todo.action_items({}, actions, lambda n: False, acks, True, now=now), ([], []))
            later = now + datetime.timedelta(days=30)
            items = todo.action_items({}, actions, lambda n: False, acks, True, now=later)[0]
            self.assertIn('older than the expiry', items[0]['evidence'])
            self.assertEqual(ack.stat().st_mode & 0o077, 0)

    def test_a_hand_edited_answer_that_is_not_a_record_counts_as_no_answer(self):
        actions = {'q': act(ask=True)}
        for bad in ('2026-12-01', None, 5, ['x'], {'time': 7}):
            items = todo.action_items({}, actions, lambda n: False, {'q': bad}, True)[0]
            self.assertEqual(items[0]['evidence'], 'no answer recorded', bad)

    def test_ack_refuses_a_step_that_takes_no_answer_and_a_corrupt_file_is_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            ack = Path(directory) / 'ack.json'
            with self.assertRaises(todo.RegistryError):
                todo.record_ack('nope', {'x': act(probe={'argv': ['x']})}, path=ack)
            with self.assertRaises(todo.RegistryError):
                todo.record_ack('x', {'x': act(probe={'argv': ['x']})}, path=ack)
            ack.write_text('{not json')
            self.assertEqual(todo.load_acks(ack), {})
            ack.write_text('[1]')
            self.assertEqual(todo.load_acks(ack), {})

    def test_the_registry_rejects_bad_entries_and_a_repeated_id(self):
        bad = [
            'owner_actions: [1]',
            'owner_actions: {Bad_Id: {needs: a, command: b, why: c, ask: true}}',
            'owner_actions: {x: {needs: a, command: b, why: c}}',
            'owner_actions: {x: {needs: a, command: b, why: c, ask: true, probe: {host: h}}}',
            'owner_actions: {x: {needs: a, command: b, why: c, ask: true, shell: sh}}',
            'owner_actions: {x: {needs: a, command: b, why: c, ask: true, after: [y]}}',
            'owner_actions: {x: {needs: a, command: b, why: c, probe: {argv: sh -c x}}}',
            'owner_actions: {x: {needs: a, command: b, why: c, probe: {host: h, check: c}}}',
            'owner_actions: {x: {needs: a, command: b, why: c, ask: true, expires_days: 0}}',
            'owner_actions: {x: {needs: a, command: b, why: c, ask: true, platform: bsd}}',
            'owner_actions: {x: {needs: "", command: b, why: c, ask: true}}',
        ]
        with tempfile.TemporaryDirectory() as directory:
            for index, text in enumerate(bad):
                with self.assertRaises(todo.RegistryError, msg=text):
                    todo.load_actions((write_registry(directory, text, f'bad{index}.yml'),))
            ok = 'owner_actions: {x: {needs: a, command: b, why: c, ask: true}}'
            one, two = write_registry(directory, ok, 'one.yml'), write_registry(directory, ok, 'two.yml')
            with self.assertRaises(todo.RegistryError):
                todo.load_actions((one, two))
            self.assertEqual(list(todo.load_actions((one, Path(directory) / 'absent.yml'))), ['x'])

    def test_until_still_holds_after_unrelated_changes_but_not_for_a_chunk_never_applied_with_root(self):
        actions = {'usb-add': act(until='sys_usbguard', probe={'argv': ['u']})}
        for why in ('shared', 'config', 'owned'):
            row = chunk('sys_usbguard', 'DIRTY', root=why, stamp={'last_root_success': DONE['last_success']})
            self.assertNotIn('usb-add', [i['name'] for i in self.build(actions, [row])['items']], why)
        never = chunk('sys_usbguard', 'DIRTY', root='never', stamp={'last_root_success': DONE['last_success']})
        self.assertIn('usb-add', [i['name'] for i in self.build(actions, [never])['items']])
        nosudo = chunk('sys_usbguard', 'DIRTY', root='never', stamp={'last_success': dict(DONE['last_success'], nosudo=True)})
        self.assertIn('usb-add', [i['name'] for i in self.build(actions, [nosudo])['items']])

    def test_a_match_probe_ignores_a_warning_for_another_reason(self):
        probe = {'check': 'chrome-profiles', 'match': 'quit Chrome, then'}
        def verdict(detail):
            state = {'chunks': [dict(chunk('chrome'), checks={'chrome-profiles': {'status': 'WARN', 'detail': detail}})]}
            return todo.run_probe(probe, state)[0]
        self.assertEqual(verdict('search engines differ: quit Chrome, then make apply CHUNK=chrome'), 'todo')
        self.assertEqual(verdict('Chrome is not set up yet: make apply CHUNK=chrome'), 'done')
        self.assertEqual(verdict('cannot read Local State: start and quit Chrome once, then make apply'), 'done')

    def test_the_registry_checks_python_probes_and_step_names(self):
        base = 'owner_actions: {x: {needs: a, command: b, why: c, probe: %s}}'
        with tempfile.TemporaryDirectory() as directory:
            for index, probe in enumerate(('{argv: [/bin/true], python: true}', '{argv: [../x.py], python: true}',
                                           '{argv: [scripts/notes.md], python: true}', '{argv: [a], python: yes please}',
                                           '{host: h, python: true}', '{argv: [a], match: m}', '{check: c, extra: 1}')):
                with self.assertRaises(todo.RegistryError, msg=probe):
                    todo.load_actions((write_registry(directory, base % probe, f'p{index}.yml'),))
            good = todo.load_actions((write_registry(directory, base % '{argv: [scripts/usb-add.py, --check], python: true}', 'g.yml'),))
            self.assertIn('x', good)
        with self.assertRaises(todo.RegistryError):
            todo.check_names({'x': act(before='sys_usbgard', ask=True)}, CATALOG)
        todo.check_names({'x': act(before='sys_usbguard', ask=True), 'y': act(before='x', ask=True)}, CATALOG)

    def test_steps_waiting_on_each_other_are_reported_not_hidden(self):
        actions = {'a': act(before='b', ask=True, command='run a'), 'b': act(before='a', ask=True, command='run b')}
        out = todo.render(self.build(actions))
        self.assertIn('Next: nothing can start: these steps wait on each other (a, b)', out)

    def test_a_prerequisite_always_prints_above_its_dependents(self):
        names = lambda result: [i['name'] for i in result['items']]
        before = self.build({'y': act(ask=True, command='run y'), 'x': act(before='y', ask=True, command='run x')})
        self.assertEqual(names(before), ['x', 'y'])
        chain = self.build({'c': act(ask=True), 'b': act(before='c', ask=True), 'a': act(before='b', ask=True)})
        self.assertEqual(names(chain), ['a', 'b', 'c'])
        free = self.build({'k': act(ask=True), 'j': act(ask=True)})
        self.assertEqual(names(free), ['k', 'j'])  # no dependency: the rank order stays

    def test_steps_waiting_in_a_cycle_keep_the_rank_order_and_nothing_hangs(self):
        actions = {'a': act(before='b', ask=True), 'b': act(before='a', ask=True)}
        self.assertEqual([i['name'] for i in self.build(actions)['items']], ['a', 'b'])
        # an unrelated pair that sits out of rank order is still ordered while the cycle keeps its rank order
        mixed = {'a': act(before='b', ask=True), 'b': act(before='a', ask=True), 'late': act(ask=True),
                 'early': act(before='late', ask=True)}
        self.assertEqual([i['name'] for i in self.build(mixed)['items']], ['early', 'late', 'a', 'b'])

    def test_answers_go_to_the_same_file_they_are_read_from_and_a_corrupt_file_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = write_registry(directory, 'owner_actions: {q: {needs: a, command: b, why: c, ask: true}}\n')
            run = lambda *extra: subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/owner-todo.py'), '--actions', str(registry),
                                                 *extra], capture_output=True, text=True, timeout=120)
            self.assertEqual(run('--ack', 'q').returncode, 0)
            ack = registry.with_suffix('.ack.json')
            self.assertIn('q', json.loads(ack.read_text()))
            self.assertEqual(run('--ack', 'nope').returncode, 2)
            ack.write_text('{broken')
            self.assertEqual(run('--ack', 'q').returncode, 2)
            self.assertEqual(ack.read_text(), '{broken')
            self.assertEqual([p.name for p in Path(directory).glob('.owner-ack-*')], [])

    def test_count_prints_the_number_of_steps_left(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            state.write_text(json.dumps({'chunks': [chunk('sys_time_dns', 'DIRTY', root=True)]}))
            logins = Path(directory) / 'logins.json'
            logins.write_text('{"logins": []}')
            registry = write_registry(directory, 'owner_actions: {q: {needs: a, command: b, why: c, ask: true}}\n')
            out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/owner-todo.py'), '--count', '--state', str(state),
                                  '--logins', str(logins), '--actions', str(registry)], capture_output=True, text=True, timeout=120)
            self.assertEqual((out.returncode, out.stdout.strip()), (0, '2'), out.stderr)

    def test_count_says_on_stderr_how_many_things_could_not_be_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            state.write_text(json.dumps({'chunks': []}))
            logins = Path(directory) / 'logins.json'
            logins.write_text('{"logins": [{"name": "konflux", "state": "unknown", "detail": "credential helper"}]}')
            registry = write_registry(directory, 'owner_actions: {}\n')
            out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/owner-todo.py'), '--count', '--state', str(state),
                                  '--logins', str(logins), '--actions', str(registry)], capture_output=True, text=True, timeout=120)
            self.assertEqual((out.returncode, out.stdout.strip()), (0, '0'), out.stderr)
            self.assertIn('1 could not be checked', out.stderr)
            self.assertIn('konflux (credential helper)', todo.render(todo.build(
                {'chunks': []}, json.loads(logins.read_text()), CATALOG, list(CATALOG), rollout)))


class EpilogueTests(unittest.TestCase):
    def test_brief_says_how_many_are_left_and_what_is_next_or_that_nothing_is(self):
        none = {'items': [], 'unknown_chunks': [], 'unknown_actions': []}
        self.assertIn('Nothing left for you', todo.brief(none))
        one = {'items': [{'name': 'a', 'command': 'make apply CHUNK=a', 'blocked_by': []}]}
        self.assertEqual(todo.brief(one), 'Left for you: 1 step. Next: make apply CHUNK=a   (make owner-todo lists them)')
        waiting = {'items': [{'name': 'a', 'command': 'x', 'blocked_by': ['b']}, {'name': 'b', 'command': 'y', 'blocked_by': ['a']}]}
        self.assertIn('2 steps. Next: see make owner-todo', todo.brief(waiting))

    def test_quick_reads_never_replace_the_saved_state_and_are_time_boxed(self):
        calls = []

        def fake(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout='{}', stderr='')
        with mock.patch.object(todo.subprocess, 'run', fake):
            todo.live_state(True, 30)
            todo.live_state(False)
        self.assertIn('--no-save', calls[0][0])
        self.assertEqual(calls[0][1]['timeout'], 30)
        self.assertNotIn('--no-save', calls[1][0])

        def slow(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 30)
        with mock.patch.object(todo.subprocess, 'run', slow), self.assertRaises(SystemExit):
            todo.live_state(True, 30)

    def test_the_count_file_is_n_and_an_epoch_written_atomically_and_never_fails_the_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cache/owner-count'
            steps = [{'name': 'desktop', 'needs': 'root password', 'command': 'make apply CHUNK=desktop', 'why': 'GNOME\tor\nsway'},
                     {'name': 'x\x1b[31m', 'needs': 'YubiKey touch', 'command': 'make apply CHUNK=x', 'why': None}, 3]
            todo.write_count({'items': steps}, path)
            number, stamp, unknown = path.read_text().split()
            self.assertEqual((number, unknown), ('3', '0'))
            self.assertLess(abs(int(stamp) - int(todo.time.time())), 5)
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ['owner-count', 'owner-steps'])
            # the hover list: four tab-separated fields a line, no tab, line break or escape inside one
            self.assertEqual(path.with_name('owner-steps').read_text(),
                             'desktop\troot password\tmake apply CHUNK=desktop\tGNOME or sway\n'
                             'x?[31m\tYubiKey touch\tmake apply CHUNK=x\t\n')
            todo.write_count({'items': []}, path)
            self.assertEqual(path.with_name('owner-steps').read_text(), '')
            # a list that cannot be written is removed, and the count is still written; no temporary file is left
            path.with_name('owner-steps').write_text('old\n')
            todo.write_count({'items': [{'name': 'a', 'needs': 'n', 'command': 'c', 'why': 'w\ud800'}]}, path)
            self.assertEqual(path.with_name('owner-steps').read_text(), 'a\tn\tc\tw?\n')  # a lone surrogate: replaced
            path.with_name('owner-steps').unlink()
            path.with_name('owner-steps').mkdir()
            path.with_name('owner-steps').joinpath('x').write_text('')
            todo.write_count({'items': [1, 2]}, path)
            self.assertEqual(path.read_text().split()[0], '2')
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ['owner-count', 'owner-steps'])
            # bidi overrides and zero-width characters cannot make a command look like another
            self.assertEqual(todo.clean('rm \u202ex\u200b\u2066'), 'rm ?x??')
            Path(directory, 'file').write_text('')
            todo.write_count({'items': []}, Path(directory) / 'file' / 'x' / 'owner-count')  # parent is a file: swallowed

    def test_nothing_is_left_only_when_nothing_could_be_missed(self):
        clean = {'items': [], 'unknown_chunks': [], 'unknown_actions': [], 'checks_ran': True}
        self.assertIn('Nothing needs you', todo.render(clean))
        for extra in ({'unknown_chunks': ['sys_mounts']}, {'unknown_actions': [{'name': 'usb-add', 'evidence': '', 'command': 'make usb-add'}]},
                      {'logins_failed': 'timed out after 20 s'}, {'checks_ran': False}):
            with self.subTest(extra=extra):
                result = dict(clean, **extra)
                self.assertNotIn('Nothing needs you', todo.render(result))
                self.assertIn('could not be checked', todo.brief(result))
                self.assertEqual(todo.unknown_total(result), 1)
        self.assertIn("Can't tell: logins (timed out after 20 s)", todo.render(dict(clean, logins_failed='timed out after 20 s')))
        one = {'items': [{'name': 'a', 'command': 'x', 'blocked_by': []}], 'unknown_chunks': ['b'], 'unknown_actions': [], 'checks_ran': True}
        self.assertIn('1 step, and 1 could not be checked', todo.brief(one))

    def test_a_step_that_could_not_be_checked_still_blocks_what_must_follow_it(self):
        catalog = {'sys_usbguard': {}, 'other': {}}
        chunk = {'kind': 'chunk', 'name': 'sys_usbguard', 'needs': 'root', 'command': 'make apply CHUNK=sys_usbguard', 'why': '', 'note': ''}
        unknown = [{'name': 'usb-add', 'evidence': 'probe timed out', 'command': 'make usb-add', 'before': 'sys_usbguard'}]
        ordered = todo.order_items([chunk], catalog, unknown)
        self.assertEqual(ordered[0]['blocked_by'], ["usb-add (can't tell)"])
        text = todo.render({'items': ordered, 'unknown_chunks': [], 'unknown_actions': unknown, 'checks_ran': True})
        self.assertTrue(text.startswith('Next: make usb-add'), text)

    def test_logins_that_fail_are_reported_not_taken_for_no_logins(self):
        with tempfile.TemporaryDirectory() as directory:
            tool = Path(directory) / '.local/bin/logins'
            tool.parent.mkdir(parents=True)
            for body, why in [('#!/bin/sh\necho not json\n', 'no JSON answer'), ('#!/bin/sh\nprintf "\\377\\376"\n', 'no JSON answer'),
                              ('#!/bin/sh\necho "[1]"\n', 'unexpected answer')]:
                tool.write_text(body)
                tool.chmod(0o755)
                with self.subTest(body=body), mock.patch.object(todo.Path, 'home', return_value=Path(directory)):
                    self.assertEqual(todo.live_logins(5)['failed'], why)
            tool.chmod(0o644)
            with mock.patch.object(todo.Path, 'home', return_value=Path(directory)):
                self.assertIn('PermissionError', todo.live_logins(5)['failed'])

    def test_a_missing_logins_tool_is_a_failure_not_no_logins_due(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(todo.Path, 'home', return_value=Path(directory)):
            answer = todo.live_logins(5)
            self.assertIn('logins tool not installed', answer['failed'])
            self.assertIn('make apply CHUNK=dotfiles', answer['failed'])
            result = todo.build({'chunks': []}, answer, CATALOG, list(CATALOG), rollout)
            self.assertNotIn('Nothing needs you', todo.render(result))
            self.assertIn("Can't tell: logins", todo.render(result))

    def test_a_login_tool_answer_without_a_logins_list_is_a_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            tool = Path(directory) / '.local/bin/logins'
            tool.parent.mkdir(parents=True)
            for body in ('#!/bin/sh\necho "{}"\n', '#!/bin/sh\necho \'{"error": "x"}\'\n', '#!/bin/sh\necho \'{"logins": 3}\'\n'):
                tool.write_text(body)
                tool.chmod(0o755)
                with self.subTest(body=body), mock.patch.object(todo.Path, 'home', return_value=Path(directory)):
                    self.assertEqual(todo.live_logins(5)['failed'], 'unexpected answer')

    def test_the_logins_jobs_status_file_is_read_only_while_fresh_and_well_formed(self):
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / 'logins-status.json'
            self.assertIsNone(todo.cached_logins(status))  # no file yet
            status.write_text('{"logins": [{"name": "gh", "state": "ok"}]}')
            now = status.stat().st_mtime
            self.assertEqual(todo.cached_logins(status, now=now + 60)['logins'][0]['name'], 'gh')
            self.assertIsNone(todo.cached_logins(status, now=now + todo.LOGINS_STATUS_MAX_AGE + 1))
            self.assertIsNone(todo.cached_logins(status, now=now - 3600))  # written by a clock far ahead
            for body in ('not json', '[1]', '{"logins": 3}', '{}'):
                status.write_text(body)
                with self.subTest(body=body):
                    self.assertIsNone(todo.cached_logins(status, now=status.stat().st_mtime))

    def test_count_and_fast_take_a_fresh_status_file_and_a_full_run_still_checks_live(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / 'laptop-setup'
            cache.mkdir()
            (cache / 'logins-status.json').write_text('{"logins": []}')
            none = write_registry(directory, 'owner_actions: {}\n')
            for flags, cached, live_called in ((['--count'], True, False), (['--fast'], True, False), ([], True, True),
                                               (['--brief'], True, True), (['--count'], False, True),
                                               (['--count', '--cached-logins-only'], False, False)):
                if not cached:
                    old = time.time() - todo.LOGINS_STATUS_MAX_AGE - 60
                    os.utime(cache / 'logins-status.json', (old, old))
                with self.subTest(flags=flags, cached=cached), mock.patch.dict(os.environ, {'XDG_CACHE_HOME': directory}), \
                        mock.patch.object(todo, 'live_todo', return_value={'items': []}), \
                        mock.patch.object(todo, 'live_state', return_value={'chunks': []}), mock.patch.object(todo, 'write_count'), \
                        mock.patch.object(todo, 'live_logins', return_value={'logins': []}) as live, \
                        contextlib.redirect_stdout(io.StringIO()):
                    todo.main(flags + ['--actions', str(none)])
                self.assertEqual(live.called, live_called)
        with tempfile.TemporaryDirectory() as directory:  # the scheduled job with no fresh file: could not check, not 0 due
            none = write_registry(directory, 'owner_actions: {}\n')
            with mock.patch.dict(os.environ, {'XDG_CACHE_HOME': directory}), \
                    mock.patch.object(todo, 'live_todo', return_value={'items': []}), \
                    mock.patch.object(todo, 'live_state', return_value={'chunks': []}), \
                    mock.patch.object(todo, 'live_logins') as live, contextlib.redirect_stdout(io.StringIO()):
                todo.main(['--count', '--cached-logins-only', '--actions', str(none)])
            live.assert_not_called()
            self.assertRegex((Path(directory) / 'laptop-setup/owner-count').read_text(), r'^0 \d+ [1-9]')

    def test_next_names_the_unchecked_step_that_blocks_not_another_unchecked_one(self):
        chunk_item = {'kind': 'chunk', 'name': 'sys_usbguard', 'needs': 'root', 'command': 'c', 'why': '', 'note': ''}
        gate = {'name': 'gate', 'evidence': 'probe timed out', 'command': 'make gate-it', 'before': 'sys_usbguard'}
        other = {'name': 'other', 'evidence': 'probe timed out', 'command': 'make other-it', 'before': None}
        ordered = todo.order_items([chunk_item], CATALOG, [other, gate])
        self.assertEqual(ordered[0]['blocked_by'], ["gate (can't tell)"])
        text = todo.render({'items': ordered, 'unknown_chunks': [], 'unknown_actions': [other, gate], 'checks_ran': True})
        self.assertTrue(text.startswith('Next: make gate-it'), text)

    def test_unknown_login_rows_count_as_cannot_tell(self):
        result = todo.build({'chunks': []}, {'logins': [{'name': 'konflux', 'state': 'unknown'}]}, CATALOG, list(CATALOG), rollout)
        self.assertEqual(result['unknown_logins'], ['konflux'])
        self.assertEqual(todo.unknown_total(result), 1)
        self.assertIn("Can't tell: konflux", todo.render(result))
        self.assertNotIn('Nothing needs you', todo.render(result))

    def test_the_warning_and_the_count_of_unchecked_things_come_right_after_next(self):
        steps = [{'name': f's{n}', 'command': f'run s{n}', 'needs': 'root', 'why': '', 'note': '', 'blocked_by': []} for n in range(8)]
        unknown_step = {'name': 'usb-add', 'evidence': 'probe timed out', 'command': 'make usb-add'}
        result = {'items': steps, 'unknown_chunks': ['sys_mounts'], 'unknown_actions': [unknown_step], 'unknown_logins': ['konflux'],
                  'checks_ran': False, 'live': False}
        lines = todo.render(result).splitlines()
        self.assertEqual(lines[0], 'Next: run s0')
        self.assertTrue(lines[1].startswith('WARNING: no recent live check result'), lines[1])
        self.assertEqual(lines[2], '3 could not be checked; details at the end.')  # chunk, step, login: the stale run has its WARNING
        self.assertTrue(lines[3].startswith('- s0 '), lines[3])
        self.assertTrue(lines[-1].startswith("Can't tell: usb-add"), lines[-1])
        self.assertEqual(sum(line.startswith('WARNING') for line in lines), 1)
        quiet = todo.render(dict(result, unknown_chunks=[], unknown_actions=[], unknown_logins=[], checks_ran=True)).splitlines()
        self.assertEqual(quiet[0], 'Next: run s0')
        self.assertTrue(quiet[1].startswith('- s0 '), quiet[1])
        self.assertFalse([line for line in quiet if 'could not be checked' in line])

    def test_a_stale_run_alone_prints_the_warning_but_no_count_line_for_details_that_do_not_exist(self):
        step = {'name': 'a', 'command': 'run a', 'needs': 'root', 'why': '', 'note': '', 'blocked_by': []}
        base = {'items': [step], 'unknown_chunks': [], 'unknown_actions': [], 'checks_ran': False, 'live': False}
        for items in ([step], []):
            with self.subTest(items=len(items)):
                lines = todo.render(dict(base, items=items)).splitlines()
                self.assertTrue(lines[1].startswith('WARNING: no recent live check result'), lines)
                self.assertFalse([line for line in lines if 'could not be checked' in line and not line.startswith('Nothing')], lines)

    def test_the_stale_warning_names_the_limit_in_force(self):
        result = {'items': [], 'unknown_chunks': [], 'unknown_actions': [], 'checks_ran': False, 'live': False}
        self.assertIn('older than 30 min', todo.render(result))
        for value, said in (('5', 'older than 5 min'), ('0.5', 'older than 0.5 min'), ('junk', 'older than 30 min')):
            with self.subTest(value=value), mock.patch.dict(todo.os.environ, MACHINE_STATE_SMOKE_MAX_AGE=value):
                self.assertIn(said, todo.render(result))

    def test_an_unknown_chunk_line_does_not_claim_there_is_no_check(self):
        partial = build([chunk('sys_mounts', 'UNKNOWN', checks={'a': 'PASS'})])  # a passing partial check exists
        text = todo.render(partial)
        self.assertEqual(partial['unknown_chunks'], ['sys_mounts'])
        self.assertNotIn('no check that needs no root', text)
        self.assertIn('no apply recorded', text)
        self.assertIn('checks that pass cannot prove its root or key tasks', text)

    def test_a_fast_read_with_no_valid_saved_checks_says_so(self):
        state = {'chunks': [chunk('sys_mounts', 'PENDING')], 'checks_cached': False}
        result = todo.build(state, {'logins': []}, CATALOG, list(CATALOG), rollout, live=False)
        self.assertFalse(result['checks_ran'])
        self.assertEqual(todo.unknown_total(result), 1 + len(result['unknown_chunks']))
        self.assertIn('no recent live check result', todo.render(result))

    def test_a_newline_in_a_command_is_refused_and_cleaned_from_logins(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'a.yml'
            path.write_text('owner_actions:\n  x:\n    needs: root\n    command: "make x\\nrm y"\n    why: y\n    ask: true\n')
            with self.assertRaises(todo.RegistryError):
                todo.load_actions((path,))
        self.assertEqual(todo.clean('a\nb\tc'), 'a b c')

    def test_a_relative_xdg_directory_is_ignored(self):
        with mock.patch.dict(todo.os.environ, {'XDG_STATE_HOME': 'rel', 'XDG_CACHE_HOME': ''}):
            self.assertEqual(todo.state_dir(), Path.home() / '.local/state/laptop-setup')
            self.assertEqual(todo.count_path(), Path.home() / '.cache/laptop-setup/owner-count')

    def test_registry_text_cannot_carry_control_characters_and_odd_values_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            def load(text):
                path = Path(directory) / 'a.yml'
                path.write_text(text)
                return todo.load_actions((path,))
            good = "owner_actions:\n  x:\n    needs: root\n    command: %s\n    why: y\n    ask: true\n%s"
            self.assertIn('x', load(good % ('make x', '')))
            with self.assertRaises(todo.RegistryError):
                load(good % ('"make x\\e[2J"', ''))
            with self.assertRaises(todo.RegistryError):
                load(good % ('make x', '    expires_days: true\n'))
            self.assertEqual(load('# nothing yet\n'), {})
            self.assertEqual(load(''), {})
        self.assertEqual(todo.clean('a\x1b[2Jb'), 'a?[2Jb')

    def test_an_answer_dated_in_the_future_is_no_answer(self):
        now = datetime.datetime(2026, 12, 12, tzinfo=datetime.timezone.utc)
        entry = {'q': {'ask': True, 'needs': 'n', 'command': 'c', 'why': 'w'}}
        items, unknown = todo.action_items({}, entry, lambda n: False, {'q': {'time': '2027-12-12T00:00:00Z'}}, True, now=now)
        self.assertEqual([i['name'] for i in items], ['q'])
        self.assertIn('no answer recorded', items[0]['evidence'])

    def test_state_and_cache_paths_follow_xdg(self):
        with mock.patch.dict(todo.os.environ, {'XDG_STATE_HOME': '/s', 'XDG_CACHE_HOME': '/c'}):
            self.assertEqual(todo.state_dir(), Path('/s/laptop-setup'))
            self.assertEqual(todo.count_path(), Path('/c/laptop-setup/owner-count'))
            paths = [str(p) for p in todo.signature_paths('/x/ack.json')]
            self.assertIn('/s/laptop-setup/owner-smoke.json', paths)

    def test_watch_also_redraws_after_a_smoke_run(self):
        paths = [str(p) for p in todo.signature_paths('/x/ack.json')]
        self.assertTrue(any(p.endswith('laptop-setup/smoke.json') for p in paths), paths)

    def test_brief_prints_nothing_when_it_cannot_read_the_state_and_exits_0(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory) / 'state.json'
            bad.write_text('{not json')
            logins = Path(directory) / 'logins.json'
            logins.write_text('{"logins": []}')
            out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/owner-todo.py'), '--brief', '--state', str(bad),
                                  '--logins', str(logins), '--actions', str(Path(directory) / 'none.yml')],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual((out.returncode, out.stdout), (0, ''))

    def test_the_apply_epilogue_caps_the_logins_wait_and_a_timeout_is_not_clean(self):
        with tempfile.TemporaryDirectory() as directory:
            state, none = Path(directory) / 's.json', Path(directory) / 'none.yml'
            state.write_text(json.dumps({'chunks': []}))
            waits = []
            def slow_tool(seconds=180):
                waits.append(seconds)
                return {'logins': [], 'failed': f'timed out after {seconds} s'}
            for flag, cap in (('--brief', True), ('--watch', False)):
                waits.clear()
                out = io.StringIO()
                with mock.patch.object(todo, 'live_logins', slow_tool), contextlib.redirect_stdout(out):
                    todo.main([flag, '--state', str(state), '--actions', str(none)] + (['--rounds', '1'] if flag == '--watch' else []))
                self.assertEqual(waits[0] <= 4, cap, (flag, waits))
                self.assertNotIn('Nothing needs you', out.getvalue())
                self.assertIn('could not be checked' if cap else "Can't tell: logins", out.getvalue())
        self.assertLessEqual(todo.BRIEF_LOGINS_SECONDS, 4)

    def test_unknown_chunk_names_are_cleaned_before_they_are_printed(self):
        result = {'items': [], 'unknown_chunks': ['a\x1b[2Jb'], 'unknown_actions': [], 'checks_ran': True}
        self.assertNotIn('\x1b', todo.render(result))

    def test_a_command_with_a_line_break_at_its_edge_is_refused_not_stripped_first(self):
        with tempfile.TemporaryDirectory() as directory:
            for index, command in enumerate(('"make x\\n"', '"\\nmake x"', '"make x\\r"')):
                path = write_registry(directory, f'owner_actions:\n  x:\n    needs: a\n    command: {command}\n    why: y\n    ask: true\n',
                                      f'edge{index}.yml')
                with self.assertRaises(todo.RegistryError, msg=command):
                    todo.load_actions((path,))

    def test_watch_also_follows_both_registries_and_reloads_them_without_crashing_on_a_bad_edit(self):
        paths = [str(p) for p in todo.signature_paths('/x/ack.json')]
        self.assertIn(str(todo.ACTIONS), paths)
        self.assertIn(str(todo.LOCAL_ACTIONS), paths)
        with tempfile.TemporaryDirectory() as directory:
            state, logins = Path(directory) / 's.json', Path(directory) / 'l.json'
            state.write_text(json.dumps({'chunks': []}))
            logins.write_text('{"logins": []}')
            registry = write_registry(directory, 'owner_actions: {q: {needs: a, command: ask-me, why: c, ask: true}}\n')
            def edit(_):
                registry.write_text('owner_actions: [this is broken and longer\n')
            out = io.StringIO()
            with mock.patch('time.sleep', edit), contextlib.redirect_stdout(out), mock.patch.object(sys.stdout, 'isatty', create=True, return_value=False):
                code = todo.main(['--watch', '--rounds', '2', '--state', str(state), '--logins', str(logins), '--actions', str(registry)])
            self.assertEqual(code, 0)
            self.assertIn('Next: ask-me', out.getvalue())
            self.assertIn('could not read', out.getvalue())
            self.assertIn('actions.yml', out.getvalue())

    def test_signature_changes_with_a_stamp_or_an_answer_and_not_otherwise(self):
        with tempfile.TemporaryDirectory() as directory:
            stamps, ack = Path(directory) / 'applied', Path(directory) / 'ack.json'
            stamps.mkdir()
            paths = [stamps, ack]
            empty = todo.signature(paths)
            self.assertEqual(todo.signature(paths), empty)
            (stamps / 'a.json').write_text('{}')
            with_stamp = todo.signature(paths)
            self.assertNotEqual(with_stamp, empty)
            ack.write_text('{}')
            self.assertNotEqual(todo.signature(paths), with_stamp)

    def test_watch_renders_once_then_again_only_after_a_change_and_survives_a_failing_render(self):
        with tempfile.TemporaryDirectory() as directory:
            stamps = Path(directory) / 'applied'
            stamps.mkdir()
            shown, calls = [], []
            def render_once():
                calls.append(1)
                if len(calls) == 3:
                    raise SystemExit('state broke')
                return f'render {len(calls)}'
            def sleep(_):
                if len(calls) == 1:
                    (stamps / 'a.json').write_text('1')
                if len(calls) == 2:
                    (stamps / 'b.json').write_text('2')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                todo.watch(render_once, [stamps], interval=0, rounds=5, clear=lambda: None, sleep=sleep)
            lines = out.getvalue().splitlines()
            self.assertEqual(len(calls), 3)  # unchanged rounds did not render again
            self.assertEqual(lines[:2], ['render 1', 'render 2'])
            self.assertIn('could not read the state: state broke', lines[2])


if __name__ == '__main__':
    unittest.main()
