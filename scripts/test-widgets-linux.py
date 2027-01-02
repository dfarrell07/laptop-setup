#!/usr/bin/env python3
"""The sway host of the desktop widgets (roles/desktop/files/widgets/linux_widgets.py): where it draws, and when."""
import sys
import signal
import importlib.util
import re
import tempfile
import unittest
import unittest.mock
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "roles/desktop/files/widgets/linux_widgets.py"
_spec = importlib.util.spec_from_file_location("linux_widgets", SCRIPT)
lw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lw)

OUTPUT = {"name": "eDP-1", "active": True, "scale": 1.25, "rect": {"x": 100, "y": 0, "width": 1536, "height": 960}}
WORKSPACE = {"output": "eDP-1", "visible": True, "rect": {"x": 100, "y": 26, "width": 1536, "height": 934}}
AREA = ("eDP-1", 1536, 960, 1.25, 0, 26, 1536, 934)


class AreaTests(unittest.TestCase):
    def test_the_part_the_bar_leaves_free(self):
        self.assertEqual(lw.areas([OUTPUT], [WORKSPACE]), [AREA])

    def test_dark_unshown_and_oddly_named_outputs_are_left_out(self):
        self.assertEqual(lw.areas([dict(OUTPUT, active=False)], [WORKSPACE]), [])
        self.assertEqual(lw.areas([OUTPUT], [dict(WORKSPACE, visible=False)]), [])
        self.assertEqual(lw.areas([dict(OUTPUT, name='a"; exec x')], [dict(WORKSPACE, output='a"; exec x')]), [])


