#!/usr/bin/env python3
"""Tests for agent-layout (roles/desktop/files/agent-layout.py, docs/agent-layout.md).

Decisions are tested on synthetic trees; the sway mechanics on a private headless sway with foot windows (skipped where
sway or foot is missing), never on the running desktop: SWAYSOCK and WAYLAND_DISPLAY point at the private one.
"""
import contextlib
import glob
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "roles/desktop/files/agent-layout.py"
_spec = importlib.util.spec_from_file_location("agent_layout", SCRIPT)
al = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(al)
# most tests are about placement and numbering, not the reservation, and count from 1
CONFIG = dict(al.DEFAULTS, reserved_workspaces=[])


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


class ShutdownEventTests(unittest.TestCase):
    def test_only_the_shutdown_event_object_stops_the_daemon(self):
        self.assertTrue(al.is_shutdown({"change": "exit"}))
        self.assertTrue(al.is_shutdown({"change": "restart"}))
        self.assertFalse(al.is_shutdown({"change": "new", "container": {}}))
        for line in (b"5", b"null", b'"exit"', b"[1]", b"true"):  # valid JSON that is no event object
            self.assertFalse(al.is_shutdown(json.loads(line)), line)


class ConfigTests(unittest.TestCase):
    def load(self, data):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps(data))
            return al.load_config(p)

    def setUp(self):  # the sway/i3 defaults on any host; the macOS ones have their own tests
        patch = unittest.mock.patch.object(al, "MACOS", False)
        patch.start()
        self.addCleanup(patch.stop)

    def test_defaults_and_validation(self):
        self.assertEqual(self.load({})["min_column_width"], 700)
        self.assertEqual(self.load({"projects": [{"name": "evpn", "paths": ["~/src/evpn"], "workspace": 2}]})
                         ["projects"][0]["workspace"], 2)
        # workspace 1 is reserved by default: a pin to it is ignored, unless nothing is reserved
        self.assertEqual(self.load({})["reserved_workspaces"], [1])
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            self.assertNotIn("workspace", self.load({"projects": [{"name": "a", "workspace": 1}]})["projects"][0])
        self.assertEqual(self.load({"reserved_workspaces": [], "projects": [{"name": "a", "workspace": 1}]})
                         ["projects"][0]["workspace"], 1)
        for bad in ({"terminal": "sh -c x"}, {"follow": "yes"}, {"min_column_width": 10},
                    {"projects": [{"name": "a b"}]}, {"projects": [{"name": "a", "workspace": 24}]},
                    {"projects": [{"name": "a", "workspace": 1}, {"name": "b", "workspace": 1}]},
                    {"projects": [{"name": "a"}, {"name": "a"}]}, {"projects": [{"name": "a", "paths": ["rel"]}]},
                    {"projects": "x"}, []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.load(bad)
        self.assertEqual(self.load({})["outputs"], {})
        self.assertEqual(self.load({"outputs": {"3": "HDMI-A-1"}})["outputs"], {"3": "HDMI-A-1"})

    def test_sides_skip_reserved_numbers_and_letter_pins(self):
        projects = [{"name": f"w{i}", "side": "work"} for i in range(9)]
        projects += [{"name": "fixed", "workspace": 11}, {"name": "personal", "side": "personal"}]
        config = self.load({"projects": projects, "reserved_workspaces": [1, 3, 13], "outputs": {"14": "DP-2"}})
        self.assertEqual([p["workspace"] for p in config["projects"]], [2, 4, 5, 6, 7, 8, 9, 10, 12, 11, 14])
        self.assertEqual(config["outputs"], {"14": "DP-2"})

    def test_a_bad_outputs_entry_is_logged_and_skipped(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            for bad in (["DP-1"], {"x": "DP-1"}, {"24": "DP-1"}, {"3": 5}, {"3": "DP 1", "4": "eDP-1.2"}):
                with self.subTest(bad=bad):
                    self.assertEqual(self.load({"outputs": bad})["outputs"], {})
            self.assertEqual(self.load({"outputs": {"3": "DP 1", "4": "DP-2"}})["outputs"], {"4": "DP-2"})
            self.assertIn("skipped", (Path(d) / "agent-layout.log").read_text())


class SideTests(unittest.TestCase):
    def numbers(self, work, personal):
        projects = [{"name": f"w{i}", "side": "work"} for i in range(work)] \
            + [{"name": f"p{i}", "side": "personal"} for i in range(personal)]
        al.order_sides(projects, [1])
        return [p.get("workspace") for p in projects]

    def test_work_fills_from_the_front_and_personal_from_the_back(self):
        self.assertEqual(self.numbers(2, 2), [2, 3, 10, 9])

    def test_a_pin_past_ten_leaves_the_0_key_to_personal(self):
        projects = [{"name": "pinned", "workspace": 20}] + [{"name": f"w{i}", "side": "work"} for i in range(8)] \
            + [{"name": "p", "side": "personal"}]
        with unittest.mock.patch.object(al, "MACOS", True):
            al.order_sides(projects, [1])
        self.assertEqual(projects[-1]["workspace"], 10)

    def test_bare_letters_only_on_macos_and_high_numbers_still_work_on_linux(self):
        with unittest.mock.patch.object(al, "MACOS", False):
            self.assertEqual((al.number("C"), al.number("11")), (None, 11))
            self.assertEqual([al.workspace_name(n, "ls") for n in (11, 24)], ["11:a", "24:ls"])
            self.assertEqual(al.label(24), "24")
        with unittest.mock.patch.object(al, "MACOS", True):
            self.assertEqual((al.number("C"), al.number("11")), (12, None))

    def test_the_row_gets_longer_into_the_letters(self):
        for mac in (False, True):
            with unittest.mock.patch.object(al, "MACOS", mac):
                self.assertEqual(self.numbers(8, 3), [2, 3, 4, 5, 6, 7, 8, 9, 12, 11, 10])
        with unittest.mock.patch.object(al, "MACOS", True):
            self.assertEqual([al.label(n) for n in (10, 11, 12)], ["10", "A", "C"])


class CheckConfigTests(unittest.TestCase):
    """`agent-layout check-config FILE`, which the apply runs on the rendered config before installing it."""

    def run_check(self, data):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps(data))
            return subprocess.run(["python3", "-I", str(SCRIPT), "check-config", str(p)], capture_output=True,
                                  text=True, timeout=30)

    def test_exit_codes(self):
        self.assertEqual(self.run_check({"projects": [{"name": "evpn", "paths": ["~/src/evpn"], "workspace": 1}]})
                         .returncode, 0)
        bad = self.run_check({"projects": [{"name": "a b"}]})
        self.assertEqual(bad.returncode, 2)
        self.assertIn("each project needs a name", bad.stderr)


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
    def setUp(self):  # sway and i3 on any host
        patch = unittest.mock.patch.object(al, "MACOS", False)
        patch.start()
        self.addCleanup(patch.stop)

    def test_only_ascii_digits_number_a_workspace(self):
        m = model(Tree().workspace("1", (5, 1)), {})
        self.assertIsNone(m.ws_number("\uff12:Home desk"))  # fullwidth 2: unnumbered to the compositor
        self.assertEqual(m.ws_number("2:Home desk"), 2)
        self.assertEqual(m.ws_number("11mail"), 11)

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

    def test_a_pin_wins_and_odd_numbers_are_not_adopted(self):
        config = dict(CONFIG, projects=[{"name": "evpn", "workspace": 1}])
        m = model(Tree().workspace("1", (5, 1)).workspace("2", (6, 1)), {5: ("agent", "beta"), 6: ("agent", "evpn")})
        self.assertEqual(al.target_workspace(m, "evpn", config), ("1:evpn", "1"))
        self.assertEqual(al.target_workspace(m, "beta", config), ("3:beta", None))
        m = model(Tree().workspace("100", (5, 1)), {5: ("agent", "x")})
        self.assertEqual(al.target_workspace(m, "x", CONFIG), ("1:x", None))

    def test_a_reserved_workspace_is_never_a_projects(self):
        config = dict(CONFIG, reserved_workspaces=[1])
        for start in (Tree().workspace("1", (5, 1)), Tree().workspace("1:x", (5, 1)), Tree().workspace("1")):
            m = model(start, {5: ("agent", "x")})
            self.assertEqual(al.target_workspace(m, "x", config), ("2:x", None))

    def test_digits_then_letters_then_full(self):
        t = Tree()
        for n in range(1, 11):
            t.workspace(f"{n}:p{n}")
        for n, key in enumerate("acgimnoptuxyz", 11):
            self.assertEqual(al.target_workspace(model(t, {}), "new", CONFIG), (f"{n}:{key}", None))
            t.workspace(f"{n}:{key}", (n * 10, 1))
        self.assertEqual(al.target_workspace(model(t, {}), "new", CONFIG), (None, None))

    def test_letter_defaults_are_not_project_names(self):
        config = dict(al.DEFAULTS, projects=[{"name": "demo", "workspace": 11}])
        for bare, rename in (("11", "11"), ("11:a", None)):
            m = model(Tree().workspace(bare).workspace("12:c"), {})
            self.assertEqual(al.target_workspace(m, "demo", config), ("11:a", rename))
            self.assertEqual(al.target_workspace(m, "c", config), ("2:c", None))
        m = model(Tree().workspace("11:other").workspace("A"), {})
        self.assertEqual(al.target_workspace(m, "demo", config), ("2:demo", None))
        self.assertEqual(al.target_workspace(m, "other", config), ("11:a", "11:other"))

    def test_upgrade_keeps_a_project_together_on_eleven(self):
        # The old allocator renamed bare 11 to 11:a for a project literally named a.
        for ws, project, rename in (("11", "demo", "11"), ("11:a", "a", None)):
            for kind in ("agent", "shell"):
                with self.subTest(ws=ws, kind=kind):
                    m = model(Tree().workspace(ws, (5, 1)).workspace("2", (6, 2)),
                              {5: (kind, project), 6: ("agent", project)})
                    self.assertEqual(al.target_workspace(m, project, CONFIG), ("11:a", rename))
                    config = dict(CONFIG, projects=[{"name": project, "workspace": 3}, {"name": "new", "workspace": 11}])
                    self.assertEqual(al.target_workspace(m, "new", config), ("1:new", None))
                    self.assertEqual(al.target_workspace(m, project, config), ("11:a", rename))

    def test_legacy_project_workspace_is_renamed_in_place(self):
        layout = al.Layout(unittest.mock.Mock(), CONFIG)
        m = model(Tree().workspace("11:demo", (5, 1)), {5: ("agent", "demo")})
        self.assertEqual(layout.ensure_workspace(m, "demo"), ("11:a", True))
        layout.ipc.run.assert_called_once_with('rename workspace "11:demo" to "11:a"')

    def test_browser_joining_a_legacy_workspace_uses_its_letter(self):
        layout = al.Layout(unittest.mock.Mock(), CONFIG)
        m = model(Tree().workspace("11:demo", (5, 1)).workspace("2", (6, 2)),
                  {5: ("agent", "demo"), 6: ("browser", "demo")})
        layout.model = unittest.mock.Mock(return_value=m)
        self.assertTrue(layout.place_aux(6))
        layout.ipc.run.assert_any_call('rename workspace "11:demo" to "11:a"')
        layout.ipc.run.assert_any_call('[con_id=6] move container to workspace "11:a"')

    def test_compositor_number_blocks_a_pin_and_a_free_slot(self):
        tree = Tree().workspace("11mail", (5, 1)).build()
        tree["nodes"][0]["nodes"][0]["num"] = 11
        m = al.Model(tree, lambda w: {})
        for pins in ([], [{"name": "demo", "workspace": 11}]):
            with self.subTest(pins=pins):
                config = dict(CONFIG, projects=pins, reserved_workspaces=list(range(1, 11)))
                self.assertEqual(al.target_workspace(m, "demo", config), ("12:c", None))
        self.assertIsNone(m.ws_project("11mail"))

    def test_bare_workspace_sharing_a_number_cannot_be_adopted(self):
        tree = Tree().workspace("011mail").workspace("11", (5, 1)).build()
        for ws in tree["nodes"][0]["nodes"]:
            ws["num"] = 11
        m = al.Model(tree, lambda w: {"kind": "agent", "project": "demo"})
        self.assertEqual(al.target_workspace(m, "demo", CONFIG), ("1:demo", None))

    def test_reassigning_a_letter_retires_the_previous_owners_mark(self):
        # The old window could come back after the new one in tree order.
        tree = Tree().workspace("12:c", (5, 1)).workspace("11:a", (6, 2)).build()
        tree["nodes"][0]["nodes"][0]["nodes"][0]["marks"] = ["_al_11_5_old", "mine"]
        m = al.Model(tree, lambda w: {"kind": "agent", "project": "new" if w["id"] == 6 else "old"})
        layout = al.Layout(unittest.mock.Mock(), dict(CONFIG, open_shells=False))
        layout.model = unittest.mock.Mock(return_value=m)
        layout.place_agent(6)
        commands = [cmd for call in layout.ipc.run.call_args_list for cmd in call.args]
        self.assertIn("unmark _al_11_5_old", commands)
        self.assertNotIn("unmark mine", commands)
        self.assertIn("[con_id=6] mark --add _al_11_6_new", commands)

    def test_a_moved_window_matching_the_key_is_not_a_legacy_owner(self):
        tree = Tree().workspace("12:c", (8, 1)).build()
        tree["nodes"][0]["nodes"][0]["nodes"][0]["marks"] = ["_al_11_5_c"]
        m = al.Model(tree, lambda w: {"kind": "agent", "project": "c"})
        self.assertIsNone(m.ws_project("12:c"))

    def test_preexisting_mark_conflicts_are_independent_of_tree_order(self):
        tree = Tree().workspace("11:a", (5, 1), (6, 2)).build()
        windows = tree["nodes"][0]["nodes"][0]["nodes"]
        windows[0]["marks"], windows[1]["marks"] = ["_al_11_5_old"], ["_al_11_6_new"]
        owner = al.Model(tree, lambda w: {}).ws_project("11:a")
        self.assertEqual(owner, "new")
        windows.reverse()
        self.assertEqual(al.Model(tree, lambda w: {}).ws_project("11:a"), owner)

    def test_a_manual_move_while_the_target_is_chosen_wins(self):
        config = dict(al.DEFAULTS, projects=[{"name": "demo", "workspace": 11}])
        layout = al.Layout(unittest.mock.Mock(), config)
        layout.model = unittest.mock.Mock(side_effect=[
            model(Tree().workspace(ws, (5, 1)), {5: ("agent", "demo")}) for ws in ("1", "12:c")])
        self.assertFalse(layout.place_agent(5))
        layout.ipc.run.assert_not_called()

    def test_letter_output_rule_and_project_survive_new_container_ids(self):
        config = dict(al.DEFAULTS, projects=[{"name": "demo", "workspace": 11}], outputs={"11": "DP-1"},
                      open_shells=False)
        ipc = unittest.mock.Mock(bin="swaymsg")
        ipc.get.return_value = [{"name": "DP-1"}]
        layout = al.Layout(ipc, config)
        tree = Tree().workspace("1", (5, 1))
        layout.model = unittest.mock.Mock(return_value=model(tree, {5: ("agent", "demo")}))
        self.assertTrue(layout.place_agent(5, follow=False))
        ipc.run.assert_any_call('workspace "11:a" output DP-1')
        ipc.run.assert_any_call('[con_id=5] move container to workspace "11:a"')
        marks = [cmd.split()[-1] for call in ipc.run.call_args_list for cmd in call.args if 'mark --add' in cmd]
        self.assertTrue(marks)
        for name, expected in (("11:a", "demo"), ("12:c", None)):
            tree = Tree().workspace(name, (8, 1)).build()  # i3 restart keeps the mark but changes the id
            tree["nodes"][0]["nodes"][0]["nodes"][0]["marks"] = marks
            m = al.Model(tree, lambda w: {})
            self.assertEqual(m.ws_project(name), expected)
            self.assertEqual(al.project_workspace(m, "demo", al.DEFAULTS), name if expected else None)


class PlacementTests(unittest.TestCase):
    def test_first_column_stack(self):
        kinds = {5: ("agent", "x", 1), 6: ("agent", "x", 2), 7: ("agent", "x", 3), 9: ("agent", "x", 9)}
        m = model(Tree(1600).workspace("1:x").workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("first",))
        m = model(Tree(1600).workspace("1:x", (5, 1)).workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("column", 5))
        # two columns fill 1600 px at 700 each: the next one stacks under the shortest, the rightmost on a tie
        m = model(Tree(1600).workspace("1:x", (5, 1), (6, 1)).workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("stack", 6, 6))
        # a first agent on its own keeps its column while another can take the stack, wherever it sits in the row
        m = model(Tree(1600).workspace("1:x", (6, 1), (5, 1)).workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("stack", 6, 6))
        # alone inside a split counts too: Sway keeps the wrapper when the agent stacked under it closes
        m = model(Tree(1600).workspace("1:x", (6, 1), ["splitv", [(5, 1)]]).workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("stack", 6, 6))
        # ... and takes it when there is no other: one column fits and it is the first agent's
        m = model(Tree(700).workspace("1:x", (5, 1)).workspace("2", (9, 1)), kinds)
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("stack", 5, 5))
        # never into the tab group (that nests three deep): the next plain column takes it
        m = model(Tree(1600).workspace("1:x", ["tabbed", [(5, 1), (8, 1)]], ["splitv", [(6, 1), (7, 1)]])
                  .workspace("2", (9, 1)), {**kinds, 8: ("shell", None)})
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("stack", 7, None))
        # nothing but the tab group: a new column, even past the width limit
        m = model(Tree(700).workspace("1:x", ["tabbed", [(5, 1), (8, 1)]]).workspace("2", (9, 1)),
                  {**kinds, 8: ("shell", None)})
        self.assertEqual(al.placement(m, 9, "1:x", CONFIG), ("column", 8))

    def test_depth_of_a_window_that_closed_is_zero_not_a_crash(self):
        m = model(Tree().workspace("1:x", (5, 1)), {5: ("agent", "x")})
        self.assertEqual(m.depth(999), 0)

    def test_a_column_with_a_nested_tab_group_takes_no_stacked_agent(self):
        kinds = {5: ("agent", "x", 1), 6: ("agent", "x", 2), 7: ("agent", "x", 3), 8: ("shell", None),
                 9: ("agent", "x", 9)}
        # column two is a split that holds a tab group (an old nest): stacking there would hide the new agent
        m = model(Tree(1600).workspace("1:x", ["splitv", [(5, 1), (6, 1)]], ["splitv", [(7, 1), ["tabbed",
                  [(8, 1), (10, 1)]]]]).workspace("2", (9, 1)), {**kinds, 10: ("shell", None)})
        how = al.placement(m, 9, "1:x", CONFIG)
        self.assertEqual(how[0], "stack")
        self.assertEqual(m.parent[how[1]], m.columns("1:x")[0])  # the first column, its last direct window

    def test_depth_counts_containers_down_from_the_workspace(self):
        m = model(Tree().workspace("1:x", (5, 1), ["splitv", [["tabbed", [(6, 1), (7, 1)]], (8, 1)]]),
                  {5: ("agent", "x"), 6: ("agent", "x"), 7: ("shell", None), 8: ("agent", "x")})
        self.assertEqual([m.depth(c) for c in (5, 6, 7, 8)], [1, 3, 3, 2])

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
        # a browser column on a full workspace goes behind the first agent rather than squeeze the agents
        m = model(Tree(1400).workspace("1:x", (5, 1), (6, 1), (9, 1)), kinds)
        self.assertEqual(al.group_plan(m, "1:x", "x", CONFIG), (5, [9], None))

    def test_a_tmux_failure_keeps_the_known_sessions(self):
        layout = al.Layout.__new__(al.Layout)
        layout.sessions = {"s": ("/r", 1)}
        with unittest.mock.patch.object(al, "started_sessions", return_value=None):
            self.assertFalse(layout.refresh_sessions())
        self.assertEqual(layout.sessions, {"s": ("/r", 1)})

    def test_daemon_start_reads_sessions_first_and_baselines_seen(self):
        class Stub:
            sessions, calls = {}, []

            def refresh_sessions(self):
                self.calls.append("refresh")
                if self.fail:
                    return False
                self.sessions = {"s1": ("/r", 5)}
                return True

            def model(self):
                self.calls.append("model")
                viewer = {"kind": "agent" if self.sessions else "shell", "title": "agent: s1"}
                return type("M", (), {"windows": {7: viewer, 8: {"kind": "shell", "title": "agent: shell x"}}})()

            def new_sessions(self, seen):
                raise AssertionError("a first run opens no viewers")
        stub = Stub()
        stub.fail = True
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            daemon = al.Daemon(stub)
            daemon.start()
            self.assertEqual(stub.calls[:2], ["refresh", "model"])
            self.assertEqual(daemon.done, {7})  # the viewer stays put even before tmux answers; the shell is watched
            stub.fail = False
            with unittest.mock.patch.object(al, "paused", return_value=False):
                daemon.poll()
            self.assertEqual(daemon.seen, {"s1@5"})

    def test_a_window_mapped_in_the_gap_of_a_reload_is_still_new(self):
        """start() reads the tree after subscribing, so it may already hold a window whose "new" event is still to
        come: that window was not there before the daemon, and is placed rather than baselined away."""
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            daemon = al.Daemon(object())
            daemon.done = {5, 6}  # 5 existed before the daemon; 6 was in the first read
            term = {"app_id": "foot", "name": "zsh", "pid": 1}
            daemon.event({"change": "new", "container": dict(term, id=6)})
            daemon.event({"change": "title", "container": dict(term, id=5)})
            self.assertEqual(daemon.done, {5})
            self.assertIn(6, daemon.due)
            self.assertNotIn(5, daemon.due)

    def test_move_before_first_placement_is_final_even_after_a_title_change(self):
        for kind, app in (("agent", "foot"), ("browser", "firefox")):
            with self.subTest(kind=kind):
                c = self.ClockedDaemon(self)
                c.stub.model = unittest.mock.Mock(return_value=model(Tree().workspace("3", (1, 1)), {1: (kind, "demo")}))
                c.stub.place_aux = unittest.mock.Mock()
                for change in ("new", "move", "title"):
                    c.daemon.event({"change": change, "container": {"id": 1, "app_id": app}})
                c.step(3)
                self.assertEqual(c.placed, [])
                c.stub.place_aux.assert_not_called()

    def test_move_cancels_only_pending_placement_and_keeps_watching_shells(self):
        c = self.ClockedDaemon(self, agents_at=105)
        c.stub.place_aux = unittest.mock.Mock()
        for cid in (1, 2):
            c.daemon.event({"change": "new", "container": {"id": cid, "app_id": "foot"}})
        c.daemon.event({"change": "move", "container": {"id": 2}})  # manual, before settle
        self.assertNotIn(2, c.daemon.due)
        c.step(1)
        c.stub.place_aux.assert_called_once_with(1, reuse_procs=True)
        c.daemon.event({"change": "move", "container": {"id": 1}})  # tabbed by place_aux
        c.title(1)
        c.title(2)
        c.step(1)
        c.stub.place_aux.assert_called_once()
        c.step(3)
        c.title(1)
        c.title(2)
        c.step(1)
        self.assertEqual(c.placed, [(1, 106), (2, 106)])
        c.daemon.event({"change": "move", "container": {"id": 1}})
        c.title(1)
        self.assertNotIn(1, c.daemon.due)  # a placed agent stays placed

    def test_a_viewer_agent_layout_opened_is_looked_at_at_once_a_terminal_after_the_quiet_time(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            daemon = al.Daemon(object())
            now = time.monotonic()
            daemon.event({"change": "new", "container": {"id": 1, "app_id": "foot", "name": "agent: s1"}})
            daemon.event({"change": "new", "container": {"id": 2, "app_id": "foot", "name": "zsh"}})
            self.assertLessEqual(daemon.due[1], time.monotonic())
            self.assertGreaterEqual(daemon.due[2], now + daemon.SETTLE - 0.05)

    def test_a_title_event_right_after_a_viewer_appears_keeps_it_immediate(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            daemon = al.Daemon(object())
            daemon.event({"change": "new", "container": {"id": 1, "app_id": "foot", "name": "agent: s1"}})
            daemon.event({"change": "title", "container": {"id": 1, "app_id": "foot", "name": "agent: s1"}})
            self.assertLessEqual(daemon.due[1], time.monotonic())

    def test_the_pid_of_a_shell_that_has_exited_is_forgotten(self):
        layout = al.Layout.__new__(al.Layout)
        layout.proc_root, layout.shell_pids = "/nowhere", {10: "alpha", 11: "beta"}
        with unittest.mock.patch.object(al, "read_procs", return_value={11: {"ppid": 1, "comm": "foot", "start": 1}}):
            layout.scan_procs()
        self.assertEqual(layout.shell_pids, {11: "beta"})

    def test_the_poll_reads_neither_tree_nor_proc_when_no_session_is_new(self):
        layout = al.Layout.__new__(al.Layout)
        layout.config = dict(al.DEFAULTS, open_started=True)
        layout.sessions, layout.attempts = {"s1": ("/r", 5)}, {}
        layout.model = lambda: self.fail("a window-tree read and a /proc scan for nothing")
        self.assertEqual(layout.new_sessions({"s1@5"}), {"s1@5"})

    def test_a_failed_viewer_spawn_is_retried_not_recorded_as_seen(self):
        layout = al.Layout.__new__(al.Layout)
        layout.config = dict(al.DEFAULTS, open_started=True)
        layout.sessions, layout.procs, layout.attempts = {"s1": ("/r", 5), "s2": ("/r", 6)}, {}, {}
        layout.model = lambda: type("M", (), {"windows": {}})()
        opened = []
        layout.open_viewer = lambda name, quiet=False: opened.append(name) or name != "s1"  # s1's terminal does not start
        with unittest.mock.patch.object(al, "local_client_sessions", return_value=set()):
            seen = layout.new_sessions(set())
            self.assertEqual(seen, {"s2@6"})
            layout.open_viewer = lambda name, quiet=False: opened.append(name) or True
            self.assertEqual(layout.new_sessions(seen), {"s1@5", "s2@6"})
        self.assertEqual(opened, ["s1", "s2", "s1"])

    def test_a_session_with_a_client_attached_gets_no_second_viewer(self):
        layout = al.Layout.__new__(al.Layout)
        layout.config = dict(al.DEFAULTS, open_started=True)
        layout.sessions, layout.procs, layout.attempts = {"s1": ("/r", 5), "s2": ("/r", 6)}, {}, {}
        layout.model = lambda: type("M", (), {"windows": {}})()
        opened = []
        layout.open_viewer = lambda name, quiet=False: opened.append(name) or True
        with unittest.mock.patch.object(al, "local_client_sessions", return_value={"s1"}):
            self.assertEqual(layout.new_sessions(set()), {"s1@5", "s2@6"})
        self.assertEqual(opened, ["s2"])

    def test_local_clients_skip_remote_ones(self):
        procs = {10: {"ppid": 1, "comm": "alacritty"}, 20: {"ppid": 1, "comm": "sshd"}, 21: {"ppid": 20, "comm": "zsh"}}
        with unittest.mock.patch.object(al, "tmux_lines", return_value=["10\ta", "21\tb", "99\tc"]):
            self.assertEqual(al.local_client_sessions(None, procs), {"a", "c"})

    def test_a_viewer_that_keeps_failing_is_logged_once_and_given_up_after_three_tries(self):
        layout = al.Layout.__new__(al.Layout)
        layout.config = dict(al.DEFAULTS, open_started=True)
        layout.sessions, layout.procs, layout.attempts = {"s1": ("/r", 5)}, {}, {}
        layout.model = lambda: type("M", (), {"windows": {}})()
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)), \
                unittest.mock.patch.object(al, "local_client_sessions", return_value=set()), \
                unittest.mock.patch.object(al.subprocess, "Popen", side_effect=OSError("no such terminal")) as popen:
            seen = set()
            for expected in (set(), set(), {"s1@5"}, {"s1@5"}):  # the third failure marks it seen: no fourth try
                seen = layout.new_sessions(seen)
                self.assertEqual(seen, expected)
            self.assertEqual(popen.call_count, 3)
            lines = (Path(d) / "agent-layout.log").read_text().splitlines()
            self.assertEqual([x for x in lines if "cannot start" in x].__len__(), 1, lines)
            self.assertEqual([x for x in lines if "giving up" in x].__len__(), 1, lines)

    def test_a_corrupt_state_file_is_set_aside_not_silently_overwritten(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            (Path(d) / al.BACKGROUND).write_text('["a@1", "b@2"')  # cut off
            self.assertEqual(al.load_seen(al.BACKGROUND), set())
            self.assertEqual((Path(d) / (al.BACKGROUND + ".corrupt")).read_text(), '["a@1", "b@2"')
            self.assertIn("does not parse", (Path(d) / "agent-layout.log").read_text())
            al.save_seen({"c@3"}, al.BACKGROUND)
            self.assertEqual(al.load_seen(al.BACKGROUND), {"c@3"})
            self.assertEqual([p.name for p in Path(d).glob("*.tmp")], [])  # unique temp files, none left behind

    def test_sync_seen_keeps_what_the_cli_wrote_and_prunes_dead_sessions(self):
        class Stub:
            sessions = {"s1": ("/r", 5), "s2": ("/r", 6)}

            def new_sessions(self, seen):
                return seen
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            al.save_seen({"s1@5", "gone@1"})
            daemon = al.Daemon(Stub())
            daemon.baseline, daemon.seen = False, {"s2@6"}
            daemon.sync_seen()
            self.assertEqual(al.load_seen(), {"s1@5", "s2@6"})
            self.assertEqual(daemon.seen, {"s1@5", "s2@6"})

    def test_the_daemon_honours_a_session_hidden_by_the_cli(self):
        class Stub:
            sessions = {"s1": ("/r", 5)}
            got = None

            def new_sessions(self, seen):
                self.got = seen
                return seen
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            stub = Stub()
            daemon = al.Daemon(stub)
            daemon.baseline = False
            al.save_seen({"s1@5"})  # what `hide s1` writes after the daemon started
            daemon.sync_seen()
            self.assertEqual(stub.got, {"s1@5"})

    class ClockedDaemon:
        """A Daemon on a fake clock over a stub layout; agents_at is when `claude` starts in terminal 1."""

        def __init__(self, test, agents_at=None):
            outer = self
            self.clock = [100.0]

            class Stub:
                models = probes = 0
                sessions, title_hints = {}, {}

                def refresh_sessions(self):
                    return True

                def model(self, reuse_procs=False):
                    self.models += 1
                    kind = "agent" if agents_at is not None and outer.clock[0] >= agents_at else "shell"
                    w = {"kind": kind, "floating": False, "app": "foot", "title": "t"}
                    return type("M", (), {"windows": {c: w for c in range(1, 7)}})()

                def has_agent(self, pid):
                    self.probes += 1
                    return agents_at is not None and outer.clock[0] >= agents_at

                def place_agent(self, cid, reuse_procs=False):
                    outer.placed.append((cid, outer.clock[0]))
            self.placed, self.stub = [], Stub()
            self.daemon = al.Daemon(self.stub)
            for patch in (unittest.mock.patch.object(al, "paused", return_value=False),
                          unittest.mock.patch.object(al.time, "monotonic", lambda: self.clock[0])):
                patch.start()
                test.addCleanup(patch.stop)

        def title(self, cid=1):
            self.daemon.event({"change": "title", "container": {"id": cid, "app_id": "foot", "name": "t", "pid": 99}})

        def step(self, seconds):
            """Advance the clock; True when the window was looked at."""
            self.clock[0] += seconds
            if self.daemon.due.get(1, float("inf")) <= self.clock[0]:
                self.daemon.settle(self.clock[0])
                return True
            return False

    def test_one_model_per_settle_pass_and_a_chatty_terminal_is_muted(self):
        c = self.ClockedDaemon(self)
        for cid in range(1, 7):
            c.title(cid)
        c.clock[0] += 3
        c.daemon.settle(c.clock[0])
        self.assertEqual((c.stub.models, c.daemon.due), (1, {}))  # six windows, one tree and one /proc scan
        # a title that changes every second: the first CHATTY looks come at the settle pace, then 20 s apart
        looks = []
        for _ in range(60):
            c.title()
            if c.step(1):
                looks.append(c.clock[0])
        self.assertTrue(8 < len(looks) <= 12, looks)  # not 30 or so
        gaps = [b - a for a, b in zip(looks, looks[1:])]
        self.assertTrue(all(g <= 2 for g in gaps[:6]) and all(g >= 20 for g in gaps[6:]), gaps)
        # its titles stop for QUIET: the next one is looked at promptly again
        c.clock[0] += 40
        c.title()
        self.assertLessEqual(c.daemon.due[1] - c.clock[0], c.daemon.SETTLE)

    def test_a_shell_that_sets_its_title_per_command_is_never_muted(self):
        c = self.ClockedDaemon(self)
        for _ in range(40):  # a command every 5 s, so a title and a look every 5 s
            c.title()
            self.assertAlmostEqual(c.daemon.due[1] - c.clock[0], c.daemon.SETTLE)
            c.step(5)
        self.assertEqual(c.stub.probes, 0)

    def test_an_agent_started_in_a_muted_terminal_is_placed_promptly(self):
        c = self.ClockedDaemon(self, agents_at=140.0)
        for _ in range(30):  # the title storm of a progress display mutes it
            c.title()
            c.step(1)
        self.assertGreaterEqual(c.daemon.quiet[1][0], c.daemon.CHATTY)
        probes = c.stub.probes
        while c.clock[0] < 139.5:
            c.title()
            c.step(0.5)
        self.assertEqual((c.placed, c.stub.probes - probes <= 3), ([], True))  # a check every PROBE s, not per title
        while c.clock[0] < 150 and not c.placed:  # claude starts at 140 and the storm goes on
            c.title()
            c.step(0.5)
        self.assertTrue(c.placed and c.placed[0][1] - 140.0 <= c.daemon.PROBE + c.daemon.SETTLE + 0.5, c.placed)

    def test_a_reused_proc_snapshot_misses_neither_a_new_terminal_nor_the_tmux_cache(self):
        with tempfile.TemporaryDirectory() as d:
            def spawn(pid, ppid, comm):
                (Path(d) / str(pid)).mkdir(exist_ok=True)
                (Path(d) / str(pid) / "stat").write_text(f"{pid} ({comm}) S {ppid} " + "0 " * 16 + "5 0\n")
            spawn(10, 1, "foot")
            spawn(11, 10, "zsh")
            scans = []
            real = al.read_procs
            tree = {"id": 1, "type": "root", "nodes": [{"id": 2, "type": "con", "app_id": "foot", "pid": 10}]}

            class Stub:
                def get(self, kind):
                    return tree
            layout = al.Layout.__new__(al.Layout)
            layout.ipc, layout.config, layout.proc_root = Stub(), {"projects": []}, d
            layout.sessions, layout.title_hints, layout.shell_pids = {}, {}, {}
            layout.projects = al.Projects({"projects": []})
            layout.procs, layout.procs_at, layout.tmux_cache = {}, 0.0, None
            with unittest.mock.patch.object(al, "read_procs", lambda *a: scans.append(1) or real(*a)):
                layout.model()
                layout.tmux_cache = ({}, {})
                layout.model(reuse_procs=True)  # the snapshot is reused, and so is what was read from tmux
                self.assertEqual((len(scans), layout.tmux_cache), (1, ({}, {})))
                # a terminal that opened since the scan is not a shell with no processes: rescan for it
                spawn(20, 1, "foot")
                spawn(22, 20, "claude")
                tree["nodes"].append({"id": 3, "type": "con", "app_id": "foot", "pid": 20})
                layout.model(reuse_procs=True)
                self.assertEqual((len(scans), layout.tmux_cache), (2, None))
                self.assertTrue(layout.has_agent(20))
                self.assertFalse(layout.has_agent(10))
                self.assertEqual(len(scans), 4)

    def test_a_terminal_running_a_tmux_client_of_the_default_server_shows_that_servers_agent(self):
        layout = al.Layout.__new__(al.Layout)
        layout.sessions, layout.title_hints, layout.project_names, layout.shell_pids = {}, {}, set(), {}
        layout.proc_root = "/nonexistent"
        layout.projects = type("P", (), {"root_of": staticmethod(lambda cwd: ("alpha", "/r"))})()

        def proc(ppid, comm, start=1):
            return {"ppid": ppid, "comm": comm, "start": start}
        # terminal 10 > zsh 11 > client 12 of work-a; terminal 20 > client 22 of agent-start's server;
        # terminal 30 > zsh; the default server's pane 50 > sh 51 > claude 52, and pane 60 (no agent) of work-b
        layout.procs = {10: proc(1, "alacritty"), 11: proc(10, "zsh"), 12: proc(11, "tmux: client"),
                        20: proc(1, "alacritty"), 22: proc(20, "tmux: client"), 30: proc(1, "alacritty"),
                        31: proc(30, "zsh"), 50: proc(900, "bash"), 51: proc(50, "sh"), 52: proc(51, "claude", 7),
                        60: proc(900, "zsh"), 40: proc(1, "alacritty"), 42: proc(40, "tmux: client")}
        calls = []

        def tmux_lines(socket, *args, timeout=5):
            calls.append(args[0])
            assert socket is None
            if args[0] == "list-clients":
                return ["12\twork-a", "42\twork-b"]  # not 22: that one is a client of agent-start's server
            return ["50\twork-a", "60\twork-b"]
        with unittest.mock.patch.object(al, "tmux_lines", tmux_lines):
            got = layout.classify({"id": 1, "pid": 10, "xid": None, "title": "work-a", "app": "Alacritty"})
            self.assertEqual((got["kind"], got["project"], got["agent_pid"]), ("agent", "alpha", 52))
            self.assertEqual(layout.classify({"id": 2, "pid": 20, "xid": None, "title": "x", "app": "Alacritty"})["kind"],
                             "shell")
            self.assertEqual(layout.classify({"id": 4, "pid": 40, "xid": None, "title": "x", "app": "Alacritty"})["kind"],
                             "shell")  # attached to a session that runs no agent
            self.assertEqual(calls, ["list-clients", "list-panes"])  # read once for all of them
            calls.clear()
            layout.tmux_cache = None
            self.assertEqual(layout.classify({"id": 3, "pid": 30, "xid": None, "title": "x", "app": "Alacritty"})["kind"],
                             "shell")
            self.assertEqual(calls, [])  # a terminal with no tmux client never asks tmux

    def test_floating_windows_inside_floating_containers(self):
        tree = Tree().workspace("1:x", (5, 1)).build()
        ws = tree["nodes"][0]["nodes"][0]
        ws["floating_nodes"] = [{"id": 50, "type": "floating_con", "nodes": [
            {"id": 51, "type": "con", "pid": 2, "app_id": "Alacritty", "nodes": [], "floating_nodes": []}],
            "floating_nodes": []}]
        m = al.Model(tree, lambda w: {"kind": "agent", "project": "x"})
        self.assertTrue(m.windows[51]["floating"])
        self.assertFalse(m.windows[5]["floating"])

    def test_an_agent_in_a_shell_agent_layout_opened_is_an_agent(self):
        layout = al.Layout.__new__(al.Layout)
        layout.sessions, layout.title_hints, layout.project_names = {}, {}, set()
        layout.shell_pids = {10: "alpha"}
        layout.procs = {10: {"ppid": 1, "comm": "alacritty", "start": 1}, 11: {"ppid": 10, "comm": "claude",
                                                                               "start": 2}}
        layout.proc_root = "/nonexistent"
        layout.projects = type("P", (), {"root_of": staticmethod(lambda cwd: ("alpha", "/r"))})()
        w = {"id": 1, "pid": 10, "xid": None, "title": "x", "app": "Alacritty"}
        self.assertEqual(layout.classify(w)["kind"], "agent")
        layout.procs = {10: layout.procs[10]}
        self.assertEqual(layout.classify(w), {"kind": "shell", "project": "alpha", "pid": 10})


class NoCompositorTests(unittest.TestCase):
    def test_a_shell_is_known_by_the_terminals_own_title_only(self):
        with tempfile.TemporaryDirectory() as root:
            def project(*argv):
                Path(root, "1").mkdir(exist_ok=True)
                Path(root, "1", "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
                return al.shell_project(1, root)

            for launch in al.TERMINALS.values():
                self.assertEqual(project(*launch["shell"](al.SHELL_TITLE + "alpha", "/tmp")), "alpha")
            self.assertIsNone(project("foot", "tool", "--title", al.SHELL_TITLE + "alpha"))
            self.assertIsNone(project("foot", "--title", al.SHELL_TITLE + "alpha", "tool"))  # a command's window

    @unittest.skipIf(sys.platform == "darwin", "sway/i3 only: macOS has no compositor to reach")
    def test_status_without_a_compositor_is_one_line_not_a_traceback(self):
        """Only the connection is caught: the commands themselves still fail loudly on a bug."""
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if not k.startswith(("SWAYSOCK", "I3SOCK", "TMUX"))}
            # TMUX_TMPDIR keeps the default tmux server of the machine out of reach, as HOME does agent-start's socket
            env.update(HOME=home, TMUX_TMPDIR=home, SWAYSOCK=os.path.join(home, "nonexistent"))
            for cmd in ("status", "tidy", "show x", "hide x"):
                out = subprocess.run(["python3", "-I", str(SCRIPT), *cmd.split()], env=env, capture_output=True,
                                     text=True, timeout=30)
                self.assertEqual(out.returncode, 1, (cmd, out.stderr))
                self.assertNotIn("Traceback", out.stderr)
                self.assertEqual(len(out.stderr.strip().splitlines()), 1, out.stderr)
                self.assertTrue(out.stderr.startswith("agent-layout: sway/i3 not reachable"), out.stderr)


class VanishedWindowTests(unittest.TestCase):
    """A window that closes between the read and the command is not an error: sway says "No matching node"."""

    def ipc(self, d, reply):
        fake = Path(d) / "swaymsg"
        fake.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(reply)}\nEOF\n")
        fake.chmod(0o755)
        return al.IPC(str(fake))

    def test_a_missing_node_is_quiet_but_reported_to_the_caller(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(al, "STATE_DIR", Path(d)):
            ipc = self.ipc(d, [{"success": False, "error": "No matching node."}])
            self.assertFalse(ipc.run("[con_id=5] focus"))
            self.assertTrue(ipc.gone)
            self.assertFalse((Path(d) / "agent-layout.log").exists())
            ipc = self.ipc(d, [{"success": False, "error": "Invalid command"}])
            self.assertFalse(ipc.run("nonsense"))
            self.assertFalse(ipc.gone)
            self.assertIn("command failed", (Path(d) / "agent-layout.log").read_text())
            ipc = self.ipc(d, [{"success": True}])
            self.assertTrue(ipc.run("workspace 1"))
            self.assertFalse(ipc.gone)


# ---------------------------------------------------------------------------------------------- macOS, faked

# One fake for tmux, ps, claude, osascript, open and aerospace: it logs its argv and answers from state.json. A window
# opened with osascript or open appears in AeroSpace's list.
FAKE = r'''
import json, os, sys, time
state_path = os.path.join(os.environ["AL_FAKE"], "state.json")
with open(state_path) as f:
    state = json.load(f)
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.path.join(os.environ["AL_FAKE"], "calls.jsonl"), "a") as f:
    f.write(json.dumps([name] + args) + "\n")
if name == "ps":
    for row in state["procs"]:
        print(*row)
elif name == "tmux":
    server = args[1] if args[0] == "-S" else "default"
    args = args[2:] if args[0] == "-S" else args
    if server not in state["servers"]:
        sys.exit("no server running on " + server)
    if state["servers"][server].get("hangs"):
        sys.exit("lost server")
    panes = state["servers"][server]["panes"]
    ids = {}  # a session's id stays when it is renamed: here, from its first pane's pid
    for row in panes:
        ids.setdefault(row[3], "$%d" % row[0])
    if args[0] == "list-clients":
        rows = state["servers"][server]["clients"]
        if "#{client_created}" in args[-1]:
            rows = [(pid, created[0] if created else state.get("client_created", int(time.time())), session)
                    for pid, session, *created in rows]
    elif args[0] == "list-sessions":
        rows = [(ids[row[3]], row[1], row[3]) for row in panes if row[3] not in state.get("ended", [])]
    else:
        rows = [(row[0], ids[row[3]], *row[1:]) for row in panes]
    for row in rows:
        print("\t".join(map(str, row)))
elif name == "claude":
    print(json.dumps([{"pid": p, "status": s} for p, s in state["busy"]]))
elif name in ("osascript", "open"):
    if name == "open" and state.get("open_fails"):
        sys.exit("cannot open")
    wid = state["next"] = state.get("next", 100) + 1
    window = {"window-id": wid, "app-name": "Terminal" if name == "osascript" else args[1], "workspace": "1",
              "window-title": args[-1] if name == "osascript" else next((a.split("=", 1)[1] for a in args if a.startswith("--title=")), "")}
    if name == "open" and "-e" in args:
        # as Ghostty does it: the app, login(1) below it, and the tmux client below that
        argv = args[args.index("-e") + 1:]
        server = argv[2] if argv[1] == "-S" else "default"
        session = argv[-1].lstrip("=")
        if argv[0].endswith("agent-start"):
            server = next(x for x in state["servers"] if x.endswith("agent-start/tmux.sock"))
        app = window["app-pid"] = wid * 1000
        state["procs"] += [[app, 1, "/Applications/Ghostty.app/Contents/MacOS/ghostty"], [app + 1, app, "login"],
                           [app + 2, app + 1, "tmux"]]
        created = state.get("client_created", state.get("fake_time", int(time.time())))
        state["servers"][server]["clients"].append([app + 2, session, created])
    if not state.get("no_window"):
        if name == "open":
            window["window-title"] = next((a[8:] for a in args if a.startswith("--title=")), "")
        state["windows"].append(window)
        if "focused" in state:  # macOS gives a new window the focus, -g or not
            state["focused"] = window["window-id"]
    with open(state_path, "w") as f:
        json.dump(state, f)
elif name == "aerospace" and state.get("aerospace_down"):
    sys.exit("cannot connect to AeroSpace")
elif name == "aerospace" and args[0] == "list-windows":
    focused = [w for w in state["windows"] if w["window-id"] == state.get("focused")]
    print(json.dumps(focused if "--focused" in args else state["windows"]))
elif name == "aerospace" and args[0] == "focus":
    state["focused"] = int(args[2])
    with open(state_path, "w") as f:
        json.dump(state, f)
elif name == "aerospace" and args[0] == "list-workspaces":
    monitors = state.get("monitors", {})
    listed = {"1", *monitors, *(w["workspace"] for w in state["windows"] if "workspace" in w)}
    print(json.dumps([{"workspace": n, "monitor-id": monitors.get(n, 1)} for n in listed]))
elif name == "aerospace" and args[0] == "move-node-to-workspace":
    fails = state.get("fail_moves", {})
    if state.get("move_fails") or fails.get(args[3]):
        if fails.get(args[3]):
            fails[args[3]] -= 1
            with open(state_path, "w") as f:
                json.dump(state, f)
        sys.exit("no such window")
    for w in state["windows"]:
        if str(w["window-id"]) == args[2]:
            w["workspace"] = args[3]
    with open(state_path, "w") as f:
        json.dump(state, f)
'''
EVIL = 'x\'; do shell script "touch /tmp/p" --'


def layout_sleep(hook):
    """hook in place of agent-layout's own sleeps only. subprocess sleeps too while a slow child runs, so a hook on
    time.sleep that polls (which runs children) recursed without end on a loaded CI runner."""
    class Clock:
        sleep = staticmethod(hook)

        def __getattr__(self, name):
            return getattr(time, name)

    return unittest.mock.patch.object(al, "time", Clock())


class MacTests(unittest.TestCase):
    """status, show and the daemon on macOS, against fake tmux, ps, osascript, open and aerospace on a private PATH."""

    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        self.home, self.bin, self.fake = d / "h", d / "bin", d / "fake"
        for p in (self.bin, self.fake, self.home / ".config/agent-layout", self.home / ".local/state/agent-start"):
            p.mkdir(parents=True)
        for name in ("tmux", "ps", "claude", "osascript", "open", "aerospace"):
            (self.bin / name).write_text(f"#!{sys.executable}\n{FAKE}")
            (self.bin / name).chmod(0o755)
        src = f"{self.home}/src/ls"
        self.state = {
            "procs": [(100, 1, "zsh"), (101, 100, "zsh"), (102, 101, "/Users/d/.local/share/claude/versions/2.1.3"),
                      (200, 1, "zsh"), (300, 1, "zsh"), (301, 300, "codex"), (400, 1, "sshd-session: u@ttys001"),
                      (401, 400, "tmux"), (500, 1, "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"),
                      (501, 500, "tmux"), (600, 1, "bash"), (601, 600, "claude")],
            "servers": {"default": {"panes": [(100, 10, src + "/sub", "ls-1"), (200, 11, src, "plain"),
                                             (300, 12, src, EVIL)],
                                    "clients": [(401, "ls-1")]},  # only from ssh: not on this screen
                        str(self.home / ".local/state/agent-start/tmux.sock"): {"panes": [(600, 13, src, "job")],
                                                                                "clients": []}},
            "busy": [(102, "busy")], "windows": [{"window-id": 7, "app-name": "Terminal"}]}
        self.save()
        self.config({"projects": [{"name": "ls", "paths": ["~/src/ls"], "workspace": 3}], "terminal": "terminal"})
        self.sockets = d / "t" / f"tmux-{os.getuid()}"
        self.sockets.mkdir(parents=True)
        self.widths = [1600]
        self.locked = False
        env = {"PATH": str(self.bin), "AL_FAKE": str(self.fake), "TMUX_TMPDIR": str(d / "t")}
        for patch in (unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(al, "MACOS", True),
                      unittest.mock.patch.object(al, "STATE_DIR", self.home / ".local/state/agent-layout"),
                      unittest.mock.patch.object(al, "display_widths", lambda: self.widths),
                      unittest.mock.patch.object(al, "screen_locked", lambda: self.locked),
                      unittest.mock.patch.object(al, "HOME", self.home),
                      unittest.mock.patch.object(al, "START_SOCKET", self.home / ".local/state/agent-start/tmux.sock"),
                      unittest.mock.patch.object(al.time, "sleep", lambda s: None)):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("TMUX", None)
        (self.home / ".local/state/agent-start/tmux.sock").touch()

    def save(self):
        (self.fake / "state.json").write_text(json.dumps(self.state))

    # ---- the daemon

    def daemon_setup(self, sessions=(), **config):
        """A daemon with Ghostty windows; sessions: (name, project folder, created) running claude, on the default
        server, in place of setUp's."""
        for i, (name, folder, created) in enumerate(sessions):
            if not i:
                self.state["servers"] = {"default": {"panes": [], "clients": []}}
                self.state["procs"], self.state["windows"] = [], []
            self.add_session(name, folder, created, save=False)
        self.save()
        self.config({"projects": [{"name": n, "paths": [f"~/src/{n}"]} for n in ("ls", "other")],
                     "terminal": "ghostty", "reserved_workspaces": [], "reopen_closed": False, **config})
        return al.MacDaemon(al.load_config(self.home / ".config/agent-layout/config.json"))

    def add_session(self, name, folder="ls", created=1, server="default", save=True):
        if save:  # keep what the fakes wrote
            self.state = json.loads((self.fake / "state.json").read_text())
        pid = 1000 + 10 * len(self.state["procs"])
        self.state["procs"] += [[pid, 1, "zsh"], [pid + 1, pid, "claude"]]
        self.state["servers"].setdefault(server, {"panes": [], "clients": []})["panes"].append(
            [pid, created, f"{self.home}/src/{folder}", name])
        if save:
            self.save()

    def change(self, **values):
        self.state = json.loads((self.fake / "state.json").read_text())
        self.state.update(values)
        self.save()

    def opened(self):
        return [c[-1].lstrip("=") for c in self.calls("open")]

    def windows(self):
        data = json.loads((self.fake / "state.json").read_text())
        return {w["window-id"]: w["workspace"] for w in data["windows"]}

    def moves(self):
        return [c for c in self.calls("aerospace") if not c[0].startswith(("list-", "balance-"))]

    def mac_state(self):
        return json.loads((self.home / ".local/state/agent-layout/macos.json").read_text())

    def test_daemon_opens_every_unshown_session_once_on_all_sockets(self):
        (self.sockets / "extra").touch()
        d = self.daemon_setup()
        self.add_session("on-l", server=str(self.sockets / "extra"), created=20)
        d.poll()
        # a background Ghostty makes no window unless it is also given a folder
        self.assertEqual(self.calls("open")[0][:4], ["-gna", "Ghostty", str(self.home), "--args"])
        # ls-1 has only an ssh client; EVIL's name is never passed to a terminal; "plain" runs no agent
        self.assertEqual(self.opened(), ["ls-1", "job", "on-l"])
        self.assertEqual(self.calls("open")[0][-5:], ["-e", str(self.bin / "tmux"), "attach-session", "-t", "=ls-1"])
        self.assertIn(str(self.sockets / "extra"), self.calls("open")[2])
        self.assertEqual(self.calls("open")[1][-3:], [f"{self.home}/.local/bin/agent-start", "attach", "job"])
        d.poll()
        al.MacDaemon(d.config).poll()  # a restarted daemon
        self.assertEqual(len(self.opened()), 3)

    def test_daemon_hands_the_focus_back_after_opening_a_window(self):
        d = self.daemon_setup([("mine", "ls", 1)])
        self.state["windows"] = [{"window-id": 7, "app-name": "Terminal", "workspace": "1"}]
        self.state["focused"] = 7
        self.save()
        d.poll()
        self.assertEqual(self.opened(), ["mine"])
        self.assertEqual(json.loads((self.fake / "state.json").read_text())["focused"], 7)

    def focus_setup(self, **state):
        d = self.daemon_setup([("mine", "ls", 1)])
        self.state["windows"] = [{"window-id": 7, "app-name": "Terminal", "workspace": "1"},
                                 {"window-id": 8, "app-name": "Terminal", "workspace": "1"}]
        self.state.update(state, focused=7)
        self.save()
        return d

    def focused(self):
        return json.loads((self.fake / "state.json").read_text())["focused"]

    def test_daemon_hands_the_focus_back_to_a_window_that_appears_late(self):
        d = self.focus_setup(no_window=True)
        d.poll()
        self.state = json.loads((self.fake / "state.json").read_text())
        wid = max(w["window-id"] for w in self.state["windows"]) + 1
        app = next(p for p in self.state["procs"] if p[2].endswith("ghostty"))[0]
        self.change(windows=self.state["windows"] + [{"window-id": wid, "app-name": "Ghostty", "app-pid": app,
                                                      "workspace": "1", "window-title": "agent: mine"}], focused=wid)
        d.poll()
        self.assertEqual(self.focused(), 7)

    def test_daemon_does_not_reuse_a_window_left_behind(self):
        d = self.focus_setup(no_window=True)
        d.poll()  # mine: no window yet, 7 saved
        self.change(focused=8, no_window=False)
        self.add_session("second", "other", 2)
        d.poll()
        self.assertEqual(self.focused(), 8)

    def test_daemon_keeps_the_saved_window_while_another_new_viewer_has_the_focus(self):
        d = self.focus_setup()
        with unittest.mock.patch.object(d, "client_windows", lambda *a: {}):
            d.poll()  # mine has the focus and is not yet known as the viewer
            self.add_session("second", "other", 2)
            d.poll()
        d.poll()
        self.assertEqual(json.loads((self.home / ".local/state/agent-layout/macos.json").read_text())["focus"], {})

    def test_daemon_forgets_the_saved_window_at_a_pause(self):
        d = self.focus_setup(no_window=True)
        d.poll()
        with unittest.mock.patch.object(al, "paused", lambda: True):
            d.poll()
        self.assertEqual(json.loads((self.home / ".local/state/agent-layout/macos.json").read_text())["focus"], {})

    def test_daemon_leaves_a_focus_moved_meanwhile(self):
        d = self.focus_setup()
        with unittest.mock.patch.object(d, "client_windows", lambda *a: {}):
            d.poll()  # the new window is not yet known as the viewer
        self.change(focused=8)
        d.poll()
        self.assertEqual(self.focused(), 8)

    def test_daemon_leaves_a_session_a_terminal_shows_alone(self):
        self.state["servers"]["default"]["clients"].append((501, "ls-1"))
        d = self.daemon_setup()
        d.poll()
        self.assertEqual(self.opened(), ["job"])
        self.state = json.loads((self.fake / "state.json").read_text())
        self.state["servers"]["default"]["clients"] = []  # Daniel closes that terminal: still no new window
        self.save()
        d.poll()
        self.assertEqual(self.opened(), ["job"])

    def test_daemon_excludes_sessions_by_name_and_server(self):
        (self.sockets / "private-server").touch()
        d = self.daemon_setup([("private-notes", "ls", 1), ("mine", "ls", 2)],
                              exclude_sessions=["private-notes", "private-server"])
        self.add_session("0", server=str(self.sockets / "private-server"))
        d.poll()
        self.assertEqual(self.opened(), ["mine"])
        self.assertIn("(excluded)", self.run_main("status")[1])
        self.assertIn("not opened, it is in exclude_sessions", self.run_main("show", "ls")[1])
        al.MacDaemon(dict(d.config, exclude_sessions=[])).poll()  # the setting includes them again
        self.assertEqual(sorted(self.opened()), ["0", "mine", "private-notes"])
        self.assertEqual(al.DEFAULTS["exclude_sessions"], [])

    def test_daemon_keeps_a_closed_window_closed_until_the_session_ends(self):
        d = self.daemon_setup([("a", "ls", 1)])
        d.poll()
        self.change(windows=[])
        self.state["servers"]["default"]["clients"] = []
        self.save()
        d.poll()
        self.assertEqual(self.opened(), ["a"])
        self.state["servers"]["default"]["panes"] = []
        self.save()
        d.poll()
        self.assertEqual(self.mac_state()["seen"], [])
        self.add_session("a", created=50)  # a new session of the same name
        d.poll()
        self.assertEqual(self.opened(), ["a", "a"])

    def test_daemon_remembers_sessions_of_a_server_that_does_not_answer(self):
        d = self.daemon_setup([("a", "ls", 1)])
        d.poll()
        self.change()
        self.state["servers"]["default"].update(hangs=True, clients=[])
        self.save()
        with contextlib.redirect_stderr(io.StringIO()):
            d.poll()
        self.change()
        del self.state["servers"]["default"]["hangs"]
        self.save()
        d.poll()
        self.assertEqual(self.opened(), ["a"])

    def test_daemon_places_each_project_on_its_own_workspace(self):
        d = self.daemon_setup([("a", "ls", 1), ("b", "other", 2), ("c", "ls", 3), ("x", "..", 4)])  # ".." is the home folder: no project
        self.change(windows=[{"window-id": 7, "app-name": "Safari", "app-pid": 7, "workspace": "1"}])
        d.poll()
        # workspace 1 is taken by a window of Daniel's; sessions of no project are one more project
        self.assertEqual(self.windows(), {7: "1", 101: "2", 102: "3", 103: "2", 104: "4"})
        self.assertEqual(self.mac_state()["projects"], {"ls": [2], "other": [3], "agents": [4]})
        self.assertFalse(any("--focus-follows-window" in c for c in self.moves()))
        self.assertFalse(any(c[0] == "workspace" for c in self.calls("aerospace")))
        moved = len(self.moves())
        self.state = json.loads((self.fake / "state.json").read_text())
        self.state["windows"][1]["workspace"] = "9"  # moved by Daniel: it stays
        self.save()
        d.poll()
        self.assertEqual((len(self.moves()), self.windows()[101]), (moved, "9"))
        self.add_session("e", "ls", created=60)
        d.poll()
        self.assertEqual(self.windows()[105], "2")

    def test_daemon_honours_a_pin_and_moves_a_window_already_there_to_the_end(self):
        d = self.daemon_setup([("a", "ls", 1)], projects=[{"name": "ls", "paths": ["~/src/ls"], "workspace": 1}])
        d.poll()  # the fake opens windows on workspace 1
        self.assertEqual([c[-2:] for c in self.moves()], [["101", "agent-layout"], ["101", "1"]])

    def test_daemon_never_stacks_and_gives_a_full_project_another_workspace(self):
        self.widths = [2560]  # three columns of 700
        d = self.daemon_setup([(f"s{i}", "ls", i) for i in range(1, 8)] + [("b", "other", 8)])
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "1", 104: "2", 105: "2", 106: "2", 107: "3",
                                          108: "4"})
        self.assertEqual(self.mac_state()["projects"], {"ls": [1, 2, 3], "other": [4]})
        self.assertFalse([c for c in self.moves() if c[0] != "move-node-to-workspace"])

    def test_daemon_shows_at_most_two_on_a_laptop_and_three_on_a_wide_monitor(self):
        for width, fit in ((1512, 2), (1800, 2), (2560, 3), (5120, 3), (600, 1)):
            self.widths = [width]
            d = self.daemon_setup()
            self.assertEqual(d.columns(al.aerospace_cli(), 2), fit, width)

    def test_daemon_spreads_its_newest_windows_when_the_monitor_narrows(self):
        self.widths = [2560]
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2), ("c", "ls", 3)])
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "1"})
        d.poll()
        moved = len(self.moves())
        self.widths = [1512]  # unplugged
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "2"})
        d.poll()
        self.assertEqual(len(self.moves()), moved + 1)

    def three_abreast(self):
        self.widths = [2560]
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2), ("c", "ls", 3)])
        d.poll()
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "1"})
        return d

    def test_daemon_moves_windows_off_the_earlier_numbered_workspaces(self):
        d = self.daemon_setup([("a", "ls", 1)])
        with unittest.mock.patch.object(d, "move") as move:
            self.assertTrue(d.unstrand("aerospace", [{"window-id": 8, "workspace": "11"},
                                                     {"window-id": 9, "workspace": "3"}]))
        move.assert_called_once_with("aerospace", 8, "A")

    def test_daemon_tries_again_when_the_newest_window_would_not_move(self):
        d = self.three_abreast()
        self.widths = [1512]
        self.change(move_fails=True)
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "1"})
        self.change(move_fails=False)
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "2"})

    def test_spread_gives_up_on_an_unlisted_window_and_leaves_it_where_the_user_put_it(self):
        d = self.three_abreast()
        old_caps = self.mac_state()["caps"]
        self.change()
        windows = self.state["windows"]
        self.change(windows=windows[:2])  # Ghostty still runs, but AeroSpace omits its newest window
        self.widths = [1512]
        for _ in range(d.GIVE_UP - 1):
            d.poll()
            self.assertEqual(self.mac_state()["caps"], old_caps)
        d.poll()
        self.assertEqual(self.mac_state()["caps"], {"1": 2})
        self.assertIn("103", self.mac_state()["apps"])

        windows[2]["workspace"] = "2"
        self.change(windows=windows)
        d.poll()
        self.change()
        self.state["windows"][2]["workspace"] = "1"  # moved back by hand, three on a two-column monitor
        self.save()
        moved = self.moves()
        d.poll()
        self.assertEqual(self.moves(), moved)
        self.assertEqual(self.windows()[103], "1")

    def test_spread_retries_when_the_server_misses_the_poll_that_lost_a_column(self):
        d = self.three_abreast()
        self.widths = [1512]
        self.change()
        self.state["servers"]["default"]["hangs"] = True
        self.save()
        d.poll()
        self.assertEqual(self.windows()[103], "1")
        self.state["servers"]["default"]["hangs"] = False
        self.save()
        d.poll()
        self.assertEqual(self.windows()[103], "2")

    def test_spread_moves_a_healthy_servers_windows_while_another_server_is_silent(self):
        d = self.three_abreast()
        self.widths = [1512]
        self.change()
        sessions, live, _ = al.scan_tmux(d.projects)
        with unittest.mock.patch.object(al, "scan_tmux", return_value=(sessions, live, {"other"})):
            d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "2"})
        self.assertEqual(self.mac_state()["caps"], {"1": 3})

    def test_spread_gives_up_after_twelve_polls_with_a_silent_server(self):
        d = self.three_abreast()
        self.widths = [1512]
        self.change()
        self.state["servers"]["default"]["hangs"] = True
        self.save()
        for _ in range(11):
            d.poll()
            self.assertEqual(self.mac_state()["caps"], {"1": 3})
        d.poll()
        self.assertEqual(self.mac_state()["caps"], {"1": 2})

    def test_spread_retries_a_failed_tmux_client_scan_without_moving_anything(self):
        d = self.three_abreast()
        self.widths = [1512]
        moved = self.moves()
        sessions = al.scan_tmux(d.projects)[0]
        with unittest.mock.patch.object(al, "client_pids", return_value=None):
            self.assertFalse(d.spread(al.aerospace_cli(), sessions, self.mac_state()))
        self.assertEqual(self.moves(), moved)
        self.assertTrue(d.spread(al.aerospace_cli(), sessions, self.mac_state()))
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "2"})

    def test_spread_stops_when_aerospace_cannot_list_windows_after_a_move(self):
        d = self.three_abreast()
        self.widths = [600]  # one column: two windows need to move
        aero = al.aerospace_cli()
        sessions = al.scan_tmux(d.projects)[0]
        state = self.mac_state()
        with unittest.mock.patch.object(d, "windows", side_effect=[d.windows(aero), None]):
            self.assertFalse(d.spread(aero, sessions, state))
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "2"})
        self.assertTrue(d.spread(aero, sessions, state))
        self.assertEqual(self.windows(), {101: "1", 102: "3", 103: "2"})

    def test_spread_leaves_windows_in_place_when_all_agent_workspaces_are_full(self):
        d = self.three_abreast()
        d.config["reserved_workspaces"] = list(range(3, al.last_workspace() + 1))
        self.change()
        self.state["windows"].extend({"window-id": i, "app-name": "Safari", "workspace": "2"} for i in (7, 8))
        self.save()
        self.widths = [1512]
        moved = self.moves()
        d.poll()
        self.assertEqual(self.moves(), moved)
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "1", 7: "2", 8: "2"})

    def test_spread_tries_owned_workspaces_in_numeric_order(self):
        d = self.three_abreast()
        state = self.mac_state()
        state["projects"]["ls"] = [8, 3]
        al.write_state("macos.json", state)
        self.widths = [1512]
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "3"})

    def test_daemon_keeps_its_windows_through_an_empty_list(self):
        d = self.three_abreast()
        self.state = json.loads((self.fake / "state.json").read_text())
        windows = self.state["windows"]
        self.change(windows=[])
        self.widths = [1512]
        d.poll()
        self.assertEqual(sorted(self.mac_state()["apps"]), ["101", "102", "103"])
        self.change(windows=windows)
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "2"})

    def test_daemon_checks_a_workspace_that_changed_monitors(self):
        self.widths = [1512, 2560]
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2), ("c", "ls", 3)])
        self.change(monitors={"1": 2})
        d.poll()
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "1"})
        self.change(monitors={"1": 1})
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "1", 103: "2"})

    def test_spread_ignores_workspaces_appearing_and_only_checks_the_one_that_shrank(self):
        self.widths = [1512, 2560]
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2), ("c", "ls", 3)])
        d.poll()
        self.change()
        self.state["windows"][2]["workspace"] = "1"  # three there by hand
        self.save()
        moved = self.moves()
        for monitors in ({"4": 2}, {}, {"4": 2}, {"4": 1}):
            self.change(monitors=monitors)
            d.poll()
            self.assertEqual(self.moves(), moved)
        self.widths = [1512, 1512]  # only the other display lost a column
        d.poll()
        self.assertEqual(self.moves(), moved)

    def test_spread_gives_up_despite_an_unrelated_workspace_coming_and_going(self):
        d = self.three_abreast()
        d.GIVE_UP = 2
        self.widths = [1512]
        self.change(move_fails=True, monitors={"4": 1})
        d.poll()
        self.change(monitors={})
        d.poll()
        self.change(move_fails=False)
        d.poll()
        self.assertEqual(self.windows()[103], "1")

    def test_spread_starts_over_for_a_different_monitor_change(self):
        d = self.three_abreast()
        d.GIVE_UP = 2
        self.change(move_fails=True)
        for width in (1512, 600):
            self.widths = [width]
            d.poll()
        self.change(move_fails=False)
        d.poll()
        self.assertEqual(self.windows(), {101: "1", 102: "3", 103: "2"})

    def test_daemon_leaves_a_third_window_daniel_moved_there(self):
        self.widths = [1512]
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2), ("c", "ls", 3)])
        d.poll()
        self.state = json.loads((self.fake / "state.json").read_text())
        next(w for w in self.state["windows"] if w["window-id"] == 103)["workspace"] = "1"
        self.save()
        d.poll()
        self.assertEqual(self.windows()[103], "1")

    def test_daemon_waits_for_a_window_and_gives_up(self):
        d = self.daemon_setup([("a", "ls", 1)])
        self.change(no_window=True)
        d.poll()
        self.assertEqual((len(self.opened()), len(self.mac_state()["pending"]), self.moves()), (1, 1, []))
        for _ in range(d.GIVE_UP + 1):  # nor does a list with no window at all
            d.poll()
        self.assertEqual(next(iter(self.mac_state()["pending"].values()))["polls"], 0)
        self.change(windows=[{"window-id": 9, "app-name": "Safari", "app-pid": 9, "workspace": "2"}])
        for _ in range(d.GIVE_UP - 1):
            d.poll()
        self.locked = True  # neither a locked screen nor a silent AeroSpace counts
        d.poll()
        self.locked = False
        self.change(aerospace_down=True)
        d.poll()
        self.change(aerospace_down=False)
        self.assertEqual(next(iter(self.mac_state()["pending"].values()))["polls"], d.GIVE_UP - 1)
        d.poll()
        self.assertEqual((len(self.opened()), self.mac_state()["pending"]), (1, {}))

    def test_pending_manual_attach_in_a_multiwindow_app_never_claims_a_window(self):
        d = self.daemon_setup([("a", "ls", 1)], projects=[{"name": "ls", "paths": ["~/src/ls"], "workspace": 3}])
        d.WAIT = 0
        with unittest.mock.patch.object(al, "open_window", return_value=True):
            d.poll()
        self.change()
        self.state["procs"] += [[800, 1, "ghostty"], [801, 800, "tmux"]]
        self.state["servers"]["default"]["clients"].append([801, "a"])
        self.state["windows"] = [{"app-name": "Ghostty", "app-pid": 800, "window-id": i, "workspace": "8"}
                                 for i in (15, 16)]
        self.save()
        d.poll()
        self.assertEqual((self.moves(), self.mac_state()["apps"]), ([], {}))
        self.change(windows=self.state["windows"][:1])  # even the sole manual window has no viewer title
        d.poll()
        self.assertEqual(self.moves(), [])

    def test_concurrent_viewers_require_one_new_window_of_the_attached_app(self):
        d = self.daemon_setup()
        s = {"key": "k", "socket": None, "name": "a"}
        pending = {"k": al.pending_open([7], "agent: a")}
        procs = {801: {"ppid": 800}, 800: {"ppid": 1}, 901: {"ppid": 900}, 900: {"ppid": 1}}
        windows = [{"app-name": "Ghostty", "app-pid": pid, "window-id": wid, "window-title": "agent: a"}
                   for pid, wid in [(800, 7), (800, 8), (900, 9)]]
        created = pending["k"]["since"]
        with unittest.mock.patch.object(al, "client_pids", return_value={"a": {801: created, 901: created}}):
            self.assertEqual(d.client_windows([s], windows, procs, pending), {})
            self.assertEqual(d.client_windows([s], windows[:2], procs, pending), {})
            self.assertEqual(d.client_windows([s], windows[1:2], procs, pending), {"k": 8})
            with unittest.mock.patch.object(al, "client_pids", return_value={"new": {801: created}}):  # renamed since
                self.assertEqual(d.client_windows([dict(s, name="new")], windows[1:2], procs, pending), {"k": 8})
            pending["k"]["since"] += 1
            self.assertEqual(d.client_windows([s], windows[1:2], procs, pending), {})

    def test_wait_for_viewer_queries_other_servers_only_when_ready(self):
        d = self.daemon_setup()
        s = {"key": "k", "socket": None, "name": "a", "shown": False}
        other = dict(s, key="b", socket="other")
        state = {"pending": {"k": al.pending_open([], "agent: a")}, "focus": {}}
        viewer = {"window-id": 8, "app-pid": 800, "app-name": "Ghostty", "window-title": "agent: a"}
        with (unittest.mock.patch.object(d, "windows", return_value=[viewer]),
              unittest.mock.patch.object(al, "ps_procs", return_value={800: {"ppid": 1}}),
              unittest.mock.patch.object(al, "client_pids", side_effect=[{}, {"a": {800: int(time.time())}}, {}]) as clients,
              unittest.mock.patch.object(d, "give_back"), unittest.mock.patch.object(d, "place", return_value=False)):
            d.try_place("aero", s, [s, other], state)
            self.assertEqual(clients.call_count, 1)
            d.try_place("aero", s, [s, other], state)
            self.assertEqual([c.args[0] for c in clients.call_args_list], [None, None, "other"])

    def test_late_manual_attach_does_not_cancel_an_unlisted_viewer(self):
        now = self.clock()
        d = self.daemon_setup([("a", "ls", 1)], projects=[{"name": "ls", "paths": ["~/src/ls"], "workspace": 3}])
        d.WAIT = 0
        self.change(client_created=int(now[0]) + 5)
        d.poll()
        now[0] += 90
        self.change()
        viewer = self.state["windows"].pop()
        self.state["windows"].append({"window-id": 7, "app-name": "Ghostty", "app-pid": 7000, "workspace": "4"})
        self.state["procs"] += [[7000, 1, "ghostty"], [7001, 7000, "tmux"]]
        self.state["servers"]["default"]["clients"].append([7001, "a", int(now[0])])
        self.save()
        d.poll()
        self.assertEqual([v["polls"] for v in self.mac_state()["pending"].values()], [1])
        self.change(windows=self.state["windows"] + [viewer])
        d.poll()
        self.assertEqual((self.windows(), self.mac_state()["pending"]), ({7: "4", 101: "3"}, {}))

    def test_daemon_leaves_a_new_manual_attach_after_an_aerospace_outage_alone(self):
        now = self.clock()
        d = self.daemon_setup([("a", "ls", 1)])
        with unittest.mock.patch.object(al, "open_window", return_value=True):
            d.poll()  # the viewer never appears
        self.change(aerospace_down=True)
        now[0] += 3600
        d.poll()
        self.change(aerospace_down=False, client_created=int(now[0]),
                    windows=[{"window-id": 7, "app-name": "Ghostty", "app-pid": 7000, "workspace": "4"}])
        self.state["procs"] += [[7000, 1, "ghostty"], [7001, 7000, "tmux"]]
        self.state["servers"]["default"]["clients"].append([7001, "a"])
        self.save()
        d.poll()
        self.assertEqual((self.moves(), self.mac_state()["pending"], self.mac_state()["apps"]), ([], {}, {}))

    def test_show_keeps_another_projects_viewer_pending_until_the_daemon_polls(self):
        now = self.clock()
        d = self.daemon_setup([("a", "ls", 1)], projects=[{"name": "ls", "paths": ["~/src/ls"], "workspace": 3}])
        d.WAIT = 0
        self.change(client_created=int(now[0]) + 60)
        d.poll()
        now[0] += 300
        self.add_session("b", "other", 2)
        with unittest.mock.patch.object(al, "daemon_running", return_value=True):
            self.run_main("show", "other")
        d.poll()
        self.assertEqual(self.windows()[101], "3")

    def test_daemon_places_a_viewer_after_more_than_a_minute_locked(self):
        now = self.clock()
        d = self.daemon_setup([("a", "ls", 1)], projects=[{"name": "ls", "paths": ["~/src/ls"], "workspace": 3}])
        d.WAIT = 0
        d.poll()
        self.locked = True
        d.poll()
        now[0] += 300
        self.locked = False
        d.poll()
        d.poll()
        self.assertEqual((self.opened(), self.windows(), self.mac_state()["pending"]), (["a"], {101: "3"}, {}))

    def test_daemon_opens_nothing_while_the_screen_is_locked(self):
        d = self.daemon_setup([("a", "ls", 1)])
        self.locked = True
        d.poll()
        self.assertEqual((self.opened(), self.calls("aerospace")), ([], []))
        self.locked = False
        d.poll()
        d.poll()
        self.assertEqual((self.opened(), self.windows(), self.mac_state()["pending"]), (["a"], {101: "1"}, {}))

    def test_daemon_counts_other_windows_as_columns(self):
        self.widths = [1400]  # two columns
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2)])
        d.poll()
        self.state = json.loads((self.fake / "state.json").read_text())
        self.state["windows"].append({"window-id": 9, "app-name": "Safari", "app-pid": 9, "workspace": "1"})
        self.save()
        self.add_session("c", created=3)
        self.add_session("e", created=4)
        d.poll()
        self.assertEqual(self.opened(), ["a", "b", "c", "e"])
        self.assertFalse([c for c in self.moves() if c[0] != "move-node-to-workspace"])
        self.assertEqual(self.windows(), {9: "1", 101: "1", 102: "1", 103: "2", 104: "2"})

    def test_daemon_does_not_take_a_reused_window_id_for_its_own(self):
        self.widths = [1400]  # two columns
        d = self.daemon_setup([("a", "ls", 1)])
        d.poll()
        # after a reboot a window of Daniel's has the id the daemon's had
        self.change(windows=[{"window-id": 101, "app-name": "Safari", "app-pid": 9, "workspace": "1"}])
        self.add_session("b", created=2)
        self.add_session("c", created=3)
        d.poll()
        self.assertEqual(self.opened(), ["a", "b", "c"])
        self.assertFalse([c for c in self.moves() if c[0] != "move-node-to-workspace"])
        self.assertEqual((self.windows()[102], self.windows()[103]), ("1", "2"))
        self.assertEqual(sorted(self.mac_state()["apps"]), ["102", "103"])

    def test_daemon_keeps_its_state_while_tmux_is_missing(self):
        d = self.daemon_setup([("a", "ls", 1)])
        d.poll()
        before = self.mac_state()
        (self.bin / "tmux").rename(self.bin / "tmux.gone")
        d.poll()
        d.poll()
        self.assertEqual(self.mac_state(), before)
        self.assertEqual((al.STATE_DIR / "agent-layout.log").read_text().count("cannot be run"), 1)
        (self.bin / "tmux.gone").rename(self.bin / "tmux")
        d.poll()
        self.assertEqual(self.opened(), ["a"])

    def test_daemon_knows_a_renamed_session(self):
        d = self.daemon_setup([("a", "ls", 1)])
        d.poll()
        self.state = json.loads((self.fake / "state.json").read_text())
        self.state["servers"]["default"]["panes"][0][3] = "renamed"
        self.state["servers"]["default"]["clients"] = []
        self.save()
        d.poll()
        self.assertEqual(self.opened(), ["a"])

    def test_daemon_brings_a_window_back_from_the_passing_workspace(self):
        pinned = [{"name": "ls", "paths": ["~/src/ls"], "workspace": 1}]  # where the fake opens: two moves
        d = self.daemon_setup([("a", "ls", 1)], projects=pinned)
        self.change(fail_moves={"1": 1})  # once: moved back at once
        d.poll()
        self.assertEqual((self.windows(), self.mac_state()["pending"]), ({101: "1"}, {}))
        self.add_session("b", created=2)
        self.change(fail_moves={"1": 1000})
        d.poll()
        self.assertEqual(self.windows()[102], "agent-layout")
        self.assertEqual(self.mac_state()["hop"], {"102": "1"})
        self.change(fail_moves={})
        windows = self.state["windows"]
        self.change(windows=[])
        d.poll()
        self.assertEqual(self.mac_state()["hop"], {"102": "1"})
        self.change(windows=windows)
        self.state["servers"]["default"]["panes"] = []  # the session ends and the daemon is paused
        self.save()
        self.assertEqual(self.run_main("pause")[0], 0)
        d.poll()
        self.assertEqual((self.windows()[102], self.mac_state()["hop"]), ("1", {}))

    def test_daemon_does_not_ask_again_after_an_open_that_timed_out(self):
        d = self.daemon_setup([("a", "ls", 1)])
        run = subprocess.run

        def slow(cmd, **kw):
            if cmd[0] == "open":
                raise subprocess.TimeoutExpired(cmd, 30)
            return run(cmd, **kw)
        with unittest.mock.patch.object(al.subprocess, "run", slow):
            self.assertIsNone(al.open_window("ghostty", "t", ["true"]))
            d.poll()
        d.poll()
        self.assertEqual((self.opened(), len(self.mac_state()["seen"]), len(self.mac_state()["pending"])), ([], 1, 1))

    def test_daemon_looks_at_a_session_again_just_before_opening(self):
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2)])
        self.change(ended=["a"])
        d.poll()
        self.assertEqual(self.opened(), ["b"])
        self.assertEqual(len(self.mac_state()["seen"]), 1)

    def test_daemon_leaves_a_client_ps_does_not_list_for_the_next_poll(self):
        d = self.daemon_setup([("a", "ls", 1)])
        self.state["servers"]["default"]["clients"].append((4242, "a"))
        self.save()
        d.poll()
        self.assertEqual((self.opened(), self.mac_state()["seen"]), ([], []))
        self.change()
        self.state["servers"]["default"]["clients"] = []
        self.save()
        d.poll()
        self.assertEqual(self.opened(), ["a"])

    def test_no_git_in_folders_macos_guards(self):
        projects = al.Projects({"projects": [{"name": "notes", "paths": ["~/Documents/notes"]}]}, home=self.home)
        with unittest.mock.patch.object(al.subprocess, "run", side_effect=AssertionError("git ran")):
            for folder in ("Documents", "Desktop", "Downloads"):
                self.assertEqual(projects.root_of(f"{self.home}/{folder}/x"), (None, None))
            self.assertEqual(projects.root_of("/Volumes/disk/x"), (None, None))
            self.assertEqual(projects.root_of(f"{self.home}/Documents/notes/x")[0], "notes")

    def test_a_failing_tmux_server_is_printed_once(self):
        self.state["servers"]["default"]["hangs"] = True
        self.save()
        al._TMUX_FAILED.clear()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNone(al.tmux_read(None, "list-panes"))
            self.assertIsNone(al.tmux_read(None, "list-panes"))
        self.assertEqual(err.getvalue().count("lost server"), 1)

    def test_daemon_retries_a_failed_open_a_few_times(self):
        d = self.daemon_setup([("a", "ls", 1)])
        self.change(open_fails=True)
        for _ in range(5):
            d.poll()
        self.assertEqual(len(self.opened()), d.MAX_TRIES)

    def test_daemon_does_nothing_paused_off_or_without_aerospace(self):
        d = self.daemon_setup([("a", "ls", 1)])
        self.assertEqual(self.run_main("pause")[0], 0)
        d.poll()
        self.assertEqual(self.opened(), [])
        self.assertIn("daemon: paused", self.run_main("status")[1])
        self.run_main("resume")
        self.change(aerospace_down=True)
        d.poll()
        d.poll()
        self.assertEqual(self.opened(), [])
        self.assertEqual((al.STATE_DIR / "agent-layout.log").read_text().count("does not answer"), 1)
        self.change(aerospace_down=False)
        al.MacDaemon(dict(d.config, open_started=False)).poll()
        al.MacDaemon(dict(d.config, terminal="terminal")).poll()
        self.assertEqual(self.opened(), [])
        d.poll()
        self.assertEqual(self.opened(), ["a"])

    # ---- reserved workspaces, sharing, reopening

    def close_window(self, wid):
        """Daniel closes a viewer: its window and its tmux client are gone."""
        self.change()
        self.state["windows"] = [w for w in self.state["windows"] if w["window-id"] != wid]
        for server in self.state["servers"].values():
            server["clients"] = [c for c in server["clients"] if c[0] != wid * 1000 + 2]
        self.save()

    def clock(self):
        now = [1_000_000.0]
        launch = al.open_window

        def timed_open(*args, **kwargs):
            self.change(fake_time=int(now[0]))
            return launch(*args, **kwargs)
        opening = unittest.mock.patch.object(al, "open_window", timed_open)
        opening.start()
        self.addCleanup(opening.stop)
        patch = unittest.mock.patch.object(al.time, "time", lambda: now[0])
        patch.start()
        self.addCleanup(patch.stop)
        return now

    def test_macos_keeps_workspace_1_and_reopens_by_default(self):
        self.config({"projects": [{"name": "ls", "workspace": 1}]})
        config = al.load_config(self.home / ".config/agent-layout/config.json")
        self.assertEqual((config["reserved_workspaces"], config["reopen_closed"]), ([1], True))
        self.assertNotIn("workspace", config["projects"][0])  # the reservation wins over the pin
        for bad in ({"reserved_workspaces": list(range(1, 24))}, {"reserved_workspaces": [0]},
                    {"reserved_workspaces": [24]}, {"projects": [{"name": "a", "workspace": 24}]},
                    {"reserved_workspaces": 1}, {"reopen_closed": "yes"}):
            self.config(bad)
            self.assertEqual(self.run_main("check-config")[0], 2, bad)
        with unittest.mock.patch.object(al, "MACOS", False):
            self.assertEqual(al.load_config(self.home / "absent.json")["reserved_workspaces"], [1])

    def test_daemon_never_uses_a_reserved_workspace(self):
        d = self.daemon_setup([("a", "ls", 1)], reserved_workspaces=[1],
                              projects=[{"name": "ls", "paths": ["~/src/ls"], "workspace": 1}])
        al.write_state("macos.json", {"projects": {"ls": 1}})  # assigned before the reservation
        d.poll()
        self.assertEqual((self.windows(), self.mac_state()["projects"]), ({101: "2"}, {"ls": [2]}))

    def test_reserved_viewer_requires_a_unique_window_across_workspaces(self):
        d = self.daemon_setup([("a", "ls", 1)], reserved_workspaces=[1])
        d.poll()
        self.change()
        viewer = self.state["windows"][0]
        viewer["workspace"] = "1"
        self.state["windows"].append({**viewer, "window-id": 102, "workspace": "3", "window-title": "shell"})
        self.save()
        moves = len(self.moves())
        d.poll()
        self.assertEqual(len(self.moves()), moves)
        self.change(windows=[viewer])
        d.poll()
        self.assertEqual((len(self.moves()), self.windows()), (moves + 1, {101: "2"}))

    def test_reserved_viewer_is_rechecked_on_the_list_it_is_moved_from(self):
        d = self.daemon_setup()
        s = {"key": "k", "socket": None, "name": "a", "project": None, "shown": True}
        viewer = {"window-id": 101, "app-pid": 800, "app-name": "Ghostty", "window-title": "agent: a", "workspace": "1"}
        joined = dict(viewer, **{"window-id": 102, "window-title": "shell", "workspace": "3"})
        with (unittest.mock.patch.object(d, "windows", side_effect=[[viewer], [viewer, joined]]),
              unittest.mock.patch.object(al, "ps_procs", return_value={801: {"ppid": 800}, 800: {"ppid": 1}}),
              unittest.mock.patch.object(al, "client_pids", return_value={"a": {801: 0}}),
              unittest.mock.patch.object(al, "placed_windows", return_value=set()),
              unittest.mock.patch.object(al, "excluded", return_value=False),
              unittest.mock.patch.object(d, "place") as place):
            d.config["reserved_workspaces"] = [1]
            d.clear_reserved("aero", [s], {"pending": {}})
        place.assert_not_called()

    def test_reserved_viewer_the_user_moved_is_left_alone(self):
        d = self.daemon_setup()
        s = {"key": "k", "socket": None, "name": "a", "project": None, "shown": True}
        viewer = {"window-id": 101, "app-pid": 800, "app-name": "Ghostty", "window-title": "agent: a", "workspace": "1"}
        with (unittest.mock.patch.object(d, "windows", side_effect=[[viewer], [dict(viewer, workspace="8")]]),
              unittest.mock.patch.object(al, "ps_procs", return_value={801: {"ppid": 800}, 800: {"ppid": 1}}),
              unittest.mock.patch.object(al, "client_pids", return_value={"a": {801: 0}}),
              unittest.mock.patch.object(al, "placed_windows", return_value=set()),
              unittest.mock.patch.object(al, "excluded", return_value=False),
              unittest.mock.patch.object(d, "place") as place):
            d.config["reserved_workspaces"] = [1]
            d.clear_reserved("aero", [s], {"pending": {}})
        place.assert_not_called()

    def test_spread_identifies_viewers_again_after_each_move(self):
        d = self.daemon_setup()
        sessions = [{"key": k, "name": k, "created": n} for n, k in enumerate(("old", "new"))]
        windows = [{"window-id": wid, "app-pid": wid, "workspace": "3"} for wid in (101, 102, 103)]
        with (unittest.mock.patch.object(d, "windows", return_value=windows),
              unittest.mock.patch.object(al, "ps_procs", return_value={1: {"ppid": 0}}),
              unittest.mock.patch.object(d, "client_windows", side_effect=[{"new": 102, "old": 101}, {}]),
              unittest.mock.patch.object(al, "placed_windows", return_value={101, 102}),
              unittest.mock.patch.object(d, "columns", return_value=1),
              unittest.mock.patch.object(d, "place", return_value=True) as place):
            d.spread("aero", sessions, {"apps": {}})
        self.assertEqual([c.args[2] for c in place.call_args_list], [102])

    def test_daemon_gives_up_per_window_on_a_reserved_workspace(self):
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2)], reserved_workspaces=[1])
        d.GIVE_UP = 2
        d.poll()
        self.change(fail_moves={"2": 5})
        self.state["windows"][0]["workspace"] = "1"
        self.save()
        moved = len(self.moves())
        with unittest.mock.patch.object(al, "log") as log:
            d.poll()
            d.poll()
            self.change()
            self.state["windows"][1]["workspace"] = "1"
            self.save()
            d.poll()
            self.assertEqual(len(self.moves()), moved + 3)
            self.assertEqual(sum("off a reserved workspace" in c.args[0] for c in log.call_args_list), 1)

    def test_reserved_move_limit_survives_an_omission_but_not_id_reuse(self):
        d = self.daemon_setup([("a", "ls", 1)], reserved_workspaces=[1])
        d.GIVE_UP = 1
        d.poll()
        self.change(fail_moves={"2": 1})
        self.state["windows"][0]["workspace"] = "1"
        self.save()
        d.poll()
        self.change()
        windows = self.state["windows"]
        self.change(windows=[])
        d.poll()
        self.change(windows=windows)
        d.poll()
        self.assertEqual(self.windows()[101], "1")
        windows[0]["app-pid"] = 7000
        self.change(windows=windows)
        self.state["procs"] += [[7000, 1, "ghostty"], [7001, 7000, "tmux"]]
        self.state["servers"]["default"]["clients"] = [[7001, "a"]]
        self.save()
        d.poll()
        self.assertEqual(self.windows()[101], "2")

    def test_daemon_moves_only_its_viewers_off_a_reserved_workspace(self):
        d = self.daemon_setup([("a", "ls", 1), ("mine", "ls", 2)], reserved_workspaces=[1])
        self.state["procs"] += [[800, 1, "/Applications/Ghostty.app/Contents/MacOS/ghostty"], [801, 800, "tmux"]]
        self.state["servers"]["default"]["clients"].append([801, "mine"])  # a terminal of Daniel's on a session
        self.state["windows"] = [{"window-id": 7, "app-name": "Ghostty", "app-pid": 800, "workspace": "1",
                                  "window-title": "zsh"},
                                 {"window-id": 8, "app-name": "Safari", "app-pid": 8, "workspace": "1",
                                  "window-title": "agent: a"}]
        self.save()
        d.poll()
        self.assertEqual(self.windows(), {7: "1", 8: "1", 101: "2"})
        self.change()
        self.state["windows"][-1]["workspace"] = "1"  # our viewer, moved there by Daniel
        self.save()
        d.poll()
        self.assertEqual(self.windows(), {7: "1", 8: "1", 101: "2"})
        self.change()
        self.state["windows"][-1]["workspace"] = "1"
        self.save()
        (self.home / ".local/state/agent-layout/macos.json").unlink()  # state lost: the title still says it is ours
        d.poll()
        self.assertEqual((self.windows()[7], self.windows()[8], self.windows()[101]), ("1", "1", "2"))

    def test_daemon_shares_the_workspace_with_the_fewest_agents(self):
        d = self.daemon_setup([("a", "ls", 1), ("b", "ls", 2), ("c", "other", 3), ("e", "..", 4)],
                              reserved_workspaces=[1, *range(4, al.last_workspace() + 1)])
        d.poll()
        # ls takes 2 and other 3; the agent-start project has none left and shares 3, which holds fewer agents
        self.assertEqual(self.windows(), {101: "2", 102: "2", 103: "3", 104: "3"})
        self.assertEqual(self.mac_state()["projects"], {"ls": [2], "other": [3], "agents": [3]})
        self.add_session("f", "other", created=5)
        d.poll()  # the shared projects keep their numbers, and nothing placed moves again
        self.assertEqual(self.windows(), {101: "2", 102: "2", 103: "3", 104: "3", 105: "3"})

    def test_daemon_uses_workspaces_past_10_before_sharing(self):
        d = self.daemon_setup([("a", "ls", 1), ("b", "other", 2)], reserved_workspaces=[1, *range(2, 11)],
                              projects=[{"name": "ls", "paths": ["~/src/ls"], "workspace": 20}])
        d.poll()
        self.assertEqual(self.windows(), {101: "U", 102: "A"})  # 20 and 11

    def test_daemon_reopens_a_closed_viewer_and_leaves_the_others_where_they_are(self):
        now = self.clock()
        d = self.daemon_setup([("a", "ls", 1), ("b", "other", 2)], reserved_workspaces=[1], reopen_closed=True)
        d.poll()
        self.change()
        self.state["windows"][1]["workspace"] = "9"  # moved by Daniel
        self.save()
        moved = len(self.moves())
        now[0] += 100
        d.poll()
        self.assertEqual((len(self.opened()), len(self.moves())), (2, moved))
        self.close_window(101)
        d.poll()
        self.assertEqual(self.opened(), ["a", "b", "a"])
        self.assertEqual(self.windows(), {102: "9", 103: "2"})

    def test_daemon_does_not_reopen_excluded_paused_or_locked(self):
        d = self.daemon_setup([("a", "ls", 1)], reopen_closed=True)
        d.poll()
        self.close_window(101)
        al.MacDaemon(dict(d.config, exclude_sessions=["a"])).poll()
        self.run_main("pause")
        d.poll()
        self.run_main("resume")
        self.locked = True
        d.poll()
        self.assertEqual(self.opened(), ["a"])

    def test_a_passing_client_does_not_clear_the_open_count(self):
        now = self.clock()
        d = self.daemon_setup(reopen_closed=True)
        state = {"opened": {"k": [2, now[0]]}, "pending": {}, "seen": []}
        shown = {"key": "k", "shown": True}
        d.wants_window(shown, state)
        d.wants_window({"key": "k", "shown": False, "panes": []}, {"opened": {}, "pending": {}, "seen": []})
        now[0] += d.STABLE
        d.wants_window(shown, state)  # seen again only now: not STABLE yet
        self.assertIn("k", state["opened"])
        now[0] += d.STABLE
        d.wants_window(shown, state)
        self.assertNotIn("k", state["opened"])

    def test_a_gap_without_the_agent_starts_the_stable_wait_again(self):
        now = self.clock()
        d = self.daemon_setup([("a", "ls", 1)], reopen_closed=True)
        d.poll()
        d.poll()  # seen on screen
        key = next(iter(d.since))
        with unittest.mock.patch.object(al, "topmost_agent", return_value=None):
            now[0] += d.STABLE
            d.poll()
        self.assertNotIn(key, d.since)

    def test_a_viewer_is_given_up_on_while_no_window_is_listed_at_all(self):
        self.clock()
        d = self.daemon_setup([("a", "ls", 1)], reopen_closed=True)
        self.change(no_window=True, windows=[])
        with unittest.mock.patch.object(al.time, "sleep"):
            for _ in range(d.GIVE_UP + 2):
                d.poll()
                self.change()
                self.state["servers"]["default"]["clients"] = []
                self.save()
        saved = json.loads((self.home / ".local/state/agent-layout/macos.json").read_text())
        self.assertEqual((self.opened(), saved["pending"]), (["a"], {}))

    def test_daemon_backs_off_and_gives_up_on_a_viewer_that_never_stays(self):
        now = self.clock()
        for failure in ("no_window", "open_fails"):
            with self.subTest(failure):
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                (self.home / ".local/state/agent-layout/macos.json").unlink(missing_ok=True)
                d = self.daemon_setup([("a", "ls", 1)], reopen_closed=True)
                self.change(**{failure: True})
                if failure == "no_window":  # the window never shows and the client never attaches
                    self.change(windows=[{"window-id": 9, "app-name": "Safari", "app-pid": 9, "workspace": "2"}])
                times = []
                with unittest.mock.patch.dict(os.environ, {}), unittest.mock.patch.object(
                        d, "client_windows", return_value={}), \
                        unittest.mock.patch.object(al, "ps_procs", return_value=al.ps_procs()), \
                        unittest.mock.patch.object(al.time, "sleep"):  # the clock is faked: no real waits
                    for _ in range(60):  # 50 minutes of polls, coarse: each starts fake tools
                        before = len(self.calls("open"))
                        if failure == "no_window":
                            self.change()
                            self.state["servers"]["default"]["clients"] = []
                            self.save()
                        d.poll()
                        if len(self.calls("open")) > before:
                            times.append(now[0])
                        now[0] += 50
                gaps = [b - a for a, b in zip(times, times[1:])]
                self.assertEqual(len(times), d.MAX_OPENS, gaps)
                self.assertTrue(all(g >= d.BACKOFF * 2 ** i for i, g in enumerate(gaps)), gaps)

    def test_daemon_starts_over_once_a_terminal_has_shown_the_session(self):
        now = self.clock()
        d = self.daemon_setup([("a", "ls", 1)], reopen_closed=True)
        for n in range(d.MAX_OPENS + 2):  # closed by hand each time, after a while on screen
            d.poll()
            d.poll()  # first seen on screen
            now[0] += d.STABLE
            d.poll()
            self.close_window(101 + n)
        self.assertEqual(len(self.opened()), d.MAX_OPENS + 2)

    def test_exclude_sessions_must_be_a_list_of_names(self):
        self.config({"exclude_sessions": "private-notes"})
        self.assertEqual(self.run_main("check-config")[0], 2)

    def test_no_config_means_terminal_app_on_macos(self):
        self.assertEqual(al.load_config(self.home / "absent.json")["terminal"], "terminal")

    def config(self, data):
        (self.home / ".config/agent-layout/config.json").write_text(json.dumps(data))

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = al.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def calls(self, name):
        path = self.fake / "calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [c[1:] for c in map(json.loads, lines) if c[0] == name]

    def test_status_lists_agent_sessions_by_project(self):
        rc, out, err = self.run_main("status")
        self.assertEqual((rc, err), (0, ""))
        daemon, *lines = out.splitlines()
        self.assertEqual(daemon, "daemon: not running")
        self.assertEqual(len(lines), 3, out)  # "plain" runs no agent
        self.assertRegex(lines[0], r"^ls +job +\(agent-start\)$")
        self.assertRegex(lines[1], r"^ls +busy +ls-1$")  # the native build's versions path is claude
        self.assertIn("touch", lines[2])

    def test_a_missing_agent_start_server_is_quiet(self):
        (self.home / ".local/state/agent-start/tmux.sock").unlink()
        rc, out, err = self.run_main("status")
        self.assertEqual((rc, err), (0, ""))
        self.assertNotIn("job", out)
        self.assertFalse([c for c in self.calls("tmux") if c[0] == "-S"])
        (self.home / ".local/state/agent-start/tmux.sock").touch()  # a socket the server left behind
        del self.state["servers"][str(self.home / ".local/state/agent-start/tmux.sock")]
        self.save()
        self.assertEqual(self.run_main("status")[2], "")

    def test_show_opens_terminal_windows_on_the_pinned_workspace(self):
        rc, out, err = self.run_main("show", "ls")
        self.assertEqual(rc, 1)  # the odd name is not opened
        osa = self.calls("osascript")
        self.assertEqual(len(osa), 2)
        tmux = str(self.bin / "tmux")
        self.assertEqual(osa[0][-2:], [r"printf '\033]0;%s\007' 'agent: ls-1'; " + f"exec {tmux} attach-session -t '=ls-1'", "agent: ls-1"])
        self.assertEqual(osa[1][-2:], [r"printf '\033]0;%s\007' 'agent: job'; " + f"exec {self.home}/.local/bin/agent-start attach job", "agent: job"])
        for call in osa:  # the script itself is fixed: names only ever arrive as arguments
            self.assertEqual(call[:2], ["-e", "on run argv"])
            self.assertFalse(any("ls-1" in x or "job" in x for x in call[:-2]))
        self.assertFalse(any("touch" in x for c in osa for x in c))
        self.assertEqual([c for c in self.calls("aerospace") if c[0] == "move-node-to-workspace"],
                         [["move-node-to-workspace", "--window-id", "101", "3"],
                          ["move-node-to-workspace", "--window-id", "102", "3"]])
        self.assertIn("ls-1: opened in Terminal, on workspace 3", out)
        self.assertIn("characters agent-layout does not pass", out)

    def test_show_says_when_aerospace_could_not_place_the_window(self):
        self.state["move_fails"] = True
        self.save()
        out = self.run_main("show", "ls")[1]
        self.assertIn("ls-1: opened in Terminal (AeroSpace did not move it to workspace 3)", out)
        self.assertNotIn(", on workspace", out)
        del self.state["move_fails"]
        self.save()
        (self.bin / "aerospace").write_text("#!/bin/sh\nexit 1\n")  # AeroSpace not answering at all
        out = self.run_main("show", "ls")[1]
        self.assertIn("ls-1: opened in Terminal (not moved: AeroSpace did not answer)", out)
        (self.bin / "aerospace").unlink()
        self.assertIn("(not moved: AeroSpace not found)", self.run_main("show", "ls")[1])

    def test_show_goes_on_when_aerospace_hangs_on_a_move(self):
        real = al.subprocess.run

        def run(argv, **kw):
            if "move-node-to-workspace" in argv:
                raise al.subprocess.TimeoutExpired(argv, kw.get("timeout"))
            return real(argv, **kw)
        with unittest.mock.patch.object(al.subprocess, "run", run):
            out = self.run_main("show", "ls")[1]
        for name in ("ls-1", "job"):
            self.assertIn(f"{name}: opened in Terminal (AeroSpace did not move it to workspace 3)", out)

    def test_linux_and_mac_use_different_state_locks(self):
        with al.state_lock():
            self.assertTrue((al.STATE_DIR / "state.lock").exists())
        with al.mac_state_lock():
            self.assertTrue((al.STATE_DIR / "macos.lock").exists())

    def test_pending_show_leaves_a_later_attach_in_an_existing_window_alone(self):
        d = self.daemon_setup([("a", "ls", 1)])
        self.change(windows=[{"window-id": 7, "app-name": "Ghostty", "app-pid": 7000, "workspace": "4"}])
        self.state["procs"] += [[7000, 1, "ghostty"], [7001, 7000, "tmux"]]
        self.save()
        with unittest.mock.patch.object(al, "open_window", return_value=True):
            self.run_main("show", "ls")
        self.state["servers"]["default"]["clients"].append([7001, "a"])
        self.save()
        d.poll()
        self.assertEqual((self.moves(), self.mac_state()["apps"]), ([], {}))

    def test_show_without_a_window_list_blocks_a_second_open_but_never_claims_a_window(self):
        now = self.clock()
        d = self.daemon_setup([("a", "ls", 1)])
        with unittest.mock.patch.object(al, "aerospace_windows", return_value=None):
            self.run_main("show", "ls")
        self.change()
        clients = self.state["servers"]["default"]["clients"]
        self.state["servers"]["default"]["clients"] = []
        self.save()
        self.run_main("show", "ls")
        self.assertEqual(self.opened(), ["a"])
        self.assertEqual(self.mac_state()["seen"], list(self.mac_state()["pending"]))
        self.state["servers"]["default"]["clients"] = clients
        self.save()
        d.poll()
        now[0] += 61
        d.poll()
        self.assertEqual((self.moves(), self.mac_state()["pending"]), ([], {}))

    def test_show_reports_not_moved_when_the_lock_wait_outlasts_the_deadline(self):
        now = self.clock()
        self.daemon_setup([("a", "ls", 1)])

        def wait(_):
            now[0] += 61

        with layout_sleep(wait):
            out = self.run_main("show", "ls")[1]
        self.assertIn("opened in Ghostty (not moved", out)
        self.assertEqual(self.moves(), [])

    def test_show_recognizes_a_poll_that_placed_its_window_while_it_waited(self):
        d = self.daemon_setup([("a", "ls", 1)])
        with layout_sleep(lambda _: d.poll()):
            out = self.run_main("show", "ls")[1]
        self.assertIn("a: opened in Ghostty\n", out)
        self.assertEqual(len(self.mac_state()["apps"]), 1)

    def test_show_retries_after_a_pending_open_expires_without_polls(self):
        now = self.clock()
        self.daemon_setup([("a", "ls", 1)], open_started=False)
        with unittest.mock.patch.object(al, "open_window", return_value=True) as opened:
            self.run_main("show", "ls")
            self.run_main("show", "ls")
            self.assertEqual(opened.call_count, 1)
            now[0] += 120
            self.run_main("show", "ls")
            self.assertEqual(opened.call_count, 2)

    def test_show_keeps_the_daemon_from_opening_again_before_attach(self):
        d = self.daemon_setup([("a", "ls", 1)], reopen_closed=True)
        d.WAIT = 0
        with unittest.mock.patch.object(al, "open_window", return_value=True) as opened:
            self.run_main("show", "ls")
            d.poll()
            self.assertEqual(opened.call_count, 1)
        self.assertEqual(self.mac_state()["seen"], list(self.mac_state()["pending"]))

    def test_show_reads_windows_and_opens_under_the_mac_lock(self):
        self.daemon_setup([("a", "ls", 1)])
        real = al.subprocess.run

        def run(argv, **kw):
            if Path(argv[0]).name == "open" or "list-windows" in argv:
                with open(al.STATE_DIR / "macos.lock", "a") as f, self.assertRaises(BlockingIOError):
                    al.fcntl.flock(f, al.fcntl.LOCK_EX | al.fcntl.LOCK_NB)
            return real(argv, **kw)
        al.STATE_DIR.mkdir(exist_ok=True)
        with unittest.mock.patch.object(al.subprocess, "run", run):
            self.assertEqual(self.run_main("show", "ls")[0], 0)

    def test_show_waits_for_attach_even_when_the_window_title_is_visible(self):
        d = self.daemon_setup([("a", "ls", 1)], reopen_closed=True)
        real = al.open_window

        def delayed(*args):
            opened = real(*args)
            self.change()
            self.state["servers"]["default"]["clients"] = []
            self.save()
            return opened
        with unittest.mock.patch.object(al, "open_window", delayed):
            self.run_main("show", "ls")
        d.poll()
        self.assertEqual(self.opened(), ["a"])

    def test_daemon_recognizes_the_window_show_placed_on_poll_and_spread(self):
        d = self.daemon_setup([("a", "ls", 1)])
        rc, out, err = self.run_main("show", "ls")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.windows(), {101: "1"})
        self.change()
        apps = {"101": self.state["windows"][0]["app-pid"]}
        self.assertEqual(self.mac_state()["apps"], apps)
        moved = self.moves()
        d.poll()
        self.assertEqual(self.mac_state()["apps"], apps)
        self.assertTrue(d.spread(al.aerospace_cli(), al.scan_tmux(d.projects)[0], self.mac_state()))
        self.assertEqual(self.opened(), ["a"])
        self.assertEqual(self.moves(), moved)

    def test_show_again_does_not_duplicate_a_local_window(self):
        self.state["servers"]["default"]["clients"].append((501, "ls-1"))
        self.save()
        rc, out, _ = self.run_main("show", "ls")
        self.assertIn("ls-1: already open in a terminal", out)
        self.assertEqual([c[-1] for c in self.calls("osascript")], ["agent: job"])

    def test_ghostty_gets_argv_and_one_window(self):
        self.config({"projects": [{"name": "ls", "paths": ["~/src/ls"]}], "terminal": "ghostty"})
        self.run_main("show", "ls")
        self.assertEqual(self.calls("open")[0], ["-na", "Ghostty", "--args", "--title=agent: ls-1",
                                                 "--quit-after-last-window-closed=true", "--window-save-state=never", "-e",
                                                 str(self.bin / "tmux"), "attach-session", "-t", "=ls-1"])

    def test_unknown_project_and_terminals_per_platform(self):
        rc, _, err = self.run_main("show", "nope")
        self.assertEqual(rc, 1)
        self.assertIn("no tmux session runs an agent of nope", err)
        for terminal, ok in (("terminal", True), ("ghostty", True), ("alacritty", True), ("foot", False)):
            self.config({"terminal": terminal})
            self.assertEqual(self.run_main("check-config")[0], 0 if ok else 2, terminal)
        with unittest.mock.patch.object(al, "MACOS", False), self.assertRaises(ValueError):
            ConfigTests().load({"terminal": "terminal"})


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
        # as the sway template: windows agent-layout opens never take the keyboard
        config.write_text("output HEADLESS-1 resolution 1600x900\ndefault_border normal 2\n"
                          'no_focus [title="^agent: "]\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SWAYSOCK", "I3SOCK", "WAYLAND", "DISPLAY", "TMUX"))}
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
        self.config = dict(al.DEFAULTS, terminal="foot", open_shells=False, open_started=False, reserved_workspaces=[])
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

    def front(self, ws):
        """The window in front of the first tab group on a workspace (the head of its focus order)."""
        for o in self.msg("-t", "get_tree")["nodes"]:
            for w in o["nodes"]:
                if w["name"] == ws:
                    group = next(c for c in w["nodes"] if c.get("layout") == "tabbed")
                    return group["focus"][0]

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
        self.assertEqual(self.shape()["1:alpha"], ["A1", ("splitv", ["A2", "A3", "A4"])])

    def test_stacking_never_nests_into_the_tab_group_and_never_hides_an_agent(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.window("plain")
        self.window("A2", "alpha")
        self.layout.tidy()
        self.msg("workspace number 4")
        for name in ("A3", "A4"):
            self.layout.place_agent(self.window(name, "alpha"), follow=False)
        # the tab group stays a column of its own; the later agents stack in the plain column, two levels at most
        self.assertEqual(self.shape()["1:alpha"], [("tabbed", ["A1", "plain"]), ("splitv", ["A2", "A3", "A4"])])
        self.msg(f"[con_id={self.find('A4')}] kill")
        time.sleep(0.5)
        self.layout.place_agent(self.window("A5", "alpha"), follow=False)
        self.assertEqual(self.shape()["1:alpha"], [("tabbed", ["A1", "plain"]), ("splitv", ["A2", "A3", "A5"])])

    def test_a_terminal_opened_by_hand_stays_where_the_window_manager_put_it(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()
        self.msg("workspace number 1:alpha")
        self.layout.place_aux(self.window("mine"))
        self.assertEqual(self.shape()["1:alpha"], ["A1", "mine"])  # not tabbed behind the agent
        self.layout.tidy()  # only the explicit tidy gathers plain terminals
        self.assertEqual(self.shape()["1:alpha"], [("tabbed", ["A1", "mine"])])

    def deep_nest(self, workspace):
        """workspace > splitv[ A1, tabbed[ A2, splitv[ A3, A4 ] ] ]: windows four levels down on `workspace`."""
        self.msg(f'workspace "{workspace}"')
        for name in ("A1", "A2", "A3", "A4"):
            self.window(name, "alpha")
        ids = {n: self.find(n) for n in ("A1", "A2", "A3", "A4")}
        focus = lambda name: self.msg(f"[con_id={ids[name]}] focus")
        focus("A1")
        self.msg("splitv")
        self.layout._join(ids["A2"], ids["A1"])      # splitv[A1, A2]
        focus("A2")
        self.msg("splitv")
        self.layout._join(ids["A3"], ids["A2"])      # splitv[A1, splitv[A2, A3]]
        focus("A3")
        self.msg("layout tabbed")                     # splitv[A1, tabbed[A2, A3]]
        self.msg("splitv")
        self.layout._join(ids["A4"], ids["A3"])      # splitv[A1, tabbed[A2, splitv[A3, A4]]]

    def test_tidy_flattens_a_deep_nest_on_a_project_workspace(self):
        self.msg("workspace number 1")
        self.msg('rename workspace to "1:alpha"')
        self.deep_nest("1:alpha")
        m = self.layout.model()
        self.assertTrue(any(m.depth(c) > al.MAX_DEPTH for c in m.windows), self.shape())  # the nest exists
        self.layout.flatten()
        m = self.layout.model()
        self.assertTrue(all(m.depth(c) <= al.MAX_DEPTH for c in m.windows), self.shape())
        self.assertEqual(sorted(w["title"] for w in m.windows.values()), ["A1", "A2", "A3", "A4"])

    def test_flatten_leaves_other_workspaces_and_other_applications_alone(self):
        self.msg("workspace number 1")
        self.msg('rename workspace to "1:alpha"')
        self.msg("workspace number 5")
        self.deep_nest("5")  # a workspace that is no project's
        before = self.shape()["5"]
        self.layout.flatten()
        self.assertEqual(self.shape()["5"], before)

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
        self.assertEqual(self.front("2:alpha"), wid)  # the agent is the tab in front, and keeps the keyboard
        self.assertEqual(self.layout.model().focused, wid)

    def start_daemon(self, *flags):
        conf = self.home / ".config/agent-layout"
        conf.mkdir(parents=True, exist_ok=True)
        (conf / "config.json").write_text(json.dumps(dict(self.config)))
        proc = subprocess.Popen(["python3", "-I", str(SCRIPT), "daemon", *flags], env=self.env,
                                start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs = getattr(self, "procs", []) + [proc]
        self.assertTrue(self._until(lambda: "daemon: running" in self.cli("status")), "daemon did not start")
        time.sleep(0.5)  # subscribed
        return proc

    def cli(self, *args):
        return subprocess.run(["python3", "-I", str(SCRIPT), *args], env=self.env, capture_output=True, text=True,
                              timeout=30).stdout

    def test_daemon_places_new_agents_and_pause_stops_it(self):
        daemon = self.start_daemon()
        self.msg("workspace number 3")
        self.window("A1", "alpha")
        self.assertTrue(self._until(lambda: "3:alpha" in self.shape()), self.shape())  # adopted in place
        self.assertRegex(self.cli("status"), r"3:alpha +alpha .*A1")
        self.cli("pause")
        self.msg("workspace number 5")
        self.window("B1", "beta")
        time.sleep(1.5)
        self.assertNotIn("beta", " ".join(self.shape()))
        self.cli("resume")
        self.msg("workspace number 6")
        self.window("B2", "beta")  # still alive: the next new agent joins B1, which adopts its workspace
        self.assertTrue(self._until(lambda: self.shape().get("5:beta") == ["B1", "B2"]), self.shape())
        # a second daemon refuses; --replace takes over
        second = subprocess.run(["python3", "-I", str(SCRIPT), "daemon"], env=self.env, capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(second.returncode, 1, second.stderr)
        self.start_daemon("--replace")
        self.assertTrue(self._until(lambda: daemon.poll() is not None), "the old daemon kept running")

    def shell_then_claude(self, delay):
        """A shell whose title changes as the command starts, before the agent process exists; no title after."""
        claude = self.home / "bin/claude"
        self.procs.append(subprocess.Popen(
            ["foot", "-T", "sh", "--working-directory", str(self.home / "src/alpha"), "sh", "-c",
             f"sleep {delay}; printf '\\033]2;running\\007'; exec {claude} 3600"], env=self.env,
            start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def test_claude_started_in_an_open_shell_is_placed(self):
        self.start_daemon()
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.assertTrue(self._until(lambda: "1:alpha" in self.shape()), self.shape())
        self.msg("workspace number 4")
        self.shell_then_claude(1)
        self.assertTrue(self._until(lambda: self.shape().get("1:alpha") == ["A1", "running"]), self.shape())

    def test_claude_started_in_a_shell_older_than_the_daemon_is_placed(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()
        self.msg("workspace number 4")
        self.shell_then_claude(6)  # open before the daemon starts (a login or a reload)
        self.assertTrue(self._until(lambda: self.shape().get("4") == ["sh"]), self.shape())
        self.start_daemon()
        self.assertTrue(self._until(lambda: self.shape().get("1:alpha") == ["A1", "running"], 12), self.shape())

    def test_manual_arrangements_survive_a_reload_and_closes(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.window("plain")
        self.window("A2", "alpha")
        self.layout.tidy()
        self.assertEqual(self.shape()["1:alpha"], [("tabbed", ["A1", "plain"]), "A2"])
        self.start_daemon()
        # Daniel takes the shell out beside the agents and moves A2 away
        self.msg(f"[con_id={self.find('plain')}] move right")
        self.msg(f"[con_id={self.find('A2')}] move container to workspace number 7")
        manual = self.shape()
        self.window("X", "beta")  # an unrelated window opens and closes
        self.msg(f"[con_id={self.find('X')}] kill")
        time.sleep(1.5)
        self.start_daemon("--replace")  # what `swaymsg reload` does
        time.sleep(1.5)
        after = self.shape()
        self.assertEqual(after["1:alpha"], manual["1:alpha"])
        self.assertEqual(after["7"], ["A2"])

    def test_tab_group_reforms_behind_the_next_agent(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.window("plain")
        self.window("A2", "alpha")
        self.layout.tidy()
        self.start_daemon()
        self.msg(f"[con_id={self.find('A1')}] kill")
        self.assertTrue(self._until(lambda: self.shape()["1:alpha"] == [("tabbed", ["A2", "plain"])]),
                        self.shape())

    def test_a_close_leaves_tab_groups_daniel_made(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()
        self.start_daemon()
        # two shells he tabs together in a column of their own
        one, two = self.window("one"), self.window("two")
        time.sleep(1.5)  # the daemon tabs each new shell behind A1
        for _ in range(3):
            self.msg(f"[con_id={one}] move right")
        self.msg(f"[con_id={one}] splith; [con_id={one}] layout tabbed; [con_id={one}] mark --add m; "
                 f"[con_id={two}] move container to mark m; unmark m")
        manual = self.shape()["1:alpha"]
        self.assertIn(("tabbed", ["one", "two"]), manual)
        self.msg(f"[con_id={self.window('X', 'beta')}] kill")
        time.sleep(1.5)
        self.assertEqual(self.shape()["1:alpha"], manual)

    def test_tidy_moves_a_project_off_a_reserved_workspace(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()  # nothing reserved yet: the project takes 1
        self.assertIn("1:alpha", self.shape())
        self.window("plain")
        # one the daemon opened, retitled by its shell since: a fresh tidy knows it by how it was started
        self.procs.append(subprocess.Popen(
            ["foot", "--title", al.SHELL_TITLE + "alpha", "--working-directory", str(self.home), "sh", "-c", "printf '\\033]0;renamed\\007'; sleep 3600"],
            env=self.env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(self._until(lambda: self.find("renamed")))
        self.config.update(reserved_workspaces=[1], open_shells=True)
        opened = []
        patcher = unittest.mock.patch.object(self.layout, "open_shell", lambda *a: opened.append(a))
        patcher.start()
        self.addCleanup(patcher.stop)
        flattened = []
        real = self.layout.ipc.run
        self.layout.ipc.run = lambda *c: flattened.extend(x for x in c if x.endswith("move right")) or real(*c)
        self.layout.tidy()
        self.assertEqual(self.shape(), {"1": ["plain"], "2:alpha": [("tabbed", ["A1", "renamed"])]})
        self.assertEqual((flattened, opened), ([], []))

    def shell(self, project):
        title = al.SHELL_TITLE + project
        self.procs = getattr(self, "procs", []) + [subprocess.Popen(
            ["foot", "--title", title, "--working-directory", str(self.home), "sleep", "3600"], env=self.env, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
        self.assertTrue(self._until(lambda: self.find(title)))

    def test_tidy_of_a_bare_reserved_workspace_takes_the_whole_project(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.shell("alpha")
        self.config["reserved_workspaces"] = [1]
        self.layout.tidy("1")
        self.assertEqual(self.shape(), {"1": [], "2:alpha": [("tabbed", ["A1", "agent: shell alpha"])]})

    def test_tidy_takes_a_shell_off_a_reserved_workspace_after_its_agent_closed(self):
        self.msg("workspace number 1")
        self.window("plain")
        self.shell("alpha")
        self.config["reserved_workspaces"] = [1]
        self.layout.tidy()
        self.assertEqual(self.shape(), {"1": ["plain"], "2:alpha": ["agent: shell alpha"]})

    def test_tidy_opens_no_shell_for_a_project_whose_shell_is_elsewhere(self):
        self.msg("workspace number 3")
        self.shell("alpha")
        self.msg("workspace number 2")
        self.window("A1", "alpha")
        self.config["open_shells"] = True
        opened = []
        patcher = unittest.mock.patch.object(self.layout, "open_shell", lambda *a: opened.append(a))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.layout.tidy()
        self.assertEqual(opened, [])

    def test_tidy_takes_a_shell_off_a_labelled_reserved_workspace(self):
        self.msg('workspace "1:Home desk"')
        self.shell("alpha")
        self.config["reserved_workspaces"] = [1]
        self.layout.tidy()
        self.assertEqual(self.shape().get("2:alpha"), ["agent: shell alpha"], self.shape())

    def test_tidy_leaves_nested_windows_on_a_reserved_workspace(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()
        self.window("x")
        self.msg("splitv")
        self.window("y")
        self.msg("splith")
        self.window("z")
        before = self.shape()["1:alpha"]
        self.config["reserved_workspaces"] = [1]
        sent = []
        real = self.layout.ipc.run
        self.layout.ipc.run = lambda *c: sent.extend(c) or real(*c)
        self.layout.flatten()
        self.assertEqual((self.shape()["1:alpha"], sent), (before, []))

    def test_tidy_opens_one_shell_per_project(self):
        self.config["open_shells"] = True
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()
        self.layout.tidy()
        time.sleep(1.5)
        kinds = [w["kind"] for w in self.layout.model().windows.values()]
        self.assertEqual(kinds.count("shell"), 1, kinds)

    # -- show and hide: agent-start sessions with no tmux, a fake agent-start that just sleeps
    def sessions(self, **named):
        """Sessions the layout knows (name -> project folder under src, or a plain folder), a fake agent-start for
        the viewers, and no local tmux clients (a test patches local_client_sessions to add one)."""
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "agent-start").write_text("#!/bin/sh\nexec sleep 3600\n")
        (bin_dir / "agent-start").chmod(0o755)
        plain = self.home / "plain"
        plain.mkdir(exist_ok=True)
        self.layout.sessions = {n: (str(self.home / "src" / f) if f else str(plain), 100 + i)
                                for i, (n, f) in enumerate(named.items())}
        quiet = contextlib.redirect_stdout(io.StringIO())  # the commands print their result
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        for target, value in (("started_sessions", lambda: self.layout.sessions),
                              ("local_client_sessions", lambda *a: set()), ("daemon_running", lambda: False)):
            patcher = unittest.mock.patch.object(al, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def viewer_ids(self, name):
        return [w["id"] for w in self.layout.model().windows.values() if w["title"] == al.VIEWER + name]

    def test_show_opens_a_placed_viewer_and_a_second_show_does_not_duplicate(self):
        self.sessions(s1="alpha")
        self.msg("workspace number 4")
        self.assertEqual(self.layout.show_viewer("s1"), 0)
        self.assertTrue(self._until(lambda: len(self.viewer_ids("s1")) == 1))
        self.assertIn("4:alpha", self.shape())  # on its project's workspace, as an automatic viewer
        self.assertEqual(self.shape()["4:alpha"], ["agent: s1"])
        self.assertEqual(self.layout.show_viewer("s1"), 0)
        time.sleep(0.5)
        self.assertEqual(len(self.viewer_ids("s1")), 1)

    def test_show_and_hide_name_the_running_sessions_on_a_wrong_name(self):
        self.sessions(s1="alpha", s2="beta")
        for call in (self.layout.show_viewer, self.layout.hide_viewer):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(call("nope"), 1)
            self.assertIn("running: s1, s2", err.getvalue())

    def test_hide_closes_the_viewer_and_neither_tidy_nor_the_daemon_reopens_it_until_show(self):
        self.config["open_started"] = True
        self.sessions(s1="alpha", s2="beta")
        self.msg("workspace number 1")
        self.layout.tidy()  # a viewer per session
        self.assertTrue(self._until(lambda: self.viewer_ids("s1") and self.viewer_ids("s2")))
        self.assertEqual(self.layout.hide_viewer("s1"), 0)
        self.assertTrue(self._until(lambda: not self.viewer_ids("s1")), self.shape())
        self.assertTrue(self.viewer_ids("s2"))  # only that one
        self.assertEqual(al.load_seen(al.BACKGROUND), {"s1@100"})
        self.assertIn("s1@100", al.load_seen())
        self.layout.tidy()
        self.assertEqual(self.layout.new_sessions(al.load_seen()), {"s1@100", "s2@101"})
        time.sleep(1)
        self.assertEqual(self.viewer_ids("s1"), [])
        self.assertEqual(len(self.viewer_ids("s2")), 1)
        self.assertEqual(self.layout.show_viewer("s1"), 0)
        self.assertTrue(self._until(lambda: len(self.viewer_ids("s1")) == 1))
        self.assertEqual(al.load_seen(al.BACKGROUND), set())

    def test_hide_with_no_record_yet_does_not_make_the_daemon_open_the_others(self):
        self.sessions(s1="alpha", s2="beta")
        self.assertEqual(self.layout.hide_viewer("s1"), 0)
        self.assertEqual(al.load_seen(), {"s1@100", "s2@101"})

    def test_show_places_the_window_itself_when_the_daemon_is_paused(self):
        self.sessions(s1="alpha")
        self.msg("workspace number 4")
        (al.STATE_DIR).mkdir(parents=True, exist_ok=True)
        (al.STATE_DIR / "paused").touch()
        with unittest.mock.patch.object(al, "daemon_running", return_value=True):
            self.assertEqual(self.layout.show_viewer("s1"), 0)
        self.assertEqual(self.shape().get("4:alpha"), ["agent: s1"], self.shape())

    def test_hide_warns_about_terminals_that_are_not_our_viewers(self):
        self.sessions(s1="alpha")
        counts = al.collections.Counter({"s1": 2})
        with unittest.mock.patch.object(al, "local_client_counts", return_value=counts):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.layout.hide_viewer("s1"), 0)
        self.assertIn("2 more local terminal(s)", out.getvalue())
        counts["s1"] = 0
        with unittest.mock.patch.object(al, "local_client_counts", return_value=counts):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.layout.hide_viewer("s1")
        self.assertNotIn("more local", out.getvalue())

    def test_a_session_attached_in_a_terminal_gets_no_viewer_from_tidy(self):
        self.config["open_started"] = True
        self.sessions(s1="alpha", s2="beta")
        with unittest.mock.patch.object(al, "local_client_sessions", return_value={"s1"}):
            self.layout.tidy()
        self.assertTrue(self._until(lambda: self.viewer_ids("s2")))
        time.sleep(0.5)
        self.assertEqual(self.viewer_ids("s1"), [])

    def test_a_window_that_closes_mid_placement_is_dropped_quietly(self):
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()
        self.msg("workspace number 4")
        wid = self.window("A2", "alpha")
        real = self.layout.ipc.run
        sent = []

        def run(*commands):
            if any("move container" in c or "mark --add" in c for c in commands) and not sent:
                self.msg(f"[con_id={wid}] kill")  # the window closes after the model was read
                self.assertTrue(self._until(lambda: not self.find("A2")))
            sent.extend(commands)
            return real(*commands)
        self.layout.ipc.run = run
        self.assertFalse(self.layout.place_agent(wid, follow=False))
        self.layout.ipc.run = real
        self.assertFalse(any("title_format" in c for c in sent), sent)  # nothing is sent to the missing window after
        log = al.STATE_DIR / "agent-layout.log"
        self.assertNotIn("command failed", log.read_text() if log.exists() else "")
        marks = self.msg("-t", "get_marks")
        self.assertEqual(marks, [])  # no anchor mark left behind

    def outputs_of(self):
        """Output of each project workspace (N:name); the bare ones are sway's own, one per output."""
        return {w["name"]: w["output"] for w in self.msg("-t", "get_workspaces") if ":" in w["name"]}

    def test_a_new_project_workspace_goes_to_the_output_its_number_is_assigned_to(self):
        self.msg("create_output")
        self.config.update(projects=[{"name": "alpha", "workspace": 3}], outputs={"3": "HEADLESS-2"})
        self.msg("workspace number 1")
        wid = self.window("A1", "alpha")
        self.assertTrue(self.layout.place_agent(wid, follow=False))
        self.assertEqual(self.outputs_of(), {"3:alpha": "HEADLESS-2"})
        self.assertEqual(self.visible(), ["1"])  # the view did not change
        # the rule outlives the workspace: it is created on the same output again
        self.msg(f"[con_id={wid}] kill")
        self.assertTrue(self._until(lambda: "3:alpha" not in self.outputs_of()))
        self.layout.place_agent(self.window("A2", "alpha"), follow=False)
        self.assertEqual(self.outputs_of()["3:alpha"], "HEADLESS-2")

    def test_letter_keeps_its_key_and_a_manual_move_does_not_take_the_project(self):
        self.msg("create_output")
        self.config.update(projects=[{"name": "alpha", "workspace": 11}], outputs={"11": "HEADLESS-2"})
        self.msg("workspace number 1")
        wid = self.window("A1", "alpha")
        self.assertTrue(self.layout.place_agent(wid, follow=False))
        self.assertEqual(self.outputs_of(), {"11:a": "HEADLESS-2"})
        self.msg("workspace number 11:a")
        self.assertEqual(self.visible(), ["11:a"])
        self.assertEqual(self.layout.model().ws_project("11:a"), "alpha")
        self.msg(f"[con_id={wid}] move container to workspace number 12:c")
        self.assertIsNone(self.layout.model().ws_project("12:c"))
        self.msg("workspace number 1")
        self.layout.place_agent(self.window("A2", "alpha"), follow=False)
        self.assertEqual(self.shape()["12:c"], ["A1"])
        self.assertEqual(self.shape()["11:a"], ["A2"])

    def test_no_assignment_or_an_unplugged_output_leaves_the_workspace_on_the_focused_output(self):
        self.msg("create_output")
        self.config.update(projects=[{"name": "alpha", "workspace": 3}, {"name": "beta", "workspace": 4}],
                           outputs={"4": "HDMI-A-9"})
        self.msg("workspace number 1")
        self.layout.place_agent(self.window("A1", "alpha"), follow=False)
        self.layout.place_agent(self.window("B1", "beta"), follow=False)
        self.assertEqual(self.outputs_of(), {"3:alpha": "HEADLESS-1", "4:beta": "HEADLESS-1"})
        log = al.STATE_DIR / "agent-layout.log"
        self.assertNotIn("command failed", log.read_text() if log.exists() else "")

    def test_placing_and_closing_scan_proc_at_most_once(self):
        scans = []
        real = al.read_procs
        with unittest.mock.patch.object(al, "read_procs", lambda *a: scans.append(1) or real(*a)):
            self.msg("workspace number 1")
            self.window("A1", "alpha")
            self.window("plain")
            self.layout.regroup()  # a close, with no tab group of ours anywhere: the tree alone says nothing to do
            self.assertEqual(len(scans), 0)
            self.layout.tidy()
            scans.clear()
            self.msg("workspace number 4")
            ids = [self.window(f"A{i}", "alpha") for i in (2, 3, 4)]
            scans.clear()
            self.layout.place_agent(ids[0], follow=False)  # a second column
            self.assertEqual(len(scans), 1)
            scans.clear()
            self.layout.place_agent(ids[1], follow=False)  # a third, which stacks and walks out of the tab group
            self.layout.place_agent(ids[2], follow=False)
            self.assertEqual(len(scans), 2)
            scans.clear()
            self.layout.tidy()
            self.assertEqual(len(scans), 1)
            self.msg(f"[con_id={self.find('A1')}] kill")
            self.assertTrue(self._until(lambda: not self.find("A1")))
            scans.clear()
            self.layout.regroup()  # the agent of the group we formed is gone: this one looks
            self.assertEqual(len(scans), 1)
            # the shell went in with the next agent, A2, in A2's column (one level, as the flat-column rules have it)
            self.assertIn("('splitv', ['A2', 'plain'", str(self.shape()))

    @unittest.skipUnless(shutil.which("tmux"), "needs tmux")
    def test_a_cw_style_terminal_with_the_agent_in_the_default_tmux_server_is_placed(self):
        tmux_dir = self.dir / "t"
        tmux_dir.mkdir()
        self.env["TMUX_TMPDIR"] = str(tmux_dir)  # a private default server, for the foot windows and for us
        patcher = unittest.mock.patch.dict(os.environ, {"TMUX_TMPDIR": str(tmux_dir)})
        patcher.start()
        os.environ.pop("TMUX", None)  # an outer tmux's socket would win over TMUX_TMPDIR; patcher.stop restores it
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: subprocess.run(["tmux", "kill-server"], env=self.env, capture_output=True))
        self.msg("workspace number 1")
        self.window("A1", "alpha")
        self.layout.tidy()
        self.msg("workspace number 4")
        self.procs = getattr(self, "procs", [])
        self.procs.append(subprocess.Popen(
            ["foot", "-T", "cw", "tmux", "-f", "/dev/null", "new-session", "-As", "work-alpha", "-c",
             str(self.home / "src/alpha"), f"{self.home}/bin/claude 3600"],
            env=self.env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(self._until(lambda: self.find("cw")), "no window")
        self.assertTrue(self._until(lambda: any(w["kind"] == "agent" and w["title"] == "cw"
                                                for w in self.layout.model().windows.values())), "not seen as an agent")
        self.layout.tidy()
        self.assertIn("cw", str(self.shape()["1:alpha"]))

    def focused_window(self):
        return self.layout.model().focused

    def test_show_hide_and_tidy_use_the_second_monitor_and_leave_the_focus_alone(self):
        """Background <-> window for agent-start sessions with a project pinned to the second output."""
        self.msg("create_output")
        self.config.update(projects=[{"name": "alpha", "workspace": 3}], outputs={"3": "HEADLESS-2"}, open_started=True)
        self.sessions(s1="alpha", s2="alpha")
        self.msg("workspace number 1")
        mine = self.window("mine")
        self.assertEqual(self.focused_window(), mine)

        def settled(*titles):
            return self._until(lambda: sorted(self.shape().get("3:alpha", [])) == sorted(titles)), self.shape()
        self.assertEqual(self.layout.show_viewer("s1"), 0)
        self.assertTrue(*settled("agent: s1"))
        self.assertEqual(self.outputs_of(), {"3:alpha": "HEADLESS-2"})
        self.assertEqual((self.focused_window(), self.visible()), (mine, ["1"]))  # where the user was
        self.assertEqual(self.layout.hide_viewer("s1"), 0)
        self.assertTrue(self._until(lambda: "3:alpha" not in self.shape()), self.shape())
        self.assertEqual(self.focused_window(), mine)
        self.layout.tidy()  # s2 gets a viewer; s1, hidden on purpose, does not
        self.assertTrue(self._until(lambda: self.viewer_ids("s2")))
        self.layout.tidy()  # a second pass places it
        self.assertTrue(*settled("agent: s2"))
        self.assertEqual(self.outputs_of(), {"3:alpha": "HEADLESS-2"})
        self.assertEqual(self.viewer_ids("s1"), [])
        self.assertEqual(self.layout.show_viewer("s1"), 0)
        self.assertTrue(*settled("agent: s1", "agent: s2"))
        self.assertEqual((self.focused_window(), self.visible()), (mine, ["1"]))

    @unittest.skipUnless(shutil.which("tmux"), "needs tmux")
    def test_a_cw_session_moves_between_background_and_a_window_on_the_second_monitor(self):
        tmux_dir = self.dir / "t"
        tmux_dir.mkdir()
        self.env["TMUX_TMPDIR"] = str(tmux_dir)  # a private default server, for the foot windows and for us
        self.addCleanup(lambda: subprocess.run(["tmux", "kill-server"], env=self.env, capture_output=True))
        self.msg("create_output")
        self.config.update(projects=[{"name": "alpha", "workspace": 3}], outputs={"3": "HEADLESS-2"})
        self.start_daemon()
        self.msg("workspace number 1")
        mine = self.window("mine")
        tmux = ["tmux", "-f", "/dev/null"]
        # the background: the agent runs in a detached tmux session, as after `cw` and C-b d
        subprocess.run(tmux + ["new-session", "-d", "-s", "work-alpha", "-c", str(self.home / "src/alpha"),
                               f"{self.home}/bin/claude 3600"], env=self.env, check=True)
        time.sleep(1.5)
        self.assertNotIn("3:alpha", self.shape())  # no window: nothing placed
        for title in ("cw1", "cw2"):  # window <- background, twice: `tmux attach` in a new terminal
            self.procs = getattr(self, "procs", [])
            self.procs.append(subprocess.Popen(
                ["foot", "-T", title, *tmux, "attach", "-t", "work-alpha"], env=self.env, start_new_session=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            self.assertTrue(self._until(lambda: title in str(self.shape().get("3:alpha"))), self.shape())
            self.assertEqual(self.outputs_of(), {"3:alpha": "HEADLESS-2"})
            self.assertEqual(self.focused_window(), self.find(title))  # the terminal the user typed in keeps focus
            # window -> background: detach; the terminal ends, the session and its agent do not
            subprocess.run(tmux + ["detach-client", "-s", "work-alpha"], env=self.env, check=True)
            self.assertTrue(self._until(lambda: not self.find(title)), self.shape())
            self.assertEqual(subprocess.run(tmux + ["has-session", "-t", "work-alpha"], env=self.env).returncode, 0)
            # the workspace the view followed to stays, empty, while it is shown; its output rule outlives it either way
            self.assertTrue(self._until(lambda: not self.shape().get("3:alpha")), self.shape())
        self.assertTrue(self.find("mine"))
        self.assertEqual(mine, self.find("mine"))

    def test_a_viewer_of_a_session_outside_every_project_gets_a_workspace(self):
        self.sessions(s1=None)
        self.msg("workspace number 4")
        self.window("agent: s1")
        self.layout.tidy()
        self.assertEqual(self.shape().get("4:agents"), ["agent: s1"], self.shape())  # adopted in place


    def _until(self, check, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.1)
        return False


class StateSafetyTests(unittest.TestCase):
    def test_load_seen_rejects_non_list_and_log_tolerates_oserror(self):
        with tempfile.TemporaryDirectory() as td:
            old_dir = al.STATE_DIR
            try:
                al.STATE_DIR = Path(td)
                for bad in ('"string"', '{"a": 1}', '[1, 2]'):
                    p = al.STATE_DIR / "viewers.json"
                    p.write_text(bad)
                    self.assertEqual(al.load_seen(), set(), bad)
                    self.assertTrue((al.STATE_DIR / "viewers.json.corrupt").exists(), bad)
                    (al.STATE_DIR / "viewers.json.corrupt").unlink()
                blocker = Path(td) / "not-a-dir"
                blocker.write_text("x")
                al.STATE_DIR = blocker / "sub"
                al.log("must not raise")
            finally:
                al.STATE_DIR = old_dir


if __name__ == "__main__":
    unittest.main()
