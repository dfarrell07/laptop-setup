# agent-layout: one workspace per project, agents in front

`~/.local/bin/agent-layout` (desktop role, `roles/desktop/files/agent-layout.py`, Python 3 standard library only)
arranges agent windows on sway or i3 so each project has its own workspace and every window there can be told apart.
It is a window manager client, not an agent: it reads the window tree and the processes behind each window and sends
ordinary `swaymsg`/`i3-msg` commands, each addressed to one window (`[con_id=N]`), so it never switches the view on its
own. On macOS it opens a window for each tmux session that runs an agent, on its project's AeroSpace workspace (end of
this page).

## In short

Each project gets its own workspace. Every Claude, Codex or Antigravity window
for that project goes there by itself, and nothing else of yours moves. The first agent sits in the left column, with
the project's plain terminal behind it as a tab. Each new agent opens a new column to the right while there is room
(about 700 pixels per column). When the row is full, a new agent stacks on top of the others in the column that holds
the fewest agents, never in the column with the terminal tab, and under the first agent only when no other column can
take it. A column holds windows and nothing deeper: no
split inside a split inside a tab. A terminal you open yourself stays wherever Sway puts it. Pressing `$mod+Ctrl+t`
(`agent-layout tidy`) is the one way to tidy up, and it also straightens any older, deeper nesting on project
workspaces.

## Why

Agents run in look-alike terminal windows, one or more per project, spread over numbered workspaces in the order they
were started. Which window is which agent, and which belong to one effort, is guesswork; agent-start sessions have no
window at all until someone attaches.

## The arrangement

Press `$mod` (Super) with a digit or letter to switch workspaces. Add Shift to move the focused window there.
The keys follow AeroSpace in order, **1 2 3 4 5 6 7 8 9 0 A C G I M N O P T U X Y Z**. The bar strips the numeric
prefix, showing the project for `3:demo` and just the letter for `11:a`. Title bars and `agent-layout status` identify
the project on either kind of workspace.

| Action | Sway and i3 |
| --- | --- |
| Reload config | `$mod+Shift+r` |
| Restart i3 | `$mod+Ctrl+r` |
| Pause or resume agent-layout | `$mod+Ctrl+a` |
| Tidy | `$mod+Ctrl+t` |
| Dismiss one notification (Sway) | `$mod+Ctrl+n` |
| Dismiss all notifications (Sway) | `$mod+Ctrl+Shift+n` |

```text
 workspace 3:laptop-setup (wide monitor)        workspace 2:evpn (laptop, three agents)
+-------------+-------------+-------------+    +----------------+----------------+
| agent A     | agent B     | browser     |    | agent A        | agent B        |
| [tabs:      |             | (named for  |    | [tabs: shell,  +----------------+
|  shell]     |             |  the effort)|    |  browser]      | agent C        |
+-------------+-------------+-------------+    +----------------+----------------+
```

- **Agents in front, all visible.** A new agent takes a new column on the right while the workspace has room for one
  (`min_column_width` logical pixels per column, default 700, about 90 cells at the default font); after that it
  stacks under the column with the fewest agents (the rightmost on a tie) that is neither the tab group nor holds a
  nested container, never into the tab group. A first agent
  on its own (no shell behind it yet) is passed over while another column can take the stack. No agent
  is hidden behind a tab. The nesting is at most one container deep: a window, a tab group or a stack per column.
- **The plain terminal behind the first agent.** The first agent (the oldest) and the shell agent-layout opens for the
  project form a tab group with the agent in front: the shell is one tab away and never covers an agent. A terminal
  Daniel opens himself is not moved: it lands where Sway puts it (beside or in the group of the focused window),
  until he runs `agent-layout tidy`, which tabs plain terminals behind the first agent.
- **The browser.** A browser window belongs to a project when its whole title is the project's name (Chrome: window
  menu, Name window), optionally followed by the browser's own suffix (such as "- Google Chrome"). It moves to the project's
  workspace: a column of its own when one is spare, otherwise a tab behind the first agent. agent-layout never opens
  or closes browser windows. That a named Chrome window carries the name as its Wayland title is still to be
  confirmed on the machine (name one window, then `agent-layout status`).
- **Titles say which agent.** Agent windows get `title_format "<project> · %title"`; Claude sets `%title` to its
  session name with its busy spinner, so title bars and tabs read `evpn · ✳ EVPN Reviews`.

Floating and fullscreen windows, other applications, and anything Daniel arranged by hand stay where they are. The
daemon places a window once, when it first sees it; after that it is his to move, and only `agent-layout tidy`
rearranges again. An agent already on its project's workspace is never moved, except a later agent that ended up
hidden in the tab group (a terminal there in which he started `claude`), which gets its own place.

