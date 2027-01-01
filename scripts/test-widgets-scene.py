#!/usr/bin/env python3
"""The shared drawing of the widgets: a whole board gives well-formed SVG that stays inside the screen."""
import importlib.util
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

SCENE = Path(__file__).resolve().parent.parent / "roles/desktop/files/widgets/scene.py"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCENE.with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scene, collect = load("scene"), load("collect")

SVG = "{http://www.w3.org/2000/svg}"
BODY = {"up": 30, "bearing": 10, "below": False, "text": "sunset 4h", "past": [[[-90, 0], [10, 30]]], "ahead": []}
ROWS = [{"text": "Usage <max> & co\x07", "left": 0.4, "target": 0.5, "note": "40%"},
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
        for width, height in ((768, 1366), (1280, 800), (1536, 830), (1920, 1080), (3440, 1440)):
            root = ET.fromstring(scene.render(BOARD, width, height))
            self.assertEqual((root.get("width"), root.get("height")), (str(width), str(height)))
            for node in root.iter(SVG + "rect"):
                self.assertLessEqual(float(node.get("x")) + float(node.get("width")), width + 1)
                self.assertLessEqual(float(node.get("y")) + float(node.get("height")), height + 1)
            for node in root.iter(SVG + "text"):
                self.assertLessEqual(float(node.get("y")), height)
            text = " ".join(node.text for node in root.iter(SVG + "text"))
            for expected in ("Beach", "Usage <max> & co", "Gull", "High 02:08", "12°C top", "more"):
                self.assertIn(expected, text)

    def picture(self, **data):
        return ET.fromstring(scene.render({"cards": [{"title": "Beach", "scene": data}]}, 1536, 830))

    def test_habitats_and_exclusions(self):
        homes = dict(osprey="sky", dolphin="sea", sanderling="edge", seal="sand", whelk="finds", flounder="water")
        life = [{"icon": icon, "chance": 30} for icon in (*homes, "fiddler", "egret", "sparkles")]
        root = self.picture(life=life)
        self.assertEqual({g.get("data-icon"): g.get("data-habitat") for g in root.findall(".//*[@data-icon]")}, homes)
        self.assertEqual(ET.tostring(root), ET.tostring(self.picture(life=life)))

    def test_every_drawable_collector_icon_has_art(self):
        self.assertEqual(set(scene.HABITATS), set(collect.LIFE) - {"egret", "fiddler"})
        for icon in scene.HABITATS:
            with self.subTest(icon=icon):
                art = ET.fromstring("<svg>" + scene.animal(icon) + "</svg>")
                self.assertTrue(art.findall(".//path") or art.findall(".//ellipse"))

    def test_sightings_keep_their_order_and_only_draw_where_there_is_room(self):
        life = [{"icon": "willet", "chance": chance} for chance in [40, 5] + [5] * 30]
        birds = self.picture(life=life).findall(".//*[@data-icon='willet']")
        scales = [float(b.get("transform").split("scale(")[1].rstrip(")")) for b in birds]
        self.assertGreater(scales[0], scales[1])
        self.assertLess(len(birds), len(life))

    def test_bodies_and_bearings(self):
        root = self.picture(sun=dict(BODY, bearing=110), moon=dict(BODY, below=True, lit=0.25, limb=35,
                                                                  rise=-45, text="moonrise 2h"), faces=0)
        words = [node.text for node in root.iter(SVG + "text")]
        for word in ("sunset 4h, behind you", "moonrise 2h", "NW", "N", "NE"):
            self.assertIn(word, words)
        self.assertNotIn("E", words)
        self.assertIsNotNone(root.find(".//*[@transform='rotate(-55)']"))
        self.assertNotIn("sunset 4h", "".join(self.picture(sun=dict(BODY, below=True)).itertext()))

    def test_reflections_and_stars(self):
        for up, cloud, expected in [(54, .74, True), (55, .74, False), (54, .75, False)]:
            root = self.picture(sun=dict(BODY, up=up), air=dict(cloud=cloud))
            self.assertEqual(root.find(".//*[@class='reflection']") is not None, expected)
        night = self.picture(sun=dict(BODY, up=-12, below=True, past=[[[0], []]]))
        self.assertIsNotNone(night.find(".//*[@class='stars']"))
        self.assertIsNone(self.picture(air=dict(kind="fog")).find(".//*[@class='stars']"))

    def test_compact_beach_keeps_readings_and_alerts(self):
        beach = dict(BOARD["cards"][0], rows=[dict(text="Alert", color="warn"), *ROWS])
        root = ET.fromstring(scene.render({"cards": [beach]}, 1280, 799))
        self.assertIsNone(root.find(".//*[@class='reflection']"))
        words = list(root.itertext())
        self.assertLess(words.index("Alert"), words.index("low in 4h"))
        for text in ("low in 4h", "Water 12°C", "High 02:08"):
            self.assertIn(text, " ".join(words))

    def test_wind_and_weather(self):
        wind = dict(speed=10, text="10 mph", bugs=True)
        storm = self.picture(air=dict(kind="storm", cloud=1, heavy=True), wind=dict(wind, toward=0))
        unknown = self.picture(wind=wind)
        for feature in ("bolt", "windsock", "midges", "rain"):
            self.assertIsNotNone(storm.find(f".//*[@class='{feature}']"))
            self.assertIsNone(unknown.find(f".//*[@class='{feature}']"))
        self.assertIn("10 mph", list(unknown.itertext()))
        calm = self.picture(wind=dict(speed=0, toward=0), air=dict(kind="snow"))
        self.assertIsNotNone(calm.find(".//*[@class='windsock']"))
        self.assertIsNone(calm.find(".//*[@class='midges']"))
        self.assertIsNotNone(calm.find(".//*[@class='snow']"))

    def test_water_measurements(self):
        waves = dict(height=2, period=8, text="2 ft", every="8 s", depth="10 ft", length="130 ft", far="328 ft")
        tide = {"height": 3, "low": 0, "high": 6, "from": 1, "to": 5, "rising": True, "level": "3 ft",
                "top": "5 ft", "bottom": "1 ft", "until": "high water in 3h", "togo": "2 of 4 ft to go"}
        words = list(self.picture(waves=dict(waves, offshore=2.5), tide=tide, water_c=12).itertext())
        for word in ("130 ft", "328 ft offshore", "8 s", "10 ft", "12°C top", "5 ft", "1 ft", tide["until"], tide["togo"]):
            self.assertIn(word, words)
        year = dict(now=12, low=3, high=20, text="12°C", least="3°", most="20°", trend=1)
        words = list(self.picture(waves=dict(waves, offshore=1.1), water=year, water_c=12).itertext())
        self.assertNotIn("328 ft offshore", words)
        self.assertNotIn("12°C top", words)
        self.assertIn("20°", words)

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
