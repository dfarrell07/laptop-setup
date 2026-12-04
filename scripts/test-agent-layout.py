#!/usr/bin/env python3
"""Tests for agent-layout (roles/desktop/files/agent-layout.py, docs/agent-layout.md).

Decisions are tested on synthetic trees; the sway mechanics on a private headless sway with foot windows (skipped where
sway or foot is missing), never on the running desktop: SWAYSOCK and WAYLAND_DISPLAY point at the private one.
"""
import glob
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "roles/desktop/files/agent-layout.py"
_spec = importlib.util.spec_from_file_location("agent_layout", SCRIPT)
al = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(al)
CONFIG = dict(al.DEFAULTS)


# ---------------------------------------------------------------------------------------------- synthetic trees

class Tree:
    """Builds a sway-shaped tree: workspaces of columns; a window is (id, pid), a container [layout, children]."""

    def __init__(self, width=1600):
        self.width = width
        self.ws = []

    def workspace(self, name, *columns, wid=None):
        self.ws.append((name, columns, wid))
        return self

    def build(self, focused=None):
        ids = iter(range(1000, 2000))

        def node(x):
            if isinstance(x, tuple):
                cid, pid = x
                return {"id": cid, "type": "con", "pid": pid, "app_id": "Alacritty", "name": f"w{cid}",
                        "nodes": [], "floating_nodes": [], "focused": cid == focused}
            layout, children = x
            return {"id": next(ids), "type": "con", "layout": layout, "nodes": [node(c) for c in children],
                    "floating_nodes": []}
        out = {"id": 1, "type": "output", "name": "eDP-1", "nodes": [], "floating_nodes": []}
        for name, columns, wid in self.ws:
            out["nodes"].append({"id": wid or next(ids), "type": "workspace", "name": name, "layout": "splith",
                                 "rect": {"width": self.width}, "nodes": [node(c) for c in columns],
                                 "floating_nodes": []})
        return {"id": 0, "type": "root", "nodes": [out], "floating_nodes": []}


def model(tree, kinds, focused=None):
    """kinds: window id -> (kind, project[, order])."""
    def classify(w):
        k = kinds.get(w["id"])
        if not k:
            return {}
        return {"kind": k[0], "project": k[1], "order": k[2] if len(k) > 2 else w["id"]}
    return al.Model(tree.build(focused), classify)


class ConfigTests(unittest.TestCase):
    def load(self, data):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps(data))
            return al.load_config(p)

    def test_defaults_and_validation(self):
        self.assertEqual(self.load({})["min_column_width"], 700)
        self.assertEqual(self.load({"projects": [{"name": "evpn", "paths": ["~/src/evpn"], "workspace": 1}]})
                         ["projects"][0]["workspace"], 1)
        for bad in ({"terminal": "sh -c x"}, {"follow": "yes"}, {"min_column_width": 10},
                    {"projects": [{"name": "a b"}]}, {"projects": [{"name": "a", "workspace": 11}]},
                    {"projects": [{"name": "a", "workspace": 1}, {"name": "b", "workspace": 1}]},
                    {"projects": [{"name": "a"}, {"name": "a"}]}, {"projects": [{"name": "a", "paths": ["rel"]}]},
                    {"projects": "x"}, []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.load(bad)


class AnsibleTests(unittest.TestCase):
    """The apply-time assert, run through ansible-playbook on good and bad settings."""

    def run_assert(self, settings, terminal="alacritty"):
        import yaml
        tasks = yaml.safe_load((ROOT / "roles/desktop/tasks/main.yml").read_text())
        block = next(t for t in tasks if t.get("name", "").startswith("Agent-layout"))
        check = block["block"][0]
        defaults = yaml.safe_load((ROOT / "roles/desktop/defaults/main.yml").read_text())
        with tempfile.TemporaryDirectory() as d:
            book = Path(d) / "play.yml"
            extra = Path(d) / "extra.json"
            book.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False, "tasks": [check]}]))
            extra.write_text(json.dumps({"desktop_agent_layout": settings, "desktop_terminal": terminal,
                                         "desktop_agent_layout_defaults": defaults["desktop_agent_layout_defaults"]}))
            return subprocess.run([str(ROOT / ".venv/bin/ansible-playbook"), "-i", "localhost,", "-c", "local",
                                   "-e", f"@{extra}", str(book)], cwd=ROOT, capture_output=True, text=True,
                                  timeout=180)

    @unittest.skipUnless((ROOT / ".venv/bin/ansible-playbook").exists(), "needs the repository's .venv")
    def test_assert(self):
        good = self.run_assert({"projects": [{"name": "evpn", "paths": ["~/src/evpn"], "workspace": 1},
                                             {"name": "laptop-setup", "paths": ["/x"]}]})
        self.assertEqual(good.returncode, 0, good.stdout[-1500:])
        self.assertEqual(self.run_assert({}, terminal="gnome-terminal").returncode, 0)  # falls back to alacritty
        for bad in ({"projects": [{"name": "a b"}]}, {"projects": [{"name": "a", "workspace": 0}]},
                    {"projects": [{"name": "a", "paths": ["rel"]}]}, {"projects": "evpn"}, {"terminal": "xterm"}):
            with self.subTest(bad=bad):
                result = self.run_assert(bad)
                self.assertNotEqual(result.returncode, 0, bad)
                self.assertIn("desktop_agent_layout:", result.stdout)


