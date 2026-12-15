#!/usr/bin/env python3
"""agent-wait: a wait that always ends, and says so when what it waits for can no longer happen."""
import os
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

    def test_cmd_done_when_the_test_passes(self):
        flag = self.dir / 'flag'
        self.spawn(['sh', '-c', f'sleep 1; touch {flag}'])
        self.assertEqual(wait('--every', '1s', 'cmd', f'test -e {flag}')[0], 0)

    def test_cmd_that_never_passes_times_out(self):
        self.assertEqual(wait('--timeout', '2s', '--every', '1s', 'cmd', 'false')[0], 3)

    def test_bad_arguments_exit_2_and_print_usage(self):
        for args in ([], ['pid'], ['pid', 'x'], ['file', 'only-one'], ['cmd'], ['nope'], ['--timeout', 'soon', 'cmd', 'true'],
                     ['--timeout', '13h', 'cmd', 'true'], ['--every'], ['file', 'f', '('], ['pid', '1']):
            code, _, err = wait(*args)
            self.assertEqual(code, 2, args)
            self.assertIn('agent-wait', err)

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
        wait('--timeout', '1s', '--every', '1s', 'cmd', f'(sleep 3; touch {marker}) & wait')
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
        p.communicate(timeout=10)
        time.sleep(4)
        self.assertFalse(marker.exists())

    def test_the_test_command_does_not_inherit_blocked_signals(self):
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), '--timeout', '4s', 'cmd', 'kill -TERM $$; sleep 1; exit 0'],
                             capture_output=True, text=True, timeout=30)
        self.assertNotIn('WAIT-DONE', out.stdout)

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
