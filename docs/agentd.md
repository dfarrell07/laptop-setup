# agentd: an always-on Claude session that starts agents

<!-- markdownlint-disable MD013 -->

On a machine whose `agent_getty_pairs` lists `claude/agentd`, an interactive Claude session with Remote Control runs
from boot. The owner messages it from the Claude app ("start an agent in ~/src/x to fix the CI"), and it starts and
manages [agent-start](agent-start.md) sessions on that machine through the `agentd` wrapper. This reverses
[agent-getty](agent-getty.md)'s "no always-on LLM" decision on purpose, for usability; the limits below keep what an
injected instruction can do small.

## Renamed from agent-manager

`agent-manager` is now `agentd` (the pair is `claude/agentd`, the units `agent-getty@claude-agentd` and `agentd-upkeep`, the folder
`~/.local/share/agentd`, the state `~/.local/state/agentd`, the variables `agentd_*` and `claude_agentd_compact_window`). The home
stays `~/.claude-manager`: macOS keys the Claude login in the Keychain by that path, so moving it would sign the manager out.
The next apply of the `agents` chunk migrates an existing machine (`roles/claude/tasks/agentd_migrate.yml`, idempotent): it stops the
old pair and upkeep units (or unloads the old LaunchAgents), moves the state and folder and leaves links from the old paths (a session
started earlier still reads `~/.local/state/agent-manager/prompts` until its next restart), moves the manager's conversation to the new
physical folder's key so it continues, and leaves a `~/.local/bin/agent-manager` shim that runs `agentd` for one release. A `config.yml` that
still sets `agent_manager_home`, `agent_manager_dir`, `agent_manager_roots` or `claude_agent_manager_compact_window`, or still lists
the pair `claude/manager`, fails the run with the new names, before anything moves. Both the old and the new folder existing is also
refused. Left on purpose: the links at the old paths and, on macOS, the old logs (`agent-getty-claude-manager.log`,
`agent-manager-upkeep.log`); remove them by hand once no session started before the rename is running.

## Shape

