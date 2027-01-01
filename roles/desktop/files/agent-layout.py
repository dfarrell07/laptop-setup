#!/usr/bin/env python3
"""agent-layout: one sway/i3 workspace per project, agents in front (docs/agent-layout.md).

Python 3.9+, standard library only. It reads the window tree and the processes behind each window and sends
ordinary sway/i3 commands, each addressed by con_id, so it never switches the view on its own. On macOS its daemon
opens a window for every tmux session that runs an agent and places it on its project's AeroSpace workspace.
"""
import argparse
import collections
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback

NAME = re.compile(r"^[A-Za-z0-9._-]{1,24}$")
SAFE_WS = re.compile(r'^[^"\\;\x00-\x1f]{1,64}$')  # a workspace name safe inside "..." in a command
# Workspaces after 10 (key 0) are letters, one key each: the ones no window-manager binding needs
LETTERS = "ACGIMNOPTUXYZ"
LETTER_SLOTS = {f"{n}:{key}": n for n, key in enumerate(LETTERS.lower(), 11)}
AGENTS = {"claude", "codex", "agy"}
TMUX_CLIENTS = {"tmux", "tmux: client"}  # a client's process name: Linux retitles it, macOS shows the binary
# terminals with one process per window: the process tree tells which window runs which agent (footclient, kitty's
# single instance and ghostty share one process across windows, so their windows cannot be told apart)
TERMINAL_APPS = {"Alacritty", "foot"}
BROWSER_APPS = {"google-chrome", "Google-chrome", "chromium", "Chromium", "chromium-browser", "firefox",
                "firefox-esr", "org.mozilla.firefox"}
# argv per terminal: a shell in a folder, and a titled window running a command
TERMINALS = {
    "alacritty": {"shell": lambda t, d: ["alacritty", "--title", t, "--working-directory", d],
                  "run": lambda t, argv: ["alacritty", "--title", t, "-e", *argv]},
    "foot": {"shell": lambda t, d: ["foot", "--title", t, "--working-directory", d],
             "run": lambda t, argv: ["foot", "--title", t, *argv]},
}
MACOS = sys.platform == "darwin"
# macOS: desktop_terminal -> the application `show` opens a window of (and AeroSpace's app-name for it)
MAC_TERMINALS = {"terminal": "Terminal", "ghostty": "Ghostty", "alacritty": "Alacritty"}
# a session name `show` hands to a terminal: these characters mean themselves whether the terminal passes the command
# on as argv or as a shell command line (names are quoted as well)
SAFE_SESSION = re.compile(r"^[A-Za-z0-9._@%+,=-]{1,64}$")
REMOTE_CLIENTS = {"sshd", "sshd-session", "mosh-server"}  # a tmux client below one of these is not on this screen
DEFAULTS = {"projects": [], "min_column_width": 700, "follow": True, "open_shells": True, "open_started": True,
            "terminal": "alacritty", "outputs": {}, "exclude_sessions": [], "reserved_workspaces": [1],  # 1 is home
            "reopen_closed": True}  # macOS
OUTPUT_NAME = re.compile(r"^[A-Za-z0-9_/-]{1,64}$")  # what the sway template lets through into a workspace rule
# a browser window belongs to a project when its whole title is the project's name (Chrome: Name window), with at
# most the browser's own suffix after it, so a page that merely starts with the name does not move a window
BROWSER_SUFFIX = re.compile(r" [-—] (Google Chrome|Chromium|Mozilla Firefox)$")
VIEWER = "agent: "
SHELL_TITLE = VIEWER + "shell "
MISSING = "No matching node"  # sway/i3's reply to a command on a window that has closed
GROUP_MARK = "_al_group_"  # on the tab groups agent-layout formed
MAX_DEPTH = 2  # a window sits in a workspace, or in one column container (tab group or stack) of it
SESSION_PROJECT = "agents"  # the project of a viewer whose session runs outside every project
BACKGROUND = "background.json"   # sessions hidden on purpose (`hide`): tidy leaves them without a window
HOME = Path.home()
STATE_DIR = HOME / ".local/state/agent-layout"
START_SOCKET = HOME / ".local/state/agent-start/tmux.sock"


# ---------------------------------------------------------------------------------------------- configuration

def last_workspace():
    return 10 + len(LETTERS)


def label(n):
    """Default workspace name. Linux keeps the number for ordering and the key for the bar."""
    if 11 <= n <= last_workspace():
        key = LETTERS[n - 11]
        return key if MACOS else f"{n}:{key.lower()}"
    return str(n)


def number(name):
    """Number of a bare workspace, including a default letter label. Bare letters belong to AeroSpace only."""
    if name.isascii() and name.isdigit():
        return int(name) if len(name) <= 2 and (int(name) <= 10 or not MACOS) else None
    if MACOS:
        return 11 + LETTERS.index(name) if len(name) == 1 and name in LETTERS else None
    return LETTER_SLOTS.get(name)


def workspace_name(n, project):
    """A letter keeps its single-key label. Other Linux workspaces keep their project names."""
    return label(n) if 11 <= n <= last_workspace() else f"{n}:{project}"


def order_sides(projects, reserved):
    """Number the projects that name a side: work from the front in list order, personal from the back of the row
    (workspace 10, the 0 key; further into the letters when there are more projects than that)."""
    taken = set(reserved) | {p["workspace"] for p in projects if p.get("workspace")}
    sided = {side: [p for p in projects if p.get("side") == side] for side in ("work", "personal")}
    free = [n for n in range(1, last_workspace() + 1) if n not in taken]
    # the row ends at 10, or as far into the letters as the sided projects need
    free = free[:max(sum(n <= 10 for n in free), len(sided["work"]) + len(sided["personal"]))]
    for p in sided["work"]:
        if free:
            p["workspace"] = free.pop(0)
    for p in sided["personal"]:
        if free:
            p["workspace"] = free.pop()


def load_config(path=None):
    """The deployed config.json over the defaults; ValueError names the first bad key."""
    path = Path(path) if path else HOME / ".config/agent-layout/config.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError("config must be a JSON object")
    # every Mac has Terminal.app; Alacritty may not be installed there
    config = dict(DEFAULTS, **({"terminal": "terminal"} if MACOS else {}))
    config.update(data)
    width = config["min_column_width"]
    if not isinstance(width, int) or isinstance(width, bool) or width < 100:
        raise ValueError("min_column_width must be an integer of at least 100")
    for key in ("follow", "open_shells", "open_started", "reopen_closed"):
        if not isinstance(config[key], bool):
            raise ValueError(key + " must be true or false")
    last = last_workspace()
    reserved = config["reserved_workspaces"]
    if not isinstance(reserved, list) or not all(type(n) is int and 1 <= n <= last for n in reserved) \
            or len(set(reserved)) >= last:
        raise ValueError(f"reserved_workspaces must be a list of workspace numbers (1 to {last}) that leaves one free")
    terminals = MAC_TERMINALS if MACOS else TERMINALS
    if config["terminal"] not in terminals:
        raise ValueError("terminal must be one of " + ", ".join(sorted(terminals)))
    excluded = config["exclude_sessions"]
    if not isinstance(excluded, list) or not all(isinstance(x, str) for x in excluded):
        raise ValueError("exclude_sessions must be a list of session names")
    if not isinstance(config["projects"], list):
        raise ValueError("projects must be a list")
    # a bad output entry costs that workspace its output, not the whole daemon
    outputs = config["outputs"]
    if not isinstance(outputs, dict):
        log(f"config: outputs must map workspace numbers (1 to {last}) to output names: ignored")
        outputs = {}
    good = {}
    for k, v in outputs.items():
        if isinstance(k, str) and k.isdigit() and 1 <= int(k) <= last and isinstance(v, str) and OUTPUT_NAME.match(v):
            good[k] = v
        else:
            log(f"config: outputs entry {k!r}: {v!r} is not a workspace (1 to {last}) and an output name: skipped")
    config["outputs"] = good
    names, numbers = set(), set()
    for p in config["projects"]:
        if not isinstance(p, dict) or not isinstance(p.get("name"), str) or not NAME.match(p["name"]):
            raise ValueError("each project needs a name matching " + NAME.pattern)
        if p["name"] in names:
            raise ValueError("project names must be unique: " + p["name"])
        names.add(p["name"])
        ws = p.get("workspace")
        if ws is not None and (not isinstance(ws, int) or isinstance(ws, bool) or not 1 <= ws <= last or ws in numbers):
            raise ValueError(f"pinned workspaces must be distinct integers from 1 to {last}: " + p["name"])
        numbers.add(ws)
        if p.get("side") not in (None, "work", "personal") or (p.get("side") and ws is not None):
            raise ValueError("a project takes side (work or personal) or a pinned workspace: " + p["name"])
        paths = p.get("paths", [])
        if not isinstance(paths, list) or not all(isinstance(x, str) and x.startswith(("/", "~/")) for x in paths):
            raise ValueError("project paths must be absolute or start with ~/: " + p["name"])
        if ws in reserved:  # the reservation wins over a pin
            log(f"config: {p['name']} is pinned to reserved workspace {ws}: the pin is ignored")
            del p["workspace"]
    order_sides(config["projects"], reserved)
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


def started_at(ticks):
    """A process start time (clock ticks since boot, /proc/PID/stat field 22) as epoch seconds."""
    try:
        with open("/proc/uptime") as f:
            boot = time.time() - float(f.read().split()[0])
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError):
        return float(ticks)


def shell_project(pid, root="/proc"):
    """The project of a terminal agent-layout opened as a shell, from what it was started with: the shell retitles
    the window at will, and a one-shot `tidy` never saw it open."""
    try:
        argv = Path(root, str(pid), "cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return None
    # the launcher's own option, first: not one of a program the terminal runs
    if argv[1:2] == ["--title"] and argv[3:4] == ["--working-directory"] and argv[2].startswith(SHELL_TITLE):
        return argv[2][len(SHELL_TITLE):]
    return None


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


def tmux_clients(pid, procs):
    """The tmux clients (`tmux attach`, `tmux new-session -A`) below a window's process."""
    children = {}
    for p, info in procs.items():
        children.setdefault(info["ppid"], []).append(p)
    found, level, seen = [], [pid], set()
    while level:
        found += [p for p in level if procs.get(p, {}).get("comm") in TMUX_CLIENTS]
        seen.update(level)
        level = [c for p in level for c in children.get(p, []) if c not in seen]
    return found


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

    def _guarded(self, path):
        """A folder macOS asks about before a launchd job reads it: no git there, the path rules decide."""
        folders = ["/Volumes", *(os.path.realpath(self.home / d) for d in ("Documents", "Desktop", "Downloads"))]
        return any(path == f or path.startswith(f + "/") for f in folders)

    def _resolve(self, path):
        best = None
        for base, name in self.rules:
            if (path == base or path.startswith(base.rstrip("/") + "/")) and (not best or len(base) > len(best[0])):
                best = (base, name)
        if best:
            return best[1], best[0]
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        common = None
        if not (MACOS and self._guarded(path)):
            try:
                out = subprocess.run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                     capture_output=True, text=True, timeout=2, env=env)
                common = Path(out.stdout.strip()) if out.returncode == 0 else None
            except (OSError, subprocess.SubprocessError):
                pass
        if common and common.name == ".git":
            if NAME.match(common.parent.name):
                return common.parent.name, str(common.parent)
            log(f"{common.parent}: the folder name is not a project name ({NAME.pattern}); add it to projects")
        src = os.path.realpath(self.home / "src")
        if path.startswith(src + "/"):
            first = path[len(src) + 1:].split("/")[0]
            if NAME.match(first):
                return first, src + "/" + first
        return None, None


