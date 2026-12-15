#!/usr/bin/env python3
"""agentd-recover: selectors, refusals and the dry-run plan, with a fake `claude agents --json`."""
import importlib.util
import json
import os
import subprocess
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
            out = subprocess.run(['python3', '-I', str(SCRIPT), 'resolve', '3fa9c1'], env=env, capture_output=True, text=True,
                                 timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)['id'], A)
            out = subprocess.run(['python3', '-I', str(SCRIPT), 'resolve', 'nope-nope'], env=env, capture_output=True, text=True,
                                 timeout=30)
            self.assertEqual(out.returncode, 1)
            out = subprocess.run(['python3', '-I', str(SCRIPT), 'recover', '3fa9c1', '--force'], env=env, capture_output=True,
                                 text=True, timeout=30)
            self.assertEqual(out.returncode, 2)
            records = mod.load_records([str(home / '.claude')], str(fake), home=name)
            self.assertEqual([r['bridge'] for r in records], ['session_x'])


if __name__ == '__main__':
    unittest.main()
