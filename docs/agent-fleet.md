# The agent fleet: who does what

One page on how the pieces built for agents fit together. Decided 2026-12-16 (Agent Config lead, for the owner's overnight goal);
each tool's own doc has the detail.

## Agent kinds (the terms used everywhere)

Three terms, set by the owner on 2026-12-17. The first two say what an agent is; the third says how it is managed.

- **Long-lived agents**: the standing team, sessions that keep a role across days and restart from their handoff (for example a
  project agent, its helpers, a planner, Mac Setup, Scheduler, Monitor).
- **Cron agents**: scheduled [delegate-cron](delegate-cron.md) tasks, one headless `delegate run` per tick and no session (merge
  reviews and per-project review and Jira tasks).
- **GitOps-managed agents**: any agent, of either kind, defined in signed config in Git: a `swarm.yml` entry (`keepalive: true` is
  long-lived; a `schedules` entry is a scheduled swarm agent, whose engine is not built yet) or a `catalog.yml` task (cron). A
  long-lived agent is hand-started until its entry is signed.

"Standing agent" in the swarm docs is the spec's name for a `keepalive: true` entry.
Task sessions (finite work from `agent-start run`) and developer agents (started by agentd when the monitor asks) fit none of
the three terms: they are not in the spec.
Each agent's status is one of: GitOps-managed today (signed, and applied by agentd), drafted for the next signing, or still hand-started
(with the reason it is left out).

| Piece | Owns | Never does |
| --- | --- | --- |
| delegate (claude-skills) | which account and model every non-interactive model run uses, from live quota | start anything on a timer |
| [delegate-cron](delegate-cron.md) (scheduler) | timer-driven headless work: tasks in the owner-signed `catalog.yml`, each one a `delegate run` | pick an account, run a long-lived session |
| [agent-swarm](agent-swarm.md) | the owner-signed spec of each machine's standing agents (`swarm.yml`, own `swarm.sig`) | start or stop anything itself (its spec commands only validate, plan, sign, verify and apply to a snapshot; `ensure`, run by agentd, is the one command that starts or stops, see 3 below) |
| [agentd](agentd.md) (the manager, renamed from agent-manager) | making the machine match the verified swarm snapshot: start an agent that is missing, restart one before compaction ([marker](agent-config.md)), report drift | stop a running session, or start one the snapshot does not list |
| [agent-start](agent-start.md) | the one launcher: pair, folder, posture, name | decide what should run |
| [agent-notes](agent-notes.md) | the shared encrypted store: handoffs (area `handoff`), review lists, the per-machine apply board (`make machines`) | hold secrets other than its own keys |
| todo-here / `make owner-todo` | the owner's list of steps that need his sudo or a YubiKey touch | do the step |

## The calls

1. **A cron agent is a catalog task; a long-lived agent is a swarm entry.** The default set of long-lived agents (roughly what runs
   now) is the swarm spec per machine: name, pair, folder, prompt file, no schedule of its own. Periodic duties of those agents (usage figure
   refresh, QA sweeps, peer checks) are delegate-cron tasks, so the scheduler drives agent activity and delegate picks the account.
2. **The spec is private.** It names real projects, so it lives in `~/.config/laptop-setup/swarm/` (and its history in the notes
   store), never in this public repository; the repository carries the tools and the example.
3. **agentd is the only reconciler.** It reads `agent-swarm status --json` and the applied snapshot, and starts only what is
   listed and missing. A missing or unverified snapshot means it starts nothing and says so; it does not fall back to a file
   the owner has not signed. The reconciler is `agent-swarm ensure`; the only callers are `agentd fleet ensure` and, for one
   agent, `agentd start NAME`. It acts only on entries marked `keepalive: true` (spec version stays 1). It stops only a swarm session
   that has been dead past a grace period (and clears its record), never a live one. It is off until
   `agent_swarm_ensure_enabled` is set; its first run is `--plan` only.
4. **Restart, not compaction.** A long-lived agent restarts clean from its handoff (local file authoritative, mirrored to the notes
   store); agentd is the executor, using the restart marker contract.
5. **One signing command per machine.** Catalog and swarm spec are two files with two signatures; the owner signs both in one
   script (two touches). Nothing runs from an unsigned file.
6. **Until a catalog verifies, an enabled old spender stays.** The macOS lapse burner is off by default; when enabled, it is removed only
   when `delegate-cron verify` exits 0.
7. **Swarm-started agents run `auto`.** Bypass for a claude agent is off unless the owner turns on `agent_swarm_allow_bypass` and signs a
   `mode: bypass` entry (docs/agent-swarm.md); it loosens agent limits, which is the owner's decision, not a spec option. Both
   switches are guardrails the same account could forge, and draft-only under bypass is only prefix deny rules.

## Validation (what "working" means)

- `delegate-cron status`: a task fired and its run finished, on each machine.
- `agent-swarm status`: the applied snapshot's signature verifies; `agentd` lists every spec agent running (or says why not).
- A handoff written by an agent is read by its restarted successor (the read check in
  [agent-config.md](agent-config.md)); `make machines` shows the same commit applied on every machine.

## Naming agents

One agent goes by several names, and commands differ in which they take. There is **no rename verb** in agent-start,
agentd or agent-swarm.

| Name | Set by | Allowed | Unique |
| --- | --- | --- | --- |
| pair, such as `claude/personal` | `--pair`, spec `pair` | a known pair; `agentd` and the spec allow fewer | not a name by itself |
| group (the data class) | `--group`, spec `group` | `work`, `personal`; the launchers also `auto` | not part of any name |
| spec agent name | `swarm.yml` `name` | 1-14 of `a-z 0-9 -`, not starting with `-` | per machine in the spec |
| `--name` | `agent-start run`, `agentd start` | 1-40 of `A-Z a-z 0-9 _ -` | through the session name |
| session name | agent-start | see below | per machine and user, until stopped or reaped |
| title | `--title`, spec `title` | see below | among running agent-start sessions |

- **The session name** is `<harness>-<account>-<folder>-<name>`, from `--pair`, `--dir` (its last part) and `--name`;
  other characters become `_`. agent-start's `status`, `attach`, `stop`, `resume` and `restart` and agentd's `status`,
  `stop`, `fg` and `bg` take it. It is the SESSION column of the first table of `list`.
- **A title** is 1-4 words, 1-60 characters: ASCII letters, digits, spaces and `' - _ . , & ( ) :`, with at least one
  letter or digit, no leading `-` or space, no trailing space, and not shaped like `claude-...`, `codex-...` or
  `agy-...`. It may not match a running session's title or session name, ignoring case, extra spaces and trailing
  punctuation.
- **Claude's session name** is the title, or the session name when there is no title. It is what peers message and what
  `/resume` and Remote Control show. Codex and agy have none; their title only names the tmux window.
- **Titles** are optional for `agent-start run` and required by `agentd start` and by a standing agent. A spec title must
  also start with a letter or digit, use single spaces and be unique among that machine's standing agents.
- **Standing agents** are started with the spec name as `--name`, and `ensure` finds them by session name, never by
  title. Their folder name must be ASCII. A scheduled agent's `--name` is `<agent>-<schedule>-<stamp>`, so agent name and
  schedule id together hold at most 31 characters.
- **Other sessions** (started by hand or from the app, and getty daemons) have no agent-start name; a Claude one has at
  most its Claude name. `agentd list` shows interactive ones in its second table (SESSION, or `-`). Nothing keeps their
  names unique.
- **A named session's handoff file** (named with `--name` or `/rename`) is keyed by Claude's session name and the folder
  the session started in (in a repository, its worktree root), and the shared-store copy takes its id from the file name.
  `agent-start restart` keeps both, and so does a standing agent `ensure` or `agentd start` starts again (with
  `worktree: true` its worktree has a fixed path). Any other new `agent-start run` in a repository normally makes a new
  worktree, so it does not find the earlier file, even under the same name; it does with `--no-worktree`.

### Renaming

**`/rename` inside a Claude session** changes Claude's name and nothing agent-start recorded:

- Peers must use the new name. `list` and agentd's TITLE column still show the old title, and the title check does not see
  the new one, so a later session can take it too.
- The handoff path changes, and the old file is not picked up. Note what `agent-handoff path` prints before renaming;
  afterwards copy that file to the new path, unless a file is already there.
- In an agent-start session, `agentd-restart` and `agentd-recover` match Claude's name against the recorded title (or
  session name), so both refuse it: no restart before compaction and no recovery.
