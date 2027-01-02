#!/usr/bin/env python3
"""agentd-recover: selectors, refusals and the dry-run plan, with a fake `claude agents --json`."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agentd-recover.py'
spec = importlib.util.spec_from_file_location('agentd_recover', SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

A = '3fa9c1d2-0000-4000-8000-123456789abc'
B = '3fa9c1d2-1111-4000-8000-123456789abc'
C = 'c0ffee00-2222-4000-8000-123456789abc'


def rec(sid, account='.claude', name='Mac Setup', status='idle', cwd='/x', pid=1):
    return {'account': account, 'config_dir': '/h/' + account, 'id': sid, 'name': name, 'pid': pid, 'cwd': cwd,
            'started': 1.0, 'status': status, 'bridge': None}


class ResolveTests(unittest.TestCase):
    records = [rec(A), rec(B, '.claude-per2'), rec(C, name='Other')]

    def test_title_prefix_and_id_at_account(self):
        self.assertEqual(mod.resolve('Other', self.records)['id'], C)
        self.assertEqual(mod.resolve('c0ffee', self.records)['id'], C)
        self.assertEqual(mod.resolve('3fa9c1@.claude-per2', self.records)['id'], B)
        self.assertEqual(mod.resolve('3fa9c1d2-0', self.records)['id'], A)

    def test_ambiguous_title_or_prefix_is_refused_with_candidates(self):
        for selector in ('Mac Setup', '3fa9c1'):
            with self.assertRaises(mod.Refused) as caught:
                mod.resolve(selector, self.records)
            text = str(caught.exception)
            self.assertIn('ambiguous', text)
            self.assertIn(A, text)
            self.assertIn('.claude-per2', text)

    def test_short_prefix_and_unknown_and_odd_selectors_are_refused(self):
        for selector in ('3fa9c', 'nothing', '', 'a\nb', '3fa9c1@.nope'):
            with self.assertRaises(mod.Refused, msg=selector):
                mod.resolve(selector, self.records)

    def test_a_title_that_looks_like_an_id_still_resolves_by_title(self):
        records = [rec(A, name='deadbeef')]
        self.assertEqual(mod.resolve('deadbeef', records)['id'], A)

    def test_an_id_prefix_and_a_title_naming_different_sessions_are_ambiguous(self):
        records = [rec('facade00-0000-4000-8000-123456789abc', name='x'), rec(C, name='facade')]
        with self.assertRaises(mod.Refused) as caught:
            mod.resolve('facade', records)
        self.assertIn('ambiguous', str(caught.exception))

    def test_a_failed_account_listing_makes_an_unqualified_selector_unsafe(self):
        records = [rec(A), rec(C, name='Other')]
        for selector in ('Other', 'c0ffee', 'Mac Setup'):
            with self.assertRaises(mod.Refused, msg=selector) as caught:
                mod.resolve(selector, records, failed=['.claude-per2'])
            self.assertIn('.claude-per2', str(caught.exception))
        self.assertEqual(mod.resolve('c0ffee@.claude', records, failed=['.claude-per2'])['id'], C)

    def test_id_at_an_account_whose_listing_failed_says_the_listing_failed(self):
        # "no running session" would read as an answer about a session it could not look for
        with self.assertRaises(mod.Refused) as caught:
            mod.resolve('c0ffee@.claude-per2', [rec(A)], failed=['.claude-per2'])
        self.assertIn('session list of .claude-per2 failed', str(caught.exception))
        self.assertNotIn('no running session', str(caught.exception))

    def test_load_records_names_the_accounts_it_could_not_list(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name).resolve()
            for account in ('.claude', '.claude-per2'):
                (home / account / 'sessions').mkdir(parents=True)
            fake = home / 'claude'
            fake.write_text('#!/bin/sh\ncase "$CLAUDE_CONFIG_DIR" in *per2) exit 1;; esac\necho "[]"\n')
            fake.chmod(0o755)
            failed = []
            mod.load_records([str(home / '.claude'), str(home / '.claude-per2')], str(fake), home=str(home), failed=failed)
            self.assertEqual(failed, ['.claude-per2'])

    def test_a_home_folder_that_cannot_be_listed_is_named_as_a_failure(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name).resolve()
            (home / '.claude').mkdir()
            (home / '.claude-per2/sessions').mkdir(parents=True)
            failed = []
            with mock.patch.object(mod.os, 'listdir', side_effect=PermissionError):
                found = mod.default_homes(str(home), failed)
            self.assertEqual(found, [str(home / '.claude')])  # the other account is not discovered
            self.assertEqual(failed, ['(the accounts in the home folder)'])
            failed = []
            self.assertEqual(len(mod.default_homes(str(home), failed)), 2)
            self.assertEqual(failed, [])

    def test_an_account_folder_that_cannot_be_looked_at_is_named_as_a_failure(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name).resolve()
            (home / '.claude/sessions').mkdir(parents=True)
            (home / '.claude-per2/sessions').mkdir(parents=True)
            (home / '.claude-per3').mkdir()  # no sessions folder: not an account
            real = mod.os.stat

            def stat(path, *args, **kwargs):
                if str(path).endswith('.claude-per2/sessions'):
                    raise PermissionError(13, 'denied')
                return real(path, *args, **kwargs)
            failed = []
            with mock.patch.object(mod.os, 'stat', side_effect=stat):
                found = mod.default_homes(str(home), failed)
            self.assertEqual(found, [str(home / '.claude')])
            self.assertEqual(failed, ['.claude-per2'])
            failed = []  # the main account's own folder, when it cannot be looked at
            with mock.patch.object(mod.os, 'stat', side_effect=PermissionError(13, 'denied')):
                self.assertEqual(mod.load_records([str(home / '.claude')], 'true', home=str(home), failed=failed), [])
            self.assertEqual(failed, ['.claude'])
            failed = []  # a missing folder is no failure
            mod.load_records([str(home / '.claude-none')], 'true', home=str(home), failed=failed)
            self.assertEqual(failed, [])

    def test_id_at_the_wrong_account_says_so(self):
        with self.assertRaises(mod.Refused) as caught:
            mod.resolve('c0ffee@.claude-per2', self.records)
        self.assertIn('no running session with id', str(caught.exception))


class PlanTests(unittest.TestCase):
    def test_busy_or_unknown_status_refuses(self):
        for status in ('busy', 'unknown'):
            with self.assertRaises(mod.Refused):
                mod.plan(rec(A, status=status, cwd='/tmp'), ['/tmp'])

    def test_folder_outside_the_roots_refuses_even_through_a_link(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name) / 'src'
            root.mkdir()
            outside = Path(name) / 'out'
            outside.mkdir()
            sibling = Path(name) / 'src2'
            sibling.mkdir()
            (root / 'link').symlink_to(outside)
            for cwd in (root / 'link', sibling, 'relative/path'):
                with self.assertRaises(mod.Refused, msg=str(cwd)):
                    mod.plan(rec(A, cwd=str(cwd)), [str(root)])
            inside = root / 'repo'
            inside.mkdir()
            got = mod.plan(rec(A, cwd=str(inside)), [str(root)])
            self.assertEqual(got['cwd'], os.path.realpath(inside))

    def test_account_rules_refuse(self):
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaises(mod.Refused):
                mod.plan(rec(A, cwd=name), [name], caller_accounts=['.claude-per2'])
            with self.assertRaises(mod.Refused):
                mod.plan(rec(A, cwd=name, account='.claude-work'), [name])  # Vertex: no Remote Control


class RecoverTests(unittest.TestCase):
    """--run: the agent-start session is found by its record, agent-start resume does the stop and start, and the
    two outcomes are reported apart."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.cwd = self.home / 'src/proj'
        self.cwd.mkdir(parents=True)
        self.state = self.home / 'state'

    def session(self, name='claude-personal-proj-t1', pair='claude/personal', start=None, title=None):
        d = self.state / name
        d.mkdir(parents=True)
        lines = [f'pair={pair}', f'start={start or self.cwd}'] + ([f'title={title}'] if title else [])
        (d / 'meta').write_text('\n'.join(lines) + '\n')

    def record(self, **kw):
        record = rec(A, cwd=str(self.cwd), **dict({'name': 'claude-personal-proj-t1'}, **kw))
        record['config_dir'] = str(self.home / record['account'])
        return record

    def test_the_session_is_found_by_name_or_title_and_must_match_account_and_folder(self):
        self.session()
        self.assertEqual(mod.agent_start_session(self.record(), str(self.state)), 'claude-personal-proj-t1')
        self.session('claude-personal-proj-t2', title='Fix CI')
        self.assertEqual(mod.agent_start_session(self.record(name='Fix CI'), str(self.state)), 'claude-personal-proj-t2')
        for bad in (self.record(account='.claude-per2'), self.record(name='Other'), rec(A, cwd=str(self.home))):
            with self.assertRaises(mod.Refused, msg=str(bad)):
                mod.agent_start_session(bad, str(self.state))
        with self.assertRaises(mod.Refused):  # no state at all: nothing agent-start started
            mod.agent_start_session(self.record(), str(self.home / 'none'))

    def test_a_folder_recorded_with_a_trailing_slash_is_the_same_folder(self):
        self.session(start=f'{self.cwd}/')  # what agent-start wrote for a worktree
        self.assertEqual(mod.agent_start_session(self.record(), str(self.state)), 'claude-personal-proj-t1')

    def test_two_sessions_for_one_record_are_ambiguous(self):
        self.session()
        self.session('claude-personal-proj-t9', title='claude-personal-proj-t1')
        with self.assertRaises(mod.Refused) as caught:
            mod.agent_start_session(self.record(), str(self.state))
        self.assertIn('unambiguously', str(caught.exception))

    def fakes(self, resume_exit=0, new_pid=None, status='idle'):
        calls = self.home / 'resume-calls'
        starter = self.home / 'agent-start'
        starter.write_text(f'#!/bin/sh\necho "$*" >> {calls}\necho "boom" >&2\nexit {resume_exit}\n')
        starter.chmod(0o755)
        (self.home / '.claude/sessions').mkdir(parents=True, exist_ok=True)
        claude = self.home / 'claude'  # lists pid 1 until resume was called, then the new pid (if any)
        claude.write_text('#!/bin/sh\npid=1\n[ -e %s ] && pid=%d\ncat <<EOF\n[{"pid": $pid, "cwd": "%s", "kind": "interactive", '
                          '"startedAt": 1000000, "sessionId": "%s", "name": "claude-personal-proj-t1", "status": "%s"}]\nEOF\n'
                          % (calls, new_pid or 1, self.cwd, A, status))
        claude.chmod(0o755)
        if new_pid:
            (self.home / f'.claude/sessions/{new_pid}.json').write_text(json.dumps({'sessionId': A, 'bridgeSessionId': 'session_y'}))
        return starter, claude, calls

    def test_a_resumed_conversation_and_remote_control_are_reported_separately(self):
        self.session()
        starter, claude, calls = self.fakes(new_pid=99)
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude),
                          wait=3, home=str(self.home))
        self.assertEqual(calls.read_text(), f'resume claude-personal-proj-t1 --session-id {A} --pid 1\n')
        self.assertEqual(out, {'session': 'claude-personal-proj-t1', 'id': A, 'conversation_resumed': True,
                               'remote_control_attached': True, 'pid': 99})
        (self.home / '.claude/sessions/99.json').unlink()
        calls.unlink()  # the fake claude lists the old pid again
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude),
                          wait=3, home=str(self.home))
        self.assertEqual((out['conversation_resumed'], out['remote_control_attached']), (True, False))

    def test_the_same_id_listed_on_two_accounts_is_checked_on_the_chosen_one(self):
        self.session()
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        starter, claude, calls = self.fakes(new_pid=99)  # the fake lists the one session for every account
        log = self.home / 'listings'
        claude.write_text(claude.read_text().replace('pid=1', f'echo "$CLAUDE_CONFIG_DIR" >> "{log}"\npid=1'))
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), wait=3, home=str(self.home))
        self.assertEqual(log.read_text().splitlines(), [str(self.home / '.claude')] * 2)
        self.assertEqual(calls.read_text(), f'resume claude-personal-proj-t1 --session-id {A} --pid 1\n')
        self.assertEqual((out['conversation_resumed'], out['pid']), (True, 99))

    def test_a_new_pid_for_the_same_id_on_another_account_is_not_a_resume(self):
        self.session()
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        starter, _, calls = self.fakes()
        claude = self.home / 'claude2'  # the chosen account keeps pid 1; the other lists pid 99 once resume was called
        claude.write_text('#!/bin/sh\npid=1\ncase "$CLAUDE_CONFIG_DIR" in *per2) [ -e %s ] && pid=99;; esac\ncat <<EOF\n'
                          '[{"pid": $pid, "cwd": "%s", "kind": "interactive", "startedAt": 1000000, "sessionId": "%s", '
                          '"name": "claude-personal-proj-t1", "status": "idle"}]\nEOF\n' % (calls, self.cwd, A))
        claude.chmod(0o755)
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), wait=1, home=str(self.home))
        self.assertEqual(out['conversation_resumed'], False)
        self.assertNotIn('pid', out)

    def test_the_same_pid_after_the_wait_is_not_a_success(self):
        self.session()
        starter, claude, _ = self.fakes(new_pid=None)  # the fake claude keeps listing pid 1
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude),
                          wait=1, home=str(self.home))
        self.assertEqual((out['conversation_resumed'], out['remote_control_attached']), (False, False))
        self.assertNotIn('pid', out)

    def test_a_refusal_by_agent_start_is_carried_and_nothing_is_reported_resumed(self):
        self.session()
        starter, claude, _ = self.fakes(resume_exit=1)
        with self.assertRaises(mod.Refused) as caught:
            mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude),
                        wait=1, home=str(self.home))
        self.assertIn('agent-start resume refused: boom', str(caught.exception))

    def test_a_session_that_turned_busy_since_the_plan_is_not_stopped(self):
        self.session()
        starter, claude, calls = self.fakes(status='busy')
        with self.assertRaises(mod.Refused) as caught:
            mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude),
                        wait=1, home=str(self.home))
        self.assertIn('changed since the plan', str(caught.exception))
        self.assertFalse(calls.exists())

    def test_agent_start_missing_is_a_refusal_not_a_traceback(self):
        self.session()
        _, claude, _ = self.fakes()
        with self.assertRaises(mod.Refused) as caught:
            mod.recover(self.record(pid=1), str(self.state), str(self.home / 'no-such'), str(claude),
                        wait=1, home=str(self.home))
        self.assertIn('cannot run agent-start', str(caught.exception))

    def test_a_record_named_like_the_directory_does_not_match_a_titled_session(self):
        self.session(title='Fix CI')  # launched with --name "Fix CI", so the bare name is somebody else's
        with self.assertRaises(mod.Refused):
            mod.agent_start_session(self.record(), str(self.state))

    def test_non_utf8_meta_and_entries_without_meta_are_skipped_safely(self):
        self.session()
        (self.state / 'worktrees').mkdir()
        (self.state / 'results').mkdir()
        bad = self.state / 'claude-personal-proj-bad'
        bad.mkdir()
        (bad / 'meta').write_bytes(b'pair=claude/personal\nstart=\xff\xfe\n')
        self.assertEqual(mod.agent_start_session(self.record(), str(self.state)), 'claude-personal-proj-t1')

    def test_run_through_main_resumes_and_exits_by_the_outcome(self):
        self.session()
        starter, claude, _ = self.fakes(new_pid=99)
        (self.home / '.claude/sessions').mkdir(parents=True, exist_ok=True)
        env = {'PATH': os.environ['PATH'], 'HOME': str(self.home), 'AGENTD_CLAUDE': str(claude),
               'AGENTD_AGENT_START': str(starter), 'AGENTD_AGENT_START_STATE': str(self.state),
               'AGENTD_ROOTS': str(self.home / 'src')}
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), 'recover', 'claude-personal-proj-t1', '--run'], env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertTrue(json.loads(out.stdout)['conversation_resumed'])


    def test_dry_run_matches_run_for_an_agent_start_session(self):
        self.session()
        _, claude, _ = self.fakes()
        env = {'PATH': os.environ['PATH'], 'HOME': str(self.home), 'AGENTD_CLAUDE': str(claude),
               'AGENTD_AGENT_START_STATE': str(self.state), 'AGENTD_ROOTS': str(self.home / 'src')}
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), 'recover', 'claude-personal-proj-t1', '--dry-run'], env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn('agent-start resume claude-personal-proj-t1', json.loads(out.stdout)['steps'][0])

    def test_a_slow_agent_start_is_terminated_and_reported_unknown(self):
        self.session()
        _, claude, _ = self.fakes()
        slow = self.home / 'slow'
        slow.write_text('#!/bin/sh\nsleep 30\n')
        slow.chmod(0o755)
        with self.assertRaises(mod.Refused) as caught:
            mod.recover(self.record(pid=1), str(self.state), str(slow), str(claude),
                        wait=-419, home=str(self.home))  # a limit of one second
        self.assertIn('outcome unknown', str(caught.exception))

    def test_a_session_agent_start_did_not_start_never_reaches_agent_start(self):
        starter, claude, calls = self.fakes()
        with self.assertRaises(mod.Refused):
            mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude),
                        wait=1, home=str(self.home))
        self.assertFalse(calls.exists())


