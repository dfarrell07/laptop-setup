#!/usr/bin/env python3
"""agent-wait: a wait that always ends, and says so when what it waits for can no longer happen."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-wait.py'


def wait(*args, timeout=30):
    out = subprocess.run([sys.executable, '-I', str(SCRIPT), *args], capture_output=True, text=True, timeout=timeout)
    return out.returncode, out.stdout.strip().splitlines()[-1] if out.stdout.strip() else '', out.stderr


class AgentWaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()
        self.tmp.cleanup()

    def spawn(self, argv):
        p = subprocess.Popen(argv)
        self.procs.append(p)
        return p

    def sleeper(self, seconds):
        p = subprocess.Popen(['sleep', str(seconds)])
        self.procs.append(p)
        return p

    def fake_gh(self, payload, code=0):
        """A gh on PATH that prints payload (a JSON string), or fails with code."""
        bin_dir = self.dir / 'bin'
        bin_dir.mkdir(exist_ok=True)
        gh = bin_dir / 'gh'
        gh.write_text(f'#!/bin/sh\ncat <<\'EOF\'\n{payload}\nEOF\n' + ('echo boom >&2\n' if code else '') + f'exit {code}\n')
        gh.chmod(0o755)
        return {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}

    def wait_pr(self, payload, code=0, *extra):
        env = self.fake_gh(payload, code)
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), '--timeout', '4s', '--every', '1s', *extra, 'pr', '7'],
                             capture_output=True, text=True, timeout=30, env=env)
        return out.returncode, out.stdout.strip().splitlines()[-1] if out.stdout.strip() else ''

    def test_pr_done_when_every_check_passed(self):
        code, last = self.wait_pr('{"state":"OPEN","mergeable":"MERGEABLE","statusCheckRollup":['
                                  '{"__typename":"CheckRun","name":"a","status":"COMPLETED","conclusion":"SUCCESS"},'
                                  '{"__typename":"CheckRun","name":"b","status":"COMPLETED","conclusion":"SKIPPED"},'
                                  '{"__typename":"StatusContext","context":"c","state":"SUCCESS"}]}')
        self.assertEqual(code, 0)
        self.assertTrue(last.startswith('WAIT-DONE'), last)

    def test_pr_ignores_junk_entries_and_reads_a_status_without_its_type_name(self):
        code, last = self.wait_pr('{"state":"OPEN","mergeable":"MERGEABLE","statusCheckRollup":['
                                  'null,{"context":"ci/x","state":"SUCCESS"},'
                                  '{"name":"a","status":"COMPLETED","conclusion":"SUCCESS"}]}')
        self.assertEqual(code, 0, last)

    def test_pr_with_an_unknown_merge_state_keeps_waiting(self):
        code, last = self.wait_pr('{"state":"OPEN","mergeable":"UNKNOWN","statusCheckRollup":['
                                  '{"name":"a","status":"COMPLETED","conclusion":"SUCCESS"}]}')
        self.assertEqual(code, 3, last)

    def test_a_signal_kills_the_pr_poll_in_flight(self):
        gh = self.dir / 'gh'
        gh.write_text('#!/bin/sh\ntouch started\nsleep 1\ntouch late\n')
        gh.chmod(0o755)
        p = subprocess.Popen([sys.executable, '-I', str(SCRIPT), 'pr', '7'], cwd=self.dir,
                             env=dict(os.environ, PATH=f'{self.dir}:{os.environ["PATH"]}'),
                             stdout=subprocess.PIPE, text=True)
        self.procs.append(p)
        for _ in range(100):
            if (self.dir / 'started').exists():
                break
            time.sleep(0.05)
        self.assertTrue((self.dir / 'started').exists())
        p.terminate()
        out = p.communicate(timeout=10)[0]
        self.assertEqual((p.returncode, out.split()[0]), (4, 'WAIT-DEAD'))
        time.sleep(1.2)
        self.assertFalse((self.dir / 'late').exists())

    def test_pr_poll_never_runs_past_the_deadline_even_when_gh_is_slow(self):
        bin_dir = self.dir / 'bin'
        bin_dir.mkdir(exist_ok=True)
        gh = bin_dir / 'gh'
        gh.write_text('#!/bin/sh\nsleep 5\necho \'{"state":"MERGED"}\'\n')
        gh.chmod(0o755)
        env = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}
        began = time.monotonic()
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), '--timeout', '1s', '--every', '1s', 'pr', '7'],
                             capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(out.returncode, 3, out.stdout)
        self.assertLess(time.monotonic() - began, 4)

    def test_a_timed_out_poll_closes_its_pipes(self):
        probe = ('import gc, importlib.util, subprocess, sys\n'
                 'spec = importlib.util.spec_from_file_location("aw", sys.argv[1])\n'
                 'mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n'
                 'try:\n'
                 '    mod.run_group(["sleep", "5"], .05, subprocess.PIPE)\n'
                 'except subprocess.TimeoutExpired:\n'
                 '    pass\n'
                 'gc.collect()\n')
        out = subprocess.run([sys.executable, '-I', '-W', 'always', '-c', probe, str(SCRIPT)],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn('ResourceWarning', out.stderr)

    def test_pr_with_only_junk_entries_or_no_merge_state_is_not_done(self):
        code, last = self.wait_pr('{"state":"OPEN","mergeable":"MERGEABLE","statusCheckRollup":[null]}', 0,
                                  '--timeout', '1s')
        self.assertIn(code, (3, 4), last)
        code, last = self.wait_pr('{"state":"OPEN","statusCheckRollup":['
                                  '{"name":"a","status":"COMPLETED","conclusion":"SUCCESS"}]}')
        self.assertEqual(code, 3, last)

    def test_pr_deadline_cutting_a_slow_gh_short_is_a_timeout_not_a_dead_gh(self):
        bin_dir = self.dir / 'bin'
        bin_dir.mkdir(exist_ok=True)
        gh = bin_dir / 'gh'
        gh.write_text('#!/bin/sh\nsleep 3\nexit 1\n')
        gh.chmod(0o755)
        env = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), '--timeout', '2s', '--every', '1s', 'pr', '7'],
                             capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(out.returncode, 3, out.stdout)

    def test_pr_stops_at_the_first_failed_check_while_others_run(self):
        code, last = self.wait_pr('{"state":"OPEN","mergeable":"MERGEABLE","statusCheckRollup":['
                                  '{"__typename":"CheckRun","name":"lint","status":"COMPLETED","conclusion":"FAILURE"},'
                                  '{"__typename":"CheckRun","name":"slow","status":"IN_PROGRESS","conclusion":""}]}')
        self.assertEqual(code, 4)
        self.assertIn('check lint failed', last)

    def test_pr_that_conflicts_is_dead_at_once_because_ci_never_starts(self):
        code, last = self.wait_pr('{"state":"OPEN","mergeable":"CONFLICTING","statusCheckRollup":[]}')
        self.assertEqual(code, 4)
        self.assertIn('conflicts', last)

    def test_pr_merged_closed_and_pending(self):
        self.assertEqual(self.wait_pr('{"state":"MERGED","mergeable":"UNKNOWN","statusCheckRollup":[]}')[0], 0)
        code, last = self.wait_pr('{"state":"CLOSED","mergeable":"UNKNOWN","statusCheckRollup":[]}')
        self.assertEqual((code, 'closed' in last), (4, True))
        code, last = self.wait_pr('{"state":"OPEN","mergeable":"MERGEABLE","statusCheckRollup":['
                                  '{"__typename":"CheckRun","name":"a","status":"IN_PROGRESS","conclusion":""}]}')
        self.assertEqual(code, 3)  # still running at the deadline: a hard timeout, never a hang
        self.assertTrue(last.startswith('WAIT-TIMEOUT'), last)

    def test_pr_with_no_checks_waits_then_times_out_inside_the_grace(self):
        code, last = self.wait_pr('{"state":"OPEN","mergeable":"MERGEABLE","statusCheckRollup":[]}')
        self.assertEqual(code, 3)

    def test_pr_dead_when_gh_keeps_failing(self):
        env = self.fake_gh('', 1)
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), '--timeout', '30s', '--every', '1s', 'pr', '7'],
                             capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(out.returncode, 4)
        self.assertIn('gh failed 5 times', out.stdout)

    def test_pr_usage(self):
        self.assertEqual(wait('pr', 'x')[0], 2)
        self.assertEqual(wait('pr', '7', '--repo', 'not a repo')[0], 2)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux truncates comm at 15 bytes')
    def test_pid_with_truncated_multibyte_name(self):
        import shutil
        link = self.dir / 'abcdefghijklmnü'
        link.symlink_to(shutil.which('sleep'))
        process = self.spawn([link, '1'])
        code, last, err = wait('--every', '1s', 'pid', str(process.pid))
        self.assertEqual(code, 0, err)
        self.assertTrue(last.startswith('WAIT-DONE'), last)

    def test_pid_done_when_the_process_ends(self):
        p = self.sleeper(1)
        code, last, _ = wait('--every', '1s', 'pid', str(p.pid))
        self.assertEqual(code, 0)
        self.assertTrue(last.startswith('WAIT-DONE'), last)

    def test_pid_of_a_zombie_counts_as_gone(self):
        p = self.sleeper(0)
        time.sleep(0.5)  # exited, not yet waited for: a zombie
        self.assertEqual(wait('pid', str(p.pid))[0], 0)

    def test_timeout_ends_the_wait_and_says_so(self):
        p = self.sleeper(60)
        code, last, _ = wait('--timeout', '2s', '--every', '1s', 'pid', str(p.pid))
        self.assertEqual(code, 3)
        self.assertTrue(last.startswith('WAIT-TIMEOUT'), last)

    def test_file_marker_found_when_it_appears(self):
        log = self.dir / 'gate.log'
        log.write_text('start\n')
        self.spawn(['sh', '-c', f'sleep 1; echo "GATE_EXIT 0" >> {log}'])
        code, last, _ = wait('--every', '1s', 'file', str(log), r'^GATE_EXIT')
        self.assertEqual((code, last.split()[0]), (0, 'WAIT-DONE'))

    def test_file_that_does_not_exist_yet_is_waited_for(self):
        log = self.dir / 'later.log'
        self.spawn(['sh', '-c', f'sleep 1; echo MARK > {log}'])
        self.assertEqual(wait('--every', '1s', 'file', str(log), 'MARK')[0], 0)

    def test_truncated_log_is_read_again_from_the_start(self):
        # Gym Swim, 2026-12-15: a second run truncated gate.log; the marker came later and must still be seen.
        log = self.dir / 'gate.log'
        log.write_text('x' * 5000 + '\n')
        script = f'sleep 1; echo short > {log}; sleep 1; echo "GATE_EXIT 1" >> {log}'
        self.spawn(['sh', '-c', script])
        code, last, _ = wait('--every', '1s', 'file', str(log), r'^GATE_EXIT')
        self.assertEqual((code, last.split()[0]), (0, 'WAIT-DONE'))

    def test_replaced_log_is_read_again_from_the_start(self):
        log = self.dir / 'run.log'
        log.write_text('old line that is long enough\n' * 10)
        script = f'sleep 1; rm {log}; echo "DONE-NOW" > {log}'
        self.spawn(['sh', '-c', script])
        self.assertEqual(wait('--every', '1s', 'file', str(log), 'DONE-NOW')[0], 0)

    def test_producer_that_exits_without_its_marker_is_reported_dead(self):
        log = self.dir / 'gate.log'
        log.write_text('working\n')
        p = self.sleeper(1)
        code, last, _ = wait('--every', '1s', 'file', str(log), r'^GATE_EXIT', '--pid', str(p.pid))
        self.assertEqual(code, 4)
        self.assertTrue(last.startswith('WAIT-DEAD'), last)

    def test_producer_that_writes_its_marker_as_it_exits_is_done(self):
        log = self.dir / 'gate.log'
        p = self.spawn(['sh', '-c', f'sleep 1; echo "GATE_EXIT 0" > {log}'])
        self.assertEqual(wait('--every', '1s', 'file', str(log), r'^GATE_EXIT', '--pid', str(p.pid))[0], 0)

    def test_marker_without_a_final_newline_is_found(self):
        log = self.dir / 'gate.log'
        log.write_text('GATE_EXIT 0')
        self.assertEqual(wait('file', str(log), r'^GATE_EXIT')[0], 0)

    def test_an_empty_line_pattern_does_not_match_the_end_of_the_file(self):
        log = self.dir / 'gate.log'
        for text in ('', 'a\nb\n'):  # no line is empty: the text after the last newline is not a line
            log.write_text(text)
            code, last, _ = wait('--timeout', '1s', '--every', '1s', 'file', str(log), r'^$')
            self.assertEqual((code, last.split()[0]), (3, 'WAIT-TIMEOUT'), text)
        log.write_text('a\n\nb\n')  # a real empty line still counts
        self.assertEqual(wait('file', str(log), r'^$')[0], 0)

    def test_a_regex_too_big_to_compile_is_a_usage_error(self):
        # the second is over the digit limit of int(), the third nests deeper than the compiler's recursion limit
        for pattern in ('a{999999999999999999}', 'a{' + '9' * 5000 + '}', '(' * 5000 + ')' * 5000):
            code, _, err = wait('file', str(self.dir / 'x.log'), pattern)
            self.assertEqual(code, 2, err[-300:])
            self.assertIn('bad regex', err)

    def test_a_pattern_that_backtracks_for_ever_still_ends_at_the_deadline(self):
        log = self.dir / 'gate.log'
        log.write_text('a' * 34 + 'b\n')
        began = time.monotonic()
        code, last, _ = wait('--timeout', '2s', '--every', '1s', 'file', str(log), r'(a+)+$', timeout=30)
        self.assertEqual((code, last.split()[0]), (3, 'WAIT-TIMEOUT'))
        self.assertLess(time.monotonic() - began, 20)

    def test_a_scan_that_starts_inside_a_line_does_not_match_its_tail_as_a_line(self):
        log = self.dir / 'big.log'
        scan = 4 * 1024 * 1024  # the watcher reads the last 4 MiB; this one begins exactly at GATE_EXIT, inside the line
        log.write_text('a' * 100 + 'GATE_EXIT 0 ' + 'b' * (scan - 12))
        self.assertEqual(wait('--timeout', '2s', '--every', '1s', 'file', str(log), r'^GATE_EXIT')[0], 3)
        log.write_text('a' * 100 + 'GATE_EXIT 0 ' + 'b' * (scan - 12) + '\nGATE_EXIT 0\n')  # a whole line later is found
        self.assertEqual(wait('--timeout', '2s', '--every', '1s', 'file', str(log), r'^GATE_EXIT')[0], 0)

    def test_a_line_that_starts_exactly_where_the_scan_window_starts_is_found(self):
        log = self.dir / 'edge.log'
        scan = 4 * 1024 * 1024
        log.write_text('a' * 100 + '\n' + 'GATE_EXIT 0\n' + 'b' * (scan - 12))  # the window begins at the G, just after a newline
        self.assertEqual(wait('--timeout', '2s', '--every', '1s', 'file', str(log), r'^GATE_EXIT')[0], 0)

    def test_a_search_cut_off_while_its_producer_is_gone_is_a_timeout_not_a_missing_line(self):
        log = self.dir / 'gate.log'
        log.write_text('a' * 34 + 'b\n')
        p = subprocess.Popen(['true'])
        p.wait()
        code, last, _ = wait('--timeout', '2s', '--every', '1s', 'file', str(log), r'(a+)+$', '--pid', str(p.pid), timeout=30)
        self.assertEqual((code, last.split()[0]), (3, 'WAIT-TIMEOUT'))

    def test_the_last_read_after_the_producer_exits_being_cut_is_a_timeout_not_a_missing_line(self):
        # in-process, so the polls are scripted: the first finishes without a match, the second (after the process is gone) is cut
        import importlib.util
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}  # main() replaces them process-wide
        for s, handler in before.items():
            self.addCleanup(signal.signal, s, handler)  # registered before main() runs: the restore the body below shows is needed
        spec = importlib.util.spec_from_file_location('agent_wait_cut', SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        log = self.dir / 'gate.log'
        log.write_text('x\n')
        p = subprocess.Popen(['true'])
        p.wait()
        polls = []

        def poll(watch, left):
            polls.append(left)
            watch.cut = len(polls) > 1
            return False
        out = io.StringIO()
        with mock.patch.object(mod.FileWatch, 'poll', poll), redirect_stdout(out):
            code = mod.main(['--timeout', '2s', '--every', '1s', 'file', str(log), 'DONE', '--pid', str(p.pid)])
        self.assertEqual(code, 3, out.getvalue())
        self.assertIn('WAIT-TIMEOUT', out.getvalue())
        self.assertNotIn('no line matching', out.getvalue())
        self.assertGreaterEqual(len(polls), 2)
        for s in before:  # main() left its own handlers in this process, so the cleanups above are needed
            self.assertIs(signal.getsignal(s), mod.cancelled, s)
            self.assertIsNot(signal.getsignal(s), before[s], s)

    def test_cmd_done_when_the_test_passes(self):
        flag = self.dir / 'flag'
        self.spawn(['sh', '-c', f'sleep 1; touch {flag}'])
        self.assertEqual(wait('--every', '1s', 'cmd', f'test -e {flag}')[0], 0)

    def test_cmd_that_never_passes_times_out(self):
        self.assertEqual(wait('--timeout', '2s', '--every', '1s', 'cmd', 'false')[0], 3)

    def test_cmd_with_a_shell_syntax_error_is_a_usage_error_at_once(self):
        start = time.monotonic()
        code, _, err = wait('--timeout', '45m', '--every', '1s', 'cmd', 'if then')
        self.assertEqual(code, 2, err)
        self.assertIn('syntax', err)
        self.assertLess(time.monotonic() - start, 5)

    def test_cmd_that_passes_is_not_refused_for_what_sh_n_cannot_parse(self):
        # sh -c reads line by line and exits before the last line, sh -n reads them all (as with a bash extglob
        # pattern after its shopt line, which dash has not)
        test = 'exit 0\n)'
        self.assertEqual(subprocess.run(['sh', '-n', '-c', test], capture_output=True).returncode, 2)
        self.assertEqual(subprocess.run(['sh', '-c', test]).returncode, 0, 'the test is valid under sh -c here')
        code, out, err = wait('--timeout', '30s', '--every', '1s', 'cmd', test)
        self.assertEqual(code, 0, err)
        self.assertIn('WAIT-DONE', out)

    def test_cmd_that_is_valid_but_fails_is_still_retried_until_the_timeout(self):
        for test in ('false', 'exit 7', 'no-such-command-for-agent-wait'):
            self.assertEqual(wait('--timeout', '2s', '--every', '1s', 'cmd', test)[0], 3, test)

    def test_bad_arguments_exit_2_and_print_usage(self):
        for args in ([], ['pid'], ['pid', 'x'], ['file', 'only-one'], ['cmd'], ['nope'], ['--timeout', 'soon', 'cmd', 'true'],
                     ['--timeout', '13h', 'cmd', 'true'], ['--every'], ['file', 'f', '('], ['pid', '1']):
            code, _, err = wait(*args)
            self.assertEqual(code, 2, args)
            self.assertIn('agent-wait', err)

    def test_help_prints_the_usage_and_exits_0(self):
        for flag in ('--help', '-h'):
            out = subprocess.run([sys.executable, '-I', str(SCRIPT), flag], capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 0, flag)
            self.assertIn('agent-wait [--timeout', out.stdout, flag)
            self.assertEqual(out.stderr, '', flag)

    def test_the_wait_cannot_be_made_infinite(self):
        code, _, err = wait('--timeout', '0', 'cmd', 'true')
        self.assertEqual(code, 2)

    def test_cmd_cannot_run_past_the_deadline(self):
        start = time.monotonic()
        code, last, _ = wait('--timeout', '1s', '--every', '1s', 'cmd', 'sleep 30; true')
        self.assertEqual((code, last.split()[0]), (3, 'WAIT-TIMEOUT'))
        self.assertLess(time.monotonic() - start, 10)

    def test_cmd_children_are_killed_on_timeout(self):
        marker = self.dir / 'late'
        code, last, _ = wait('--timeout', '1s', '--every', '1s', 'cmd', f'(sleep 3; touch {marker}) & wait')
        self.assertEqual((code, last.split()[0]), (3, 'WAIT-TIMEOUT'))
        time.sleep(4)
        self.assertFalse(marker.exists())

    def test_old_marker_reappearing_between_polls_is_seen_after_truncation_and_regrowth(self):
        log = self.dir / 'gate.log'
        log.write_text('x\n')
        script = f'sleep 1; : > {log}; echo "GATE_EXIT 0" >> {log}'
        self.spawn(['sh', '-c', script])
        self.assertEqual(wait('--timeout', '10s', '--every', '1s', 'file', str(log), '^GATE_EXIT')[0], 0)

    def test_a_fifo_is_not_waited_on_forever(self):
        fifo = self.dir / 'pipe'
        os.mkfifo(fifo)
        start = time.monotonic()
        code, last, _ = wait('--timeout', '2s', '--every', '1s', 'file', str(fifo), 'x')
        self.assertEqual((code, last.split()[0]), (3, 'WAIT-TIMEOUT'))
        self.assertLess(time.monotonic() - start, 10)

    def test_a_signal_kills_the_test_in_flight(self):
        marker = self.dir / 'late'
        p = subprocess.Popen([sys.executable, '-I', str(SCRIPT), '--timeout', '1h', 'cmd', f'sleep 3; touch {marker}'],
                             stdout=subprocess.PIPE, text=True)
        self.procs.append(p)
        time.sleep(1)
        p.terminate()
        out = p.communicate(timeout=10)[0]
        self.assertEqual((p.returncode, out.split()[0]), (4, 'WAIT-DEAD'))
        time.sleep(4)
        self.assertFalse(marker.exists())

    def test_the_test_command_does_not_inherit_blocked_signals(self):
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), '--timeout', '4s', 'cmd', 'kill -TERM $$; sleep 1; exit 0'],
                             capture_output=True, text=True, timeout=30)
        # the TERM must kill the test (a failed test, so the wait runs out); a blocked mask would let it exit 0
        self.assertEqual((out.returncode, out.stdout.split()[0]), (3, 'WAIT-TIMEOUT'))

    def test_a_signal_ends_it_with_a_wait_line(self):
        p = subprocess.Popen([sys.executable, '-I', str(SCRIPT), '--timeout', '1h', 'cmd', 'false'], stdout=subprocess.PIPE,
                             text=True)
        self.procs.append(p)
        time.sleep(1)
        p.terminate()
        out = p.communicate(timeout=10)[0]
        self.assertEqual((p.returncode, out.split()[0]), (4, 'WAIT-DEAD'))

    def test_pid_zero_and_huge_pids_are_usage_errors(self):
        for args in (['pid', '0'], ['pid', '9' * 30], ['file', 'f', 'x', '--pid', '0'], ['pid', '\u0663']):
            self.assertEqual(wait(*args)[0], 2, args)


if __name__ == '__main__':
    unittest.main()
