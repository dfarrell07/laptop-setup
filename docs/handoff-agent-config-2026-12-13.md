# Agent-config handoff, 2026-12-13

State of the agent-config work when its session paused for an agent account weekly limit (resets 2026-12-15 04:00 ET). Kept free of
host facts; the live handoff is the agent's own file (`agent-handoff path`). Delete this file once the items below are closed.
Until the reset, route reviews, audits and side work through `delegate` to other accounts; built-in subagents are refused.

## Landed and applied

No-sudo applies done on both machines (`make apply CHUNK=agents NOKEY=1 NOSUDO=1`, verify clean except the known Remote Control
WARN): the fleet to swarm rename (#498), the own-week-spent baseline rule (#506), the todo-here baseline rule (#511), and the macOS
agent-test fixes (#512).

## Held, and why

1. **Read-only GitHub review token** (branch `agents/gh-review-token`, not pushed as a PR). The `make gh-review-token` target stores a
   fine-grained token in the vault; the `agents` chunk writes it to a private file; the `swarm-gh` wrapper gives `gh` a per-call
   hosts file and an allowlisted environment and refuses write endpoints, `--web`, `$ENV`, other hosts and any flag not in a
   per-subcommand table. Three audit rounds found real bypasses, now fixed; round 4 was running when the session paused. It needs one
   more clean audit and a second model family before the PR; then add the `todo-here` steps for the owner (create the token, apply
   with a touch).
2. **One-way data rule wording** (branch `agents/delegate-content-rule`). The owner's rule: work may go to any account; personal
   content (personal, health) never goes to a work account; internal sensitive work data (non-public employer or customer
   material) stays off personal accounts. delegate enforces it with `--content personal|internal|open` (branch in review in the
   delegate repo). Do not land the wording before that flag is merged.
3. **Remove group routing** from agent-start, agent-getty, agent-manager, agent-swarm and the smoke test (branch `agents/remove-group`,
   builder running). `--group` stays accepted and ignored; new `--content` sets `DELEGATE_CONTENT`; the personal2 data rule is
   dropped by the owner's decision. Review the Chrome-start guard change closely: it must keep the rule that a real account is used
   only for matching content.

## Open owner questions

Who posts `/verified by CI` (recommended: the session that owns the branch); security reviews on own repos first (recommended: yes);
the Jira project mapping for the two review agents (recommended: yes); the monthly `claude:work` percentage for `delegate used`.

## Next

After the reset: read the round-4 audit, fix what it blocks, get the second-family audit, open and land the token PR; land the group
removal after delegate's `--content` merges; then the wording PR; apply on both machines and tell Mac Setup. Land with
`scripts/pr-land.py N`, gate one change at a time with `make gate` in the background.