class CliTests(unittest.TestCase):
    def test_resolve_through_a_fake_claude(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            (home / '.claude/sessions').mkdir(parents=True)
            fake = home / 'claude'
            fake.write_text('#!/bin/sh\ncat <<EOF\n[{"pid": 4242, "cwd": "%s", "kind": "interactive", "startedAt": 1000000, '
                            '"sessionId": "%s", "name": "Mac Setup", "status": "idle"}, {"pid": 7, "kind": "daemon"}]\nEOF\n'
                            % (name, A))
            fake.chmod(0o755)
            (home / '.claude/sessions/4242.json').write_text(json.dumps({'sessionId': A, 'bridgeSessionId': 'session_x'}))
            env = {'PATH': os.environ['PATH'], 'HOME': name, 'AGENTD_CLAUDE': str(fake)}
            out = subprocess.run([sys.executable, '-I', str(SCRIPT), 'resolve', '3fa9c1'], env=env, capture_output=True, text=True,
                                 timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)['id'], A)
            out = subprocess.run([sys.executable, '-I', str(SCRIPT), 'resolve', 'nope-nope'], env=env, capture_output=True, text=True,
                                 timeout=30)
            self.assertEqual(out.returncode, 1)
            out = subprocess.run([sys.executable, '-I', str(SCRIPT), 'recover', '3fa9c1', '--force'], env=env, capture_output=True,
                                 text=True, timeout=30)
            self.assertEqual(out.returncode, 2)
            records = mod.load_records([str(home / '.claude')], str(fake), home=name)
            self.assertEqual([r['bridge'] for r in records], ['session_x'])


if __name__ == '__main__':
    unittest.main()
