#!/usr/bin/env python3
"""agent-layout: one sway/i3 workspace per project, agents in front (docs/agent-layout.md).

Python 3.9+, standard library only. It reads the window tree and the processes behind each window and sends
ordinary sway/i3 commands, each addressed by con_id, so it never switches the view on its own.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import time
import traceback

NAME = re.compile(r"^[A-Za-z0-9._-]{1,24}$")
WS_NAME = re.compile(r"^(\d{1,2})(?::([A-Za-z0-9._-]{1,24}))?$")
AGENTS = {"claude", "codex", "agy"}
TERMINAL_APPS = {"Alacritty", "foot", "footclient", "kitty", "com.mitchellh.ghostty", "ghostty"}
BROWSER_APPS = {"google-chrome", "Google-chrome", "chromium", "Chromium", "chromium-browser", "firefox",
                "firefox-esr", "org.mozilla.firefox"}
# argv per terminal: a shell in a folder, and a titled window running a command
TERMINALS = {
    "alacritty": {"shell": lambda d: ["alacritty", "--working-directory", d],
                  "run": lambda t, argv: ["alacritty", "--title", t, "-e", *argv]},
    "foot": {"shell": lambda d: ["foot", "--working-directory", d],
             "run": lambda t, argv: ["foot", "--title", t, *argv]},
    "kitty": {"shell": lambda d: ["kitty", "--directory", d],
              "run": lambda t, argv: ["kitty", "--title", t, *argv]},
    "ghostty": {"shell": lambda d: ["ghostty", "--working-directory=" + d],
                "run": lambda t, argv: ["ghostty", "--title=" + t, "-e", *argv]},
}
DEFAULTS = {"projects": [], "min_column_width": 700, "follow": True, "open_shells": True, "open_started": True,
            "terminal": "alacritty"}
# a browser window belongs to a project when its whole title is the project's name (Chrome: Name window), with at
# most the browser's own suffix after it, so a page that merely starts with the name does not move a window
BROWSER_SUFFIX = re.compile(r" [-—] (Google Chrome|Chromium|Mozilla Firefox)$")
VIEWER = "agent: "
HOME = Path.home()
STATE_DIR = HOME / ".local/state/agent-layout"
START_SOCKET = HOME / ".local/state/agent-start/tmux.sock"


# ---------------------------------------------------------------------------------------------- configuration

def load_config(path=None):
    """The deployed config.json over the defaults; ValueError names the first bad key."""
    path = Path(path) if path else HOME / ".config/agent-layout/config.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError("config must be a JSON object")
    config = dict(DEFAULTS, **data)
    width = config["min_column_width"]
    if not isinstance(width, int) or isinstance(width, bool) or width < 100:
        raise ValueError("min_column_width must be an integer of at least 100")
    for key in ("follow", "open_shells", "open_started"):
        if not isinstance(config[key], bool):
            raise ValueError(key + " must be true or false")
    if config["terminal"] not in TERMINALS:
        raise ValueError("terminal must be one of " + ", ".join(sorted(TERMINALS)))
    if not isinstance(config["projects"], list):
        raise ValueError("projects must be a list")
    names, numbers = set(), set()
    for p in config["projects"]:
        if not isinstance(p, dict) or not isinstance(p.get("name"), str) or not NAME.match(p["name"]):
            raise ValueError("each project needs a name matching " + NAME.pattern)
        if p["name"] in names:
            raise ValueError("project names must be unique: " + p["name"])
        names.add(p["name"])
        ws = p.get("workspace")
        if ws is not None and (not isinstance(ws, int) or isinstance(ws, bool) or not 1 <= ws <= 10 or ws in numbers):
            raise ValueError("pinned workspaces must be distinct integers from 1 to 10: " + p["name"])
        numbers.add(ws)
        paths = p.get("paths", [])
        if not isinstance(paths, list) or not all(isinstance(x, str) and x.startswith(("/", "~/")) for x in paths):
            raise ValueError("project paths must be absolute or start with ~/: " + p["name"])
    return config


# ---------------------------------------------------------------------------------------------- processes, projects

def read_procs(root="/proc"):
    """pid -> {ppid, comm, start, cwd}; cwd is read lazily (only agents need it)."""
    table = {}
    for entry in os.scandir(root):
        if not entry.name.isdigit():
            continue
        try:
            with open(f"{root}/{entry.name}/stat") as f:
                stat = f.read()
            comm = stat[stat.index("(") + 1:stat.rindex(")")]
            fields = stat[stat.rindex(")") + 2:].split()
            table[int(entry.name)] = {"ppid": int(fields[1]), "comm": comm, "start": int(fields[19])}
        except (OSError, ValueError, IndexError):
            continue
    return table


def proc_cwd(pid, root="/proc"):
    try:
        return os.readlink(f"{root}/{pid}/cwd")
    except OSError:
        return None


def topmost_agent(pid, procs):
    """The agent process nearest to the window's process (breadth first), or None."""
    children = {}
    for p, info in procs.items():
        children.setdefault(info["ppid"], []).append(p)
    level, seen = [pid], set()
    while level:
        found = sorted(p for p in level if procs.get(p, {}).get("comm") in AGENTS)
        if found:
            return min(found, key=lambda p: procs[p]["start"])
        seen.update(level)
        level = [c for p in level for c in children.get(p, []) if c not in seen]
    return None


