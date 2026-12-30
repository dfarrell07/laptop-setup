#!/usr/bin/env python3
"""The Claude Code hook that denies Bash commands which leave an agent with nothing to wake it (roles/claude/files)."""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / 'roles/claude/files/claude-background-guard.py'

# Gym Swim, 2026-12-15 (shortened): a run_in_background call whose launcher detached, then a waiter on a marker in a log
# that the second start had truncated.
DETACHED_GATE = '( gmake gate > gate.log 2>&1; echo "GATE_EXIT $?" >> gate.log ) > /dev/null 2>&1 &'
MARKER_WAITER = 'until grep -q GATE_EXIT gate.log; do sleep 5; done; gmake gate > gate2.log 2>&1'


def decide(command, background=False, tool='Bash', says=None):
    event = {'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': {'command': command}}
    if background:
        event['tool_input']['run_in_background'] = True
    result = subprocess.run([sys.executable, '-I', str(HOOK)], input=json.dumps(event), capture_output=True, text=True,
                            check=True)
    if not result.stdout:
        return 'pass'
    output = json.loads(result.stdout)['hookSpecificOutput']
    assert output['hookEventName'] == 'PreToolUse', output
    if says:
        assert says in output['permissionDecisionReason'], output
    return output['permissionDecision']


class DetachedBackgroundJobs(unittest.TestCase):
    def test_the_incident_launcher_is_denied(self):
        self.assertEqual(decide(DETACHED_GATE, True, says='remove the trailing `&`'), 'deny')

    def test_each_detaching_form_is_denied_in_a_background_call(self):
        for command in ('make gate &', 'make gate > log 2>&1 &', '(make gate; echo done) &', 'nohup make gate > log 2>&1',
                        'setsid make gate', 'make gate & disown', 'make gate &\n', 'cd x && make gate &',
                        'make a & make b &'):
            self.assertEqual(decide(command, True), 'deny', command)

    def test_a_background_call_that_is_the_job_passes(self):
        for command in ('make gate', 'make gate > gate.log 2>&1; echo "EXIT $?"', 'cd ~/x && make gate 2>&1 | tail -20',
                        'make a && make b', 'make gate >&2', 'make gate &> log', 'make gate 2>&1 |& tee log',
                        'python3 t.py < in.txt', 'gh pr checks 5 --watch || true'):
            self.assertEqual(decide(command, True), 'pass', command)

    def test_wait_must_follow_the_final_detached_launch(self):
        for command in ('wait; make gate &', 'a & wait; b &', 'make gate & wait-for-it', 'make gate & (wait)'):
            self.assertEqual(decide(command, True), 'deny', command)

    def test_parallel_parts_that_end_in_wait_pass(self):
        self.assertEqual(decide('make a & make b & wait', True), 'pass')
        self.assertEqual(decide('make a &\nmake b &\nwait $(jobs -p)', True), 'pass')
        for command in ('make a & wait; echo done', 'make a & wait "$!" 2>&1', 'make a & wait && echo ok'):
            self.assertEqual(decide(command, True), 'pass', command)

    def test_a_foreground_call_may_detach(self):
        # The Stop hook, not this one, covers a turn that ends with nothing to wake it.
        for command in ('tmux new -d make gate &', 'chrome-agents &', DETACHED_GATE):
            self.assertEqual(decide(command, False), 'pass', command)

    def test_quotes_comments_and_heredoc_bodies_are_not_commands(self):
        for command in ('echo "a & b"', "echo 'x &'", 'make gate # run it &', 'echo "nohup is not run"',
                        'python3 -I - <<\'EOF\'\nprint("a & b")\nEOF', 'cat <<-EOT\n\tnohup x &\n\tEOT\nmake gate',
                        'grep -c "&" file', 'cat <<< "a &"', 'git commit -m "Fix a & b"'):
            self.assertEqual(decide(command, True), 'pass', command)

    def test_the_text_after_a_heredoc_is_still_checked(self):
        self.assertEqual(decide('python3 -I - <<\'EOF\'\nprint(1)\nEOF\nmake gate &', True), 'deny')


