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
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agentd-restart.py'
OLD = '3fa9c1d2-0000-4000-8000-123456789abc'
NEW = 'c0ffee00-2222-4000-8000-123456789abc'
NAME = 'claude-personal-proj-t1'
TAIL = 4 << 20  # the script's block size
# runs the script with a disk that errors: hard links fail, or opening a claimed marker does (loads its sibling tools from
# beside it, as `load` does)
FAULTS = {'link': 'os.link = broken\n',
          # the decoder's own limit depends on the Python build and the C stack (a 100000-deep record overflows on one and
          # parses on another), so stand in for it: a record that opens two brackets or nests more than 1000 levels cannot be read
          'deep': 'import json\nreal = json.loads\ndef loads(data, *args, **kwargs):\n'
                  '    if isinstance(data, bytes) and (data[:2] == b"[[" or data.count(b"{") + data.count(b"[") > 1000):\n'
                  '        raise RecursionError()\n'
                  '    return real(data, *args, **kwargs)\njson.loads = loads\n',
          'both': 'os.link = broken\nreal = os.open\ndef opener(path, *args, **kwargs):\n    if str(path).endswith(".claimed"):\n'
                  '        broken()\n    return real(path, *args, **kwargs)\nos.open = opener\n',
          'claim': 'real = os.open\ndef opener(path, *args, **kwargs):\n    if str(path).endswith(".claimed"):\n        broken()\n'
                   '    return real(path, *args, **kwargs)\nos.open = opener\n'}
RUNNER = ('import errno, os, runpy, sys\n'
          'def broken(*args, **kwargs):\n    raise OSError(errno.EIO, "injected")\n{fault}'
          'sys.argv = sys.argv[1:]\nsys.path.insert(0, os.path.dirname(sys.argv[0]))\n'
          'runpy.run_path(sys.argv[0], run_name="__main__")\n')