class Projects:
    """Working directory -> project name (docs/agent-layout.md, Projects), cached for 60 s."""

    def __init__(self, config, home=HOME):
        self.home = Path(home)
        self.rules = []
        for p in config["projects"]:
            for prefix in p.get("paths", []):
                base = Path(os.path.expanduser(prefix) if prefix.startswith("~/") else prefix)
                if prefix.startswith("~/"):
                    base = self.home / prefix[2:]
                self.rules.append((os.path.realpath(base), p["name"]))
        self.cache = {}

    def root_of(self, cwd):
        """(project, root folder) for cwd, or (None, None)."""
        if not cwd:
            return None, None
        now = time.monotonic()
        hit = self.cache.get(cwd)
        if hit and hit[0] > now:
            return hit[1]
        result = self._resolve(os.path.realpath(cwd))
        self.cache[cwd] = (now + 60, result)
        return result

    def _resolve(self, path):
        best = None
        for base, name in self.rules:
            if (path == base or path.startswith(base.rstrip("/") + "/")) and (not best or len(base) > len(best[0])):
                best = (base, name)
        if best:
            return best[1], best[0]
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        try:
            out = subprocess.run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                 capture_output=True, text=True, timeout=2, env=env)
            common = Path(out.stdout.strip()) if out.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            common = None
        if common and common.name == ".git" and NAME.match(common.parent.name):
            return common.parent.name, str(common.parent)
        src = os.path.realpath(self.home / "src")
        if path.startswith(src + "/"):
            first = path[len(src) + 1:].split("/")[0]
            if NAME.match(first):
                return first, src + "/" + first
        return None, None


