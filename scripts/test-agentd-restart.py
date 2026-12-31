#!/usr/bin/env python3
"""agentd-restart: which restart-ready markers it acts on, how it claims them, its caps and its fallback, with fake
claude and agent-start."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agentd-restart.py'
OLD = '3fa9c1d2-0000-4000-8000-123456789abc'
NEW = 'c0ffee00-2222-4000-8000-123456789abc'
NAME = 'claude-personal-proj-t1'

# `claude agents --json`: the sessions in $HOME/agents-<config dir name>.json
CLAUDE = '#!/bin/sh\ncat "$HOME/agents-${CLAUDE_CONFIG_DIR##*/}.json" 2>/dev/null || echo "[]"\n'
# agent-start: records its call; `restart` ends the old process, lists $HOME/fresh.json instead and names the pid in
# $HOME/new.pid; $HOME/refuse and $HOME/slow make it fail before and after its SIGTERM
STARTER = '''#!/bin/sh
echo "$*" >> "$HOME/starter.log"
[ "$1" = restart ] || { [ ! -e "$HOME/locked" ] || { echo "agent-start: another agent-start holds the lock" >&2; exit 1; }; exit 0; }
[ ! -e "$HOME/refuse" ] || { echo "agent-start: refused: boom" >&2; exit 1; }
[ ! -e "$HOME/slow" ] || { echo "agent-start: refused: it is still running 30 seconds after SIGTERM" >&2; exit 1; }
kill "$(cat "$HOME/old.pid")" 2>/dev/null
while kill -0 "$(cat "$HOME/old.pid")" 2>/dev/null; do sleep 0.05; done
[ ! -e "$HOME/fresh.json" ] || cp "$HOME/fresh.json" "$HOME/agents-.claude.json"
echo "restarted: $2 (a fresh conversation from $4) pid=$(cat "$HOME/new.pid" 2>/dev/null || echo unknown)"
'''


class RestartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cwd = self.home / 'src/proj'
        self.cwd.mkdir(parents=True)
        (self.home / '.claude/sessions').mkdir(parents=True)
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        for name, text in (('claude', CLAUDE), ('agent-start', STARTER)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        state = self.home / '.local/state/agent-start' / NAME
        state.mkdir(parents=True)
        (state / 'meta').write_text(f'pair=claude/personal\nstart={self.cwd}\n')
        self.old = self.process()
        (self.home / 'old.pid').write_text(str(self.old))
        self.listed()
        self.now = time.time() - 60
        self.handoff = self.handoff_of(NAME)
        self.handoff.parent.mkdir(parents=True)
        self.handoff.write_text('goal: test\n')
        self.transcript = self.home / f'.claude/projects/proj/{OLD}.jsonl'
        self.transcript.parent.mkdir(parents=True)
        self.entries(('assistant', -5))

    def handoff_of(self, name):
        """Where the Stop hook keeps the handoff of the session NAME started in self.cwd."""
        digest = hashlib.sha256(f'{self.cwd}\0{name}'.encode()).hexdigest()[:10]
        return self.home / f'.local/state/agent-handoff/named-{name.replace(" ", "_")}-{digest}.md'

    def process(self):
        """A real process to signal, reaped by init so kill -0 fails once it ends."""
        out = subprocess.run(['sh', '-c', 'sleep 120 >/dev/null 2>&1 & echo $!'], capture_output=True, text=True, check=True)
        pid = int(out.stdout)
        self.addCleanup(lambda: subprocess.run(['kill', str(pid)], capture_output=True))
        return pid

    def session(self, sid=OLD, pid=None, status='idle', age=3600, cwd=None, name=NAME):
        return {'pid': pid or self.old, 'cwd': str(cwd or self.cwd), 'kind': 'interactive', 'sessionId': sid,
                'name': name, 'status': status, 'startedAt': int((time.time() - age) * 1000)}

    def listed(self, *sessions, home='.claude'):
        (self.home / f'agents-{home}.json').write_text(json.dumps(list(sessions) or [self.session()]))

    def fresh(self, listed=True):
        """The harness the restart starts: its pid, and its entry in `claude agents` when LISTED."""
        pid = self.process()
        (self.home / 'new.pid').write_text(str(pid))
        if listed:
            (self.home / 'fresh.json').write_text(json.dumps([self.session(sid=NEW, pid=pid, age=1)]))
        return pid

    def ended(self):
        """The pid of a process that is gone."""
        return int(subprocess.run(['sh', '-c', 'echo $$'], capture_output=True, text=True, check=True).stdout)

    def ledger(self):
        return json.loads((self.home / '.local/state/agentd/restarts.json').read_text())[str(self.handoff)]

    def entries(self, *kinds):
        lines = []
        for kind, offset in kinds:
            when = datetime.fromtimestamp(self.now + offset, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
            lines.append(json.dumps({'type': kind, 'timestamp': when}))
        self.transcript.write_text('\n'.join(lines) + '\n')

    def marker(self, **changes):
        body = {'v': 1, 'session_id': OLD, 'session_name': NAME, 'pid': self.old, 'cwd': str(self.cwd),
                'transcript': str(self.transcript), 'handoff': str(self.handoff),
                'rev': hashlib.sha256(self.handoff.read_bytes()).hexdigest(), 'at': int(self.now)}
        body.update(changes)
        folder = self.handoff.parent / 'restart-ready'
        folder.mkdir(exist_ok=True)
        path = folder / f'{hashlib.sha256(body["session_id"].encode()).hexdigest()[:16]}.json'
        path.write_text(json.dumps(body))
        path.chmod(0o600)
        return path

    def run_it(self, *args):
        env = dict(os.environ, HOME=str(self.home), AGENTD_CLAUDE=str(self.bin / 'claude'),
                   AGENTD_AGENT_START=str(self.bin / 'agent-start'),
                   AGENTD_BACK_WAIT='2', AGENTD_STAY='0')
        env.pop('AGENTD_AGENT_START_STATE', None)
        return subprocess.run([sys.executable, '-I', str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)

    def calls(self, log='starter.log'):
        path = self.home / log
        return path.read_text().splitlines() if path.exists() else []

    def left(self):
        return sorted(p.suffix for p in (self.handoff.parent / 'restart-ready').iterdir())

    def test_a_ready_session_is_restarted_from_its_handoff_and_the_marker_is_spent(self):
        self.fresh()
        self.marker()
        result = self.run_it()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f'{NAME} restarted fresh as {NEW}', result.stdout)
        self.assertEqual(self.calls(), [f'restart {NAME} --handoff {self.handoff} --pid {self.old} '
                                        f'--transcript {self.transcript} --size {self.transcript.stat().st_size}'])
        self.assertEqual(self.left(), [])
        self.assertNotIn('pending', self.ledger())
        self.assertNotIn('halt_until', self.ledger())

    def test_no_marker_asks_nothing(self):
        (self.bin / 'claude').write_text('#!/bin/sh\necho called >> "$HOME/claude.log"\n')
        result = self.run_it()
        self.assertEqual((result.returncode, result.stdout), (0, ''), result.stderr)
        self.assertFalse((self.home / 'claude.log').exists())

    def test_dry_run_changes_nothing(self):
        self.marker()
        result = self.run_it('--dry-run')
        self.assertIn(f'would restart it through agent-start {NAME}', result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.left(), ['.json'])

    def test_a_stale_marker_is_given_up(self):
        cases = {
            'over an hour old': dict(at=int(self.now) - 3700),
            'handoff changed': dict(rev='0' * 64),
            'another process': dict(pid=self.old + 100000),
        }
        for text, changes in cases.items():
            self.marker(**changes)
            result = self.run_it()
            self.assertIn('given up', result.stdout, text)
            self.assertIn(text, result.stdout)
            self.assertEqual(self.left(), [], text)
        self.entries(('assistant', -5), ('user', 30))
        self.marker()
        self.assertIn('worked again since the marker', self.run_it().stdout)
        self.assertEqual(self.calls(), [])

    def test_a_marker_naming_another_sessions_files_is_given_up(self):
        other = self.handoff.with_name('named-other-0123456789.md')
        other.write_text('other work\n')
        theirs = self.transcript.with_name(f'{NEW}.jsonl')
        theirs.write_text(self.transcript.read_text())
        for text, changes in {'handoff': dict(handoff=str(other), rev=hashlib.sha256(other.read_bytes()).hexdigest()),
                              'transcript': dict(transcript=str(theirs))}.items():
            self.marker(**changes)
            self.assertIn(f"does not name this session's {text}", self.run_it().stdout)
        self.assertEqual(self.calls(), [])

    def test_a_session_now_in_a_stricter_mode_is_not_restarted_in_its_launch_mode(self):
        meta = self.home / '.local/state/agent-start' / NAME / 'meta'
        meta.write_text(f'pair=claude/personal\nstart={self.cwd}\nmode=auto\n')
        with self.transcript.open('a') as handle:
            handle.write(json.dumps({'type': 'permission-mode', 'permissionMode': 'plan'}) + '\n')
        self.marker()
        self.assertIn('it is in plan mode now', self.run_it().stdout)
        self.assertEqual(self.calls(), [])
        with self.transcript.open('a') as handle:  # more output after the change than the turn tail holds
            for _ in range(4200):
                handle.write(json.dumps({'type': 'system', 'content': 'x' * 1000}) + '\n')
            when = datetime.fromtimestamp(self.now - 5, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
            handle.write(json.dumps({'type': 'assistant', 'timestamp': when}) + '\n')
        self.assertIn('it is in plan mode now', self.run_it('--dry-run').stdout)
        self.assertEqual(self.calls(), [])
        with self.transcript.open('a') as handle:
            handle.write(json.dumps({'type': 'permission-mode', 'permissionMode': 'auto'}) + '\n')
        self.assertIn('would restart', self.run_it('--dry-run').stdout)

    def test_a_marker_just_written_waits_for_the_next_run(self):
        self.marker(at=int(time.time()))
        self.assertIn('only just written', self.run_it().stdout)
        self.assertEqual((self.calls(), self.left()), ([], ['.json']))

    def test_entries_that_are_not_turns_after_the_marker_do_not_count(self):
        self.entries(('assistant', -5), ('system', 30), ('queue-operation', 30))
        self.marker()
        self.assertIn('would restart', self.run_it('--dry-run').stdout)

    def test_a_busy_young_or_foreign_session_is_left_with_its_marker(self):
        cases = ((self.session(status='busy'), 'the session is busy'),
                 (self.session(age=300), 'up under 15 minutes'),
                 (self.session(name='By hand'), 'agent-start did not start this session'))
        for session, text in cases:
            self.listed(session)
            theirs = self.handoff_of(session['name'])
            theirs.write_text(self.handoff.read_text())
            self.marker(handoff=str(theirs))
            result = self.run_it()
            self.assertIn('not restarted', result.stdout, text)
            self.assertIn(text, result.stdout)
            self.assertEqual(self.left(), ['.json'], text)
        self.assertEqual(self.calls(), [])

    def test_the_timer_says_why_a_marker_is_left_only_once(self):
        other = self.session(name='By hand')
        self.listed(other)
        theirs = self.handoff_of(other['name'])
        theirs.write_text(self.handoff.read_text())
        self.marker(handoff=str(theirs))
        self.assertIn('not restarted', self.run_it().stdout)
        self.assertEqual(self.run_it().stdout, '')
        self.assertIn('not restarted', self.run_it('--dry-run').stdout)
        self.assertIn('not restarted', self.run_it(OLD).stdout)
        self.listed(self.session(name='By hand', status='busy'))  # another reason is said again
        self.assertIn('the session is busy', self.run_it().stdout)
        self.marker(handoff=str(theirs))  # and so is a new marker under the same name
        self.assertIn('the session is busy', self.run_it().stdout)

    def test_a_kept_report_never_fails_a_run_or_repeats_for_a_broken_link(self):
        path = self.marker()
        path.unlink()
        path.symlink_to(self.home / 'nowhere')
        self.assertNotEqual(self.run_it().stdout, '')
        self.assertEqual(self.run_it().stdout, '')
        cache = self.home / '.local/state/agentd/left.json'
        cache.unlink()
        cache.mkdir()
        result = self.run_it()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(result.stdout, '')

    def test_a_marker_others_can_write_is_ignored(self):
        self.marker().chmod(0o622)
        self.assertIn('not a plain file', self.run_it().stdout)
        self.assertEqual(self.calls(), [])

    def test_a_refusal_that_stopped_nothing_is_reported_without_a_halt(self):
        (self.home / 'refuse').touch()
        self.marker()
        result = self.run_it()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('nothing was stopped', result.stdout)
        self.assertEqual(len(self.calls()), 1)  # no resume over a session that still runs
        self.assertNotIn('pending', self.ledger())
        self.assertNotIn('halt_until', self.ledger())

    def test_a_fresh_harness_that_ended_is_replaced_by_the_old_conversation(self):
        (self.home / 'new.pid').write_text(str(self.ended()))
        self.marker()
        result = self.run_it()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('did not stay up; the old conversation is resumed', result.stdout)
        # --pid of the stopped harness: agent-start refuses a slot another process holds
        self.assertEqual(self.calls()[1], f'resume {NAME} --session-id {OLD} --pid {self.old}')
        self.marker()
        self.assertIn('halted', self.run_it().stdout)
        self.assertEqual(len(self.calls()), 2)

    def test_a_running_fresh_harness_is_never_stopped_for_being_unlisted(self):
        new = self.fresh(listed=False)
        # a namesake elsewhere on the account is not the replacement
        (self.home / 'fresh.json').write_text(json.dumps([self.session(sid=NEW, pid=self.process(), age=1)]))
        self.marker()
        result = self.run_it()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(f'restarted fresh as process {new}, not listed yet', result.stdout)
        self.assertEqual(len(self.calls()), 1)

    def test_a_slow_stop_is_put_right_by_a_later_run_once_the_harness_is_gone(self):
        (self.home / 'slow').touch()
        self.marker()
        result = self.run_it()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.ledger()['pending']['id'], OLD)
        self.run_it()  # still running: left alone
        self.assertEqual(len(self.calls()), 1)
        subprocess.run(['kill', str(self.old)], check=True)
        for _ in range(100):
            if subprocess.run(['kill', '-0', str(self.old)], capture_output=True).returncode:
                break
            time.sleep(0.05)
        result = self.run_it()
        self.assertIn('the old conversation is resumed', result.stdout)
        self.assertEqual(self.calls()[1], f'resume {NAME} --session-id {OLD} --pid {self.old}')
        self.assertNotIn('pending', self.ledger())
        self.assertIn('halt_until', self.ledger())

    def test_a_resume_that_fails_is_tried_again_by_the_next_run(self):
        (self.home / 'new.pid').write_text(str(self.ended()))
        (self.home / 'locked').touch()
        self.marker()
        result = self.run_it()
        self.assertIn('the old conversation was not resumed', result.stdout)
        self.assertEqual(self.ledger()['pending']['id'], OLD)
        self.assertIn('not resumed yet', self.run_it().stdout)
        self.assertEqual(self.ledger()['pending']['id'], OLD)
        (self.home / 'locked').unlink()
        self.assertIn('the old conversation is resumed', self.run_it().stdout)
        self.assertNotIn('pending', self.ledger())
        self.assertEqual(len(self.calls()), 4)

    def test_another_process_under_the_old_pid_does_not_hold_the_session_stopped(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({str(self.handoff): {'pending': {
            'session': NAME, 'id': OLD, 'pid': self.old, 'started': 'another start', 'at': time.time()}}}))
        self.assertIn('the old conversation is resumed', self.run_it().stdout)
        self.assertEqual(self.calls(), [f'resume {NAME} --session-id {OLD} --pid {self.old}'])

    def test_a_named_run_does_not_resume_another_sessions_unfinished_restart(self):
        other = self.handoff_of('Other')
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({str(other): {'pending': {
            'session': 'Other', 'id': NEW, 'pid': self.ended(), 'started': '', 'at': time.time()}}}))
        self.listed(self.session())  # OLD is listed and has no marker
        result = self.run_it(OLD)
        self.assertEqual(result.returncode, 1)
        self.assertIn('no restart-ready marker for that session', result.stderr)
        self.assertEqual(self.calls(), [], 'a run for one session resumed another')
        self.assertIn('pending', json.loads(ledger.read_text())[str(other)], 'the other entry is left for the timer run')

    def test_at_most_three_restarts_an_hour_for_one_handoff(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({str(self.handoff): {'times': [self.now - 60] * 3}}))
        self.marker()
        self.assertIn('3 restarts in the last hour', self.run_it().stdout)
        self.assertEqual(self.calls(), [])

    def test_a_damaged_ledger_entry_beside_a_good_one_stops_nothing_else(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        damaged = {'null': None, 'list': [1], 'empty pending': {'pending': {}}, 'text times': {'times': 'x'},
                   'pending as text': {'pending': 'x'}, 'no pid': {'pending': {'session': 's', 'id': OLD, 'at': 1}},
                   'halt as text': {'halt_until': 'later'}, 'bool time': {'times': [True]},
                   'huge pid': {'pending': {'session': 's', 'id': OLD, 'pid': 10 ** 30, 'at': 1}},
                   'huge time': {'times': [10 ** 400]}, 'nan time': {'pending': {'session': 's', 'id': OLD, 'pid': 5, 'at': float('nan')}},
                   'pid -1': {'pending': {'session': 's', 'id': OLD, 'pid': -1, 'at': 1}},
                   'NUL in the session': {'pending': {'session': 'bad\0name', 'id': OLD, 'pid': 5, 'at': 1}},
                   'NUL in the id': {'pending': {'session': 's', 'id': 'bad\0id', 'pid': 5, 'at': 1}}}
        ledger.write_text(json.dumps({**damaged, str(self.handoff): {'pending': {
            'session': NAME, 'id': OLD, 'pid': self.old, 'started': 'another start', 'at': time.time()}}}))
        result = self.run_it()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('the old conversation is resumed', result.stdout)
        self.assertEqual(self.calls(), [f'resume {NAME} --session-id {OLD} --pid {self.old}'])
        kept = json.loads(ledger.read_text())
        for key, value in damaged.items():
            self.assertEqual(json.dumps(kept[key]), json.dumps(value), f'the damaged entry {key!r} is kept as it was, not rewritten')

    def test_a_damaged_entry_for_a_handoff_refuses_only_that_handoffs_restart(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({str(self.handoff): {'times': 'x'}}))
        self.marker()
        result = self.run_it()
        self.assertIn('ledger entry for this handoff is damaged', result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual(json.loads(ledger.read_text()), {str(self.handoff): {'times': 'x'}})

    def test_a_selector_for_one_account_leaves_another_accounts_entry_alone(self):
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        gone = self.ended()
        self.listed(self.session())
        self.listed(self.session(pid=gone + 100000, name='Other'), home='.claude-per2')  # the same conversation id
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({str(self.handoff.with_name('other.md')): {'pending': {
            'session': 'Other', 'id': OLD, 'pid': gone, 'started': '', 'at': time.time()}}}))
        result = self.run_it(f'{OLD[:8]}@.claude')
        self.assertNotIn('Other', result.stdout)
        self.assertNotIn('resume Other', ' '.join(self.calls()))
        self.assertEqual(json.loads(ledger.read_text())[str(self.handoff.with_name('other.md'))]['pending']['session'], 'Other')

    def test_a_selector_picks_one_session(self):
        self.marker()
        self.assertIn('would restart', self.run_it(OLD[:8], '--dry-run').stdout)
        other = self.session(sid=NEW, pid=self.old + 1, name='Other')
        self.listed(self.session(), other)
        result = self.run_it('Other', '--dry-run')
        self.assertEqual(result.returncode, 1)
        self.assertIn('no restart-ready marker for that session', result.stderr)


if __name__ == '__main__':
    unittest.main()
