---
job: delegate
purpose: running delegate (kinds, content marks, built-in subagents) and reading the budget with tk
updated: 2026-12-30
---

# Delegate and budget

- Panels, reviews and side work go through delegate, which picks the account and the model: `delegate run --content open
  --kind review --prompt-file F`, then `delegate wait DIR` (`delegate --help`). `--kind`: `lookup` to find or summarize,
  `review` for a second opinion or a diff (the usual case), `audit` for a security review, hard debugging or release
  gating; it sets the model tier and the reasoning effort. `--diverse 3` makes a panel (one per model family); name
  `--target` only for a reason.
- Always pass `--content`, the one data rule (default `open`, or `$DELEGATE_CONTENT`; the old `--group` is accepted and
  ignored, so it protects nothing): `open` is public material, nearly all repository work, and runs on any account;
  `internal` is non-public work data and runs only on a work account; `personal` is personal material such as career,
  health or finance notes and never runs on a work account. Classify everything the child can see: the prompt, the
  snapshot of the current repository (tracked and untracked files, not ignored ones) and any folder you open to it
  (`--allow-read` or `--allow-write`, where delegate has them). The strictest class present wins: a repository holding
  any non-public work file is `internal`; personal material, including a private personal repository, is `personal`;
  public material mixed with either takes that class, and `personal` mixed with `internal` stays local. A named
  `--target` that breaks the mark exits 4: nothing runs.
- `delegate where` shows what this machine can use, `delegate models` the model each kind uses. Built-in subagents
  (`opus` for review) are for a single quick check, or when delegate exits 3 and its message says to use them (only for
  `open` content). A built-in subagent runs on your own account, so for `personal` or `internal` content first check
  that account fits the mark. Never route around delegate, which never picks the caller's own account. It paces other
  people's accounts and spends quota that would lapse: never ask the user about them or estimate their quota.
- `tk` (`delegate tokens`; `token-stats` is the same command) is the single source of truth for how much budget is left
  (owner, 2026-12-17). Before you say there is no capacity, park work on delegate, wait for a reset or fall back to a
  weaker model for budget reasons, run `tk` and go by it, not by a refusal, a nudge, `delegate budget` or a number you
  remember; name what `tk` showed. It answers how much is left only: routing is still decided by the delegate steer, the
  pace and lapse rules and delegate's own refusals, and it does not change delegate's content marks or when a built-in
  subagent is allowed, or grant any push, merge, spend or relaxed limit; the pace and lapse rules read their figure from
  it too. Use plain `tk` (cache-only); never `--fresh` or `--probe-shared` for this check, which make real requests. If
  `tk` is missing or errors, use `delegate budget` and say so. If `tk` and what you see disagree, that is a `tk` bug:
  report it with the exact commands and output (`agent-guide show report-problem`) and carry on.