def started_sessions():
    """agent-start's live tmux sessions: name -> (folder, created epoch)."""
    if not START_SOCKET.exists() or not shutil.which("tmux"):
        return {}
    try:
        out = subprocess.run(["tmux", "-S", str(START_SOCKET), "list-sessions", "-F",
                              "#{session_name}\t#{session_created}\t#{pane_current_path}"],
                             capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return {}
    sessions = {}
    for line in out.stdout.splitlines() if out.returncode == 0 else []:
        parts = line.split("\t")
        if len(parts) == 3 and parts[1].isdigit():
            sessions[parts[0]] = (parts[2], int(parts[1]))
    return sessions


# ---------------------------------------------------------------------------------------------- the tree model

class Model:
    """The window tree, indexed: windows with kind/project, workspaces with their columns."""

    def __init__(self, tree, classify_window):
        self.nodes, self.parent, self.ws_of = {}, {}, {}
        self.workspaces = {}  # name -> workspace node
        self.focused = self.focused_ws = None
        self._index(tree, None, None)
        self.windows = {}
        for cid, n in self.nodes.items():
            if n.get("type") in ("con", "floating_con") and not n.get("nodes") and self.ws_of.get(cid) \
                    and (n.get("pid") or n.get("window")):
                w = {"id": cid, "pid": n.get("pid"), "xid": n.get("window"), "title": n.get("name") or "",
                     "app": n.get("app_id") or (n.get("window_properties") or {}).get("class") or "",
                     "workspace": self.ws_of[cid], "floating": n.get("type") == "floating_con"
                     or bool(n.get("fullscreen_mode")), "kind": "other", "project": None, "order": 0, "root": None}
                if not w["floating"]:
                    w.update(classify_window(w))
                self.windows[cid] = w

    def _index(self, n, parent, ws):
        cid = n.get("id")
        if n.get("type") == "workspace":
            ws = n.get("name")
            if ws != "__i3_scratch":
                self.workspaces[ws] = n
        if cid is not None:
            self.nodes[cid] = n
            self.parent[cid] = parent
            if ws and ws != "__i3_scratch":
                self.ws_of[cid] = ws
        if n.get("focused") and n.get("type") in ("con", "floating_con"):
            self.focused = cid
        if n.get("focused") and n.get("type") == "workspace":
            self.focused_ws = n.get("name")
        for key in ("nodes", "floating_nodes"):
            for c in n.get(key) or []:
                if key == "floating_nodes":
                    c = dict(c, type="floating_con")
                self._index(c, cid, ws)

    def agents(self, project=None, ws=None):
        found = [w for w in self.windows.values() if w["kind"] == "agent"
                 and (project is None or w["project"] == project) and (ws is None or w["workspace"] == ws)]
        return sorted(found, key=lambda w: (w["order"], w["id"]))

    def leaves(self, cid):
        n = self.nodes[cid]
        if not n.get("nodes"):
            return [cid] if cid in self.windows else []
        return [leaf for c in n["nodes"] for leaf in self.leaves(c["id"])]

    def columns(self, ws):
        """The tiling children of a workspace, left to right, as con ids."""
        n = self.workspaces.get(ws)
        return [c["id"] for c in (n or {}).get("nodes", [])]

    def column_of(self, cid):
        while cid is not None and self.parent.get(cid) is not None:
            p = self.parent[cid]
            if self.nodes[p].get("type") == "workspace":
                return cid
            cid = p
        return None

    def ws_number(self, name):
        m = WS_NAME.match(name or "")
        return int(m.group(1)) if m else None

    def ws_project(self, name):
        m = WS_NAME.match(name or "")
        return m.group(2) if m else None

    def ws_width(self, ws):
        return (self.workspaces.get(ws) or {}).get("rect", {}).get("width", 0)


# ---------------------------------------------------------------------------------------------- decisions (pure)

def max_columns(model, ws, config):
    return max(1, model.ws_width(ws) // config["min_column_width"])


def agent_columns(model, ws, skip=None):
    return [c for c in model.columns(ws)
            if any(model.windows.get(x, {}).get("kind") == "agent" for x in model.leaves(c) if x != skip)]


def target_workspace(model, project, config):
    """(workspace name, bare workspace to rename or None) for a project; (None, None) when all ten are taken.

    A workspace named N:project wins; then a pinned number; then the lowest bare-numbered workspace that holds this
    project's agents and no other project's (adopt in place); then the lowest number with no window at all."""
    for name in model.workspaces:
        if model.ws_project(name) == project:
            return name, None
    claimed = {model.ws_number(n) for n in model.workspaces if model.ws_project(n)}
    pins = {p["workspace"]: p["name"] for p in config["projects"] if p.get("workspace")}

    def adoptable(name):
        n = model.ws_number(name)
        return name.isdigit() and n not in claimed and pins.get(n, project) == project \
            and all(w["project"] == project for w in model.agents(ws=name))

    def empty(name):
        node = model.workspaces[name]
        return not node.get("nodes") and not node.get("floating_nodes")

    pinned = next((n for n, name in pins.items() if name == project), None)
    if pinned and pinned not in claimed:
        if str(pinned) in model.workspaces and adoptable(str(pinned)):
            return f"{pinned}:{project}", str(pinned)
        if not any(model.ws_number(n) == pinned for n in model.workspaces):
            return f"{pinned}:{project}", None
    held = sorted({w["workspace"] for w in model.agents(project) if adoptable(w["workspace"])}, key=int)
    if held:
        return f"{held[0]}:{project}", held[0]
    for n in range(1, 11):
        if n in claimed or pins.get(n, project) != project:
            continue
        here = [name for name in model.workspaces if model.ws_number(name) == n]
        if not here:
            return f"{n}:{project}", None
        if here == [str(n)] and empty(str(n)):
            return f"{n}:{project}", str(n)
    return None, None


def placement(model, wid, ws, config):
    """How an agent window joins its project workspace:
    ("ok",)                        already in an agent column there (manual arrangements stick)
    ("first",)                     no agent there yet: move it in
    ("column", anchor)             a new column right of the last agent column
    ("stack", anchor, wrap, move)  below the shortest column: wrap a lone column first, then move to the anchor and,
                                   for the tab group, one step down out of it."""
    w = model.windows[wid]
    cols = agent_columns(model, ws, skip=wid)
    if w["workspace"] == ws:
        # in place, wherever Daniel put it, unless it is a later agent hidden in the tab group
        in_tabs = model.nodes.get(model.parent.get(wid), {}).get("layout") in ("tabbed", "stacked")
        if not in_tabs or model.agents(w["project"], ws)[0]["id"] == wid:
            return ("ok",)
    if not cols:
        return ("first",)
    if len(cols) < max_columns(model, ws, config):
        return ("column", model.leaves(cols[-1])[-1])

    def agents_in(c):
        return sum(1 for x in model.leaves(c) if x != wid and model.windows.get(x, {}).get("kind") == "agent")
    col = min(cols, key=lambda c: (agents_in(c), model.nodes[c].get("layout") in ("tabbed", "stacked"),
                                   -cols.index(c)))
    node = model.nodes[col]
    if not node.get("nodes"):
        return ("stack", col, col, None)
    if node.get("layout") in ("tabbed", "stacked"):
        return ("stack", model.leaves(col)[0], col, "down")
    return ("stack", model.leaves(col)[-1], None, None)


def group_plan(model, ws, project, config):
    """(first agent, windows to tab behind it, browser to give its own column) for a project workspace.

    Shells and the project's browser belong behind the first agent; the browser takes a column of its own instead
    when the workspace has one to spare. A browser already in a column of its own is left there."""
    agents = model.agents(project, ws)
    if not agents:
        return None, [], None
    first = agents[0]["id"]
    parent = model.parent[first]
    group = set(model.leaves(parent)) if model.nodes[parent].get("layout") in ("tabbed", "stacked") else {first}
    todo, column = [], None
    spare = len(agent_columns(model, ws)) < max_columns(model, ws, config)
    for w in sorted(model.windows.values(), key=lambda w: w["id"]):
        if w["workspace"] != ws or w["floating"] or w["id"] in group:
            continue
        if w["kind"] == "shell":
            todo.append(w["id"])
        elif w["kind"] == "browser" and w["project"] == project:
            if model.column_of(w["id"]) == w["id"]:
                continue  # a column of its own already
            if spare and column is None:
                column = w["id"]
            else:
                todo.append(w["id"])
    return first, todo, column

# ---------------------------------------------------------------------------------------------- I/O

class IPC:
    def __init__(self, binary=None):
        self.bin = binary or ("swaymsg" if os.environ.get("SWAYSOCK") else "i3-msg")
        if not shutil.which(self.bin):
            raise RuntimeError(self.bin + " not found on PATH")

    def get(self, kind):
        out = subprocess.run([self.bin, "-r", "-t", kind], capture_output=True, text=True, timeout=10)
        if out.returncode:
            raise RuntimeError(f"{self.bin} -t {kind}: {out.stderr.strip()}")
        return json.loads(out.stdout)

    def run(self, *commands):
        text = "; ".join(commands)
        out = subprocess.run([self.bin, "-r", text], capture_output=True, text=True, timeout=10)
        try:
            replies = json.loads(out.stdout)
        except ValueError:
            replies = [{"success": False, "error": out.stderr.strip()}]
        bad = [r for r in replies if not r.get("success")]
        if bad:
            log(f"command failed: {text}: {bad}")
        return not bad

    def subscribe(self):
        return subprocess.Popen([self.bin, "-r", "-m", "-t", "subscribe", '["window","shutdown"]'],
                                stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)


def log(message):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / "agent-layout.log"
    try:
        if path.stat().st_size > 1 << 20:
            path.replace(path.with_suffix(".log.1"))
    except OSError:
        pass
    with path.open("a") as f:
        f.write(time.strftime("%F %T ") + message.rstrip() + "\n")


_CHILDREN = []


def spawn(argv, cwd=None):
    """Start a window's program detached from us; reap() collects it once it exits."""
    reap()
    try:
        child = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        log(f"cannot start {argv[0]}: {e}")
        return None
    _CHILDREN.append(child)
    return child.pid


def reap():
    _CHILDREN[:] = [c for c in _CHILDREN if c.poll() is None]


def x_pid(xid):
    if not xid or not shutil.which("xprop"):
        return None
    try:
        out = subprocess.run(["xprop", "-id", str(xid), "_NET_WM_PID"], capture_output=True, text=True, timeout=2)
        m = re.search(r"=\s*(\d+)", out.stdout)
        return int(m.group(1)) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


class Layout:
    """Live state plus the actions; the daemon and the one-shot commands share it."""

    def __init__(self, ipc, config, proc_root="/proc"):
        self.ipc, self.config, self.proc_root = ipc, config, proc_root
        self.projects = Projects(config)
        self.sessions = {}      # agent-start session -> (folder, created)
        self.shell_pids = {}    # pid of a shell we opened -> project
        self.procs = {}

    # -- model
    def classify(self, w):
        pid = w["pid"] or x_pid(w["xid"])
        title = w["title"]
        if title.startswith(VIEWER) and title[len(VIEWER):] in self.sessions:
            folder, created = self.sessions[title[len(VIEWER):]]
            project, root = self.projects.root_of(folder)
            return {"kind": "agent" if project else "other", "project": project, "root": root, "order": created,
                    "session": title[len(VIEWER):]}
        if pid in self.shell_pids:
            return {"kind": "shell", "project": self.shell_pids[pid]}
        if pid and w["app"] in TERMINAL_APPS:
            agent = topmost_agent(pid, self.procs)
            if agent:
                project, root = self.projects.root_of(proc_cwd(agent, self.proc_root))
                ticks = self.procs[agent]["start"]
                return {"kind": "agent" if project else "other", "project": project, "root": root, "order": ticks}
            return {"kind": "shell"}
        if w["app"] in BROWSER_APPS:
            name = BROWSER_SUFFIX.sub("", w["title"])
            if name in self.project_names:
                return {"kind": "browser", "project": name}
        return {}

    def model(self):
        tree = self.ipc.get("get_tree")
        self.procs = read_procs(self.proc_root)
        names = {p["name"] for p in self.config["projects"]}

        def collect(n):
            m = WS_NAME.match(n.get("name") or "") if n.get("type") == "workspace" else None
            if m and m.group(2):
                names.add(m.group(2))
            for c in n.get("nodes") or []:
                collect(c)
        collect(tree)
        self.project_names = names
        return Model(tree, self.classify)

    # -- actions
    def ensure_workspace(self, model, project):
        """The project's workspace name, renaming the bare one it adopts; (name, it was already the project's)."""
        name, rename = target_workspace(model, project, self.config)
        if not name:
            log(f"no free workspace for {project}: its windows stay where they are")
            return None, False
        if rename:
            self.ipc.run(f'rename workspace "{rename}" to "{name}"')
        return name, name in model.workspaces

    def _join(self, wid, anchor):
        """Put a window next to another one (inside the anchor's container), by a temporary mark."""
        self.ipc.run(f"[con_id={anchor}] mark --add _al_anchor", f"[con_id={wid}] move container to mark _al_anchor",
                     "unmark _al_anchor")

    def _eject(self, wid, direction="right", tries=4):
        """Move a window out of nested containers until it is a column of its workspace."""
        for _ in range(tries):
            m = self.model()
            p = m.parent.get(wid)
            if p is None or m.nodes[p].get("type") == "workspace":
                return
            self.ipc.run(f"[con_id={wid}] move {direction}")

    def place_agent(self, wid, follow=None):
        """Move one agent window to its project's workspace and fit it in; True when it moved."""
        m = self.model()
        w = m.windows.get(wid)
        if not w or w["kind"] != "agent" or w["floating"]:
            return False
        ws, existed = self.ensure_workspace(m, w["project"])
        if not ws:
            return False
        m = self.model()
        how = placement(m, wid, ws, self.config)
        had_focus = m.focused == wid
        if how[0] == "first":
            self.ipc.run(f'[con_id={wid}] move container to workspace "{ws}"')
        elif how[0] == "column":
            self._join(wid, how[1])
            self._eject(wid)
        elif how[0] == "stack":
            _, anchor, wrap, direction = how
            if wrap:
                self.ipc.run(f"[con_id={wrap}] splitv")
            self._join(wid, anchor)
            if direction:
                self.ipc.run(f"[con_id={wid}] move {direction}")
        moved = how[0] != "ok"
        if moved and had_focus and (self.config["follow"] if follow is None else follow):
            self.ipc.run(f'workspace "{ws}"', f"[con_id={wid}] focus")
        self.arrange(ws, w["project"])
        if not existed and self.config["open_shells"]:
            self.open_shell(w["project"], w.get("root"))
        return moved

    def arrange(self, ws, project):
        """Titles, the project's browser column, and the shells and browser tabbed behind the first agent."""
        m = self.model()
        if ws not in m.workspaces:
            return
        first, todo, column = group_plan(m, ws, project, self.config)
        if first is None:
            return
        self.ipc.run(*(f'[con_id={a["id"]}] title_format "{project} · %title"' for a in m.agents(project, ws)))
        if column:
            cols = agent_columns(m, ws)
            self._join(column, m.leaves(cols[-1])[-1])
            self._eject(column)
            m = self.model()
        if not todo:
            return
        if m.nodes[m.parent[first]].get("layout") not in ("tabbed", "stacked"):
            self.ipc.run(f"[con_id={first}] splith", f"[con_id={first}] layout tabbed")
        focus = m.focused
        self.ipc.run(f"[con_id={first}] mark --add _al_anchor",
                     *(f"[con_id={x}] move container to mark _al_anchor" for x in todo), "unmark _al_anchor")
        # the agent in front, unless a window just tabbed behind it is the one in use; focus returns where it was
        if focus not in todo:
            back = f"[con_id={focus}] focus" if focus else f'workspace "{m.focused_ws}"' if m.focused_ws else None
            self.ipc.run(f"[con_id={first}] focus", *([back] if back else []))

    def open_shell(self, project, root):
        if not root or not os.path.isdir(root):
            return
        pid = spawn(TERMINALS[self.config["terminal"]]["shell"](root), cwd=root)
        if pid:
            self.shell_pids[pid] = project

    def place_aux(self, wid):
        """A shell agent-layout opened, or the project's browser, goes to its project's workspace; a shell opened
        on a project workspace is tabbed behind the first agent there."""
        m = self.model()
        w = m.windows.get(wid)
        if not w or w["floating"] or w["kind"] not in ("shell", "browser"):
            return
        project = w.get("project") or m.ws_project(w["workspace"])
        if not project:
            return
        ws = next((n for n in m.workspaces if m.ws_project(n) == project), None)
        if not ws or not m.agents(project, ws):
            return
        if w["workspace"] != ws:
            self.ipc.run(f'[con_id={wid}] move container to workspace "{ws}"')
        self.arrange(ws, project)

    def refresh_sessions(self):
        self.sessions = started_sessions()

    def open_viewers(self, seen):
        """A viewer for each agent-start session not seen before; returns the seen set, pruned to live sessions.
        A viewer Daniel closes is not reopened: only `tidy` opens one for every live session."""
        m = self.model()
        shown = {w.get("session") for w in m.windows.values()}
        for name, (_, created) in self.sessions.items():
            key = f"{name}@{created}"
            if key not in seen and name not in shown and self.config["open_started"]:
                spawn(TERMINALS[self.config["terminal"]]["run"](VIEWER + name,
                                                                [str(HOME / ".local/bin/agent-start"), "attach", name]))
            seen.add(key)
        return {k for k in seen if k.rsplit("@", 1)[0] in self.sessions}

    def tidy(self, ws=None):
        """Place every agent (of one workspace's project, or all), arrange each project workspace, and open what
        is missing: a shell per project workspace and a viewer per agent-start session."""
        self.refresh_sessions()
        m = self.model()
        project = m.ws_project(ws) if ws else None
        for w in m.agents():
            if ws is None or w["workspace"] == ws or w["project"] == project:
                self.place_agent(w["id"], follow=False)
        m = self.model()
        for name in list(m.workspaces):
            p = m.ws_project(name)
            if not p or (ws and name != ws and p != project):
                continue
            self.arrange(name, p)
            agents = m.agents(p, name)
            if agents and self.config["open_shells"] and not any(
                    x["kind"] == "shell" and x["workspace"] == name for x in m.windows.values()):
                self.open_shell(p, agents[0].get("root"))
        if self.config["open_started"]:
            shown = {w.get("session") for w in self.model().windows.values()}
            for name in self.sessions:
                if name not in shown:
                    spawn(TERMINALS[self.config["terminal"]]["run"](
                        VIEWER + name, [str(HOME / ".local/bin/agent-start"), "attach", name]))


# ---------------------------------------------------------------------------------------------- daemon

def paused():
    return (STATE_DIR / "paused").exists()


def load_seen():
    try:
        return set(json.loads((STATE_DIR / "viewers.json").read_text()))
    except (OSError, ValueError, TypeError):
        return set()


def save_seen(seen):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_DIR / "viewers.json.tmp"
    tmp.write_text(json.dumps(sorted(seen)))
    tmp.replace(STATE_DIR / "viewers.json")


def daemon_running():
    try:
        with open(STATE_DIR / "daemon.lock") as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def take_lock(replace):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(STATE_DIR / "daemon.lock", "a+")
    deadline = time.monotonic() + 3
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if not replace or time.monotonic() > deadline:
                return None
            f.seek(0)
            holder = f.read().strip()
            if holder.isdigit():
                try:
                    os.kill(int(holder), signal.SIGTERM)
                except OSError:
                    pass
            time.sleep(0.1)
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    return f


def daemon(layout, replace=False):
    lock = take_lock(replace)
    if lock is None:
        print("agent-layout: a daemon is already running (use --replace)", file=sys.stderr)
        return 1
    log(f"daemon {os.getpid()} started")
    seen = load_seen()
    layout.refresh_sessions()
    seen = layout.open_viewers(seen) if not seen else seen | {f"{n}@{c}" for n, (_, c) in layout.sessions.items()}
    save_seen(seen)
    if not paused():
        try:
            layout.tidy()
        except Exception:
            log(traceback.format_exc())
    sub = layout.ipc.subscribe()
    buf, agents_known, last_title = b"", set(), {}
    next_poll = time.monotonic() + 5
    while True:
        ready, _, _ = select.select([sub.stdout], [], [], max(0.0, next_poll - time.monotonic()))
        if ready:
            chunk = os.read(sub.stdout.fileno(), 65536)
            if not chunk:
                log("event stream ended")
                return 0
            buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if "container" not in event and event.get("change") in ("exit", "restart"):
                return 0  # the shutdown event: sway/i3 starts a new daemon through exec_always
            try:
                handle(layout, event, agents_known, last_title)
            except Exception:
                log(traceback.format_exc())
        if time.monotonic() >= next_poll:
            next_poll = time.monotonic() + 5
            reap()
            try:
                layout.refresh_sessions()
                if not paused():
                    new = layout.open_viewers(seen)
                    if new != seen:
                        seen = new
                        save_seen(seen)
            except Exception:
                log(traceback.format_exc())


def handle(layout, event, agents_known, last_title):
    """One window event: place a new agent, a new shell or a named browser; re-form tab groups after a close."""
    if paused():
        return
    con = event.get("container") or {}
    cid, change = con.get("id"), event.get("change")
    if change == "close":
        agents_known.discard(cid)
        last_title.pop(cid, None)
        m = layout.model()
        for name in list(m.workspaces):
            if m.ws_project(name):
                layout.arrange(name, m.ws_project(name))
        return
    if change not in ("new", "title") or cid is None or cid in agents_known:
        return
    app = con.get("app_id") or (con.get("window_properties") or {}).get("class") or ""
    if change == "title":
        # terminals not yet known as agents and browsers, each at most once a second (Claude's title spins)
        if app not in TERMINAL_APPS | BROWSER_APPS or time.monotonic() - last_title.get(cid, 0) < 1:
            return
        last_title[cid] = time.monotonic()
    else:
        time.sleep(0.2)  # let a terminal start its shell
    m = layout.model()
    w = m.windows.get(cid)
    if not w:
        return
    if w["kind"] == "agent":
        agents_known.add(cid)
        layout.place_agent(cid)
    elif (w["kind"] == "shell" and change == "new") or w["kind"] == "browser":
        layout.place_aux(cid)


# ---------------------------------------------------------------------------------------------- status, CLI

def claude_status():
    """pid -> busy/idle from `claude agents --json`, when it answers."""
    if not shutil.which("claude"):
        return {}
    try:
        out = subprocess.run(["claude", "agents", "--json"], capture_output=True, text=True, timeout=15)
        return {a["pid"]: a.get("status", "") for a in json.loads(out.stdout) if isinstance(a, dict) and "pid" in a}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return {}


def status(layout):
    layout.refresh_sessions()
    m = layout.model()
    busy = claude_status()
    print("daemon: " + ("paused" if paused() else "running" if daemon_running() else "not running"))
    rows = []
    for w in m.agents():
        agent = topmost_agent(w["pid"], layout.procs) if w["pid"] else None
        state = busy.get(agent, "") if agent else ""
        title = re.sub(r"^\W+\s*", "", w["title"])[:50]
        rows.append((w["workspace"], w["project"], title, state, w.get("session", "")))
    for row in sorted(rows, key=lambda r: (m.ws_number(r[0]) or 99, r[1], r[2])):
        print("  ".join(x for x in (f"{row[0]:<16}", f"{row[1]:<16}", f"{row[3]:<5}", row[2],
                                    f"(agent-start {row[4]})" if row[4] else "") if x))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-layout", description="One workspace per project, agents in front "
                                     "(docs/agent-layout.md in laptop-setup).")
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daemon", help="follow window events (started by the sway/i3 config)")
    d.add_argument("--replace", action="store_true", help="stop a running daemon first")
    t = sub.add_parser("tidy", help="place every agent now, then tab the shells behind")
    t.add_argument("workspace", nargs="?", help="only this workspace (default: all)")
    t.add_argument("--all", action="store_true", help="every workspace (the default)")
    sub.add_parser("status", help="agents by workspace and project, busy or idle")
    for name, text in (("pause", "stop automatic changes"), ("resume", "start them again"),
                       ("toggle", "pause or resume")):
        sub.add_parser(name, help=text)
    args = parser.parse_args(argv)
    flag = STATE_DIR / "paused"
    if args.cmd in ("pause", "resume", "toggle"):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        stop = args.cmd == "pause" or (args.cmd == "toggle" and not flag.exists())
        flag.touch() if stop else flag.unlink(missing_ok=True)
        if args.cmd == "toggle" and shutil.which("notify-send"):
            spawn(["notify-send", "agent-layout", "paused" if stop else "resumed"])
        print("paused" if stop else "resumed")
        return 0
    try:
        config = load_config()
    except ValueError as e:
        print(f"agent-layout: config: {e}", file=sys.stderr)
        return 2
    layout = Layout(IPC(), config)
    if args.cmd == "daemon":
        return daemon(layout, args.replace)
    if args.cmd == "status":
        status(layout)
        return 0
    layout.tidy(None if args.all else args.workspace)
    return 0


if __name__ == "__main__":
    sys.exit(main())
