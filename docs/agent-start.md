# agent-start: start an agent session with a task

`~/.local/bin/agent-start` (template `roles/claude/templates/agent-start.j2`, bash 3.2, deployed by the claude role with
the agents chunk) lets an agent or a person start another agent session on this machine with a task, unattended, and
get back a result file. It is not an LLM and runs nothing while idle. [agent-getty](agent-getty.md) covers sessions the
owner starts from the phone; `delegate` covers short side runs that return a file.

```text
agent-start run --pair claude/personal (--content open|internal|personal|auto | --group work|personal|auto) --dir ~/src/x --name fix-ci --prompt-file /path/task.md [--title "CI
Fixes"]
                [--mode M] [--model M] [--here | --no-worktree] [--report-to ADDR] [--chrome] [--via swarm] [--add-dir D]... [--settings
                FILE] [--keep]
agent-start check ARGS            # the same arguments as run: validates, prints one line, creates nothing
agent-start resume S --session-id UUID [--pid P]   # continue a claude session this script started
agent-start restart S --handoff FILE [--pid P]     # a fresh conversation for it, from its handoff
#   [--transcript T --size N]                      # refuse if the transcript is no longer N bytes (needs --pid)
agent-start revive [S] [--dry-run]                # continue kept session S, or those cut off
agent-start wait S [--timeout SECONDS]             # block until S wrote its result, or ended without one
agent-start list | stalled | status S | attach S | stop [--if-no-typing] [--if-dead] [--if-swarm PAIR DIR] S | reap [--older-than 12h | --ended-only]
[--dry-run]
```

