#!/usr/bin/env python3
"""agent-handoff: one handoff file per checkout, reinjected by the SessionStart hook after a compaction or /clear."""
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-handoff.py'


class AgentHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = {'HOME': str(self.home), 'PATH': os.environ['PATH'], 'GIT_CONFIG_GLOBAL': '/dev/null',
                    'GIT_CONFIG_NOSYSTEM': '1'}
        self.repo = self.home / 'src/proj'
        (self.repo / 'sub').mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True, env=self.env)

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self, *args, cwd=None, stdin=''):
        return subprocess.run(['python3', '-I', str(SCRIPT), *args], cwd=cwd or self.repo, env=self.env,
                              input=stdin, capture_output=True, text=True, timeout=30)

    def hook(self, source, cwd):
        return self.run_it('session-start', cwd=self.home, stdin=json.dumps({'source': source, 'cwd': str(cwd)}))

    def laptop_checkout(self):
        (self.repo / 'site.yml').write_text('---\n')
        (self.repo / 'scripts').mkdir(exist_ok=True)
        (self.repo / 'scripts/machine-state.py').write_text('# untrusted checkout code\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'site.yml', 'scripts/machine-state.py'], check=True, env=self.env)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
                        'commit', '-qm', 'fixture'], check=True, env=self.env)
        head = subprocess.run(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], check=True, capture_output=True,
                              text=True, env=self.env).stdout.strip()
        self.env['XDG_STATE_HOME'] = str(self.home / 'state-root')
        state_dir = Path(self.env['XDG_STATE_HOME']) / 'laptop-setup'
        state_dir.mkdir(parents=True)
        return head, state_dir / 'state.json'

    def write_machine_state(self, path, *, head, generated=None, summary='laptop-setup: 3 applied'):
        path.write_text(json.dumps({'generated_at': generated or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                                    'repo': {'head': head}, 'summary': summary}))

    def test_clear_records_the_new_conversation_of_a_kept_session(self):
        target = self.home / '.local/state/agent-start/s1/conversation'
        target.parent.mkdir(parents=True)
        target.write_text('old\n')
        elsewhere = self.home / 'conversation'
        elsewhere.write_text('old\n')
        new = '0b7c1f52-93aa-4c1e-8d5e-2f4a6b7c8d9e'

        def start(source, path):
            self.env['AGENT_START_CONVERSATION'] = str(path)
            out = self.run_it('session-start', cwd=self.home,
                              stdin=json.dumps({'source': source, 'cwd': str(self.repo), 'session_id': new}))
            self.assertEqual(out.returncode, 0, out.stderr)

        for source in ('startup', 'resume', 'compact'):  # a claude nested in the session starts so
            start(source, target)
        start('clear', elsewhere)
        self.assertEqual((target.read_text(), elsewhere.read_text()), ('old\n', 'old\n'))
        start('clear', target)
        self.assertEqual(target.read_text(), new + '\n')
        out = self.run_it('session-start', cwd=self.home,
                          stdin=json.dumps({'source': 'resume', 'cwd': str(self.repo), 'session_id': new}))
        self.assertIn('refresh its state', out.stdout)

    def test_session_start_machine_state_is_fresh_for_matching_head(self):
        head, path = self.laptop_checkout()
        self.write_machine_state(path, head=head, summary='laptop-setup: 3 applied\n1 pending')
        out = self.hook('resume', self.repo / 'sub')
        self.assertEqual(out.returncode, 0)
        self.assertIn('laptop-setup: 3 applied 1 pending; checked ', out.stdout)
        self.assertIn(f' at {head[:8]}', out.stdout)
        self.assertNotIn('stale', out.stdout)

    def test_session_start_machine_state_old_and_different_head_are_stale(self):
        head, path = self.laptop_checkout()
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.write_machine_state(path, head=head, generated=old)
        out = self.hook('compact', self.repo)
        self.assertIn('; stale, refresh: make state QUICK=1', out.stdout)
        different = '0' * 40 if head != '0' * 40 else '1' * 40
        self.write_machine_state(path, head=different)
        out = self.hook('clear', self.repo)
        self.assertIn(f'(this checkout at {head[:8]}); stale, refresh: make state QUICK=1', out.stdout)

    def test_session_start_machine_state_missing_or_malformed(self):
        _, path = self.laptop_checkout()
        out = self.hook('startup', self.repo)
        self.assertIn('laptop-setup: machine state never checked; run make state (no root)', out.stdout)
        path.write_text('{broken')
        self.assertEqual(self.hook('startup', self.repo).stdout, '')

    def test_session_start_machine_state_startup_does_not_need_a_handoff(self):
        head, path = self.laptop_checkout()
        self.write_machine_state(path, head=head)
        out = self.hook('startup', self.repo)
        self.assertIn('laptop-setup: 3 applied', out.stdout)
        self.assertNotIn('Handoff for this checkout', out.stdout)

    def test_one_file_per_checkout_outside_the_repo(self):
        path = self.run_it('path').stdout.strip()
        self.assertEqual(path, self.run_it('path', cwd=self.repo / 'sub').stdout.strip())
        self.assertEqual(Path(path).parent, self.home / '.local/state/agent-handoff')
        self.assertRegex(Path(path).name, r'^src_proj-[0-9a-f]{10}\.md$')
        self.assertEqual(self.run_it('show').returncode, 1)

    def test_outside_a_repo_one_per_session(self):
        self.assertEqual(self.run_it('path', cwd=self.home).returncode, 2)  # no session id
        self.env['CLAUDE_CODE_SESSION_ID'] = 'abcd1234-ef'
        p = Path(self.run_it('path', cwd=self.home).stdout.strip())
        self.assertEqual(p.name, 'session-abcd1234-ef.md')
        p.write_text('goal: triage\n')
        hook = {'source': 'compact', 'cwd': str(self.home), 'session_id': 'abcd1234-ef'}
        self.assertIn('goal: triage', self.run_it('session-start', stdin=json.dumps(hook)).stdout)
        self.assertEqual(self.run_it('session-start', stdin=json.dumps(dict(hook, session_id='other-session'))).stdout,
                         '')
        self.env['CLAUDE_CODE_SESSION_ID'] = '../../etc'
        self.assertEqual(self.run_it('path', cwd=self.home).returncode, 2)

    def register(self, session, name, folder, source='user'):
        d = self.home / '.claude/sessions'
        d.mkdir(parents=True, exist_ok=True)
        (d / f'{abs(hash(session))}.json').write_text(json.dumps(
            {'sessionId': session, 'name': name, 'nameSource': source, 'cwd': str(folder)}))

    def path_of(self, session, cwd=None):
        self.env['CLAUDE_CODE_SESSION_ID'] = session
        return Path(self.run_it('path', cwd=cwd).stdout.strip())

    def start(self, source, session, cwd=None):
        hook = {'source': source, 'cwd': str(cwd or self.repo), 'session_id': session}
        return self.run_it('session-start', stdin=json.dumps(hook)).stdout

    def test_named_sessions_in_one_checkout_keep_their_own_handoffs(self):
        self.register('aaaaaaaa-1', 'Laptop Setup', self.repo)
        self.register('bbbbbbbb-2', 'Agent Config', self.repo)
        one, two = self.path_of('aaaaaaaa-1'), self.path_of('bbbbbbbb-2')
        self.assertNotEqual(one, two)
        self.assertRegex(one.name, r'^named-Laptop_Setup-[0-9a-f]{10}\.md$')
        one.write_text('goal: provisioning\n')
        two.write_text('goal: hooks\n')
        out = self.start('compact', 'aaaaaaaa-1')
        self.assertIn("Handoff for session 'Laptop Setup'", out)
        self.assertIn('goal: provisioning', out)
        self.assertNotIn('goal: hooks', out)

    def agent_start_env(self, name, folder):
        self.env.update(AGENT_START_SESSION='codex-personal-x', AGENT_NAME=name, AGENT_START_DIR=str(folder))

    def test_a_session_agent_start_started_without_a_claude_id_is_keyed_from_its_environment(self):
        self.register('aaaaaaaa-1', "Daniel's Health", self.repo)
        from_claude = self.path_of('aaaaaaaa-1')
        del self.env['CLAUDE_CODE_SESSION_ID']
        self.agent_start_env("Daniel's Health", self.repo)
        self.assertEqual(Path(self.run_it('path', cwd=self.home).stdout.strip()), from_claude)  # the same file, from anywhere
        self.assertEqual(Path(self.run_it('path', cwd=self.repo / 'sub').stdout.strip()), from_claude)
        self.agent_start_env('Other Name', self.repo)
        self.assertNotEqual(Path(self.run_it('path').stdout.strip()), from_claude)

    def test_a_claude_session_keeps_its_registry_and_a_stray_environment_is_ignored(self):
        self.register('aaaaaaaa-1', 'Reviews', self.repo)
        own = self.path_of('aaaaaaaa-1')
        self.agent_start_env('Someone Else', self.repo)  # a nested claude inherits its parent's environment
        self.assertEqual(self.path_of('aaaaaaaa-1'), own)
        self.env['CLAUDE_CODE_SESSION_ID'] = 'zzzzzzzz-9'  # unregistered: unnamed, never the parent's handoff
        self.assertRegex(Path(self.run_it('path').stdout.strip()).name, r'^src_proj-[0-9a-f]{10}\.md$')

    def test_a_delegate_child_inside_an_agent_start_session_is_not_that_session(self):
        self.agent_start_env('Parent Role', self.repo)
        parent = Path(self.run_it('path').stdout.strip())
        self.assertRegex(parent.name, r'^named-Parent_Role-')
        self.env['DELEGATE_DEPTH'] = '1'  # delegate's children inherit AGENT_* and are not the session
        self.assertRegex(Path(self.run_it('path').stdout.strip()).name, r'^src_proj-[0-9a-f]{10}\.md$')

    def test_an_incomplete_agent_start_environment_names_nobody(self):
        for env in ({'AGENT_NAME': 'X'}, {'AGENT_START_SESSION': 's', 'AGENT_NAME': 'X'},
                    {'AGENT_START_SESSION': 's', 'AGENT_NAME': ' ', 'AGENT_START_DIR': str(self.repo)},
                    {'AGENT_START_SESSION': 's', 'AGENT_NAME': 'X', 'AGENT_START_DIR': 'relative/dir'}):
            self.env.update(env)
            self.assertRegex(Path(self.run_it('path').stdout.strip()).name, r'^src_proj-[0-9a-f]{10}\.md$', env)
            for k in env:
                del self.env[k]

    def test_a_name_finds_its_handoff_after_clear_restart_and_a_cd(self):
        self.register('aaaaaaaa-1', 'Reviews', self.home)  # started outside any repository
        first = self.path_of('aaaaaaaa-1', cwd=self.home)
        first.write_text('goal: review\n')
        self.register('cccccccc-3', 'Reviews', self.home)  # /clear or a restart: a new session id
        self.assertEqual(self.path_of('cccccccc-3', cwd=self.repo), first)
        self.assertIn('goal: review', self.start('clear', 'cccccccc-3', cwd=self.home))
        started = self.start('startup', 'cccccccc-3', cwd=self.home)
        self.assertIn(str(first), started)
        self.assertNotIn('goal: review', started)  # a pointer only: the person may be starting other work

    def test_a_named_session_is_never_given_the_unnamed_handoff(self):
        shared = Path(self.run_it('path').stdout.strip())
        shared.write_text('goal: someone else\n')
        self.register('aaaaaaaa-1', 'Agent Config', self.repo)
        out = self.start('compact', 'aaaaaaaa-1')
        self.assertIn(str(shared), out)
        self.assertNotIn('goal: someone else', out)

    def test_the_same_name_in_two_folders_is_two_handoffs(self):
        self.register('aaaaaaaa-1', 'Reviews', self.repo)
        self.register('bbbbbbbb-2', 'Reviews', self.home)
        self.assertNotEqual(self.path_of('aaaaaaaa-1'), self.path_of('bbbbbbbb-2', cwd=self.home))

    def test_a_finished_handoff_is_not_pointed_at(self):
        shared = Path(self.run_it('path').stdout.strip())
        shared.write_text('goal: over\n')
        self.run_it('done')
        self.register('aaaaaaaa-1', 'Reviews', self.repo)
        self.assertNotIn(str(shared), self.start('compact', 'aaaaaaaa-1'))
        own = self.path_of('aaaaaaaa-1')
        own.write_text('goal: also over\n')
        self.run_it('done')
        self.assertEqual(self.start('startup', 'aaaaaaaa-1'), '')

    def test_renaming_outside_a_repository_points_at_the_session_file(self):
        before = self.path_of('aaaaaaaa-1', cwd=self.home)
        before.write_text('goal: before the name\n')
        self.register('aaaaaaaa-1', 'Reviews', self.home)
        self.assertIn(str(before), self.start('compact', 'aaaaaaaa-1', cwd=self.home))

    def test_automatic_names_and_a_broken_registry_keep_the_checkout_file(self):
        shared = self.path_of('aaaaaaaa-1')
        self.register('aaaaaaaa-1', 'host-claude-personal', self.repo, source='auto')
        (self.home / '.claude/sessions/broken.json').write_text('{')
        (self.home / '.claude/sessions/list.json').write_text('[]')
        self.assertEqual(self.path_of('aaaaaaaa-1'), shared)

    def test_the_latest_registry_entry_for_a_session_wins(self):
        d = self.home / '.claude/sessions'
        d.mkdir(parents=True)
        entries = {name: d / f'{name}.json' for name in ('a', 'b')}
        for name, entry in entries.items():
            entry.write_text(json.dumps(
                {'sessionId': 'aaaaaaaa-1', 'name': name, 'nameSource': 'user', 'cwd': str(self.repo)}))
        for newest in ('a', 'b'):  # either order of the directory listing
            for name, entry in entries.items():
                os.utime(entry, (2, 2) if name == newest else (1, 1))
            self.assertTrue(self.path_of('aaaaaaaa-1').name.startswith(f'named-{newest}-'))

    def test_the_registry_follows_the_config_dir(self):
        self.env['CLAUDE_CONFIG_DIR'] = str(self.home / '.claude-work')
        d = self.home / '.claude-work/sessions'
        d.mkdir(parents=True)
        (d / '1.json').write_text(json.dumps(
            {'sessionId': 'aaaaaaaa-1', 'name': 'Work', 'nameSource': 'user', 'cwd': str(self.repo)}))
        self.assertTrue(self.path_of('aaaaaaaa-1').name.startswith('named-Work-'))

    def test_no_two_checkouts_share_a_file(self):
        other = self.home / 'src/proj_x'  # same slug as src/proj/x would have had
        (self.home / 'src/proj2').mkdir()
        names = set()
        for d in (self.repo, self.home / 'src/proj2'):
            subprocess.run(['git', 'init', '-q', str(d)], check=True, env=self.env)
            names.add(self.run_it('path', cwd=d).stdout.strip())
        self.assertEqual(len(names), 2)

    def test_hook_reinjects_after_compact_and_clear_only(self):
        Path(self.run_it('path').stdout.strip()).write_text('goal: ship it\n')
        for source in ('compact', 'clear'):
            out = self.hook(source, self.repo / 'sub')
            self.assertEqual(out.returncode, 0)
            self.assertIn('goal: ship it', out.stdout)
        for source in ('startup', 'resume'):
            self.assertEqual(self.hook(source, self.repo).stdout, '')
        self.assertEqual(self.hook('compact', self.home).stdout, '')  # no file for the home folder

    def test_pre_compact_shapes_the_summary(self):
        out = self.run_it('pre-compact', stdin=json.dumps({'cwd': str(self.repo)}))
        self.assertIn('handoff', out.stdout)
        self.assertNotIn('put back', out.stdout)  # no file yet
        Path(self.run_it('path').stdout.strip()).write_text('goal\n')
        self.assertIn('put back', self.run_it('pre-compact', stdin=json.dumps({'cwd': str(self.repo)})).stdout)

    def transcript(self, context, human_at, pad=True):
        t = self.home / 't.jsonl'
        lines = [{'type': 'user', 'timestamp': human_at, 'message': {'content': 'do the task'}},
                 {'type': 'user', 'timestamp': '2099-01-01T00:00:00Z',
                  'message': {'content': [{'type': 'tool_result', 'content': 'x'}]}},  # not typed by anyone
                 {'type': 'assistant', 'message': {'usage': {'input_tokens': 10, 'cache_read_input_tokens': context,
                                                             'cache_creation_input_tokens': 0}}},
                 {'type': 'assistant', 'isSidechain': True, 'message': {'usage': {'input_tokens': 999999}}},
                 {'type': 'user', 'isSidechain': True, 'timestamp': '2099-01-01T00:00:00Z',
                  'message': {'content': 'a subagent prompt'}},
                 None, [], 123, {'type': 'assistant', 'message': 'odd'}]
        # padded to the size the hook parses: a shorter transcript cannot hold a nudging context
        filler = json.dumps({'type': 'progress', 'data': 'x' * 210_000}) + '\n' if pad else ''
        t.write_text(filler + '\n'.join(json.dumps(x) for x in lines) + '\nnot json\n\xff')
        return str(t)

    def stop(self, transcript):
        return self.run_it('stop', stdin=json.dumps({'cwd': str(self.repo), 'transcript_path': transcript,
                                                     'session_id': 'session-id-1234'})).stdout

    def applied_stamp(self, value):
        applied = self.home / '.local/state/laptop-setup/applied/agents.json'
        applied.parent.mkdir(parents=True, exist_ok=True)
        applied.write_text(json.dumps({'last_success': value}))
        return applied

    def stale_settings_stop(self, context, stamp):
        applied = self.applied_stamp({'time': stamp} if stamp is not None else None)
        self.env['XDG_STATE_HOME'] = str(self.home / '.local/state')
        self.env['LAPTOP_SETUP_TEST_CLAUDE_START_TIME'] = '2025-01-01T00:00:00Z'
        out = self.stop(self.transcript(context, '2000-01-01T00:00:00Z'))
        return out, applied

    def test_stop_notifies_once_when_settings_were_applied_after_session_start(self):
        out, _ = self.stale_settings_stop(300000, '2025-01-02T03:04:05Z')
        self.assertIn('agent settings were applied after this session started (2025-01-02T03:04:05Z)', out)
        self.assertIn('restart it at an idle point with no background work running', out)
        self.assertIn('--continue', out)
        self.assertEqual(self.stop(self.transcript(300000, '2000-01-01T00:00:00Z')), '')

    def test_stop_does_not_repeat_the_notice_for_a_later_apply(self):
        out, _ = self.stale_settings_stop(300000, '2025-01-02T03:04:05Z')
        self.assertIn('agent settings were applied', out)
        out, _ = self.stale_settings_stop(300000, '2025-01-02T07:04:05Z')  # the next timed apply, same session
        self.assertEqual(out, '')

    def test_stop_notifies_again_after_a_restart_that_a_later_apply_made_stale(self):
        out, _ = self.stale_settings_stop(300000, '2025-01-02T03:04:05Z')
        self.assertIn('agent settings were applied', out)
        self.env['LAPTOP_SETUP_TEST_CLAUDE_START_TIME'] = '2025-01-02T05:00:00Z'  # restarted with --continue
        self.applied_stamp({'time': '2025-01-02T07:04:05Z'})
        self.assertIn('agent settings were applied', self.stop(self.transcript(300000, '2000-01-01T00:00:00Z')))

    def test_stop_omits_stale_settings_notice_when_stamp_is_not_newer_or_usable(self):
        cases = [
            ('2024-12-31T23:59:59Z',),
            (None,),
            ('malformed',),
        ]
        for (stamp,) in cases:
            with self.subTest(stamp=stamp):
                out, _ = self.stale_settings_stop(300000, stamp)
                self.assertEqual(out, '')
        applied = self.home / '.local/state/laptop-setup/applied/agents.json'
        applied.unlink()
        self.env.pop('XDG_STATE_HOME', None)
        self.env.pop('LAPTOP_SETUP_TEST_CLAUDE_START_TIME', None)
        out = self.stop(self.transcript(300000, '2000-01-01T00:00:00Z'))
        self.assertEqual(out, '')  # missing stamp

    def test_stop_does_not_parse_a_transcript_too_short_to_hold_a_nudging_context(self):
        handoff = Path(self.run_it('path').stdout.strip())
        handoff.write_text('goal\n')
        self.run_it('done')
        self.applied_stamp({'time': '2025-01-02T03:04:05Z'})
        self.env['XDG_STATE_HOME'] = str(self.home / '.local/state')
        self.env['LAPTOP_SETUP_TEST_CLAUDE_START_TIME'] = '2025-01-01T00:00:00Z'
        small = self.transcript(300000, '2000-01-01T00:00:00Z', pad=False)
        self.assertLess(os.path.getsize(small), 100_000)
        self.assertEqual(self.stop(small), '')
        self.assertFalse(handoff.with_suffix('.shown').exists())  # nothing was read, so nothing was recorded
        self.assertEqual(list((self.home / '.local/state/agent-handoff').glob('stale-settings-*.shown')), [])
        out = json.loads(self.stop(self.transcript(300000, '2000-01-01T00:00:00Z')))['systemMessage']  # the same, grown
        self.assertIn('/clear', out)
        self.assertIn('agent settings were applied', out)

    def test_stop_omits_stale_settings_notice_for_small_context(self):
        out, _ = self.stale_settings_stop(50000, '2025-01-02T03:04:05Z')
        self.assertEqual(out, '')

    def test_stop_keeps_stale_settings_and_task_done_notices_independent(self):
        handoff = Path(self.run_it('path').stdout.strip())
        handoff.write_text('goal\n')
        self.run_it('done')
        self.applied_stamp({'time': '2025-01-02T03:04:05Z'})
        self.env['XDG_STATE_HOME'] = str(self.home / '.local/state')
        self.env['LAPTOP_SETUP_TEST_CLAUDE_START_TIME'] = '2025-01-01T00:00:00Z'
        transcript = self.transcript(300000, '2000-01-01T00:00:00Z')
        out = json.loads(self.stop(transcript))['systemMessage']
        self.assertIn('agent settings were applied', out)
        self.assertIn('/clear starts the next task fresh', out)
        self.assertTrue(handoff.with_suffix('.shown').is_file())
        self.assertEqual(len(list((self.home / '.local/state/agent-handoff').glob('stale-settings-*.shown'))), 1)
        self.assertEqual(self.stop(transcript), '')

    def test_done_marks_the_task_and_stop_nudges_once(self):
        self.assertEqual(self.run_it('done').returncode, 1)  # no handoff yet
        Path(self.run_it('path').stdout.strip()).write_text('goal\n')
        self.assertEqual(self.stop(self.transcript(300000, '2000-01-01T00:00:00Z')), '')  # nothing done yet
        self.assertEqual(self.run_it('done').returncode, 0)
        marker = json.loads(Path(self.run_it('path').stdout.strip()).with_suffix('.done').read_text())
        self.assertEqual(marker['cwd'], str(self.repo.resolve()))
        self.assertEqual(self.stop(self.transcript(50000, '2000-01-01T00:00:00Z')), '')  # small context
        self.assertEqual(self.stop(self.transcript(300000, '2099-01-01T00:00:00Z')), '')  # a newer message
        self.assertEqual(self.stop(self.transcript(300000, '2000-01-01T00:00:00Z')), '')  # ...retires this one
        time.sleep(0.05)
        self.run_it('done')  # the next task finishes
        out = json.loads(self.stop(self.transcript(300000, '2000-01-01T00:00:00Z')))
        self.assertIn('/clear', out['systemMessage'])
        self.assertIn('300k', out['systemMessage'])
        self.assertEqual(self.stop(self.transcript(300000, '2000-01-01T00:00:00Z')), '')  # once

    def test_clear_after_a_finished_task_points_to_the_handoff_only(self):
        handoff = Path(self.run_it('path').stdout.strip())
        handoff.write_text('goal: old task\n')
        self.run_it('done')
        out = self.hook('clear', self.repo).stdout
        self.assertNotIn('old task', out)
        self.assertIn('finished', out)
        self.assertNotIn('old task', self.hook('compact', self.repo).stdout)  # a new task compacting: still stale
        pre = self.run_it('pre-compact', stdin=json.dumps({'cwd': str(self.repo)})).stdout
        self.assertNotIn('put back', pre)
        os.utime(handoff, (handoff.stat().st_mtime + 5,) * 2)  # handoff written again: a task in progress
        self.assertIn('old task', self.hook('clear', self.repo).stdout)

    def standing_session(self, text='Goal: x\nStanding: keep auditing open PRs\n', name_source='user'):
        session = '0f1e2d3c-1111-2222-3333-444455556666'
        registry = self.home / '.claude/sessions'
        registry.mkdir(parents=True, exist_ok=True)
        (registry / '1.json').write_text(json.dumps({'sessionId': session, 'name': 'Reviews', 'cwd': str(self.repo),
                                                     'nameSource': name_source}))
        self.env['CLAUDE_CODE_SESSION_ID'] = session
        path = Path(self.run_it('path').stdout.strip())
        path.write_text(text)
        return session, path

    def stop_standing(self, session, **fields):
        hook = {'cwd': str(self.repo), 'session_id': session, 'stop_hook_active': False, 'background_tasks': [],
                'session_crons': []}
        hook.update(fields)
        out = self.run_it('stop', stdin=json.dumps({k: v for k, v in hook.items() if v is not None}))
        self.assertEqual((out.returncode, out.stderr), (0, ''))
        return json.loads(out.stdout) if out.stdout.strip() else {}

    def test_stop_holds_standing_work_that_nothing_would_wake(self):
        session, path = self.standing_session()
        held = self.stop_standing(session)
        self.assertEqual(held['decision'], 'block')
        self.assertIn(str(path), held['reason'])
        # asked a moment ago: let it end rather than trap it
        self.assertEqual(self.stop_standing(session, stop_hook_active=True), {})
        # after another stretch of work it is asked again
        marker = path.with_suffix('.held')
        past = marker.stat().st_mtime - 601
        os.utime(marker, (past, past))
        self.assertEqual(self.stop_standing(session)['decision'], 'block')

    def test_stop_lets_standing_work_end_when_something_will_wake_it(self):
        session, _ = self.standing_session()
        self.assertEqual(self.stop_standing(session, background_tasks=[{'id': 'b1', 'status': 'running'}]), {})
        self.assertEqual(self.stop_standing(session, session_crons=[{'id': 'c1'}]), {})
        # a Claude Code that does not report them cannot be judged
        self.assertEqual(self.stop_standing(session, background_tasks=None), {})
        self.assertEqual(self.stop_standing(session, session_crons=None), {})

    def test_done_with_a_standing_swarm_role_and_no_wakeup(self):
        session, path = self.standing_session()
        self.env.update(AGENT_START_STANDING='1', AGENT_START_SESSION='claude-personal-proj-reviews',
                        AGENT_NAME='Reviews', AGENT_START_DIR=str(self.repo))
        self.assertEqual(self.run_it('done').returncode, 0)
        self.assertEqual(self.stop_standing(session, session_crons=[{'id': 'c1'}]), {})
        self.assertEqual(self.stop_standing(session, background_tasks=[{'status': 'running'}]), {})
        self.env['DELEGATE_DEPTH'] = '1'
        self.assertEqual(self.stop_standing(session), {})
        del self.env['DELEGATE_DEPTH']
        held = self.stop_standing(session)
        self.assertEqual(held.get('decision'), 'block')
        self.assertIn('Standing:', held['reason'])
        self.assertEqual(self.stop_standing(session, stop_hook_active=True), {})
        self.assertTrue(path.with_suffix('.done').exists())
        path.with_suffix('.held').unlink()
        path.write_text('Goal: finished\n')
        self.assertEqual(self.run_it('done').returncode, 0)
        self.assertEqual(self.stop_standing(session), {})

    def test_completed_job_will_not_wake_standing_work_after_a_handoff(self):
        session, _ = self.standing_session()
        held = self.stop_standing(session, background_tasks=[{'id': 'b1', 'status': 'completed'}])
        self.assertEqual(held.get('decision'), 'block')

    def test_stop_holds_only_unfinished_standing_work_of_a_named_session(self):
        session, path = self.standing_session('Goal: x\nNext: nothing is standing: here\n')
        self.assertEqual(self.stop_standing(session), {})
        session, path = self.standing_session('Standing:\n')  # emptied line
        self.assertEqual(self.stop_standing(session), {})
        session, path = self.standing_session()
        self.assertEqual(self.run_it('done').returncode, 0)
        self.assertEqual(self.stop_standing(session), {})
        # an unnamed session shares its checkout's handoff with others
        session, path = self.standing_session(name_source='auto')
        self.assertEqual(self.stop_standing(session), {})

    def test_a_done_marker_dated_far_ahead_is_not_a_finished_task(self):
        # the clock was stepped back after `done`: a session that took the task up again is not finished until it catches up
        session, path = self.standing_session()
        self.assertEqual(self.run_it('done').returncode, 0)
        done = path.with_suffix('.done')
        now = time.time()
        os.utime(path, (now, now))
        near = now + 10  # a small step back keeps the marker's word
        os.utime(done, (near, near))
        self.assertEqual(self.stop_standing(session), {})
        far = now + 3600
        os.utime(done, (far, far))
        self.assertEqual(self.stop_standing(session)['decision'], 'block')

    def reply_transcript(self, text, trailing_tool=False):
        path = self.home / 'reply.jsonl'
        rows = [{'type': 'user', 'message': {'content': 'go'}, 'timestamp': '2026-12-15T18:00:00Z'},
                {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': text}]}}]
        if trailing_tool:
            rows.append({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Bash'}]}})
        path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
        return str(path)

    def stop_waiting(self, session, text, **fields):
        return self.stop_standing(session, transcript_path=self.reply_transcript(text), **fields)

    def test_stop_holds_a_promise_to_continue_that_nothing_would_wake(self):
        # Gym Swim, 2026-12-15: "I will push once green" with no tracked job left; idle for 30 minutes.
        session, _ = self.standing_session('Goal: x\n')
        held = self.stop_waiting(session, 'Gate rerun started. I will push once the gate is green.')
        self.assertEqual(held['decision'], 'block')
        self.assertIn('Nothing will wake you', held['reason'])
        self.assertIn('agent-wait', held['reason'])
        # sent back once: the next stop within the window ends the turn rather than trapping the session
        self.assertEqual(self.stop_waiting(session, 'Still waiting on CI.'), {})

    def test_stop_asks_again_after_the_window(self):
        session, _ = self.standing_session('Goal: x\n')
        self.stop_waiting(session, 'Waiting for CI to finish.')
        marker = next((self.home / '.local/state/agent-handoff').glob('wait-held-*'))
        past = marker.stat().st_mtime - 901
        os.utime(marker, (past, past))
        self.assertEqual(self.stop_waiting(session, 'Waiting for CI to finish.')['decision'], 'block')

    def test_a_hold_marker_dated_in_the_future_is_stale_not_a_reason_to_stay_quiet(self):
        # the clock was set back: a marker an hour ahead is not "asked a moment ago"
        session, path = self.standing_session()
        self.assertEqual(self.stop_standing(session)['decision'], 'block')
        marker = path.with_suffix('.held')
        future = time.time() + 3600
        os.utime(marker, (future, future))
        self.assertEqual(self.stop_standing(session)['decision'], 'block')
        session, _ = self.standing_session('Goal: x\n')
        self.stop_waiting(session, 'Waiting for CI to finish.')
        marker = next((self.home / '.local/state/agent-handoff').glob('wait-held-*'))
        os.utime(marker, (future, future))
        self.assertEqual(self.stop_waiting(session, 'Waiting for CI to finish.')['decision'], 'block')

    def test_a_standing_hold_marker_a_few_seconds_ahead_is_live_and_one_an_hour_ahead_is_not(self):
        # a clock stepped back a little must not make standing_hold ask again at every turn
        session, path = self.standing_session()
        self.assertEqual(self.stop_standing(session)['decision'], 'block')
        marker = path.with_suffix('.held')
        near, far = time.time() + 10, time.time() + 3600
        os.utime(marker, (near, near))
        self.assertEqual(self.stop_standing(session), {})
        os.utime(marker, (far, far))
        self.assertEqual(self.stop_standing(session)['decision'], 'block')

    def test_a_wait_hold_marker_a_few_seconds_ahead_is_live_and_one_an_hour_ahead_is_not(self):
        session, _ = self.standing_session('Goal: x\n')
        self.assertEqual(self.stop_waiting(session, 'Waiting for CI to finish.')['decision'], 'block')
        marker = next((self.home / '.local/state/agent-handoff').glob('wait-held-*'))
        near, far = time.time() + 10, time.time() + 3600
        os.utime(marker, (near, near))
        self.assertEqual(self.stop_waiting(session, 'Waiting for CI to finish.'), {})
        os.utime(marker, (far, far))
        self.assertEqual(self.stop_waiting(session, 'Waiting for CI to finish.')['decision'], 'block')

    def test_stop_lets_a_session_end_that_is_not_promising_anything(self):
        session, _ = self.standing_session('Goal: x\n')
        for text in ('Done. PR 12 merged and applied.', 'The gate passed.', 'Which option do you want? I will wait for you.',
                     'It is blocked on your root password; nothing else to do.', ''):
            self.assertEqual(self.stop_waiting(session, text), {}, text)

    def test_stop_does_not_hold_when_a_bounded_job_or_cron_will_wake_it(self):
        session, _ = self.standing_session('Goal: x\n')
        text = 'I will push once the gate is green.'
        self.assertEqual(self.stop_waiting(session, text, background_tasks=[
            {'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]), {})
        self.assertEqual(self.stop_waiting(session, text, session_crons=[{'id': 'c1'}]), {})
        self.assertEqual(self.stop_waiting(session, text, background_tasks=[
            {'id': 'b2', 'type': 'shell', 'status': 'running',
             'command': 'end=$((SECONDS+600)); until [ -f d ] || [ $SECONDS -ge $end ]; do sleep 5; done'}]), {})
        self.assertEqual(self.stop_waiting(session, text, background_tasks=[
            {'id': 'b3', 'type': 'shell', 'status': 'running', 'command': 'agent-wait file l X --pid 5'}]), {})
        self.assertEqual(self.stop_waiting(session, text, background_tasks=None), {})  # a Claude Code that does not say

    def test_stop_holds_when_the_only_watcher_has_no_deadline(self):
        session, _ = self.standing_session('Goal: x\n')
        waiter = {'id': 'b1', 'type': 'shell', 'status': 'running',
                  'command': 'until grep -q GATE_EXIT gate.log; do sleep 5; done; gmake gate > gate2.log'}
        held = self.stop_waiting(session, 'Waiting on the rerun.', background_tasks=[waiter])
        self.assertEqual(held['decision'], 'block')
        self.assertIn('no deadline', held['reason'])

    def test_stop_ignores_a_stuck_watcher_next_to_a_real_job(self):
        session, _ = self.standing_session('Goal: x\n')
        waiter = {'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'until [ -f x ]; do sleep 5; done'}
        job = {'id': 'b2', 'type': 'shell', 'status': 'running', 'command': 'make gate'}
        self.assertEqual(self.stop_waiting(session, 'Waiting on the gate.', background_tasks=[waiter, job]), {})
        done = dict(waiter, status='completed')
        self.assertEqual(self.stop_waiting(session, 'Waiting on the gate.', background_tasks=[done, job]), {})

    def test_stop_does_not_count_a_finished_task_as_something_that_will_wake_it(self):
        session, _ = self.standing_session('Goal: x\n')
        done = {'id': 'b1', 'type': 'shell', 'status': 'completed', 'command': 'make gate'}
        held = self.stop_waiting(session, 'I will push once the gate is green.', background_tasks=[done])
        self.assertEqual(held['decision'], 'block')

    def test_stop_idle_hold_needs_a_named_session_and_a_final_text_reply(self):
        session, _ = self.standing_session('Goal: x\n', name_source='auto')  # headless and unnamed runs end normally
        self.assertEqual(self.stop_waiting(session, 'I will push once the gate is green.'), {})
        session, _ = self.standing_session('Goal: x\n')
        out = self.stop_standing(session, transcript_path=self.reply_transcript('I will push once green.', trailing_tool=True))
        self.assertEqual(out, {})  # the last entry is a tool call, not a reply
        self.assertEqual(self.stop_standing(session, transcript_path=str(self.home / 'missing.jsonl')), {})
        self.assertEqual(self.stop_standing(session), {})  # no transcript path in the payload

    def test_stop_sends_back_a_hold_for_the_owner_that_names_no_trigger(self):
        # prompt audit 2026-12-25, cluster 4: "held for your OK" on work the standing rules already decide
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        for text in ('Fix committed on the branch; push held for your OK.', 'Should I push it and open a PR?',
                     "Release notes drafted. Waiting on your call for the tag.", "This needs Daniel's confirmation.",
                     'Gate is green. Want me to merge it?'):
            session, path = self.standing_session()
            held = self.stop_waiting(session, text, background_tasks=busy)
            self.assertEqual(held.get('decision'), 'block', text)
            self.assertIn('named owner-only trigger', held['reason'])
            path.with_suffix('.owner-held').unlink()

    def test_stop_lets_a_hold_end_that_names_an_owner_only_trigger(self):
        session, path = self.standing_session()
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        for text in ('The vault step is held for your OK: it needs a YubiKey touch.',
                     'Waiting on your approval: make apply CHUNK=sys_usbguard needs the root password.',
                     'Merge of #63 stays with the owner; held for your OK.',
                     "Should I post the review comments on others' PRs?", 'Want me to push to the open PR?',
                     'Done. PR 12 merged and applied.', 'Which option do you want?'):
            self.assertEqual(self.stop_waiting(session, text, background_tasks=busy), {}, text)
        self.assertFalse(path.with_suffix('.owner-held').exists())

    def test_stop_owner_hold_needs_standing_work_a_named_session_and_one_try(self):
        text = 'Fix committed; push held for your OK.'
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        session, _ = self.standing_session('Goal: x\n')  # no Standing line
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy), {})
        session, _ = self.standing_session(name_source='auto')  # unnamed sessions share a handoff
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy), {})
        session, path = self.standing_session()
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy, stop_hook_active=True), {})
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy)['decision'], 'block')
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy), {})  # asked a moment ago: never trap it
        self.assertEqual(self.run_it('done').returncode, 0)
        os.utime(path.with_suffix('.owner-held'), (0, 0))
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy), {})  # a finished handoff

    def test_an_expired_owner_hold_marker_is_replaced_not_written_through(self):
        text = 'Fix committed; push held for your OK.'
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        session, path = self.standing_session()
        marker = path.with_suffix('.owner-held')
        target = self.home / 'elsewhere.txt'
        target.write_text('keep\n')
        os.utime(target, (0, 0))
        marker.symlink_to(target)  # a stale marker that is a link: the ask must not truncate what it names
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy)['decision'], 'block')
        self.assertEqual(target.read_text(), 'keep\n')
        self.assertFalse(marker.is_symlink())
        marker.chmod(0o400)  # read-only and expired: replaced all the same
        os.utime(marker, (0, 0))
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy)['decision'], 'block')
        self.assertGreater(marker.stat().st_mtime, time.time() - 60)

    def test_the_owner_hold_marker_dated_a_little_ahead_is_live_and_one_far_ahead_is_stale(self):
        # the same clock-skew rule as the other markers: a step back of seconds is "asked a moment ago", an hour is not
        text = 'Fix committed; push held for your OK.'
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        session, path = self.standing_session()
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy)['decision'], 'block')
        marker = path.with_suffix('.owner-held')
        ahead = time.time() + 10
        os.utime(marker, (ahead, ahead))
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy), {})
        ahead = time.time() + 3600
        os.utime(marker, (ahead, ahead))
        self.assertEqual(self.stop_waiting(session, text, background_tasks=busy)['decision'], 'block')

    def test_stop_owner_hold_leaves_the_other_checks_their_turn(self):
        text = 'Fix committed; push held for your OK.'
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        session, path = self.standing_session()
        self.assertIn('named owner-only trigger', self.stop_waiting(session, text, background_tasks=busy)['reason'])
        # the job ended: the standing-work check still asks, on its own marker
        self.assertIn('nothing would wake you', self.stop_waiting(session, 'Gate passed.')['reason'])
        # both at once go back together, since the re-stop carries stop_hook_active
        session, path = self.standing_session()
        for marker in path.parent.glob('*held*'):
            marker.unlink()
        reason = self.stop_waiting(session, text)['reason']
        self.assertIn('named owner-only trigger', reason)
        self.assertIn('nothing would wake you', reason)

    def test_stop_owner_hold_with_a_watcher_that_never_ends_gives_both_reasons(self):
        session, _ = self.standing_session()
        waiter = {'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'until [ -f x ]; do sleep 5; done'}
        reason = self.stop_waiting(session, 'Gate running; push held for your OK.', background_tasks=[waiter])['reason']
        self.assertIn('named owner-only trigger', reason)
        self.assertIn('no deadline', reason)

    def test_stop_owner_hold_reads_triggers_and_holds_only_in_the_tail(self):
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        session, path = self.standing_session()
        far = 'x' * 800
        held = self.stop_waiting(session, f'Found the root cause in the parser. {far} Fix committed; held for your OK.',
                                 background_tasks=busy)
        self.assertEqual(held.get('decision'), 'block')  # "root cause" is no root password
        path.with_suffix('.owner-held').unlink()
        self.assertEqual(self.stop_waiting(session, f'It needs a YubiKey touch. {far} Held for your OK.',
                                           background_tasks=busy).get('decision'), 'block')  # trigger too far back
        path.with_suffix('.owner-held').unlink()
        self.assertEqual(self.stop_waiting(session, f'Push held for your OK. {far} Gate passed.', background_tasks=busy), {})
        for text in ('Let me know if you want me to tag it.', 'Tag v2 pending your OK.', 'Say the word and I tag it.'):
            self.assertEqual(self.stop_waiting(session, text, background_tasks=busy).get('decision'), 'block', text)
            path.with_suffix('.owner-held').unlink()
        for text in ('Held for your OK: it would force-push main.', 'Want me to delete the old branch?',
                     'Held for your OK: the token needs rotating.'):
            self.assertEqual(self.stop_waiting(session, text, background_tasks=busy), {}, text)
        for text in ('Context is at 90k tokens; held for your OK.', 'Deleted the stale test; held for your OK.'):
            self.assertEqual(self.stop_waiting(session, text, background_tasks=busy).get('decision'), 'block', text)
            path.with_suffix('.owner-held').unlink()

    def test_stop_a_standing_send_back_leaves_the_idle_check_its_own_turn(self):
        # as on main: a standing send-back does not use up the idle check's window
        session, path = self.standing_session()
        reason = self.stop_waiting(session, 'I will push once the gate is green.')['reason']
        self.assertIn('nothing would wake you', reason)
        self.assertNotIn('Nothing will wake you', reason)
        path.write_text('Goal: x\n')  # the Standing line removed
        self.assertIn('Nothing will wake you', self.stop_waiting(session, 'I will push once the gate is green.')['reason'])

    def test_stop_owner_hold_marker_errors_leave_the_other_checks_running(self):
        session, path = self.standing_session()
        marker = path.with_suffix('.owner-held')
        marker.symlink_to(marker)  # stat raises ELOOP
        reason = self.stop_waiting(session, 'Push held for your OK.')['reason']
        self.assertIn('nothing would wake you', reason)
        self.assertNotIn('named owner-only trigger', reason)

    def test_stop_owner_hold_fixtures(self):
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        session, path = self.standing_session()
        for text, blocks in (('No sudo was needed. Push held for your OK.', True),
                             ('Blocked until you give me the go-ahead.', True),
                             ('Should I merge the VPN fix?', True),
                             ('> Held for your OK (from your earlier note)\nTagged v3 and released it.', False),
                             ('Held for your OK: it needs you on the VPN.', False),
                             ('Held for your OK: the install needs sudo.', False),
                             ('Held for your OK: it is a product choice.', True),
                             ('Held for your OK: it is costly to reverse.', True),
                             ('Held for your approval: the function signature change in parser.py.', True),
                             ('Held for your OK: it widens the sandbox.', False),
                             ('Held for your approval: it gives agents write access.', False),
                             ('Held for your OK: permanently delete the old backups.', False),
                             ('Held for your OK: wipe the old volume.', False),
                             ('Held for your OK: the release tag must be signed.', False),
                             ('Held for your OK: publish the blog post.', False),
                             ('Should I publish the release?', True),
                             ('Held for your OK. Commits signed off, gate green.', True),
                             ('Should I drop the unused file argument?', True)):
            out = self.stop_waiting(session, text, background_tasks=busy)
            self.assertEqual(out.get('decision') == 'block', blocks, text)
            path.with_suffix('.owner-held').unlink(missing_ok=True)
        # with the window over, stop_hook_active alone keeps it from asking twice in one turn
        self.assertEqual(self.stop_waiting(session, 'Push held for your OK.', background_tasks=busy)['decision'], 'block')
        os.utime(path.with_suffix('.owner-held'), (0, 0))
        self.assertEqual(self.stop_waiting(session, 'Push held for your OK.', background_tasks=busy, stop_hook_active=True), {})

    def test_stop_reads_only_the_end_of_a_long_transcript(self):
        Path(self.run_it('path').stdout.strip()).write_text('goal\n')
        t = self.home / 'long.jsonl'
        old = json.dumps({'type': 'user', 'timestamp': '2000-01-01T00:00:00Z', 'message': {'content': 'start'}})
        filler = json.dumps({'type': 'progress', 'timestamp': '2000-01-02T00:00:00Z', 'data': 'x' * 1000})
        last = json.dumps({'type': 'assistant', 'message': {'usage': {'cache_read_input_tokens': 250000}}})
        t.write_text('\n'.join([old] + [filler] * 5000 + [last]) + '\n')  # about 5 MB
        self.run_it('done')
        out = self.stop(str(t))
        self.assertIn('250k', json.loads(out)['systemMessage'])

    def restart_setup(self):
        executor = self.home / '.local/bin/agentd-restart'
        executor.parent.mkdir(parents=True, exist_ok=True)
        executor.touch(mode=0o755)
        self.env.update(AGENT_START_SESSION='claude-personal-proj-reviews', AGENT_HARNESS='claude',
                        AGENT_NAME='Reviews', AGENT_START_DIR=str(self.repo))
        self.env['LAPTOP_SETUP_TEST_CLAUDE_PID'] = '4242'

    def restart_stop(self, session, context, **fields):
        self.restart_setup()
        self.env['LAPTOP_SETUP_TEST_CLAUDE_START_TIME'] = fields.pop('started', '2099-01-01T00:00:00Z')
        return self.stop_standing(session, transcript_path=self.transcript(context, '2000-01-01T00:00:00Z'), **fields)

    def markers(self):
        return sorted((self.home / '.local/state/agent-handoff/restart-ready').glob('*.json'))

    def shown(self, session, source='compact'):
        """The HANDOFF_ACK line the session-start hook asks for, or None."""
        found = re.search(r'HANDOFF_ACK:[0-9a-f]{8}:[0-9a-f]{8}', self.start(source, session))
        return found and found.group(0)

    def test_a_shown_handoff_is_confirmed_or_asked_for_once_more(self):
        session, path = self.standing_session(text='Goal: x\n')
        token = self.shown(session)
        held = self.stop_standing(session)
        self.assertEqual(held['decision'], 'block')
        self.assertIn(token, held['reason'])
        self.assertIn(str(path), held['reason'])
        self.assertEqual(self.stop_standing(session, last_assistant_message=f'{token}\nOn it.'), {})
        ack = next((self.home / '.local/state/agent-handoff').glob('ack-*.json'))
        self.assertEqual(json.loads(ack.read_text())['state'], 'ok-reminded')  # the reminder showed it the line
        self.assertEqual(self.stop_standing(session), {})  # settled: never asked again
        self.assertNotEqual(self.shown(session, 'clear'), token)  # each showing has its own

    def test_a_handoff_never_confirmed_is_reported_once(self):
        session, _ = self.standing_session(text='Goal: x\n')
        self.shown(session)
        self.stop_standing(session)
        self.assertIn('never confirmed', self.stop_standing(session, stop_hook_active=True)['systemMessage'])
        self.assertEqual(self.stop_standing(session), {})

    def test_only_the_sessions_own_reply_confirms_the_handoff(self):
        session, _ = self.standing_session(text='Goal: x\n')
        token = self.shown(session)
        t = self.home / 'ack.jsonl'
        told = {'type': 'user', 'message': {'content': [{'type': 'text', 'text': token}]}}
        reply = {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': f'Read. {token}'}]}}
        t.write_text(json.dumps(told) + '\n')
        self.assertEqual(self.stop_standing(session, transcript_path=str(t))['decision'], 'block')
        t.write_text(''.join(json.dumps(x) + '\n' for x in (told, reply, told)))
        self.assertEqual(self.stop_standing(session, transcript_path=str(t)), {})

    def test_a_missed_line_does_not_end_standing_work(self):
        session, _ = self.standing_session()
        self.shown(session)
        self.stop_standing(session)
        held = self.stop_standing(session, stop_hook_active=True)
        self.assertEqual(held['decision'], 'block')
        self.assertIn('standing work', held['reason'])
        self.assertIn('never confirmed', held['systemMessage'])

    def test_a_headless_or_resumed_session_is_not_held_for_an_old_line(self):
        session, _ = self.standing_session(text='Goal: x\n')
        self.shown(session)
        self.env['CLAUDE_CODE_ENTRYPOINT'] = 'sdk-cli'
        self.assertEqual(self.stop_standing(session), {})
        del self.env['CLAUDE_CODE_ENTRYPOINT']
        self.start('resume', session)
        self.assertEqual(self.stop_standing(session), {})

    def test_a_resume_that_cannot_remove_the_ack_state_empties_it(self):
        session, _ = self.standing_session(text='Goal: x\n')
        self.shown(session)
        ack = next((self.home / '.local/state/agent-handoff').glob('ack-*.json'))
        ack.parent.chmod(0o500)
        try:
            self.start('resume', session)
            self.assertEqual(ack.read_text(), '{}')
        finally:
            ack.parent.chmod(0o700)

    def test_an_ack_state_that_cannot_be_kept_holds_nothing(self):
        session, _ = self.standing_session()
        self.shown(session)
        ack = next((self.home / '.local/state/agent-handoff').glob('ack-*.json'))
        ack.chmod(0o400)
        held = self.stop_standing(session)
        self.assertIn('standing work', held['reason'])  # the rest of the hook still runs
        self.assertNotIn('HANDOFF_ACK', held['reason'])

    def test_a_restart_replacement_is_shown_the_handoff_at_startup(self):
        session, path = self.standing_session(text='Goal: restarted\n')
        self.assertNotIn('Goal: restarted', self.start('startup', session))  # started by a person: a pointer only
        self.env['AGENT_START_RESTART'] = str(path)  # what agent-start restart exports
        out = self.start('startup', session)
        self.assertIn('Goal: restarted', out)
        self.assertIn('HANDOFF_ACK:', out)
        self.env['AGENT_START_RESTART'] = str(path.with_name('named-other-0123456789.md'))
        self.assertNotIn('Goal: restarted', self.start('startup', session))

    def test_an_unnamed_or_headless_session_is_asked_for_nothing(self):
        Path(self.run_it('path').stdout.strip()).write_text('goal\n')
        self.assertNotIn('HANDOFF_ACK', self.hook('compact', self.repo).stdout)
        session, _ = self.standing_session(text='Goal: x\n')
        self.env['CLAUDE_CODE_ENTRYPOINT'] = 'sdk-cli'
        self.assertIsNone(self.shown(session))

    def fake_notes(self, configured=True):
        """A stand-in agent-notes that logs each call; returns a reader that waits for n of them."""
        log, tool = self.home / 'notes.log', self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True, exist_ok=True)
        log.unlink(missing_ok=True)
        tool.write_text('#!/usr/bin/env python3\nimport json, sys\n'
                        'if sys.argv[1] == "status":\n'
                        f'    print(json.dumps({{"configured": {configured}, "machine": "m1"}}))\n'
                        '    call = ["status"]\n'
                        'else:\n'
                        '    call = [sys.argv[5], sys.argv[7], json.load(sys.stdin)]\n'
                        f'open({str(log)!r}, "a").write(json.dumps(call) + "\\n")\n')
        tool.chmod(0o755)

        def calls(n=0):
            deadline = time.monotonic() + 60
            while True:
                got = [json.loads(x) for x in log.read_text().split('\n')[:-1]] if log.exists() else []
                if len(got) >= n or time.monotonic() > deadline:
                    return got
                time.sleep(0.05)
        return calls

    def test_the_restart_marker_and_the_confirmation_are_mirrored_to_the_notes_store(self):
        notes = self.fake_notes()
        self.env['CLAUDE_CODE_USE_VERTEX'] = '0'  # what the personal launchers set
        session, marker = self.issued_marker()
        body = json.loads(marker.read_text())
        item, event, payload = notes(2)[1]
        self.assertEqual((event, payload['rev'], payload['cut']), ('item', body['rev'], False))
        self.assertEqual(item, 'm1:' + Path(body['handoff']).stem)  # name and folder: two checkouts stay apart
        self.assertIn('Done: y', payload['text'])
        token = self.shown(session)
        self.stop_standing(session, last_assistant_message=token)
        self.assertEqual(notes(4)[3], [item + ':ack', 'update', {'ack': body['rev'], 'session': session}])

    def test_a_confirmation_asked_for_without_a_revision_is_not_mirrored(self):
        notes = self.fake_notes()
        session, _ = self.standing_session(text='Goal: x\n')
        token = self.shown(session)
        for state in self.home.rglob('ack-*.json'):
            body = json.loads(state.read_text())
            del body['rev']
            state.write_text(json.dumps(body))
        self.stop_standing(session, last_assistant_message=token)
        time.sleep(1)
        self.assertEqual(notes(), [])

    def test_nothing_is_mirrored_to_a_store_not_set_up(self):
        notes = self.fake_notes(configured=False)
        self.issued_marker()
        self.assertEqual(notes(1), [['status']])
        time.sleep(1)
        self.assertEqual(notes(), [['status']])

    def test_unwritable_work_marker_refuses_updates(self):
        session, path = self.standing_session()
        self.env['AGENT_DATA_GROUP'] = 'work'
        path.parent.chmod(0o500)
        try:
            for command in ('path', 'done'):
                out = self.run_it(command)
                self.assertNotEqual(out.returncode, 0)
                self.assertEqual(out.stdout, '')
            self.assertIn('do not update', self.start('compact', session))
            self.assertIn('do not update', self.restart_stop(session, 150000)['systemMessage'])
            self.assertFalse(self.markers())
        finally:
            path.parent.chmod(0o700)

    def test_a_work_sessions_handoff_is_never_mirrored(self):
        notes = self.fake_notes()
        self.env['CLAUDE_CODE_USE_VERTEX'] = '1'
        session, path = self.standing_session(text='Goal: x\n')
        token = self.shown(session)
        self.stop_standing(session, last_assistant_message=token)
        self.assertTrue(path.with_suffix('.work').exists())
        del self.env['CLAUDE_CODE_USE_VERTEX']  # a personal session of the same name and folder shares the file
        token = self.shown(session)
        self.stop_standing(session, last_assistant_message=token)
        time.sleep(1)
        self.assertEqual(notes(), [])

    def test_codex_work_getty_marks_the_default_home(self):
        import shlex
        from jinja2 import Environment
        template = (ROOT / 'roles/claude/templates/agent-getty.j2').read_text()
        renderer = Environment()
        renderer.filters['quote'] = shlex.quote
        launcher = renderer.from_string(template).render(ansible_facts={}, codex_work_config_dir=str(self.home / '.codex'),
                                                         claude_agentd_compact_window=1)
        codex = self.home / 'codex'
        codex.write_text(f'#!/bin/sh\nexec python3 -I "{SCRIPT}" path\n')
        codex.chmod(0o755)
        command = launcher[:launcher.index('\n}', launcher.index('command_for()')) + 2]
        path = subprocess.check_output(['bash', '-c', command + '\ncommand_for codex-work\n"${CMD[@]}"'],
                                       cwd=self.repo, env=dict(self.env, PATH=f"{self.home}:{self.env['PATH']}"), text=True)
        self.assertTrue(Path(path.strip()).with_suffix('.work').exists())

    def test_codex_work_launcher_marks_default_and_custom_homes(self):
        launcher = (ROOT / 'roles/dotfiles/templates/zshrc.j2').read_text().split('owork() (', 1)[1].split('\n)', 1)[0]
        session, path = self.standing_session()
        marker = path.with_suffix('.work')
        self.env['CODEX_HOME'] = str(self.home / '.codex-personal')
        self.start('resume', session)
        self.assertFalse(marker.exists())
        for folder in ('.codex', '.custom'):
            self.env['CODEX_HOME'] = str(self.home / folder)
            self.env['AGENT_ACCOUNT'] = 'work'
            self.start('resume', session)
            self.assertTrue(marker.exists())
            marker.unlink()
        self.assertIn('export AGENT_ACCOUNT=work', launcher)

    def test_a_work_session_of_any_harness_marks_its_handoff(self):
        for var, value in (('AGENT_DATA_GROUP', 'work'), ('AGENT_DATA_CONTENT', 'internal'),
                           ('CODEX_HOME', '/x/codex-work')):
            session, path = self.standing_session(text='Goal: x\n')
            self.assertFalse(path.with_suffix('.work').exists(), var)
            self.env[var] = value
            self.start('resume', session)
            self.assertTrue(path.with_suffix('.work').exists(), var)
            del self.env[var]
            path.with_suffix('.work').unlink()

    def test_a_resumed_work_session_marks_its_handoff(self):
        session, path = self.standing_session(text='Goal: x\n')
        self.env['CLAUDE_CODE_USE_VERTEX'] = 'true'
        self.start('resume', session)
        self.assertTrue(path.with_suffix('.work').exists())

    def test_the_mirror_sends_only_the_saved_revision_of_an_unmarked_handoff(self):
        notes = self.fake_notes()
        path = self.home / 'named-x.md'
        path.write_text('work text\n')
        rev = hashlib.sha256(path.read_bytes()).hexdigest()
        self.run_it('mirror', 'item', str(path), '0' * 64)  # changed since the save
        path.with_suffix('.work').touch()  # marked after the copy was started
        self.run_it('mirror', 'item', str(path), rev)
        self.assertEqual(notes(2), [['status'], ['status']])
        path.with_suffix('.work').unlink()
        self.run_it('mirror', 'item', str(path), rev)
        self.assertEqual(notes(4)[3][:2], ['m1:named-x', 'item'])

    def test_restart_without_launcher_keeps_standing_hold(self):
        self.restart_setup()
        del self.env['AGENT_START_SESSION']
        self.check_manual_restart()

    def test_restart_without_executor_keeps_standing_hold(self):
        self.restart_setup()
        (self.home / '.local/bin/agentd-restart').unlink()
        self.check_manual_restart()

    def check_manual_restart(self):
        session, path = self.standing_session()
        tp = self.transcript(150_000, '2000-01-01T00:00:00Z')
        held = self.stop_standing(session, transcript_path=tp)
        self.assertIn('standing work', held['reason'])
        self.assertNotIn('end your turn', held['reason'])
        self.assertIn('No automatic restart', held['systemMessage'])
        path.touch()
        self.stop_standing(session, transcript_path=tp)
        self.assertFalse(self.markers())

    def test_restart_asks_for_the_handoff_at_70_percent_of_the_window(self):
        session, path = self.standing_session(text='Goal: x\n')
        self.assertEqual(self.restart_stop(session, 130_000), {})  # below 140k of the 200k default window
        asked = self.restart_stop(session, 141_000)
        self.assertEqual(asked['decision'], 'block')
        self.assertIn(str(path), asked['reason'])
        self.assertEqual(self.markers(), [])  # asked, not saved yet
        self.assertEqual(self.restart_stop(session, 141_000), {})  # a moment ago: never trap a session

    def test_restart_threshold_follows_the_configured_window(self):
        session, _ = self.standing_session(text='Goal: x\n')
        self.env['CLAUDE_CODE_AUTO_COMPACT_WINDOW'] = '100000'
        self.assertEqual(self.restart_stop(session, 71_000)['decision'], 'block')

    def test_restart_writes_the_marker_once_the_handoff_is_saved_and_nothing_runs(self):
        session, path = self.standing_session(text='Goal: x\n')
        self.restart_stop(session, 150_000)
        busy = [{'id': 'b1', 'type': 'shell', 'status': 'running', 'command': 'make gate'}]
        self.assertEqual(self.restart_stop(session, 150_000, background_tasks=busy), {})
        path.write_text('Goal: x\nDone: y\nStanding: keep going\n')
        later = path.stat().st_mtime + 5
        os.utime(path, (later, later))
        self.assertEqual(self.restart_stop(session, 150_000, background_tasks=busy), {})  # work running: wait
        self.assertEqual(self.markers(), [])
        busy[0]['status'] = 'completed'
        done = self.restart_stop(session, 150_000, background_tasks=busy)
        self.assertNotIn('decision', done)
        self.assertIn('fresh session', done['systemMessage'])
        (marker,) = self.markers()
        body = json.loads(marker.read_text())
        self.assertEqual((body['v'], body['session_id'], body['session_name'], body['pid'], body['reason']),
                         (1, session, 'Reviews', 4242, 'context'))
        self.assertEqual((body['handoff'], body['tokens']), (str(path), 150_010))
        self.assertEqual(body['rev'], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(self.restart_stop(session, 150_000), {})  # once, and the standing hold waits for the executor
        past = marker.stat().st_mtime - 901
        os.utime(marker, (past, past))
        self.assertEqual(self.restart_stop(session, 150_000)['decision'], 'block')  # no executor came: back to work
        self.assertEqual(self.markers(), [])  # and the marker went with it: the saved handoff is stale now

    def test_restart_gives_up_after_three_asks_and_never_marks_an_unsaved_handoff(self):
        session, _ = self.standing_session(text='Goal: x\n')
        state = self.home / '.local/state/agent-handoff'
        for _ in range(3):
            self.assertEqual(self.restart_stop(session, 150_000)['decision'], 'block')
            (ask,) = state.glob('restart-*.json')
            data = json.loads(ask.read_text())
            data['asked_at'] -= 601
            ask.write_text(json.dumps(data))
        self.assertEqual(self.restart_stop(session, 150_000), {})
        self.assertEqual(self.markers(), [])

    def test_restart_by_age_needs_a_big_context(self):
        session, _ = self.standing_session(text='Goal: x\n')
        old = '2000-01-01T00:00:00Z'
        self.assertEqual(self.restart_stop(session, 40_000, started=old), {})  # a fresh start would not save much
        self.assertEqual(self.restart_stop(session, 80_000, started='2099-01-01T00:00:00Z'), {})  # young
        asked = self.restart_stop(session, 80_000, started=old)
        self.assertEqual(asked['decision'], 'block')
        self.assertIn('(age)', asked['reason'])

    def test_restart_needs_a_named_session_and_a_stop_payload_that_reports_background_work(self):
        session, path = self.standing_session(text='Goal: x\n', name_source='auto')
        self.assertEqual(self.restart_stop(session, 150_000), {})  # unnamed: no title to restart under
        session, path = self.standing_session(text='Goal: x\n')
        self.restart_stop(session, 150_000)
        later = path.stat().st_mtime + 5
        path.write_text('Goal: x\nDone: y\n')
        os.utime(path, (later, later))
        self.restart_stop(session, 150_000, background_tasks=None)  # this Claude Code does not say
        self.assertEqual(self.markers(), [])

    def test_restart_a_standing_hold_before_any_marker_keeps_the_ask_cooldown(self):
        session, path = self.standing_session(text='Goal: x\nStanding: keep going\n')
        self.assertEqual(self.restart_stop(session, 150_000)['decision'], 'block')  # the ask
        (state,) = (self.home / '.local/state/agent-handoff').glob('restart-*.json')
        self.restart_stop(session, 150_000)  # the standing hold sends it back to work: no marker to cancel
        self.assertEqual(json.loads(state.read_text())['asks'], 1)

    def issued_marker(self):
        session, path = self.standing_session(text='Goal: x\n')
        self.restart_stop(session, 150_000)
        later = path.stat().st_mtime + 5
        path.write_text('Goal: x\nDone: y\nStanding: keep going\n')
        os.utime(path, (later, later))
        self.restart_stop(session, 150_000)
        (marker,) = self.markers()
        body = json.loads(marker.read_text())
        self.assertEqual(body['transcript_mtime_ns'], os.stat(body['transcript']).st_mtime_ns)
        return session, marker

    def test_same_id_in_two_accounts_has_independent_restart_and_ack(self):
        session, marker = self.issued_marker()
        token = self.shown(session)
        other = self.home / '.claude-per2'
        self.env['CLAUDE_CONFIG_DIR'] = str(other)
        (other / 'sessions').mkdir(parents=True)
        (other / 'sessions/2.json').write_text(json.dumps(
            {'sessionId': session, 'name': 'Other', 'nameSource': 'user', 'cwd': str(self.repo)}))
        self.path_of(session).write_text('Standing: check other work\n')
        held = self.stop_standing(session)
        self.assertIn('standing work', held['reason'])
        os.utime(marker, (1, 1))
        self.stop_standing(session)
        self.assertTrue(marker.exists())
        self.assertNotEqual(self.shown(session), token)
        del self.env['CLAUDE_CONFIG_DIR']
        self.assertIn(token, self.stop_standing(session)['reason'])

    def test_restart_a_claimed_marker_is_not_sent_back_to_work(self):
        session, marker = self.issued_marker()
        marker.rename(marker.with_suffix('.claimed'))  # the executor took it
        self.assertEqual(self.restart_stop(session, 150_000), {})  # no hold: it is being restarted
        self.assertTrue(marker.with_suffix('.claimed').exists())

    def age_ask(self):
        state = next((self.home / '.local/state/agent-handoff').glob('restart-*.json'))
        data = json.loads(state.read_text())
        data['asked_at'] -= 601
        state.write_text(json.dumps(data))

    def test_restart_a_claim_from_a_dead_executor_is_dropped_and_the_session_goes_back_to_work(self):
        session, marker = self.issued_marker()
        claim = marker.with_suffix('.claimed')
        marker.rename(claim)
        past = claim.stat().st_mtime - 3 * 3600
        os.utime(claim, (past, past))
        self.age_ask()
        self.assertEqual(self.restart_stop(session, 150_000)['decision'], 'block')
        self.assertFalse(claim.exists())
        (state,) = (self.home / '.local/state/agent-handoff').glob('restart-*.json')
        self.assertFalse(json.loads(state.read_text()).get('done'))  # a fresh ask, not stuck on done

    def test_restart_after_a_given_up_claim_without_any_hold_the_next_stop_asks_again(self):
        session, path = self.standing_session(text='Goal: x\n')  # no Standing line: nothing sends it back to work
        self.restart_stop(session, 150_000)
        later = path.stat().st_mtime + 5
        path.write_text('Goal: x\nDone: y\n')
        os.utime(path, (later, later))
        self.restart_stop(session, 150_000)
        (marker,) = self.markers()
        marker.unlink()  # claimed and deleted again: the executor gave up
        self.age_ask()
        state = next((self.home / '.local/state/agent-handoff').glob('restart-*.json'))
        asked = self.restart_stop(session, 150_000)
        self.assertEqual(asked['decision'], 'block')
        self.assertIn('tokens of context', asked['reason'])
        self.assertEqual(json.loads(state.read_text())['asks'], 2)  # the ask budget carries over

    def test_restart_an_executor_that_gives_up_leaves_a_session_that_can_restart_later(self):
        session, marker = self.issued_marker()
        marker.unlink()  # claimed and deleted again: the executor gave up
        self.age_ask()
        self.assertEqual(self.restart_stop(session, 150_000)['decision'], 'block')  # asked again
        (state,) = (self.home / '.local/state/agent-handoff').glob('restart-*.json')
        self.assertFalse(json.loads(state.read_text()).get('done'))  # not stuck on done

    def test_restart_a_save_made_after_the_executor_gave_up_is_marked_at_the_next_stop(self):
        session, marker = self.issued_marker()
        path = Path(json.loads(marker.read_text())['handoff'])
        marker.unlink()  # claimed and deleted again: the executor gave up
        later = path.stat().st_mtime + 5
        path.write_text('Goal: x\nDone: more\nStanding: keep going\n')
        os.utime(path, (later, later))  # saved before the Stop that notices
        self.assertIn('fresh session', self.restart_stop(session, 150_000)['systemMessage'])
        (again,) = self.markers()
        self.assertEqual(json.loads(again.read_text())['rev'], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_restart_the_marked_save_is_not_marked_again(self):
        session, marker = self.issued_marker()
        marker.unlink()
        self.restart_stop(session, 150_000)
        self.assertEqual(self.markers(), [])

    def test_restart_state_from_before_the_marked_save_was_recorded_marks_nothing_again(self):
        session, marker = self.issued_marker()
        state = next((self.home / '.local/state/agent-handoff').glob('restart-*.json'))
        old = json.loads(state.read_text())
        old.pop('marked_mtime', None)  # as the earlier hook left it
        old['handoff_mtime'] = 1.0  # from the ask: older than the marked save
        state.write_text(json.dumps(old))
        marker.unlink()
        self.restart_stop(session, 150_000)
        self.assertEqual(self.markers(), [])

    def test_restart_leaves_a_finished_task_alone(self):
        session, path = self.standing_session(text='Goal: x\n')
        self.restart_stop(session, 150_000)
        later = path.stat().st_mtime + 5
        path.write_text('Goal: x\nDone: all\n')
        os.utime(path, (later, later))
        done = path.with_suffix('.done')
        done.write_text(json.dumps({'done_at': later, 'cwd': str(self.home)}))
        os.utime(done, (later, later))
        self.restart_stop(session, 150_000)
        self.assertEqual(self.markers(), [])

    def test_restart_old_state_is_reset_at_a_finished_stop_so_later_work_is_marked(self):
        session, marker = self.issued_marker()
        state = next((self.home / '.local/state/agent-handoff').glob('restart-*.json'))
        old = json.loads(state.read_text())
        old.pop('marked_mtime', None)  # as the earlier hook left it
        old['handoff_mtime'] = 1.0
        state.write_text(json.dumps(old))
        marker.unlink()
        path = Path(self.run_it('path').stdout.strip())
        later = path.stat().st_mtime + 5
        path.write_text('Goal: x\nDone: all\n')
        os.utime(path, (later, later))
        done = path.with_suffix('.done')
        done.write_text(json.dumps({'done_at': later, 'cwd': str(self.home)}))
        os.utime(done, (later, later))
        self.restart_stop(session, 150_000)
        self.assertEqual(self.markers(), [])
        path.write_text('Goal: new work\nStanding: keep going\n')
        os.utime(path, (later + 5, later + 5))
        self.restart_stop(session, 150_000)
        self.assertEqual(len(self.markers()), 1)

    def test_restart_asks_only_when_the_payload_can_show_the_session_is_idle(self):
        session, _ = self.standing_session(text='Goal: x\n')
        self.assertEqual(self.restart_stop(session, 150_000, background_tasks=None), {})  # nothing could ever mark it
        self.assertEqual(self.restart_stop(session, 150_000, session_crons=None), {})
        self.env['CLAUDE_CODE_ENTRYPOINT'] = 'sdk-cli'
        self.assertEqual(self.restart_stop(session, 150_000), {})  # a headless run is one-shot
        del self.env['CLAUDE_CODE_ENTRYPOINT']
        self.assertEqual(self.restart_stop(session, 150_000)['decision'], 'block')

    def test_restart_refuses_a_symlinked_marker_folder(self):
        session, path = self.standing_session(text='Goal: x\n')
        elsewhere = self.home / 'elsewhere'
        elsewhere.mkdir()
        os.chmod(elsewhere, 0o755)
        unrelated = elsewhere / 'unrelated.json'
        unrelated.write_text('{}')
        old = time.time() - 3 * 86400
        os.utime(unrelated, (old, old))
        (self.home / '.local/state/agent-handoff/restart-ready').symlink_to(elsewhere)
        self.restart_stop(session, 150_000)
        later = path.stat().st_mtime + 5
        path.write_text('Goal: x\nDone: y\n')
        os.utime(path, (later, later))
        self.restart_stop(session, 150_000)
        self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), ['unrelated.json'])
        self.assertEqual(elsewhere.stat().st_mode & 0o777, 0o755)

    def test_restart_marker_carries_the_launch_folder_and_is_private(self):
        session, path = self.standing_session(text='Goal: x\n')
        elsewhere = self.home / 'elsewhere'
        elsewhere.mkdir()
        self.restart_stop(session, 150_000, cwd=str(elsewhere))
        later = path.stat().st_mtime + 5
        path.write_text('Goal: x\nDone: y\n')
        os.utime(path, (later, later))
        self.restart_stop(session, 150_000, cwd=str(elsewhere))
        (marker,) = self.markers()
        body = json.loads(marker.read_text())
        self.assertEqual(body['current_cwd'], str(elsewhere))
        self.assertIsInstance(body['at'], float)  # to the fraction: the restart tells a turn in the same second from the hook's
        self.assertNotEqual(body['cwd'], str(elsewhere))  # the folder the session started in: its handoff's key
        self.assertTrue(body['transcript'].endswith('.jsonl'))
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(marker.parent.stat().st_mode & 0o777, 0o700)

    def failures(self):
        return sorted((self.home / '.local/state/agent-handoff/stop-failures').glob('*.json'))

    def stop_failure(self, **hook):
        return self.run_it('stop-failure', stdin=json.dumps({'session_id': 'a1b2c3d4-0000-4000-8000-000000000001',
                                                             'cwd': str(self.repo), **hook}))

    def test_stop_failure_records_the_error_and_answers_nothing(self):
        secret = 'sk-ant-SECRET prompt text'
        out = self.stop_failure(error='rate_limit', error_details=secret, message=secret)
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, '', ''))
        (record,) = self.failures()
        body = json.loads(record.read_text())
        self.assertEqual((body['error'], body['cwd'], body['session_id']),
                         ('rate_limit', str(self.repo), 'a1b2c3d4-0000-4000-8000-000000000001'))
        self.assertNotIn('SECRET', record.read_text())  # the error's own text is never kept
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.assertEqual(record.parent.stat().st_mode & 0o777, 0o700)
        # the latest failure of a session replaces its record; an error kind we do not know is "unknown"
        self.stop_failure(error='not-a-kind')
        (record,) = self.failures()
        self.assertEqual(json.loads(record.read_text())['error'], 'unknown')
        self.stop_failure(error='account_on_hold')
        self.assertEqual(json.loads(self.failures()[0].read_text())['error'], 'account_on_hold')
        self.assertEqual(self.markers(), [])  # nothing is started, restarted or marked ready
        self.assertEqual([p.name for p in record.parent.glob('*.tmp')], [])  # written through a rename

    def test_stop_failure_bounds_the_folder(self):
        self.stop_failure(error='rate_limit', cwd='/' + 'x' * 5000)
        (record,) = self.failures()
        self.assertIsNone(json.loads(record.read_text())['cwd'])
        self.assertLess(record.stat().st_size, 1000)

    def test_stop_failure_prunes_old_records_and_one_vanished_file_does_not_stop_the_sweep(self):
        self.stop_failure(error='rate_limit', session_id='a1b2c3d4-0000-4000-8000-0000000000aa')
        folder = self.failures()[0].parent
        old = time.time() - 3 * 86400
        for name in ('0000000000000001.json', '0000000000000002.json', '0000000000000003.tmp'):
            (folder / name).write_text('{}')
            os.utime(folder / name, (old, old))
        (folder / '0000000000000000.json').symlink_to(self.home / 'nowhere')  # dangling: its stat fails
        self.stop_failure(error='rate_limit')
        self.assertEqual(sorted(p.name for p in folder.glob('*.tmp')), [])
        self.assertEqual(sorted(p.name for p in folder.glob('000000000000000[123].json')), [])
        self.assertEqual(len(self.failures()), 3)  # the two sessions and the link, which is no age to remove

    def test_stop_failure_refuses_a_symlinked_folder(self):
        elsewhere = self.home / 'elsewhere'
        elsewhere.mkdir()
        os.chmod(elsewhere, 0o755)
        folder = self.home / '.local/state/agent-handoff/stop-failures'
        folder.parent.mkdir(parents=True)
        folder.symlink_to(elsewhere)
        self.stop_failure(error='rate_limit')
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual(elsewhere.stat().st_mode & 0o777, 0o755)

    def test_stop_failure_never_fails_and_ignores_a_bad_session(self):
        self.assertEqual(self.run_it('stop-failure', stdin='not json').returncode, 0)
        self.stop_failure(session_id='../x')
        self.assertEqual(self.failures(), [])

    def test_stop_failure_is_mirrored_to_the_notes_store_except_for_work_sessions(self):
        log = self.home / 'notes.log'
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)
        self.stop_failure(error='rate_limit')
        for _ in range(100):
            if log.exists() and 'rate_limit' in log.read_text():
                break
            time.sleep(0.1)
        text = log.read_text()
        self.assertIn('append --area handoff --id m1:stop-failure:', text)
        self.assertIn('"error": "rate_limit"', text)
        log.unlink()
        self.env['CLAUDE_CODE_USE_VERTEX'] = '1'
        self.stop_failure(error='server_error')  # a work session: nothing mirrored
        del self.env['CLAUDE_CODE_USE_VERTEX']
        self.stop_failure(session_id='a1b2c3d4-0000-4000-8000-000000000002', error='billing_error')
        for _ in range(100):  # the later personal failure shows the mirror is quick enough to have shown the work one
            if log.exists() and 'billing_error' in log.read_text():
                break
            time.sleep(0.1)
        text = log.read_text()
        self.assertIn('billing_error', text)
        self.assertNotIn('server_error', text)
        self.assertEqual(text.count('append --area handoff'), 1)
        # the same error again within the hour is not mirrored twice
        self.stop_failure(session_id='a1b2c3d4-0000-4000-8000-000000000002', error='billing_error')
        self.stop_failure(session_id='a1b2c3d4-0000-4000-8000-000000000003', error='billing_error')
        for _ in range(100):
            if log.read_text().count('append --area handoff') >= 2:
                break
            time.sleep(0.1)
        time.sleep(0.5)
        self.assertEqual(log.read_text().count('append --area handoff'), 2)  # session 3 once; session 2 not again

    def test_a_delayed_failure_mirror_does_not_copy_a_work_sessions_record_written_over_the_one_it_was_started_for(self):
        """The copy runs in a process of its own and reads the shared record file when it gets to it: a work session's failure of the
        same session id written meanwhile is not what the personal one asked to have copied."""
        log = self.home / 'notes.log'
        self.stop_failure(error='rate_limit')  # no notes tool yet: nothing is started
        (record,) = self.failures()
        asked = self.says(record)
        self.env['CLAUDE_CODE_USE_VERTEX'] = '1'
        self.stop_failure(error='server_error')
        del self.env['CLAUDE_CODE_USE_VERTEX']
        self.assertIn('server_error', record.read_text())
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)
        self.run_it('mirror', 'failure', str(record), asked)  # the delayed worker, with the digest it was started for
        self.run_it('mirror', 'failure', str(record))  # and one with none
        self.assertFalse(log.exists(), log.read_text() if log.exists() else '')
        self.run_it('mirror', 'failure', str(record), self.says(record))  # a work record is not copied, whatever the digest
        self.assertFalse(log.exists(), log.read_text() if log.exists() else '')
        self.stop_failure(error='server_error')  # a personal record is, by the copy the hook starts
        for _ in range(100):
            if log.exists() and 'server_error' in log.read_text():
                break
            time.sleep(0.1)
        self.assertIn('server_error', log.read_text())

    def test_stop_failure_mirrors_an_ongoing_error_once_an_hour_with_a_current_time(self):
        log = self.home / 'notes.log'
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)

        def mirrors():
            time.sleep(0.8)
            return log.read_text().count('append --area handoff') if log.exists() else 0

        self.stop_failure(error='rate_limit')
        self.assertEqual(mirrors(), 1)
        (record,) = self.failures()
        first = json.loads(record.read_text())
        # 30 minutes later: not mirrored again, `at` is current and `mirrored_at` carried forward
        body = dict(first, at=first['at'] - 1800, mirrored_at=first['at'] - 1800)
        record.write_text(json.dumps(body))
        self.stop_failure(error='rate_limit')
        self.assertEqual(mirrors(), 1)
        now = json.loads(record.read_text())
        self.assertGreaterEqual(now['at'], first['at'])
        self.assertEqual(now['mirrored_at'], body['mirrored_at'])
        # 61 minutes after the last mirror: mirrored again, with a new `mirrored_at`
        record.write_text(json.dumps(dict(body, at=first['at'] - 60, mirrored_at=first['at'] - 3660)))
        self.stop_failure(error='rate_limit')
        self.assertEqual(mirrors(), 2)
        self.assertGreaterEqual(json.loads(record.read_text())['mirrored_at'], first['at'])
        # another error kind is mirrored at once
        self.stop_failure(error='billing_error')
        self.assertEqual(mirrors(), 3)

    def says(self, record):
        """The digest a failure mirror is started with: what the record says, not when."""
        body = json.loads(record.read_text())
        body.pop('at', None)
        body.pop('mirrored_at', None)
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    def test_a_repeated_failure_before_the_first_copy_runs_does_not_cancel_it(self):
        """Two identical failures arrive before the copy runs: the record is rewritten with a newer time, and the copy started
        for the first still finds the record it was started for."""
        log = self.home / 'notes.log'
        self.stop_failure(error='rate_limit')  # no notes tool yet: nothing is started
        (record,) = self.failures()
        body = json.loads(record.read_text())
        record.write_text(json.dumps(dict(body, at=body['at'] - 100, mirrored_at=body['at'] - 100)))  # the first failure, earlier
        asked = self.says(record)
        self.stop_failure(error='rate_limit')  # the second: the same record with a newer time
        now = json.loads(record.read_text())
        self.assertGreater(now['at'], body['at'] - 100)  # a newer time, in the record the copy will read
        self.assertEqual(now['mirrored_at'], body['at'] - 100)
        self.assertEqual(self.says(record), asked)
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)
        self.run_it('mirror', 'failure', str(record), asked)
        self.assertIn('rate_limit', log.read_text())

    def test_a_delayed_failure_mirror_does_not_copy_a_work_failure_that_differs_only_in_time(self):
        log = self.home / 'notes.log'
        self.stop_failure(error='rate_limit')
        (record,) = self.failures()
        asked = self.says(record)
        self.env['CLAUDE_CODE_USE_VERTEX'] = '1'
        self.stop_failure(error='rate_limit')  # the same session, error and folder, from a work session
        del self.env['CLAUDE_CODE_USE_VERTEX']
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)
        self.run_it('mirror', 'failure', str(record), asked)
        self.assertFalse(log.exists(), log.read_text() if log.exists() else '')

    def test_a_delayed_failure_mirror_follows_the_digest_of_a_personal_record_written_over_it(self):
        """With no work record involved, the digest alone tells a copy that its record was replaced."""
        log = self.home / 'notes.log'
        self.stop_failure(error='rate_limit')
        (record,) = self.failures()
        asked = self.says(record)
        self.stop_failure(error='server_error')  # another personal failure of the same session, before the copy ran
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)
        self.run_it('mirror', 'failure', str(record), asked)
        self.assertFalse(log.exists(), log.read_text() if log.exists() else '')
        self.run_it('mirror', 'failure', str(record), self.says(record))
        self.assertIn('server_error', log.read_text())

    def test_a_failure_record_that_is_not_an_object_is_skipped_by_the_mirror(self):
        log = self.home / 'notes.log'
        self.stop_failure(error='rate_limit')  # no notes tool yet: no copy is started
        (record,) = self.failures()
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)
        record.write_text('[]')
        result = self.run_it('mirror', 'failure', str(record), 'x')
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertNotIn('rate_limit', log.read_text() if log.exists() else '')

    def test_a_failure_from_another_folder_is_mirrored_even_within_the_hour(self):
        """The copy started for the first failure would find another folder in the record, so the second must start its own."""
        log = self.home / 'notes.log'
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)
        self.stop_failure(error='rate_limit')
        for _ in range(100):  # the first copy reads its record before the second failure replaces it
            if log.exists() and log.read_text().count('append --area handoff') >= 1:
                break
            time.sleep(0.1)
        self.stop_failure(error='rate_limit', cwd=str(self.repo / 'other'))
        for _ in range(100):  # the tool writes the command line, then the payload
            if log.read_text().count('append --area handoff') >= 2 and 'other' in log.read_text():
                break
            time.sleep(0.1)
        self.assertEqual(log.read_text().count('append --area handoff'), 2)
        self.assertIn('other', log.read_text())

    def test_mirror_failure_refuses_a_symlink(self):
        log = self.home / 'notes.log'
        tool = self.home / '.local/bin/agent-notes'
        tool.parent.mkdir(parents=True)
        tool.write_text(f'#!/bin/sh\nif [ "$1" = status ]; then echo \'{{"configured": true, "machine": "m1"}}\'; exit 0; fi\n'
                        f'echo "$*" >> {log}\ncat >> {log}\n')
        tool.chmod(0o755)
        self.stop_failure(error='rate_limit')
        time.sleep(0.8)
        log.unlink()
        (record,) = self.failures()
        link = record.parent / '0123456789abcdef.json'
        link.symlink_to(record)
        self.run_it('mirror', 'failure', str(link), self.says(record))
        time.sleep(0.8)
        self.assertFalse(log.exists())

    def test_hook_caps_size_and_never_fails(self):
        Path(self.run_it('path').stdout.strip()).write_text('x' * 20000)
        out = self.hook('compact', self.repo)
        self.assertLess(len(out.stdout), 9000)
        self.assertIn('[cut at 8000 of 20000 characters', out.stdout)
        self.assertIn('trim it to a page', out.stdout)
        bad = self.run_it('session-start', stdin='not json')
        self.assertEqual((bad.returncode, bad.stdout), (0, ''))