class ScreensTests(unittest.TestCase):
    def setUp(self):
        self.started, self.drawn = [], []

        def popen(argv, **_):
            process = unittest.mock.Mock(argv=argv)
            process.poll.return_value = None
            self.started.append(process)
            return process

        for target, value in (("draw", lambda svg, *a: self.drawn.append(svg)), ("time", unittest.mock.Mock())):
            patcher = unittest.mock.patch.object(lw, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = unittest.mock.patch.object(lw.subprocess, "Popen", popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.screens = lw.Screens(Path("/nonexistent"), "#000000", lambda board, *size: board["svg"])

    def test_only_a_changed_picture_is_shown_anew_and_the_old_goes_after(self):
        self.screens.show({"svg": "a"}, [AREA])
        self.screens.show({"svg": "a"}, [AREA])
        self.assertEqual(len(self.started), 1)
        self.screens.show({"svg": "b"}, [AREA])
        self.assertEqual((len(self.started), self.drawn), (2, ["a", "b"]))
        self.started[0].terminate.assert_called_once()
        self.started[1].terminate.assert_not_called()

    def test_a_new_background_colour_alone_is_shown(self):
        self.screens.show({"svg": "a"}, [AREA])
        self.screens.background = "#ffffff"
        self.screens.show({"svg": "a"}, [AREA])
        self.assertEqual(len(self.started), 2)

    def test_a_failing_second_output_leaves_no_old_picture_running(self):
        other = ("HDMI-A-1",) + AREA[1:]
        self.screens.show({"svg": "a"}, [AREA, other])
        self.screens.render = lambda board, *size: board["svg"] if len(self.drawn) < 3 else 1 / 0
        self.screens.show({"svg": "b"}, [AREA, other])
        self.started[0].terminate.assert_called_once()
        self.started[1].terminate.assert_not_called()

    def test_draw_or_launch_failure_does_not_block_the_next_output(self):
        other = ("HDMI-A-1",) + AREA[1:]
        self.screens.show({"svg": "a"}, [AREA, other])
        for obj, name in ((lw, "draw"), (lw.subprocess, "Popen")):
            with self.subTest(name=name):
                old = self.screens.shown[other[0]][1]
                real = getattr(obj, name)

                def fail_first(*args, **kwargs):
                    output = args[2][0] if name == "draw" else args[0][2]
                    if output == AREA[0]:
                        raise OSError("first output failed")
                    return real(*args, **kwargs)

                with unittest.mock.patch.object(obj, name, fail_first):
                    self.screens.show({"svg": name}, [AREA, other])
                self.started[0].terminate.assert_not_called()
                old.terminate.assert_called_once()
                self.assertEqual(self.screens.shown[other[0]][0][0], name)

    def test_exit_during_startup_closes_both_wallpapers(self):
        self.screens.show({"svg": "a"}, [AREA])
        with unittest.mock.patch.object(lw.time, "sleep", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.screens.show({"svg": "b"}, [AREA])
        self.screens.close()
        for bg in self.started:
            bg.terminate.assert_called_once()

    def test_exit_asked_while_a_wallpaper_starts_still_closes_it(self):
        spawn = lw.subprocess.Popen

        def popen(argv, **kwargs):
            signal.raise_signal(signal.SIGTERM)
            return spawn(argv, **kwargs)

        before = signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        self.addCleanup(signal.signal, signal.SIGTERM, before)
        with unittest.mock.patch.object(lw.subprocess, "Popen", popen), self.assertRaises(SystemExit):
            self.screens.show({"svg": "a"}, [AREA])
        self.screens.close()
        self.started[0].terminate.assert_called_once()

    def test_closing_ignores_a_second_reload(self):
        before = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, before)
        self.screens.close()
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)

    def test_exit_while_retiring_replaced_and_unplugged_wallpapers(self):
        self.screens.show({"svg": "a"}, [AREA, ("HDMI-A-1",) + AREA[1:]])
        with unittest.mock.patch.object(lw, "stop", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.screens.show({"svg": "b"}, [AREA])
        self.screens.close()
        for bg in self.started:
            bg.terminate.assert_called_once()
            bg.wait.assert_called_once()

    def test_early_exit_keeps_the_last_picture_until_a_live_retry(self):
        self.screens.show({"svg": "a"}, [AREA])
        old = self.started[0]

        def exit_during_startup(_):
            self.started[-1].poll.return_value = 1

        with unittest.mock.patch.object(lw.time, "sleep", side_effect=exit_during_startup):
            self.screens.show({"svg": "b"}, [AREA])
        old.terminate.assert_not_called()
        self.assertIs(self.screens.shown[AREA[0]][1], old)
        self.screens.show({"svg": "b"}, [AREA])
        old.terminate.assert_called_once()
        self.assertEqual(len(self.started), 3)

    def test_an_unplugged_output_and_a_dead_swaybg(self):
        self.screens.show({"svg": "a"}, [AREA])
        self.started[0].poll.return_value = 1
        self.screens.show({"svg": "a"}, [AREA])
        self.assertEqual(len(self.started), 2)
        self.screens.show({"svg": "a"}, [])
        self.started[1].terminate.assert_called_once()
        self.assertEqual(self.screens.shown, {})


class RedrawTests(unittest.TestCase):
    def redraw(self, sway):
        screens = unittest.mock.Mock()
        with unittest.mock.patch.object(lw, "sway", sway):
            return lw.redraw(screens, Path("/nonexistent/config.json"), Path("/nonexistent/widgets.json"))

    def test_only_a_sway_that_is_gone_ends_the_drawing(self):
        gone = unittest.mock.Mock(side_effect=lw.subprocess.CalledProcessError(1, "swaymsg"))
        slow = unittest.mock.Mock(side_effect=lw.subprocess.TimeoutExpired("swaymsg", 10))
        with unittest.mock.patch.dict(lw.os.environ, SWAYSOCK="/nonexistent/sway.sock"):
            self.assertFalse(self.redraw(gone))
        with unittest.mock.patch.dict(lw.os.environ, SWAYSOCK=""):
            self.assertTrue(self.redraw(gone))
            self.assertTrue(self.redraw(slow))

    def test_a_leftover_socket_refuses_connections_after_a_crash(self):
        failed = unittest.mock.Mock(side_effect=lw.subprocess.CalledProcessError(1, "swaymsg"))
        with tempfile.NamedTemporaryFile() as path, unittest.mock.patch.dict(lw.os.environ, SWAYSOCK=path.name), \
                unittest.mock.patch("socket.socket") as sock:
            self.assertTrue(self.redraw(failed))
            sock.return_value.__enter__.return_value.connect.side_effect = ConnectionRefusedError
            self.assertFalse(self.redraw(failed))

    def test_an_unreadable_board_still_draws_the_last_one_read(self):
        for board in (None, {"cards": []}):
            with self.subTest(board=board):
                screens = unittest.mock.Mock(board=board)
                with unittest.mock.patch.object(lw, "sway", return_value=[]), \
                        unittest.mock.patch.object(lw, "areas", return_value=[]), \
                        unittest.mock.patch.object(lw, "colour", return_value="#000000"), \
                        unittest.mock.patch.object(lw, "renderer"), unittest.mock.patch("sys.stderr"):
                    self.assertTrue(lw.redraw(screens, Path("/nonexistent/c.json"), Path("/nonexistent/w.json")))
                screens.show.assert_called_once_with(board, [])


class TaskTests(unittest.TestCase):
    def test_a_late_sway_reload_leaves_the_state_directory_absent(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            with unittest.mock.patch.object(lw, "only_one", side_effect=AssertionError("viewer started")), \
                    unittest.mock.patch.object(lw.os, "umask"):
                lw.main(["viewer", home / "config.json", home / "state/widgets.json"])
            self.assertFalse((home / "state").exists())

    def test_every_file_the_task_copies_exists(self):
        role = SCRIPT.parent.parent.parent
        task = (role / "tasks/linux_widgets.yml").read_text()
        names = re.search(r"loop: \[([^]]*\.py)\]", task).group(1).split(", ")
        self.assertEqual([n for n in names if not (SCRIPT.parent / n).is_file()], [])


class DrawTests(unittest.TestCase):
    def test_pixels_of_the_output_with_the_picture_below_the_bar(self):
        try:
            import cairo
            import gi
            gi.require_version("Rsvg", "2.0")
            from gi.repository import Rsvg  # noqa: F401
        except (ImportError, ValueError):
            self.skipTest("no cairo and librsvg bindings")
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="1536" height="934">'
               '<rect width="1536" height="934" fill="#ff0000"/></svg>')
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "o.png"
            lw.draw(svg, path, AREA, "#0000ff")
            surface = cairo.ImageSurface.create_from_png(str(path))
            self.assertEqual((surface.get_width(), surface.get_height()), (1920, 1200))
            data, stride = surface.get_data(), surface.get_stride()
            pixel = lambda x, y: bytes(data[y * stride + x * 4:y * stride + x * 4 + 3])  # noqa: E731 - blue, green, red
            self.assertEqual((pixel(5, 5), pixel(5, 600)), (b"\xff\x00\x00", b"\x00\x00\xff"))


if __name__ == "__main__":
    unittest.main()
