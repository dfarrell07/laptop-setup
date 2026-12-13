# agent-start: start an agent session with a task

`~/.local/bin/agent-start` (template `roles/claude/templates/agent-start.j2`, bash 3.2, deployed by the claude role with
the agents chunk) lets an agent or a person start another agent session on this machine with a task, unattended, and
get back a result file. It is not an LLM and runs nothing while idle. [agent-getty](agent-getty.md) covers sessions the
owner starts from the phone; `delegate` covers short side runs that return a file.

```text
agent-start run --pair claude/personal --group work|personal|auto --dir ~/src/x --name fix-ci --prompt-file /path/task.md [--title "CI Fixes"]
agent-start list | status S | attach S | stop S | reap [--older-than 12h | --ended-only]
```

## What a session gets

- **tmux:** a detached session in agent-start's own server, on the fixed socket `~/.local/state/agent-start/tmux.sock`
  (not a getty pair's server, which a pair's stop kills; `TMUX_TMPDIR` and `XDG_STATE_HOME` do not move it). It is
  named `<pair>-<dir>-<name>` (other characters become `_`). On Linux the server runs in its own systemd scope, so it
  outlives the unit of whoever started it. Every tmux client runs with the allowlisted environment only, so a new
  window (C-b c) gets nothing else either.
- **Umask:** the harness runs under 022 where no one else can enter `$HOME` (agents write worktrees that peers must
  read), else 077; agent-start's own logs and state stay 077. On macOS the home is 755, so Mac agents stay at 077
  (intended; the rule and what to change are in [agent-config.md](agent-config.md) § "Agent temp space"). The
  harness sets it itself at launch, so new sessions get it even in a tmux server that is already running; sessions
  started before the apply stay at 077 until they end.
- **Account:** the pair's home, as the launchers set it: `claude/personal` (`cper`), `claude/work` (`cwork`'s
  `work-env`, Vertex), `codex/work` and `codex/personal` (`owork`, `oper`), `agy/personal` (`gper`), and on a personal machine only
  `claude/personal2`, `codex/personal2` and `agy/personal2` (`cper2`, `oper2`, `gper2`: the second person's own accounts, which
  she has consented to; `agy/personal2` is Linux only and runs with `--gemini_dir` and a null session bus, as `gper2` does,
  and the personal2 sessions need their homes, `~/.claude-per2`, `~/.codex-personal2` and `~/.gemini-per2`, and their
  account toggles on). Any harness may start there, in any `--mode`, with no pacing: the owner waived read-only runs
  and quota pacing for starts (delegate keeps its own). Only the data rule holds, below. The pair and
  `--group` are separate: a personal account on work data (`--pair claude/personal --group work`) is the usual case
  and starts plainly; the group only sets the floor for the session's own delegated runs. `--group auto` asks
  `delegate group --strict --dir D` (D with links resolved, as `pwd -P` gives it, and the caller's environment
  without `AGENT_DATA_GROUP`, which delegate would otherwise echo back) and uses its one-word answer. Exit 4
  means only the machine's profile says personal: the session starts as personal (`group_guessed=1` in its state)
  without `AGENT_DATA_GROUP`, so its own delegate guesses again and, as for any guess, leaves personal2 out (a
  personal2 pair is refused on it); such a session never gets `--chrome` (start it from a repository of yours, which
  delegate confirms). `run` asks again for the new worktree, whose remotes can differ from D's (submodules not checked
  out, another commit), and refuses unless it too is a guess or work. An explicit `--group personal` asks the same and
  is refused unless delegate answers personal (exit 0, exported) or only guesses (exit 4, handled as above); `--group
  work` is exported as given. A
  `--dir` inside a submodule, whose worktree cannot see the superproject, a missing command, any other non-zero
  exit (an older delegate without `--strict` exits 2) or any other output is a refusal that names its reason and
  asks for `--group work` (an explicit personal takes the same checks, so it cannot get past one).
- **Environment:** built from an allowlist (`HOME`, `PATH`, locale, display, `SSH_AUTH_SOCK` and the like), plus
  `AGENT_DATA_GROUP` (`--group`, unless delegate only guessed, for auto or personal), `AGENT_START_DEPTH=1`, `AGENT_START_SESSION`,
  `AGENT_RESULT_FILE` and, for Claude, `AGENT_REPORT_TO`. Nothing else from the caller or the tmux server: no other account's variables, no
  `DELEGATE_DEPTH` (a started session is a root, so it may delegate) and no caller session or messaging variables.
  `claude/personal` and `claude/personal2` sessions run with `ENABLE_CLAUDEAI_MCP_SERVERS=false`, as the manager does: the account's claude.ai
  connectors (mail, calendar, travel and the like) put about 130 deferred tool names and their instructions, about
  4k tokens, into every turn of an interactive session (measured with `/context`, December 2026; a `claude -p` run does not load them).
