# agent-getty: remote-control daemons from boot

## Problem

After a login or reboot nothing on a machine listens for new work: an agent session has to be started by hand there
before any can be asked for. Wanted on every machine: something that comes up on its own, keeps Remote Control on,
and starts new agent sessions on that machine on request.

## Name

`agent-getty`, after getty(8), which waits on a line and starts a login session when someone arrives. Here the line is
Remote Control and the session is an agent. "Orchestrator" stays reserved for project coordinators: this is a process
manager.

## Decisions

- **What runs: each harness's own remote-control daemon, supervised.** Claude (`claude remote-control`), Codex
  (`codex remote-control --no-daemon`) and Antigravity (`agy remote-control`) each ship a daemon that starts new
  sessions on this machine when asked from the phone or web app. A daemon spends no tokens while it waits, keeps
  working while the account is out of tokens, and cannot be talked into anything by text it reads. Rejected: an LLM
  agent per pair that starts sessions in tmux when told in plain words (the old claude-skills session orchestrator
  shape): it spends tokens, needs a launcher ported to every harness and macOS, and adds an injectable agent.
- **One getty per harness/profile pair**, each its own supervised unit. Rejected: one launcher that starts the others.
  A pair is only as available as its account; with one per pair a Claude outage leaves the Codex and Antigravity
  gettys working, and each process carries only its own profile's credentials, so work and personal never share one.
- **Detached tmux, one server per pair** (`tmux -L agent-getty-<pair>`): the daemon's screen can be attached
  (`agent-getty attach <pair>`), and stopping or losing one pair never touches another or the owner's own tmux.

## Shape

- `~/.local/bin/agent-getty` (template `roles/claude/templates/agent-getty.j2`, bash 3.2): `run <pair>` starts the
  pair's tmux session unless it runs (adopts it, never a second one), waits while it lives, and exits 1 when it
  ends, so the service manager restarts it; `attach <pair>`; `ls`; `needs-signin <claude pair>`. Run from ssh, cron or
  another shell, `ls` and `attach` default `TMUX_TMPDIR` on Linux to the unit's directory (`$XDG_RUNTIME_DIR/tmux`) when it
  exists. `ls` shows `running (needs sign-in)` for a Claude pair whose pane sits on Claude's first-run, theme or login screen,
  and `running (not connected)` for a Claude daemon that shows no Connected line for 15 minutes while a session it started runs.
  `stale <claude pair>` exits 0 for a daemon with no session whose `claude` file (the link on `PATH` resolved, noted at its
  start) is no longer the one on `PATH`, at most once per 6 hours (`AGENT_GETTY_STALE_HOLD`); a re-linked or touched link to
  the same file is not a change, and a daemon without a note is never named.
- Pairs and their accounts mirror the shell launchers: `claude-personal` (`cper`), `claude-personal2` (`cper2`),
  `codex-work` (`owork`), `codex-personal` (`oper`). Claude daemons get `--permission-mode` from `claude_default_mode`
  and the name `<host>-<pair>`; Claude's trust question for `agent_getty_dir` (default `~`) is answered, since that folder is
  the owner's choice, and so is a profile's first "Enable Remote Control?", which is what a getty is for.
- Linux: systemd user template `agent-getty@<pair>.service`, `Restart=always` every 30 s and no
  start limit, `WantedBy=default.target`: it starts at login, or at boot where the system role enabled linger. macOS: LaunchAgent
  `com.<user>.claude-getty-<pair>` (`RunAtLoad`, `KeepAlive`, `ThrottleInterval` 30, Homebrew on `PATH`); LaunchAgents
  start at GUI login; stderr goes to `~/Library/Logs/agent-getty-<pair>.log`.
- `agy/personal`: agy installs and supervises its own daemon service, started at boot (Linux:
  `antigravity-cli-daemon.service`; macOS: `agy remote-control start` registers it to start at boot, its launchd file
  not yet seen); the role only registers it (`agy remote-control start --name
  <host>-agy-personal`) when it is not active, and stops that one when the pair leaves the list. On a fresh machine agy
  is installed after this step, so the second run registers it. On Linux the role adds one drop-in, `unsigned.conf`, so
  that daemon's sessions commit and tag unsigned like every other agent's (a daemon already running needs `systemctl
  --user try-restart antigravity-cli-daemon`); on macOS it does not yet, so a session started there can ask for a touch.
