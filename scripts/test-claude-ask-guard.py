#!/usr/bin/env python3
"""The Claude Code hook that denies AskUserQuestion, whose dialog freezes an unattended session (roles/claude/files)."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / 'roles/claude/files/claude-ask-guard.py'

# A question about a push the standing rules already cover, the kind that stalled a session for hours.
INCIDENT = {'questions': [{'question': 'Push, PR, merge?', 'header': 'Next step', 'multiSelect': False,
                           'options': [{'label': 'Push, PR, merge', 'description': 'Do all three'},
                                       {'label': 'Wait', 'description': 'Hold off'}]}]}


def run(raw):
    return subprocess.run([sys.executable, '-I', str(HOOK)], input=raw, capture_output=True, text=True)


def event(tool, tool_input=None):
    return json.dumps({'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': tool_input or {}})


class AskGuardTests(unittest.TestCase):
    def test_the_question_dialog_is_denied_with_what_to_do_instead(self):
        result = run(event('AskUserQuestion', INCIDENT))
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        output = json.loads(result.stdout)['hookSpecificOutput']
        self.assertEqual((output['hookEventName'], output['permissionDecision']), ('PreToolUse', 'deny'))
        reason = output['permissionDecisionReason']
        # the standing rules first, then the safe default, then the question as plain text, never waiting
        for words in ('standing rules', 'not a new approval', 'pending', 'plain-text', 'agent-handoff', 'Never wait'):
            self.assertIn(words, reason.replace('\n', ' '))

    def test_other_tools_and_bad_input_pass_untouched(self):
        for tool in ('Bash', 'Write', 'ExitPlanMode', 'SendMessage', 'askuserquestion'):
            self.assertEqual(run(event(tool)).stdout, '', tool)
        for raw in ('not json', '[]', '', '{"tool_input": {}}'):
            result = run(raw)
            self.assertEqual((result.returncode, result.stdout), (0, ''), raw)


if __name__ == '__main__':
    unittest.main()
