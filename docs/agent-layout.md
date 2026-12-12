# agent-layout: one workspace per project, agents in front

`~/.local/bin/agent-layout` (desktop role, `roles/desktop/files/agent-layout.py`, Python 3 standard library only)
arranges agent windows on sway or i3 so each project has its own workspace and every window there can be told apart.
It is a window manager client, not an agent: it reads the window tree and the processes behind each window and sends
ordinary `swaymsg`/`i3-msg` commands, each addressed to one window (`[con_id=N]`), so it never switches the view on its
own. On macOS it lists the tmux sessions that run an agent and opens windows on them on request (end of this page).

## In short

Each project gets its own workspace, numbered and named after the project. Every Claude, Codex or Antigravity window
for that project goes there by itself, and nothing else of yours moves. The first agent sits in the left column, with
the project's plain terminal behind it as a tab. Each new agent opens a new column to the right while there is room
(about 700 pixels per column). When the row is full, a new agent stacks on top of the others in the column that holds
the fewest agents, never in the column with the terminal tab, and under the first agent only when no other column can
take it. A column holds windows and nothing deeper: no
split inside a split inside a tab. A terminal you open yourself stays wherever Sway puts it. Pressing `$mod+Shift+t`
(`agent-layout tidy`) is the one way to tidy up, and it also straightens any older, deeper nesting on project
workspaces.

## Why

Agents run in look-alike terminal windows, one or more per project, spread over numbered workspaces in the order they
were started. Which window is which agent, and which belong to one effort, is guesswork; agent-start sessions have no
window at all until someone attaches.

## The arrangement

One workspace per project, named `N:<project>`: `$mod+N` still reaches it. The bar shows only the number
(`strip_workspace_name`); title bars and `agent-layout status` say which project is where.

```text
 workspace 3:laptop-setup (wide monitor)        workspace 1:evpn (laptop, three agents)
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
   agent-start session outside every project, which goes to a project named `agent-start` (workspace `N:agent-start`)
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

The workspace names are the state: a live `N:project` is that project's number. A project without one gets, in order:

1. its pinned number from the config, unless another project's `N:name` workspace holds it (a bare workspace with that
   number is renamed, and other projects' agents on it move to their own when placed);
2. the lowest bare-numbered workspace that holds its agents and no other project's, renamed in place
   (`rename workspace "3" to "3:laptop-setup"`), so adopting a running desktop moves as little as possible, and agents
   spread over several workspaces gather on the lowest;
3. the lowest number from 1 to 10 with no window at all, skipping numbers pinned to other projects.

All ten taken: the windows stay where they are and the log says so. Renaming keeps the number, so `workspace number N`
bindings work.

A `workspace N output X` rule (`desktop_sway_workspace_outputs`) names the bare number and does not follow the rename,
so a new `N:project` workspace would open on the focused output. The apply therefore also writes the numbered rules into
the layout config (`outputs`), and on sway agent-layout gives each `N:project` workspace it creates or renames the same
rule (`workspace "N:project" output X`) before the first window moves in. The workspace then appears on its output,
hidden if that output shows another workspace, and the view does not change. Skipped when the monitor is not plugged
in. i3 takes that rule from its config file only, so there a new `N:project` workspace stays on the focused output
(`move workspace to output` moves it later).

## When it acts

The daemon (`agent-layout daemon`, started by the WM config; a newer one replaces the old, so `swaymsg reload` restarts
it) leaves the windows that exist when it starts alone (a plain terminal in which `claude` starts later still counts as
new, and so does a window that maps while the daemon is starting): run `agent-layout tidy` once to adopt a running
desktop. Then it listens to window events:

- **A new window, or a title change of a terminal not yet known as an agent:** classified once its titles have been
  quiet for 0.6 s (at most 2 s after the first event, since a busy agent's title never stops), so `claude` started in
  an open shell is caught. An agent moves to its project's workspace and takes its place there; when it had focus,
  focus follows it (`follow`, default on), otherwise the view stays. A new terminal Daniel opens stays where Sway
  put it; only the shell agent-layout opens goes behind the first agent. A terminal that later runs another
  project's agent stays put until `agent-layout tidy`.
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
- Moves, resizes, layout and focus changes are ignored, so manual adjustments stick.

Commands:

- `agent-layout tidy [WORKSPACE]` (`$mod+Shift+t`): lift windows nested deeper than a column up to column level,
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
- `agent-layout pause | resume | toggle` (`$mod+Shift+a` toggles): while paused nothing moves.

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
    - {name: evpn, paths: [~/src/evpn], workspace: 1}
    - {name: laptop-setup, paths: [~/laptop-setup], workspace: 3}
  min_column_width: 700           # logical px per agent column
  follow: true                    # focus follows a moved agent that had focus
  open_shells: true               # a plain terminal per new project workspace
  open_started: true              # a viewer per new agent-start session
  terminal: alacritty             # alacritty or foot; macOS: ghostty (default), terminal or alacritty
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
or foot is missing, as on the CI runners); the macOS commands against fake `tmux`, `ps`, `osascript`, `open` and
`aerospace` executables.

## macOS

The Mac's agents run in detached tmux sessions, mostly driven from the phone, with no window. There is no daemon and
agent-layout starts no sessions; it has two commands besides `check-config`:

- `agent-layout status`: the tmux sessions on the default server and on agent-start's socket whose panes run an agent
  (`claude`, `codex`, `agy`, at any depth under the pane's shell), by project (the rules above, from the pane's
  folder, which is the agent's while it runs in front), with busy or idle from `claude agents --json`. `(open)` marks a
  session a terminal on this screen is attached to (a client under sshd or mosh does not count). Other tmux servers,
  such as agent-getty's `-L` sockets, are not read.
- `agent-layout show <project>` (a project here, not a session): one window of the layout's terminal (Ghostty when
  `desktop_terminal` is ghostty, Terminal.app otherwise; `terminal` can also say alacritty) per agent session of the project, attached with
  `tmux attach-session -t =<name>` (agent-start sessions: `agent-start attach <name>`) and titled `agent: <name>`.
  With AeroSpace installed and a pinned `workspace` for the project, each new window moves to that workspace;
  otherwise it opens where macOS puts it. A session already open in a local terminal is named, not opened again.
  Names are passed as arguments, never spliced into AppleScript or a shell line (Terminal.app gets a quoted command
  line as an argument of a fixed script), and a session whose name has other characters than letters, digits and
  `._@%+,=-` is listed but not opened.

`show` says so when AeroSpace could not place the window it opened (not found, not answering, no new window seen, or
the move failed); the window stays where macOS put it. `show <project>` also opens the windows of `cw`/`cwt` sessions
(default tmux server) where the work profile defines them.

Detaching (`C-b d`) or closing the window leaves the session running; `show <project>` opens the windows again. There is
no `hide` on macOS: closing a window is the way back to the background.
