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

    def test_id_at_the_wrong_account_says_so(self):
        with self.assertRaises(mod.Refused) as caught:
            mod.resolve('c0ffee@.claude-per2', self.records)
        self.assertIn('no running session with id', str(caught.exception))


class FlagTests(unittest.TestCase):
    def test_allowlisted_flags_are_copied(self):
        flags = mod.relaunch_flags(['/usr/bin/claude', '--continue', '-n', 'Mac Setup', '--model', 'sonnet',
                                    '--permission-mode=dontAsk', '--remote-control', '--autocompact', '100000', '--no-chrome'])
        self.assertEqual(flags, ['-n', 'Mac Setup', '--model', 'sonnet', '--permission-mode', 'dontAsk', '--remote-control',
                                 '--autocompact', '100000', '--no-chrome'])

    def test_any_other_flag_or_a_prompt_refuses(self):
        for args in (['--settings', '/x'], ['--add-dir', '/y'], ['--mcp-config', 'a'], ['fix', 'the', 'bug'], ['--model'],
                     ['--allowedTools', 'Bash'], ['--'], ['-n=x'], ['--resume=abc', 'fix-the-bug'], ['--continue=x']):
            with self.assertRaises(mod.Refused, msg=str(args)):
                mod.relaunch_flags(['claude', *args])

    def test_a_value_that_looks_like_a_flag_refuses_in_both_forms(self):
        for args in (['--name', '--settings'], ['--name=--dangerously-skip-permissions'], ['-n', '-x']):
            with self.assertRaises(mod.Refused, msg=str(args)):
                mod.relaunch_flags(['claude', *args])

    def test_a_value_may_contain_flag_text_and_spaces(self):
        self.assertEqual(mod.relaunch_flags(['claude', '-n', 'a --settings /x b']), ['-n', 'a --settings /x b'])

    def test_resume_flags_are_not_copied(self):
        self.assertEqual(mod.relaunch_flags(['claude', '--resume', 'abc', '--remote-control']), ['--remote-control'])
        self.assertEqual(mod.relaunch_flags(['claude', '--resume=abc']), [])

    def test_only_claude_programs_count(self):
        for argv in (None, [], ['python3', '-n', 'x'], ['node', 'server.js']):
            with self.assertRaises(mod.Refused, msg=str(argv)):
                mod.relaunch_flags(argv)
        self.assertEqual(mod.relaunch_flags(['node', '/x/claude', '--no-chrome']), ['--no-chrome'])
        self.assertEqual(mod.relaunch_flags(['/a b/claude/versions/2.1.0', '--no-chrome']), ['--no-chrome'])