# `claude agents --json`: the sessions in $HOME/agents-<config dir name>.json
CLAUDE = '#!/bin/sh\ncat "$HOME/agents-${CLAUDE_CONFIG_DIR##*/}.json" 2>/dev/null || echo "[]"\n'
# agent-start: records its call; `restart` ends the old process, lists $HOME/fresh.json instead and names the pid in
# $HOME/new.pid; $HOME/refuse and $HOME/slow make it fail before and after its SIGTERM
STARTER = '''#!/bin/sh
echo "$*" >> "$HOME/starter.log"
[ "$1" = restart ] || { [ ! -e "$HOME/locked" ] || { echo "agent-start: another agent-start holds the lock" >&2; exit 1; }; exit 0; }
[ ! -e "$HOME/refuse" ] || { echo "agent-start: refused: boom" >&2; exit 1; }
echo "signalled: $6"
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
            stamp = self.now + offset
            when = datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + f'{int(stamp % 1 * 1000):03d}Z'
            lines.append(json.dumps({'type': kind, 'timestamp': when}))
        self.transcript.write_text('\n'.join(lines) + '\n')

    def marker(self, **changes):
        body = {'v': 1, 'session_id': OLD, 'session_name': NAME, 'pid': self.old, 'cwd': str(self.cwd),
                'transcript': str(self.transcript), 'handoff': str(self.handoff),
                'rev': hashlib.sha256(self.handoff.read_bytes()).hexdigest(), 'at': self.now}
        body.update(changes)
        folder = self.handoff.parent / 'restart-ready'
        folder.mkdir(exist_ok=True)
        path = folder / f'{hashlib.sha256(body["session_id"].encode()).hexdigest()[:16]}.json'
        path.write_text(json.dumps(body))
        path.chmod(0o600)
        return path

    def run_it(self, *args, fault=None):
        env = dict(os.environ, HOME=str(self.home), AGENTD_CLAUDE=str(self.bin / 'claude'),
                   AGENTD_AGENT_START=str(self.bin / 'agent-start'),
                   AGENTD_BACK_WAIT='2', AGENTD_STAY='0')
        env.pop('AGENTD_AGENT_START_STATE', None)
        command = [sys.executable, '-I', *(['-c', RUNNER.format(fault=FAULTS[fault])] if fault else []), str(SCRIPT), *args]
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)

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
                                        f'--transcript {self.transcript} --size {self.transcript.stat().st_size} --generation -'])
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

    def test_a_mode_record_cut_by_a_block_boundary_is_still_seen(self):
        meta = self.home / '.local/state/agent-start' / NAME / 'meta'
        meta.write_text(f'pair=claude/personal\nstart={self.cwd}\nmode=auto\n')
        mode = json.dumps({'type': 'permission-mode', 'permissionMode': 'plan'})
        when = datetime.fromtimestamp(self.now - 5, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        turn = json.dumps({'type': 'assistant', 'timestamp': when}) + '\n'
        for cut in (3, 7, 14):  # bytes of the key that are in the earlier block
            after = (len(mode) + 1 - mode.index('permissionMode') - cut)  # from the key's cut to the end of the mode line
            filler = TAIL - after - len(turn)
            pad = json.dumps({'type': 'system', 'content': ''})
            record = json.dumps({'type': 'system', 'content': 'x' * (filler - len(pad) - 1)}) + '\n'
            self.entries(('assistant', -5))
            with self.transcript.open('a') as handle:
                handle.write(mode + '\n' + record + turn)
            self.marker()
            self.assertIn('it is in plan mode now', self.run_it().stdout, cut)
            self.assertEqual(self.calls(), [])

    def test_a_long_record_without_the_key_is_not_assembled_to_look_for_it(self):
        self.entries(('assistant', -5))
        with self.transcript.open('a') as handle:
            handle.write(json.dumps({'type': 'permission-mode', 'permissionMode': 'plan'}) + '\n')
            handle.write(json.dumps({'type': 'system', 'content': 'x' * (10 * TAIL)}) + '\n')
        probe = ('import importlib.util, sys, tracemalloc\n'
                 'spec = importlib.util.spec_from_file_location("agentd_restart", sys.argv[1])\n'
                 'module = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n'
                 'tracemalloc.start()\nmode = module.mode_now(sys.argv[2])\nprint(mode, tracemalloc.get_traced_memory()[1])\n')
        out = subprocess.run([sys.executable, '-I', '-c', probe, str(SCRIPT), str(self.transcript)], capture_output=True, text=True,
                             timeout=60, env=dict(os.environ, HOME=str(self.home)))
        mode, peak = out.stdout.split()
        self.assertEqual(mode, 'plan', out.stderr)
        self.assertLess(int(peak), 3 * TAIL)  # a block and its copies, not the 10 blocks of the record

    def test_a_slow_listing_cannot_carry_a_marker_past_its_hour(self):
        probe = ('import importlib.util, sys\n'
                 'spec = importlib.util.spec_from_file_location("agentd_restart", sys.argv[1])\n'
                 'module = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n'
                 'clock = [1000.0]\n'
                 'def listing(failed):\n    clock[0] += 5  # the listing takes 5 s\n    return [{"id": "x", "pid": 1}]\n'
                 'marker = {"at": 1000.0 - 3598, "session_id": "x", "pid": 1}\n'
                 'try:\n    module.check(marker, listing, lambda: clock[0])\n'
                 'except module.Gone as why:\n    print("gone", why)\n'
                 'except Exception as why:\n    print("other", type(why).__name__)\n')
        out = subprocess.run([sys.executable, '-I', '-c', probe, str(SCRIPT)], capture_output=True, text=True, timeout=60,
                             env=dict(os.environ, HOME=str(self.home)))
        self.assertEqual(out.stdout.split()[:1], ['gone'], out.stdout + out.stderr)

    def test_a_record_nested_too_deep_to_read_is_a_refusal_not_a_crash(self):
        meta = self.home / '.local/state/agent-start' / NAME / 'meta'
        meta.write_text(f'pair=claude/personal\nstart={self.cwd}\nmode=auto\n')
        when = datetime.fromtimestamp(self.now - 5, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        deep = '{"permissionMode":' * 2000 + '1' + '}' * 2000  # older than the block the turns are read from
        self.transcript.write_text('\n'.join([deep, json.dumps({'type': 'system', 'content': 'x' * (5 << 20)}),
                                              json.dumps({'type': 'assistant', 'timestamp': when})]) + '\n')
        self.marker()
        result = self.run_it(fault='deep')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr[-500:])
        self.assertIn('cannot be read', result.stdout)
        self.assertEqual((self.calls(), self.left()), ([], ['.json']))

    def test_a_record_nested_too_deep_among_the_recent_turns_is_a_refusal_not_a_crash(self):
        deep = '{"a":' * 2000 + '1' + '}' * 2000
        with self.transcript.open('a') as handle:
            handle.write(deep + '\n')
        self.marker()
        result = self.run_it(fault='deep')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr[-500:])
        self.assertIn('a transcript record cannot be read', result.stdout)
        self.assertEqual((self.calls(), self.left()), ([], ['.json']))

    def test_a_marker_nested_too_deep_to_read_does_not_stop_the_markers_after_it(self):
        self.fresh()
        folder = self.handoff.parent / 'restart-ready'
        folder.mkdir(exist_ok=True)
        deep = folder / ('0' * 16 + '.json')  # sorts before the valid marker
        deep.write_text('[[1]]')  # the 'deep' fault makes the decoder give up on it, as it would on a 60 KB nesting
        deep.chmod(0o600)
        self.marker()
        result = self.run_it(fault='deep')
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertIn(f'{NAME} restarted fresh as {NEW}', result.stdout)

    def test_a_marker_with_a_value_that_cannot_be_an_argument_does_not_stop_the_markers_after_it(self):
        self.fresh()
        good = self.marker()
        body = json.loads(good.read_text())
        for index, (field, value) in enumerate((('cwd', 'a\x00b'), ('transcript', 'a\x00b'), ('handoff', 'x\ud800y'),
                                                ('cwd', 'a\udcffb'), ('pid', -5), ('at', 10 ** 15), ('at', None))):
            bad = good.parent / (str(index) * 16 + '.json')  # sorts before the valid marker
            bad.write_text(json.dumps(dict(body, **{field: value})))
            bad.chmod(0o600)
        gone = good.parent / ('0' * 15 + '1.json')  # no "at" at all
        gone.write_text(json.dumps({key: value for key, value in body.items() if key != 'at'}))
        gone.chmod(0o600)
        odd = os.fsencode(self.home / 'odd-target') + b'-\xff'  # a folder whose name is not UTF-8, reached by an ordinary symlink
        try:
            os.mkdir(odd)
        except OSError:  # a file system that refuses such a name (macOS): no such folder can be reached either
            pass
        else:
            os.symlink(odd, self.home / 'odd-link')
            linked = good.parent / ('0' * 15 + '2.json')
            linked.write_text(json.dumps(dict(body, cwd=str(self.home / 'odd-link'))))
            linked.chmod(0o600)
        os.symlink(self.home / 'loop-b', self.home / 'loop-a')  # a loop: resolve() raised RuntimeError before Python 3.13
        os.symlink(self.home / 'loop-a', self.home / 'loop-b')
        looped = good.parent / ('0' * 15 + '3.json')
        looped.write_text(json.dumps(dict(body, cwd=str(self.home / 'loop-a' / 'x'))))
        looped.chmod(0o600)
        result = self.run_it()
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertIn(f'{NAME} restarted fresh as {NEW}', result.stdout)
        self.assertEqual(result.stdout.count('not a version 1 marker'), 8, result.stdout)

    def test_a_marker_just_written_waits_for_the_next_run(self):
        self.marker(at=int(time.time()))
        self.assertIn('only just written', self.run_it().stdout)
        self.assertEqual((self.calls(), self.left()), ([], ['.json']))

    def test_a_turn_in_the_second_the_marker_was_written_counts_and_the_turn_before_it_does_not(self):
        self.now = int(self.now) + 0.5  # both turns in the marker's own second, on either side of its time
        self.entries(('assistant', -0.4), ('user', 0.4))
        self.marker()
        self.assertIn('worked again', self.run_it('--dry-run').stdout)
        self.entries(('user', -2), ('assistant', -0.4))
        self.assertIn('would restart', self.run_it('--dry-run').stdout)

    def test_a_newer_turn_counts_wherever_it_sits_in_the_file(self):
        """Timestamps need not rise down the file (a clock step, a late append): the last line is not the latest turn."""
        self.entries(('assistant', -5), ('user', 11), ('assistant', -1))
        self.marker()
        self.assertIn('worked again', self.run_it('--dry-run').stdout)

    def test_a_turn_with_no_readable_time_is_not_taken_for_an_old_one(self):
        self.entries(('assistant', -5))
        with self.transcript.open('a') as f:
            f.write(json.dumps({'type': 'user'}) + '\n')
        self.marker()
        out = self.run_it('--dry-run').stdout
        self.assertNotIn('would restart', out)
        self.assertIn('no readable time', out)

    def test_a_task_marked_done_since_the_marker_is_not_restarted(self):
        self.marker()
        done = self.handoff.with_suffix('.done')
        done.write_text('{}')
        later = self.handoff.stat().st_mtime + 5
        os.utime(done, (later, later))
        result = self.run_it()
        self.assertIn('marked done', result.stdout)
        self.assertEqual((self.calls(), self.left()), ([], []))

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

    def test_an_interrupted_request_without_stop_confirmation_cannot_resume(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        pending = {'session': NAME, 'id': OLD, 'pid': self.ended(), 'at': time.time(), 'signalled': False}
        ledger.write_text(json.dumps({str(self.handoff): {'pending': pending}}))
        self.assertIn('without a confirmed stop', self.run_it().stdout)
        self.assertEqual(self.calls(), [])
        self.assertNotIn('pending', self.ledger())

    def test_legacy_pending_without_confirmation_reports_manual_recovery(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        pending = {'session': NAME, 'id': OLD, 'pid': self.ended(), 'at': time.time()}
        ledger.write_text(json.dumps({str(self.handoff): {'pending': pending}}))
        result = self.run_it()
        self.assertIn(f'agent-start resume {NAME} --session-id {OLD}', result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertNotIn('pending', self.ledger())

    def test_manual_recovery_command_quotes_ledger_values(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        pending = {'session': NAME, 'id': 'x$(echo injected)', 'pid': self.ended(), 'at': time.time()}
        ledger.write_text(json.dumps({str(self.handoff): {'pending': pending}}))
        result = self.run_it()
        self.assertIn(f"agent-start resume {NAME} --session-id 'x$(echo injected)'", result.stdout)
        self.assertNotIn('--session-id x$(', result.stdout)

    def test_a_fresh_harness_that_ended_is_replaced_by_the_old_conversation(self):
        (self.home / 'new.pid').write_text(str(self.ended()))
        self.marker()
        result = self.run_it()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('did not stay up; the old conversation is resumed', result.stdout)
        # --pid of the stopped harness: agent-start refuses a slot another process holds
        self.assertEqual(self.calls()[1], f'resume {NAME} --session-id {OLD} --pid {self.old} --generation -')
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
        meta = self.home / '.local/state/agent-start' / NAME / 'meta'
        meta.write_text(meta.read_text() + f'generation={NEW}\n')
        self.marker()
        with mock.patch.dict(os.environ, TZ='UTC0'):
            result = self.run_it()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.ledger()['pending']['id'], OLD)
        self.assertTrue(self.ledger()['pending']['started_utc'])
        self.assertEqual(self.ledger()['pending']['generation'], NEW)
        with mock.patch.dict(os.environ, TZ='EST5'):
            self.run_it()  # same process after a timezone change: leave it alone
        self.assertEqual(len(self.calls()), 1)
        subprocess.run(['kill', str(self.old)], check=True)
        for _ in range(100):
            if subprocess.run(['kill', '-0', str(self.old)], capture_output=True).returncode:
                break
            time.sleep(0.05)
        result = self.run_it()
        self.assertIn('the old conversation is resumed', result.stdout)
        self.assertEqual(self.calls()[1], f'resume {NAME} --session-id {OLD} --pid {self.old} --generation {NEW}')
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

    def test_recovery_matches_reap_after_a_backward_clock_step_and_at_expiry(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        pending = {'session': NAME, 'id': OLD, 'pid': self.ended(), 'signalled': True}
        for offset in (-6 * 3600, 120, 30):
            with self.subTest(offset=offset):
                pending['at'] = time.time() + offset
                ledger.write_text(json.dumps({str(self.handoff): {'pending': pending}}))
                result = self.run_it()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn('pending', self.ledger())
                if offset == 30:
                    self.assertIn('the old conversation is resumed', result.stdout)
                else:
                    self.assertIn('given up', result.stdout)
                    self.assertEqual(self.calls(), [])

    def test_legacy_local_start_time_defers_resume_while_pid_is_alive(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        local = subprocess.check_output(['ps', '-o', 'lstart=', '-p', str(self.old)], text=True,
                                        env=dict(os.environ, LC_ALL='C', TZ='EST5')).strip()
        pending = {'session': NAME, 'id': OLD, 'pid': self.old, 'started': local, 'signalled': True, 'at': time.time()}
        ledger.write_text(json.dumps({str(self.handoff): {'pending': pending}}))
        result = self.run_it()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.ledger()['pending'], pending)

    def test_another_process_under_the_old_pid_does_not_hold_the_session_stopped(self):
        ledger = self.home / '.local/state/agentd/restarts.json'
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({str(self.handoff): {'pending': {
            'session': NAME, 'id': OLD, 'pid': self.old, 'started_utc': 'another start', 'signalled': True, 'at': time.time()}}}))
        self.assertIn('the old conversation is resumed', self.run_it().stdout)
        self.assertEqual(self.calls(), [f'resume {NAME} --session-id {OLD} --pid {self.old} --generation -'])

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
        gone = self.ended()
        damaged = {'null': None, 'list': [1], 'empty pending': {'pending': {}}, 'text times': {'times': 'x'},
                   'pending as text': {'pending': 'x'}, 'no pid': {'pending': {'session': 's', 'id': OLD, 'at': 1}},
                   'halt as text': {'halt_until': 'later'}, 'bool time': {'times': [True]},
                   'huge pid': {'pending': {'session': 's', 'id': OLD, 'pid': 10 ** 30, 'at': 1}},
                   'huge time': {'times': [10 ** 400]}, 'nan time': {'pending': {'session': 's', 'id': OLD, 'pid': 5, 'at': float('nan')}},
                   'pid -1': {'pending': {'session': 's', 'id': OLD, 'pid': -1, 'at': 1}},
                   'bool pid': {'pending': {'session': 's', 'id': OLD, 'pid': True, 'at': 1}},
                   'NUL in the session': {'pending': {'session': 'bad\0name', 'id': OLD, 'pid': gone, 'at': time.time()}},
                   'NUL in the id': {'pending': {'session': 's', 'id': 'bad\0id', 'pid': gone, 'at': time.time()}},
                   'surrogate in the session': {'pending': {'session': 'bad\ud800name', 'id': OLD, 'pid': gone, 'at': time.time()}}}
        ledger.write_text(json.dumps({**damaged, str(self.handoff): {'pending': {
            'session': NAME, 'id': OLD, 'pid': self.old, 'started_utc': 'another start', 'signalled': True, 'at': time.time()}}}))
        result = self.run_it()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('the old conversation is resumed', result.stdout)
        self.assertEqual(self.calls(), [f'resume {NAME} --session-id {OLD} --pid {self.old} --generation -'])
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

    def test_a_linked_marker_folder_is_not_followed(self):
        marker = self.marker()
        elsewhere = self.home / 'elsewhere'
        marker.parent.rename(elsewhere)
        marker.parent.symlink_to(elsewhere)
        result = self.run_it('--dry-run')
        self.assertNotIn('would restart', result.stdout)
        result = self.run_it(OLD[:6])
        self.assertNotIn('restart', result.stdout.replace('agentd-restart', ''))
        self.assertEqual(self.calls(), [])
        self.assertEqual(len(list(elsewhere.iterdir())), 1)

    def test_a_selector_is_refused_while_another_accounts_listing_fails_unless_it_names_its_account(self):
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        (self.home / 'agents-.claude-per2.json').write_text('not json')  # that account's sessions cannot be listed
        self.marker()
        for selector in (NAME, OLD[:6]):
            result = self.run_it('--dry-run', selector)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn('use ID@ACCOUNT', result.stderr)
            self.assertNotIn('would restart', result.stdout)
        result = self.run_it('--dry-run', f'{OLD[:6]}@.claude')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('would restart', result.stdout)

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

    def test_timer_keeps_marker_when_own_listing_fails(self):
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        self.listed(self.session(pid=self.ended() + 100000), home='.claude-per2')
        (self.home / 'agents-.claude.json').write_text('not json')
        marker = self.marker()
        result = self.run_it()
        self.assertTrue(marker.exists(), result.stdout)
        self.assertEqual(self.calls(), [])

    def test_a_marker_handed_back_after_a_failed_listing_keeps_its_age(self):
        marker = self.marker()
        old = time.time() - 1200
        os.utime(marker, (old, old))  # written 20 minutes ago: past the hook's grace for a standing hold
        # the account lists fine for the first check and fails for the one under the claim
        script = ('#!/bin/sh\necho >> "$HOME/n"\n[ "$(wc -l < "$HOME/n")" -ge 2 ] && { echo "not json"; exit 0; }\n'
                  + CLAUDE.split('\n', 1)[1])
        (self.bin / 'claude').write_text(script)
        result = self.run_it()
        self.assertTrue(marker.exists(), result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertLess(abs(marker.stat().st_mtime - old), 2, 'handing the marker back renewed its age')

    def test_the_same_conversation_id_on_two_accounts_still_restarts_the_one_whose_marker_it_is(self):
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        self.fresh()
        self.listed(self.session())
        self.listed(self.session(pid=self.ended() + 100000, name='Other'), home='.claude-per2')  # the same id, another pid
        self.marker()
        result = self.run_it(f'{OLD[:8]}@.claude')
        self.assertIn(f'{NAME} restarted fresh as {NEW}', result.stdout)
        self.assertEqual(len(self.calls()), 1, self.calls())
        self.assertEqual(self.left(), [])

    def test_a_marker_swapped_for_another_accounts_before_the_claim_is_handed_back(self):
        self.swapped_before_the_claim(stale=False)

    def test_a_marker_swapped_for_another_accounts_before_a_give_up_is_handed_back(self):
        self.swapped_before_the_claim(stale=True)  # the marker read first is given up: the one found at the claim is not its own

    def test_the_timers_restart_hands_back_a_marker_that_replaced_the_one_it_read(self):
        self.swapped_before_the_claim(stale=False, selector=False)

    def test_a_failed_hand_back_keeps_the_other_accounts_marker(self):
        self.swapped_before_the_claim(stale=False, selector=False, fault='link')

    def test_a_claim_that_cannot_be_read_again_hands_back_the_other_accounts_marker(self):
        self.swapped_before_the_claim(stale=False, selector=False, fault='claim')

    def test_a_give_up_whose_claim_cannot_be_read_again_hands_back_the_other_accounts_marker(self):
        self.swapped_before_the_claim(stale=True, selector=False, fault='claim')

    def test_a_failed_hand_back_after_a_give_up_keeps_the_other_accounts_marker(self):
        self.swapped_before_the_claim(stale=True, selector=False, fault='link')

    def test_a_claim_that_cannot_be_read_or_handed_back_is_kept_and_both_errors_are_reported(self):
        self.swapped_before_the_claim(stale=False, selector=False, fault='both')

    def test_a_give_up_that_cannot_read_or_hand_back_its_claim_keeps_it_and_reports_both_errors(self):
        self.swapped_before_the_claim(stale=True, selector=False, fault='both')

    def test_the_timers_give_up_hands_back_a_marker_that_replaced_the_one_it_read(self):
        self.swapped_before_the_claim(stale=True, selector=False)  # no selector: the run for every marker, as the timer does

    def swapped_before_the_claim(self, stale, selector=True, fault=None, since=None):
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        other = self.process()
        self.fresh()
        self.listed(self.session())
        self.listed(self.session(pid=other), home='.claude-per2')  # the same conversation id on another account
        path = self.marker(pid=other)
        swap = self.home / 'swap.json'
        swap.write_text(path.read_text())
        since = since or time.time() - 600
        os.utime(swap, (since, since))
        swap_at = 3 if selector else 1  # the call, counted over every listing, during which the other account's hook publishes
        self.marker(**(dict(rev='0' * 64) if stale else {}))  # the selected session's own marker
        # the selector's listing is the first two calls (one per account home), the check before the claim the next two: the other
        # account's hook publishes its marker under the same name during the third, after the marker was read and before the claim
        script = (f'#!/bin/sh\necho >> "$HOME/n"\n[ "$(wc -l < "$HOME/n")" -eq {swap_at} ] && cp -p "{swap}" "{path}.tmp" && mv "{path}.tmp" "{path}"\n'
                  + CLAUDE.split('\n', 1)[1])
        (self.bin / 'claude').write_text(script)
        result = self.run_it(*([f'{OLD[:8]}@.claude'] if selector else []), fault=fault)
        self.assertEqual(self.calls(), [], result.stdout)
        if fault in ('claim', 'both'):
            self.assertIn('unreadable', result.stdout)  # the read error is reported
        if fault in ('link', 'both'):  # the other account's marker is kept as the claim, and the run says so
            self.assertIn('could not hand a newer marker back', result.stdout)
            self.assertEqual(self.left(), ['.claimed'])
            self.assertEqual(json.loads(path.with_suffix('.claimed').read_text())['pid'], other)
            return
        self.assertEqual(json.loads(path.read_text())['pid'], other)  # still waiting for its own account's run
        self.assertEqual(self.left(), ['.json'])
        self.assertLess(abs(path.stat().st_mtime - since), 5)  # its grace period is the one it had

    def test_a_marker_for_an_ended_session_is_given_up_when_two_accounts_list_its_id(self):
        (self.home / '.claude-per2/sessions').mkdir(parents=True)
        self.fresh()
        self.listed(self.session(pid=self.old + 100000))
        self.listed(self.session(pid=self.old + 100001), home='.claude-per2')  # neither is the process the marker names
        self.marker()
        result = self.run_it()
        self.assertIn('given up, the session runs as another process now', result.stdout)
        self.assertEqual(self.left(), [])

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