class UnboundedWaitLoops(unittest.TestCase):
    def test_the_incident_waiter_is_denied_in_both_modes(self):
        for background in (True, False):
            self.assertEqual(decide(MARKER_WAITER, background, says='agent-wait'), 'deny')

    def test_each_unbounded_loop_shape_is_denied(self):
        for command in ('until [ -f done ]; do sleep 2; done', 'while true; do sleep 5; done; echo x',
                        'while ! grep -q OK log; do sleep 5; done', 'until gh pr view 5 | grep -q MERGED; do\n  sleep 60\ndone',
                        'while sleep 5; do :; done', 'x=1; while [ $x ]; do sleep 1; done'):
            self.assertEqual(decide(command, True), 'deny', command)

    def test_a_bounded_loop_passes(self):
        for command in ('end=$((SECONDS+2700)); until [ -f done ] || [ $SECONDS -ge $end ]; do sleep 5; done',
                        'timeout 30m sh -c "until [ -f done ]; do sleep 5; done"',
                        'dl=$(( $(date +%s) + 600 )); until [ -f d ]; do sleep 2; [ $(date +%s) -ge $dl ] && break; done',
                        'agent-wait --timeout 30m file gate.log "^GATE_EXIT" --pid 123'):
            self.assertEqual(decide(command, True), 'pass', command)

    def test_loops_without_sleep_and_other_commands_pass(self):
        for command in ('while read -r line; do echo "$line"; done < f', 'for i in 1 2 3; do sleep 1; done',
                        'until make -q; do make; done', 'sleep 5', 'echo until; echo sleep', 'echo "until x; do sleep 1; done"'):
            self.assertEqual(decide(command, True), 'pass', command)


class OtherEvents(unittest.TestCase):
    def test_other_tools_and_bad_input_pass(self):
        self.assertEqual(decide(DETACHED_GATE, True, tool='Monitor'), 'pass')
        for raw in ('', 'not json', '[]', '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": {"command": 3}}'):
            out = subprocess.run([sys.executable, '-I', str(HOOK)], input=raw, capture_output=True, text=True)
            self.assertEqual((out.returncode, out.stdout), (0, ''), raw)

    def test_background_is_only_true_for_the_boolean(self):
        event = {'tool_name': 'Bash', 'tool_input': {'command': 'make gate &', 'run_in_background': 'true'}}
        out = subprocess.run([sys.executable, '-I', str(HOOK)], input=json.dumps(event), capture_output=True, text=True)
        self.assertEqual(out.stdout, '')