def started_sessions():
    """agent-start's live tmux sessions: name -> (folder, created epoch); None when tmux could not say."""
    if not START_SOCKET.exists() or not shutil.which("tmux"):
        return {}
    try:
        out = subprocess.run(["tmux", "-S", str(START_SOCKET), "list-sessions", "-F",
                              "#{session_name}\t#{session_created}\t#{pane_current_path}"],
                             capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        # no server on the socket is "no sessions"; anything else is a failure to retry
        return {} if "no server running" in out.stderr or "error connecting" in out.stderr else None
    sessions = {}
    for line in out.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[1].isdigit():
            sessions[parts[0]] = (parts[2], int(parts[1]))
    return sessions


# ---------------------------------------------------------------------------------------------- the tree model

def terminal_pids(tree):
    """The process ids of the terminal windows in a get_tree reply."""
    found = []
    for key in ("nodes", "floating_nodes"):
        for n in tree.get(key) or []:
            found += terminal_pids(n)
    app = tree.get("app_id") or (tree.get("window_properties") or {}).get("class") or ""
    if tree.get("pid") and app in TERMINAL_APPS and not tree.get("nodes"):
        found.append(tree["pid"])
    return found


class Model:
    """The window tree, indexed: windows with kind/project, workspaces with their columns."""

    def __init__(self, tree, classify_window, project_names=None):
        self.nodes, self.parent, self.ws_of = {}, {}, {}
        self.workspaces = {}  # name -> workspace node
        self.by_number = collections.defaultdict(list)
        self.ws_projects = {}
        self.letter_marks = collections.defaultdict(dict)  # slot -> mark -> project, including windows moved away
        self.marked_windows = set()
        self.focused = self.focused_ws = None
        self.floating = set()
        self._index(tree, None, None, False)
        if project_names is not None:  # include live projects before classifying named browsers
            project_names.update(self.ws_projects.values())
        self.windows = {}
        unmarked = collections.defaultdict(set)
        for cid, n in self.nodes.items():
            if n.get("type") in ("con", "floating_con") and not n.get("nodes") and self.ws_of.get(cid) \
                    and (n.get("pid") or n.get("window")):
                w = {"id": cid, "pid": n.get("pid"), "xid": n.get("window"), "title": n.get("name") or "",
                     "app": n.get("app_id") or (n.get("window_properties") or {}).get("class") or "",
                     "workspace": self.ws_of[cid], "floating": cid in self.floating
                     or bool(n.get("fullscreen_mode")), "kind": "other", "project": None, "order": 0, "root": None}
                if not w["floating"]:
                    w.update(classify_window(w))
                self.windows[cid] = w
                if w["project"] and cid not in self.marked_windows:
                    unmarked[w["workspace"]].add(w["project"])
        # Before letter bindings, project "a" could be on 11 or 11:a. Only the windows
        # can distinguish that second case from an unclaimed letter key.
        for slot in range(11, last_workspace() + 1):
            names = self.by_number.get(slot, [])
            if len(names) != 1 or names[0] in self.ws_projects:
                continue
            ws = names[0]
            if len(unmarked[ws]) == 1:
                project, = unmarked[ws]
                if ws in (str(slot), f"{slot}:{project}"):
                    self.ws_projects[ws] = project

    def _index(self, n, parent, ws, floating):
        cid = n.get("id")
        if n.get("type") == "workspace":
            ws = n.get("name")
            if ws != "__i3_scratch":
                self.workspaces[ws] = n
                self.by_number[self.ws_number(ws)].append(ws)
                prefix, _, project = (ws or "").partition(":")
                if ws not in LETTER_SLOTS and number(prefix) is not None and NAME.fullmatch(project):
                    self.ws_projects[ws] = project
        for mark in n.get("marks") or []:
            # The id makes the mark unique, but i3 assigns new container ids on restart.
            match = re.fullmatch(r"_al_([0-9]{2})_[0-9]+_(.+)", mark)
            if match and NAME.fullmatch(match[2]):
                slot, project = int(match[1]), match[2]
                self.marked_windows.add(cid)
                self.letter_marks[slot][mark] = project
                if LETTER_SLOTS.get(ws) == slot:
                    # Conflicts left by an older daemon have no timestamps. Break ties by project name.
                    self.ws_projects[ws] = min(project, self.ws_projects.get(ws, project))
        if cid is not None:
            self.nodes[cid] = n
            if floating:
                self.floating.add(cid)
            self.parent[cid] = parent
            if ws and ws != "__i3_scratch":
                self.ws_of[cid] = ws
        if n.get("focused") and n.get("type") in ("con", "floating_con"):
            self.focused = cid
        if n.get("focused") and n.get("type") == "workspace":
            self.focused_ws = n.get("name")
        for key in ("nodes", "floating_nodes"):
            for c in n.get(key) or []:
                self._index(c, cid, ws, floating or key == "floating_nodes")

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

    def depth(self, cid):
        """Containers between a window and its workspace plus one: a column that is the window itself is 1."""
        d = 0
        # a window that closed since the tree was read is no longer in nodes: depth 0, not a KeyError
        while cid is not None and cid in self.nodes and self.nodes[cid].get("type") != "workspace":
            d += 1
            cid = self.parent.get(cid)
        return d

    def ws_number(self, name):
        num = self.workspaces.get(name, {}).get("num")
        if num is not None:
            return num if num >= 0 else None
        # Without an IPC number (e.g. a proposed name), read the leading ASCII digits.
        prefix = re.match(r"[0-9]+", name or "")
        return number(prefix[0]) if prefix else None

    def ws_project(self, name):
        return self.ws_projects.get(name)

    def ws_width(self, ws):
        return (self.workspaces.get(ws) or {}).get("rect", {}).get("width", 0)


# ---------------------------------------------------------------------------------------------- decisions (pure)

def max_columns(model, ws, config):
    return max(1, model.ws_width(ws) // config["min_column_width"])


def agent_columns(model, ws, skip=None):
    return [c for c in model.columns(ws)
            if any(model.windows.get(x, {}).get("kind") == "agent" for x in model.leaves(c) if x != skip)]


def project_workspace(model, project, config):
    """The live workspace owned by this project, or None."""
    return next((ws for ws, owner in model.ws_projects.items() if owner == project
                 and model.ws_number(ws) not in config["reserved_workspaces"]), None)


def target_workspace(model, project, config):
    """(workspace name, workspace to rename or None) for a project; (None, None) when none is free.

    An existing project workspace wins, followed by a pin, the lowest bare workspace with just this
    project's agents, then the lowest number with no window at all.
    A reserved workspace is never a project's, whatever it is named."""
    reserved = set(config["reserved_workspaces"])
    by_number = model.by_number

    def adopt(old):
        name = workspace_name(model.ws_number(old), project)
        return name, old if name != old else None

    name = project_workspace(model, project, config)
    if name:
        n = model.ws_number(name)
        if n in range(11, last_workspace() + 1) and len(by_number[n]) == 1:
            return adopt(name)
        return name, None
    claimed = {n for n, names in by_number.items() if len(names) > 1 or model.ws_project(names[0])}
    pins = {p["workspace"]: p["name"] for p in config["projects"] if p.get("workspace")}

    def adoptable(name):
        n = number(name)
        return n is not None and n not in claimed | reserved and pins.get(n, project) == project \
            and all(w["project"] == project for w in model.agents(ws=name))

    def empty(name):
        node = model.workspaces[name]
        return not node.get("nodes") and not node.get("floating_nodes")

    pinned = next((n for n, name in pins.items() if name == project), None)
    if pinned and pinned not in claimed:
        here = by_number.get(pinned)
        if not here:
            return workspace_name(pinned, project), None
        if number(here[0]) == pinned:
            return adopt(here[0])
    held = sorted({w["workspace"] for w in model.agents(project) if adoptable(w["workspace"])}, key=number)
    if held:
        return adopt(held[0])
    for n in range(1, last_workspace() + 1):
        if n in claimed | reserved or pins.get(n, project) != project:
            continue
        here = by_number.get(n)
        if not here:
            return workspace_name(n, project), None
        if number(here[0]) == n and empty(here[0]):
            return adopt(here[0])
    return None, None


def is_plain_column(model, cid):
    """A column agent-layout may stack another agent into: a window, or a split of nothing but windows. Never a tab
    group, and never a split that holds a container (an old or hand-made nest, which `tidy` flattens)."""
    n = model.nodes[cid]
    kids = n.get("nodes") or []
    return not kids or (n.get("layout") not in ("tabbed", "stacked") and not any(k.get("nodes") for k in kids))


def placement(model, wid, ws, config):
    """How an agent window joins its project workspace. The workspace is a flat row of columns, a column being one
    window, a tab group (the first agent with its shells) or a plain stack of agents: never deeper than that.
    ("ok",)                 already in an agent column there (manual arrangements stick)
    ("first",)              no agent there yet: move it in
    ("column", anchor)      a new column right of the last agent column (also when every column is a tab group)
    ("stack", anchor, wrap) below the shortest column that is not a tab group, wrapping a lone window first; a
                            first agent on its own is passed over while another such column exists."""
    w = model.windows[wid]
    cols = agent_columns(model, ws, skip=wid)
    if w["workspace"] == ws:
        # in place, wherever Daniel put it, unless it is a later agent hidden in the tab group
        in_tabs = model.nodes.get(model.parent.get(wid), {}).get("layout") in ("tabbed", "stacked")
        if not in_tabs or model.agents(w["project"], ws)[0]["id"] == wid:
            return ("ok",)
    if not cols:
        return ("first",)
    plain = [c for c in cols if is_plain_column(model, c)]
    # the first agent on its own keeps its column, so that its shell can still tab behind it
    first = next((a["id"] for a in model.agents(w["project"], ws) if a["id"] != wid), None)
    plain = [c for c in plain if [x for x in model.leaves(c) if x != wid] != [first]] or plain
    if len(cols) < max_columns(model, ws, config) or not plain:
        return ("column", model.leaves(cols[-1])[-1])

    def agents_in(c):
        return sum(1 for x in model.leaves(c) if x != wid and model.windows.get(x, {}).get("kind") == "agent")
    col = min(plain, key=lambda c: (agents_in(c), -cols.index(c)))
    if not model.nodes[col].get("nodes"):
        return ("stack", col, col)
    return ("stack", [k["id"] for k in model.nodes[col]["nodes"] if k["id"] != wid][-1], None)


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
            if model.column_of(w["id"]) == w["id"] and spare:
                continue  # a column of its own already, and there is room for it
            if spare and column is None:
                column = w["id"]
            else:
                todo.append(w["id"])
    return first, todo, column

# ---------------------------------------------------------------------------------------------- I/O

class IPC:
    def __init__(self, binary=None):
        self.bin = binary or ("swaymsg" if os.environ.get("SWAYSOCK") else "i3-msg")
        self.gone = False  # the last run() failed only because a window it named had closed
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
        # a window that closed between the read and the command: not an error, the caller decides what is left to do
        self.gone = bool(bad) and all(MISSING in str(r.get("error")) for r in bad)
        if bad and not self.gone:
            log(f"command failed: {text}: {bad}")
        return not bad

    def subscribe(self):
        return subprocess.Popen([self.bin, "-r", "-m", "-t", "subscribe", '["window","shutdown"]'],
                                stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)


def log(message):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        path = STATE_DIR / "agent-layout.log"
        try:
            if path.stat().st_size > 1 << 20:
                path.replace(path.with_suffix(".log.1"))
        except OSError:
            pass
        with path.open("a") as f:
            f.write(time.strftime("%F %T ") + message.rstrip() + "\n")
    except OSError:
        pass


_CHILDREN = []


def spawn(argv, cwd=None, quiet=False):
    """Start a window's program detached from us; reap() collects it once it exits. A failure to start is logged
    unless quiet (a caller that retries logs the first one only)."""
    reap()
    try:
        child = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        if not quiet:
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

    MAX_TRIES = 3  # starts of a session's viewer before the daemon stops retrying it

    tmux_cache = None  # the default tmux server's clients and panes, read once per model and only if a window needs them

    def __init__(self, ipc, config, proc_root="/proc"):
        self.ipc, self.config, self.proc_root = ipc, config, proc_root
        self.projects = Projects(config)
        self.sessions = {}      # agent-start session -> (folder, created epoch)
        self.shell_pids = {}    # pid of a shell agent-layout opened -> project
        self.shell_wanted = {}  # project -> when its shell was opened, until the window shows up
        self.procs, self.procs_at = {}, 0.0
        self.project_names = set()
        self.title_hints = {}   # con id -> project, from a shell's first title "agent: shell <project>"
        self.attempts = {}      # session key -> failed viewer starts so far

    # -- model
    def classify(self, w):
        title = w["title"]
        if title.startswith(VIEWER) and title[len(VIEWER):] in self.sessions:
            folder, created = self.sessions[title[len(VIEWER):]]
            project, root = self.projects.root_of(folder)
            # a session outside every project still gets a workspace, rather than the one that had focus
            return {"kind": "agent", "project": project or SESSION_PROJECT, "root": root, "order": created,
                    "session": title[len(VIEWER):]}
        pid = w["pid"] or (x_pid(w["xid"]) if w["app"] in TERMINAL_APPS else None)
        if pid and w["app"] in TERMINAL_APPS:
            agent = topmost_agent(pid, self.procs) or self.tmux_agent(pid)
            if agent:
                project, root = self.projects.root_of(proc_cwd(agent, self.proc_root))
                return {"kind": "agent" if project else "other", "project": project, "root": root, "pid": pid,
                        "agent_pid": agent, "order": started_at(self.procs[agent]["start"])}
            # a shell agent-layout opened: by its pid here, or by the title it opened with (another process did)
            project = self.shell_pids.get(pid) or self.title_hints.get(w["id"]) or shell_project(pid, self.proc_root)
            return {"kind": "shell", "project": project, "pid": pid}
        if w["app"] in BROWSER_APPS:
            name = BROWSER_SUFFIX.sub("", title)
            if name in self.project_names:
                return {"kind": "browser", "project": name}
        return {}

    PROCS_MAX_AGE = 2.0  # seconds a /proc read may be reused by the steps of one operation

    def tree_model(self):
        """The window tree alone, every window of kind other: for steps that only follow containers around."""
        return Model(self.ipc.get("get_tree"), lambda w: {})

    def scan_procs(self):
        self.procs, self.procs_at = read_procs(self.proc_root), time.monotonic()
        self.tmux_cache = None
        # a shell that has exited is forgotten, so its pid reused by another terminal is not taken for ours
        self.shell_pids = {p: n for p, n in self.shell_pids.items() if p in self.procs}

    def has_agent(self, pid):
        """Whether an agent runs below a window's process, from a fresh /proc scan alone (no tree read)."""
        self.scan_procs()
        return bool(topmost_agent(pid, self.procs) or self.tmux_agent(pid))

    def tmux_agent(self, pid):
        """The agent behind a terminal that runs a tmux client of the default server, such as `cw` and `cwt`
        (`tmux new-session -As work-...`): the agent is the server's child, not the terminal's. Clients of
        agent-start's server are not in the default server's list, so they stay the viewers' business (by title)."""
        clients = tmux_clients(pid, self.procs)
        if not clients:
            return None
        if self.tmux_cache is None:  # at most two quick tmux calls per model, and only when a window has a client
            by_client = {}
            for line in tmux_lines(None, "list-clients", "-F", "#{client_pid}\t#{client_session}", timeout=2):
                client, _, session = line.partition("\t")
                if client.isdigit():
                    by_client[int(client)] = session
            panes = {}
            for line in tmux_lines(None, "list-panes", "-a", "-F", "#{pane_pid}\t#{session_name}", timeout=2):
                pane, _, session = line.partition("\t")
                if pane.isdigit():
                    panes.setdefault(session, []).append(int(pane))
            self.tmux_cache = (by_client, panes)
        by_client, panes = self.tmux_cache
        found = [a for c in clients for p in panes.get(by_client.get(c), []) if (a := topmost_agent(p, self.procs))]
        return min(found, key=lambda a: self.procs[a]["start"]) if found else None

    def model(self, reuse_procs=False, tree=None):
        """The tree with every window classified. A /proc scan is most of the cost, and what runs in a process does
        not change within one operation, so a step that follows another may reuse the last scan (reuse_procs).
        tree: a get_tree reply the caller already has."""
        tree = tree or self.ipc.get("get_tree")
        # a terminal that opened after the scan would be taken for a shell: rescan for it
        if not (reuse_procs and self.procs and time.monotonic() - self.procs_at < self.PROCS_MAX_AGE
                and all(p in self.procs for p in terminal_pids(tree))):
            self.scan_procs()
        self.project_names = {p["name"] for p in self.config["projects"]}
        return Model(tree, self.classify, self.project_names)

    # -- primitives
    def _join(self, wid, anchor):
        """Put a window next to another one (inside the anchor's container), by a temporary mark; False when a step
        failed (ipc.gone says whether a window had closed)."""
        return self._anchored(f"[con_id={anchor}] mark --add _al_anchor", f"[con_id={wid}] move container to mark _al_anchor")

    def _anchored(self, *steps):
        """Run steps around the temporary mark. A failed step skips the rest, which would leave the mark behind."""
        ok = self.ipc.run(*steps, "unmark _al_anchor")
        if not ok:
            gone = self.ipc.gone
            self.ipc.run("unmark _al_anchor")
            self.ipc.gone = gone
        return ok

    def _eject(self, wid, direction="right", tries=4):
        """Move a window out of nested containers until it is a column of its workspace."""
        for _ in range(tries):
            m = self.tree_model()
            p = m.parent.get(wid)
            if p is None or m.nodes[p].get("type") == "workspace":
                return
            self.ipc.run(f"[con_id={wid}] move {direction}")

    def flatten(self, ws=None):
        """Lift windows nested deeper than a column holding windows (workspace > container > window) to that level,
        on project workspaces only (one, or all). Nothing placed here nests further; `tidy` undoes an old nest."""
        for _ in range(3):  # a move can re-wrap its neighbours, so look again until nothing is left too deep
            m = self.tree_model()
            deep = [cid for cid, w in sorted(m.windows.items()) if m.depth(cid) > MAX_DEPTH and not w["floating"]
                    and (not ws or w["workspace"] == ws) and m.ws_project(w["workspace"])
                    and m.ws_number(w["workspace"]) not in self.config["reserved_workspaces"]]
            if not deep:
                return  # only project workspaces: another workspace's layout is none of its business
            for cid in deep:
                top = m.column_of(cid)
                for _ in range(len(m.leaves(top)) + 2):
                    if self.tree_model().depth(cid) <= MAX_DEPTH:
                        break
                    self.ipc.run(f"[con_id={cid}] move right")

    def _front(self, m, ws, first):
        """Bring the first agent to the front of its tab group. Only a focus command does that in sway/i3, so focus
        it and return focus at once; skipped when the workspace is hidden on another output than the focused one,
        where the focus would leave that output showing it."""
        try:
            info = {w["name"]: w for w in self.ipc.get("get_workspaces")}
        except (RuntimeError, ValueError):
            return
        m = Model(self.ipc.get("get_tree"), lambda w: {})  # focus now, not when the caller read the tree
        here, there = info.get(m.focused_ws or ""), info.get(ws)
        if not there or (not there.get("visible") and here and there.get("output") != here.get("output")):
            return
        if m.focused:
            back = f"[con_id={m.focused}] focus"
        elif m.focused_ws and SAFE_WS.match(m.focused_ws):
            back = f'workspace "{m.focused_ws}"'
        else:
            return
        self.ipc.run(f"[con_id={first}] focus", back)

    # -- actions
    def ensure_workspace(self, model, project):
        """The project's workspace name after any rename, and whether it already belonged to the project."""
        name, rename = target_workspace(model, project, self.config)
        if not name:
            log(f"no free workspace for {project}: its windows stay where they are")
            return None, False
        if rename:
            if not self.ipc.run(f'rename workspace "{rename}" to "{name}"'):
                return None, False
        elif name not in model.workspaces:
            self._assign_output(name, model.ws_number(name))
        return name, model.ws_project(rename or name) == project

    def _mark_letter(self, model, ws, wid, project):
        # Like the tab-group marks, this survives reload and is visible to a separate tidy process.
        if ws in LETTER_SLOTS:
            slot = LETTER_SLOTS[ws]
            # Retire the previous owner's marks before a moved window can bring one back to this slot.
            obsolete = [f"unmark {mark}" for mark, owner in model.letter_marks[slot].items() if owner != project]
            self.ipc.run(*obsolete, f"[con_id={wid}] mark --add _al_{slot}_{wid}_{project}")

    def _assign_output(self, name, number):
        """A new `N:project` workspace is created on the focused output, and the WM config's `workspace N output X`
        rule names only the bare number, so give the full name the same rule before the first window moves in (sway
        accepts the rule at run time; i3 does not, and its workspaces stay where they are created). The workspace
        then appears on that output, hidden if the output shows another one, and the view does not change."""
        output = self.config["outputs"].get(str(number))
        if not output or os.path.basename(self.ipc.bin) != "swaymsg":
            return
        try:
            known = {o["name"] for o in self.ipc.get("get_outputs") if o.get("active", True)}
        except (RuntimeError, ValueError, KeyError, TypeError):
            return
        if output in known:  # a rule for a monitor that is not plugged in is the WM config's to apply
            self.ipc.run(f'workspace "{name}" output {output}')

    def place_agent(self, wid, follow=None, reuse_procs=False, open_shell=True):
        """Move one agent window to its project's workspace and fit it in; True when it moved. reuse_procs: the
        caller scanned /proc a moment ago (see model())."""
        m = self.model(reuse_procs)
        w = m.windows.get(wid)
        if not w or w["kind"] != "agent" or w["floating"]:
            return False
        ws, existed = self.ensure_workspace(m, w["project"])
        if not ws:
            return False
        m = self.model(reuse_procs=True)
        # During the output lookup or rename a window can close or be moved by hand.
        current = m.windows.get(wid)
        if not current or current["workspace"] not in (w["workspace"], ws) or current["project"] != w["project"]:
            return False
        how = placement(m, wid, ws, self.config)
        had_focus = m.focused == wid
        ok = True
        if how[0] == "first":
            ok = self.ipc.run(f'[con_id={wid}] move container to workspace "{ws}"')
        elif how[0] == "column":
            ok = self._join(wid, how[1])
            if ok:
                self._eject(wid)
        elif how[0] == "stack":
            _, anchor, wrap = how
            if wrap:
                self.ipc.run(f"[con_id={wrap}] splitv")
            ok = self._join(wid, anchor)
        if not ok and self.ipc.gone:
            return False  # the window closed meanwhile: nothing left to place
        if ok:
            self._mark_letter(m, ws, wid, w["project"])
        self.ipc.run(f'[con_id={wid}] title_format "{w["project"]} · %title"')
        moved = how[0] != "ok"
        if moved and had_focus and (self.config["follow"] if follow is None else follow):
            self.ipc.run(f'workspace "{ws}"', f"[con_id={wid}] focus")
        if open_shell and not existed and self.config["open_shells"]:
            self.open_shell(w["project"], w.get("root"))
        return moved

    def arrange(self, ws, project, only=None):
        """Tab shells (and the project's browser, when no column is spare) behind the first agent: every one on the
        workspace for a tidy, otherwise only the windows in `only`, so what Daniel arranged stays."""
        m = self.model(reuse_procs=True)
        if ws not in m.workspaces:
            return
        first, todo, column = group_plan(m, ws, project, self.config)
        if first is None:
            return
        if only is not None:
            todo = [x for x in todo if x in only]
            column = column if column in only else None
        if column:
            self._join(column, m.leaves(agent_columns(m, ws)[-1])[-1])
            self._eject(column)
            m = self.model(reuse_procs=True)
        if not todo:
            return
        group = m.parent[first]
        if m.nodes[group].get("type") == "workspace":  # a lone column: make it the tab group (one level)
            self.ipc.run(f"[con_id={first}] splith", f"[con_id={first}] layout tabbed")
        # else it is already in a tab group, or in a stack column, where the shells join as one more window: a tab
        # group made around it there would nest a third level
        self._anchored(f"[con_id={first}] mark --add _al_anchor",
                       *(f"[con_id={x}] move container to mark _al_anchor" for x in todo))
        group = self.tree_model().parent.get(first)
        if group is not None:  # a mark, so the daemon knows the groups a one-shot `tidy` formed, across reloads
            self.ipc.run(f"[con_id={group}] mark --add {GROUP_MARK}{group}")
        if m.focused not in todo:  # a window just tabbed behind that Daniel is typing in stays in front
            self._front(m, ws, first)

    def regroup(self):
        """After a close: shells left in a tab group agent-layout formed, whose agent is gone, go behind the next
        agent there. Tab groups Daniel made himself are not touched."""
        tree = self.ipc.get("get_tree")  # a close with no such group around needs no /proc scan
        if not any(k.startswith(GROUP_MARK) for c in Model(tree, lambda w: {}).nodes.values() for k in c.get("marks") or []):
            return
        m = self.model(tree=tree)
        for ws in list(m.workspaces):
            project = m.ws_project(ws)
            agents = m.agents(project, ws) if project else []
            if not agents:
                continue
            orphans = []
            for c in m.nodes.values():
                if any(k.startswith(GROUP_MARK) for k in c.get("marks") or []) and c.get("layout") in ("tabbed", "stacked") and m.ws_of.get(c["id"]) == ws:
                    leaves = m.leaves(c["id"])
                    if leaves and all(m.windows[x]["kind"] in ("shell", "browser") for x in leaves):
                        orphans += leaves
            if orphans:
                self.arrange(ws, project, only=set(orphans))

    def open_shell(self, project, root):
        """A plain terminal in the project's root; no_focus in the WM config keeps it from taking keystrokes."""
        if not root or not os.path.isdir(root) or time.monotonic() - self.shell_wanted.get(project, -60) < 30:
            return
        pid = spawn(TERMINALS[self.config["terminal"]]["shell"](SHELL_TITLE + project, root), cwd=root)
        if pid:
            self.shell_pids[pid] = project
            self.shell_wanted[project] = time.monotonic()

    def place_aux(self, wid, reuse_procs=False, off_reserved=False):
        """A shell agent-layout opened, or a browser named for a project, goes to the project's workspace. A terminal
        Daniel opens himself stays where the window manager put it."""
        m = self.model(reuse_procs)
        w = m.windows.get(wid)
        if not w or w["floating"] or w["kind"] not in ("shell", "browser"):
            return False
        project = w.get("project")
        if not project:
            return False
        current = project_workspace(m, project, self.config)
        # `tidy` takes one off a reserved workspace even when its project has no agent left
        stranded = off_reserved and m.ws_number(w["workspace"]) in self.config["reserved_workspaces"]
        if not stranded and (not current or not m.agents(project, current)):
            return False
        ws, _ = self.ensure_workspace(m, project)
        if not ws:
            return False
        self.shell_wanted.pop(project, None) if w["kind"] == "shell" else None
        if w["workspace"] not in (current, ws) and not self.ipc.run(f'[con_id={wid}] move container to workspace "{ws}"'):
            return False
        self._mark_letter(m, ws, wid, project)
        self.arrange(ws, project, only={wid})
        return True

    def refresh_sessions(self):
        """True when the sessions are known; on a tmux failure the last known ones stay."""
        sessions = started_sessions()
        if sessions is None:
            return False
        self.sessions = sessions
        return True

    def open_viewer(self, name, quiet=False):
        """True when the terminal started."""
        return spawn(TERMINALS[self.config["terminal"]]["run"](
            VIEWER + name, [str(HOME / ".local/bin/agent-start"), "attach", name]), quiet=quiet) is not None

    def shown_sessions(self, m):
        """Sessions already on this screen: a viewer window of ours, or a local terminal attached to them."""
        return {w.get("session") for w in m.windows.values()} | local_client_sessions(START_SOCKET, self.procs)

    def session_key(self, name):
        return f"{name}@{self.sessions[name][1]}"

    def live_keys(self):
        return {f"{n}@{c}" for n, (_, c) in self.sessions.items()}

    def new_sessions(self, seen):
        """A viewer for each agent-start session not seen before; returns the seen set, pruned to live sessions.
        A viewer Daniel closes is not reopened: only `tidy` or `show` opens one again. A viewer that did not start
        stays out of the set, so the next poll retries it: MAX_TRIES times in all, the first failure logged."""
        failed = set()
        pending = [n for n in self.sessions if self.session_key(n) not in seen]
        if self.config["open_started"] and pending:  # the poll every 5 s reads the tree and /proc only for news
            shown = self.shown_sessions(self.model())
            for name in pending:
                key = self.session_key(name)
                if name in shown:
                    continue
                tries = self.attempts.get(key, 0)
                if self.open_viewer(name, quiet=tries > 0):
                    self.attempts.pop(key, None)
                    continue
                self.attempts[key] = tries + 1
                if tries + 1 >= self.MAX_TRIES:
                    log(f"giving up on a viewer for {name} after {self.MAX_TRIES} tries; `agent-layout show` tries again")
                else:
                    failed.add(key)
        live = self.live_keys()
        self.attempts = {k: v for k, v in self.attempts.items() if k in live}
        return ((seen | live) & live) - failed

    def set_background(self, name, hidden):
        """Record a session as hidden on purpose (tidy leaves it) or not; hidden also counts as seen, which keeps
        the daemon from opening a viewer for it."""
        key, live = self.session_key(name), self.live_keys()
        with state_lock():
            background = load_seen(BACKGROUND)
            save_seen(((background | {key}) if hidden else (background - {key})) & live, BACKGROUND)
            if hidden:
                seen = load_seen()
                if not (STATE_DIR / "viewers.json").exists():
                    seen |= live  # else a daemon's first run would count every other live session as new
                save_seen(seen | {key})

    def _known_session(self, name):
        if not self.refresh_sessions():
            print("agent-layout: tmux did not answer", file=sys.stderr)
            return False
        if name not in self.sessions:
            print(f"agent-layout: no agent-start session {printable(name)}; running: "
                  + (", ".join(printable(n) for n in sorted(self.sessions)) or "none"), file=sys.stderr)
            return False
        return True

    def show_viewer(self, name):
        """Open a viewer window for one session (background -> window), placed like an automatic one."""
        if not self._known_session(name):
            return 1
        self.set_background(name, False)
        if name in self.shown_sessions(self.model()):
            print(f"{printable(name)}: already open in a terminal")
            return 0
        if not self.open_viewer(name):
            print(f"agent-layout: could not start {self.config['terminal']}", file=sys.stderr)
            return 1
        if not daemon_running() or paused():  # a running daemon places a new window itself; otherwise do it here
            for _ in range(25):
                time.sleep(0.2)
                w = next((x for x in self.model().windows.values() if x.get("session") == name), None)
                if w:
                    self.place_agent(w["id"], follow=False)
                    break
        print(f"{printable(name)}: opened")
        return 0

    def hide_viewer(self, name):
        """Close a session's viewer window (window -> background): the session keeps running, and neither the
        daemon nor `tidy` opens a viewer for it until `show`."""
        if not self._known_session(name):
            return 1
        self.set_background(name, True)
        m = self.model()
        viewers = [w["id"] for w in m.windows.values() if w["title"] == VIEWER + name]
        extra = local_client_counts(START_SOCKET, self.procs)[name] - len(viewers)
        for wid in viewers:
            self.ipc.run(f"[con_id={wid}] kill")
        print(f"{printable(name)}: in the background" + (f", {len(viewers)} viewer window closed" if viewers else ""))
        if extra > 0:
            print(f"{extra} more local terminal(s) are attached to it, not viewers agent-layout opened: detach there (C-b d)")
        return 0

    def tidy(self, ws=None):
        """Flatten nesting, place every agent (of one workspace's project, or all), gather named browsers, tab every shell behind
        its first agent, and open what is missing: a shell per project workspace, a viewer per agent-start session
        that is not hidden (`hide`).
        This is the only thing that rearranges windows that are already placed."""
        self.refresh_sessions()
        self.flatten(ws)
        m = self.model()
        project = m.ws_project(ws) if ws else None
        # the projects in hand: that workspace's, and those of the agents on it (a bare one names none)
        scope = {project} | {w["project"] for w in m.windows.values() if ws and w["workspace"] == ws}
        scope.discard(None)
        for w in m.agents():
            if ws is None or w["workspace"] == ws or w["project"] in scope:
                # shells are opened last, once those there are have moved too
                self.place_agent(w["id"], follow=False, reuse_procs=True, open_shell=False)
        m = self.model(reuse_procs=True)
        reserved = self.config["reserved_workspaces"]
        for w in list(m.windows.values()):
            if (w["kind"] == "browser" or w["kind"] == "shell" and m.ws_number(w["workspace"]) in reserved) \
                    and (ws is None or w["project"] in scope):
                self.place_aux(w["id"], reuse_procs=True, off_reserved=True)
        m = self.model(reuse_procs=True)
        for name in list(m.workspaces):
            p = m.ws_project(name)
            if not p or (ws and name != ws and p not in scope):
                continue
            number = m.ws_number(name)
            if number in reserved:  # a project's name left from before the number was reserved
                if not m.agents(p, name) and label(number) not in m.workspaces and SAFE_WS.match(name):
                    self.ipc.run(f'rename workspace "{name}" to "{label(number)}"')
                continue
            self.arrange(name, p)
            agents = m.agents(p, name)
            if agents and self.config["open_shells"] and not any(
                    x["kind"] == "shell" and (x["workspace"] == name or x["project"] == p) for x in m.windows.values()):
                self.open_shell(p, agents[0].get("root"))
        if self.config["open_started"] and ws is None:
            shown = self.shown_sessions(self.model())
            background = load_seen(BACKGROUND)
            for name in self.sessions:
                if name not in shown and self.session_key(name) not in background:
                    self.open_viewer(name)


# ---------------------------------------------------------------------------------------------- daemon

def paused():
    return (STATE_DIR / "paused").exists()


@contextlib.contextmanager
def state_lock():
    """One writer at a time over viewers.json and background.json: the daemon and the CLI both read-modify-write."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "state.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_seen(name="viewers.json"):
    """A set of session keys from a state file; empty when there is none. A file that does not parse is set aside
    as <name>.corrupt (its keys stay readable) and logged, not silently overwritten."""
    path = STATE_DIR / name
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise ValueError("expected a JSON list of strings")
        return set(data)
    except OSError:
        return set()
    except (ValueError, TypeError):
        log(f"{path} does not parse; moved to {path.name}.corrupt")
        try:
            path.replace(path.with_name(name + ".corrupt"))
        except OSError:
            pass
        return set()


def save_seen(seen, name="viewers.json"):
    write_state(name, sorted(seen))


def write_state(name, data):
    """A state file, replaced whole."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data))
        os.replace(tmp, STATE_DIR / name)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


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


class Daemon:
    """Window events in, placements out. Only windows new to the daemon are placed: what exists when it starts (a
    reload restarts it) and whatever it has placed once is Daniel's to arrange, until he runs `agent-layout tidy`."""

    SETTLE = 0.6    # seconds a window's titles must be quiet before it is classified
    MAX_WAIT = 2.0  # ... or this long after its first event
    # A terminal whose title changes all the time (a progress display) and that runs no agent is looked at every
    # SETTLE..MAX_WAIT seconds, each time a tree read and a /proc scan. After CHATTY looks, each less than
    # CHATTY_GAP after the one before (a progress display, not a shell's title per command), it is looked at only
    # every MUTE seconds, until its titles stop for QUIET. An event of a muted window checks just that window's
    # processes, at most every PROBE seconds, and ends the muting when an agent has started there.
    CHATTY, CHATTY_GAP, QUIET, MUTE, PROBE = 8, 4.0, 30.0, 20.0, 3.0

    def __init__(self, layout):
        self.layout = layout
        self.done = set()     # con ids decided: placed, or not ours to place
        self.due = {}         # con id -> when to classify it
        self.first = {}       # con id -> its first pending event
        self.fresh = set()    # con ids whose pending events include "new": only those place a shell
        self.seen = load_seen()
        self.baseline = False
        self.quiet = {}       # con id -> (looks in a row that found no agent, when the last was)
        self.probed = {}      # con id -> when a muted window's processes were last checked

    def start(self):
        """Windows that exist now are left where they are; plain terminals stay watched, so `claude` started in one
        later is still placed."""
        known = self.layout.refresh_sessions()  # first, so existing viewers classify as agents
        m = self.layout.model()
        self.done = {cid for cid, w in m.windows.items() if not self.watch_shell(w)}
        self.baseline = not self.seen  # no record yet: the sessions live now count as seen, not as new
        if known:
            self.sync_seen()

    @staticmethod
    def watch_shell(w):
        # A viewer can look like a shell until tmux answers.
        return w["kind"] == "shell" and (not w["title"].startswith(VIEWER) or w["title"].startswith(SHELL_TITLE))

    def sync_seen(self):
        with state_lock():  # `hide` writes the same file from the CLI
            live = {f"{n}@{c}" for n, (_, c) in self.layout.sessions.items()}
            if self.baseline:
                seen, self.baseline = live, False
            else:
                seen = self.layout.new_sessions(self.seen | load_seen())  # `hide` records its session in the file
            stored = load_seen()
            self.seen = (stored | seen) & live
            if self.seen != stored:
                save_seen(self.seen)

    def event(self, event):
        con = event.get("container") or {}
        cid, change = con.get("id"), event.get("change")
        if cid is None:
            return
        if change == "new":
            # only a window mapped after we subscribed brings this event, so one that start() already saw (mapped in
            # the gap of a reload) is new to us: look at it, instead of leaving it where it landed
            self.done.discard(cid)
        if change in ("close", "move"):
            self.due.pop(cid, None)
            self.first.pop(cid, None)
            self.fresh.discard(cid)
            self.quiet.pop(cid, None)
            self.probed.pop(cid, None)
            if change == "move":
                if cid not in self.done:
                    w = self.layout.model().windows.get(cid)
                    if w and not self.watch_shell(w):
                        self.done.add(cid)
                return
            self.done.discard(cid)
            self.layout.title_hints.pop(cid, None)
            if not paused():
                self.layout.regroup()
        elif change in ("new", "title") and cid not in self.done:
            app = con.get("app_id") or (con.get("window_properties") or {}).get("class") or ""
            title = con.get("name") or ""
            if change == "new":
                self.fresh.add(cid)
                if title.startswith(SHELL_TITLE):
                    self.layout.title_hints[cid] = title[len(SHELL_TITLE):]
            if change == "new" or app in TERMINAL_APPS | BROWSER_APPS:
                # trailing edge (a shell's title as `claude` starts comes before the process does), but at most
                # MAX_WAIT after the first event, since a busy agent's title never stops changing
                now = time.monotonic()
                first = self.first.setdefault(cid, now)
                due = min(now + self.SETTLE, first + self.MAX_WAIT)
                looks, last = self.quiet.get(cid, (0, 0.0))
                if looks and now - last >= self.QUIET:
                    del self.quiet[cid]
                elif looks >= self.CHATTY and not self.agent_started(cid, con.get("pid"), now):
                    due = max(due, last + self.MUTE)
                elif looks >= self.CHATTY:
                    del self.quiet[cid]  # an agent started in a muted window: look at it now
                if title.startswith(VIEWER) and not title.startswith(SHELL_TITLE) and (change == "new" or cid in self.due):
                    # ours, titled at birth: place it before it has sat on the wrong workspace; a title event
                    # that follows in the same batch keeps that
                    due = min(due, self.due.get(cid, now), now)
                self.due[cid] = due

    def agent_started(self, cid, pid, now):
        """Whether an agent runs in a muted window, checked at most every PROBE seconds."""
        if not pid or now - self.probed.get(cid, -self.PROBE) < self.PROBE:
            return False
        self.probed[cid] = now
        return self.layout.has_agent(pid)

    def settle(self, now):
        ready = [c for c, t in self.due.items() if t <= now]
        if ready and not paused():
            self.layout.refresh_sessions()  # a viewer that `agent-layout tidy` just opened
        m = None  # one tree and one /proc scan for the pass; what a placement needs next it reads afresh
        for cid in ready:
            del self.due[cid]
            self.first.pop(cid, None)
            fresh = cid in self.fresh
            self.fresh.discard(cid)
            if paused():
                continue
            if m is None:
                m = self.layout.model()
            w = m.windows.get(cid)
            if not w or w["floating"]:
                continue
            if w["kind"] == "agent":
                self.done.add(cid)
                self.layout.place_agent(cid, reuse_procs=True)
            elif w["kind"] == "shell" and fresh:
                self.layout.place_aux(cid, reuse_procs=True)  # once: a shell Daniel moves later stays where he put it
            elif w["kind"] == "browser" and self.layout.place_aux(cid, reuse_procs=True):
                self.done.add(cid)
            elif w["kind"] == "other" and w.get("session") is None and w["app"] in TERMINAL_APPS:
                self.done.add(cid)  # an agent with no project (in ~): never look again
            if cid in self.done:
                self.quiet.pop(cid, None)
                self.probed.pop(cid, None)
            else:
                looks, last = self.quiet.get(cid, (0, 0.0))
                muted = looks >= self.CHATTY and now - last < self.QUIET  # stays muted while its titles go on
                self.quiet[cid] = (looks + 1 if muted or now - last < self.CHATTY_GAP else 1, now)

    def poll(self):
        reap()
        if self.layout.refresh_sessions() and not paused():
            self.sync_seen()

    def next_timeout(self, next_poll):
        return max(0.0, min([next_poll] + list(self.due.values())) - time.monotonic())


def is_shutdown(event):
    """The shutdown event of the IPC stream; a JSON line that is not an event object is no event at all."""
    return isinstance(event, dict) and "container" not in event and event.get("change") in ("exit", "restart")


def daemon(layout, replace=False):
    lock = take_lock(replace)
    if lock is None:
        print("agent-layout: a daemon is already running (use --replace)", file=sys.stderr)
        return 1
    log(f"daemon {os.getpid()} started")
    d = Daemon(layout)
    sub = layout.ipc.subscribe()  # before looking: a window that maps meanwhile still brings its event
    try:
        d.start()
    except Exception:
        log(traceback.format_exc())

    def stop(*_):
        sub.terminate()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    buf, next_poll = b"", time.monotonic() + 5
    while True:
        ready, _, _ = select.select([sub.stdout], [], [], d.next_timeout(next_poll))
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
            if not isinstance(event, dict):
                continue  # valid JSON that is no event object
            if is_shutdown(event):
                return 0  # sway/i3 starts a new daemon through exec_always
            try:
                d.event(event)
            except Exception:
                log(traceback.format_exc())
        now = time.monotonic()
        try:
            d.settle(now)
            if now >= next_poll:
                next_poll = now + 5
                d.poll()
        except Exception:
            log(traceback.format_exc())


# ---------------------------------------------------------------------------------------------- macOS: tmux sessions

def ps_procs():
    """pid -> {ppid, comm, start} from BSD ps (macOS has no /proc); the pid stands in for the start time."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "comm="], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            path = parts[2].strip()
            # macOS prints the executable's path; Claude's native build runs as .../claude/versions/<version>
            # a process that renames itself shows its title there ("sshd-session: user@ttys001")
            comm = "claude" if "/claude/versions/" in path else os.path.basename(path).split(":")[0]
            table[int(parts[0])] = {"ppid": int(parts[1]), "comm": comm, "start": int(parts[0])}
    return table


def tmux_lines(socket, *args, timeout=5):
    """tmux_read, with a server that did not answer read as one with nothing to say."""
    return tmux_read(socket, *args, timeout=timeout) or []


def tmux_read(socket, *args, timeout=5):
    """A tmux command's output lines on the default server (socket None) or the one at a socket path; [] when no
    server runs there, None when one did not answer. $TMUX is dropped, so a caller inside tmux still reads the
    default server."""
    tmux = shutil.which("tmux")
    if not tmux or (socket and not Path(socket).exists()):
        return []
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        out = subprocess.run([tmux, *(["-S", str(socket)] if socket else []), *args], capture_output=True, text=True,
                             timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        return tmux_failed(socket, str(e))
    if out.returncode and not any(x in out.stderr for x in ("no server running", "error connecting", "no sessions")):
        return tmux_failed(socket, out.stderr.strip())
    _TMUX_FAILED.pop(str(socket), None)
    return out.stdout.splitlines() if out.returncode == 0 else []


_TMUX_FAILED = {}  # server -> the failure already printed


def tmux_failed(socket, error):
    """A failing server is printed once, not at every poll, until it answers again or fails otherwise."""
    if _TMUX_FAILED.get(str(socket)) != error:
        _TMUX_FAILED[str(socket)] = error
        print(f"agent-layout: tmux {'-S ' + str(socket) if socket else ''}: {error}", file=sys.stderr)


def remote_client(pid, procs):
    """True when a tmux client runs under sshd or mosh, not in a terminal on this screen."""
    seen = set()
    while pid in procs and pid not in seen:
        if procs[pid]["comm"] in REMOTE_CLIENTS:
            return True
        seen.add(pid)
        pid = procs[pid]["ppid"]
    return False


def local_client_counts(socket, procs):
    """Session name -> number of clients on a tmux server that are on this screen (not one under sshd or mosh,
    which is not a window here)."""
    counts = collections.Counter()
    for line in tmux_lines(socket, "list-clients", "-F", "#{client_pid}\t#{client_session}"):
        pid, _, name = line.partition("\t")
        if pid.isdigit() and not remote_client(int(pid), procs):
            counts[name] += 1
    return counts


def local_client_sessions(socket, procs):
    """Names of the sessions a client on this screen is attached to."""
    return set(local_client_counts(socket, procs))


def tmux_sockets():
    """Every tmux server of this user: the default one (None), each `-L` socket in the socket folder, agent-start's."""
    folder = Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"
    try:
        named = sorted(p for p in folder.iterdir() if p.name != "default")
    except OSError:
        named = []
    return [None, *named, START_SOCKET]


def client_pids(socket, procs):
    """Session name -> {local client pid: creation time}; None when the server did not answer."""
    lines = tmux_read(socket, "list-clients", "-F", "#{client_pid}\t#{client_created}\t#{client_session}")
    if lines is None:
        return None
    found = collections.defaultdict(dict)
    for line in lines:
        pid, _, rest = line.partition("\t")
        created, _, name = rest.partition("\t")
        if pid.isdigit() and not remote_client(int(pid), procs):
            found[name][int(pid)] = int(created) if created.isdigit() else float("inf")
    return found


def session_key(socket, sid, created):
    """A session's identity: tmux's id and creation time, so a rename is the same session."""
    return f"{socket or 'default'}:{sid}@{created}"


def shown_by(clients, procs):
    """shown: a client of a session is a process here. unsure: it has only clients ps does not list, which may be
    remote ones, so the next poll decides."""
    shown = any(pid in procs for pid in clients)
    return {"shown": shown, "unsure": bool(clients) and not shown}


def session_now(s):
    """A scanned session as it is now, just before its window opens (a poll can be long); None when it has ended or
    tmux does not say."""
    rows = tmux_read(s["socket"], "list-sessions", "-F", "#{session_id}\t#{session_created}\t#{session_name}")
    procs = ps_procs()
    clients = client_pids(s["socket"], procs)
    if rows is None or clients is None or not procs:
        return None
    for row in (r.split("\t", 2) for r in rows):
        if len(row) == 3 and session_key(s["socket"], row[0], row[1]) == s["key"]:
            return dict(s, name=row[2], **shown_by(clients.get(row[2], []), procs))
    return None


def scan_tmux(projects):
    """(sessions that run an agent, keys of all live sessions, sockets that did not answer), over every tmux server.
    A session is a dict of name, socket, key, created, agent pid, project, whether a terminal on this screen shows
    it (a local client), and unsure: a client ps did not list yet. None when ps failed or there is no tmux, so
    nothing is known."""
    procs = ps_procs()
    if not procs or not shutil.which("tmux"):
        return None
    found, live, unknown = [], set(), set()
    for socket in tmux_sockets():
        # the pane's path is its foreground process's folder: the agent's, while the agent runs in front
        panes = tmux_read(socket, "list-panes", "-a", "-F",
                          "#{pane_pid}\t#{session_id}\t#{session_created}\t#{pane_current_path}\t#{session_name}")
        # after the panes, so that a client that attached meanwhile is seen
        clients = client_pids(socket, procs) if panes else {}
        if panes is None or clients is None:
            unknown.add(str(socket or "default"))
            continue
        names = set()
        for line in panes:
            parts = line.split("\t", 4)
            if len(parts) != 5 or not parts[0].isdigit():
                continue
            name = parts[4]
            key = session_key(socket, parts[1], parts[2])
            live.add(key)
            agent = None if name in names else topmost_agent(int(parts[0]), procs)
            if agent:
                names.add(name)
                found.append({"name": name, "socket": socket, "key": key, "created": int(parts[2] or 0),
                              "pid": agent, "project": projects.root_of(parts[3])[0],
                              **shown_by(clients.get(name, []), procs)})
    return found, live, unknown


def agent_sessions(projects):
    """The tmux sessions that run an agent (scan_tmux), on every server that answers."""
    scan = scan_tmux(projects)
    return scan[0] if scan else []


def printable(text):
    return "".join(c if c.isprintable() else "?" for c in text)


def server_note(socket):
    if socket is None:
        return ""
    return "(agent-start)" if socket == START_SOCKET else f"(tmux -L {printable(socket.name)})"


def mac_status(config):
    busy = claude_status()
    sessions = sorted(agent_sessions(Projects(config, home=HOME)), key=lambda s: (s["project"] or "~", s["name"]))
    width = max((len(s["project"] or "-") for s in sessions), default=0)
    print("daemon: " + ("paused" if paused() else "running" if daemon_running() else "not running"))
    for s in sessions:
        print("  ".join(x for x in (f"{s['project'] or '-':<{width}}", f"{busy.get(s['pid'], ''):<5}", printable(s["name"]),
                                    server_note(s["socket"]), "(open)" if s["shown"] else "",
                                    "(excluded)" if excluded(s, config) else "") if x))
    return 0


def excluded(s, config):
    """exclude_sessions names a session, or the `-L` server it runs on."""
    names = config["exclude_sessions"]
    return s["name"] in names or bool(s["socket"] and s["socket"].name in names)


def attach_argv(s):
    """What a window on a session runs; None when the name or socket has characters not to be passed to a terminal."""
    socket = s["socket"]
    if not SAFE_SESSION.match(s["name"]) or (socket and socket != START_SOCKET and not SAFE_SESSION.match(socket.name)):
        return None
    if socket == START_SOCKET:
        return [str(HOME / ".local/bin/agent-start"), "attach", s["name"]]
    return [shutil.which("tmux") or "tmux", *(["-S", str(socket)] if socket else []), "attach-session",
            "-t", "=" + s["name"]]


def open_window(terminal, title, argv, background=False):
    """A window of the macOS terminal running argv; True when it was asked to open, False when that failed, None when
    the command did not return in time (the window may still appear: do not ask again). Terminal.app gets one shell
    command line, quoted word by word and passed to AppleScript as an argument, never spliced into the script; the
    others get argv as arguments through open(1) (-g in the background). macOS Ghostty makes its first window only
    when it becomes active, which -g prevents, so a background one is also given the home folder to open: that makes
    the window at once (and takes the focus, which the daemon hands back)."""
    if terminal == "terminal":
        # the window's zsh expands a bare leading "=" to a command's path; a SAFE_SESSION target holds no quote
        line = "exec " + " ".join(f"'{a}'" if a.startswith("=") else shlex.quote(a) for a in argv)
        # a zsh preexec hook titles the window with the command line, over the custom title: set it again after that
        line = f"printf '\\033]0;%s\\007' {shlex.quote(title)}; {line}"
        script = ["on run argv", 'tell application "Terminal"', "set t to do script (item 1 of argv)",
                  "set custom title of t to (item 2 of argv)",
                  "set title displays custom title of t to true", "activate", "end tell", "end run"]
        cmd = ["osascript", *(x for s in script for x in ("-e", s)), line, title]
    elif terminal == "ghostty":
        # -n starts an instance per window, and macOS Ghostty stays running after its last window closes by default
        app = ["-gna", "Ghostty", str(HOME)] if background else ["-na", "Ghostty"]
        cmd = ["open", *app, "--args", "--title=" + title,
               "--quit-after-last-window-closed=true",
               "--window-save-state=never", "-e", *argv]
    else:
        cmd = ["open", "-gna" if background else "-na", "Alacritty", "--args", "--title", title, "-e", *argv]
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30).returncode == 0
    except subprocess.TimeoutExpired:
        return None
    except (OSError, subprocess.SubprocessError):
        return False


def aerospace_cli():
    """The packages role installs the CLI in ~/.local/bin."""
    local = HOME / ".local/bin/aerospace"
    return shutil.which("aerospace") or (str(local) if os.access(local, os.X_OK) else None)


def aerospace_json(aero, *args):
    """The list of an `aerospace list-* --json` reply, or None when AeroSpace does not answer."""
    try:
        out = subprocess.run([aero, *args, "--json"], capture_output=True, text=True, timeout=5)
        found = json.loads(out.stdout)
        return [x for x in found if isinstance(x, dict)] if isinstance(found, list) else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def aerospace_run(aero, *args):
    try:
        out = subprocess.run([aero, *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        log(f"aerospace {' '.join(args)}: {e}")
        return False
    if out.returncode:
        log(f"aerospace {' '.join(args)}: {out.stderr.strip()}")
    return out.returncode == 0


def aerospace_windows(aero, app):
    """AeroSpace's window ids of one application, or None when AeroSpace does not answer."""
    found = aerospace_json(aero, "list-windows", "--all")
    return None if found is None else [w["window-id"] for w in found if w.get("app-name") == app]


def pending_open(before, title):
    now = time.time()
    return {"before": before, "title": title, "since": int(now), "until": now + 60, "polls": 0}


def show(config, project):
    """A terminal window attached to each agent session of a project, moved to its AeroSpace workspace (pinned, or
    the one the daemon keeps for it)."""
    sessions = [s for s in agent_sessions(Projects(config, home=HOME))
                if (s["project"] or SESSION_PROJECT) == project]
    if not sessions:
        print(f"agent-layout: no tmux session runs an agent of {project}", file=sys.stderr)
        return 1
    app = MAC_TERMINALS[config["terminal"]]
    terminal_app = config["terminal"] == "terminal"  # one process, no daemon
    daemon = MacDaemon(config)
    aero = aerospace_cli()
    rc = 0
    for s in sessions:
        name = printable(s["name"])
        with mac_state_lock():
            state = load_mac_state(expire=paused() or not config["open_started"] or not daemon_running())
            s = session_now(s)
            if not s or s["unsure"]:
                print(f"{name}: could not confirm the session", file=sys.stderr)
                rc = 1
                continue
            name = printable(s["name"])
            if excluded(s, config):
                print(f"{name}: not opened, it is in exclude_sessions")
                continue
            if s["shown"] or s["key"] in state["pending"]:
                print(f"{name}: already open in a terminal")
                continue
            argv = attach_argv(s)
            if not argv:
                print(f"{name}: not opened, the name has characters agent-layout does not pass to a terminal")
                rc = 1
                continue
            before = aerospace_windows(aero, app) if aero else None
            opening = pending_open(before, VIEWER + s["name"])
            if open_window(config["terminal"], VIEWER + s["name"], argv) is False:
                print(f"{name}: {app} did not open a window", file=sys.stderr)
                rc = 1
                continue
            if not terminal_app:
                state["pending"][s["key"]] = opening
                state["seen"].append(s["key"])
                daemon.save(state)
        where = " (not moved: AeroSpace not found)"
        if aero and before is None:
            where = " (not moved: AeroSpace did not answer)"
        for _ in range(25 if before is not None else 0):  # the window appears a moment after open returns
            time.sleep(0.2)
            with mac_state_lock():
                state = load_mac_state(expire=paused() or not config["open_started"] or not daemon_running())
                windows = daemon.windows(aero)
                if windows is None:
                    where = " (not moved: AeroSpace did not answer)"
                    continue
                if terminal_app:
                    new = [w["window-id"] for w in windows if w["window-id"] not in before
                           and w.get("window-title") == VIEWER + s["name"]]
                    wid = new[0] if len(new) == 1 else None
                else:  # the title can appear before tmux attaches: keep it pending until then
                    wid = daemon.client_windows([s], windows, ps_procs(), state["pending"]).get(s["key"])
                if wid is None or wid in before:
                    where = " (not moved: AeroSpace did not show its window)"
                    continue
                if not terminal_app and s["key"] not in state["pending"]:
                    # A poll may have placed it, or the deadline passed while we waited for the lock.
                    where = "" if wid in placed_windows(state, windows) else " (not moved: no placement recorded)"
                    break
                placed = daemon.place(aero, s, wid, sessions, {s["key"]: wid}, windows, state)
                if placed:
                    state["pending"].pop(s["key"], None)
                daemon.save(state)
            where = f", on workspace {daemon.last}" if placed else f" (AeroSpace did not move it to workspace {daemon.last})"
            break
        print(f"{name}: opened in {app}{where}")
    return rc


# ---------------------------------------------------------------------------------------------- macOS: the daemon

MAC_STATE = "macos.json"
HOP = "agent-layout"  # a passing AeroSpace workspace: a move there and back puts a window at the end of a row
MAX_COLUMNS = 3  # more windows side by side are too busy to read, however wide the monitor


@contextlib.contextmanager
def mac_state_lock():
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(STATE_DIR / "macos.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_mac_state(expire=True):
    """seen: keys of the sessions that have had their window. pending: key -> prior window ids, deadline and polls until
    placed. projects: project -> its workspaces. apps: id of a window the daemon placed -> its application's pid.
    hop: window id -> the workspace it leaves HOP for. focus: key of a pending window -> the window that had the focus
    before it. opened: key -> [windows opened without one staying, when the last was]. caps: columns per listed
    workspace at the last check."""
    state = {"seen": [], "pending": {}, "projects": {}, "apps": {}, "hop": {}, "focus": {}, "opened": {},
             "caps": {}}
    path = STATE_DIR / MAC_STATE
    try:
        data = json.loads(path.read_text())
        if isinstance(data.get("caps"), list):  # older counts included guesses for unlisted workspaces
            del data["caps"]
        if not all(isinstance(data.get(k, v), type(v)) for k, v in state.items()):
            raise ValueError("wrong types")
        state.update((k, data[k]) for k in state if k in data)
        # Older poll counts alone cannot tell a new window from a manual attach in an existing one.
        now = time.time()
        # Without a prior list, show can block duplicates but no poll can safely claim the window.
        dropped = [k for k, v in state["pending"].items()
                   if not isinstance(v, dict) or ((expire or v["before"] is None) and v["until"] <= now)]
        state["projects"] = {SESSION_PROJECT if p == "agent-start" else p: n if isinstance(n, list) else [n]
                             for p, n in state["projects"].items()}  # "agent-start": the earlier SESSION_PROJECT
    except OSError:
        pass
    except (ValueError, TypeError, AttributeError):
        log(f"{path} does not parse; moved to {path.name}.corrupt")
        with contextlib.suppress(OSError):
            path.replace(path.with_name(MAC_STATE + ".corrupt"))
    else:
        for key in dropped:
            log(f"{printable(key)}: gave up waiting for its window")
            del state["pending"][key]
            state["focus"].pop(key, None)
        if dropped:
            write_state(MAC_STATE, state)
    return state


def display_widths():
    """Logical width of each display, ordered as AeroSpace numbers its monitors (left to right, then top down).
    CoreGraphics through ctypes: AeroSpace does not report sizes, and this needs no permission."""
    try:
        import ctypes

        class Rect(ctypes.Structure):
            _fields_ = [(n, ctypes.c_double) for n in ("x", "y", "w", "h")]
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGDisplayBounds.argtypes, cg.CGDisplayBounds.restype = [ctypes.c_uint32], Rect
        ids, count = (ctypes.c_uint32 * 16)(), ctypes.c_uint32()
        cg.CGGetActiveDisplayList(16, ids, ctypes.byref(count))
        rects = [cg.CGDisplayBounds(ids[i]) for i in range(count.value)]
        return [int(r.w) for r in sorted(rects, key=lambda r: (r.x, r.y))]
    except (ImportError, OSError, AttributeError):
        return []


def screen_locked():
    """True while the login session is locked: AeroSpace then sees no new window. CoreGraphics through ctypes, which
    needs no permission; False when it cannot tell."""
    try:
        import ctypes
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        session = cg.CGSessionCopyCurrentDictionary()
        if not session:
            return False
        key = cf.CFStringCreateWithCString(None, b"CGSSessionScreenIsLocked", 0x08000100)  # UTF-8
        value = cf.CFDictionaryGetValue(session, key)
        locked = bool(value) and value != ctypes.c_void_p.in_dll(cf, "kCFBooleanFalse").value
        cf.CFRelease(key)
        cf.CFRelease(session)
        return locked
    except (ImportError, OSError, AttributeError, ValueError):
        return False


def placed_windows(state, windows):
    """Ids of the windows that are still the ones in the daemon's columns: ids start over at a reboot, so the
    application's pid must match too."""
    return {w["window-id"] for w in windows if str(w["window-id"]) in state["apps"]
            and state["apps"][str(w["window-id"])] == w.get("app-pid")}


def window_of(pids, procs, windows, title=None, before=()):
    """The window id whose application runs one of these processes, at any depth (Ghostty starts a command under
    login(1), so the tmux client's parent is not the application itself)."""
    candidates = []
    for pid in pids:
        seen = set()
        while pid in procs and pid not in seen:
            seen.add(pid)
            mine = [w for w in windows if w.get("app-pid") == pid]
            if mine:
                # A process identifies no particular tab or window in a multi-window terminal.
                if len(mine) != 1:
                    return None
                candidates.append(mine[0])
                break
            pid = procs[pid]["ppid"]
    if len(candidates) != 1:
        return None
    window = candidates[0]
    if title is not None and (before is None or window["window-id"] in before or window.get("window-title") != title):
        return None
    return window["window-id"]


class MacDaemon:
    """Each poll: one window for each agent session that no terminal shows, moved to its project's workspace. A window
    is placed once; after that it is Daniel's, except that it is moved off a reserved workspace, and a closed one is
    opened again (reopen_closed off: closing is final until the session ends)."""

    WAIT = 25      # looks, 0.2 s apart, for a window just opened; later polls look again
    GIVE_UP = 12   # polls, unlocked and with AeroSpace answering, before a window that never showed up is left
    MAX_TRIES = 3  # failed `open` calls before a session is left alone
    # reopening: at most MAX_OPENS windows in a row, BACKOFF s after the first and doubling; a session a terminal
    # still shows STABLE s after its last window starts over
    MAX_OPENS, BACKOFF, STABLE = 5, 30, 60
    NO_AEROSPACE = "AeroSpace does not answer: no windows opened until it does"
    NO_TMUX = "no windows opened: tmux or ps cannot be run"

    def __init__(self, config):
        self.config = config
        self.projects = Projects(config, home=HOME)
        self.attempts = {}
        self.reserved_failures = {}
        self.tries = {}
        self.said = set()

    def say_once(self, message):
        if message not in self.said:
            self.said.add(message)
            log(message)

    def save(self, state):
        state["seen"] = sorted(set(state["seen"]))
        write_state(MAC_STATE, state)

    def poll(self):
        with mac_state_lock():
            self.locked_poll()

    def locked_poll(self):
        if screen_locked():  # AeroSpace would see no new window
            return
        off = paused() or not self.config["open_started"]
        state = load_mac_state(expire=off)
        if off and state["focus"]:  # after a pause the focus is wherever Daniel put it
            state["focus"] = {}
            self.save(state)
        if off and not state["hop"]:
            return
        if self.config["terminal"] == "terminal":  # one process for all windows: none can be told apart or placed
            self.say_once("no windows opened: the daemon needs terminal ghostty or alacritty")
            return
        aero = aerospace_cli()
        windows = self.windows(aero) if aero else None
        if windows is None:  # opening now would leave windows wherever macOS puts them
            self.say_once(self.NO_AEROSPACE)
            return
        self.said.discard(self.NO_AEROSPACE)
        if state["hop"] and windows:
            self.unhop(aero, windows, state)
            windows = self.windows(aero) or windows
        if self.unstrand(aero, windows):
            windows = self.windows(aero) or windows
        if off:
            return
        scan = scan_tmux(self.projects)
        if scan is None:  # what there was stays: forgetting it would reopen windows Daniel closed
            self.say_once(self.NO_TMUX)
            return
        self.said.discard(self.NO_TMUX)
        sessions, live, unknown = scan
        # what a server that did not answer had stays
        keep = live | {k for k in state["seen"] if k.rsplit(":", 1)[0] in unknown}
        state["seen"] = [k for k in state["seen"] if k in keep]
        state["pending"] = {k: v for k, v in state["pending"].items() if k in keep}
        state["focus"] = {k: v for k, v in state["focus"].items() if k in state["pending"]}
        state["opened"] = {k: v for k, v in state["opened"].items() if k in keep}
        if not unknown:  # a project keeps its workspace while it has an agent, or a window the daemon put there
            alive = {s["project"] or SESSION_PROJECT for s in sessions}
            mine = placed_windows(state, windows)
            there = {str(w.get("workspace")) for w in windows if w["window-id"] in mine}
            state["projects"] = {p: kept for p, ns in state["projects"].items()
                                 if (kept := [n for n in ns if p in alive or label(n) in there])}
            # a window AeroSpace leaves out of one list is still ours while its application runs
            listed = {str(w["window-id"]) for w in windows}
            procs = ps_procs() if set(state["apps"]) - listed else {}
            state["apps"] = {wid: pid for wid, pid in state["apps"].items()
                             if (int(wid) in mine if wid in listed else pid in procs)}
        by_key = {s["key"]: s for s in sessions}
        # a session that left the screen, or has no agent for now, starts its STABLE wait again
        self.since = {k: t for k, t in (self.since or {}).items() if k in by_key and by_key[k]["shown"]}
        for key in list(state["pending"]):
            if key in by_key and state["pending"][key]["before"] is not None:
                self.try_place(aero, by_key[key], sessions, state, count=True)
        self.clear_reserved(aero, sessions, state)
        caps = self.capacities(aero, display_widths())
        if caps:
            retry = {}
            for ws, n in caps.items():
                old = state["caps"].get(ws, n)
                if n < old:
                    tries = self.tries.get((ws, n), 0) + 1
                    if (not self.spread(aero, sessions, state, {ws}) or unknown) and tries < self.GIVE_UP:
                        retry[ws, n] = tries
                        caps[ws] = old  # still due on the next poll
            state["caps"], self.tries = caps, retry
        # oldest first, so that the first agent of a project takes the left column
        for s in sorted(sessions, key=lambda s: (s["created"], s["name"])):
            if excluded(s, self.config) or not self.wants_window(s, state):
                continue
            if paused() or screen_locked():
                break
            self.open(aero, s, sessions, state)
        self.save(state)

    since = None  # key -> when this daemon first saw its viewer
    blind, last = False, ""  # a scan that failed; place's last workspace

    def wants_window(self, s, state):
        """Whether open() should look at a session: one that has not had a window, or, with reopen_closed, one that no
        terminal shows, whose window is not still awaited and whose backoff has passed."""
        key, seen = s["key"], s["key"] in state["seen"]
        if not self.config["reopen_closed"]:
            return not seen
        count, at = state["opened"].get(key, (0, 0))
        self.since = {} if self.since is None else self.since
        if s["shown"]:  # a viewer that stayed STABLE clears the count; a passing client does not
            if time.time() - self.since.setdefault(key, time.time()) >= self.STABLE:
                state["opened"].pop(key, None)
            return not seen
        self.since.pop(key, None)
        if key in state["pending"] or (seen and not attach_argv(s)) or count >= self.MAX_OPENS:
            return False
        return not count or time.time() - at >= self.BACKOFF * 2 ** (count - 1)

    def clear_reserved(self, aero, sessions, state):
        """A viewer of ours (one the daemon placed, or titled as one) on a reserved workspace moves to its project's;
        any other window there is left alone."""
        reserved = {label(n) for n in self.config["reserved_workspaces"]}
        windows = self.windows(aero) if reserved else None
        if windows is None:
            return
        ours = placed_windows(state, windows)
        app = MAC_TERMINALS[self.config["terminal"]]
        there = [w for w in windows if str(w.get("workspace")) in reserved and w.get("app-name") == app
                 and (w["window-id"] in ours or str(w.get("window-title")).startswith(VIEWER))]
        pids = {w["window-id"]: w.get("app-pid") for w in there}
        listed = {w["window-id"] for w in windows}
        procs = ps_procs() if there or self.reserved_failures else {}
        self.reserved_failures = {(wid, pid): n for (wid, pid), n in self.reserved_failures.items()
                                  if pids.get(wid) == pid or (wid not in listed and pid in procs)}
        if not there:
            return
        shown = self.client_windows(sessions, windows, procs)
        for s in sessions:
            wid = shown.get(s["key"])
            if wid in pids and s["key"] not in state["pending"] and not excluded(s, self.config):
                window = wid, pids[wid]
                failures = self.reserved_failures.get(window, 0)
                if failures >= self.GIVE_UP:
                    continue
                fresh = self.windows(aero)  # a window may have joined this one's process since the first list
                if fresh is None:
                    continue
                now_shown = self.client_windows(sessions, fresh, ps_procs())
                still = any(w["window-id"] == wid and w.get("app-pid") == pids[wid]
                            and str(w.get("workspace")) in reserved for w in fresh)  # the user may have moved it
                if not still or now_shown.get(s["key"]) != wid:
                    continue
                if self.place(aero, s, wid, sessions, now_shown, fresh, state):
                    self.reserved_failures.pop(window, None)
                else:
                    self.reserved_failures[window] = failures + 1
                    if failures + 1 == self.GIVE_UP:
                        log(f"{printable(s['name'])}: could not move window {wid} off a reserved workspace, left where it is")

    def open(self, aero, s, sessions, state):
        if not s["shown"] and not s["unsure"]:
            s = session_now(s)
        if s is None or s["unsure"] or excluded(s, self.config):  # the next poll looks again
            return
        argv = attach_argv(s)
        if not s["shown"] and argv:
            before = aerospace_windows(aero, MAC_TERMINALS[self.config["terminal"]])
            if before is None:
                return
            now = self.focused(aero) or {}
            had = now.get("window-id")
            # another viewer still opening has the focus only in passing: keep what it took it from
            title = str(now.get("window-title"))
            had = next((state["focus"][x["key"]] for x in sessions
                        if x["key"] in state["focus"] and title == VIEWER + x["name"]), had)
            if had:
                state["focus"][s["key"]] = had
            if self.config["reopen_closed"]:
                count = state["opened"].get(s["key"], (0, 0))[0] + 1
                state["opened"][s["key"]] = [count, time.time()]
                if count == self.MAX_OPENS:
                    log(f"{printable(s['name'])}: window {count} in a row, the last until a terminal shows it for a while")
            opening = pending_open(before, VIEWER + s["name"])
            if open_window(self.config["terminal"], VIEWER + s["name"], argv, background=True) is False:
                tries = self.attempts[s["key"]] = self.attempts.get(s["key"], 0) + 1
                if tries == 1:
                    log(f"cannot open a window for {printable(s['name'])}")
                if tries < self.MAX_TRIES:
                    return
            else:
                state["pending"][s["key"]] = opening
        elif not s["shown"]:
            log(f"{printable(s['name'])}: no window, its name has characters not passed to a terminal")
        state["seen"].append(s["key"])
        self.save(state)  # at once: a daemon that is restarted must not open it again
        for _ in range(self.WAIT if s["key"] in state["pending"] else 0):
            time.sleep(0.2)
            self.try_place(aero, s, sessions, state)
            if s["key"] not in state["pending"]:
                break
    def focused(self, aero):
        found = aerospace_json(aero, "list-windows", "--focused", "--format", "%{window-id}%{window-title}")
        return found[0] if found else None

    def give_back(self, aero, key, wid, state):
        """macOS gave the new window the focus: hand it back, unless the focus has moved since."""
        now = self.focused(aero) or self.focused(aero)  # placing may end the looks: ask twice
        if not now:
            return
        had = state["focus"].pop(key, None)
        if had and now["window-id"] == wid:
            aerospace_run(aero, "focus", "--window-id", str(had))

    def windows(self, aero):
        return aerospace_json(aero, "list-windows", "--all", "--format",
                              "%{window-id}%{app-pid}%{app-name}%{workspace}%{window-title}")

    def client_windows(self, sessions, windows, procs, pending=None, clients=None):
        """Session key -> the window of the layout's terminal that shows it, or None for a late attach."""
        app = MAC_TERMINALS[self.config["terminal"]]
        mine = [w for w in windows if w.get("app-name") == app]
        if clients is None:
            clients = {}
        found = {}
        for s in sessions:
            if s["socket"] not in clients:
                clients[s["socket"]] = client_pids(s["socket"], procs)
                if clients[s["socket"]] is None:
                    self.blind, clients[s["socket"]] = True, {}
            attached = clients[s["socket"]].get(s["name"], {})
            opening = (pending or {}).get(s["key"])
            if opening and attached:
                attached = {pid: created for pid, created in attached.items() if created >= opening.get("since", 0)}
                if not attached:  # an old client cannot identify the viewer
                    continue
                attached = [pid for pid, created in attached.items() if created <= opening["until"]]
                if not attached:  # give up only when every client attached late
                    found[s["key"]] = None
                    continue
            if opening:
                wid = window_of(attached, procs, mine, opening.get("title", VIEWER + s["name"]), opening["before"])
            else:
                wid = window_of(attached, procs, mine)
            if wid is not None:
                found[s["key"]] = wid
        return found

    def try_place(self, aero, s, sessions, state, count=False):
        """Place a pending session's window if it is there; give up on one that does not show up in GIVE_UP counted
        polls."""
        windows = None if screen_locked() else self.windows(aero)
        if windows is None or (not windows and s["shown"]):  # no list, or a viewer exists that AeroSpace sees not yet
            return
        procs, clients = ps_procs(), {}
        shown = self.client_windows([s], windows, procs, state["pending"], clients)
        wid = shown.get(s["key"])
        pending = state["pending"][s["key"]]
        if wid is not None:  # before the moves, so that typing stays out of the agent's session
            shown.update(self.client_windows([other for other in sessions if other["key"] != s["key"]],
                                             windows, procs, state["pending"], clients))
            self.give_back(aero, s["key"], wid, state)
        if s["key"] in shown and shown[s["key"]] is None:
            log(f"{printable(s['name'])}: tmux client attached after the deadline, left where it is")
        elif wid is None or not self.place(aero, s, wid, sessions, shown, windows, state):
            pending["polls"] += count
            if pending["polls"] < self.GIVE_UP:
                return
            log(f"{printable(s['name'])}: its window did not show up or could not be moved, left where it is")
        del state["pending"][s["key"]]
        state["focus"].pop(s["key"], None)
        self.save(state)

    def columns(self, aero, number):
        """How many windows a workspace takes side by side on its monitor."""
        return max(1, min(MAX_COLUMNS, self.width(aero, label(number)) // self.config["min_column_width"]))

    def capacities(self, aero, widths):
        """Columns of the workspaces AeroSpace lists on known monitors."""
        spaces = aerospace_json(aero, "list-workspaces", "--all", "--format", "%{workspace}%{monitor-id}")
        found = {}
        for w in spaces or []:
            ws, at = str(w.get("workspace")), w.get("monitor-id")
            if number(ws) is not None and isinstance(at, int) and 1 <= at <= len(widths):
                found[ws] = max(1, min(MAX_COLUMNS, widths[at - 1] // self.config["min_column_width"]))
        return found

    def choose(self, aero, project, wid, windows, owned):
        """The workspace for one more window of a project: one of its own with room, else an empty one, else the one
        with the fewest windows. Windows are never stacked."""
        reserved, last = set(self.config["reserved_workspaces"]), last_workspace()
        here = collections.Counter(str(w.get("workspace")) for w in windows if w["window-id"] != wid)
        pins = {p["workspace"]: p["name"] for p in self.config["projects"] if p.get("workspace")}
        mine = [n for n, p in pins.items() if p == project]
        mine += sorted(n for n in owned.get(project, []) if n not in mine)  # the pinned first
        mine = [n for n in mine if n not in reserved]
        for n in mine:
            if here[label(n)] < self.columns(aero, n):
                return n
        taken = {n for ns in owned.values() for n in ns} | set(pins) | reserved
        after = max(mine, default=0)  # next to the project's others
        order = [*range(after + 1, last + 1), *range(1, after + 1)]
        chosen = next((n for n in order if n not in taken and not here[label(n)]), None)
        if chosen is None:
            chosen = min((n for n in range(1, last + 1) if n not in reserved),
                         key=lambda n: (here[label(n)] >= self.columns(aero, n), here[label(n)], n not in mine, n))
            log(f"no free workspace for {project}: it shares workspace {label(chosen)}")
        return chosen

    def place(self, aero, s, wid, sessions, shown, windows, state, only_room=False):
        """Move one window to a workspace of its project that has room; False to try again later. only_room: never to
        a full one."""
        project = s["project"] or SESSION_PROJECT
        where = {w["window-id"]: str(w.get("workspace")) for w in windows}
        chosen = self.choose(aero, project, wid, windows, state["projects"])
        ws = self.last = label(chosen)
        if only_room and sum(str(w.get("workspace")) == ws and w["window-id"] != wid for w in windows) >= self.columns(aero, chosen):
            return False
        # an AeroSpace window that is already there sits next to whatever had focus: move it to the end of the row
        if where.get(wid) == ws:
            state["hop"][str(wid)] = ws
            self.save(state)  # first: a daemon stopped between the two moves still brings it back
            if not self.move(aero, wid, HOP):
                return False
        if not self.move(aero, wid, ws) and not (str(wid) in state["hop"] and self.move(aero, wid, ws)):
            return False
        state["hop"].pop(str(wid), None)
        owned = [n for n in state["projects"].get(project, []) if n not in self.config["reserved_workspaces"]]
        state["projects"][project] = owned if chosen in owned else [*owned, chosen]
        state["apps"][str(wid)] = next((w.get("app-pid") for w in windows if w["window-id"] == wid), None)
        aerospace_run(aero, "balance-sizes", "--workspace", ws)
        return True

    def spread(self, aero, sessions, state, check=None):
        """Move the daemon's newest windows off workspaces that hold more than fit, as after unplugging a monitor.
        False when that could not be seen to the end."""
        windows = self.windows(aero)
        if not windows:
            return not state["apps"]
        procs, self.blind = ps_procs(), False
        shown = self.client_windows(sessions, windows, procs)
        mine = placed_windows(state, windows)
        done = bool(procs) and not self.blind and set(state["apps"]) <= {str(w["window-id"]) for w in windows}
        stuck = set()
        for s in sorted(sessions, key=lambda s: (s["created"], s["name"]), reverse=True):
            wid = shown.get(s["key"])
            if wid not in mine:
                continue
            ws = next((str(w.get("workspace")) for w in windows if w["window-id"] == wid), "")
            if number(ws) is None or ws in stuck or (check is not None and ws not in check):
                continue
            if sum(str(w.get("workspace")) == ws for w in windows) > self.columns(aero, number(ws)):
                if not self.place(aero, s, wid, sessions, shown, windows, state, only_room=True):
                    done = False
                    stuck.add(ws)  # an older window does not go in its place
                    continue
                windows = self.windows(aero)
                if windows is None:  # the next move cannot be judged
                    return False
                # a window may have joined a viewer's process: identify them again on this list
                shown = self.client_windows(sessions, windows, ps_procs())
                mine = placed_windows(state, windows)
        return done

    def move(self, aero, wid, ws):
        return aerospace_run(aero, "move-node-to-workspace", "--window-id", str(wid), str(ws))

    def unstrand(self, aero, windows):
        """Windows on workspaces 11-20 of the earlier bindings, which no key reaches, move to the letters."""
        earlier = {str(n): label(n) for n in range(11, 21)}
        return [self.move(aero, w["window-id"], earlier[ws]) for w in windows
                if (ws := str(w.get("workspace"))) in earlier]

    def unhop(self, aero, windows, state):
        """A window a failed move left on HOP goes back to the workspace it was on."""
        on_hop = {str(w.get("window-id")) for w in windows if str(w.get("workspace")) == HOP}
        state["hop"] = {wid: ws for wid, ws in state["hop"].items() if wid in on_hop and not self.move(aero, wid, ws)}
        self.save(state)

    def width(self, aero, ws):
        """The logical width of the monitor that shows (or will show) a workspace; two columns when unknown."""
        spaces = aerospace_json(aero, "list-workspaces", "--all", "--format", "%{workspace}%{monitor-id}") or []
        monitor = next((w.get("monitor-id") for w in spaces if str(w.get("workspace")) == ws), 1)
        widths = display_widths()
        if isinstance(monitor, int) and 1 <= monitor <= len(widths):
            return widths[monitor - 1]
        return 2 * self.config["min_column_width"]


def mac_daemon(config, replace=False):
    lock = take_lock(replace)
    if lock is None:
        print("agent-layout: a daemon is already running (use --replace)", file=sys.stderr)
        return 1
    log(f"daemon {os.getpid()} started")
    d = MacDaemon(config)
    while True:
        try:
            d.poll()
        except Exception:
            log(traceback.format_exc())
        time.sleep(5)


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
        state = busy.get(w.get("agent_pid"), "")
        title = re.sub(r"^\W+\s*", "", w["title"])[:50]
        rows.append((w["workspace"], w["project"], title, state, w.get("session", "")))
    for row in sorted(rows, key=lambda r: (m.ws_number(r[0]) or 99, r[1], r[2])):
        print("  ".join(x for x in (f"{row[0]:<16}", f"{row[1]:<16}", f"{row[3]:<5}", row[2],
                                    f"(agent-start {row[4]})" if row[4] else "") if x))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-layout", description="One workspace per project, agents in front "
                                     "(docs/agent-layout.md in laptop-setup).")
    sub = parser.add_subparsers(dest="cmd", required=True)
    if MACOS:
        sub.add_parser("status", help="tmux sessions that run an agent, by project, busy or idle")
        s = sub.add_parser("show", help="a terminal window on each agent session of a project")
        s.add_argument("project")
        d = sub.add_parser("daemon", help="a window for each agent session without one (started by launchd)")
        d.add_argument("--replace", action="store_true", help="stop a running daemon first")
        for name, text in (("pause", "stop automatic changes"), ("resume", "start them again"),
                           ("toggle", "pause or resume")):
            sub.add_parser(name, help=text)
    else:
        d = sub.add_parser("daemon", help="follow window events (started by the sway/i3 config)")
        d.add_argument("--replace", action="store_true", help="stop a running daemon first")
        t = sub.add_parser("tidy", help="place every agent now, then tab the shells behind")
        t.add_argument("workspace", nargs="?", help="only this workspace's project (default: all)")
        sub.add_parser("status", help="agents by workspace and project, busy or idle")
        for name, text in (("show", "open a viewer window for an agent-start session (background -> window)"),
                           ("hide", "close a session's viewer window; the session keeps running (window -> background)")):
            sub.add_parser(name, help=text).add_argument("session")
        for name, text in (("pause", "stop automatic changes"), ("resume", "start them again"),
                           ("toggle", "pause or resume")):
            sub.add_parser(name, help=text)
    c = sub.add_parser("check-config", help="validate a config.json (the apply runs this before installing one)")
    c.add_argument("file", nargs="?", help="default: ~/.config/agent-layout/config.json")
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
        config = load_config(getattr(args, "file", None))
        if args.cmd == "check-config":
            return 0
    except (ValueError, TypeError, OSError) as e:
        print(f"agent-layout: config: {e}", file=sys.stderr)
        return 2
    if MACOS:
        if args.cmd == "daemon":
            return mac_daemon(config, args.replace)
        return show(config, args.project) if args.cmd == "show" else mac_status(config)
    try:  # only the connection: no compositor to talk to is one line, not a traceback
        ipc = IPC()
        ipc.get("get_version")
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"agent-layout: sway/i3 not reachable ({' '.join(str(e).split())[:100]}; "
              f"SWAYSOCK={os.environ.get('SWAYSOCK', '')})", file=sys.stderr)
        return 1
    layout = Layout(ipc, config)
    if args.cmd == "daemon":
        return daemon(layout, args.replace)
    if args.cmd == "status":
        status(layout)
    elif args.cmd == "show":
        return layout.show_viewer(args.session)
    elif args.cmd == "hide":
        return layout.hide_viewer(args.session)
    else:
        layout.tidy(args.workspace)
    return 0


if __name__ == "__main__":
    sys.exit(main())