class ProjectTests(unittest.TestCase):
    def test_resolution_order(self):
        with tempfile.TemporaryDirectory() as home:
            home = os.path.realpath(home)
            git = ["env", "GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_NOSYSTEM=1", "git", "-c", "user.name=t", "-c",
                   "user.email=t@example.invalid"]
            repo = Path(home, "src/org/repo")
            repo.mkdir(parents=True)
            subprocess.run(git + ["init", "-q", str(repo)], check=True)
            subprocess.run(git + ["-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
            tree = Path(home, "wt")
            subprocess.run(git + ["-C", str(repo), "worktree", "add", "-q", str(tree)], check=True)
            Path(home, "src/plain/sub").mkdir(parents=True)
            Path(home, "src/evpn/x").mkdir(parents=True)
            Path(home, "src/bad name").mkdir(parents=True)
            p = al.Projects({"projects": [{"name": "evpn", "paths": ["~/src/evpn"]}]}, home=home)
            os.environ["GIT_DIR"] = "/nonexistent"  # the caller's git variables are ignored
            try:
                self.assertEqual(p.root_of(f"{home}/src/evpn/x"), ("evpn", f"{home}/src/evpn"))
                self.assertEqual(p.root_of(str(repo)), ("repo", str(repo)))
                self.assertEqual(p.root_of(str(tree)), ("repo", str(repo)))  # a worktree joins its repository
                self.assertEqual(p.root_of(f"{home}/src/plain/sub"), ("plain", f"{home}/src/plain"))
                self.assertEqual(p.root_of(home), (None, None))
                self.assertEqual(p.root_of(f"{home}/src/bad name"), (None, None))
                self.assertEqual(p.root_of(None), (None, None))
            finally:
                del os.environ["GIT_DIR"]
            # an empty .git (Codex's sandbox leaves them briefly) is not a repository
            Path(home, "src/plain/sub/.git").mkdir()
            p.cache.clear()
            self.assertEqual(p.root_of(f"{home}/src/plain/sub"), ("plain", f"{home}/src/plain"))

    def test_topmost_agent(self):
        procs = {10: {"ppid": 1, "comm": "alacritty", "start": 1}, 11: {"ppid": 10, "comm": "zsh", "start": 2},
                 12: {"ppid": 11, "comm": "claude", "start": 3}, 13: {"ppid": 12, "comm": "codex", "start": 4},
                 20: {"ppid": 1, "comm": "zsh", "start": 5}}
        self.assertEqual(al.topmost_agent(10, procs), 12)
        self.assertIsNone(al.topmost_agent(20, procs))


class BrowserTests(unittest.TestCase):
    def test_whole_title_is_the_project(self):
        layout = al.Layout.__new__(al.Layout)
        layout.project_names, layout.sessions, layout.shell_pids = {"evpn"}, {}, {}
        for title, kind in (("evpn", "browser"), ("evpn - Google Chrome", "browser"),
                            ("evpn — Mozilla Firefox", "browser"), ("evpn - Google Search - Google Chrome", None),
                            ("evpnx - Google Chrome", None)):
            w = {"pid": None, "xid": None, "title": title, "app": "google-chrome"}
            self.assertEqual(layout.classify(w).get("kind"), kind, title)


class WorkspaceTests(unittest.TestCase):
    def test_existing_name_wins(self):
        m = model(Tree().workspace("4:evpn").workspace("1", (5, 1)), {5: ("agent", "evpn")})
        self.assertEqual(al.target_workspace(m, "evpn", CONFIG), ("4:evpn", None))

    def test_adopt_in_place_and_gather_to_the_lowest(self):
        m = model(Tree().workspace("3", (5, 1)).workspace("7", (6, 1)), {5: ("agent", "x"), 6: ("agent", "x")})
        self.assertEqual(al.target_workspace(m, "x", CONFIG), ("3:x", "3"))

    def test_another_projects_workspace_is_never_claimed(self):
        m = model(Tree().workspace("1", (5, 1), (6, 1)).workspace("2:y", (7, 1)),
                  {5: ("agent", "x"), 6: ("agent", "z"), 7: ("agent", "y")})
        self.assertEqual(al.target_workspace(m, "x", CONFIG), ("3:x", None))

    def test_pinned_and_pins_reserved(self):
        config = dict(CONFIG, projects=[{"name": "x", "workspace": 5}, {"name": "y", "workspace": 1}])
        m = model(Tree().workspace("2", (5, 1)), {5: ("agent", "x")})
        self.assertEqual(al.target_workspace(m, "x", config), ("5:x", None))
        # a project without a pin skips numbers pinned to others
        self.assertEqual(al.target_workspace(m, "z", config), ("3:z", None))

    def test_empty_bare_workspace_is_reused(self):
        m = model(Tree().workspace("1"), {})
        self.assertEqual(al.target_workspace(m, "x", CONFIG), ("1:x", "1"))

    def test_ten_taken(self):
        t = Tree()
        for n in range(1, 11):
            t.workspace(f"{n}:p{n}", (n * 10, 1))
        m = model(t, {n * 10: ("agent", f"p{n}") for n in range(1, 11)})
        self.assertEqual(al.target_workspace(m, "new", CONFIG), (None, None))


class PlacementTests(unittest.TestCase):
    def test_first_column_stack(self):
        kinds = {5: ("agent", "x", 1), 6: ("agent", "x", 2), 7: ("agent", "x", 3), 9: ("agent", "x", 9)}
        m = model(Tree(1600).workspace("1:x").workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("first",))
        m = model(Tree(1600).workspace("1:x", (5, 1)).workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("column", 5))
        # two columns fill 1600 px at 700 each: the next one stacks under the shortest, the rightmost on a tie
        m = model(Tree(1600).workspace("1:x", (5, 1), (6, 1)).workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("stack", 6, 6, None))
        m = model(Tree(1600).workspace("1:x", ["tabbed", [(5, 1), (8, 1)]], ["splitv", [(6, 1), (7, 1)]])
                  .workspace("2", (9, 1)), {**kinds, 8: ("shell", None)})
        first_col = m.columns("1:x")[0]
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("stack", 5, first_col, "down"))

    def test_in_place_sticks_unless_hidden_in_the_tab_group(self):
        kinds = {5: ("agent", "x", 1), 6: ("agent", "x", 2), 8: ("shell", None)}
        m = model(Tree().workspace("1:x", ["tabbed", [(5, 1), (8, 1)]], (6, 1)), kinds)
        self.assertEqual(al.placement(m, 5, "1:x", CONFIG), ("ok",))
        self.assertEqual(al.placement(m, 6, "1:x", CONFIG), ("ok",))
        m = model(Tree().workspace("1:x", ["tabbed", [(5, 1), (6, 1)]]), kinds)
        self.assertEqual(al.placement(m, 6, "1:x", CONFIG)[0], "column")

    def test_group_plan(self):
        kinds = {5: ("agent", "x", 1), 6: ("agent", "x", 2), 8: ("shell", None), 9: ("browser", "x"),
                 10: ("browser", "other")}
        m = model(Tree(3000).workspace("1:x", (5, 1), (6, 1), (8, 1), (9, 1), (10, 1)), kinds)
        # wide: the browser keeps its own column; the shell goes behind the first agent
        self.assertEqual(al.group_plan(m, "1:x", "x", CONFIG), (5, [8], None))
        m = model(Tree(1400).workspace("1:x", (5, 1), (6, 1), ["splitv", [(8, 1), (9, 1)]]), kinds)
        self.assertEqual(al.group_plan(m, "1:x", "x", CONFIG), (5, [8, 9], None))
        m = model(Tree(3000).workspace("1:x", ["tabbed", [(5, 1), (8, 1)]], ["splitv", [(6, 1), (9, 1)]]), kinds)
        self.assertEqual(al.group_plan(m, "1:x", "x", CONFIG), (5, [], 9))


# ---------------------------------------------------------------------------------------------- headless sway

def _headless_available():
    return shutil.which("sway") and shutil.which("foot") and shutil.which("swaymsg")


@unittest.skipUnless(_headless_available(), "needs sway, swaymsg and foot")
class HeadlessSwayTests(unittest.TestCase):
    """A private headless sway per test; foot windows; fake agents are a copy of sleep named claude."""

    def setUp(self):
        base = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.dir = Path(tempfile.mkdtemp(prefix="al-", dir=base if len(str(base)) < 40 else "/tmp"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.run_dir = self.dir / "r"
        self.run_dir.mkdir(mode=0o700)
        self.home = self.dir / "h"
        (self.home / "bin").mkdir(parents=True)
        shutil.copy(shutil.which("sleep"), self.home / "bin/claude")
        config = self.dir / "sway.conf"
        config.write_text("output HEADLESS-1 resolution 1600x900\ndefault_border normal 2\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SWAYSOCK", "I3SOCK", "WAYLAND", "DISPLAY"))}
        env.update(XDG_RUNTIME_DIR=str(self.run_dir), WLR_BACKENDS="headless", WLR_LIBINPUT_NO_DEVICES="1",
                   WLR_RENDERER="pixman", HOME=str(self.home))
        self.sway = subprocess.Popen(["sway", "-c", str(config)], env=env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(self._stop)
        for _ in range(100):
            socks = glob.glob(str(self.run_dir / "sway-ipc.*.sock"))
            displays = [p for p in glob.glob(str(self.run_dir / "wayland-*")) if not p.endswith(".lock")]
            if socks and displays:
                break
            time.sleep(0.05)
        else:
            self.skipTest("headless sway did not start")
        env.update(SWAYSOCK=socks[0], WAYLAND_DISPLAY=os.path.basename(displays[0]))
        self.env = env
        self.saved = {k: os.environ.get(k) for k in ("SWAYSOCK", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR")}
        os.environ.update(SWAYSOCK=env["SWAYSOCK"], WAYLAND_DISPLAY=env["WAYLAND_DISPLAY"],
                          XDG_RUNTIME_DIR=env["XDG_RUNTIME_DIR"])
        self.repos = {}
        for name in ("alpha", "beta"):
            repo = self.home / "src" / name
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
        self.config = dict(al.DEFAULTS, terminal="foot", open_shells=False, open_started=False)
        self.saved_paths = (al.HOME, al.STATE_DIR, al.START_SOCKET)
        al.HOME, al.STATE_DIR = self.home, self.home / ".local/state/agent-layout"
        al.START_SOCKET = self.home / "no-agent-start.sock"
        self.layout = al.Layout(al.IPC("swaymsg"), self.config)
        self.layout.projects = al.Projects(self.config, home=self.home)

    def _stop(self):
        for k, v in getattr(self, "saved", {}).items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if hasattr(self, "saved_paths"):
            al.HOME, al.STATE_DIR, al.START_SOCKET = self.saved_paths
        for p in getattr(self, "procs", []) + al._CHILDREN:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                pass
            for stream in (p.stdout, p.stderr):
                if stream:
                    stream.close()
        try:
            os.killpg(self.sway.pid, signal.SIGTERM)
            self.sway.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def msg(self, *args):
        out = subprocess.run(["swaymsg", "-r", *args], env=self.env, capture_output=True, text=True, timeout=10)
        return json.loads(out.stdout)

    def window(self, title, repo=None, wait=True):
        argv = ["foot", "-T", title]
        if repo:
            argv += ["--working-directory", str(self.home / "src" / repo), str(self.home / "bin/claude"), "3600"]
        else:
            argv += ["sleep", "3600"]
        self.procs = getattr(self, "procs", [])
        self.procs.append(subprocess.Popen(argv, env=self.env, start_new_session=True, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))
        for _ in range(100):
            if wait and self.find(title):
                return self.find(title)
            time.sleep(0.05)
        if wait:
            self.fail(f"window {title} did not appear")

    def find(self, title, tree=None):
        def walk(n):
            if n.get("name") == title and n.get("type") == "con":
                return n["id"]
            for c in n.get("nodes", []) + n.get("floating_nodes", []):
                r = walk(c)
                if r:
                    return r
        return walk(tree or self.msg("-t", "get_tree"))

    def shape(self):
        """{workspace: nested lists of window titles, containers as (layout, [...])}."""
        def node(n):
            if not n["nodes"]:
                return n.get("name")
            return (n["layout"], [node(c) for c in n["nodes"]])
        out = {}
        for o in self.msg("-t", "get_tree")["nodes"]:
            for ws in o["nodes"]:
                if ws["name"] != "__i3_scratch":
                    out[ws["name"]] = [node(c) for c in ws["nodes"]]
        return out

    def visible(self):
        return [w["name"] for w in self.msg("-t", "get_workspaces") if w["focused"]]

    def test_tidy_adopts_groups_and_is_idempotent(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.window("plain")
        self.msg("workspace number 2")
        self.window("B1", "beta")
        self.window("A2", "alpha")
        self.layout.tidy()
        self.assertEqual(self.shape(), {"1:alpha": [("tabbed", ["A1", "plain"]), "A2"], "2": [],
                                        "3:beta": ["B1"]})
        self.assertEqual(self.visible(), ["2"])  # tidying never switches the view
        before = self.shape()
        sent = []
        real = self.layout.ipc.run
        self.layout.ipc.run = lambda *c: sent.extend(c) or real(*c)
        self.layout.tidy()
        self.assertEqual(self.shape(), before)
        self.assertEqual([c for c in sent if "title_format" not in c], [])

    def test_new_agents_fill_columns_then_stack_and_focus_follows(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()
        self.msg("workspace number 4")
        for name in ("A2", "A3"):
            wid = self.window(name, "alpha")
            self.layout.place_agent(wid)
            self.msg("workspace number 4")
        self.assertEqual(self.shape()["1:alpha"], ["A1", ("splitv", ["A2", "A3"])])
        wid = self.window("A4", "alpha")
        self.layout.place_agent(wid)
        self.assertEqual(self.visible(), ["1:alpha"])  # it had focus, so focus followed it
        self.assertEqual(self.shape()["1:alpha"], [("splitv", ["A1", "A4"]), ("splitv", ["A2", "A3"])])

    def test_shell_opened_for_a_new_project_workspace_goes_behind(self):
        self.config["open_shells"] = True
        self.msg("workspace number 1")
        self.window("plain")
        self.msg("workspace number 2")
        wid = self.window("A1", "alpha")
        self.layout.place_agent(wid)
        for _ in range(100):  # the daemon would place the new shell on its window event
            shells = [w for w in self.layout.model().windows.values()
                      if w["kind"] == "shell" and w.get("project") == "alpha"]
            if shells:
                break
            time.sleep(0.05)
        self.assertTrue(shells, "no shell opened")
        self.layout.place_aux(shells[0]["id"])
        ws = self.shape()["2:alpha"]
        self.assertEqual(ws[0][0], "tabbed")
        self.assertEqual(ws[0][1][0], "A1")
        self.assertEqual(len(ws[0][1]), 2)

    def test_daemon_places_new_agents_and_pause_stops_it(self):
        conf = self.home / ".config/agent-layout"
        conf.mkdir(parents=True)
        (conf / "config.json").write_text(json.dumps(dict(self.config)))
        env = dict(self.env)
        daemon = subprocess.Popen(["python3", "-I", str(SCRIPT), "daemon"], env=env, start_new_session=True,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs = getattr(self, "procs", []) + [daemon]
        time.sleep(1)
        self.msg("workspace number 3")
        self.window("A1", "alpha")
        self.assertTrue(self._until(lambda: "1:alpha" in self.shape() or "3:alpha" in self.shape()), self.shape())
        shown = subprocess.run(["python3", "-I", str(SCRIPT), "status"], env=env, capture_output=True, text=True,
                               timeout=30).stdout
        self.assertIn("daemon: running", shown)
        self.assertRegex(shown, r"3:alpha +alpha .*A1")
        subprocess.run(["python3", "-I", str(SCRIPT), "pause"], env=env, check=True, capture_output=True)
        self.msg("workspace number 5")
        self.window("B1", "beta")
        time.sleep(1.5)
        self.assertNotIn("beta", " ".join(self.shape()))
        subprocess.run(["python3", "-I", str(SCRIPT), "resume"], env=env, check=True, capture_output=True)
        subprocess.run(["python3", "-I", str(SCRIPT), "tidy"], env=env, check=True, capture_output=True)
        self.assertTrue(self._until(lambda: any(k.endswith(":beta") for k in self.shape())), self.shape())
        # a second daemon refuses; --replace takes over
        second = subprocess.run(["python3", "-I", str(SCRIPT), "daemon"], env=env, capture_output=True, text=True,
                                timeout=10)
        self.assertEqual(second.returncode, 1, second.stderr)
        replacement = subprocess.Popen(["python3", "-I", str(SCRIPT), "daemon", "--replace"], env=env,
                                       start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(replacement)
        self.assertTrue(self._until(lambda: daemon.poll() is not None), "the old daemon kept running")

    def _until(self, check, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.1)
        return False


if __name__ == "__main__":
    unittest.main()