- Stopping a pair stops its daemon: `run` kills the pane's process group and the pair's tmux server on SIGTERM (set
  before it starts anything), since tmux built with systemd support moves panes out of the unit's cgroup and launchd's
  bootout misses the tmux server.
- Config per machine, `agent_getty_pairs` in `config.yml` (default `[]`, off). Linux work laptop: `[claude/personal,
  codex/work, codex/personal, agy/personal]`. Mac: `[claude/personal, claude/personal2, codex/personal,
  agy/personal]`. A pair from "Not possible yet" below is skipped with a warning; anything else fails provisioning,
  and so does a personal2 pair on a `profile: work` machine. On personal machines, setting
  `claude_personal2_instance_enabled: false` stops the `claude/personal2` daemon on both platforms even if the pair remains listed.
- The status bar's agent field counts these daemons with every other running agent, split by provider, each with its number
  (`Claude 2 Codex 1 Gemini 1`, shortened to `CLD 2 CDX 1 AGY 1` or `2/1/1` on a narrow bar; `AI 0` when there are none): right
  after boot it shows one Claude for the machine manager, one more for each `claude/*` pair, a Codex for each `codex/*` pair
  that is up and a Gemini for agy's daemon. A `codex/work` pair on an
  API key has no daemon and does not count.
- A new build of the script or unit does not restart a running pair, since that ends the sessions its daemon started:
  the run warns and names the restart command. On macOS a changed plist does reload the job, which restarts the pair,
  and the run warns first. A failing pair restarts every 30 s on both systems (no growing delay: systemd would reset
  it only on a manual start). The exception is an account that cannot have Remote Control: Codex signed in with an
  API key (a work service account; Remote Control needs a ChatGPT sign-in, and `codex remote-control` only prints
  "the connection is errored" and exits), found with `codex login status` before the daemon starts, or a daemon that
  says "Remote control is disabled", or "not logged in" / "Please run /login" (a signed-out Claude home: `make relogin`), and
  ends within 60 s. The pair is marked unavailable
  (`agent-getty-<pair>.unavailable` beside the daemon log, holding the reason), and the run waits an hour before it
  exits (0: `Restart=always` and `KeepAlive` restart it anyway, and the unit does not show failed) for the restart, which
  checks again. `agent-getty ls` shows the reason, smoke-test passes the check with it as
  the detail (`--json` shows it), the other pairs are untouched, and any other failure removes the mark. A connection
  error alone never counts, so a network outage keeps the 30 s restart. On macOS the script's stderr goes to
  `~/Library/Logs/agent-getty-<pair>.log`. The daemon's own output (such as "not logged in") goes to
  `agent-getty-<pair>-daemon.log` in `~/Library/Logs` (macOS) or `~/.local/state/agent-getty` (Linux). It holds
  every status redraw, so past 5 MB (`AGENT_GETTY_LOG_MAX`) it moves to `<log>.1`, replacing the one before, at start
  and at each 15 s check.
