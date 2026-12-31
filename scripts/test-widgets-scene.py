#!/usr/bin/env python3
"""The shared drawing of the widgets: a whole board gives well-formed SVG that stays inside the screen."""
import importlib.util
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

SCENE = Path(__file__).resolve().parent.parent / "roles/desktop/files/widgets/scene.py"
spec = importlib.util.spec_from_file_location("scene", SCENE)
scene = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scene)

SVG = "{http://www.w3.org/2000/svg}"
BODY = {"up": 30, "bearing": 10, "below": False, "text": "sunset 4h", "past": [[[-90, 0], [10, 30]]], "ahead": []}
ROWS = [{"text": "Claude <max> & co\x07", "left": 0.4, "target": 0.5, "note": "40%"},
        {"text": "", "name": "Gull", "lead": "1", "season": {"now": 40, "low": 8, "high": 75, "text": "40%",
                                                             "least": "8%", "most": "75%", "trend": 0}},
        {"text": "Tide", "chart": {"kind": "sea", "start": 0, "end": 10, "low": 0, "high": 4, "runs": [[[0, 1], [10, 3]]],
                                   "marks": [{"at": 10, "value": 3, "text": "High 02:08", "detail": "4.6 ft"}]}},
        {"text": "week", "days": [{"name": "Fri", "icon": "sun", "low": 1, "high": 8}], "body": [{"text": "inner"}]}]
BOARD = {"cards": [
    {"title": "Beach", "scene": {"sun": BODY, "moon": dict(BODY, below=True), "water_c": 12.3,
                                 "tide": {"level": "4 ft", "until": "low in 4h", "togo": "3 ft to go"},
                                 "waves": {"text": "1.6 ft", "every": "8 s"}}, "rows": ROWS},
    {"title": "Waiting on you", "column": 2, "rows": [{"text": f"item {i}"} for i in range(200)]},
    {"title": "Tokens", "column": 3, "rows": ROWS}]}


class RenderTests(unittest.TestCase):
    def test_whole_board_is_svg_inside_the_screen(self):
        for width, height in ((768, 1366), (1280, 800), (1920, 1080), (3440, 1440)):
            root = ET.fromstring(scene.render(BOARD, width, height))
            self.assertEqual((root.get("width"), root.get("height")), (str(width), str(height)))
            for node in root.iter(SVG + "rect"):
                self.assertLessEqual(float(node.get("x")) + float(node.get("width")), width + 1)
                self.assertLessEqual(float(node.get("y")) + float(node.get("height")), height + 1)
            for node in root.iter(SVG + "text"):
                self.assertLessEqual(float(node.get("y")), height)
            text = " ".join(node.text for node in root.iter(SVG + "text"))
            for expected in ("Beach", "Claude <max> & co", "Gull", "High 02:08", "Water 12°C", "more"):
                self.assertIn(expected, text)

    def test_a_long_card_leaves_the_ones_below_it_in_sight(self):
        board = {"cards": [{"title": title, "column": 3, "rows": [{"text": "x\ufffe"}] * count}
                           for title, count in (("Agents", 60), ("Tokens", 3), ("Forecast", 3))]}
        root = ET.fromstring(scene.render(board, 1536, 830))
        text = [node.text for node in root.iter(SVG + "text")]
        self.assertLessEqual({"Agents", "Tokens", "Forecast"}, set(text))

    def test_empty_board(self):
        ET.fromstring(scene.render({}, 800, 600))

    def test_long_text_is_cut(self):
        self.assertEqual(scene.fit("a" * 50, 10, 60), "a" * 9 + "…")
        self.assertEqual(scene.fit("abc", 10, 0), "")


if __name__ == "__main__":
    unittest.main()