- **Mode:** an explicit flag, default `auto`: Claude `--permission-mode auto`; Codex `--approve-for-me` (its reviewer
  answers approval requests, in the `workspace-write` sandbox, which has no network by default), or `read-only`
  (`--sandbox read-only --ask-for-approval never`); agy `--mode=auto`. `--mode bypass` (the owner's launcher flags)
  is accepted only from [agent-manager](agent-manager.md), the machine manager's wrapper; every other caller is refused,
  and `bypassPermissions`, `danger-full-access` and `--dangerously-skip-permissions` are unknown modes.
- **Directory:** in a git repository, a new worktree at a random path under `~/.local/state/agent-start/worktrees/`,
  detached at `origin/HEAD` (else `origin/main` or `origin/master`; fetch first if it may be stale), or at the current `HEAD` with
  `--here`; `--no-worktree`
  works in `--dir` itself. A worktree of a repository the harness already trusts is trusted too, with the role's copy
  of `agent-trust.py` run by Ansible's python3, and `stop` takes that trust back; any other folder makes the harness
  ask first, which `run` says, and `agent-start attach` answers.
- **Prompt:** the file's text, under a fixed first line and with a closing request to write `$AGENT_RESULT_FILE`, is
  the harness's initial-prompt argument (`claude "<prompt>"`, `codex "<prompt>"`, `agy -i "<prompt>"`; agy runs with
  the failing browser stand-ins first on `PATH`, `BROWSER` pointing at one and empty displays, since a signed-out agy
  opens a sign-in page on every call, and is refused when the stand-ins are missing). The session
  reads the file as it starts, and `run` returns only after that, so the caller may delete it then. The text is in the
  harness's own arguments, but never in agent-start's command line, tmux's or the log
  (`~/.local/state/agent-start/agent-start.log`), which names the file only. The limit is 100 kB: pass paths, not
  content.
- **Result:** `AGENT_RESULT_FILE` is `~/.local/state/agent-start/results/<session>.md`, which `stop` and `reap` keep.
  A Claude session is also asked to message `--report-to` (default: the caller's `CLAUDE_CODE_BRIDGE_SESSION_ID`, a
  `session_…` id, which SendMessage accepts when it appears in the session's own prompt; not tried end to end). A
  coordinator can instead wait with SendMessage's `notify_when_idle`. A session that ends without writing it (the
  harness exits, crashes, or is stopped or reaped) leaves `<session>.failed` beside it: its exit code (none when it
  was stopped or reaped) and last screen. `stop` and `reap` also copy the screen (its last 30 lines) to
  `<session>.screen` before they delete the session's state, and `reap` deletes such notes and screens after 14 days.
  A later session of the same name moves the old files aside. A non-empty `--report-to` with a Codex or agy pair warns
  and is dropped, and so is a result from `--mode read-only` Codex, which cannot write the file: `run` warns, and
  only the `.failed` note comes back. A start that ends at a login or limit screen keeps neither note nor screen.
