# Agent configuration and context

Audit of the `claude` and `codex` roles, the dotfiles launchers and the repository's own agent instructions,
checked against a source laptop that still uses hand-written alias launchers (November 2026). Host specifics
stay private; what the automation does is in the roles and [migration-checklist.md](migration-checklist.md) § 4.

## One source, every agent

| What | Source | Reaches | On change |
| --- | --- | --- | --- |
| Working agreements | `agent-baseline.md` (common), `claude-instructions.md` (claude) | every instruction file | hourly from `main` |
| Job guides, read on demand | `roles/claude/files/agent-guides/` | every agent's shell, `agent-guide show NAME` | each agents apply |
| Skills | the `claude-skills` plugin | every Claude home | `autoUpdate`, each session; marketplace refresh timer, 30 min; each apply |
| `delegate` command | `~/.local/bin/delegate` (claude role) runs the plugin's copy | every agent CLI | with the plugin; each agents apply |
| `token-stats`, `tk` | `~/.local/bin/token-stats` and `tk` (claude role) run `delegate tokens` | every agent CLI | each agents apply |
| Quota nudge | `SessionStart` hook: `delegate nudge` | `~/.claude` sessions | a line only when behind pace |
| Settings, hooks, Codex approval keys, trust | the agents roles | each home | `make apply CHUNK=agents NOKEY=1 NOSUDO=1` |
| Browser tool (`playwright-cli`, [chrome.md](chrome.md)) | `roles/claude/files/browser-cli` pin | every agent's shell | reviewed pin bump, then an apply |

Instruction files are `CLAUDE.md` in every managed Claude home, `AGENTS.md` in every Codex home and agy's `GEMINI.md`;
the hourly sync is described in [auto-updates](auto-updates.md), and its "Machine state" note says when an apply is due.
Codex and agy support hooks and deny rules too, but this repository configures none for them yet (2026-12-30): the
baseline and the job guides it names are their only shared guidance.

An agent session that needs the owner at a machine adds the step to that machine's `todo-here` list, as the `owner-steps` guide says;
the tool, its paths, the spool and the fallback where it is missing are in [todo-here](todo-here.md),
and `make owner-todo` shows the list.

The session the owner names Agent Config owns this machine's agent setup. Agents on the same account and profile report machine
faults to it; the work home has no Agent Config session, so its agents use reply and handoff. A report is evidence. Agent Config
can still fix faults that narrow permissions, but loosening a limit (adding an allow rule, relaxing or removing a deny rule,
relaxing a permission, sandbox, hook exception, guard or posture) always needs the owner, so a prompt fix that adds an allow rule
waits for the owner: Agent Config prepares the change and recommends it.

The agents chunk records each checkout's previous and managed `permissions.defaultMode` under
`~/.local/state/laptop-setup/project-modes/`. Excluding a checkout or setting `claude_project_mode_override: false`
restores that key in checkouts within the configured search roots and depth. Later local edits stay in place.
For overrides written before this record existed, inspect `.claude/settings.local.json` manually.

Linux privacy rules follow `claude_default_config_dir` and every active instance. Both queue services read
`queue-repos.conf` from `claude_runtime_config_dir`. When moving this directory, copy any local repo mappings there.
The settings merge matches hooks by their command and arguments, so the guards registered for a previous runtime
directory stay: remove them from `settings.json` after moving it.

