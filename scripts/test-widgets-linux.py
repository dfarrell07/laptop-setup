#!/usr/bin/env python3
"""The sway host of the desktop widgets (roles/desktop/files/widgets/linux_widgets.py): where it draws, and when."""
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
        with self.assertRaises(ZeroDivisionError):
            self.screens.show({"svg": "b"}, [AREA, other])
        self.started[0].terminate.assert_called_once()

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
        self.assertFalse(self.redraw(gone))
        self.assertTrue(self.redraw(slow))


    def test_an_unreadable_board_draws_only_when_there_is_no_picture(self):
        for shown, draws in (({}, 1), ({"eDP-1": None}, 0)):
            with self.subTest(shown=shown):
                screens = unittest.mock.Mock(shown=shown)
                with unittest.mock.patch.object(lw, "sway", return_value=[]), \
                        unittest.mock.patch.object(lw, "areas", return_value=[]), \
                        unittest.mock.patch.object(lw, "colour", return_value="#000000"), \
                        unittest.mock.patch.object(lw, "renderer"), unittest.mock.patch("sys.stderr"):
                    self.assertTrue(lw.redraw(screens, Path("/nonexistent/c.json"), Path("/nonexistent/w.json")))
                self.assertEqual(screens.show.call_count, draws)


class TaskTests(unittest.TestCase):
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