## Projects

A window is an agent window when its terminal's process tree has an agent CLI (`claude`, `codex`, `agy`; the one
nearest the terminal counts), or it is a viewer agent-layout opened for an agent-start session. That needs a terminal
with one process per window (Alacritty, foot); `footclient`, a single-instance kitty or ghostty share one process
across windows, so their windows cannot be told apart. The project comes from
that process's working directory (a viewer's: its tmux pane's):

1. the longest matching `paths` prefix in the config's `projects` (grouping, such as `~/src/evpn` → `evpn`);
2. else the main checkout of its git repository (`git rev-parse --git-common-dir`, so agent-start and `--worktree`
   worktrees join their repository), named by its folder;
3. else a folder directly under `~/src` (`~/src/submariner-io`);
4. else none: the window is not managed (a session in `~` stays where it is). The exception is the viewer of an
   agent-start session outside every project, which goes to a project named `agents`
   rather than stay on whichever workspace had focus.

Two repositories with the same folder name share a project; a `projects` entry tells them apart. A folder name that is
not a valid project name (letters, digits, `.`, `_`, `-`, at most 24) is logged and needs a `projects` entry.

Interactive agents on Linux run straight in a terminal (`alacritty` → `zsh` → `claude`), not in tmux; only
agent-start sessions and the agent-getty daemons live in tmux servers. The exception is the launchers that wrap the
agent in tmux on the default server (`cw`, `cwt`: `tmux new-session -As work-...`): the agent is a child of the tmux
server, not of the terminal. A terminal with a tmux client below it is therefore matched to its session through the
default server (`tmux list-clients` and `list-panes -a`, two calls of at most 2 s, made only when such a terminal is
classified), and counts as running that session's agent, in the folder the agent runs in. Clients of agent-start's server
are not in that list: their windows are the viewers, found by title. Not covered: `laptop-claude` (mosh to another
machine, so the agent is not in this machine's process table), and agent-getty's own servers (`-L agent-getty-...`).

## Workspace numbers

Workspace 1 is home by default (`reserved_workspaces: [1]`). On all three window managers, use numbers 1 through
23 in the config. Key 0 is workspace 10, A is 11, C is 12 and Z is 23.

Give a project either a fixed `workspace` or a `side`. In list order, `side: work` fills forward from 2 and
`side: personal` fills backward from 0, skipping reservations and pins. As on macOS, the row extends into letters
only as far as needed. With eight work and three personal projects and no other pins, work takes 2 through 9
and personal takes C, A, 0. Several `paths` can share one project.

On Sway and i3 a live project keeps its workspace. On the digit keys the name is `N:project`. Letter workspaces
keep their key names (`11:a` through `23:z`) and agent-layout marks the windows it places there with the project
and workspace number. A reload or i3 restart can still find the project. Moving a window by hand leaves its
destination unclaimed by that mark. When another project takes the slot, the old marks are removed even from
windows moved away.
A bare workspace named `A` is separate from `11:a`. A name like `11mail` occupies number 11.

On upgrade, existing projects on workspaces 11 through 23 keep their slots even if pins have changed.
For example, `11:demo` or a bare `11` holding windows for `demo` becomes `11:a` in place. An existing
`11:a` can also be the old name for project `a` if its windows are there.

A project without a workspace tries these in order.

1. Its pin or side assignment, unless another project already owns it.
2. The lowest unclaimed workspace with its agents and no other project's agents, adopted in place.
3. The lowest empty workspace through 23, skipping other projects' assignments.

A reserved number is skipped throughout, and a pin to one is ignored. `agent-layout tidy` moves a project off
a newly reserved workspace. When all slots are taken, the windows stay put and the log says so.

Use numeric entries in `desktop_sway_workspace_outputs`, for example `{workspace: 12, output: DP-1}` for C.
Sway gets a rule for the full letter name (`workspace 12:c output DP-1`). The apply also copies numbered rules
into `outputs` so agent-layout can assign the full workspace name before the first move, including names like
`3:demo`. It skips unplugged outputs and leaves existing workspaces on their current monitors. i3 accepts output
rules only in its config file.

## When it acts

On the first upgrade to letter bindings, run `i3-msg restart` on i3 or `swaymsg reload` on Sway. After that,
`$mod+Shift+r` reloads the config and replaces the daemon on either. A plain `i3-msg reload` keeps the old daemon.

The daemon leaves existing windows alone. Run `agent-layout tidy` once to adopt a running desktop.
A window that maps during startup counts as new, as does a plain terminal in which `claude` starts later.
The daemon listens to window events:

- **A new window, or a title change of a terminal not yet known as an agent:** classified once its titles have been
  quiet for 0.6 s (at most 2 s after the first event, since a busy agent's title never stops), so `claude` started in
  an open shell is caught. An agent moves to its project's workspace and takes its place there; when it had focus,
  focus follows it (`follow`, default on), otherwise the view stays. A new terminal Daniel opens stays where Sway
  put it. Only the shell agent-layout opens goes behind the first agent. Moving a window by hand cancels pending
  placement, even if the title changes again. Only a plain shell stays watched for an agent. After the daemon
  places an agent, that terminal stays put until `agent-layout tidy`, even if it later runs another project's agent.
  Each look costs a window-tree read and a scan of `/proc`, done once for all the windows that are ready together. A
  terminal with no agent whose title keeps changing (a progress display) is looked at every 20 s instead, once eight
  looks came less than 4 s apart, until its title is quiet for 30 s. While it is muted, its events check just that
  window's processes (at most every 3 s) and `claude` started there is placed at once. A shell that changes its
  title for each command is not slowed: its looks are further apart than that.
- **A project workspace is created** (`open_shells`, default on): a plain terminal opens in the project's root and
  goes behind the first agent. One Daniel closes is not reopened until `agent-layout tidy`.
- **A window closes:** a tab group agent-layout formed that is left without its agent goes behind the next-oldest
  agent there; nothing else moves.
- Windows agent-layout opens (titled `agent: ...`) never take the keyboard (`no_focus` in the WM config). Bringing the
  agent to the front of its tab group needs a focus command, which returns focus at once; it is skipped where it
  would change what another output shows.
- **A new agent-start session** (polled every 5 s from agent-start's tmux socket, which costs one `tmux` call, and a
  window-tree read and `/proc` scan only when a session is new; `open_started`, default on): a
  viewer opens, `<terminal> --title "agent: <session>"` running `agent-start attach <session>`. Closing the viewer
  only detaches, and the daemon does not reopen it (the sessions it has seen are in
  `~/.local/state/agent-layout/viewers.json`); `agent-layout tidy` or `agent-layout show <session>` does. A viewer is
  placed as soon as it maps, without the quiet time of a terminal, so it spends little time on the workspace that had
  focus. (A bare `agent-start attach` attaches in the terminal you run it in and does not involve agent-layout.) No viewer opens for
  a session a terminal on this screen is already attached to (`tmux list-clients`; a client under sshd or mosh does
  not count); the check is a poll, so a session just started may briefly get a second window. A viewer whose terminal
  did not start is not recorded as seen and is retried on the next polls: the first failure is logged, and after three
  the daemon gives up on it (`agent-layout show` tries again).
- Moving a window cancels its pending placement. Resizing, changing layout or switching focus leaves it in place.

Commands:

- `agent-layout tidy [WORKSPACE]` (`$mod+Ctrl+t`): lift windows nested deeper than a column up to column level,
  place every agent and named browser now, tab every plain terminal of a project workspace behind its first agent,
  and open what is missing (a shell per project workspace, a viewer per agent-start session that is not hidden).
- `agent-layout show <session>`: open a viewer for one agent-start session, placed like an automatic one. A running,
  unpaused daemon places the new window; when the daemon is not running or is paused, the command places it itself.
  Names the running sessions when the name is wrong; does nothing if the session already shows in a terminal.
- `agent-layout hide <session>`: close that session's viewer window. This only detaches: the tmux session and its agent
  keep running. The session is recorded as hidden (`~/.local/state/agent-layout/background.json`, and as seen), so
  neither the daemon nor `tidy` opens a viewer for it until `show`. It warns when more local terminals are attached
  to the session than viewers it closed: detach those yourself (`C-b d`).
- `agent-layout status`: agents by workspace and project, with busy or idle from `claude agents --json`.
- `agent-layout pause | resume | toggle` (`$mod+Ctrl+a` toggles): while paused nothing moves.

Without a reachable sway or i3 (no compositor, a stale `SWAYSOCK` in a long-lived shell), the commands print one line
and exit 1.

Log: `~/.local/state/agent-layout/agent-layout.log` (1 MB, one rotation).

### Window and background

An agent-start session can leave the screen and come back, because it lives in tmux: an interactive agent started in
a plain terminal is its window, and closing it ends the agent. The `cw` and `cwt` sessions (work profile) live in the
default tmux server and do the same by hand: `C-b d` closes the terminal's view and leaves the agent running, and
`cw` (or `tmux attach -t work-<name>`) in a terminal brings it back. The daemon places that terminal on the
project's workspace, on its configured output, like any other agent window (`ca` lists the sessions); `show` and
`hide` do not manage them on sway/i3 (`show` opens them on a Mac). They do not exist in the personal profile.

| Move | How |
| --- | --- |
| background to window (automatic) | a new agent-start session gets a viewer within 5 s |
| background to window (on demand) | `agent-layout show <session>` (one session), `agent-layout tidy` (every session not hidden) |
| window to background | `agent-layout hide <session>`; closing the viewer by hand also detaches, but only `hide` stops `tidy` reopening |
| list the sessions | `agent-layout status` (`(agent-start <session>)` on shown ones), `agent-start list` |

Suggested bindings, for your own sway/i3 config (the generated one has none), for a session you use often:

```text
bindsym $mod+Ctrl+s exec ~/.local/bin/agent-layout show <session>
bindsym $mod+Ctrl+h exec ~/.local/bin/agent-layout hide <session>
```

Or a launcher that lists the sessions (`agent-start list`) and runs `show` or `hide` on the pick.

## Configuration

`desktop_agent_layout_enabled` (default true; acts where `desktop_environment` is sway or i3, and on macOS) and
`desktop_agent_layout` in config.yml, merged over `desktop_agent_layout_defaults` and rendered to
`~/.config/agent-layout/config.json`. The script is its only validator: the apply runs `agent-layout check-config` on
the rendered file before installing it, and every start checks it again.

```yaml
desktop_agent_layout:
  projects:                       # optional: grouping and pinning
    - {name: evpn, paths: [~/src/evpn], workspace: 2}
    - {name: laptop-setup, paths: [~/laptop-setup], workspace: 3}
  min_column_width: 700           # logical px per agent column
  follow: true                    # focus follows a moved agent that had focus
  open_shells: true               # a plain terminal per new project workspace
  open_started: true              # a viewer per new agent-start session
  terminal: alacritty             # alacritty or foot; macOS: ghostty (default), terminal or alacritty
  exclude_sessions: [private-notes]  # macOS: tmux sessions or -L servers never opened (default none)
  reserved_workspaces: [1]        # no project on these (default [1]; [] reserves none)
  reopen_closed: true             # macOS: a closed viewer is opened again while its session lives
  outputs: {3: HDMI-A-1}          # workspace number -> output; filled from desktop_sway_workspace_outputs
```

## Not covered

- **Phone-started sessions** under an agent-getty pair run headless (`--print --sdk-url`): there is no terminal to
  show. For an agent that is both driven from the phone and watched on screen, start it visibly (a launcher in a
  terminal, or `agent-start`), which Remote Control also reaches.
- Moving workspaces between outputs afterwards: a workspace that exists keeps its output, wherever Daniel put it.

## Tests

`scripts/test-agent-layout.py`: the decisions on synthetic trees, `check-config`, and the sway mechanics and the daemon
on a private headless sway with foot windows whose fake agents are a copy of `sleep` named `claude` (skipped where sway
or foot is missing, as on the CI runners); the macOS commands and daemon against fake `tmux`, `ps`, `osascript`, `open`
and `aerospace` executables.

## macOS

The Mac's agents run in tmux sessions, often started from a phone or another agent. A LaunchAgent
(`com.laptop-setup.agent-layout`, desktop chunk) runs `agent-layout daemon`, which every 5 seconds gives each tmux
session that runs an agent a window, so they can be browsed on the workspaces. It starts no sessions.

- **Which sessions**: those whose panes run an agent (`claude`, `codex`, `agy`, at any depth under the pane's shell),
  on the default tmux server, every `-L` server in the socket folder (agent-getty's too) and agent-start's socket.
  `exclude_sessions` names sessions, or `-L` servers, never opened; it is empty by default, and your list is the whole
  list.
- **When**: for as long as the session lives, renamed or not. A session a terminal on this screen already shows gets
  no window (a client under sshd or mosh does not count). The first run opens all live ones. A window you close (or
  detach) is opened again at the next poll (`reopen_closed`, default on; off, it stays closed until the session ends
  and `agent-layout show <project>` opens it). A window that does not stay is retried at most five times, 30 s apart
  and doubling, then left until a terminal shows the session for a minute (or the session ends). There is no `hide`
  on macOS: to keep one session off the screen, name it in `exclude_sessions` (applied by the next apply) and close
  its window; `pause` stops reopening for all of them. Nothing is opened or placed while the screen is locked, since
  AeroSpace sees no new window then. The daemon gives up on placement after 12 unsuccessful polls. Time asleep,
  locked or waiting for AeroSpace to answer costs no polls. The tmux client must have attached within a minute of
  opening the window. The daemon can place that viewer later and leaves a new manual attach after the deadline alone.
  Placement requires a new window with the requested title and a matching tmux client. Multiple matching clients
  or multiple windows in the same terminal process leave placement pending until the ambiguity clears or it times out.
- **The window**: Ghostty, opened with `open -gna` and the home folder (without a folder a background Ghostty makes no
  window); the daemon then gives the focus back to the window that had it. Saved window state is off
  (`--window-save-state=never`), or a viewer brings back the windows of one that was killed.
  It is attached with
  `tmux attach-session -t =<name>` (agent-start sessions: `agent-start attach <name>`), titled `agent: <name>`.
  Names with other characters than letters, digits and `._@%+,=-` are not opened.
- **Where**: a workspace of the session's project (the rules above, from the pane's folder; no git is run under
  `~/Documents`, `~/Desktop`, `~/Downloads` or `/Volumes`, which macOS would ask about). A project gets its pinned
  workspace, else the lowest empty one. When that is full it takes the next empty one, so a project can span several.
  Sessions of no project (such as agent-getty's) are one more project, `agents`, placed like the others. Pin the
  projects (`workspace:`, which needs no `paths` for `agents`) to keep the row in an order you like. With none
  empty a window goes to the one with the fewest windows. The focused workspace does not change.
- **Workspaces**: 1 to 9 and 0, then the letters A C G I M N O P T U X Y Z, 23 in all. `alt` with the digit or letter
  goes there (add `shift` to move the focused window there; reload is therefore `alt-shift-r`). A bound letter's Option
  character is lost to every app.
- **Work and personal** (`side: work` or `side: personal` on a project, instead of `workspace`): work projects take 2
  onward in the order listed, personal ones the far end backwards (0, then 9), and with more than nine projects the row
  runs on into the letters.
  The bar shows a workspace only while it has windows or is on a monitor. There is no next/previous workspace key.
- **Reserved workspaces** (`reserved_workspaces`, default `[1]`, so the desktop widgets stay visible there): no viewer
  is placed on one, and a pin to one is ignored. A viewer found there (one the daemon placed, or a window of its
  terminal titled `agent: ...`) is moved to its project's workspace. After 12 failed attempts the daemon logs it once
  and leaves that window alone while it stays there. Other windows are never touched.
- **Side by side, never stacked**: a workspace takes as many windows as its monitor holds columns of
  `min_column_width` (700), and at most three: two on a laptop, three on a desktop monitor. Other windows there count
  too. The daemon checks only workspaces that lost columns. The newest viewers over the limit move to a workspace
  with room. Each affected workspace gets up to 12 polls at its new column count, even if other workspaces
  appear or disappear during those polls.
- **State**: `~/.local/state/agent-layout/macos.json`; log `agent-layout.log` there, and
  `~/.local/state/log/agent-layout.log` for launchd's. Deleting the state file makes the next poll count every session
  as new (those a window shows are still left alone).
- **Off**: `agent-layout pause` (`resume`, `toggle`) stops it opening and placing; `desktop_agent_layout:
  {open_started: false}` removes the job, as does `desktop_agent_layout_enabled: false`. Without AeroSpace it opens
  nothing. With `terminal: terminal` there is no daemon: Terminal.app's windows are one process and cannot be told
  apart.

`make verify CHUNK=desktop` checks that the daemon runs (`macos-agent-layout`). There is no browser placement, shell
tabs, `jump` or `hide` on macOS.

- `agent-layout status`: whether the daemon runs, and the agent sessions on all those servers by project, with busy or
  idle from `claude agents --json`; `(open)` marks one a terminal on this screen shows.
- `agent-layout show <project>` (a project here, not a session): one window of the layout's terminal per agent session
  of the project that no terminal shows. The daemon waits for a window opened by `show` while tmux attaches and can
  finish placing it on a later poll. Both check the terminal's window IDs before opening and place only a new window.
  While the daemon is active, `show` leaves pending windows for it to finish placing. If the daemon is paused,
  disabled or stopped, `show` can retry after a minute if the session still has no viewer.
  If AeroSpace gave no window list before opening, `show` still blocks a second open for that minute. Neither
  `show` nor the daemon can safely identify and move that window.
  The viewer moves to a workspace of the project, chosen as the daemon does; `show` says so
  when AeroSpace could not place it (not found, not answering, no new window seen, or the move failed). With
  Terminal.app, names are passed to a fixed AppleScript as arguments, never spliced into it.

Detaching (`C-b d`) or closing the window leaves the session running.