`run` also takes `--mode M` (default `auto`), `--model M` (claude pairs), `--here` or `--no-worktree` (where it works),
`--report-to ADDR` (who a Claude session messages when done) and `--chrome` (claude/personal only), all under
[What a session gets](#what-a-session-gets); `--via swarm`, which only the swarm reconciler passes
([Sessions the swarm owns](#sessions-the-swarm-owns)); `--add-dir D` (repeatable:
[Extra folders](#extra-folders---add-dir)) and, for claude pairs, `--settings FILE` ([Posture files](#posture-files---settings)).

`run` and `check` refuse control characters in the paths for `--dir`, `--add-dir`, `--settings` and `--prompt-file`,
including in resolved directory names. For `--prompt-file`, only the parent directory is resolved for this check.
If the prompt file itself is a symbolic link, the check does not inspect its target path.
They also refuse a directory if they cannot safely resolve an existing agent home, laptop-setup config directory
or the existing part of the agent-start state path to check for overlap.

## What a session gets

- **tmux:** a detached session in agent-start's own server, on the fixed socket `~/.local/state/agent-start/tmux.sock`
  (not a getty pair's server, which a pair's stop kills; `TMUX_TMPDIR` and `XDG_STATE_HOME` do not move it). It is
  named `<pair>-<dir>-<name>` (other characters become `_`). On Linux the server runs in its own systemd scope, so it
  outlives the unit of whoever started it. Every tmux client runs with the allowlisted environment only, so a new
  window (C-b c) gets nothing else either.
- **Umask:** 022 where no one else can enter `$HOME`, else 077 (agent-start's own logs and state stay 077; the rule, the Mac case
  and what to change are in [agent-config.md](agent-config.md) § "Agent temp space"). The harness sets it itself at launch, so
  sessions started after an apply get it even in a tmux server that is already running; earlier ones keep 077 until they end.
- **Account:** the pair's home, as the launchers set it: `claude/personal` (`cper`), `claude/work` (`cwork`'s
  `work-env`, Vertex), `codex/work` and `codex/personal` (`owork`, `oper`), `agy/personal` (`gper`), and on a personal machine only
  `claude/personal2`, `codex/personal2` and `agy/personal2` (`cper2`, `oper2`, `gper2`: the second person's own accounts, which
  she has consented to; `agy/personal2` runs with `--gemini_dir` and, as `gper2` does, a null session bus on Linux and
  `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` on macOS (agy's file token store, so its login is not the Keychain item `gper` uses),
  and the personal2 sessions need their homes, `~/.claude-per2`, `~/.codex-personal2` and `~/.gemini-per2`, and their
  account toggles on). Any harness may start there, in any `--mode`, with no pacing: the owner waived read-only runs
  and quota pacing for starts (delegate keeps its own). Only the data rule holds, below. The pair and
  `--group` are separate: a personal account on work data (`--pair claude/personal --group work`) is the usual case
  and starts plainly; the group is what the session is told (`AGENT_DATA_GROUP`) and the floor agent-start holds
  personal2 and `--chrome` to. It does not route delegated runs: `delegate run` takes its data rule from `--content`
  ([delegate](agent-config.md)). `--group auto` asks `data-group --dir D` (see **Data group** below; D with links
  resolved, as `pwd -P` gives it) and uses its one-word answer. Exit 4 means only the machine's profile says personal:
  the session starts as personal (`group_guessed=1` in its state) without `AGENT_DATA_GROUP`, so nothing reads it as
  confirmed (a personal2 pair is refused on it, and such a session never gets `--chrome`: start it from a repository of
  yours). `run` asks again for the new worktree, whose remotes can differ from D's (submodules not checked out, another
  commit), and refuses unless it too is a guess or work. An explicit `--group personal` asks the same and is refused
  unless data-group answers personal (exit 0, exported) or only guesses (exit 4, handled as above); `--group work` is
  exported as given. A `--dir` inside a submodule, whose worktree cannot see the superproject, a missing helper, any
  other non-zero exit or any other output is a refusal that names its reason and asks for `--group work` (an explicit
  personal takes the same checks, so it cannot get past one).
- **Data group:** `data-group` (`~/.local/libexec/agent-start/data-group`, from
  `roles/claude/files/agent-data-group.py`) answers work or personal for a folder, from its git remotes and
  `~/.local/share/laptop-setup/machine.json`. Work: a `work_dirs` folder; a remote or submodule URL of the
  repository, its superprojects, submodules or enclosing repositories in `work_orgs`; a GitHub repository that was
  transferred to one or forked from one (also while `gh` cannot say, when `work_orgs` is set); a repository git cannot
  read. Personal: every such URL is a `personal_owners` GitHub repository that `gh` confirms is neither moved to nor
  forked from someone else. Anything else is the machine's profile: work, or exit 4 on a personal machine. `gh` is
  asked at every start and nothing is kept, so a transfer is seen at once.
  With `--content`, an `internal` that is only a fail-closed answer for a `gh` outage exits 5 (the
  strict answer is still printed): a caller that needs a confirmed class, such as a scheduler's checkout class, refuses it;
  `agent-start` takes it as internal. Exit 6 (with `--content`) means git could not read a repository in the folder: the class
  is unknown, `internal` is printed and `agent-start` refuses it (unless `work_dirs` already makes the folder work).
  `--content --strict` also exits 4, printing nothing, for an `internal` that only a work-profile machine's profile gave (an
  older helper rejects the flag with exit 2): exit 0 then always means a confirmed answer. Where it cannot tell which rewrite a
  submodule's clone would use, it takes the one that finds work. It guards against starting on the wrong account by
  mistake, not against a repository or git config written to fool it. It does not look below `D`: a work clone
  nested, untracked, in a personal checkout is not seen. It replaces `delegate group`, which stopped
  judging folders (it prints `personal` for any). This folder group (work or personal) is not delegate's
  `--content` mark (`personal`, `internal`, `open`): with `--group` it covers only the folder, `work` includes public work
  code and `personal` your own public repositories, and a personal account still starts in a work folder. `--content`
  (see **Data classes**) is the delegate-style mark: it asks `data-group --content`.
- **Environment:** built from an allowlist (`HOME`, `PATH`, locale, display, `SSH_AUTH_SOCK` and the like), plus
  `AGENT_DATA_GROUP` (`--group`, unless data-group only guessed, for auto or personal), `AGENT_DATA_CONTENT` (`--content` only),
  `AGENT_START_DEPTH=1`, `AGENT_START_SESSION`, `AGENT_RESULT_FILE`, who it is (`AGENT_HARNESS`, `AGENT_ACCOUNT`: the pair is
  `HARNESS/ACCOUNT`), `AGENT_NAME` (what `--name` gave the harness: the title, else the session's name, as Claude's session
  registry holds it), `AGENT_START_DIR` (the folder it started in) and, for Claude, `AGENT_REPORT_TO`. Nothing else
  from the caller or the tmux server: no other account's variables, no `DELEGATE_DEPTH` (a started session
  is a root, so it may delegate) and no caller session or messaging variables.
  `claude/personal` and `claude/personal2` sessions run with `ENABLE_CLAUDEAI_MCP_SERVERS=false`, as the manager does: the account's
  claude.ai
  connectors (mail, calendar, travel and the like) put about 130 deferred tool names and their instructions, about
  4k tokens, into every turn of an interactive session (measured with `/context`, December 2026; a `claude -p` run does not load them).
- **Mode:** an explicit flag, default `auto`: Claude `--permission-mode auto`; Codex `--approve-for-me` (its reviewer
  answers approval requests, in the `workspace-write` sandbox, which has no network by default), or `read-only`
  (`--sandbox read-only --ask-for-approval never`); agy `--mode=auto`. `--mode bypass` (the owner's launcher flags)
  is accepted only from [agentd](agentd.md), the machine manager's wrapper; every other caller is refused,
  and `bypassPermissions`, `danger-full-access` and `--dangerously-skip-permissions` are unknown modes.
- **Directory:** in a git repository, a new worktree at a random path under `~/.local/state/agent-start/worktrees/`
  (`--via swarm`: a [fixed one](#sessions-the-swarm-owns)),
  detached at the remote-tracking ref `origin/HEAD` (else `origin/main` or `origin/master`; fetch first if it may be stale),
  or at the current `HEAD` with
  `--here`; `--no-worktree`
  works in `--dir` itself. Developer sessions dispatched by [agentd](agentd.md) require a worktree in the same
  repository that agentd checked. If the checkout disappears, an enclosing repository cannot take its place.
  A worktree of a repository the harness already trusts is trusted too, with the role's copy
  of `agent-trust.py` run by Ansible's python3, and `stop` takes that trust back; any other folder is trusted for the
  session too (§ "Folder trust"), unless it is not yours or others can write it.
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
  `--name` is the suffix of the session name S that run prints
  (`session: S`): `status`, `attach` and `stop` take that full S (`reap` takes none). The title is data: it is stored as
  `title=` in the session's `meta` and passed as one argument, never through a shell string. Claude gets `--name T`
  instead of S, so `/resume` and Remote Control show it; every pair's tmux window is named T, so `attach` and the status
  line show it for Codex and agy too. `list` has a TITLE column (`-` when none) and `status` shows `title=`
  (`list` ends a title longer than 28 characters with `...`).
  A peer that addressed a Claude session by its slug must now use its title. The C1-control strip in `list` and
  `status` is tested only where `scripts/test-agent-start.py` runs (the Linux lint job's `make test-scripts` shards and a
  developer's machine); the macOS molecule scenario does not run it.
- **Model:** `--model M` (Claude pairs) starts the session on that model; without it the home's setting applies.
  Sonnet for execution work, Opus where judgment is the work (`docs/agent-config.md` § "Context").
- **Folder trust:** nobody answers "trust this folder?" for a started session, and no folder needs trusting by hand
  first. A trusted repository passes its trust to the new worktree, and a trusted folder covers the plain folders under
  it. Any other folder is trusted until the session is stopped, whatever it holds (`.claude`, `.mcp.json`, `CLAUDE.md`,
  `AGENTS.md`, `.codex`, `.gemini`, ..., there or around it): `run` writes the grant for that exact folder (or the new
  worktree) into the harness's own state file, for Claude, Codex and Antigravity alike, and takes it back at stop. The one
  guard is another user planting such files or swapping the folder: one that is not yours, or that others can write (it,
  or a folder between it and the start), is refused with the reason, unless `run` has a terminal, where the session asks
  and you attach. The other guard is for Codex: a folder (or worktree) the owner's `config.toml` lists with a `trust_level` that
  is not `trusted` is never trusted over that choice: `run` and `check` refuse it with nobody at a terminal, and a terminal may
  answer. This includes the requested subfolder even under a trusted repository, and the start subfolder in a new
  worktree. `check` can check that second path in advance for swarm sessions, whose worktree names are predictable.
  A group counts as others unless it is your private group (Fedora's; on macOS `staff` is shared, so a
  group-writable folder is refused). The folders above it up to your home folder must be yours or root's and not
  writable by others (a sticky `/tmp` is fine) and hold no `.claude`, `.mcp.json`, `CLAUDE.md`, `CLAUDE.local.md` or
  `GEMINI.md` of someone else's; under a sticky folder such as `/tmp`, someone may still plant one after the check. The
  helper edits the harness's state file, which a running session of yours rewrites all the time: a busy answer is
  retried 5 times, 0.3 s apart (`AGENT_START_TRUST_RETRY`, in seconds, which the tests shorten; also when taking trust
  back), and a grant still busy with no terminal is a refusal, never a session left at the dialog.
- **Claude in Chrome:** `--chrome` starts Claude with `--chrome`, so it acts in the agents Chrome profile; open
  Chrome there first with `chrome-agents`. The prompt gets a paragraph of browser rules (confirm sends, payments, terms
  and signatures; which sign-ins the session may complete; reopen Chrome with `chrome-agents`). Only with
  `--pair claude/personal` (the extension is signed in to the personal Claude account; never personal2), `--mode auto` (which stops for
  sends, payments, terms and signatures; never `dontAsk` or a bypass), `--group`
  equal to the profile's context (`agents_chrome_context`: `--group work` on a work machine;
  `--group auto` counts as what `data-group` resolves it to; with `--content` the folder must be confirmed personal, not open),
  and not from agentd (`AGENT_START_CALLER` set, or a manager session's recorded `via=manager`; a `--via swarm` session is
  not the manager). Refused where
  `chrome-agents --policy` says to ask first (`agents_chrome_ask_first`, true on personal machines by default). `run` and
  the session's launch both check this, except the caller variable, which only `run` sees. Every other Claude session,
  the manager's bypass sessions included, gets `--no-chrome`, so a home with `claudeInChromeDefaultEnabled: true` cannot load it either;
  [chrome.md](chrome.md#agents-and-the-browser).
- **Remote Control:** Claude sessions register when the home's `remoteControlAtStartup` is on, as `run` reports.
  `claude/work` runs on Vertex without it: reach it with `agent-start attach` or a cross-session message. agy has its
  own `--remote-control` flag, which agent-start does not pass.

When the harness exits, the session records its exit code and last screen (`screen.log` in its state directory, which
can hold whatever the screen showed); `status` shows both, and `run` reports a harness that exits at once. `status` shows
`checked: yes` only after a readable startup screen passed for the current run or restart. Resume skips that check
because the screen can include earlier conversation text.

After the settle wait `run` also reads the screen: a Claude, Codex or agy session sitting at a login menu or a usage-limit
screen (the phrases are one list, `STUCK_SCREENS` at the top of the script, and a phrase the prompt file itself holds
is ignored, and the same phrase must still be on screen a second later) is ended, its worktree and trust given back (when
the lock stays taken or tmux does not confirm the end, the session is left in place and the last line says `; left in
place: NAME`), its screen printed and `run` exits 3, so a caller such as delegate can use another pair; the check sees what
rendered within that wait. If the pane or process listing fails or a live pane's command or child's start time cannot be read,
`stop` leaves the session in place. If a process query fails after tmux closes the session and the process is still live,
`stop` keeps the session record, worktree and trust.

Each launch records the time, harness PID and process start identity in `launched` before executing the harness.
Linux uses the boot ID and process start ticks. macOS uses the UTC start time from `ps`. After losing tmux,
`revive`, `resume`, `restart` and cleanup check this identity under the run lock. A reused PID is safe.
If the harness survives, wait for it to exit before retrying. If the check fails, inspect the process and
restore access to the record before retrying. Older timestamp-only records retain the previous behaviour.

Once the processes have ended, `stop` removes the worktree only when it is the path `run` made for the session, the session's state is unchanged
since `run`, the worktree has no changes (untracked and ignored files count, except regenerable caches such as `__pycache__`,
and so does a file marked assume-unchanged or skip-worktree), its `HEAD` is on a branch, a remote's or a tag (a stash is none)
and it has no merge, rebase, cherry-pick, revert or bisect under way and no commit on no branch that a checkout left behind;
otherwise it keeps it
and says so, in a sentence and in a line a program can match, `kept-worktree: <path>` on its own line of stdout (
the exit code stays 0). `stop --if-no-typing` refuses, under
the same lock, a session where a key was pressed in an attached terminal within the last hour, or where tmux does not say
who is attached; an open window alone does not count, but a control-mode client (`tmux -CC`) does, as its keys cannot
be told apart. Not seen: keys pressed after that look, and keys pressed in the same
second the terminal attached (tmux keeps whole seconds).
`stop --if-swarm PAIR DIR` refuses anything but a session the swarm started on that pair with that `--dir`, so another's
session that took the name since the caller looked is not stopped; `agentd stop NAME` passes both. `stop --if-dead`
refuses a session that runs: `ensure` passes it, so one resumed after its last look is left alone. `run` records the
worktree in the
session's state as soon as it exists, and `reap` also sweeps worktrees under `worktrees/` older than 5 minutes whose
state directory is gone (a run killed in between, a state directory removed by hand) with the same remove-or-keep
rule, and says nothing about one it keeps: a worktree kept for a reason that later clears (the work is committed to a
branch, the files are gone) is removed by a later sweep. The sweep also takes the earlier worktrees of a standing agent,
moved aside when it started again, while the agent runs. `reap` takes the run lock for each session and each swept
worktree (not at all under `--dry-run`) and looks at the sessions again once it has it, so it never stops a session that is
still starting. Before reaping or parking a session it checks for a pending recovery in `~/.local/state/agentd/restarts.json`
and checks again under the lock. This keeps the session available for a fallback `resume` until `agentd-restart` clears
the entry or its six hours run out. An explicit `stop` still ends it.
For ordinary sessions, `reap --ended-only` selects sessions that ended or whose sole pane is dead. Without that flag,
`reap` also selects sessions that idled 10 minutes after their last result update or longer than `--older-than` (default 12 h).
Idle means no output on the screen. For `--keep` sessions with a result and 12 idle hours, even `--ended-only` can park
the session. The process ends, but the record and worktree stay for `agent-start revive S`.
Neither a result file nor an `exited` file ends a live session. With the machine manager on, a daily timer runs `reap --ended-only` ([agentd](agentd.md));
otherwise nothing runs it on a timer. A tmux server that cannot be reached is an error, never "ended". `reap` in every
form (`--dry-run`, `--ended-only`, `--older-than`, and the manager's passthrough) skips a session that is the swarm's
([below](#sessions-the-swarm-owns)); `reap --dry-run` says `skip S (via=swarm)` for each, and `list` marks its pair
`+swarm`.
A `--keep` session is skipped too. If a failed start leaves either kind in place, use `agent-start stop S`.

## Data classes: `--content`

`--content open|internal|personal|auto` (instead of `--group`; give one) is the session's data mark, the same three words as
delegate's `--content`. `data-group --dir D --content` answers it for the folder, and the table below holds the rules.
Policy of the owner, 2026-12-17: upstream open-source work is `open` and may run on a work or a personal account,
internal-only work is `internal` and runs on work accounts only, and
personal data runs on personal accounts only.

| Mark | The folder is | Pairs that take it |
| --- | --- | --- |
| `open` | every remote is a public repository an `open_orgs` entry names (first bullet) | any pair except `*/personal2` |
| `internal` | what `--group` calls work, a mix, or anything not confirmed open or personal | `claude/work`, `codex/work` only |
| `personal` | every remote is a `personal_owners` repository `gh` confirms (else a `guessed=1` profile guess) | no work pair |

`*/personal2` stays refused for `open` until the owner loosens it: it is another person's account.
`internal` is a `work_dirs` folder, a `work_orgs` remote, a repository git cannot read, a folder that is no repository, a
private or unconfirmed remote, or anything unknown on a work machine.

- **Open has one source:** every remote of the repository, its superprojects, submodules, enclosing repositories and every
  repository anywhere in the tree around it, bare ones too (found by a walk from the outermost enclosing repository, with no
  depth limit; a nested one's declared submodules count) is a
  GitHub repository `gh` says is public now and the `agent_open_orgs` list names (`github.com/OWNER` or
  `github.com/OWNER/REPO`, no `.git`; an entry matches that exact owner and repository, case-folded; a fork counts when what it
  forks is named and public). A remote counts only as a plain `https://github.com/OWNER/REPO` (port 443 or none), an `ssh://`
  URL for it (port 22 or 443) or `[user@]alias:OWNER/REPO` for an ssh alias that reaches github.com: any other scheme, port,
  query, fragment, extra path or odd user information is not open, because git and the parser could read it differently. A
  work org beats an open entry on every name `gh` returns (the repository, its parent and its source), and a `work_dirs`
  folder is open only under that rule. A nested repository without a remote, a folder that cannot be read, a link leaving the
  tree, more than 20000 folders, or a transport the URL does not show (`core.sshCommand`, `core.gitProxy`, `GIT_SSH*`, or
  such or `insteadOf` config in `GIT_CONFIG_*`, in any repository it reads) make it not open; a work remote found anywhere
  in the tree still makes it `internal`. The list is in `group_vars/all/vars.yml`, extended in `config.yml`, and the common
  role writes it to `machine.json` as `open_orgs`. Nothing is open by a guess, a name or the profile; `gh` is asked at every
  start and every launch, nothing is kept, so a
  transfer or a repository made private is seen at once. A new worktree must fit the mark too.
- **A declared mark is never looser than the folder's:** `open` needs a folder that is open (not a guess); `internal` is refused
  on a folder confirmed personal; `personal` is refused on a folder that is internal, and on `*/personal2` the folder must be
  confirmed personal (an open folder is not). Stricter is fine (`internal` or `personal` on an open folder). `auto` takes the
  folder's mark. Every `--add-dir` folder is asked about too and must fit the mark. A submodule's declared mark is
  `internal` only (`--content internal`); any other is refused.
  Under the legacy `--group personal|auto`, a `*/personal2` pair also refuses a folder (and each `--add-dir`) that the
  `--content` question calls internal or unknown.
  Under the legacy `--group work` (or `auto` resolving to work), a `claude/work` or `codex/work` pair refuses a folder (`--dir`, each
  `--add-dir`, the new worktree, and again at launch for the recorded folders and the working directory) that the `--content` question
  confirms as the owner's personal data. It is not a guarantee: a folder data-group cannot judge, or reads as internal on a guess
  (no repository, gh unavailable) or a missing data-group, passes, as the legacy form always did: this differs from the refusal
  of the `--content` form on purpose, since the check only adds a question the legacy form never asked. Use `--content internal` for
  the strict check.
- **The prompt is the caller's:** the mark is the folder's. The prompt file and the text it holds are not classified, so a
  caller that puts non-public text in the prompt of a session it marks `open` (or `auto` resolving to it) vouches for it.
- **Limits, by design:** the mark is about where the clone came from. Local commits that were never published in an allowlisted
  clone still read `open`, as do loose untracked files that are no repository; a launch needs `gh` to answer (offline, a
  resume of an open session is refused: fail closed); and an unknown remote on a personal-profile machine is a `guessed=1`
  personal under `auto`, as `--group auto` guesses.
  Legacy `--chrome --group personal` without `--content` does not look into nested repositories.
  A checkout whose `.gitmodules` was edited or emptied after it was committed shows only the edited copy. A branch whose
  `branch.*.remote` is a URL (as `git push -u` with a URL leaves) never reads open: it fails closed. A work-org URL there makes the
  folder internal, as a remote would, for a linked worktree's shared config too.
  The folder's own `core.sshCommand`, `core.gitProxy` and similar keys are read for `open` only; `personal` is judged by the
  remote's owner.
  A folder git cannot judge (an unreadable repository or `.gitmodules` in it) prints `internal` and exits 6 (class unknown):
  launchers refuse it and a strict caller never sees 0
  (unless `work_dirs` already makes the folder work).
  A linked worktree of the folder's own repository (such as a subagent's under `.claude/worktrees`) shares its config: it is
  judged with the folder, and only the `branch.*.remote` lines that shared config itself holds are left out: anything else
  (an include, `config.worktree`, `.lfsconfig`, its `.gitmodules`) still counts.
  A symlink inside the folder to a parent of a `work_dirs` folder (`/`, `~`) makes the folder work: over-strict, on purpose.
  The mark is about the REMOTE and where the clone came from, not the files in it. `open` also needs the repository to share
  history with the GitHub repository each remote names (one of its root commits is there, asked of `gh`): a `git init` with
  a remote added later is not a clone and stays internal; `gh` unable to say reads as no mark. A public fork of a listed
  upstream counts as open (judged by what it forks). Every URL of every remote (fetch, push, extra) and every repository
  in the tree around the folder is checked against its own history, replace refs ignored and a legacy `info/grafts` file
  refused. A copied upstream root with new commits on top looks like a clone with unpublished work and passes. A clone with
  only an orphan or unborn HEAD, or whose shared root is beyond the first eight roots, reads internal. The agent cannot write
  `machine.json` (`claude_deny_write_only`).
  So internal notes must never live untracked or unpublished inside an allowlisted clone: keep them in a folder of their own.
- **Where it shows:** `check` prints `content=C` after `pair=` (only with `--content`), the session gets `AGENT_DATA_CONTENT=C`
  next to `AGENT_DATA_GROUP` (work for open and internal, personal for personal; neither when only the profile guessed), and
  `meta` records `content=C`; launch asks `data-group` about the folder and every added folder again and checks the table's
  rules from it.
- **`--group` is unchanged:** a personal pair on work data starts as before, and a folder under a `work_dirs` entry stays
  `work` there; only `--content` applies the table.

## Kept sessions: `--keep` and `revive`

`run --keep` (claude pairs, not with `--via swarm`) is for a session the owner comes back to, such as a developer's
draft fix. It need not keep running. The first message tells it to stay after writing its result; `reap` never removes
it, and `list` marks its pair `+keep`. Once it has a result and has idled 12 hours, `reap` (the daily one too) parks
it: the process ends, the record and worktree stay. It waits while a terminal attached within the hour or someone typed
in an attached one within the hour (an older window alone does not hold it; a control-mode client does). Only `stop S`
releases it.

The launch names the conversation itself (`--session-id`) in `conversation` in the session's state directory, and
agent-handoff's SessionStart hook rewrites that file on `/clear`. Before switching IDs the launcher saves the current
ID in `conversation.prev`. If the backup fails, the current ID stays in place and the new harness does not start.
If tmux reports a failed start after the replacement has already exited, the launcher restores the previous ID
once it confirms the session is gone.
`/resume` typed inside the session, which switches
conversations, is not followed. On a resume the hook tells the session to refresh its pull request before answering.

`agent-start revive S` continues kept session S, as `resume` does, whenever asked; it says `running` when S already is.
Without S it continues each kept session that was cut off: not running, no result yet, and no exit code of its own (a
reboot or logout took the tmux server; a session the owner quit stays ended). With the machine manager on
([agentd](agentd.md)) that runs at login: `agent-start-revive.service`, or `com.<user>.claude-agent-revive` on macOS.
Of the ones that share a title only the newest is tried, and none while a running session has that title: the others
are superseded and parked, so that only `revive S` brings them back, even when the newest then fails to start. A running
one-shot (no `--keep`) under the title holds them back without parking them.
A sole dead pane releases the title. If tmux times out checking sessions, a possible owner's panes or dead pane
removal before launch, the sweep defers that title without parking either session and continues with other titles.
Each failure counts toward the login retry limit.
`--dry-run` only names them. A login try leaves a `revive-try` mark (seconds to run, tries made) that makes the next
revive count the session as cut off whatever exit code a harness that failed left. The launch takes the mark away when
its harness has run a minute (`AGENT_START_RAN`) or someone typed in its terminal, so a later quit by the owner stays a
quit, and the sweep waits for that: a harness that ends sooner fails the sweep (exit 1), and the unit tries again. After
96 login tries (`AGENT_START_REVIVE_TRIES`, 8 hours; counted afresh when the last was over 6 hours ago) the sweep
leaves the session (exit 0, said on stderr); `agent-start revive S` tries it by name. A `resume`, `restart` or by-name
revive takes the mark away. Only the sweep at login retries a missing folder (for example, a late mount).
Each such try counts toward the same limit and leaves the title available. A symlink, an invalid record or exhausted
tries can cause a permanent refusal (exit 4 inside the sweep). A by-name revive fails immediately on a missing folder.
`--dry-run` prints `left: S (reason)` for a missing folder or exhausted tries so agent-swarm does not count the session as coming back.
A dry run starts nothing, so a session may ask it (agent-swarm's plan does); the real revive refuses nested callers like `run`.

Claude Code deletes transcripts idle for `cleanupPeriodDays` (30 by default), so a caller that keeps a session longer
must keep its transcript fresh.

## `wait`

`wait S [--timeout SECONDS]` blocks until session S wrote its result file (prints `result: PATH`, exit 0), or ended with no
result (exit 1), or the deadline passed (exit 124; `SECONDS` is 1 to 43200 with no leading zero, default 2700). It only reads, so it
takes no lock and a nested session may run it. Whichever harness the caller runs on, one background `agent-start wait S` replaces a
hand-written poll of the result path. Exit 1 is also an error (no such session, tmux unreachable: the reason is on stderr); the session
ending reads `S ended with no result` on stdout, then `failed: PATH` when its failure note exists. A resumed session's earlier result
counts as done. A `restart` or `resume` of S in that moment reads as ended: wait again after it.

## `stalled`

Names the running sessions that look stuck, one tab-separated line each (session, pair, kind, detail); nothing when none
does. It changes nothing and prints no screen text. A session counts only once its screen has not changed for 5 minutes:

- `login`, `error`, `unchecked` or `limit`: the bottom of its screen shows one of the sign-in or usage-limit phrases
  `run` looks for at the start, unless the phrase is in the session's own prompt file (agentd deletes its copy).
  A sign-in phrase alone proves nothing, so the account is asked (`claude auth status`, `codex login status`, at most 20
  seconds): `login` when it says it is signed out; `error` when it is signed in or cannot be asked (agy, `claude/work`);
  `unchecked` when it gives no answer. The status is what the harness holds locally, so a token revoked at the service but
  still stored reads as signed in: `error`, listed only.
- `limit-menu`: a limit phrase over that menu's own option, and claude says the session waits for a key. Claude Code (seen
  with 2.1.358) goes on by itself
  after a limit that resets within a day (`limit`). For a later reset, a weekly limit say, it opens a menu and waits, after
  the reset too; the session's own timers do not run while the menu is open.
- `hung`: claude calls the session's own process busy, yet its screen has not changed for 30 minutes. Claude only.
- `waiting`: claude says the session waits for an answer (a permission prompt, a question) and its screen has not changed for
  30 minutes. Claude only.

`agentd list` and the manager's upkeep read it ([agentd](agentd.md)).

## `resume`

`agent-start resume S --session-id UUID` continues conversation UUID (`claude --resume UUID`) of session S, which
agent-start started: the same folder, sealed environment, mode, model, title and extra folders, with no first message (the
conversation holds it). S must have a state directory here and a claude pair; any other session is refused, as are a
tampered state directory, a folder that is gone and a bad id (a lowercase UUID). The caller names the conversation
(`agentd-recover resolve SELECTOR` prints its `id` and account, read from `claude agents --json`); resume checks only its shape.

Each new `run` writes a generation UUID to `meta`. It stays the same across launch attempts, including a fresh
conversation. For unattended restarts and recovery, `--generation UUID` must match under the run lock. A dash
matches only an older record without a generation.

A running harness gets SIGTERM, only the child of the session's own `_launch`, and `AGENT_START_RESUME_WAIT` seconds
(default 20) to end. If it stays, resume exits 1 and starts nothing: it never sends SIGKILL. A session whose process died
resumes the same way. The run lock is held across the stop and the start, `resume` refuses nested callers as `stop`
does, and the launch reads the id back from `resume` in the state directory (a bad value never starts the harness).
With `--pid P` (agentd-recover passes the process it found) the harness of a running S must be exactly P, and a dead S is
refused while P still runs. A resume pinned to a matching generation UUID can proceed if `launched` records P
and its start identity shows that a different process now holds P.
A result file the session wrote before stays: a plain `reap` stops a resumed session that idles 10 minutes after it. A launch
that dies before the harness starts leaves only `error` in the state directory, no failure note. The wait is at most 25 seconds.
Remote Control follows the home's `remoteControlAtStartup`, as for `run`; resume does not check that it attached.
It exits 1 when the harness does not start or exits at once.

## `restart`

`agent-start restart S --handoff FILE` stops session S as `resume` does (same checks, `--pid` included) and starts a
fresh conversation in its folder with the same environment, mode, model, title and extra folders. Its first message says
to read FILE and continue, names the original prompt file while it can still be read (a manager start deletes its
relay file), and keeps `run`'s footer (result file, `--report-to`). FILE
must be a named session's handoff: a plain `named-*.md` file directly in `~/.local/state/agent-handoff/`. With
`--transcript T --size N` (an unattended caller) it also refuses when T is no longer N bytes or a key was pressed in a
terminal attached to the session within the last hour (an open terminal alone does not
count; a `tmux -CC` client does). A session that wrote its result is done and is refused (a kept or swarm-owned one excepted; boot
revival skips any with a result). It waits for the harness
to stay up as `run` does: exit 3 when it sits at a sign-in or usage-limit screen, 1 when it exited. It prints the new
harness's pid (`pid=N`). With `--transcript` it prints `signalled: P` as soon as it sends SIGTERM to P.
`agentd-restart` is its caller ([agent-config.md](agent-config.md) § "Restart before
compaction"). Claude sessions only.

## `check`

`agent-start check ARGS` takes the arguments of `run` and goes through the same validation code, so it refuses what `run`
refuses with the same words and exit code (a bad pair, mode, name, `--via`, prompt file, `--dir`, the personal2 data rule,
a folder `data-group` answers work for, `--chrome` conditions, a manager session without a repository, a folder that holds
`agent-start`'s state, a worktree base that does not exist, and the trust refusal for a session without a worktree:
a folder that is not yours or that others can write).
Where `run` would go on to take the lock and make anything, `check` stops: it creates no state directory, lock,
worktree or tmux server, starts no harness and changes no trust file. Its one side effect is the
question `--group auto` and `--group personal` ask: `data-group` can
call `gh`, as it does in `run`, and its reason passes through a file in `$TMPDIR`, removed at once. It prints one line
and exits 0:

```text
ok pair=claude/personal group=work mode=auto trust=trusted unchecked=lock,name,worktree
```

With `--add-dir` on a claude pair the line also has `add_trust=` after `trust=`.

- `group` is the resolved group (`--group auto` asks `data-group` as `run` does); the word `guessed=1` follows
  `mode` and `trust` when only the machine's profile says personal.
- `trust` is `trusted` (the folder or one above it is trusted already), `untrusted` (`run` would grant trust to the folder,
  or refuse one that is not yours or that others can write; an answer the helper cannot give counts as not trusted, as for `run`) or `unknown`
  (no helper or no state file). For Codex it is also `declined` when the state file already lists the folder with a `trust_level` that
  is not `trusted` (or a table without one): that is the owner's choice, so with nobody at a terminal `run` and `check` refuse it and
  change nothing in the file. It is read only. `add_trust` is the same for the `--add-dir` folders together:
  `untrusted` when any is (`run` would grant it, or refuse, and `check` refuses with `run`'s words), else `unknown`
  when any is, else `trusted`.
  For a session without a worktree (`--no-worktree`, or a folder that is no repository) `check` also gives `run`'s
  refusal for an untrusted folder that is not yours or that others can write when nobody is at a terminal. For a new
  worktree that refusal shows only in the worktree itself.
- If the caller's `TMPDIR` cannot be written, `check` still asks `data-group` (it only loses its reason on a refusal).
- `unchecked=` names what `check` cannot predict, because it depends on the moment or on the new worktree: the run lock, a name or title
  in use, and the refusals only
  a new worktree shows (a guessed group read again there, folder trust with nobody at a terminal).
  A later `run` can still fail on any of them.

## Sessions the swarm owns

`run --via swarm` marks a session as one the swarm reconciler started. Only `swarm` is accepted, and `fleet` as its old name (any other
value,
including `manager`, is refused with exit 2), and not together with `--mode bypass`. The mark is written into the
session's `meta` before the digest is made, so editing it later fails the digest and `_exec` refuses the state; the
launch (`_launch`) also refuses any `via` other than empty, `manager` and `swarm`. `--via ''` is accepted and means no
via. It changes four things only:

- `reap` skips the session (all modes). Only `stop` (which works on it as on any session) or the reconciler ends it:
  not the 12 h idle rule, not `--ended-only` or the daily timer, so a swarm session whose tmux has died keeps its state
  directory and kept worktree until one of them runs. Where this
  shows: `reap --dry-run` prints `skip S (via=swarm)` and `list` writes `+swarm` after the pair. A `via=swarm` line added to a session's
  `meta` by hand, with no digest redone, does not exempt it.
- It is not the manager's: it gets no worktree rule (`--no-worktree`, `--here` and a plain folder work as for any
  session) and counts as no manager in the `--chrome` rules, which apply as to any `claude/personal` session.
- Its new worktree is at `worktrees/<session>.swarm0`, the same path for the same session name, so a restart starts in
  the same folder and finds the earlier [handoff](agent-fleet.md#naming-agents). It is made fresh like any other. An
  earlier one still there (kept for uncommitted work or ignored files) is first moved, unchanged, to a random path,
  which `run` names (also in a line a program can match, `moved-worktree: <path>`), and the harness's record of the folder (trust and
  project settings) is dropped. `run` refuses, and
  changes nothing, when it cannot move it (locked, submodules), when something else or a symlink is at the path, or when
  git still lists a worktree there that is gone (`git worktree prune` once you know it was not only moved by hand).
  It also refuses when that record cannot be dropped; an earlier worktree is then already at its new path.
- A swarm session with a title gets `AGENT_START_STANDING=1` on every launch, including a resume.
  The [Stop hook](agent-swarm.md#standing-agents-and-ensure) uses it to distinguish a standing role from a one-shot task.

## No session count, no load check

agent-start has no machine-wide session count and no load check, for swarm sessions as for any other: there is no slot count. Starting
an agent costs almost nothing, and the load comes from tests and builds.

## Extra folders: `--add-dir`

`run --add-dir D` (repeatable) gives the harness more folders to work in, such as a memory or results folder outside
the worktree: `claude --add-dir`, `codex --add-dir` and `agy --add-dir`, one flag per folder for codex and agy, one
flag followed by every folder for claude. Claude's list is variadic and runs to the next option, so agent-start puts
it before `--name`, and the prompt, the last argument, is never taken as a folder. Each `D` is checked as `--dir` is
(`refuse_homes`: no agent home, laptop-setup config or agent-start state, in it or holding it), and more: it must be an
absolute path to an existing folder, not a symbolic link (a link in a parent folder is resolved, and the resolved path
is what the harness gets), owned by you and mode 0700 or stricter. A refusal exits 2 with the reason, in `check` too. The
folders are recorded in the session's `meta` (`add_dir=` lines, shown by `status`) and checked again at launch from
that record, so a state directory edited after `run` (with its digest redone) still cannot add a folder `run` would
refuse. Listing a folder twice adds it once. A path with an ACL entry (a `+` after its mode in `ls -l`) is refused too: the
mode check cannot see what an ACL grants, so remove it (`setfacl -b`, `chmod -N` on macOS) or use another folder. On macOS an
`@` (extended attributes) takes the `+`'s place and may hide it, so there agent-start also reads `ls -led` and refuses on any
ACL entry line; on Linux an `@` is no ACL claim. The macOS branch is untested on a real Mac.

Claude stops at a blocking question for an extra folder it has not worked in ("Adding a new directory: ... Is this a
directory you created or one you trust?"; its answer holds for that session only), which a session nobody watches would
never answer. So on a claude pair `run` trusts each `--add-dir` the way it trusts `--dir`, by setting
`projects[D].hasTrustDialogAccepted` in the account's `.claude.json` (a trusted folder skips the question; checked
against a real start). It is the folder you passed that is granted and checked, never the top of the repository it lies in
(a `.git` file can name any top through `core.worktree`), so a subfolder of a repository is judged by its own files and the
folders above it, not the whole repository's. A folder already trusted, or below a trusted plain folder, is left alone. For
a folder inside a repository the entries that count are its own, the top of that repository when the folder is below it and
the top is the nearest `.git` going up from the folder (a trusted repository covers the folders below it, as a start in
the real claude showed; a `.git` file naming a top somewhere else, or a repository above the folder through `core.worktree`,
never counts), and, for a linked worktree, its main checkout's. The folder below a linked worktree does not look at that
worktree's main checkout (untested against a real claude). A trusted parent of the repository does not count: claude asks.
A new grant is recorded in `meta` (`trusted_add=` lines, each one an `--add-dir`, a folder above one or the main checkout of
a linked one, which `meta` also names in `add_main=` lines when the run starts, so a worktree deleted later still explains
the grant; any other line is never taken back) right after it is made, and taken back at `stop`, `reap` and a failed
start, unless another running session holds the same grant (a session that has ended and is not reaped yet counts when a
new session decides whether to hold it, not when one decides whether to take it back; a kept session that is parked, waiting
for `revive`, holds it until `stop`): only what this session granted is
withdrawn, as the flag only (an entry that existed before keeps its other fields, and the entry stays with the flag false).
A run killed between a grant and the write that records it leaves that one grant with no line for `reap` to take back: it
stays trusted. That is accepted on purpose, since a line written before the grant could make `reap` withdraw a trust the
user gave meanwhile, which `reap` never does. An extra folder that passes the ownership and permission checks is trusted until stop even when
it holds agent files (`.claude`, `CLAUDE.md`, `.mcp.json`, ...), as `--dir` is (see Folder trust). Codex and agy show no such
question for `--add-dir` (agy read a file in an extra folder at once; codex could not be started to see, its usage limit was
reached), so nothing is granted for them.

agent-start's own state, which holds every session's results and prompts, is refused like any home, and no exception is
made for the results folder: other sessions' results live there. A swarm session that needs a results folder of its own
gets a separate 0700 folder of the caller's, passed with `--add-dir`.

## Posture files: `--settings`

`run --settings FILE` (claude pairs only; any other pair exits 2) passes `FILE` as Claude's `--settings`: a JSON file of
permission rules for this session only. A posture file can only add deny and ask rules: it is refused (exit 2, in
`check` too) unless `FILE` is an absolute path to a regular file that is not a symbolic link (and has no ACL), is owned by
you and is not writable by group or others, and holds one JSON object with no repeated key whose only top-level key is
`permissions`, and whose only keys are `deny` and `ask`, each a list of strings. Every other key is refused by name:
`allow`, `additionalDirectories` and `defaultMode` (the permission mode is `--mode`'s, and a file must not lower it),
`hooks`, `env`, `apiKeyHelper`, `enableAllProjectMcpServers` and any other. `FILE` may not lie inside `--dir` or any
`--add-dir`, the folders the session can write; keep it outside them. It must also be at most 64 KiB and lie in a folder
that only you can write (a folder group or others can write needs the sticky bit, as `/tmp` has).

The file is opened once, without following a link and without blocking on a pipe, and everything is judged from that one
descriptor (a regular file, yours, not group or other writable, its size, its JSON), so a file swapped for a link or a pipe
after the first tests is refused and what is checked is what is copied.

`run` pins the file: it copies it into the session's own 0700 folder as a 0600 `settings.json`, checks the copy, records
the copy's path and its sha256 in `meta` (`settings=`, `settings_sha=`, shown by `status`) and passes the copy to claude.
On the `--no-worktree` path the pin comes before the folder's trust grant, so a refusal leaves no grant behind.
Editing or deleting `FILE` afterwards changes nothing, and launch checks the copy again from that record (its path, its
mode, the same rules and the sha256), so a copy edited after `run` is refused. agent-start deploys no posture file: the
owner names one, and the `agents_swarm` chunk ships the `draft-only` file named below as the swarm's posture.

The swarm's `draft-only` posture, for a reviewer that may read and comment locally but must not act on GitHub or push, is
[`roles/claude/files/agent-swarm-posture-draft-only.json`](../roles/claude/files/agent-swarm-posture-draft-only.json), and a
test passes it through `--settings`. Outside the swarm, copy it where you keep your own, `chmod 600` it and pass it with
`--settings`.

The limits are real: a deny rule on a Bash command is a guardrail, not a sandbox. The same effect is one `curl` away,
`delegate run` reaches other accounts, and the rule patterns in that file are unverified against every spelling of the
commands. The strong control is a read-only GitHub token for that session (a `GH_TOKEN` it is started with).

## Exit codes

`0` done. `1` refused or failed (the default for a refusal). `2` bad usage or a guardrail (an option, mode or `--via`
that is not allowed, a bypass for a caller that is not the manager). `3` the harness is logged out or out of quota
(`run` ended it, so a caller can use another pair; the last line of its message ends `[login]` or `[limit]`). `4` is not used
(it was a swarm pool count that no longer exists; an older deployed agent-start that still returns it is treated by ensure like a
held lock: no attempt counted). `5` the run lock stayed taken for the whole wait (`AGENT_START_LOCK_WAIT`, below). Callers that
retry later can tell 5, which clears on its own, from 1. Exit `124` means `wait` reached its deadline without a result or
tmux did not answer in time. Listing sessions can time out before launch or during `stop`. The limit is the launch wait
(`AGENT_START_PROBE_SECS` if smaller). After launch, a tmux timeout leaves the session and its state in place.
`restart` rolls nothing back. Use `agent-start status S` once tmux answers. `run` also
exits 124 when the cleanup of its own failed start (a launch that did not begin in time, a session gone right after it began, an
immediate exit under agentd) could not get the lock or could not confirm the session ended, and `resume` and `restart` when the lock
stayed taken for the rollback of a kept session's conversation: the record is still there, and a caller such as agentd keeps its claim
on the name as launching instead of failing it (a newer start of the name is never held this way: that exit is 1).

## Refusals

- **Nesting:** `run`, `resume`, `restart`, `stop` and `reap` refuse when `DELEGATE_DEPTH` or `AGENT_START_DEPTH` is set, or when the
  working directory or `--dir` is in delegate's runs (`~/.cache/delegate/runs`); delegate's `nodelegate/` shim also
  hides the command from its children. These are guardrails against mistakes, not a security boundary: the same user
  can unset the variables or call the script by path.
- **Accounts:** an unknown pair and a pair whose home or harness is missing are refused. So is a personal2 pair on a
  machine whose `machine.json` says `profile: work` (missing means work; a work machine has no personal2 account), and
  one whose account toggle (`claude_personal2_instance_enabled`, `codex_personal2_enabled`,
  `antigravity_personal2_enabled`) is off, even with a leftover home. So are `claude/work` and
  `codex/work` on a machine whose `machine.json` says `profile: personal` (missing means work), `claude/work` without
  its `work-env`, and `claude/work` or `codex/work` (work accounts) with personal data (`--group personal`, or auto resolving to it). An explicit
  `--group personal` is refused where
  `data-group --dir D` answers `work` or gives no answer (missing or failing).
- **Personal2 data rule:** a personal2 pair takes only data `data-group` confirms as personal. `--group work`, a group that
  resolves to work, and a guess from the machine's profile alone (exit 4, `group_guessed=1`) are refused, in `run` and
  again at launch from the recorded state: run it from a repository `data-group` confirms, or use another pair.
- **Requests:** a missing `--dir`; a `--dir` inside or holding an agent home (`~/.claude*`, `~/.codex*`, `~/.gemini*`,
  each pair's configured home), `~/.config/laptop-setup` or agent-start's state, so also `$HOME` itself; a name in use
  (running, or not yet stopped); parallel runs are serialised by a lock (Linux: `flock`; elsewhere a symbolic link naming the
  holder's pid, broken when that process is gone or its pid reused, or after 2 s when it names none); and an unknown mode.
  A zero PID in the lock or its breaker is stale. A live holder keeps the lock if its start time cannot be read.
  A command waits 300 s for that lock
  (`AGENT_START_LOCK_WAIT`, in seconds, default 300, and a smaller or non-numeric value is raised to 3 or falls back to the
  default; a wait that runs out exits 5), since a run holds it across `git worktree add` and the trust
  checks; `stop`, `reap` and the cleanup after a failed or stuck start wait 30 s at most (a start that cannot get it
  then leaves its session for `reap` and still exits with its own status).
- **Launch:** before its harness runs, the session asks `data-group` about its folder again. `run`, `resume` and `restart` wait
  120 s for that (`AGENT_START_LAUNCH_WAIT`, whole seconds up to 999), or until the session is gone, then report that it did not start.
  The session probe and any confirming session list share that deadline.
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
and trust, tampered state, list, status, stop and reap, and the Linux and macOS start
paths; for `check`, that it leaves nothing behind and refuses exactly what `run` refuses (same stderr and exit code, over
a table of refusals); for `--via swarm`, the sealed meta, the reap exemption and the bypass refusal; and the exit code 5 and the
`kept-worktree:` line; that no cap on swarm sessions exists; for `--add-dir` and `--settings`, the real
argv of each harness (the prompt stays last), every refusal in `run`, in `check` and at launch, and that the shipped swarm posture
file passes the check. Its tests are grouped in classes (one Ansible render each) that
`scripts/run-tests.py` runs side by side; run with no arguments the script does the same, one process per class
(`AGENT_START_TEST_SERIAL=1`: one process, `JOBS`: how many at once). `make smoke-test` reports `agent-start` (WARN while it is missing or
broken).