class PlanTests(unittest.TestCase):
    def test_busy_or_unknown_status_refuses(self):
        for status in ('busy', 'unknown'):
            with self.assertRaises(mod.Refused):
                mod.plan(rec(A, status=status, cwd='/tmp'), ['/tmp'], argv=['claude'])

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
                    mod.plan(rec(A, cwd=str(cwd)), [str(root)], argv=['claude'])
            inside = root / 'repo'
            inside.mkdir()
            got = mod.plan(rec(A, cwd=str(inside)), [str(root)], argv=['claude', '--permission-mode', 'plan', '--remote-control'])
            self.assertEqual((got['mode'], got['cwd']), ('plan', os.path.realpath(inside)))
            self.assertEqual(got['flags'].count('--remote-control'), 1)
            plain = mod.plan(rec(A, cwd=str(inside)), [str(root)], argv=['claude'])
            self.assertEqual(plain['flags'], ['--remote-control'])  # a recovery reattaches Remote Control

    def test_account_rules_and_unreadable_arguments_refuse(self):
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaises(mod.Refused):
                mod.plan(rec(A, cwd=name), [name], argv=['claude'], caller_accounts=['.claude-per2'])
            with self.assertRaises(mod.Refused):
                mod.plan(rec(A, cwd=name, account='.claude-work'), [name], argv=['claude'])  # Vertex: no Remote Control
            with self.assertRaises(mod.Refused):
                mod.plan(rec(A, cwd=name, pid=2 ** 22 + 12345), [name])  # no such process: nothing is read, nothing guessed

    def test_the_arguments_of_a_real_process_are_read_exactly(self):
        import sys
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)', 'a b', "c'd"])
        self.addCleanup(proc.kill)
        self.addCleanup(proc.wait)
        got = None
        for _ in range(50):
            got = mod.argv_of(proc.pid)
            if got and got[-2:] == ['a b', "c'd"]:
                break
            import time
            time.sleep(0.1)
        self.assertEqual(got[-2:], ['a b', "c'd"])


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
        return rec(A, cwd=str(self.cwd), **dict({'name': 'claude-personal-proj-t1'}, **kw))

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
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), [str(self.home / '.claude')],
                          wait=3, home=str(self.home))
        self.assertEqual(calls.read_text(), f'resume claude-personal-proj-t1 --session-id {A} --pid 1\n')
        self.assertEqual(out, {'session': 'claude-personal-proj-t1', 'id': A, 'conversation_resumed': True,
                               'remote_control_attached': True, 'pid': 99})
        (self.home / '.claude/sessions/99.json').unlink()
        calls.unlink()  # the fake claude lists the old pid again
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), [str(self.home / '.claude')],
                          wait=3, home=str(self.home))
        self.assertEqual((out['conversation_resumed'], out['remote_control_attached']), (True, False))

    def test_the_same_id_listed_on_two_accounts_is_checked_on_the_chosen_one(self):
        self.session()
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        starter, claude, calls = self.fakes(new_pid=99)  # the fake lists the one session for every account
        homes = [str(self.home / '.claude'), str(self.home / '.claude-per2')]
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), homes, wait=3, home=str(self.home))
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
        homes = [str(self.home / '.claude'), str(self.home / '.claude-per2')]
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), homes, wait=1, home=str(self.home))
        self.assertEqual(out['conversation_resumed'], False)
        self.assertNotIn('pid', out)

    def test_the_same_pid_after_the_wait_is_not_a_success(self):
        self.session()
        starter, claude, _ = self.fakes(new_pid=None)  # the fake claude keeps listing pid 1
        out = mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), [str(self.home / '.claude')],
                          wait=1, home=str(self.home))
        self.assertEqual((out['conversation_resumed'], out['remote_control_attached']), (False, False))
        self.assertNotIn('pid', out)

    def test_a_refusal_by_agent_start_is_carried_and_nothing_is_reported_resumed(self):
        self.session()
        starter, claude, _ = self.fakes(resume_exit=1)
        with self.assertRaises(mod.Refused) as caught:
            mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), [str(self.home / '.claude')],
                        wait=1, home=str(self.home))
        self.assertIn('agent-start resume refused: boom', str(caught.exception))

    def test_a_session_that_turned_busy_since_the_plan_is_not_stopped(self):
        self.session()
        starter, claude, calls = self.fakes(status='busy')
        with self.assertRaises(mod.Refused) as caught:
            mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), [str(self.home / '.claude')],
                        wait=1, home=str(self.home))
        self.assertIn('changed since the plan', str(caught.exception))
        self.assertFalse(calls.exists())

    def test_agent_start_missing_is_a_refusal_not_a_traceback(self):
        self.session()
        _, claude, _ = self.fakes()
        with self.assertRaises(mod.Refused) as caught:
            mod.recover(self.record(pid=1), str(self.state), str(self.home / 'no-such'), str(claude),
                        [str(self.home / '.claude')], wait=1, home=str(self.home))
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

    def test_run_plans_without_the_process_flags_a_normal_agent_start_session_has(self):
        # the prompt, --settings and --add-dir of an agent-start launch refuse relaunch_flags; --run does not need them
        record = self.record()
        agent_start_argv = ['claude', '--permission-mode', 'auto', '--no-chrome', '--settings', '/s.json', '--add-dir', '/d',
                            '--name', 'x', 'Task from agent-start (prompt file: /p):\n\ndo it']
        with self.assertRaises(mod.Refused):
            mod.plan(record, [str(self.home / 'src')], argv=agent_start_argv)
        got = mod.plan(record, [str(self.home / 'src')], argv=agent_start_argv, flags=False)
        self.assertEqual((got['flags'], got['steps']), ([], []))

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
            mod.recover(self.record(pid=1), str(self.state), str(slow), str(claude), [str(self.home / '.claude')],
                        wait=-59, home=str(self.home))
        self.assertIn('outcome unknown', str(caught.exception))

    def test_a_session_agent_start_did_not_start_never_reaches_agent_start(self):
        starter, claude, calls = self.fakes()
        with self.assertRaises(mod.Refused):
            mod.recover(self.record(pid=1), str(self.state), str(starter), str(claude), [str(self.home / '.claude')],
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