- **Health of a Claude daemon.** `answer_prompts` ends at the first Connected line (or after 10 minutes), and from then on
  the run loop reads the daemon's screen every 5 minutes (one `capture-pane`; `AGENT_GETTY_HEALTH_AFTER`, `_STEP`, `_LIMIT`,
  `_HOLD` seconds: 600, 300, 900, 21600). A daemon stuck on "Reconnecting", a login prompt or a screen the status reader
  no longer understands is not Connected for 15 minutes in a row: when no session it started runs (no process below the
  pane's, or in its process group; unreadable counts as running) the pair is restarted, with a log line, at most once per
  6 hours (a Claude whose screen is no longer read would otherwise restart every 15 minutes); with a session running it is
  only marked, and `ls` says `running (not connected)`. Time the machine spends suspended does not count (a gap far over
  the step starts the clock again). A pane on a sign-in screen is left to the owner. Codex and agy daemons
  have no screen the same program can read, so they are not checked; the manager's own check is `agentd upkeep`.
- **Start order.** Before a start (not an adoption) `run` waits up to 120 s (`AGENT_GETTY_NET_WAIT`) for DNS to answer for the
  harness's API host (`getent hosts`, or `dscacheutil` on macOS; no tool, no wait), then starts anyway: at boot, with linger,
  the unit can come up before the network. The lookup runs in the background, so a resolver that hangs does not outlast
  the 120 s, and a stop ends the wait at once.
- **Keyring.** Linux only: after the DNS wait, a start that finds the login keyring locked (the Secret Service's `Locked`
  flag, read as `keyring-ctl` and `gh-keyring-guard` do, which raises no dialog) waits up to 120 s
  (`AGENT_GETTY_KEYRING_WAIT`, 0 to skip) for it to unlock, then starts anyway, as a harness that keeps its login there
  would otherwise fail or look signed out on a boot where linger starts the unit before anyone logs in. The log says that it
  waits, and, when it gives up, that the owner step is `keyring-ctl arm` (docs/logins.md). No Secret Service, no `busctl`,
  no answer or macOS (no safe probe of the login keychain) means no wait.
- **Daemon log.** The pane is piped through `agent-getty log-filter`, which leaves out a status frame the daemon redraws
  unchanged (a Remote Control daemon redraws about every second, 2 MB an hour of one text); a changed frame, an error and
  every other line are kept, so the scans of the log (`remote control is disabled`, `not logged in`) lose nothing.
- **Stop.** The unit's `ExecStopPost=-/usr/bin/tmux -L agent-getty-%i kill-server` removes the pair's tmux server after any
  stop, also a timed-out or killed one: it lives in a scope outside the unit's cgroup, and the next start would adopt it with
  the old build. launchd has no such hook; the script's own stop trap does it there.
- Replaces `claude_orchestrator_*` and `claude-orchestrator.service` (default off): the role removes the old unit.
- `claude/agentd` is a pair of its own kind: an interactive Claude session with Remote Control, in its own account
  home and folder, that starts agents for the owner. It answers no prompts. See [agentd](agentd.md).

## Not possible yet

- `claude/work`: Remote Control needs a claude.ai login ("Remote Control is only available with claude.ai
  subscriptions"); the work profile uses Vertex.
- `agy/work`: there is no work Antigravity launcher or home.
- `codex/personal2`: `oper2`'s home (`~/.codex-personal2`, personal machines only) has no pair in the script yet.
  `agy/personal2`: `gper2`'s home (`antigravity_personal2_enabled`, personal machines only) has no getty unit:
  agy's daemon service is one per user.

## Verification

- `scripts/test-agent-getty.py`: pair validation (supported pairs pass; unsupported, malformed and work-machine
  personal2 fail), the rendered unit and plist, and the rendered script against fake harnesses on a private tmux
  socket (account variables stripped, trust answered, a duplicate run adopts, the run exits when the daemon ends).
- This laptop, with the rendered files and without rebooting or logging out: the unit starts the daemon, it shows in
  Remote Control, killing it brings it back, and stopping the unit stops it.

## At boot on a Mac

- **A Mac's gettys start at login, and with FileVault the unlock is the login.** FileVault keeps the disk locked
  until a user's password is entered at the start-up screen. Entering it unlocks the disk and logs that user in, so
  the LaunchAgents start then. For a restart you plan, `sudo fdesetup authrestart` unlocks the next start-up itself,
  so the Mac comes back with no one at it. After a power cut (`pmset autorestart` turns it back on) it waits at the
  FileVault screen, so someone has to enter the password there.
- **Why not a LaunchDaemon before login:** Claude keeps its claude.ai login in the login Keychain, which stays locked
  until the user logs in, so a daemon started earlier reports "not logged in". Remote Control refuses a `claude
  setup-token` token. A second copy of the login outside the Keychain would refresh on its own and log the other
  copy out. Turning FileVault off would allow automatic login at boot, at the cost of an unencrypted disk; that is
  the owner's call, not a default.
- **Checks:** `make verify CHUNK=agents` (`agent-getty`: each pair runs, and a Claude pair's daemon shows Connected);
  `agent-getty ls`; `agent-getty attach claude-personal`.

## Sessions after a restart

Sessions started from the phone run inside the pair's tmux server, under the service manager, not the desktop session:
on Linux with linger on (the system role enables it), a crashed or logged-out GNOME session (or its D-Bus) leaves them
running; without linger the user manager, and with it the pair, stops at logout. A restart of the pair (reboot, `systemctl
--user restart`, a changed plist) ends them; their conversations stay on disk. To continue one, start a session from
the phone and use `/resume`, or run `claude --resume <id>` at the machine. Restarting them automatically is out of scope
for now: Claude's background sessions (`claude --bg --resume`) stop after about an hour idle, and on Linux their
supervisor, shared per Claude config dir, would live in, and die with, the getty's cgroup; an interactive resume would mean scripting
Claude's trust dialog.

## Boot path (Linux, linger on)

With linger the user manager starts at boot, before anyone logs in, and these start from it. They are independent
triggers (the times are after the user manager starts), none ordered after another or the network; each waits or retries
by itself.

- At default.target, `agent-getty@PAIR.service` brings back the pair daemons and the manager (`claude-agentd`,
  `--continue`). If it fails: `Restart=always` every 30 s; it waits up to 120 s for DNS and for the keyring; a
  signed-out daemon is marked unavailable for an hour.
- At default.target, `agent-start-revive.service` (after `nm-online`, 60 s at most) brings back every `--keep` session the
  reboot cut off. If it fails (no lock, no memory, a keyring still locked until you log in, a harness that exits within
  a minute): tried again at most every 5 minutes until nothing it can bring back is left (a session whose folder is gone,
  or that has had 96 tries, is said once per try and asks for no retry; `agent-start revive S` tries it by name); a
  session whose harness ended by itself (an exit code that is not a signal's) is not started again. The sweep takes a
  minute: it waits for each harness to stay up that long.
- 5 minutes in, `agentd-restart.timer` (every 30 s) finishes a restart the reboot cut off. If it fails: tried again for
  6 hours, then said once.
- 2 minutes in, `agent-swarm-ensure.timer` (every 5 minutes; installed only with `agent_swarm_ensure_enabled`) starts
  the signed standing agents that are not running, after a 10-minute grace. If it fails: a signed-out account or a
  refused start uses no start (after 6 refusals it asks once an hour); 3 starts a boot and 12 a day, then `gave-up`.
- At 05:00 (at boot instead when that was missed), `agent-start-reap.timer` brings back nothing: it ends
  sessions whose harness ended and that are not `--keep`.

Sessions `agentd start` makes are `--keep`, so the revive brings them back; a session the owner starts by hand comes back
only when started with `--keep`. A login that is not signed in yet (or a keyring still locked: `data-group` answers
`internal` while `gh` cannot say, so open and personal agents wait) makes a start refuse, and the next try follows
without using one of its starts.

## Per-session isolation

This getty is the launch path for the owner at the phone, with the harness's own worktrees for isolation. An agent
that starts another session with a task uses [agent-start](agent-start.md), which runs in its own tmux server, not a
pair's. Every session started from the phone begins in `agent_getty_dir` (`~`) in the pair's permission
mode (Claude pairs: bypass by default), and Claude does not keep the trust answer for `~` itself. Two sessions editing the same
checkout collide, so before editing a repository ask the session to move into a worktree (Claude's EnterWorktree
tool), or start it there at the machine with `claude --worktree <name>`; a Vertex work session, which has no Remote
Control, starts with `cwt <name>`. Codex has its own worktree support.

## Out of scope

Queues, schedules, restarting sessions a daemon started, auto-detecting profiles, the missing pairs above.