class OwnerHoldClaimTests(unittest.TestCase):
    """The owner-hold marker is claimed once: a concurrent stop that moved or recreated it first wins."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location('agent_handoff', SCRIPT)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.handoff = Path(tmp.name) / 'h.md'
        self.handoff.write_text('Goal: x\nStanding: keep going\n')
        self.marker = self.handoff.with_suffix('.owner-held')
        self.mod.named = lambda session: ('Reviews', tmp.name)
        self.mod.last_reply = lambda transcript: 'Push held for your OK.'
        self.hook = {'transcript_path': 'unused', 'session_id': 'session-id-1234'}

    def old_marker(self, when=0):
        self.marker.touch()
        os.utime(self.marker, (when, when))

    def test_a_stop_that_cannot_take_the_lock_gives_no_reason_and_marks_nothing(self):
        self.old_marker()
        self.mod.LOCK_WAIT = 0.2
        other = os.open(self.handoff.parent, os.O_RDONLY)
        self.addCleanup(os.close, other)
        fcntl.flock(other, fcntl.LOCK_EX)  # another stop is deciding
        self.assertIsNone(self.mod.owner_hold(self.hook, self.handoff))
        self.assertEqual(self.marker.stat().st_mtime, 0)
        fcntl.flock(other, fcntl.LOCK_UN)
        self.assertIn('owner-only trigger', self.mod.owner_hold(self.hook, self.handoff))

    def test_two_stops_that_both_read_an_expired_marker_ask_once(self):
        """The first stop is held right after it reads the stale timestamp; the second runs through meanwhile."""
        self.old_marker()
        self.mod.LOCK_WAIT = 0.3
        paused, release, real_stat = threading.Event(), threading.Event(), Path.stat
        first = []

        def stat(path, *args, **kwargs):
            seen = real_stat(path, *args, **kwargs)
            if path == self.marker and not first:
                first.append(path)
                paused.set()
                release.wait(10)
            return seen
        asks = []
        stops = [threading.Thread(target=lambda: asks.append(self.mod.owner_hold(self.hook, self.handoff) is not None))
                 for _ in range(2)]
        with unittest.mock.patch.object(Path, 'stat', stat):
            stops[0].start()
            self.assertTrue(paused.wait(10))
            stops[1].start()
            stops[1].join(10)  # without the lock it asks here and replaces the marker; with it, it gives up after LOCK_WAIT
            release.set()
            stops[0].join(10)
        self.assertEqual(asks.count(True), 1, asks)

    def test_a_marker_dated_in_the_future_is_stale(self):
        self.old_marker(time.time() + 3600)
        self.assertIn('owner-only trigger', self.mod.owner_hold(self.hook, self.handoff))
        self.assertIsNone(self.mod.owner_hold(self.hook, self.handoff))  # the fresh claim holds


class FutureRestartMarkerTests(unittest.TestCase):
    """A restart marker dated in the future (the clock was set back) is neither live nor pending."""

    def test_restart_live_and_pending_ignore_a_future_marker(self):
        spec = importlib.util.spec_from_file_location('agent_handoff', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            session = 'session-id-1234'
            marker = Path(tmp) / 'marker.json'
            mod.restart_marker_path = lambda _session: marker
            marker.write_text('{}')
            self.assertTrue(mod.restart_pending({'session_id': session}))  # a fresh one still counts
            self.assertTrue(mod.restart_live(session))
            future = time.time() + 3600
            os.utime(marker, (future, future))
            self.assertFalse(mod.restart_pending({'session_id': session}))
            self.assertFalse(mod.restart_live(session))
            self.assertFalse(marker.exists())  # and the stale one is removed, as an old one is

    def test_standing_hold_treats_a_marker_that_vanishes_between_the_checks_as_no_marker(self):
        spec = importlib.util.spec_from_file_location('agent_handoff', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            handoff = Path(tmp) / 'h.md'
            handoff.write_text('Standing: keep auditing\n')
            held = handoff.with_suffix('.held')
            held.touch()
            real = mod.marker_fresh

            def vanishing(path, lives):
                path.unlink()  # another stop removed it after standing_hold saw it exist
                return real(path, lives)
            mod.named = lambda _session: True
            mod.marker_fresh = vanishing
            hook = {'session_id': 'session-id-1234', 'background_tasks': [], 'session_crons': []}
            self.assertIn('standing work', mod.standing_hold(hook, handoff))
            self.assertTrue(held.exists())  # asked again, and marked

    def test_a_linked_marker_folder_is_neither_read_nor_unlinked_through(self):
        spec = importlib.util.spec_from_file_location('agent_handoff', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            session = 'session-id-1234'
            elsewhere = Path(tmp) / 'elsewhere'
            elsewhere.mkdir()
            mod.DIR = Path(tmp)
            mod.MARKERS = Path(tmp) / 'restart-ready'
            mod.MARKERS.symlink_to(elsewhere)
            marker = mod.restart_marker_path(session)
            claim = marker.with_suffix('.claimed')
            for f in (marker, claim):
                f.write_text('{}')
            self.assertFalse(mod.restart_live(session))
            self.assertFalse(mod.restart_pending({'session_id': session}))
            self.assertIsNone(mod.restart_cancel(session))
            self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), sorted([marker.name, claim.name]))

    def test_restart_pending_takes_a_marker_a_few_seconds_ahead_but_not_one_an_hour_ahead(self):
        spec = importlib.util.spec_from_file_location('agent_handoff', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'marker.json'
            mod.restart_marker_path = lambda _session: marker
            marker.write_text('{}')
            near, far = time.time() + 10, time.time() + 3600
            os.utime(marker, (near, near))
            self.assertTrue(mod.restart_pending({'session_id': 'session-id-1234'}))
            os.utime(marker, (far, far))
            self.assertFalse(mod.restart_pending({'session_id': 'session-id-1234'}))

    def test_a_marker_a_few_seconds_ahead_is_still_live_and_a_claim_far_ahead_is_not(self):
        spec = importlib.util.spec_from_file_location('agent_handoff', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            session = 'session-id-1234'
            marker = Path(tmp) / 'marker.json'
            mod.restart_marker_path = lambda _session: marker
            mod.DIR = Path(tmp)  # restart_cancel clears its state file there, not in the real home
            marker.write_text('{}')
            near = time.time() + 10  # a clock stepped back a little must not drop a live marker
            os.utime(marker, (near, near))
            self.assertTrue(mod.restart_live(session))
            marker.unlink()
            claim = marker.with_suffix('.claimed')
            claim.write_text('{}')
            far = time.time() + 3600
            os.utime(claim, (far, far))
            self.assertNotEqual(mod.restart_cancel(session), 'claimed')  # as restart_live drops it, so does cancel
            self.assertFalse(claim.exists())


class ProcessStartTests(unittest.TestCase):
    """The stale-settings check reads real process start times: /proc on Linux, one ps snapshot elsewhere."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location('agent_handoff', SCRIPT)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)

    def started_child(self):
        child = subprocess.Popen(['sleep', '30'])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child, time.time()

    def test_linux_process_reads_parent_and_start(self):
        if not sys.platform.startswith('linux'):
            self.skipTest('Linux /proc')
        child, now = self.started_child()
        parent, start, command = self.mod.linux_process(child.pid)
        self.assertEqual(parent, os.getpid())
        self.assertLess(abs(start - now), 5)
        self.assertIn('sleep', command)

    def test_ps_snapshot_reads_parent_and_start(self):
        child, now = self.started_child()
        table = self.mod.ps_processes()
        if not table:
            self.skipTest('ps unavailable')
        parent, start, command = table[child.pid]
        self.assertEqual(parent, os.getpid())
        self.assertLess(abs(start - now), 5)  # lstart has one-second resolution
        self.assertIn('sleep', command)

    def test_the_start_time_is_cached_per_session_while_the_process_lives(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        self.mod.DIR = home / 'state'
        child, now = self.started_child()
        walks = []

        def walk(lookup):
            walks.append(1)
            return child.pid, self.mod.process_start(child.pid) or now

        self.mod.claude_process = walk
        os.environ.pop('LAPTOP_SETUP_TEST_CLAUDE_START_TIME', None)
        stale = self.mod.DIR / 'claude-start-old'  # a session's cache is dead a month after its last turn
        stale.parent.mkdir(parents=True)
        stale.write_text('[1, 2]')
        os.utime(stale, (time.time() - 40 * 86400,) * 2)
        first = self.mod.claude_start_time('session-id-1234')
        self.assertFalse(stale.exists())
        self.assertEqual(self.mod.claude_start_time('session-id-1234'), first)
        self.assertEqual(len(walks), 1)  # the second turn only checked that the process is the one it cached
        self.mod.claude_start_time('session-id-5678')  # another session walks for itself
        self.assertEqual(len(walks), 2)
        self.mod.claude_start_time()  # no session id: no cache
        self.mod.claude_start_time()
        self.assertEqual(len(walks), 4)
        child.kill()
        child.wait()  # the process is gone (a resumed session): walk again
        self.mod.claude_start_time('session-id-1234')
        self.assertEqual(len(walks), 5)

    def test_walk_finds_the_nearest_claude_ancestor(self):
        with tempfile.TemporaryDirectory() as d:
            claude = Path(d) / 'claude'
            # Not exec: the shell stays as the hook's parent, named like the CLI.
            claude.write_text('#!/bin/sh\n"$@"\nexit $?\n')
            claude.chmod(0o755)
            code = ('import importlib.util as u; s = u.spec_from_file_location("h", %r); m = u.module_from_spec(s); '
                    's.loader.exec_module(m); print(m.claude_start_time())' % str(SCRIPT))
            env = {k: v for k, v in os.environ.items() if k != 'LAPTOP_SETUP_TEST_CLAUDE_START_TIME'}
            now = time.time()
            out = subprocess.run([str(claude), sys.executable, '-I', '-c', code], capture_output=True, text=True,
                                 env=env, timeout=30, check=True).stdout.strip()
        self.assertNotEqual(out, 'None')
        self.assertLess(abs(float(out) - now), 5)


    def test_parses_under_python_3_9_syntax(self):
        """macOS /usr/bin/python3 is 3.9 and README supports 3.10+: avoid Python 3.12+ f-string syntax (PEP 701)."""
        import ast
        ast.parse(SCRIPT.read_text(encoding='utf-8'), filename=str(SCRIPT), feature_version=(3, 9))
        if Path('/usr/bin/python3').exists():
            res = subprocess.run(['/usr/bin/python3', '-I', '-c',
                                  'import ast, sys; ast.parse(open(sys.argv[1]).read())', str(SCRIPT)],
                                 capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == '__main__':
    unittest.main()
