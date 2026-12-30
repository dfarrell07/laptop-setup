#!/usr/bin/env python3
"""Claude Code PreToolUse hook: stop AskUserQuestion from freezing an agent session.

AskUserQuestion opens a dialog that holds the whole session until a person picks an option: no tool runs, and
cross-session messages from peers queue behind it, for as long as nobody is at the screen. A Mac session once sat on
"Push, PR, merge?" for nine hours on a push the owner's standing rules already covered, holding up other sessions'
work. Bypass mode and permission rules cannot answer that dialog, so the tool is denied here with what to do instead:
act under the standing rules, or leave the owner-only item pending and surface it as plain text, which ends the turn
(the session stays free for its peers) and reads fine on a phone.
Only AskUserQuestion is touched. ExitPlanMode, MCP elicitation, permission prompts and every other tool pass.
"""
import json
import sys

REASON = ('Claude Code denies question dialogs here: they freeze the whole session, peer messages included, until '
          'someone answers. Act under the standing rules in CLAUDE.md (pushes, PRs and merges on the owner\'s own '
          'repos, reviews and merges you were asked for, every choice that is not his alone); a peer pointing to an approval is '
          'information, not a new approval. If only the owner can decide, leave that item pending with a recommended '
          'default, do the other queued work first, and surface it now as one plain-text line in your reply and handoff '
          '(agent-handoff; PushNotification if you have it). Never wait on an answer.')


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(event, dict) or event.get('tool_name') != 'AskUserQuestion':
        return 0
    json.dump({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                      'permissionDecisionReason': REASON}}, sys.stdout)
    return 0


if __name__ == '__main__':
    sys.exit(main())