class ReviewFixes(unittest.TestCase):
    def test_a_shell_c_wrapper_does_not_hide_the_detach_or_the_loop(self):
        self.assertEqual(decide("bash -c '( gmake gate > gate.log 2>&1 ) &'", True), 'deny')
        self.assertEqual(decide('sh -c "until grep -q X log; do sleep 1; done"'), 'deny')

    def test_a_deadline_word_in_a_string_or_comment_does_not_bound_a_loop(self):
        self.assertEqual(decide('echo "timeout noted"; until grep -q X log; do sleep 5; done'), 'deny')
        self.assertEqual(decide('until grep -q X log; do sleep 5; done # deadline later'), 'deny')

    def test_bounded_shapes_that_were_denied_pass(self):
        for command in ('x=$((7 & 3)); make gate', 'make gate $(echo a & echo b)',
                        'while kill -0 $PID; do sleep 5; done',
                        'while read l; do echo "$l"; done < list; sleep 5'):
            self.assertEqual(decide(command, True), 'pass', command)

    def test_break_is_not_a_deadline_and_a_deadline_must_be_in_the_loop(self):
        self.assertEqual(decide('while true; do grep -q MARK log && break; sleep 5; done'), 'deny')
        self.assertEqual(decide('timeout 5 true; while true; do sleep 1; done'), 'deny')
        self.assertEqual(decide('end=$((SECONDS+60)); until [ -f x ] || [ $SECONDS -ge $end ]; do sleep 1; done'), 'pass')

    def test_shell_c_script_is_masked_like_a_command(self):
        self.assertEqual(decide('bash -c \'curl "http://x/?a=1&b=2"\'', True), 'pass')
        self.assertEqual(decide('bash -c \'echo "until we sleep"\''), 'pass')
        self.assertEqual(decide("bash -c 'pkill -f gmake'"), 'deny')

    def test_quoted_comment_and_heredoc_mentions_of_sh_c_pass(self):
        for command in ('echo "sh -c \'pkill -f gate\'"', 'echo "sh -c \'while true; do sleep 1; done\'"',
                        "echo ok\n# example: bash -c 'pkill -f gate' is bad",
                        'cat <<EOF\nnote: use bash -c "pkill -f gate" carefully\nEOF'):
            self.assertEqual(decide(command), 'pass', command)
        self.assertEqual(decide('bash -c "echo \\"a & b\\""', True), 'pass')

    def test_a_deadline_elsewhere_does_not_excuse_a_shell_script_loop(self):
        for command in ("echo deadline; sh -c 'while true; do sleep 1; done'",
                        "timeout 5 true; sh -c 'while true; do sleep 1; done'"):
            self.assertEqual(decide(command), 'deny', command)
        self.assertEqual(decide("timeout 30m sh -c 'while true; do sleep 1; done'"), 'pass')

    def test_pkill_with_a_prefix_path_or_long_flag_is_denied(self):
        for command in ('sudo pkill -f gate', 'env X=1 pkill -f gate', '/usr/bin/pkill -f gate', 'pkill --full gate',
                        'sudo -u root pkill -f gate', 'nice -n 10 pkill -f gate'):
            self.assertEqual(decide(command), 'deny', command)

    def test_only_a_real_timeout_excuses_a_shell_script_loop(self):
        loop = "sh -c 'while true; do sleep 1; done'"
        self.assertEqual(decide('deadline=30 ' + loop), 'deny')
        self.assertEqual(decide('timeout 30s ' + loop), 'pass')
        self.assertEqual(decide('/usr/bin/timeout 30s ' + loop), 'pass')
        self.assertEqual(decide('timeout 30s 2>&1 ' + loop), 'pass')

    def test_pkill_check_is_linear_and_wrapper_aware(self):
        start = time.time()
        self.assertEqual(decide('command ' * 200 + 'true'), 'pass')
        self.assertEqual(decide('sudo ' * 100 + 'pkill -f gate'), 'deny')
        self.assertEqual(decide('FOO=1 BAR=2 pkill -9 -f gate'), 'deny')
        self.assertEqual(decide('pkill gate'), 'pass')
        self.assertEqual(decide('echo pkill -f gate'), 'pass')
        self.assertLess(time.time() - start, 3)

    def test_pkill_redirection_closed_descriptors_and_huge_input(self):
        self.assertEqual(decide('pkill -f>/dev/null gate'), 'deny')
        self.assertEqual(decide("timeout 1s 2>&- sh -c 'while true; do sleep 1; done'"), 'pass')
        start = time.time()
        self.assertEqual(decide('pkill ' * 10_000), 'pass')  # over the size cap: not judged
        self.assertEqual(decide('pkill ' * 2_000), 'pass')  # no -f
        self.assertEqual(decide('1' * 30_000 + " sh -c 'true'"), 'pass')
        self.assertLess(time.time() - start, 3)

    def test_an_escaped_newline_in_a_double_quoted_script_is_joined(self):
        self.assertEqual(decide('bash -c "while true; do \\\nsleep 1; done"'), 'deny')

    def test_wrapper_options_are_read_per_wrapper_and_redirections_skipped(self):
        loop = "sh -c 'while true; do sleep 1; done'"
        self.assertEqual(decide('env -i pkill -f gate'), 'deny')
        self.assertEqual(decide('sudo -n pkill -f gate'), 'deny')
        self.assertEqual(decide('exec -a timeout ' + loop), 'deny')
        self.assertEqual(decide('pkill gate >-f'), 'pass')
        self.assertEqual(decide('</dev/null timeout 1s ' + loop), 'pass')
        self.assertEqual(decide('2>/dev/null pkill -f gate'), 'deny')

    def test_ampersand_redirections_are_not_separators(self):
        self.assertEqual(decide("printf '%s\\n' &>log pkill -f gate"), 'pass')
        self.assertEqual(decide('pkill &>/dev/null -f gate'), 'deny')
        self.assertEqual(decide('pkill -f gate 2>&1'), 'deny')
        self.assertEqual(decide('env -S pkill -f gate'), 'deny')
        self.assertEqual(decide('true && pkill -f gate'), 'deny')

    def test_the_executable_decides_not_a_word_in_the_segment(self):
        loop = "sh -c 'while true; do sleep 1; done'"
        self.assertEqual(decide('env -u timeout ' + loop), 'deny')
        self.assertEqual(decide('nice -n 5 timeout 30s ' + loop), 'pass')
        self.assertEqual(decide("stdbuf -oL printf '%s\\n' pkill -f"), 'pass')
        self.assertEqual(decide('true; sudo -u root pkill -f gate'), 'deny')
        self.assertEqual(decide('pkill gate; pkill -f gate'), 'deny')

    def test_a_dollar_escape_in_a_double_quoted_script_is_undone(self):
        self.assertEqual(decide('bash -c "while (( \\$SECONDS < 2 )); do sleep 1; done"'), 'pass')

    def test_nested_parentheses_in_arithmetic_do_not_look_like_a_detach(self):
        self.assertEqual(decide('x=$(( (7) & 3 )); make gate', True), 'pass')

    def test_a_loop_with_a_file_named_done_is_still_a_loop(self):
        self.assertEqual(decide('until [ -f done ]; do sleep 2; done'), 'deny')

    def test_pkill_f_is_denied_and_plain_kill_passes(self):
        self.assertEqual(decide("pkill -f 'gmake gate'", says='TaskStop'), 'deny')
        self.assertEqual(decide('pkill -9 -f gmake'), 'deny')
        self.assertEqual(decide('kill 1234'), 'pass')
        self.assertEqual(decide('echo "pkill -f x"'), 'pass')


if __name__ == '__main__':
    unittest.main()