- `agent-start resume` and `restart` pass the recorded title again, which undoes the rename.

So keep `/rename` for sessions started by hand. To rename an agent-start session, work from outside agent-start sessions
(they may not `run` or `stop`):

1. Have it commit its work to a branch (its worktree is normally detached) and save its handoff. Note both.
2. Stop it. `stop` keeps a worktree with unsaved work and says where.
3. Start a new one with the new `--name` or `--title`, and give it the handoff path, the branch and any kept worktree. It
   has none of the old conversation, and normally a fresh worktree without that work.

**A changed standing agent in the spec.** `ensure` finds an agent by session name only. A change that keeps that name (a
new `title`, a `dir` whose last part reads the same once other characters become `_`, or any other field) leaves the
running session as it is, and restarts keep its recorded title, folder and flags. A change that gives a new name (`name`,
`pair`, or the last part of `dir`) makes `ensure` try to start a second session: it never stops the old one, which keeps
its title. Either way:

1. Pause anything that runs `ensure` on a timer, and let a run in progress finish.
2. Check that the new start can succeed. `ensure` starts an agent at most three times in 24 hours (since the last boot,
   and 12 over all boots) per spec name: if the name the spec will have has used them up, remove
   `~/.local/state/agent-swarm/ensure-starts.json` once you know why. `agent-start list` must show no other session
   with the new session name, and no other running
   session with the new title.
3. Have the session commit its work to a branch (its worktree is normally detached) and save its handoff. Note the branch
   and its repository, the handoff path, and the files `agent-swarm results <name>` lists.
4. Raise `serial`, sign and apply. Stop the old session (`agent-start stop <session name>`; note any kept worktree), run
   `agent-swarm ensure`, check that it started one, and resume the timer.
5. `ensure` hands the new session only the signed prompt, so message it the handoff path, the branch and its repository,
   and any kept worktree.

`agent-swarm results` looks only under the applied spec's current session name and schedule ids: older result files stay
in the results folder, unlisted.

Tools have been renamed, not agents: agent-manager became agentd
([Renamed from agent-manager](agentd.md#renamed-from-agent-manager)), and agent-fleet became
[agent-swarm](agent-swarm.md).