- **Title:** `--title T` (optional) is the session's readable name, such as "Daniel's Health": at most 4 words, 1-60
  characters, ASCII letters, digits, space and `' - _ . , & ( ) :` only (no non-ASCII look-alikes, blank fillers or combining
  marks; `I`/`l`/`1` and `O`/`0` are accepted), with at least one letter or digit, not starting with `-` or a space,
  not ending in a space and not slug-shaped (`claude-`, `codex-`, `agy-`); anything else is refused, never cleaned
  (`_launch` checks it again). `run` also refuses a title already held by a running session (compared without case,
  with runs of spaces collapsed and trailing punctuation dropped), or equal to a running session's name, because the
  manager addresses a session by its title. Only agent-start
  sessions are checked: a session started by hand or from the app can share a title. A session that has exited or ended
  but is not yet stopped or reaped holds no title, so `list` can show one title twice (`exited:0` and running). The
  name S (`--name`) stays the id that `status`, `attach`, `stop` and `reap` take. The title is data: it is stored as
  `title=` in the session's `meta` and passed as one argument, never through a shell string. Claude gets `--name T`
  instead of S, so `/resume` and Remote Control show it; every pair's tmux window is named T, so `attach` and the status
  line show it for Codex and agy too. `list` has a TITLE column (`-` when none) and `status` shows `title=`
  (`list` ends a title longer than 28 characters with `...`).
  A peer that addressed a Claude session by its slug must now use its title. The C1-control strip in `list` and
  `status` is tested only where `scripts/test-agent-start.py` runs (the Linux lint job's `make test-scripts` shards and a
  developer's machine); the macOS molecule scenario does not run it.
- **Model:** `--model M` (Claude pairs) starts the session on that model; without it the home's setting applies.
  Sonnet for execution work, Opus where judgment is the work (`docs/agent-config.md` § "Context").
- **Folder trust:** nobody answers "trust this folder?" for a started session. A trusted repository passes its trust
  to the new worktree, and a trusted folder covers the plain folders under it. Otherwise a folder of yours with
  nothing for trust to switch on (no `.claude`, `.mcp.json`, `CLAUDE.md`, `AGENTS.md`, `.codex`, `.gemini`, ...;
  `.claude` and `.mcp.json` also not above or below it) is
  trusted until the session is stopped; any other is refused with the reason, unless `run` has a terminal, where the
  session asks and you attach. The helper edits the harness's state file, which a running session of yours rewrites
  all the time: a busy answer is retried 5 times, 0.3 s apart (`AGENT_START_TRUST_RETRY`, in seconds, which the tests
  shorten; also when taking trust back), and a grant still busy with no terminal is a refusal, never a session left at
  the dialog. The search below the folder uses only options BSD `find` has (no `-quit`), and a search that fails
  without finding anything is a refusal too (its folders could not all be read), not a clean folder.
- **Claude in Chrome:** `--chrome` starts Claude with `--chrome`, so it acts in the agents Chrome profile; open
  Chrome there first with `chrome-agents`. The prompt gets a paragraph of browser rules (confirm sends, payments, terms
  and signatures; which sign-ins the session may complete; reopen Chrome with `chrome-agents`). Only with
  `--pair claude/personal` (the extension is signed in to the personal Claude account; never personal2), `--mode auto` (which stops for
  sends, payments, terms and signatures; never `dontAsk` or a bypass), `--group`
  equal to the profile's context (`agents_chrome_context`: `--group work` on a work machine;
  `--group auto` counts as what `delegate group` resolves it to), and not from agent-manager (`AGENT_START_CALLER`
  set, or a manager session's recorded `via=manager`). Refused where `chrome-agents --policy` says to ask first
  (`agents_chrome_ask_first`, true on personal machines by default). `run` and the session's launch both check this,
  except the caller variable, which only `run` sees. Every other Claude session, the manager's bypass sessions
  included, gets `--no-chrome`, so a home with `claudeInChromeDefaultEnabled: true` cannot load it either;
  [chrome.md](chrome.md#agents-and-the-browser).
- **Remote Control:** Claude sessions register when the home's `remoteControlAtStartup` is on, as `run` reports.
  `claude/work` runs on Vertex without it: reach it with `agent-start attach` or a cross-session message. agy has its
  own `--remote-control` flag, which agent-start does not pass.

When the harness exits, the session records its exit code and last screen (`screen.log` in its state directory, which
can hold whatever the screen showed); `status` shows both, and `run` reports a harness that exits at once. After the
settle wait `run` also reads the screen: a Claude, Codex or agy session sitting at a login menu or a usage-limit
screen (the phrases are one list, `STUCK_SCREENS` at the top of the script, and a phrase the prompt file itself holds
is ignored, and the phrase must still be on screen a second later) is ended, its worktree and trust given back,
its screen printed and `run` exits 3, so a caller such as delegate can use another pair; the check sees what
rendered within that wait. `stop` ends
the session and removes its worktree only when it is the session's own random path, the session's state is unchanged
since `run`, the worktree has no changes (untracked and ignored files count, except regenerable caches such as
`__pycache__`) and its `HEAD` is on a branch; otherwise it keeps it and says so. `run` records the worktree in the
session's state as soon as it exists, and `reap` also sweeps worktrees under `worktrees/` older than 5 minutes whose
state directory is gone (a run killed in between, a state directory removed by hand) with the same remove-or-keep
rule, and says nothing about one it keeps: a worktree kept for a reason that later clears (the work is committed to a
branch, the files are gone) is removed by a later sweep. `reap` takes the run lock for each session and each swept
worktree (not at all under `--dry-run`) and looks at the sessions again once it has it, so it never stops a session that is
still starting. `reap` stops sessions that ended (the harness exited) or whose pane is dead, ones that wrote a result and then idled 10
minutes, and ones idle longer than `--older-than` (default 12 h); `--ended-only` stops only the first two kinds, so
a finished session waiting for the owner's confirmation stays. Neither a result file nor an `exited` file ends a live
session. With the machine manager on, a daily timer runs `reap --ended-only` ([agent-manager](agent-manager.md));
otherwise nothing runs it on a timer. A tmux server that cannot be reached is an error, never "ended".

## Refusals

- **Nesting:** `run`, `stop` and `reap` refuse when `DELEGATE_DEPTH` or `AGENT_START_DEPTH` is set, or when the
  working directory or `--dir` is in delegate's runs (`~/.cache/delegate/runs`); delegate's `nodelegate/` shim also
  hides the command from its children. These are guardrails against mistakes, not a security boundary: the same user
  can unset the variables or call the script by path.
- **Accounts:** an unknown pair and a pair whose home or harness is missing are refused. So is a personal2 pair on a
  machine whose `machine.json` says `profile: work` (missing means work; a work machine has no personal2 account), and
  one whose account toggle (`claude_personal2_instance_enabled`, `codex_personal2_enabled`,
  `antigravity_personal2_enabled`) is off, even with a leftover home. `agy/personal2` is also refused on macOS, where
  agy's login is in the Keychain and a second home would share the first account's. So are `claude/work` and
  `codex/work` on a machine whose `machine.json` says `profile: personal` (missing means work), `claude/work` without
  its `work-env`, and `claude/work` with `--group personal`. An explicit `--group personal` is refused where `delegate
  group --strict --dir D` answers `work` (delegate's own floor) or gives no answer (missing, too old, or in conflict).
- **Personal2 data rule:** a personal2 pair takes only data delegate confirms as personal. `--group work`, a group that
  resolves to work, and a guess from the machine's profile alone (exit 4, `group_guessed=1`) are refused, in `run` and
  again at launch from the recorded state: run it from a repository `delegate group` confirms, or use another pair.
- **Requests:** a missing `--dir`; a `--dir` inside or holding an agent home (`~/.claude*`, `~/.codex*`, `~/.gemini*`,
  each pair's configured home), `~/.config/laptop-setup` or agent-start's state, so also `$HOME` itself; a name in use
  (running, or not yet stopped); more than `agent_start_max_sessions` (default 4) running, counted under a lock so
  parallel runs cannot pass it together (Linux: `flock`; elsewhere a symbolic link naming the holder's pid, broken
  when that process is gone, or after 2 s when it names none); and an unknown mode. A command waits 300 s for that lock
  (`AGENT_START_LOCK_WAIT`, in seconds, at least 3), since a run holds it across `git worktree add` and the trust
  checks; `stop`, `reap` and the cleanup after a failed or stuck start wait 30 s at most (a start that cannot get it
  then leaves its session for `reap` and still exits with its own status).
- **Stale or edited state:** the pane runs `agent-start _exec <state dir>`, which launches only a directory directly
  under the state directory, the user's own, mode 0700, not a link, not launched before, with `meta` and `env`
  matching the digest `run` wrote. That digest is an unkeyed SHA-256 the same user can recompute: a guardrail against
  stale or hand-edited state, not a guarantee that `_exec` launches only what `run` made. The mode is checked again
  there against the same allowlist; bypass passes only for state that `run` recorded as the manager's (`via=manager`,
  with a worktree), which a hand-edited state with a recomputed digest could also claim.

## Starting on another machine

v1 is local only. To start a session elsewhere, either the owner starts one from the phone on that machine's getty pair
and gives it the task, or a session there gets a cross-session message asking it to run `agent-start`. With Claude's
`isolatePeerMachines` on, such a message waits for the owner's approval; this repository does not turn it on.

## Verification

`scripts/test-agent-start.py` runs the rendered script against stub harnesses on its own tmux socket: every refusal,
the environment of the session and of the tmux server, the prompt's path through argv and the log, names, worktrees
and trust, the cap under parallel runs, tampered state, list, status, stop and reap, and the Linux and macOS start
paths. Its tests are grouped in classes (one Ansible render each) that `scripts/run-tests.py` runs side by side; run with no
arguments the script does the same, one process per class (`AGENT_START_TEST_SERIAL=1`: one process, `JOBS`: how many
at once). `make smoke-test` reports `agent-start` (WARN while it is missing or broken).