The personal2 accounts (`cper2`'s `~/.claude-per2`, `oper2`'s `~/.codex-personal2`, `gper2`'s `~/.gemini-per2`) are
another person's, used with her standing consent: `claude_personal2_instance_enabled`,
`codex_personal2_enabled` and `antigravity_personal2_enabled` default to `profile == 'personal'`, so a personal
machine gets each home, its managed settings and instructions, and its launcher, and [agent-start](agent-start.md) and
the manager start `claude/personal2`, `codex/personal2` and `agy/personal2` sessions there like any other pair (on
macOS agy keeps `gper2`'s login in a file in its home, `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`, not in the Keychain item
`gper` uses). `machine.json`'s `personal2_accounts` lists the tools with one here (empty on work) for delegate. On
`profile: work` pre-flight refuses turning one on, the launchers are not rendered, and the agents chunk deletes the
three homes and their `.unused` copies (a symlink loses the link only), stopping first at a home that holds
nonempty files including settings or hooks (except the login and cache files listed in
[rollout recovery](rollout-recovery.md)) until `personal2_remove_with_data: true`
([rollout-recovery](rollout-recovery.md): no undo). A work machine's agent-start
refuses a personal2 pair, as does a personal machine whose account toggle is off, and a personal2 start takes only
data `data-group` confirms as personal ([agent-start](agent-start.md) § "Refusals"). The Claude settings policy of every
other Claude account keeps denying the three paths everywhere, so those sessions' tools never read them; a
`claude/personal2` session has its own home's policy, which denies the other homes but not its own, and Codex and agy
sessions have no deny list at all (their baseline instructions are guidance only).
Smoke check `personal2-homes` checks both directions.

## Findings

1. **Alias-era homes mix accounts.** Aliases that point `cwork` and `cper` at the same `~/.claude` leave work
   plugins enabled and work-repo memory in the personal home, so every personal session lists the work skills.
   The roles fix this with `~/.claude-work`, but restored state is not split for you.
2. **Project memory will not be found after migration.** Memory is keyed by absolute repository path, and repos
   now clone under `git_repos_base_dir` (`~/src/<owner>/<repo>`), into a different home for work.
3. **`cper` stops reading `~/.claude.json`.** The managed launchers always export `CLAUDE_CONFIG_DIR`, and
   Claude then keeps account state in `$CLAUDE_CONFIG_DIR/.claude.json`. User-scope MCP servers and project trust
   restored to `~/.claude.json` do not apply to `cper`.
4. **The managed `CLAUDE.md`, `AGENTS.md` and `GEMINI.md` replace hand-written global instructions.** A rule that
   lives only there is lost on the first agents run. On the source laptop that is the scratch half of the `rm`
   rule (cleanup under `/tmp/claude-<uid>/`); the literal-path half is now managed. Scratch is now aged
   automatically (see Agent temp space), so no `rm` allow rule is managed; the source laptop's hand-written global
   `CLAUDE.md` still names `/tmp/claude-<uid>/` for cleanup: point it at `~/tmp/t` or drop that rule.
5. **`--plugin-dir .` loaded every start directory as a plugin while adding almost no context.** No manifest is
   needed: `skills/`, `commands/`, `agents/`, `hooks/hooks.json`, `.mcp.json`, `monitors/` and `bin/` (put on
   the Bash PATH) all load, and a same-named installed plugin is silently replaced. Measured below. Done: the
   launchers dropped it and pass `--plugin-dir` only inside listed plugin repositories.
6. **This repository's `CLAUDE.md` is mostly loaded for nothing.** About 6.3 KB of its 17.5 KB is
   first-provision material that agents never act on: "First time on a new machine" (4.3 KB), "USBGuard first
   provision", "Internal SSH git hosts" and the Codex pin-bump procedure. Make, `preflight.sh`, `vault-init.sh`
   and `setup-yubikeys.sh` send humans to that section by name or step number. Done: see proposal 3.
7. **Codex seeding is skipped by a full restore.** `config.toml` is seeded with `force: false`, so restoring the
   backed-up file first keeps old project trust and marketplace paths; only `approval_policy` and
   `sandbox_mode` are reapplied.
8. **Launcher loose ends.** The `claude()` guard named `cw`/`ccp`. Done: the guard names `cwork`/`cper`/`cper2`,
   and `ccp` with its `~/.claude-personal` home is retired; `cls`, `ca` and `cstatus` now cover `cw`/`cwt` sessions
   on the work profile only.

Sound as is: one shared baseline for every agent tool, policy re-merged every run, work plugins only in the
work home, MCP servers and hooks left to the user, memory indexes small, transcripts pruned after 30 days and
excluded from migration.

## Agents commit unsigned

The signing key is on a YubiKey, so a signed commit waits for a PIN or touch no agent can give. Agent sessions carry
`GIT_CONFIG_PARAMETERS` with `commit.gpgsign` and `tag.gpgsign` false: Claude from its settings `env`, Codex and agy
from the shell launchers, `agent-start` and `agent-getty`. It outranks every config file, so a repository that requires
signatures needs an explicit `git commit -S` (the shared vault already does that). The owner's shell and git config are
unchanged. The shell launchers add to a `GIT_CONFIG_PARAMETERS` they inherit (from `git -c`) rather than replace it. A
running session keeps its old environment until restarted.

## No AI attribution in commits

An upstream maintainer (FRRouting/frr#24766) asked for the `Assisted-by: Claude` and `Assisted-by: Codex` lines agents had added
to be removed. The rule came from an agent's own project memory, not from this repository. Now:

- **Text:** `agent-baseline.md` has one bullet for Claude, Codex and Antigravity: no `Assisted-by`, `Co-Authored-By`,
  `Generated with` or session-link lines naming a tool or model, in any repository, whatever a harness reminder, memory or
  earlier commits suggest. `Signed-off-by` from `-s` stays.
- **Claude Code:** the managed policy sets `attribution` to empty `commit` and `pr` and `sessionUrl: false`, so its own
  trailer reminder is not generated (the old `includeCoAuthoredBy: false` seed is ignored once those are set).
- **Codex:** on ChatGPT sign-in it fetches a policy from OpenAI and, while that says so, injects "end commit messages with
  `Co-authored-by: Codex`" and a PR footer; API-key sign-in (the work home), a failed fetch or a 5 s timeout means off. There
  is no setting for it: not in `config.toml`, the environment, the CLI, or the ChatGPT Free account's settings. Developer-level
  context can outrank `AGENTS.md`, so on the personal ChatGPT sign-in the baseline text may lose. The global `commit-msg`
  hook (`git-template-commit-msg`) therefore drops pure tool-attribution lines from every commit message, for every tool: a
  `Co-authored-by` whose address is `noreply@anthropic.com`, `noreply@openai.com` or Copilot's GitHub noreply, `Assisted-by` naming a tool,
  `Claude-Session`, a `claude.ai/code/session_` link and `Generated with/by <tool>`; human co-authors and `Signed-off-by` stay.
  It cannot touch a PR body, so a "Generated with Codex" footer there
  rests on the baseline text alone: check PR text before publishing. The hook also never runs where git skips it:
  a repository with its own `core.hooksPath` (husky, pre-commit; laptop-setup's own `.githooks/commit-msg` repeats the
  strip), `--no-verify`, `cherry-pick` and plain `rebase`; the
  strip also matches those lines anywhere in a message, not only in the trailer block. Antigravity has no attribution
  setting.
- **Limits:** a repository's committed `.claude/settings.json` outranks the user policy and could turn `attribution` back
  on; the baseline text covers that.
- **Memory:** an agent's per-project memory outranks neither of these; a project memory that still asks for trailers is wrong
  and gets deleted.

Prompts of every kind, including the OS-level ones on macOS, are classed and fixed at their roots in
[prompt-free-agents.md](prompt-free-agents.md).

## Deferred changes

A small fix on one of the owner's PRs is often held because pushing now would reset an approval (`lgtm`, a review): it
is folded in the next time that PR has to be repushed anyway. The list of such fixes outlives any session: one plain
file per machine, `~/.local/state/agent-deferred.txt`, outside every repository, one line per item:
`DATE | OWNER/REPO#N | CHANGE | WHERE` (WHERE: branch, sha, worktree and machine, wherever the commit lives).
`agent-deferred` (deployed by the claude role to `~/.local/bin`, on PATH for every agent CLI) is the one writer:
`add`, `done` and `list`, with a lock so parallel sessions cannot lose a line; reading it is a plain `cat`. The baseline
tells agents to run `list` before any push or rebase of a PR, to fold the lines in when the push goes ahead anyway,
and to `add` a line, not ask the owner, when a fix has to wait. The file is not synced between machines (the commit
it points to lives on one, and drive sync is off on work machines, `docs/drive-sync.md`): the baseline has an agent ask the other
machine's session when a PR's work came from there. Tested in `scripts/test-agent-deferred.py`.

## Steps only the owner can do

An agent on any account that needs a root password, a YubiKey touch, a browser login, a reboot or the owner at the keyboard
adds an item with `todo-here add` (deployed by the claude role beside `agent-handoff` and `agent-deferred`; a copy other
accounts can run lives in `/Users/Shared/todo-here-bin` on macOS and `/usr/local/bin` on Linux) instead of asking in chat, and
clears it once the owner has done it. The list is per machine, in a sticky shared spool, and shown by `make owner-todo`.
Commands, safety model and limits: [todo-here.md](todo-here.md). Tested in `scripts/test-todo-here.py`.

What waits for the owner's decision or review (as opposed to a step only he can do) goes on the review list with `agent-review add`:
items are events in the shared notes store, ranked on read. Commands, item fields and limits: [agent-review.md](agent-review.md).
Tested in `scripts/test-agent-review.py`.

## Waiting

An agent that ends its turn on a background job is woken only when the harness reports a job it tracks as ended.
Gym Swim idled 30 minutes on 2026-12-15 on both ways that fail:

- **A launcher that detaches.** `( gmake gate > gate.log; echo "GATE_EXIT $?" >> gate.log ) > /dev/null 2>&1 &` inside a
  `run_in_background` call ends at once, and the harness reports "completed, exit 0" for the launcher shell: it reads like the
  job finishing. The real job runs on, and nothing reports its end. The call itself is the job: drop the `&`.
- **A waiter on a marker that can never come.** `until grep -q GATE_EXIT gate.log; do sleep 5; done` waits forever when a
  second start truncated `gate.log`, the producer died or the pattern is wrong; no notice ever arrives.

Three pieces, none of which needs anything from the agent but the habit:

- **`background-guard.py`** (PreToolUse hook on Bash, `roles/claude/files/claude-background-guard.py`): denies a detaching `&`,
  `nohup`, `setsid` or `disown` in a `run_in_background` call (a command that ends in `wait` passes), and any `until`/`while` loop
  with `sleep` and no deadline (`timeout`, `SECONDS`, `date +%s`, `deadline` or `kill -0`, inside the loop itself). Each denial
  names the rewrite. A detached job in a foreground call is not denied; the Stop hook covers it. It catches an honest
  agent's accident, not a determined bypass (`env -S 'pkill -f x'`, a loop inside `$(...)` in double quotes, and a command over
  20,000 characters pass).
- **`agent-wait`** (`~/.local/bin`, `roles/claude/files/agent-wait.py`):
  `agent-wait [--timeout 45m] [--every 5s] pid P... | file PATH REGEX [--pid P] | cmd 'TEST' | pr N [--repo OWNER/NAME]`, run as
  the background job. It always ends: `WAIT-DONE`, `WAIT-TIMEOUT` (exit 3, at most 12h), or `WAIT-DEAD` (exit 4: the producer
  `--pid` exited without its marker). A `cmd` test that fails and does not parse (`sh -n`, checked once after the
  first failed try) is a usage error (exit 2), not a wait to the deadline. A log that is truncated or replaced is read again from the
  start. `pr` is the CI watcher:
  done when the PR is merged or every check passed; dead at the first failed check, when the PR conflicts with its base (CI
  never starts), when it is closed, when no check appears within 10 minutes, or when `gh` fails 5 times in a row.
  Done means every check the PR head reports has passed and its merge state is known: a draft with passing checks counts, and a
  required job not yet created (a late workflow, a merge queue) is not seen, so start it once CI has started; any failed check, even
  an optional one, ends the watch.
- **Stop hook** (`agent-handoff stop`): for a named session, sends it back once per 15 minutes when its last message promises to
  continue ("once the gate is green I will push", "waiting on CI") and no background task or cron is left, or when every running
  shell task is a loop with no deadline. A promise to wait for the user does not count. A Claude Code that does not report
  `background_tasks` and `session_crons` is never held for that. Separately, whatever runs, a named session whose handoff has a
  `Standing:` line and whose last 700 characters hold for the owner ("held for your OK", "waiting on your call", "want me to push?")
  without naming there an owner-only trigger or a step costly to undo (touch, root password, login, credentials, money, a message
  sent as him, a push to an open PR, a force-push or delete, a repository rule that keeps it with him) is sent back once per 10
  minutes, never twice in one turn, to act on its standing authority. Reasons that fire together go back in one message.
- **StopFailure hook** (`agent-handoff stop-failure`): a turn that ended on an API error (`rate_limit`, `authentication_failed`,
  `billing_error`, `server_error` ...) leaves one record per session in `~/.local/state/agent-handoff/stop-failures/` (the closed error
  kind, the session's name and folder, the time; never the error's own text, which can echo prompts or secrets; a record older than 2
  days is removed at the next failure) and is mirrored to the notes store as a `handoff`-area item with id
  `<machine>:stop-failure:<hash>` (no `text` key), for the manager to read; an unchanged failure (the same error, folder and session name)
  is mirrored once an hour, a changed one at once, and nothing marks a recovery, so judge staleness from `at`. It answers nothing,
  retries nothing, resumes nothing and changes no permission: a rate-limited session stays as it is until its limit resets or
  someone acts. Work sessions are not mirrored (the record has `work: true`, and the copy refuses it).
The guard reads command text only: a loop or detach inside a script the command runs (`./watch.sh &`) is invisible to it, and it
also denies `pkill -f` (it kills your own watchers and other sessions' jobs; stop a job with TaskStop or its pid). `agent-wait file`
searches the last 4 MB of a regular file on every try, so a truncated or replaced log is no problem, but an old marker in the same
file matches at once: wait on a fresh log or give `--pid`. A tracked job that hangs has no deadline of its own: start it under
`timeout` when it can hang.

Waits cost no tokens while the job runs; the cost is the wake-up that rereads the context, so use one watcher per job. For a wait
longer than 12 hours or a scheduled check, use `CronCreate` (30 minutes or more out) or the delegate-cron catalog. A peer's
message wakes an idle session by itself, so no watcher is needed for one. Tests: `scripts/test-agent-wait.py`,
`scripts/test-claude-background-guard.py`, and the idle-hold tests in `scripts/test-agent-handoff.py`.

## Heavy jobs

`make gate`, `make test-scripts`, molecule and VM tests start through `scripts/machine-lock.py`: one at a time per user, not
while memory is short, each in a systemd user scope with memory caps (limits and switches in the script's docstring). The
claude role installs the same script as `~/.local/bin/heavy-wait` for every other heavy job (lab runs, big builds and test
suites): `heavy-wait && CMD` does the memory check alone, and under that name it runs no command, so deny rules and command
guards still see CMD. Jobs started together can all pass it before any has grown. Containers and VMs a job starts have cgroups
of their own, which no cap here covers. macOS has the check (the kernel's pressure level) and no caps.
Gate etiquette (2026-12-25): the PR's checks run the same suites, so run the focused tests and `make lint` before a push and
let the checks do the rest; a full `make gate` is for a batch of branches in one throwaway branch, not one per PR (CLAUDE.md,
Testing and CI).

## Shared notes

`agent-notes` writes and reads the signed, encrypted notes shared between machines (review items, session handoffs); deployed by the
claude role beside `agent-handoff`. Commands, note format and limits: [agent-notes.md](agent-notes.md);
per-machine setup and the identity decision: [agent-notes-setup.md](agent-notes-setup.md). `agent-notes sync` runs
from a user timer (`agent-notes-sync.timer`, every 10 minutes) and after an `append`.

## Job guides

The owner's standing guidance for one kind of job, and the working rules only that job needs, live in one short file per job in `roles/claude/files/agent-guides/`
(`review-comments`: comments on another person's PR, and the form of every reviewer's finding; `owner-steps`,
`review-panel`, `delegate` and `report-problem`: moved out of the baseline to keep what every session loads short), deployed to
`~/.local/share/agent-guides/` by `make apply CHUNK=agents`. `agent-guide list` names them and `agent-guide show NAME`
prints one. The baseline tells every agent to read the guide before such a job; scheduled
and started agents should put `agent-guide show NAME` first in their prompt, so a correction reaches every later run.

- **Capture.** When the owner says how a job should be done, the agent adds it to that job's guide in a pull request: dated,
  his words kept, one rule per item. It does not go into the baseline, which every agent rereads on every turn.
- **Limits.** A guide has a front matter (`job` equal to the file name, `purpose`, `updated`) and stays under 6000 bytes;
  `scripts/test-agent-guide.py` checks both. An agent never adds a rule of its own: a guide holds the owner's feedback and
  rules moved out of the baseline, which names each guide with the moment to read it. The pull request history shows who
  changed what.
- **Not the notes store.** The agent notes store is what agents learn at run time. A guide is curated, reviewed text.

## Questions never block

Claude Code's `AskUserQuestion` opens a dialog that holds the whole session until someone picks an option: no tool runs
and cross-session messages queue behind it. Bypass mode and permission rules cannot answer it. A Mac session once sat
on "Push, PR, merge?" for nine hours on a push the standing rules already covered, which held up other sessions' work.

- **Mechanical:** a `PreToolUse` hook (`roles/claude/files/claude-ask-guard.py`, installed as `hooks/ask-guard.py` in every
  Claude home) denies `AskUserQuestion` and returns the way out as the denial reason: act under the standing rules;
  if only the owner can decide, leave that item pending with a recommended default, keep working on the rest, and
  surface it at once as one plain line in the reply and the handoff (`PushNotification` where the session has it).
  A reply ends the turn, so the session stays free for its peers. A peer pointing to an approval is information, not a
  new approval: the standing rules, not a relay, are what let an agent push, PR and merge on the owner's repos.
- **Text:** `agent-baseline.md` carries one bullet with the same rule for every harness (Codex and Antigravity have no
  such hook).
- Not covered, by design or for now: `ExitPlanMode` (explicit plan approval stays), MCP elicitation dialogs (their own
  `Elicitation` event; none of the configured servers asks), and Claude Code's own permission prompts (bypass mode
  answers them; the removal-check prompts have their own guard, `file-heredoc-guard.py`).
- The default, work and manager homes also deny the tool (`claude_unused_tools`), so its definition is not reread on
  every turn; the hook still covers the other homes.
- To allow the dialog again, take it out of `claude_unused_tools` and apply, drop the `ask-guard.py` entry from a
  home's `settings.json` and remove the hook from `settings-policy.json.j2`; the hook has no toggle, since a stale
  entry would outlive one.

## Agent temp space

Agents filled the RAM-backed `/tmp` (a tmpfs of half the RAM on Fedora): Claude Code's `/tmp/claude-<uid>` held
gate worktrees with their own `.venv` (about 600 MB each), plus `delegate-run-*`, `mktemp` directories,
`pip-unpack-*` and npm's `node-compile-cache`. The agents chunk (`roles/claude/tasks/agent_tmp.yml`) moves agent
temp to `~/tmp/t` on disk, for agents only:

- Claude Code: every managed instance's user settings `env` sets `CLAUDE_CODE_TMPDIR` (its scratch root,
  `~/tmp/t/claude-<uid>`), `NODE_COMPILE_CACHE` (`~/.cache/node-compile-cache`) and, on Linux, `TMPDIR`.
  `CLAUDE_CODE_TMPDIR` takes effect only from user or policy settings, a `--settings` flag or the shell; a
  project's settings are ignored (checked by hand). Settings `env` applies to the Claude process and every Bash
  command it runs (`mktemp`, Python `tempfile`, pip, npm, Codex started by a skill), however Claude was launched:
  launchers, agent-getty, the queue, the desktop app. Running sessions keep the old values until restarted.
- The root stays short because Claude Code is reported to put sandboxed commands' temp files back in `/tmp` when
  `<root>/claude-<uid>` exceeds 44 bytes (unverified; the role asserts the limit). With `claude_sandbox_enabled`,
  the sandbox mounts `TMPDIR` read-only on Fedora with or without this change.
- `owork`, `oper`, `gper` and `gper2` export `TMPDIR` for the agent they start (Linux), `agent-getty@.service`
  sets it for its pairs, and `agent-start` for the sessions it starts.
- Unchanged: owner shells, browsers and the session (no `environment.d` entry), make targets and Ansible
  (`scripts/verify-ansible-args.sh` unsets `TMPDIR` on purpose and `ansible.cfg` pins its temp to `/tmp`), and the
  queue poller's own files (`PrivateTmp`). On macOS `TMPDIR` is left alone: the per-user one is on disk already, and
  `~/.zshenv` finds the podman machine's API socket through it; only Claude's scratch moves out of `/tmp`.
- Secrets: this repository's scripts that put secret or vault-derived data in a temp file use `/run/user/<uid>`
  (tmpfs) on Linux and the per-user temp directory on macOS, never `$TMPDIR` (`scripts/test-agent-tmp.py` guards
  against a bare `mktemp` there). Other tools agents run keep using `$TMPDIR`: their secret-ish temp files (a
  credential helper's scratch, a decrypted copy) now sit on the LUKS-encrypted disk for up to 7 days instead of in
  RAM until reboot.
- Cleanup: disk is not cleared at boot. `~/.local/bin/agent-tmp-clean`, daily from `agent-tmp-clean.timer` (Linux)
  or the LaunchAgent `com.laptop-setup.agent-tmp-clean` (macOS), removes whole units: each top-level entry of
  `~/tmp/t`, and in Claude's own tree (exactly `claude-<uid>`) each `<project>/<session>` directory. A unit goes only
  when nothing in it has an mtime or ctime within 7 days and it is not in use: no running process has its working
  directory in it, below it or between it and the root (Claude works in its project directory), and it is not the
  directory of a live Claude session (`~/.claude*/sessions/<pid>.json` with a live pid and, on Linux, a matching
  `procStart`), however idle. A unit that is a mount point or on another device is never touched; removal stays on
  one file system and never follows a link, and the root stays. A failed removal makes the run exit 1 (the timer
  shows it failed). `~/.config/user-tmpfiles.d/agent-tmp.conf` (`d ~/tmp/t 0700 - - -`) only creates the root at
  login. Trade-off: a unit nobody has changed for 7 days goes even if a long-lived session that is not Claude's
  means to return to it. Worktrees made directly under `~/tmp` are not aged. A scratch worktree aged out stays
  registered in its main repository until `git worktree prune` there (`git worktree list` shows it as prunable).
- The same run ages Claude Code's own tree in the shared `/tmp` (`--claude-only /tmp`, after
  `_claude_agent_tmp_shared_days`, 2): sessions started before the move, or without `CLAUDE_CODE_TMPDIR`, still put
  their scratch in `/tmp/claude-<uid>`; sessions from before the move once left gate worktrees there that used 90% of
  the tmpfs's 1M inodes at 39% of its space. Only that tree, owned by the user and not a link,
  is touched, with the same rules: session directories go whole, never a live session's. The rest of `/tmp` is left
  to systemd-tmpfiles (`q /tmp ... 10d`) and to reboots; the tmpfs size and inode cap stay as systemd sets them
  (half the RAM, 1M inodes), since tmpfs inodes are kernel memory outside the size limit and a fuller `/tmp` means a
  leak to fix, not a limit to raise.
- Agents leave scratch there and delete only their own, by literal absolute path (the shared baseline says so); no
  `rm` allow rule is managed: settings rules apply in every permission mode, and a trailing `*` matches further
  arguments too.
- `make smoke-test` reports `agent-tmp`: WARN when the root holds over 20 GB or over 10% of the free space on its
  file system, when `/tmp` is over 80% used, of space or inodes (Linux), or when the tmpfiles rule, the timer or the
  LaunchAgent is missing.
- Orphaned agent processes: `agent-tmp-clean` removes files only. A job whose session ended can live on (a 2026-12-25
  sampling script had run 9.6 days at 5.4 GB). `~/.local/bin/agent-orphan-reap`, every 30 minutes from
  `agent-orphan-reap.timer` (Linux), ends a process only when all hold: it is the user's, its parent is pid 1 or the
  user's own `systemd`, its working directory is inside the agent temp root, it is at least 3 days old and holds at least
  2 GB resident, and it is not a VM, browser or agent (qemu, podman, conmon, crun, runc, chrome, firefox, libvirt, virtqemud,
  krunkit, gvproxy, chromium, claude, codex, agy, node; names match by prefix, so any Node job is kept), none of its
  descendants is one, and neither its working directory nor a descendant's has a file `.keep-running` (create one for a job
  meant to run for days). It refuses a `--root` that is not a directory below the home. It sends SIGTERM to it
  and its descendants, waits 10 s, then SIGKILL to those whose start time is unchanged and whose family is still not
  protected (read again before each signal; it can exec into an agent). It logs the name, size, age and folder, never the
  command line (it can hold a token), to `~/.local/state/laptop-setup/orphan-reap.log`; `--dry-run` only prints. Tune with
  `--min-age-days`, `--min-rss-mb`, `--root`.
  `make smoke-test` reports `agent-tmp` WARN when the timer is not active, and `shared-memory` WARN when Shmem is
  over 16 GB, naming the biggest qemu process: a podman machine's memory backend counts as Shmem and does not show
  in `df` of any tmpfs (`podman machine set --memory` sizes it).
- Agent file modes: `agent-start` and `agent-getty` keep umask 077 for their own logs and state, but the harness they
  start (a started session, a getty daemon and the sessions it starts) runs under 022 where no one else can enter
  `$HOME` (no access for others, and for the group only when it is the user's own private group; a symlinked `$HOME`
  is judged by its target; a Linux ACL on the home, or on macOS an ACL with an allow entry, counts as open), else under 077.
  Worktrees under `~/src` are then readable by peers and container builds, as for the shells (`zshrc`).
  On macOS the home is 755, so Mac agents stay at 077: intended, because there another local user could enter the home. To get
  022 there, tighten the home (`chmod 710 ~` passes the rule, but check what needs the open home first) or change `agent_umask`
  in `agent-start.j2` and `agent-getty.j2`. A getty daemon or tmux server already running keeps its old umask (a pane takes the
  server's umask, not the client's; agent-start's own server is unaffected, since its harness sets the umask at launch), so
  after `make apply CHUNK=agents` restart the `agent-getty@` units at an idle point, one at a time; agent-start sessions
  already running keep 077 until they end.

## Delegate budget log

The agents chunk (`roles/claude/tasks/delegate_budget.yml`) keeps a running record of how much agent quota is left, to
see the pace over days: `~/.local/bin/delegate-budget-log`, every 3 hours (`_claude_delegate_budget_hours`) from
`delegate-budget-log.timer` (Linux, 5 minutes after boot and 3 hours after each run, counted in awake time) or the LaunchAgent
`com.laptop-setup.delegate-budget-log` (macOS, `StartInterval`; a run missed in sleep starts at wake), appends one line to
`~/.local/state/delegate/budget.log` (directory 0700, file 0600):

```text
2026-12-10T05:38:15Z claude:personal=ok,p1.05,77% agy:personal=blocked,0% claude:work=metered
```

- The call carries `DELEGATE_SCHEDULED=1`, as every timer call of delegate does: delegate then leaves another person's accounts out, so the
  log has rows for the owner's own accounts only.
- Per target: verdict, the pace (`p1.05`, when delegate gives one) and the lowest pool left in percent. Run now:
  `systemctl --user start delegate-budget-log`.
- One `delegate budget --json` call per run, never `--fresh` and no other probe of any account (like any budget call, it may kick an
  unstarted agy weekly pool with one short run, 15-minute cooldown). It is cheap but not
  free: delegate's cache lasts 300 s, so each run makes one real read per account that is not shared (a haiku probe for
  Claude, the codex app-server, agy's usage call), 8 a day each at 3 hours. Only the fields above are read from the
  reply, so nothing else it holds (a token, were one ever there) reaches the log.
- A failed call logs `error: <short reason>` and exits 1 (the timer shows failed); `delegate not found` appears on a
  machine without the wrapper. delegate exits 1 when a target's verdict is an error but still prints everything: that
  run is logged in full with `rc=1` at the end, and still exits 1. A hung call is killed with its probes after 3
  minutes (the unit's own limit is 5). Runs take turns on `budget.log.lock` beside the log.
- Rotation is in the script: past 200 KB the oldest lines go until at most 100 KB remain, so the log never grows past
  200 KB.
- `make smoke-test` reports `delegate-budget-log`: WARN when the runner is missing or the timer or LaunchAgent is not
  active. Tests: `scripts/test-delegate-budget-log.py` (a fake `delegate` on `PATH`).

## Delegate lapse burner

Off by default since 2026-12-16 (`claude_lapse_burner_enabled: false` in the role defaults; a re-apply with the toggle off removes the
LaunchAgent, script and prompts; once a delegate-cron catalog verifies, only the LaunchAgent). Set it true in `config.yml` to run it.

macOS only (the agents chunk deploys nothing of it on Linux). The shared Claude account `claude:personal2` has quota that
resets unused; the goal is to keep its 5-hour window busy (at least 95%) until its week resets, not to sample it. When
delegate reports a "shared lapse", `~/.local/bin/delegate-lapse-burner` runs read-only reviews back to back, with no agent
session involved. The LaunchAgent `com.laptop-setup.delegate-lapse-burner` starts it every 15 minutes
(`_claude_lapse_burner_minutes`; `roles/claude/tasks/delegate_lapse_burner.yml`); launchd starts no second instance while
the process runs, so the interval only restarts workers that died.

- **Workers and slots.** One process runs W worker threads. W is `claude_lapse_burner_workers` (role default 1, a
  `config.yml` setting, 1 to 3), which the LaunchAgent passes as `LAPSE_BURNER_WORKERS`; the script clamps it to 1 to 3
  and reads a bad value as 1. Keep it 1 until parallel runs are confirmed (they spend the window faster and need delegate
  0.38.5). Each
  worker owns an exclusive non-blocking flock slot in `~/.local/state/delegate/`: `lapse-burner.lock` (worker 1),
  `lapse-burner.2.lock`, `lapse-burner.3.lock`. A slot another burner or a manual loop holds is skipped, and a start that
  gets no slot exits quietly. The slots stay held while the process lives, so `lapse-burner.lock` is the single burner
  lock: a manual loop must use the same path, and an agent session must not start a second loop while it is held. With
  the default of one worker a manual loop on slot 1 makes the job exit quietly; with more, the job still runs on the
  other free slots beside it (the global "no second loop while its lock is held" rule is about slot 1 only).
- **The loop.** A worker claims the next prompt (the rotation index `lapse-burner.index` is shared and claimed under its
  own flock, so two workers never take the same prompt in a round; a refused start gives its prompt back, whether
  `delegate run` or `delegate wait` reports the refusal, but a run that started and failed does not), runs it,
  waits for the result, logs it and starts the next run at once. delegate 0.38.5 lets up to three
  `delegate run --lapse-only --target claude:personal2` go at once in a lapse (the second needs the 5-hour window at 20%
  left or more, the third 35%, the 5% floor stays); before that the extra workers get "busy".
- **Journals.** Only while `~/.local/state/fleet-staging/journals/` exists (the owner's private notes; findings may name
  unfixed security problems, so never commit them): a run gets the prompt, then its journal id's `summary.md` (optional;
  the burner never writes it) and the newest entries of its `YYYY-MM-DD.md` files, marked as data, with a request to end
  with a `JOURNAL:` section, which the burner appends to today's file (UTC). It then deletes the oldest day files beyond
  30 files or 1 MB per journal (never the newest, never `summary.md`). The id comes from the prompt's file name
  (`JOURNAL_IDS` in the burner groups related subjects). This sends the journal to the account the run uses and spends
  more of its quota per run.
- **Failures.** Each refusal is read by the texts delegate prints, because every attempt makes delegate read the other
  person's account. Lasting refusals end all workers and write now plus 60 minutes to
  `~/.local/state/delegate/lapse-burner.next`, an epoch time until which every start exits quietly: `not started: not in
  a lapse (...)`, every other `not started: shared: ...` (owner active, share used up, no complete weekly reading, a
  weekly window about to reset), `not started: logged out` and `not set up`, `shared lapse: <model week> does not lapse
  and is N% used`, any exit 3 (quota spent, no usable target), any exit 2 (a delegate too old for `--lapse-only`, or its
  own refusals), exit 127 (the `delegate` wrapper is missing) and any other `not started:`, so a read of the account
  that fails once, even for a transient reason, also costs an hour. A started run that fails for a lasting local reason
  (`local install fault`, `claude is not installed`, `quota is spent`, `unsupported:`, `signin failed:`) ends the burner the same way. A
  `shared lapse` refusal about a full 5-hour window ("keeping 5% left"; it lasts until the window's fixed reset, up to
  about 5 hours, not a few minutes) and delegate 0.39.0's
  `not started: the 5h window has room for N min above the owner's margin, a run needs 6` (it cuts each lapse run to the room
  the window has above the owner's 5% margin, less what other runs may still spend, at about 1.6% of the window per
  minute; the figure can be 0 or negative): the worker waits, first 5 minutes, then 10, 15 and 20 for each further such
  wait with no finished review between (an OK run starts again at 5), and all workers share one wait, because each
  attempt is a paid read of the other person's account. So does a run that delegate cut at that room (`FAIL
  <t>: ...delegate: claude <model> exited 124`, the normal end of a run near the margin): it is logged as "cut", counts
  neither as a failure nor as a finished review, and the rotation moves on. Delegate's refusal texts are read only right
  after `FAIL <t>:`, never in the run's own output that follows `...`.
  `busy with another delegated run` and a failure of a run or its wait (a started run that failed, a `delegate run` that
  cannot start or times out) retry after 60 to 120 seconds (random), with no backoff until the third such failure in a
  row with no finished review between (counted over all workers): then the burner backs off an hour too. After a busy
  refusal all workers wait out one common nap (60 to 120 seconds; 3 to 5 minutes with more than one worker), and their
  `delegate run` calls never overlap, so idle workers do not each read the account on their own naps. Refusals that the
  supervisor reports through `delegate wait` (`FAIL ...: busy ...`, `FAIL ...: not started: ...`) are classified the same
  way and give their prompt back like a refusal from `delegate run`; a run that started and failed does not.
  The process ends after 6 hours so a fresh start reads everything again. The script has no schedule check:
  `--lapse-only` leaves that to delegate.
- The run is `delegate run --content personal --kind audit --target claude:personal2 --lapse-only --prompt-file F`
  (read-only; the mark is always given, since delegate takes a run without one as `open`) and
  `delegate wait` (up to 35 minutes). `--lapse-only` needs delegate 0.38.3 or later: it starts the run only when a fresh
  reading of the account says `shared lapse`, otherwise exits 1 with `not started: not in a lapse (...)`. The script
  never runs without it; an older delegate fails with a usage error, which is logged and backs off an hour. The run directory
  is the first line `delegate run` prints. F is the next of the `*.txt` or `*.md` files in `~/.local/share/delegate-lapse-prompts/`
  (by default from `roles/claude/files/lapse-prompts/`, self-contained read-only audits of laptop-setup and claude-skills, each with its own
  budget of 15, 25 or 35 minutes and written to save its findings and a coverage cursor as it goes; the burner gives a run no
  artifacts folder, so a run that delegate 0.39.0 cuts to the room the 5-hour window has loses that work: docs/delegate-cron.md
  § "Partial work, coverage and run times"); it wraps, and a refusal does not advance it.
  Before a run, at most hourly, the burner fetches `origin/main` of the two checkouts under `~/src/dfarrell07/` over public HTTPS with
  git's config off (the run's sandbox cannot fetch, so a stale checkout would be reviewed as current; a failed fetch is
  ignored).
- Results stay in delegate's run directory. `~/.local/state/delegate/lapse-burner-results.log` gets one line
  `DATE | prompt | result path` per review; `lapse-burner.log` gets one line per refusal or failure, at most one per worker
  per 10 minutes for the same reason; a run still being waited for when launchd stops the job (SIGTERM) or a worker dies
  of an error gets one line naming its run directory. Each is trimmed past about 100 KB. The script always exits 0 so
  launchd does not respawn-loop.
- Stop it: `launchctl bootout gui/$(id -u)/com.laptop-setup.delegate-lapse-burner`. That lasts until the next login or
  apply. To keep it off, set the toggle to false and apply (the default; this removes the job), or run
  `launchctl disable` of the same name too (an apply leaves a disabled job off; `launchctl enable` undoes it).
- To replace the public rotation, set `delegate_prompts_dir: ~/PLACEHOLDER/delegate-prompts` in local `config.yml`.
  The [shared prompt rules](delegate-cron.md#private-filler-and-burner-prompts) also apply to elastic filler.
  A missing directory restores the public rotation. An empty or unsafe directory stops deployment before copying or pruning.
  An enabled apply copies the files under their original names into the owner-only folder and removes stale prompts of
  both extensions. Journal selection uses the same subject across extensions. This option leaves the burner off by default.
- Tests: `scripts/test-delegate-lapse-burner.py` (a fake delegate through `LAPSE_BURNER_DELEGATE`, a temporary state
  directory through `LAPSE_BURNER_STATE`, and `LAPSE_BURNER_SLEEP_SCALE`, `LAPSE_BURNER_MAX_SECONDS`,
  `LAPSE_BURNER_MAX_RUNS` to shorten sleeps, lifetime and run count).
- **Off when `delegate_cron_enabled` is true.** [delegate-cron](delegate-cron.md) runs jobs from the same prompts, and the
  two must not run together, so once its catalog verifies the role does not install the LaunchAgent and removes one from an
  earlier apply (the script, the prompts and the logs stay). It does not replace the burner's spending: its elastic mode has
  no account it may use on a Mac today. The rest of this section applies only while
  `delegate_cron_enabled` is false.

## `--plugin-dir .`: dropped, and what keeps the skills

A scan of 366 Git checkouts and 30 days of sessions (November 2026, repeated by a second reviewer) found that `--plugin-dir .`
added 0 tokens in most sessions, under 420 in the `claude-skills` and `shipyard` checkouts, and up to about 10,600 in an
unopened large skill repository. It was dropped because any cloned repository could add hooks, MCP servers or PATH entries to
a session (one checkout put eight build outputs on PATH, shadowing installed names), and work checkouts replaced installed
plugins without notice, not for the tokens. The general skills come from the installed `claude-skills` plugin, not from the
flag; `~/.claude-per2` had no plugins at audit time, so `cper2` had them only at the repository root. Of about 270 sessions
in 30 days, about 23 started at a plugin root, and no directory in use had `hooks/hooks.json`, `monitors/` or `.lsp.json`.

What keeps them in every session without the flag:

1. Install the plugin in each home once by hand: `CLAUDE_CONFIG_DIR=~/.claude-per2 claude plugin install
   claude-skills@claude-skills`, and `claude plugin update claude-skills@claude-skills` in each home after a
   release (migration checklist § 4).
2. Every `make claude` adds missing plugin declarations to an existing `settings.json` (`--defaults` in
   `merge-claude-settings.py`) and never changes a value already there, so a restored or older home gets them
   and a disabled plugin stays disabled. Work declarations go only to the work home.
3. For plugin development, `cper`, `cper2` and `cwork` pass `--plugin-dir <Git top level>` when the repository's
   common Git directory is the `.git` of a `dotfiles_claude_plugin_dev_dirs` entry, so subdirectories and linked
   worktrees load the working copy; nested clones and submodules do not. The default lists `claude-skills` only;
   work plugin repositories are left out because every session there would load the checked-out branch.

Rejected alternatives:

- Symlinking single skills into each home's `skills/`: the agent cannot write there, `backup.sh` skips
  symlinked skills, and uncommitted edits would reach every session.
- Re-enforcing the plugin keys on every run: that would reset a deliberate `/plugin disable`.

## Startup context, measured

First-request input tokens of a headless `claude -p` run (November 2026). Identical runs vary by about 3,000, so
each saving below is an A/B of otherwise identical sessions, repeated.

- Empty directory: about 21,700 in `~/.claude` and 19,300-22,200 in `~/.claude-per2`; Codex 13,000-14,400.
- `claude-skills` costs 525. Release-management costs about 1,030 wherever it is enabled. The account-synced
  `productivity` and `engineering` plugins together cost 1,522, and neither was used in 30 days. Release-management
  and the two synced plugins are now disabled at user scope in the personal home. The release repository still
  enables its plugins at project scope for sessions started at its root, and
  `--settings '{"enabledPlugins":{"<plugin>": true}}'` turns one back on for a single session.
- A repository's `CLAUDE.md` is the largest variable cost. `@path` imports inline whole files: 19 imported workflow
  files add 24,600 to every session started in the release repository. They stay, by choice: sessions there get
  the full release context up front, and only those sessions pay for it. This repository's `CLAUDE.md` cost about
  7,900 then, of which the first-provision sections were 2,186. Proposal 3 has since moved the walkthrough out; the
  token cost has not been re-measured.
- MCP tools and claude.ai connectors load on demand; only their names and server instructions count.
- December 2026 (2.1.340, `/context` of an interactive session here): 46.8k tokens at start with everything on, 38.8k
  with artifacts off, 29.3k with artifacts, account-synced skills and plugins, Workflow and two uncalled tools off.
  Headless runs hide the artifact cost. `disableBundledSkills` raised the total, so bundled skills stay.
  `claude_artifacts`, `claude_claudeai_skills`, `claude_workflows` and `claude_unused_tools` hold the choices.
  Artifacts are removed by denying their tools (`claude_artifact_tools`): `"enableArtifact": false` also takes away
  the session scratchpad.

## Context

Every turn rereads the whole context, so its size is most of the cost: on the laptop in December 2026, 77% of the main
sessions' spend was on turns above 200k tokens, and long-lived sessions ran near 1M. Cache rewrites after idle gaps
(about 1%) and compaction itself (about 1%) are small. Replaying the sessions' real growth (a compaction resets to the
measured 68k, a fresh start to 38k), a 200k window saves about 38% (34% on pessimistic assumptions), 400k (Claude's
default on 1M models) 22%, and adding fresh starts at task boundaries about 45%; 150k adds little and compacts 60%
more often.

- **Window.** Each home's settings env sets `CLAUDE_CODE_AUTO_COMPACT_WINDOW` (`claude_auto_compact_window`, 200000;
  the manager's home `claude_agentd_compact_window`, 100000). The env form wins over a session's
  `--autocompact` flag and the `autoCompactWindow` key. The 200k window applies only to sessions started after the apply;
  a running session keeps its old window until restarted.
- **Idle compaction.** The default home sets `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS=100000`, Claude Code's floor;
  built-in idle compaction runs after about 54 minutes, before the 1-hour cache expires. The manager already compacts
  at its 100k window.
- **Stale settings.** At Stop, a session started before the latest successful agents apply gets a one-time restart
  notice when its context is over 100k; one pre-window session used 150M tokens above 200k after the cutoff. Restart
  at an idle point with no background work, using the same launcher and `--continue`.
- **Handoff.** Detail lost to earlier compaction is what the handoff file is for. `agent-handoff path` names one file
  in `~/.local/state/agent-handoff/` per session the person named (`claude -n` or `/rename`, read from the home's
  `sessions/*.json`) and the folder it started in, so long-lived roles sharing a checkout keep apart and find theirs
  again after `/clear` or a restart. A Codex or Antigravity session `agent-start` started has no Claude session id: its
  `AGENT_NAME` and `AGENT_START_DIR` give the same two parts, so the same name and folder reach the same file from either
  harness (the CLI only: the hooks are Claude's). Unnamed sessions get one per checkout (its git top level, a readable slug plus a
  hash of the path) or, outside a repository, per session (`CLAUDE_CODE_SESSION_ID`, which compaction keeps and
  `/clear` replaces). A named session with no file yet is told where the folder's unnamed one is, never given it; at
  startup it is told where its own is. The
  baseline asks agents to keep it under a page and current at each commit, PR or decision. A SessionStart hook
  (`agent-handoff session-start`) puts it back into the context after a compaction or `/clear`, so a fresh context
  continues from it, and a PreCompact hook (`agent-handoff pre-compact`) has the compaction summary written as a handoff
  that keeps what the file lacks. Both were tested live (December 2026): after `/clear` and after `/compact` a session
  answered from the reinjected file.
- **Read check.** When the hook puts a named session's handoff into a context (after a compaction or `/clear`, and at
  the startup of a session `agent-start restart` starts, which gets the handoff's path in `AGENT_START_RESTART`), it
  also asks the next reply for a line `HANDOFF_ACK:<start of the file's sha256>:<nonce>`. A turn that ends without it is
  sent back once to read the file; if it still does not carry the line, the person is told. It shows the text reached
  the session, not that the session follows it. `ack-<hash>.json` beside the handoffs keeps the state (`ok`,
  `ok-reminded` when only the reminder, which holds the line, got it, or `missed`); a resume drops it. Headless runs are
  not asked.
- **Mirror.** Where this machine has the shared notes store ([agent-notes.md](agent-notes.md)), writing a restart-ready
  marker also appends the handoff to area `handoff` (id `<machine>:<handoff file name>`, which holds the session name and
  launch folder), and a confirmed read check appends `{"ack": <rev>}` under that id plus `:ack`. The hook starts the copy
  and does not wait. The local file stays authoritative. Work sessions (Vertex, `owork` and Codex Remote Control for work)
  mark their handoffs `.work`. The helper never mirrors a marked handoff to the personal store, even from a later personal
  session. If marking fails, the helper refuses the path and warns against updates.
- Restart and acknowledgement state is separate for each Claude configuration directory and conversation ID.
- **Restart before compaction.** A clean restart from the handoff beats auto-compaction (a fresh start is about 38k
  tokens, a compaction leaves about 68k and loses detail). At Stop, a named session whose context reaches 70% of its
  compact window (140k of 200k; 70k of the manager's 100k), or that is over 6 hours old with at least 60k tokens, is
  reminded to save its handoff (at most 3 asks, 10 minutes apart). Once the file changed and the Stop payload shows no
  background task or cron, a Claude session matching its `agent-start` launch name and folder with
  `~/.local/bin/agentd-restart` installed can request a restart. Other sessions keep their standing-work holds
  and receive only a reminder. For an eligible session the hook writes `~/.local/state/agent-handoff/restart-ready/<hash>.json` (`v`, `session_id`,
  `session_name`, `pid`, `cwd` = the folder the session started in (what its handoff is keyed by), `current_cwd`,
  `transcript`, `transcript_mtime_ns`, `handoff`, `rev` = sha256 of the handoff, `at`, `reason`, `tokens`; mode 0600 in
  a 0700 folder), the contract for an executor. A hook that finds a claim under 2 hours old lets the session go idle
  instead of sending it back to work; with no claim left it goes back to work and the restart state is cleared, so a
  later ask starts fresh. An older claim is deleted the same way. The executor is `agentd-restart`, run every 30 seconds
  by `agentd-restart.timer` (macOS: the `claude-agentd-restart` launch agent) where the `claude/agentd` pair is on.
  Before it stops anything it checks that `pid` is still that session, `rev` still matches, the marker is between 15
  seconds and 1 hour old, no user or assistant turn is later than `at` (not the transcript's mtime: Claude Code appends
  the hook summary and turn timing after every Stop), Claude reports the session idle and it has been up 15 minutes, the
  handoff and transcript named are that session's own, and it has not since switched to a permission mode that allows
  less than the one it would restart in. It then claims the marker by renaming `<hash>.json` to `<hash>.claimed` (the
  rename fails if the hook cancelled it first), runs the checks again on the claimed file, restarts, and deletes the
  claim. Only a session `agent-start` started is restarted, through `agent-start restart` (same folder, flags and title,
  first message: read the handoff), which also refuses when the transcript grew since the check or someone typed
  at its terminal within the hour (an open window alone does not count: `agent-layout` keeps one on every
  session). Any other session, such as one started by hand, is left alone, as is the machine manager: under
  `dontAsk` it cannot write its handoff, so it leaves no marker. At most 3 restarts an hour per handoff. The fresh
  harness is known by the pid `agent-start` reports, never by name. One that ends within 30 seconds, or a restart that
  fails after the stop, gets the old conversation back (`agent-start resume`, only into an empty slot) and halts that
  handoff for a day; a running one is never stopped, listed or not. A harness still running after SIGTERM is remembered
  and resumed by a later run once it is gone, as is a resume that failed, for up to 6 hours. For older records
  without a UTC start time, recovery waits while the original PID is live, even if it was reused. A prompt that arrives in
  the milliseconds between the last transcript check and the SIGTERM would be lost. `agentd-restart --dry-run` shows
  what it would do. For 15 minutes after the marker the Stop holds for standing work stand down, so the session idles
  and the handoff stays current. If the executor is removed, a later Stop can send it back to work and delete the marker.
  The deadline itself never wakes an idle session. Use `/clear` to start fresh manually.
  The monitor asks only when the Stop payload carries
  `background_tasks` and `session_crons` and the run is not headless. Auto-compact stays on as the net: disabling it
  makes a session fail at the model limit. Scheduled and `delegate` runs are one-shot and never reach it.
- **Machine state.** In a laptop-setup checkout, every SessionStart source prints the saved `state.json` summary, age and
  checked HEAD; it reads that file directly and runs no checkout code. State older than 1 hour or for a different HEAD is
  marked stale and includes `make state QUICK=1` as the refresh command.
- **Boundaries.** Unrelated work starts fresh, a new session or `/clear`, rather than on top of a finished task. The
  agent decides when a task is finished: it runs `agent-handoff done`, which writes `<handoff>.done`
  (`{"done_at": epoch, "cwd": checkout}`). A Stop hook (`agent-handoff stop`, reading the transcript's last 4 MB, and
  not a transcript under 100 KB, too short to hold that much context) then tells the person once, when the context is over 100k,
  that `/clear` would start the next task fresh. A
  finished handoff is never reinjected as the current task: after a `/clear` or a later compaction the hook gives
  only its path, until the agent writes the file again. Nothing clears a session unattended: the only long-lived
  session in tmux is the manager, which restarts daily.
- **claude.ai connectors.** The account's connectors (Gmail, Calendar, Drive, Docs, Sheets, Slides, Claude Docs and
  the like) cost a fresh interactive session 4.2k tokens on every turn, by `/context` (42.2k with, 38.0k without; the
  Google ones about 2k, Claude Docs about 1.2k). Transcripts over about a month on both machines showed 2 Google calls
  and 29 Claude Docs calls, nearly all for design docs. So `claude_claudeai_connectors: false` sets
  `ENABLE_CLAUDEAI_MCP_SERVERS=false` in the default and manager homes. Every Claude Code session on those homes goes
  without them: launchers, Remote Control sessions from the phone (agent-getty), and the desktop app's Claude Code
  sessions. `agent-start` task sessions always run without them. Chats in the claude.ai app (web, desktop, phone)
  keep them. To use them, usually for a Claude Docs document: for one launch,
  `cper --settings '{"env":{"ENABLE_CLAUDEAI_MCP_SERVERS":"true"}}'`, which outranks the policy (tested); for a folder,
  the same `env` in its `.claude/settings.local.json`, which outranks user settings by Claude Code's documented order
  (not tested here); for every session, including Remote Control, `claude_claudeai_connectors: true` and an apply,
  which writes `"true"` (an omitted key would leave the earlier `"false"`, since the merge keeps env keys).
- **Main model.** The default home runs Sonnet (`claude_main_model`), which matched Opus on routine fixes at half the
  cost in a trial on real past tasks; roles where judgment is the work (product engineering, review coordinators,
  career writing) start with `claude --model opus`. `agent-start run --model M` picks one for a task.
- **Model mix.** Work spreads over model families and accounts through delegate, not through agents' choices: runs go
  to the account with the most spare quota for its pace (so accounts drain evenly; every pool is account-wide), a
  panel (`--diverse 3`) takes one member per family and a family's repeats take its next model, and while the
  session's own Claude pool has spare a panel also suggests a built-in reviewer on the other Claude model (when that
  week is nearly spent, delegate's hook refuses non-haiku built-in subagents and the delegate panel alone reviews). Two
  rules hold underneath: personal2 only where its config home exists (on a `profile: personal` machine), and delegate's
  `--content`: `internal` content only on work accounts, `personal` content never on one. The shared `claude:personal2`
  takes `open` and `personal` content in delegate runs, read-only and at delegate's pace for another person's account
  (the delegate skill's `references/accounts.md` has the rules). That pacing and read-only rule are delegate's: the
  owner waived them for agent-start and agentd starts on personal2 (any harness, any mode), which keep only the
  data rule (data `data-group` confirms as personal; never work or a guess).
  Reviews and side work go through delegate by default (the baseline's Panels line); built-in `opus` is for a single
  quick check or when delegate has no usable target, so a spare week is used instead of lapsing (decided 2026-12-12:
  Mac sessions had sent every review to built-in Opus, and the shared account's week sat unused).
- **Not capped: Bash output.** Tool results are half of context growth, but as many small ones (median about 140
  tokens; results over 2k tokens are 9% of growth), so a `BASH_MAX_OUTPUT_LENGTH` cap would trim little; the weekly
  report watches it.
- **Subagents.** `CLAUDE_CODE_SUBAGENT_MODEL` (`claude_subagent_model`, `sonnet`) runs subagents that name no model on
  Sonnet; an explicit `model` still wins, and forks keep the session's model. The instructions ask for haiku for
  lookups, sonnet for tests and implementation chunks, and opus for any review and for judgment work in an opus
  session.

## Review agents' GitHub token

Agents that review public pull requests on GitHub need read access without the owner's own `gh` login. The vault holds a
separate fine-grained token, `vault_gh_review_token`, and `~/.local/bin/swarm-gh` is the only thing that uses it.

- **Create the token** on GitHub: Settings, Developer settings, Fine-grained personal access tokens. Resource owner: the
  account that reads; repositories: public repositories (read-only); repository permissions: none (public read needs
  none); expiration: 90 days. Then run `make gh-review-token`: it asks for the token without echoing it, refuses a
  classic `ghp_` token and anything that is not `github_pat_` plus letters, digits and underscores, merges it into the
  vault with one key touch and prints only "stored". The example shape is `github_pat_EXAMPLE`; never paste a real token
  into a file, a chat or a command line.
- **Apply:** `make apply CHUNK=agents NOSUDO=1` on each machine (one vault key touch; `NOKEY=1` skips it). It writes
  `~/.config/laptop-setup/gh-review/gh-review-token` (folder 0700, file 0600, the token and one newline). The folder is
  its own: never `agent_swarm_dir` (`~/.config/laptop-setup/swarm`), which `fleet-sign` signs and empties of any other file.
  With no token in the
  vault the apply reports "pending: no token in the vault", leaves any existing file alone and does not fail. A token in
  the vault that is not `github_pat_` shaped does fail the apply. The token is applied on the work profile only by
  default (`swarm_gh_token_enabled`, true on work and false on personal; set it in `config.yml` to override), so a
  personal-profile `agents` apply reads no vault and asks for no key; `make gh-review-token` works on any machine.
- **Use:** `swarm-gh pr view 123 -R OWNER/REPO` takes `gh`'s read forms (`pr`, `issue`, `repo`, `run`, `release` view and
  list forms, `pr diff`, `checks` and `status`, `search`) and `api` as GET only. It refuses `auth`, `config`, `extension`,
  `alias`, `secret`, `ssh-key`, `gpg-key`, `codespace`, any write method, `--input`, mutations, `-w` and `--web` (a
  browser), any `--jq`, `-q`, `--template` or `-t` value that names `env`, `$ENV`, `input(s)`, `input_filename`, `getpath`,
  `$__loc__` or `$__prog_args` (case-insensitive), any URL that is not `https://github.com` or `https://api.github.com`
  (port 443 or none, no user info; plain http would send the token in clear), and any repository host other than github.com
  in `-R`, `--repo`, a clustered `-cR` or an attached `-Rhost/o/r` (dotless hosts and ports included), with one line on
  stderr and exit 2. Fail closed: each read command has a table of the flags `gh` has for it (short and long, with which take
  a value), and the wrapper reads the arguments the way gh's flag parser does (`-Hval`, `-H=val`, a cluster scanned letter by
  letter, a value flag taking the next argument whatever it starts with). A flag or letter not in the table is refused, as
  is `--` as an argument of its own: the one place it passes is as the value that a flag consumes (`--search --`), where gh
  takes it as data too. So a search query that starts with `-` (a negative qualifier such as `-label:bug`) cannot be run.
  `gh api --cache` and `--verbose` are refused (the cache would write under the account's `~/.cache/gh`, outside the per-call
  folder); `gh run view -v` and `--verbose` (job steps) are allowed. Use the full subcommand names (`pr list`, not
  `pr ls`): the wrapper has no aliases and refuses them. A repository is matched whole, so a trailing newline is refused.
  A positional of `repo view` must be `OWNER/REPO`,
  `github.com/OWNER/REPO` or a github.com URL. `swarm-gh --check` exits 0 (token valid), 1 (missing or invalid) or 75
  (network down); `make logins` shows it as "GitHub (review agents, swarm-gh)" once a token has been applied, and
  `make verify CHUNK=agents` reports `swarm-gh-token`.
- **How the token reaches gh:** never in an environment variable (`GH_TOKEN` and `GITHUB_TOKEN` are not set). Each call
  makes a fresh folder (0700) inside the token folder, so the agent deny rules cover it too,
  writes `hosts.yml` (0600: github.com, `oauth_token`, `git_protocol: https`) and a `config.yml` of `version: "1"` there
  (without it gh migrates the file, calls the API and rewrites it), points `GH_CONFIG_DIR` at it and removes it when gh
  ends, fails or times out, and on SIGTERM, SIGINT and SIGHUP; a run killed harder leaves a folder that the next call
  removes after about 15 minutes. gh 2.x reads `oauth_token` from `hosts.yml` first and has no setting to turn the keyring
  off; it is only consulted when the file has no token. gh runs from a fixed path with a short allowlisted environment:
  `PATH` (`/usr/bin:/bin` plus gh's folder), `HOME` (the account's, from the user database, not the caller's `$HOME`),
  `LANG`, `TERM`, `GH_CONFIG_DIR`, `GH_HOST=github.com`, `GH_PROMPT_DISABLED`, the update-notifier switches, `GH_PAGER=cat`,
  `NO_COLOR`, `GIT_CEILING_DIRECTORIES` (the token folder, so git never climbs out of the config directory) and
  `XDG_CACHE_HOME` (the config directory, so the zip that `run view --log` caches goes with it). `LD_*`, other `GIT_*`,
  `BROWSER`, `PAGER`, `PYTHON*`, `SSH_*`, the caller's `XDG_*` and the caller's `GH_*` are dropped, so
  `gh`'s children (`git`, a browser, a pager), gojq's `$ENV` and `/proc/PID/environ` never see the token, and the owner's
  `gh` login is never reached. The `$ENV` and `env` refusals above are therefore defence in depth. The token is also masked
  in output. gh runs with the per-call config directory as its working directory, not the caller's: the caller's
  `.git/config` (a hook, or a remote named to trick gh's `{owner}` expansion) is never read. For that, every `pr`, `issue`,
  `run` and `release` form needs `-R OWNER/REPO` (or, for `pr` and `issue` `view`, `diff` and `checks`, a github.com URL),
  `repo view` needs its one OWNER/REPO, and `gh api` refuses the placeholders `{owner}`, `{repo}`, `{branch}`, `:owner`,
  `:repo` and `:branch` in the endpoint and in `-F` values (gh fills them from the git remote after the wrapper's checks),
  refuses `-F` for the `query` field, and requires the GraphQL query (after whitespace, commas and `#` comments) to start
  with `{` or `query`. Use `-f` for the query. The script runs as `python3 -I`; `env` finds `python3`, which keeps the
  shebang the same on macOS and Linux (an agent that controls `PATH` already has the user's own files, so that adds nothing
  to what a same-user agent can do).
- **Policy, plainly:** the agents' Claude deny rules cover Read and Edit of `~/.config/laptop-setup/gh-review/**` and `cat`-style
  Bash reads of it. They are speed bumps against slips, not a barrier: they do not stop an agent that deliberately works
  around them (`cd` and `cat`, `python -c`, a glob, reading `/proc/*/environ` or the config folder while gh runs). Codex
  and agy have no path deny rules at all. The real protection is the token's scope: fine-grained, read-only on public
  repositories, no permissions, 90-day expiry, revocable on GitHub at once. With the Claude sandbox on
  (`claude_sandbox_enabled`, off by default) a Read deny also stops a sandboxed `swarm-gh` from reading the file, so run
  review agents unsandboxed; a sandbox exception for that path loosens an agent limit and needs the owner.
- **Rotate:** make a new token and run `make gh-review-token` again (it needs a terminal and refuses to read a pipe, so the
  token stays out of shell history); the old file is replaced at the next apply, and a removed vault value does not delete
  an existing file. Revoke the old token on GitHub.

## Network outages

On a phone hotspot, outages of about 8 minutes ended agents' turns with `EAI_AGAIN` (December 2026). Claude Code
retries a failed request 10 times by default and caps `CLAUDE_CODE_MAX_RETRIES` at 15 unless
`CLAUDE_CODE_RETRY_WATCHDOG=1`. Every home but the second person's sets the watchdog and
`claude_api_max_retries` (60). The delay doubles up to about 33 seconds (measured with `claude -p` on 2.1.340
against a closed port), so 60 retries last about half an hour.

The watchdog also waits out overload (529), rate limits (429) and plan usage limits. Overload and rate limits are
bounded to 10 minutes (`CLAUDE_CODE_RETRY_WATCHDOG_MAX_WAIT_MS`), so a fallback model, none of which is configured
here, would switch in only after that. A usage limit should still fail at once, in subagents too
(`CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS=1` and `..._MAX_SUBAGENT_MODEL_LIMIT_WAIT_MS=1`, as
documented; not exercised here). Claude Code documents the watchdog for unattended sessions; interactive and
delegated ones read the same settings.

Not covered: a response that breaks off after part of it has arrived is not sent again. Sessions started before the
apply keep their old limits. Setting `claude_api_max_retries: ''` stops writing these keys, but the settings merge
keeps the ones already there: remove them from `settings.json`.

## Proposals

1. **Migration checklist § 4**, three lines (findings 1-3, 7):
   - Move work-repo directories from `~/.claude/projects/` to `~/.claude-work/projects/`, renaming each to the
     new path's key (`/` becomes `-`), and do not enable work plugins in `~/.claude`.
   - Under `cper`, sign in and re-add user MCP servers with `claude mcp add --scope user`; do not copy
     `~/.claude.json` into `~/.claude/`.
   - Codex: restore `auth.json` only before `make codex`; re-trust projects one at a time.
2. **`CLAUDE.md.j2`**: the `rm` rule (finding 4). Done: the template now carries it.
3. **Move first-provision material out of `CLAUDE.md`** into `docs/first-provision.md`, linked from the README
   quick start; repoint the Make and script messages and `.claude/skills/setup/SKILL.md`. Keep the SSTI,
   `--start-at-task` and xtrace sections, which apply to edits (finding 6). Regenerate `Makefile.sha256`. Done
   (December 2026): the walkthrough is in [first-provision.md](first-provision.md), the launcher paragraph in
   [migration-checklist.md](migration-checklist.md) § 4 and the Codex pin procedure in
   [auto-updates.md](auto-updates.md). `CLAUDE.md` went from 22,386 to 17,446 bytes; "USBGuard first provision" and
   "Internal SSH git hosts" stay in it.