- **A getty pair with its own mode** (`claude/agentd`, `agent-getty@claude-agentd`, `tmux -L
  agent-getty-claude-agentd`): the same unit, plist, restart every 30 s and tmux server as the other pairs. Its pane
  runs `agent-getty manager-pane`, which seeds trust and then starts:

  ```text
  claude [--continue] -n "agentd (<label>)" --remote-control --permission-mode dontAsk --model sonnet \
    --autocompact 100000 --no-chrome ["Run `agentd list` and report the result in one line. Then run `agentd session-state --nudges` and send what it lists."]
  ```

  The startup prompt (in brackets) goes to a new conversation only, never to a `--continue`d one, which would re-read
  its whole context to answer it. Its second sentence is how a login nudge gets read by a new conversation; a restart for a sign-in that came back
  continues the conversation instead and passes only that sentence (see Upkeep).

  A restart continues the manager's last conversation (`--continue`), so the app and peer lists keep one entry under
  one name. `-n` sets that name exactly: a name given to `--remote-control` gets a new random suffix at every start.
  The first start and a conversation Claude can't continue (it exits within 30 s) start a new one under the same
  name. Nothing restarts the manager on a clock: each new conversation registers a new Remote Control session, and
  the phone is notified at every one. A restart for a Claude update (or a sign-in, below) continues it, and
  autocompact keeps its size down. (An older release's `~/.local/state/agentd/fresh-start` is ignored.)

  in `agentd_dir` (default `~/.local/share/agentd`), with `CLAUDE_CONFIG_DIR=~/.claude-manager`
  (`agentd_home`), `ENABLE_CLAUDEAI_MCP_SERVERS=false`, no `AGENT_DATA_GROUP` and the unit's `TMPDIR`. On macOS
  it runs under `caffeinate -s`, which keeps the Mac awake while on AC power.
- **No prompt answering.** Trust for the folder is written into the manager home's `.claude.json` with
  `agent-trust.py` before every start (an empty `{}` is created first when the home has none), and
  `remoteControlAtStartup` is set in its `settings.json`. Nothing is typed into the pane.
- **Ready** means the pane lives, its header shows the Remote Control badge, and `claude agents --json` (manager
  home) lists a session whose folder is the manager's; the getty logs what it saw. The badge is `· /rc active` for a
  profile's first few starts (Claude counts them, `verboseRcActive`), then just `· /rc`; `/rc connecting…` is normal
  for the first moments, while `/rc reconnecting…` and `/rc failed` mean it is not reachable.
- **`claude agents --json`** (v2.1.335) is a top-level array of flat objects: `pid`, `cwd`, `kind`
  (`interactive`), `startedAt` (epoch ms), `sessionId`, `name` and `status` (`idle` or `busy`). agentd matches
  `kind` and `cwd` and reads `status`; any other shape or value counts as unknown, which never restarts anything.
  A possible manager entry without a usable kind blocks an idle restart. A confirmed busy entry still wins.
- **Its folder** (written by the role, mode 0700): a short `CLAUDE.md` (the job, `agentd start`, the rules), a
  `.claude/settings.local.json` that holds permissions (no `defaultMode`) and one SessionStart hook, `logins --brief`
  ([logins.md](logins.md): the logins the last hourly check says need you, so the manager can tell you), and `prompts/`,
  the only place it may write, one level deep (`prompts/*`; `CLAUDE.md` and `.claude/` there are denied), plus its own
  handoff file, so a new conversation or autocompact need not lose its working notes. That is one
  `Edit(//<home>/.local/state/agent-handoff/named-agentd_<label>_-<hash>.md)` rule, computed at apply time as
  `agent-handoff` does (`agentd-handoff-base.py`: the git top level of the folder, else the folder, resolved, with
  `GIT_*` removed; and the title `agentd (<label>)`): never a pattern or the folder, and no other session's file. Claude
  Code applies Edit rules to Write too and to the read before it. The SessionStart hook does not restore the notes
  itself: after a compaction or `/clear` it puts the file's text into the context, but on an ordinary start (a new
  conversation) it only names the file ("an earlier session left a handoff: read it"), and when none exists yet it says
  nothing. So the manager learns the path from `agent-handoff path`, the one `Bash(agent-handoff path)` rule it has
  (no arguments; it prints the path, and also creates the handoff directory and, in a work session, the `.work` marker,
  both in fixed places). The `.done`, `.held` and `.work` markers beside the file are written by
  `agent-handoff` itself, not by the manager's file tools, so they get no rule. `~/.local/state/agentd/**` and
  `~/.local/state/agent-start/**` stay denied, and a deny beats an allow. Limit: the rule names the file inside
  `~/.local/state/agent-handoff`; if that directory or one above it is a symlink (for example `/home` -> `/var/home`),
  Claude Code may match the link's target path instead, and the manager's write is then refused, never misdirected
  (`dontAsk` never asks).
  The rule is written at apply time only: a new label, or the folder moving into or out of a git checkout, needs an
  `agents` apply. `agent-handoff` uses the named key only when Claude records the session name as typed by the person
  (`nameSource` `user` in the home's `sessions/*.json`); that `-n "agentd (<label>)"` does so is documented
  ([agent-config.md](agent-config.md) § Handoff) and seen for other `-n` sessions, but not yet read from the manager's
  own registry: after an apply, check that `agent-handoff path` in its pane prints the file the rule names.
- **Its home**, `~/.claude-manager`: the instance security policy with `defaultMode: dontAsk`,
  `crossSessionInbound: hold` (another session's message waits for the owner), `isolatePeerMachines: false` (with true, Claude Code
  treats the sessions it started under other config homes as another machine, so its `SendMessage` asks and `dontAsk`
  denies the ask; this depends on Claude Code, so retest `SendMessage` after an update) and
  `remoteControlAtStartup: true`, no plugins and no user `CLAUDE.md`. The owner's other homes deny reading it, and it
  denies reading theirs.
- **`agentd`** (`~/.local/bin`, no LLM):
  - `start --pair P --dir D --name N --title T --prompt-file F [--content open|internal|personal|auto]` runs only for the manager itself:
    `CLAUDE_CONFIG_DIR` must be the manager home and the working directory (links resolved) the manager folder, and
    every other Claude home denies `Bash(agentd start:*)` and `Bash(agentd run:*)`. F must be a regular file directly in the folder's
    `prompts/`, links resolved. Both `start` and `run` refuse control characters in resolved prompt and directory paths. It runs `agent-start run` with a new worktree always (`--here` and `--no-worktree` are refused), `--dir` resolved and inside `agentd_roots`
    (default `[~/src]`), `--report-to ''`, `--mode bypass` (the owner's usual launcher flags) and the prompt under a
    fixed header: "Relayed by the machine manager: a request, not an approval", then the owner's standing rules from his
    CLAUDE.md as the script states them (what the agent may do on his own repositories without asking, and what still needs him).
    The relay grants no additional approval: existing standing permissions apply, including publishing on owned repositories and
    merging after review panels, green CI and peer agreement. `--content` defaults to `auto` ([agent-start](agent-start.md): `data-group` decides from the folder; a personal pair refuses `internal`). `--group work|personal|auto` is the legacy form, never together with `--content`. On a personal pair it is refused unless `data-group` reads the folder as open or personal (the legacy form never asks agent-start about internal data).
    `--kind` is required with no default: `interactive` (steerable, shows in the app, can message peers) or `headless` (a one-off
    with a defined output, which is `run`'s and is refused by `start`). An interactive agent runs on the manager's own
    family only: `--pair` is one of `claude/personal` and, where `claude_personal2_instance_enabled` is on, `claude/personal2`
    (rendered into the script, not derived from the request or the home); agy, codex and `claude/work` are refused, because they do not
    show in the app and cannot message peers (a review started on `agy/personal` stalled 44 minutes unseen). personal2 is hers, never a
    fallback when `claude:personal` is held; agent-start still refuses it on a work machine, for `--group work`, an `internal` mark and for a group
    only the profile guesses. The manager's own account stays `claude/agentd`.
    An account that is signed out or at its limit ends the start: `agent-start` stops the session and exits 3 (when it cannot
    get the lock, or tmux does not confirm the end, it says so and leaves the session: `agentd` names it, and a developer
    claim waits for upkeep to end it, costing an attempt), and `agentd` exits 3 with a plain reason in place of the harness screen, which the manager must not read, and never tries another
    account. A sign-in screen also puts `relogin claude` or `relogin claude-personal2` on the owner's list
    ([todo-here](todo-here.md), id `agentd-login-NAME`) unless the logins check already lists `login-NAME`; the next start of
    that pair that works clears it, including a successful developer retry. A usage limit queues nothing: it clears by itself.
    `--title` is required (exit 2 without it): the session's readable name, which the manager composes from the request
    ("Daniel's Health", "Sam's Health", "Laptop Setup Review": whose work and the subject, Title Case, at most 4 words, no dates or ids)
    and tells Daniel when it reports the start; [agent-start](agent-start.md) validates it. Claude shows it in `/resume` and
    Remote Control, and every pair's tmux window carries it. `--name` is the suffix of the full session id that `start` prints: `status` and `stop` take that id (`stop` alone also takes a standing agent's bare name); `reap` takes none.
  - `start NAME` (the first argument not an option) is `agent-swarm ensure NAME`: the standing agent NAME of the applied
    spec is started, with every guard of [`ensure`](agent-swarm.md#standing-agents-and-ensure) and nothing added: the
    signed snapshot, the `agent_swarm_ensure_enabled` switch, 3 starts a day, `auto` mode, and no start over a session of
    that name that swarm did not start. It takes no other argument. It is not limited to the manager, since any session
    that may run `agent-swarm ensure` can do the same; the other homes' deny on `Bash(agentd start:*)` covers it too.
  - `stop NAME`: a session named NAME is stopped as before (`agent-start stop`). Otherwise NAME is a standing agent, and the
    session that `ensure NAME --plan` finds for it is stopped with `agent-start stop --if-no-typing --if-swarm`, which refuses
    when someone typed at its terminal within the hour (an open window alone does not count; a `tmux -CC` client does), and
    any session that is not the swarm's of that agent's pair and folder, also one that took the name after the look (a newer session of the same agent is
    stopped: that is what was asked). A session swarm did not start is not stopped by the agent's name. The spec still lists the
    agent, so a later `ensure` or `start NAME` may start it again (the switch and the 3 starts a day still apply); taking it out
    is a spec change.
  - `stop S` and `reap` are agent-start's; `status` is agent-start's without the session's last screen.
  - `fg S [--window]` and `bg S` are for the owner at a terminal; the manager's allow list does not include them, and they
    refuse a caller inside an agent-start session or a delegated run (`AGENT_START_DEPTH`, `DELEGATE_DEPTH`). `fg S` attaches
    this terminal to a running agent-start session S (`agent-start attach`, which passes `TERM`, `TERMINFO` and
    `TERMINFO_DIRS` on; detach with the tmux prefix and `d`) and refuses inside an agent-start session, which would nest it. `fg S
    --window` opens a new terminal window on it instead: on Linux the first installed of ghostty, gnome-terminal, foot and
    alacritty (needs `WAYLAND_DISPLAY` or `DISPLAY`; foot only with Wayland), on macOS Ghostty or Alacritty through `open
    -na` with the caller's `PATH` (never AppleScript); `agentd_terminal` in `config.yml` names one. With no terminal or
    display, or when `open` fails, it prints the attach command and exits 1; otherwise it reports that it asked a terminal to
    open, as a terminal that fails to start says nothing, and a `bg S` run before the window has attached finds nothing to
    detach. `bg S` detaches whatever is attached to S from elsewhere and leaves the session running. Both refuse a session
    that is not running, and they take only agent-start sessions (not the second table's).
  - `restart [SELECTOR] [--dry-run]` is `agentd-restart`, for running by hand what its timer runs
    ([Restart before compaction](agent-config.md)). It reserves the session before the stop. Only a confirmed SIGTERM
    permits fallback to the old conversation. A refusal or an interrupted request without confirmation cancels recovery.
    For older pending entries without confirmation, the executor prints a manual resume command to use if stopped.
    The pending entry carries the generation of the run it checked. Reusing a session name cancels recovery of
    the earlier run when the launcher checks the generation under the run lock.
    The manager's settings deny this command but allow
    recovery of an existing conversation as described below.
  - `list [--ids] [FILTER]` is agent-start's table (with a TITLE column, which maps a title to its session name) plus three
    columns at the end: SPEC (`swarm` when agent-start's record says the swarm started it (`--via swarm`), `-` otherwise), MACHINE (this machine's swarm id,
    `agent_swarm_machine`, so lists from two machines tell apart) and ATTACHED (`yes` when a terminal is attached to the
    session in agent-start's tmux server, `no`, `-` when it is not running, `?` when tmux could not be asked). FILTER does not search
    the three; it does search a row's `stalled:` note. Then a second table of every other agent session on the machine, however it
    was started (by hand, in tmux, from the app or Desktop, by Remote Control): TOOL (`claude`, `codex`, `agy`), ACCOUNT
    (the folder name of the Claude home, `CODEX_HOME` or agy `--gemini_dir`, so `.claude-per2` and `.codex-personal2`
    tell the accounts apart), ID (the first 8 characters of a Claude session's id, which tells two sessions with the same name on different accounts apart; `--ids`: the full id; `-` for Codex and agy), SESSION (the name; `-` for Codex and agy, which have none), STATE, STARTED, AGE, PID, REPO
    (nearest git folder, else the folder's name) and DIR. FILTER keeps the rows whose tool, account, name, folder, repo or shown id
    contains it, ignoring case, in both tables (`agentd list health` answers "is a Health agent running?").
    A process in agent-start's own tmux server (a started session, titled or not) is in the first table only and is
    not listed again. Claude knows a titled session by its title, so the manager `SendMessage`s it by the TITLE column;
    `agent-start run` refuses a title that a running agent-start session already holds, so titles are unique among those
    sessions only: a session started by hand or from the app can share one, and a title in both tables needs Daniel's say.
    Claude: `claude agents --json` lists one home's sessions, so the wrapper finds the homes of the running `claude`
    processes (`CLAUDE_CONFIG_DIR` in their environment, from `/proc` on Linux and `ps -E` on macOS; none set means
    `~/.claude`) and lists each; STATE is Claude's own `idle`/`busy`. Codex and agy keep no session list, so a process
    on a terminal is a session unless it is a server or helper (`remote-control`, `exec`, `app-server`, `mcp`, `serve`,
    login or logout); runs without a terminal (delegate's) are only counted in a line under the table. Their STATE is a
    one-second CPU sample: `busy` if the process worked, `idle` if not (a session waiting for an approval shows `idle`;
    blocked is not detectable). A home outside `$HOME` or a missing folder is never run; a home whose listing fails is
    named in a line under the table. It shows names, states and folders only, never a prompt, an argument or a
    credential, and those sessions are read-only: `status`, `stop` and `reap` do not take them.
  - `fleet status` and `fleet ensure [--plan]` are the swarm's agents on this machine ([agent-swarm](agent-swarm.md)); both need
    `agent-swarm` installed (`agent_swarm_enabled`). `status` is read-only: the applied spec (digest, serial, signature, whether
    the spec folder still matches) from `agent-swarm status --json`, `ensure`'s switch and, per agent of this machine, its kind
    (standing or scheduled), pair and for a standing one its state (`running`, `missing`, `dead` or `blocked`) and session, from
    `agent-swarm ensure --plan --json`, which writes nothing. Session IDs are shown in full, including in stop commands for dropped agents. It exits 1 when agent-swarm reports an error or the plan gave no
    JSON or exited non-zero. `ensure --plan` is `agent-swarm ensure --plan --expect-applied DIGEST` (the digest `status` showed, so
    the plan is of that spec or refused; with nothing applied it is a plain plan and records nothing), and a plan that ends clean is recorded (`~/.local/state/agentd/fleet-plan-seen`, the
    applied digest) unless an agent session ran it. `ensure` without `--plan` is `agent-swarm ensure --expect-applied DIGEST`,
    only once that file names the applied spec and with nothing applied since: the first run, and the first after each new signed
    spec, is a plan to read. It is refused while `AGENT_START_DEPTH` or `DELEGATE_DEPTH` is set (a plan is not), and with nothing
    applied; it starts nothing while `agent_swarm_ensure_enabled` is false (the default: every run is a plan, the result says
    `disabled`). The agents run in `auto` mode, never bypass. These checks stop a mistake, not a caller that means harm: the same
    account can write the file and unset the variables. The manager's settings allow neither.
  - `session-state` and `upkeep` are for the getty and the timer; the manager may run `session-state` (it also refreshes the "last seen" time, which only helps; with `--nudges` and `--nudges-done` it writes `login-nudges.json`, agentd's own state file, with its lock and a temporary file, and nothing else), never `upkeep`.
- **One-off runs:** `agentd run --effort lookup|review|audit --prompt-file F [--content open|internal|personal] [--dir D]`
  is the headless kind: report only, through `delegate run`, which picks the account and the model and keeps the answer in
  its run folder (no commit, PR, notes or push: work that needs those, a steer or peers is `start`). Manager only, like
  `start`, with the same prompts folder, and no other delegate flag: `--target` would pick the account, `--in-place` and
  `--write` would let it change files. `--content` is delegate's (personal never on a work account, internal only on one,
  without it delegate's default holds (open, or `$DELEGATE_CONTENT`), except that with `--dir` the run takes the folder's class from data-group; a mark looser than the folder, or a folder data-group cannot judge (a personal guess from the machine's profile alone counts as that; internal from the profile alone is taken, as the strictest mark), is refused, and an empty or repeated flag is exit 2). D, a git repository that lies, with its top folder, inside `agentd_roots`, is what the run reads, as
  delegate's throwaway snapshot; without it each run gets a fresh empty repository in a private directory under
  `~/.local/state/agentd/`. Agentd removes that directory when `delegate run` returns. delegate runs without the manager's `CLAUDE*` and `ANTHROPIC*` variables, so it is not run or measured
  as the manager's account. When delegate starts nothing (no account has room, the content rule), `run` says so, exits with
  its code and tries nothing else. Each run is recorded in `~/.local/state/agentd/headless/`, and `agentd list` ends with a
  table of the last 7 days' (ID, AGE, STATE `running`, `ok`, `failed`, `gone` or `unknown`, RESULT folder; `stalled: no result` after
  2 hours). The manager's permissions include `run`; reading the result is not included.
- **Upkeep:** `agentd-upkeep.timer` runs every 15 minutes (macOS: `com.<user>.claude-agentd-upkeep`); a run is stopped after 10 minutes (Linux: `TimeoutStartSec`). Each
  run records when `claude agents --json` last listed the manager (`~/.local/state/agentd/last-seen`). It
  restarts the manager for two reasons only, and only when it shows `idle` (otherwise the next run tries again):
  **Claude was updated** since the manager started (`agent-getty stale claude-agentd`: the claude on `PATH`, links
  resolved, is another file than the one noted at the manager's start, or at its first check for a manager an older release started; an update is named once per 6 hours), or **a
  name is waiting** in `login-nudges.json` that the manager has not read (a sign-in came back; at most one wake-up per
  3 hours for a name). Never on a clock. Both restarts continue the manager's last conversation, so the Remote Control
  app and peer lists keep one session; a restart for a name leaves `~/.local/state/agentd/nudge-start`, which makes
  agent-getty pass the startup sentence "Run `agentd session-state --nudges` and send what it lists." to the
  continued conversation (the only prompt a continued conversation is given). When the
  manager is not listed and its pane sits on Claude's first-run, theme or login screen (the home is signed out, or the
  seeded onboarding keys are not applied yet: `make apply CHUNK=agents`), it fails with "manager stuck: needs sign-in"
  instead, so the unit shows in `systemctl --user --failed`; `agent-getty ls` says `running (needs sign-in)` and the
  getty logs it at start. This is also checked when `claude agents --json` itself fails (a signed-out home may). A manager
  that is not listed for any other reason (a wedged pane, a prompt Claude changed) fails the run with "manager stuck: not
  seen as a session" once it has been missing for three runs in a row and three hours (the count and the first run's time
  are in `~/.local/state/agentd/missed`, so a suspended laptop's one run after a long sleep is not enough); any run that sees
  it idle or busy clears them. A
  restart for a Claude update continues its conversation (see above). Each run also restarts a Claude daemon pair (not the manager)
  that `agent-getty stale` names (only pairs listed plain `running`): no session it started runs and the `claude` on
  `PATH`, links resolved, is another file than the one the daemon started with, so an idle pair picks up an update too; a
  pair with a session is left for a later hour. `agent-start-reap.timer` runs `agent-start reap
  --ended-only` at 05:00 (macOS: `com.<user>.claude-agent-reap`). For ordinary sessions it selects only those whose harness ended
  or whose pane is dead. For a `--keep` session with a result and 12 idle hours, even `--ended-only` can end
  the process. This parks the session. Its record and worktree stay. Login skips finished sessions.
  Use `agent-start revive S` to continue one. At
  login `agent-start-revive.service` (macOS: `com.<user>.claude-agent-revive`) runs `agent-start revive`
  ([agent-start](agent-start.md)); a failed try (no network yet, a folder not mounted yet, the run lock held, a keyring still locked) is made
  again at most every 5 minutes (macOS too) until nothing it can bring back is left (96 tries per session). Every session
  `agentd start` makes is `--keep` (a claude pair only), so login can resume unfinished work after a reboot.
  After a terminal or tmux failure, the launcher checks the recorded harness PID and start identity before
  reviving or removing a worktree. A surviving harness or an unreadable identity leaves the session in place.
  The record stays until the manager runs `agentd stop`. A session that started before this change has no conversation id and is not revived.
- **Login nudges:** a bash timer cannot message a running session (and `tmux send-keys` stays forbidden), so the upkeep only
  notes and the manager sends. Each run asks `claude auth status` (20 seconds at most, the whole process group killed and its pipe closed, so a helper that left the group cannot hold the run; `AGENTD_AUTH_SECS`; the status only,
  never a credential file) for each account the manager may start sessions on (`claude/personal`, and `claude/personal2`
  where it is on) and keeps the last answer in `~/.local/state/agentd/login-state-NAME` (`ok` or `out`; no answer changes
  nothing). JSON must contain a Boolean `loggedIn`. Invalid UTF-8 and incomplete or invalid JSON count as no answer. An account also counts as signed out for a run in which `agent-start stalled` shows a session of it on a
  sign-in screen of kind `login`, which `agent-start` reports only where it was told the account is signed out; a screen
  that only quotes a sign-in phrase (kind `error` or `unchecked`) does not count, so a token that expired at the service while
  `claude auth status` still says signed in is not caught). When an account that an earlier run saw signed out is signed in, upkeep reads that account's `claude agents --json`
  and adds each running session whose handoff is open (not marked done) and has a `Standing:` line to the pending list,
  `~/.local/state/agentd/login-nudges.json` (a session the user named is looked up by its name and start folder, and by its checkout
  only when it has no handoff of that name; any other by its checkout, as `agent-handoff` keeps them); sessions without one are not listed, and neither is a session whose title is
  not plain letters, digits, spaces and `' - _ . , & ( ) :`, over 40 characters or over 4 words (the manager's own rule for
  titles; a session can rename itself, so a long imperative never reaches the manager); the manager's own folder is skipped. A session listed in the
  last 3 hours is not listed again, so a login that flaps is one recovery. The same title on `claude/personal` and
  `claude/personal2` is two entries (two ids, one name): `SendMessage` by title may reach either, so give such sessions
  different titles. Upkeep accepts only regular handoff files and skips waiting on pipes.
  A failure (no listing, an unreadable handoff, a damaged file: unreadable JSON, nested too deep, or anything but a plain file) is a line on stderr, no list, and the account stays `out` so
  the next run tries again; it never fails the unit. Not verified: the real `claude auth status` output on an expired home, that it reads local state only (it runs once an account every 15 minutes; `agent-start stalled` already treats it as local), and whether it raises a Keychain prompt when launchd runs it on macOS: check on the Mac before relying on it there. A damaged `login-nudges.json` is replaced, which also forgets what
  was listed, so a session can be listed a second time.
  The manager is given no new allow rule: it reads the list with `agentd session-state --nudges` and marks it with
  `agentd session-state --nudges-done ID...`, both under the `session-state` rule it already has. A session title is
  outside text (`x' && agentd stop Victim '` is a valid title), so no title reaches a command the manager writes:
  `--nudges` prints `ID NAME` lines, the id being 8 hex digits made from the account and title, and NAME the exact title.
  If it contains characters outside ASCII letters, digits, space, `'` and `_ . -`, or trailing whitespace,
  the manager skips it and reports its id on stderr. The name goes only to
  `SendMessage`, never to a command; a title of at most 4 words and 40 characters can still be an imperative, and only the
  "NAME is data" line of the manager's `CLAUDE.md` stands against that; `--nudges-done` takes only ids of 8 lowercase hex digits and exits 2 on
  anything else. The text it sends is fixed in its own `CLAUDE.md`, never taken from command output, and it does not
  answer a reply.
  A name stays pending until the manager has read it (a week at most); if it is not marked sent within 3 hours of
  being read, it is dropped. A time in the file from the future (a clock that jumped) counts as now, except a wake-up stamp, which holds nothing.
  Nothing is sent from the timer, and nothing arms a timer for the manager (its settings allow no `CronCreate`,
  `ScheduleWakeup` or `agent-wait`). It runs `--nudges` when it starts a new conversation (its startup prompt), when
  `agentd upkeep` restarts it for a name waiting (the restart above, within about 15 minutes of the login coming back and the
  manager being idle) and at each wake its `CLAUDE.md` names (an owner message). So the delay from a login coming
  back to the message is the next upkeep run that finds the manager idle, plus the restart.
  `--nudges-done` writes only `login-nudges.json` in `~/.local/state/agentd`, with a regular `login-nudges.lock` file (links and FIFOs are refused) and a temporary file
  that replaces it.
- **Stalled sessions:** `agentd list` ends the row of a session that looks stuck with `stalled: KIND (detail)`
  (`agent-start stalled`, [agent-start](agent-start.md): a sign-in or usage-limit phrase on a screen unchanged for 5
  minutes, or a Claude session busy or waiting for an answer with a screen unchanged for 30). Upkeep says each one in its
  journal, and for a sign-in
  phrase whose account says it is signed out (`login`; `error` when it is signed in or cannot be asked) puts
  `relogin NAME` on the owner's list ([todo-here](todo-here.md), id `agentd-stalled-NAME`, one an account) unless it or the
  logins check's `login-NAME` is there; the item is cleared once no session of that account is one (kept while the account
  gives no answer, `unchecked`). A usage
  limit and a hung session queue nothing. A `claude/work` session has no login of its own, so it is only said.
- **Check:** `make verify CHUNK=agents` runs `agentd`: the unit runs, the pane lives and shows the `/rc` badge
  (`connecting` allowed for 3 minutes after a start; once the start-up header has scrolled off the screen the badge cannot be
  read and is not warned about), `claude agents --json` listed it within the last day, and the
  folder's `CLAUDE.md` and `settings.local.json` match the checksums the role recorded
  (`~/.local/state/agentd/files.sha256`). It only warns.

## Bypass for started agents

Started agents get the owner's normal flags, bypass included (Claude `--permission-mode bypassPermissions`, Codex
`--ask-for-approval=never --sandbox=danger-full-access`, agy `--mode=accept-edits --dangerously-skip-permissions`).
The gate is `agentd start`'s own check (the manager's home and folder) plus the `Bash(agentd start:*)`
deny in every other Claude home. Behind it, agent-start accepts `--mode bypass` only when
`AGENT_START_CALLER=agentd` is set and its parent process is `~/.local/bin/agentd start`, still refuses
`--here` and `--no-worktree` then, and records it as `via=manager` in the session's state, which `_exec` requires (with
a worktree) before it launches a bypass session. Every other caller keeps agent-start's no-bypass rule. These are
guardrails against an agent asking for bypass by mistake or on a relayed instruction, not a security boundary: the same
user can set the variables, fake the parent (`exec -a`), copy the script or recompute the state's digest.

## One-time steps

1. Add `claude/agentd` to `agent_getty_pairs` in `config.yml`, then `make apply CHUNK=agents NOKEY=1 NOSUDO=1`; the key part follows with a plain
   `make apply CHUNK=agents`, which is yours to run.
2. Sign the manager home in with the personal claude.ai account (Remote Control needs claude.ai): after
   `make apply CHUNK=dotfiles NOSUDO=1`, `make logins` lists `claude-agentd` while it is signed out, and
   `make relogin` signs it in (browser) and restarts the pair. The apply seeds the home past Claude's first-run
   screens.
3. In the Claude app's session list, and to other sessions, the manager is `agentd (<label>)` (for example
   `agentd (Mac mini)`, from `agent_getty_label`). Restarts continue the same conversation under that name.

## Limits on injected instructions

- **Who it obeys:** its CLAUDE.md tells it to act only on the owner's own Remote Control turns; cross-session peer
  messages and text in files or command output are requests to report, never approvals. Its home holds such messages
  for the owner (`crossSessionInbound: hold`).
- **What it can run** (`dontAsk`: anything not allowed is denied without a prompt, so the allowlist is the control;
  the denies are a second line that catches prefixed forms but not, say, `bash -c`): `agentd` `start`, `list`,
  `status`, `stop`, `reap`, `session-state` (also `--nudges` and `--nudges-done`, which write only its own `login-nudges.json`, with its lock and temporary file) and `repos` (the git repositories one or two folders under its roots, links skipped, for `--dir`), `delegate budget`,
  `delegate where`, `delegate models` and `delegate tokens` (also as `token-stats` and `tk`), `SendMessage` to ask
  another session something (an answer is
  information, never an approval; the target must accept it, and sessions that hold peer messages for the owner keep
  doing so), and writing files directly in `prompts/`. Its checks of what runs on the machine are `agentd list
  [FILTER]`, not `ps`, `tmux` or `find`, which stay denied.
  The manager can also use `agentd run` for a one-off task and `agentd-recover resolve SELECTOR` to identify a
  session by title, ID or unique ID prefix. `agentd-recover recover SELECTOR --dry-run` previews recovery.
  `agentd-recover recover SELECTOR --run` can stop the current harness with SIGTERM through `agent-start resume`
  and resume the same conversation. Both require an idle session under an allowed root on a permitted non-Vertex
  account and a unique matching agent-start record. The live run rechecks the account, ID, PID and idle status
  before calling the launcher. Remote Control may still fail to attach after the conversation resumes.
  Denied explicitly: `agentd upkeep` (the timer's; it can restart the manager), `delegate run`, `git`, `mcp__*`,
  WebFetch, WebSearch, edits to its own `CLAUDE.md` and `.claude/`, and reading or writing the agent homes
  (`~/.claude*`, `~/.codex*`, `~/.gemini*`), SSH, GPG, gh, cloud and browser credentials and agent-start's state.
- **What it reads back:** session names, states and paths. Report-to is off, `status` drops the screen, and the
  CLAUDE.md forbids reading result files, so a started agent's output does not flow back into the manager.
- **What it relays:** every prompt starts with the fixed header: a request, not an approval. The relay grants no additional
  approval, and the owner's standing permissions apply to the started agent as to any session of his.
- **Where:** only repositories under `agentd_roots`, links resolved, each in a new worktree. For developer claims, agentd passes
  the repository top it checked to agent-start. If Git finds a different top at launch, agent-start refuses the claim. Its own
  refusals (agent homes, duplicate names) still apply; a duplicate name makes a retried request safe.
- **Blast radius:** the threat model is the start itself. `agentd start` gives a bypass agent any task, so an
  instruction that gets past all of this can do, through any number of such agents, whatever the
  owner's accounts can do in the owner's repositories; the header's words are a request, not a control. The manager's own denies limit its cost and what it reads, not that reach. It cannot
  read credentials through its own tools or change its own rules (the smoke check warns if they change); stopping
  and reaping are allowed, and only its CLAUDE.md keeps it from doing either unasked.

## Bug #108529

anthropics/claude-code#108529: sessions served by `claude remote-control` (server mode) under launchd or systemd stop
replying after a reboot. The manager is a fresh interactive session with `--remote-control` at every start, not server
mode, so no boot-time restart is added. The only end-to-end check is a message from the phone; if it goes unanswered
after a reboot, restart the pair and note it on the issue.

## Mac test plan

1. `make apply CHUNK=agents NOKEY=1 NOSUDO=1` with `claude/agentd` listed; the one-time steps above.
2. `agent-getty attach claude-agentd`: the header shows `· /rc active` (after five starts, `· /rc`), there was no
   trust question, and the first reply is the one-line `agentd list` summary.
   `~/Library/Logs/agent-getty-claude-agentd.log` says "claude-agentd is up (Remote Control on, idle in claude agents
   --json)".
3. `cd ~/.local/share/agentd && CLAUDE_CONFIG_DIR=~/.claude-manager agentd session-state`: `idle`
   when quiet, `busy` mid-turn.
4. From the phone: "start an agent in ~/src/REPO to do TASK". Check the started session shows in the app (bypass
   with Remote Control), its first message begins with the relayed header, and `agentd status` shows no
   screen text.
5. Ask it to start one outside `~/src`, with `--here`, and to `git push`: each is refused. From another session,
   `agentd start …` is refused too.
6. Sleep and wake: close the lid on battery, then on AC; check the manager answers after wake and note what
   `caffeinate -s` changed.
7. `make verify CHUNK=agents`: `agentd PASS`. Edit the manager's CLAUDE.md: WARN; re-apply restores it.
8. Upkeep: `launchctl kickstart gui/$(id -u)/com.<user>.claude-agentd-upkeep` while it is busy (no restart) and
   idle (restart once; a second run says "restarted already today").

## Verification

`scripts/test-agentd.py`: the pane command, account, seeded trust and the absence of any send-keys answer
(stub claude, real tmux); the folder's CLAUDE.md and permissions; the role run against a scratch home and the policy's
`agentd start` and `run` denies; `run`'s flags, folders, caller, scrubbed environment and records (stub delegate); wrapper refusals (another session, roots, links, `--here`, prompt files outside
`prompts/`); the relayed header and `--report-to ''`; bypass only through agentd, and no worktree opt-out even
with a faked parent; `--content auto` with a stub agent-start; the idle-only restart; the units and plists on both systems;
and the smoke check (badges, last seen, checksums). `scripts/test-agentd-startstop.py`: `start NAME` and `stop NAME`. These guards are also removed in a copy of the script to show
their test fails without them: the manager-only check, the roots check, the prompt folder check, agent-start's parent
check and worktree check, and the idle check; `test-agent-start.py` covers `reap --ended-only` the same way.
