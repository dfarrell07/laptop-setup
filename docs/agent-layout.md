# agent-layout: one workspace per project, agents in front

`~/.local/bin/agent-layout` (desktop role, `roles/desktop/files/agent-layout.py`, Python 3 standard library only)
arranges agent windows on sway or i3 so each project has its own workspace and every window there can be told apart.
It is a window manager client, not an agent: it reads the window tree and the processes behind each window and sends
ordinary `swaymsg`/`i3-msg` commands, each addressed to one window (`[con_id=N]`), so it never switches the view on its
own. macOS is covered at the end: the same model, mapped onto tmux.

## Why

Agents run in look-alike terminal windows, one or more per project, spread over numbered workspaces in the order they
were started. Which window is which agent, and which belong to one effort, is guesswork; agent-start sessions have no
window at all until someone attaches.

## The arrangement

One workspace per project, named `N:<project>`: `$mod+N` still reaches it and the bar shows the project.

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
  stacks under the column with the fewest agents. No agent is hidden behind a tab.
- **The plain terminal behind the first agent.** The first agent (the oldest) and the project's plain terminals form a
  tab group with the agent in front: the shell is one tab away and never covers an agent. A terminal Daniel opens on
  a project workspace joins that group, in front while he uses it.
- **The browser.** A browser window belongs to a project when its whole title is the project's name (Chrome: window
  menu, Name window), optionally followed by the browser's own suffix (such as "- Google Chrome"). It moves to the project's
  workspace: a column of its own when one is spare, otherwise a tab behind the first agent. agent-layout never opens
  or closes browser windows. That a named Chrome window carries the name as its Wayland title is still to be
  confirmed on the machine (name one window, then `agent-layout status`).
- **Titles say which agent.** Agent windows get `title_format "<project> · %title"`; Claude sets `%title` to its
  session name with its busy spinner, so title bars and tabs read `evpn · ✳ EVPN Reviews`.

Floating and fullscreen windows, other applications, and anything Daniel arranged by hand stay where they are: an
agent already on its project's workspace is never moved again, except a later agent that ended up hidden in the tab
group (a terminal there in which he started `claude`), which gets its own place.

## Projects

A window is an agent window when its terminal's process tree has an agent CLI (`claude`, `codex`, `agy`; the one
nearest the terminal counts), or it is a viewer agent-layout opened for an agent-start session. The project comes from
that process's working directory (a viewer's: its tmux pane's):

1. the longest matching `paths` prefix in the config's `projects` (grouping, such as `~/src/evpn` → `evpn`);
2. else the main checkout of its git repository (`git rev-parse --git-common-dir`, so agent-start and `--worktree`
   worktrees join their repository), named by its folder;
3. else a folder directly under `~/src` (`~/src/submariner-io`);
4. else none: the window is not managed (a session in `~` stays where it is).

Interactive agents on Linux run straight in a terminal (`alacritty` → `zsh` → `claude`), not in tmux; only
agent-start sessions and the agent-getty daemons live in tmux servers.

## Workspace numbers

The workspace names are the state: a live `N:project` is that project's number. A project without one gets, in order:

1. its pinned number from the config, unless another project holds it;
2. the lowest bare-numbered workspace that holds its agents and no other project's, renamed in place
   (`rename workspace "3" to "3:laptop-setup"`), so adopting a running desktop moves as little as possible, and agents
   spread over several workspaces gather on the lowest;
3. the lowest number from 1 to 10 with no window at all, skipping numbers pinned to other projects.

All ten taken: the windows stay where they are and the log says so. Renaming keeps the number, so `workspace number N`
bindings work; a `workspace N output X` rule (`desktop_sway_workspace_outputs`) names a workspace and does not follow a
rename.

## When it acts

The daemon (`agent-layout daemon`, started by the WM config; a newer one replaces the old, so `swaymsg reload` restarts
it) listens to window events:

- **A new window, or a title change of a terminal not yet known as an agent** (at most once a second per window,
  since Claude's title spins): an agent moves to its project's workspace and takes its place there. When it had
  focus, focus follows it (`follow`, default on); otherwise the view stays.
- **A project workspace is created** (`open_shells`, default on): a plain terminal opens in the project's root and
  goes behind the first agent. One Daniel closes is not reopened until `agent-layout tidy`.
- **A window closes:** project workspaces re-form their tab group, behind the next-oldest agent when the first one
  went.
- **A new agent-start session** (polled every 5 s from agent-start's tmux socket; `open_started`, default on): a
  viewer opens, `<terminal> --title "agent: <session>"` running `agent-start attach <session>`. Closing the viewer
  only detaches, and the daemon does not reopen it (the sessions it has seen are in
  `~/.local/state/agent-layout/viewers.json`); `agent-layout tidy` or `agent-start attach` does.
- Moves, resizes, layout and focus changes are ignored, so manual adjustments stick.

Commands:

- `agent-layout tidy [WORKSPACE]` (`$mod+Shift+t`): place every agent now, re-form the tab groups and open what is
  missing (a shell per project workspace, a viewer per agent-start session).
- `agent-layout status`: agents by workspace and project, with busy or idle from `claude agents --json`.
- `agent-layout pause | resume | toggle` (`$mod+Shift+a` toggles): while paused nothing moves.

Log: `~/.local/state/agent-layout/agent-layout.log` (1 MB, one rotation).

## Configuration

`desktop_agent_layout_enabled` (default true; acts where `desktop_environment` is sway or i3) and
`desktop_agent_layout` in config.yml, merged over `desktop_agent_layout_defaults` and rendered to
`~/.config/agent-layout/config.json`, which the script validates at every start:

```yaml
desktop_agent_layout:
  projects:                       # optional: grouping and pinning
    - {name: evpn, paths: [~/src/evpn], workspace: 1}
    - {name: laptop-setup, paths: [~/laptop-setup], workspace: 3}
  min_column_width: 700           # logical px per agent column
  follow: true                    # focus follows a moved agent that had focus
  open_shells: true               # a plain terminal per new project workspace
  open_started: true              # a viewer per new agent-start session
  terminal: alacritty             # alacritty, foot, kitty or ghostty (default: desktop_terminal when one of these)
```

## Not covered

- **Phone-started sessions** under an agent-getty pair run headless (`--print --sdk-url`): there is no terminal to
  show. For an agent that is both driven from the phone and watched on screen, start it visibly (a launcher in a
  terminal, or `agent-start`), which Remote Control also reaches.
- Moving workspaces between outputs: sway's `workspace … output` rules do that.

## Tests

`scripts/test-agent-layout.py`: the decisions on synthetic trees, the apply-time assert through ansible-playbook, and
the sway mechanics on a private headless sway with foot windows whose fake agents are a copy of `sleep` named
`claude` (skipped where sway or foot is missing, as on the CI runners).

## macOS (designed, not built)

The Mac is an always-on machine driven mostly from the phone: its project agents run in detached tmux sessions and few
windows exist. There the project's unit is a tmux session rather than a workspace:

- shared with Linux: the projects map, identity (`claude agents --json`: pid, working directory, name, busy/idle,
  with the process walk for Codex and Antigravity) and `agent-layout status`, readable over SSH or Remote Control;
- per project, one tmux session: the agent in window 0, a shell in the project root as window 1 behind it, and a
  status line naming the project and its agents' state;
- windows only on request: `agent-layout show <project>` opens one terminal attached to the project's session and
  moves it to AeroSpace workspace N (`aerospace move-node-to-workspace --window-id`); no daemon.
