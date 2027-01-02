#!/usr/bin/env python3
"""The shared drawing of the widgets: a whole board gives well-formed SVG that stays inside the screen."""
import itertools
import importlib.util
import os
import re
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from itertools import product
from pathlib import Path
from unittest.mock import patch

SCENE = Path(__file__).resolve().parent.parent / "roles/desktop/files/widgets/scene.py"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCENE.with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scene, collect = load("scene"), load("collect")

SVG = "{http://www.w3.org/2000/svg}"
BODY = {"up": 30, "bearing": 10, "below": False, "text": "sunset 4h", "past": [[[-90, 0], [10, 30]]], "ahead": []}
WAVES = dict(height=2, period=8, text="2 ft", every="8 s", depth="10 ft", depth_ft=10, length="130 ft", far="328 ft")
YEAR = dict(now=12, low=3, high=20, text="12°C", least="3°", most="20°", trend=1)
TIDE = collect.tide_now([(0, 0, "L"), (21600, 6, "H")], [], 0)["tide"]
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
    @patch("time.time", return_value=5)
    def test_whole_board_is_svg_inside_the_screen(self, _):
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

    def test_partial_readings_leave_other_components_and_cards_intact(self):
        for partial in (dict(air=dict(cloud=None)), dict(waves=dict(WAVES, period=None)),
                        dict(moon=dict(BODY, lit=None)), dict(sun=dict(up=10))):
            with self.subTest(partial=partial):
                beach = dict(title="Beach", scene=dict(partial, water_c=12))
                root = ET.fromstring(scene.render({"cards": [beach, BOARD["cards"][2]]}, 1536, 830))
                self.assertIn("12°C top", list(root.itertext()))
                self.assertIn("Tokens", list(root.itertext()))

    def test_empty_rows_take_no_space_or_place_before_alerts(self):
        at = datetime(2026, 1, 1, 1).timestamp()  # the midnight mark is outside the chart
        sample, = collect.hours_row(dict(time=[at - 3600, at], temperature_2m=[10, 10]), at)
        alert = dict(text="Weather warning", color="warn")

        def draw(rows):
            beach = dict(title="Beach", scene=dict(water_c=12), rows=rows)
            return scene.render(dict(cards=[beach]), 1280, 120)

        expected = draw([alert])
        self.assertEqual(list(ET.fromstring(expected).itertext()), ["Beach", "Weather warning", "Modelled water 12°C · cold water"])
        for empty in (dict(chart=None), sample, dict(body=[sample]), dict(text="  ")):
            with self.subTest(empty=empty):
                self.assertEqual(draw([empty, alert]), expected)

    def test_alerts_stay_above_the_stretched_picture(self):
        rows = [dict(text="Storm warning", color="bad"), dict(text="Waves unavailable", color="warn"),
                dict(text="the waterline is not known, only drawn", color="dim"), dict(text="After")]
        beach = dict(title="Beach", scene={}, rows=rows)
        root = ET.fromstring(scene.render(dict(cards=[beach]), 1920, 1080))
        groups = root.findall(SVG + "g")
        expected = [r["text"] for r in rows[:3]] + ["Beach", "After"]
        self.assertEqual([next(group.itertext()) for group in groups], expected)
        picture = groups[3].find(SVG + "svg")
        positions = [float(group.get("transform").split()[-1].rstrip(")")) for group in groups]
        self.assertLessEqual(positions[2] + scene.LINE, positions[3])
        self.assertLessEqual(positions[3] + float(picture.get("height")), positions[4])
        self.assertLessEqual(positions[4] + scene.LINE, 1080)

    def test_broken_chart_is_absent_from_drawing_and_layout(self):
        alert, after = dict(text="Weather warning", color="bad"), dict(text="More readings")
        cards = (dict(title="Beach", scene=dict(water_c=12)), dict(title="Forecast"))
        for height, card in product((160, 799, 830), cards):
            expected = scene.render({"cards": [dict(card, rows=[alert, after])]}, 1536, height)
            self.assertIn("Weather warning", expected)
            for key, missing in product(("runs", "marks"), (True, False)):
                with self.subTest(height=height, title=card["title"], key=key, missing=missing):
                    chart = dict(ROWS[2]["chart"])
                    if missing:
                        del chart[key]
                    else:
                        chart[key] = None
                    rows = [alert, dict(text="Tide", chart=chart), after]
                    self.assertEqual(scene.render({"cards": [dict(card, rows=rows)]}, 1536, height), expected)

    def test_broken_rows_leave_their_siblings_and_column_intact(self):
        rows = [None, dict(lead="root", chart={"kind": "sea"}),
                dict(text="Group", body=[dict(text="Before"), dict(days=1), dict(text="After")])]
        cards = [dict(title="First"), dict(title="List", rows=rows), dict(title="Last")]
        root = ET.fromstring(scene.render({"cards": cards}, 1536, 830))
        self.assertEqual(list(root.itertext()), ["First", "List", "Group", "Before", "After", "Last"])
        labels = {node.text: node.get("x") for node in root.iter(SVG + "text")}
        self.assertEqual(labels["Group"], labels["List"])  # no column for the broken row's lead

    def test_malformed_optional_fields_keep_warning_text(self):
        alert = dict(text="Alert", color="warn", chart={"kind": "sea"}, days=1, lead=[], left=10**500)
        beach = dict(title=[], scene=dict(water_c=float("inf")), rows=[alert])
        root = ET.fromstring(scene.render({"cards": [beach]}, 1280, 799))
        self.assertEqual(list(root.itertext()), ["Alert"])

    @patch("time.time", return_value=5)
    def test_bad_scene_keeps_alerts_and_other_rows(self, _):
        rows = [dict(text="Alert", color="bad"), ROWS[2], dict(text="More readings")]
        for data in (dict(waves=dict(WAVES, height=1e18)), dict(sun=dict(BODY, past=[[[None, 0], [10, 30]]]))):
            with self.subTest(data=data):
                beach = dict(title="Beach", scene=data, rows=rows)
                root = ET.fromstring(scene.render({"cards": [beach]}, 1536, 830))
                self.assertIn("Beach", list(root.itertext()))
                # A bad reading need not suppress the other labels inside the picture.
                words = [t.text for t in root.findall(f"{SVG}g/{SVG}text")]
                self.assertEqual(words[0], "Alert")
                self.assertIn("High 02:08 4.6 ft", words)
                self.assertEqual(words[-1], "More readings")

    def test_united_forecast_shares_the_tide_axis(self):
        start = datetime(2026, 1, 15).timestamp()
        at = [start + i * 3600 for i in range(25)]
        hours = dict(time=at, temperature_2m=[13] * 25, weather_code=[61] * 25, is_day=[1] * 25,
                     wind_direction_10m=[180] * 25, wind_speed_10m=[7] * 25, precipitation_probability=[75] * 25)
        tide = dict(ROWS[2]["chart"], start=start, end=at[-1], runs=[[[start, 1], [at[-1], 3]]],
                    marks=[dict(at=at[18], value=3, text="High 18:00", detail="3 ft")])
        beach = dict(title="Beach", scene=dict(shore_faces=180), rows=[dict(chart=tide), dict(text="After")])
        ahead = dict(rows=collect.hours_row(hours, start))
        collect.unite(beach, ahead, hours, dict(lat=0, lon=0))
        self.assertFalse(ahead["rows"])
        with patch("time.time", return_value=at[12]):
            root = ET.fromstring(scene.render(dict(cards=[beach]), 1280, 799))
        words = list(root.itertext())
        for word in ("13°", "N↑ · wind mph", "onshore", "offshore", "7", "After", *(s[2] for s in tide["sun"])):
            self.assertIn(word, words)
        self.assertIn("18:00", " ".join(words))
        self.assertTrue({"6h", "12h", "18h"} & set(words))
        self.assertIsNotNone(root.find(".//*[@data-icon='cloud.rain.fill']"))
        self.assertIsNotNone(root.find(".//*[@class='night']"))
        self.assertIn("rotate(0)", root.find(".//*[@class='wind']").get("transform"))  # from south, points north
        self.assertIsNotNone(root.find(f".//*[@class='rain']/{SVG}rect[@height='12.0']"))  # 75% of 16 px
        self.assertIsNotNone(root.find(f".//{SVG}polyline"))

    def test_gust_and_both_warnings_fit_between_the_key_and_high_water(self):
        hours = [dict(at=1, temp="-12°", mph="24", gust="103", fog=True, thunder=True, shore="on"),
                 dict(at=2.1, temp="8°", gust="27", low_vis=True), dict(at=3.2, temp="6°", fog=False, thunder=None)]
        marks = [dict(at=1, value=4, text="High 04:00"), dict(at=5, value=0, text="Low 10:00")]
        tide = scene.read_chart(dict(ROWS[2]["chart"], marks=marks, hours=hours), 0)
        row, after = scene.draw_rows([dict(chart=tide), dict(text="After")], 0, 392, 0)
        root = ET.fromstring("<svg>" + row.svg + "</svg>")
        labels = {t.text: t for t in root.iter("text")}
        self.assertTrue({"N↑ · wind / gust mph", "onshore", "offshore", "24", "103", "27", "6°"} <= labels.keys())
        self.assertNotIn("0", labels)
        self.assertLess(float(labels["N↑ · wind / gust mph"].get("y")), float(labels["-12°"].get("y")) - 10)
        self.assertLess(float(labels["24"].get("y")), float(labels["103"].get("y")))
        self.assertLess(float(labels["103"].get("y")), float(labels["04:00"].get("y")) - 11)
        curve_ys = [float(p.split(",")[1]) for p in root.find("polyline").get("points").split()]
        self.assertLess(float(labels["04:00"].get("y")), min(curve_ys))
        self.assertGreater(float(labels["10:00"].get("y")) - 11, max(curve_ys))
        self.assertLessEqual(float(labels["now"].get("y")), row.height)
        self.assertGreater(after.height, 0)
        self.assertEqual(len(root.findall(".//*[@class='thunder']")), 1)
        for warning in ("Fog", "Vis↓"):
            self.assertEqual(list(root.itertext()).count(warning), 1)

    def test_narrow_strip_keeps_adjacent_warnings_and_leaves_unknown_readings_blank(self):
        hours = [dict(at=3 + i * 3, temp="", gust="105", low_vis=True, thunder=True) for i in range(8)]
        tide = dict(ROWS[2]["chart"], end=28, hours=hours, marks=[])
        row, = scene.draw_rows([dict(chart=scene.read_chart(tide, 2))], 0, 392, 2)
        root = ET.fromstring("<svg>" + row.svg + "</svg>")
        self.assertEqual(len(root.findall(".//*[@class='thunder']")), 8)
        self.assertEqual(list(root.itertext()).count("105"), 8)
        self.assertEqual(list(root.itertext()).count("Vis↓"), 8)
        self.assertNotIn("0°", root.itertext())

    def test_skipped_midnight_starts_the_forecast_at_one_until_three(self):
        self.addCleanup(time.tzset)
        with patch.dict(os.environ, TZ="America/Santiago"):
            time.tzset()
            start = datetime(2026, 9, 6, 1).timestamp()
            times = [start + i * 3600 for i in range(-1, 4)]  # 23, then 1, 2, 3, 4
            hours = dict(time=times, temperature_2m=[10] * 5, weather_code=[0, 0, 0, 61, 95])
            for marks in (collect.hour_marks(hours, start, times[-1], None),
                          collect.hours_row(hours, start)[0]["chart"]["marks"]):
                self.assertEqual([(m["at"], m["icon"]) for m in marks],
                                 [(start, collect.icon(61)), (times[3], collect.icon(95))])
            tide = dict(ROWS[2]["chart"], start=start, end=start + 86400, hours=[dict(at=start, thunder=True)], marks=[])
            row, = scene.draw_rows([dict(chart=scene.read_chart(tide, times[3]))], 0, 392, times[3])
            self.assertNotIn('class="thunder"', row.svg)

    def test_autumn_forecast_block_includes_the_fourth_hour_until_three(self):
        self.addCleanup(time.tzset)
        with patch.dict(os.environ, TZ="America/New_York"):
            time.tzset()
            start = datetime(2026, 11, 1).timestamp()
            times = [start + i * 3600 for i in range(5)]  # midnight, 1, 1, 2, 3
            hours = dict(time=times, temperature_2m=[10] * 5, weather_code=[0, 0, 0, 45, 95],
                         visibility=[5000, 5000, 5000, 1000, 5000], wind_gusts_10m=[0, 10, 10, 10, 40],
                         precipitation_probability=[0, 10, 10, 10, 90])
            mark, = collect.hour_marks(hours, start, start, None)
            with self.subTest("combined forecast"):
                self.assertTrue(mark.get("thunder") and mark.get("fog") and mark.get("low_vis"))
                self.assertEqual((mark["icon"], mark["gust"], mark["rain"]), (collect.icon(95), "40", .9))
            with self.subTest("temperature chart"):
                self.assertEqual(collect.hours_row(hours, start)[0]["chart"]["marks"][0]["icon"], collect.icon(95))
            tide = dict(ROWS[2]["chart"], start=start, end=start + 86400, hours=[mark], marks=[])
            for now, visible in ((times[4] - 1, True), (times[4], False)):
                with self.subTest(now=now):
                    row, = scene.draw_rows([dict(chart=scene.read_chart(tide, now))], 0, 392, now)
                    self.assertEqual("10°" in row.svg, visible)

    def test_active_block_hazards_stay_visible_until_block_ends(self):
        start = datetime(2026, 1, 15, 10).timestamp()
        noon = start + 2 * 3600
        for extra, check in ((dict(thunder=True), lambda r: bool(r.findall(".//*[@class='thunder']"))),
                             (dict(gust="30"), lambda r: "30" in r.itertext()),
                             (dict(fog=True), lambda r: "Fog" in r.itertext()),
                             (dict(low_vis=True), lambda r: "Vis↓" in r.itertext())):
            for offset, visible in ((300, True), (10799, True), (10800, False)):
                with self.subTest(extra=extra, offset=offset):
                    hours = [dict(at=noon, temp="10°", **extra), dict(at=noon + 21600, temp="12°")]
                    tide = dict(ROWS[2]["chart"], start=start, end=start + 28 * 3600, hours=hours, marks=[])
                    row, = scene.draw_rows([dict(chart=scene.read_chart(tide, noon + offset))], 0, 392, noon + offset)
                    self.assertEqual(check(ET.fromstring("<svg>" + row.svg + "</svg>")), visible)
        # Ordinary blocks whose start is before now are still skipped.
        hours = [dict(at=noon, temp="10°"), dict(at=noon + 10800, temp="12°")]
        tide = dict(ROWS[2]["chart"], start=start, end=start + 28 * 3600, hours=hours, marks=[])
        row, = scene.draw_rows([dict(chart=scene.read_chart(tide, noon + 300))], 0, 392, noon + 300)
        words = set(ET.fromstring("<svg>" + row.svg + "</svg>").itertext())
        self.assertNotIn("10°", words)
        self.assertIn("12°", words)

    def test_narrow_card_hazard_column_wins_collisions(self):
        now = datetime(2026, 1, 15, 11, 55).timestamp()
        noon = now + 300
        # With the legend above the strip, adjacent columns all sit at their true times alongside thunder.
        hours = [dict(at=noon, temp="8°", mph="5", gust="12"),
                 dict(at=noon + 10800, temp="9°", mph="15", gust="30", fog=True, thunder=True),
                 dict(at=noon + 21600, temp="10°", mph="6", gust="14")]
        tide = dict(ROWS[2]["chart"], start=now - 7200, end=now + 26 * 3600, hours=hours, marks=[])
        row, = scene.draw_rows([dict(chart=scene.read_chart(tide, now))], 0, 392, now)
        root = ET.fromstring("<svg>" + row.svg + "</svg>")
        words = set(root.itertext())
        self.assertEqual(len(root.findall(".//*[@class='thunder']")), 1)
        self.assertTrue({"N↑ · wind / gust mph", "Fog", "8°", "9°", "10°"} <= words)
        # Mid-strip ordinary column gives way to a colliding hazard column.
        mid = [dict(at=4, temp="100°", mph="20"), dict(at=5, temp="7°", low_vis=True), dict(at=7, temp="11°")]
        tide = dict(ROWS[2]["chart"], start=0, end=10, hours=mid, marks=[])
        row, = scene.draw_rows([dict(chart=scene.read_chart(tide, 0))], 0, 392, 0)
        words = set(ET.fromstring("<svg>" + row.svg + "</svg>").itertext())
        self.assertTrue({"Vis↓", "7°", "11°"} <= words)
        self.assertNotIn("100°", words)
        # When two warnings collide mid-strip, thunder keeps its readings and visibility keeps its warning.
        clash = [dict(at=4, temp="7°", low_vis=True, mph="12"), dict(at=4.5, temp="9°", thunder=True, mph="15")]
        tide = dict(ROWS[2]["chart"], start=0, end=10, hours=clash, marks=[])
        row, = scene.draw_rows([dict(chart=scene.read_chart(tide, 0))], 0, 392, 0)
        root = ET.fromstring("<svg>" + row.svg + "</svg>")
        words = set(root.itertext())
        self.assertEqual(len(root.findall(".//*[@class='thunder']")), 1)
        self.assertTrue({"N↑ · wind mph", "9°", "Vis↓"} <= words)
        self.assertNotIn("7°", words)

    def test_both_thunderstorms_show_at_the_right_edge(self):
        noon = datetime(2026, 1, 15, 12).timestamp()
        end = noon + 10800 + 120
        now = end - 26 * 3600
        hours = [dict(at=at, temp="10°", thunder=True) for at in (noon, noon + 10800)]
        tide = dict(ROWS[2]["chart"], start=now - 7200, end=end, hours=hours, marks=[], runs=[[[noon, 1], [end, 2]]])
        beach = dict(scene={}, rows=[dict(chart=tide)])
        for width in (1280, 1920):
            with self.subTest(width=width), patch("time.time", return_value=now):
                root = ET.fromstring(scene.render(dict(cards=[beach, BOARD["cards"][1]]), width, 799))
                bolts = root.findall(".//*[@class='thunder']")
                self.assertEqual(len(bolts), 2)
                first, last = [float(g.get("transform").split("(")[1].split()[0]) for g in bolts]
                curve = root.find(f".//{SVG}polyline").get("points").split()
                self.assertAlmostEqual(first, float(curve[0].split(",")[0]), delta=.1)
                self.assertAlmostEqual(last + 14, float(curve[-1].split(",")[0]), delta=.1)

    def test_visibility_warnings_clear_each_other_at_the_right_edge(self):
        last = 28 * 3600 - 120
        hours = [dict(at=at, temp="10°", low_vis=True, thunder=at == last) for at in (last - 10800, last)]
        tide = dict(ROWS[2]["chart"], end=last + 120, hours=hours, marks=[])
        row, = scene.draw_rows([dict(chart=scene.read_chart(tide, 0))], 0, 392, 0)
        root = ET.fromstring("<svg>" + row.svg + "</svg>")
        first, second = [float(t.get("x")) for t in root.iter("text") if t.text == "Vis↓"]
        bolt, = root.findall(".//*[@class='thunder']")
        self.assertEqual(float(bolt.get("transform").split("(")[1].split()[0]), second)
        self.assertLessEqual(first + 24, second)
        self.assertLessEqual(second + 24, 392)

    def test_header_legend_keeps_adjacent_warnings_and_units_on_narrow_strips(self):
        noon = datetime(2026, 1, 15, 12).timestamp()
        hours = [dict(at=noon, temp="8°", mph="15", gust="45", fog=True, thunder=True, shore="on"),
                 dict(at=noon + 10800, temp="9°", mph="15", gust="30", thunder=True)]
        marks = [dict(at=noon + 7200, value=4, text="High 14:00")]
        for now in (noon - 300, noon + 3600, noon + 9000):  # 11:55, 13:00, 14:30
            start = min(now - 7200, noon)
            tide = dict(ROWS[2]["chart"], start=start, end=now + 26 * 3600, hours=hours, marks=marks)
            for width in (392, 450, 520):
                with self.subTest(now=now, width=width):
                    row, = scene.draw_rows([dict(chart=scene.read_chart(tide, now))], 0, width, now)
                    root = ET.fromstring("<svg>" + row.svg + "</svg>")
                    labels = {node.text: node for node in root.iter("text")}
                    self.assertEqual(len(root.findall(".//*[@class='thunder']")), 2)
                    self.assertTrue({"Fog", "45", "8°", "9°", "30"} <= labels.keys())
                    units = next((t for t in labels if "mph" in t), None)
                    self.assertIsNotNone(units)
                    self.assertIn("wind", units)
                    self.assertIn("gust", units)
                    self.assertTrue({"onshore", "offshore"} <= labels.keys())
                    self.assertEqual(labels[units].get("y"), labels["onshore"].get("y"))
                    self.assertEqual(labels[units].get("y"), labels["offshore"].get("y"))
                    self.assertLess(float(labels[units].get("y")), float(labels["8°"].get("y")) - 10)
                    if "14:00" in labels:
                        self.assertLess(float(labels["45"].get("y")), float(labels["14:00"].get("y")) - 11)
                    for node in root.iter("text"):
                        self.assertGreaterEqual(float(node.get("x")), 0)
                        self.assertLessEqual(float(node.get("y")), row.height)
        # When the strip is too narrow for both units and the shore colour key, keep units and drop the colour key.
        tide = dict(ROWS[2]["chart"], start=noon, end=noon + 28 * 3600, hours=hours, marks=[])
        row, = scene.draw_rows([dict(chart=scene.read_chart(tide, noon))], 0, 180, noon)
        words = set(ET.fromstring("<svg>" + row.svg + "</svg>").itertext())
        self.assertTrue(any("mph" in w for w in words))
        self.assertTrue({"onshore", "offshore"}.isdisjoint(words))

    def test_lower_bound_gust_fits_without_truncation_and_counts_plus_in_width(self):
        hours = [dict(at=3 + i * 3, temp="", gust="105+", low_vis=True, thunder=True) for i in range(2)]
        tide = dict(ROWS[2]["chart"], end=28, hours=hours, marks=[])
        row, = scene.draw_rows([dict(chart=scene.read_chart(tide, 2))], 0, 392, 2)
        words = list(ET.fromstring("<svg>" + row.svg + "</svg>").itertext())
        self.assertEqual(words.count("105+"), 1)  # 4 chars + Vis↓ spans > 42 px, colliding with the neighbour
        self.assertFalse(any("…" in w for w in words))

    def test_rain_stops_above_low_tide_captions(self):
        hours = [dict(at=5, temp="8°", rain=1)]
        marks = [dict(at=5, value=0, text="Low 04:00")]
        tide = scene.read_chart(dict(ROWS[2]["chart"], marks=marks, hours=hours), 0)
        root = ET.fromstring("<svg>" + scene.chart(tide, 0, 0, 392, 110, 0) + "</svg>")
        bar = root.find(".//*[@class='rain']/rect")
        caption = root.find("text[.='04:00']")
        self.assertLessEqual(float(bar.get("y")) + float(bar.get("height")),
                             float(caption.get("y")) - float(caption.get("font-size")))

    @patch("time.time", return_value=5)
    def test_tide_strip_labels_time_and_wind_with_or_without_a_shore(self, _):
        for height, shore in product((799, 1080), (None, "on")):
            with self.subTest(height=height, shore=shore):
                hours = [dict(at=7, temp="8°", mph="14", shore=shore)]
                beach = dict(scene={}, rows=[dict(text="Tide", chart=dict(ROWS[2]["chart"], hours=hours))])
                root = ET.fromstring(scene.render(dict(cards=[beach]), 1280, height))
                self.assertTrue({"now", "N↑ · wind mph", "14", "Predicted ft MLLW"} <= set(root.itertext()))

    def test_daily_forecasts_keep_the_icon_and_temperatures_together(self):
        days = [dict(name=name, icon=collect.icon(code), low=i, high=10 + i)
                for i, (name, code) in enumerate(zip(("Mon", "Tue", "Wed", "Thu", "Fri"), (0, 2, 61, 95, 71)))]
        for width in (260, 392):
            with self.subTest(width=width):
                row, = scene.draw_rows(scene.read_rows([dict(days=days)], 0), 0, width, 0)
                root = ET.fromstring("<svg>" + row.svg + "</svg>")
                icons = root.findall(".//*[@data-icon]")
                self.assertEqual([icon.get("data-icon") for icon in icons], [day["icon"] for day in days])
                labels = root.findall("text")
                self.assertEqual(len(labels), 10)
                for i, icon in enumerate(icons):
                    name, temp = labels[2 * i:2 * i + 2]
                    self.assertEqual(name.text, days[i]["name"])
                    self.assertIn(f"{i}°", temp.text)
                    self.assertIn(f"{10 + i}°", temp.text)
                    if width == 392:
                        left = i * width / 5
                        for x in (icon.get("transform").split("(")[1].split()[0], name.get("x"), temp.get("x")):
                            self.assertTrue(left - .1 <= float(x) < left + width / 5)

    def test_wind_key_clears_a_high_tide_at_the_left_edge(self):
        data = dict(ROWS[2]["chart"], runs=[[[0, 4], [10, 1]]], hours=[dict(at=5, temp="12°", shore="on")])
        root = ET.fromstring("<svg>" + scene.chart(scene.read_chart(data, 0), 0, 0, 392, 110, 0) + "</svg>")
        top = float(root.find("polyline").get("points").split()[0].split(",")[1])
        labels = {node.text: float(node.get("y")) for node in root.iter("text")}
        for key in ("onshore", "offshore"):
            self.assertLessEqual(labels[key], top - 8)

    def test_next_forecast_clears_key_and_neighbour(self):
        now = datetime(2026, 1, 15, 11, 55).timestamp()
        noon = now + 300
        hours = [{"at": noon, "temp": "-12°", "icon": "cloud.bolt.rain.fill", "mph": "45", "from": 90,
                  "shore": "on", "rain": .9},
                 {"at": noon + 10800, "temp": "8°", "icon": "sun.max.fill", "mph": "6"},
                 {"at": noon + 32400, "temp": "9°", "icon": "moon.fill", "mph": "5"}]
        tide = dict(ROWS[2]["chart"], start=now - 7200, end=now + 26 * 3600, hours=hours,
                    runs=[[[now - 7200, 1], [noon, 2], [now + 26 * 3600, 3]]], marks=[])
        beach = dict(title="Beach", scene={}, rows=[dict(chart=tide)])
        for width in (1536, 1707):
            with self.subTest(width=width), patch("time.time", return_value=now):
                root = ET.fromstring(scene.render(dict(cards=[beach, BOARD["cards"][1]]), width, 799))
                labels = {t.text: float(t.get("x")) for t in root.iter(SVG + "text")}
                ys = {t.text: float(t.get("y")) for t in root.iter(SVG + "text")}
                self.assertTrue({"N↑ · wind mph", "onshore", "offshore", "-12°", "45", "8°", "9°", "5"} <= labels.keys())
                storm, second, *_ = [float(g.get("transform").split("(")[1].split()[0])
                              for g in root.findall(".//*[@data-icon]")]
                self.assertIsNotNone(root.find(".//*[@data-icon='cloud.bolt.rain.fill']"))
                self.assertIn("rotate(270)", root.find(".//*[@class='wind']").get("transform"))
                self.assertLess(ys["N↑ · wind mph"], ys["-12°"] - 10)
                self.assertGreaterEqual(second, storm + 40)
                peak = float(root.find(f".//{SVG}polyline").get("points").split()[1].split(",")[0])
                self.assertAlmostEqual(storm, peak, delta=.1)
                rain = root.find(f".//*[@class='rain']/{SVG}rect")
                self.assertAlmostEqual(float(rain.get("x")) + 2, peak, delta=.1)
                self.assertAlmostEqual(labels["12h"] + 11.5, peak, delta=.1)

    def test_wind_without_a_shore_has_no_key_and_calm_has_no_arrow(self):
        hours = [{"at": 3, "temp": "13°", "mph": "0", "from": 90}, {"at": 7, "temp": "13°", "mph": "7", "from": 180}]
        beach = dict(title="Beach", scene=dict(faces=180), rows=[dict(chart=dict(ROWS[2]["chart"], hours=hours))])
        with patch("time.time", return_value=1):
            root = ET.fromstring(scene.render(dict(cards=[beach]), 1280, 799))
        words = set(root.itertext())
        self.assertFalse({"onshore", "offshore"} & words)
        self.assertTrue({"0", "7"} <= words)
        self.assertEqual(len(root.findall(".//*[@class='wind']")), 1)

    @patch("time.time", return_value=1000)
    def test_stale_tides_drop_only_past_turns(self, _):
        marks = [dict(at=at, value=1, text=text) for at, text in [(999, "Low past"), (1000, "High due"), (1001, "Low next")]]
        tide = dict(ROWS[2]["chart"], end=2000, marks=marks)
        for hours in (None, [dict(at=1000, temp="8°", icon="sun.max.fill")]):
            with self.subTest(hours=hours):
                card = dict(title="Beach", rows=[dict(chart=dict(tide, hours=hours))])
                root = ET.fromstring(scene.render(dict(generated=1, cards=[card]), 1280, 799))
                words = " ".join(root.itertext())
                self.assertIn("Not updated", words)
                self.assertNotIn("past", words)
                self.assertIn("due", words)
                self.assertIn("next", words)

    def test_tide_mark_uses_render_time_only_inside_chart(self):
        board = dict(generated=2, cards=[dict(title="Beach", scene={}, rows=[ROWS[2]])])
        for now in (-1, 5, 11):
            with self.subTest(now=now), patch("time.time", return_value=now) as clock:
                root = ET.fromstring(scene.render(board, 1280, 799))
                clock.assert_called_once_with()
                marks = [float(t.get("x")) for t in root.iter(SVG + "text") if t.text == "now"]
                # At 5 the mark is halfway across the card, with the label just to its right.
                self.assertEqual(marks, [420 / 2 + 3] if now == 5 else [])

    def tide_chart(self, run, now, combined=True):
        hours = [dict(at=5, temp="8°")] if combined else []
        data = scene.read_chart(dict(ROWS[2]["chart"], runs=[run], marks=[], hours=hours), now)
        return ET.fromstring("<svg>" + scene.chart(data, 0, 0, 100, 90, now) + "</svg>")

    @patch("time.time", return_value=5)
    def test_lone_zero_tide_sample_draws_the_current_dot(self, _):
        card = dict(rows=collect.tide_row([], [(5, 0)], 5))
        root = ET.fromstring(scene.render(dict(cards=[card]), 1280, 750))
        self.assertIsNotNone(root.find(f".//{SVG}circle[@r='3']"))

    def test_rejected_tide_sample_breaks_the_curve_and_hides_the_dot(self):
        root = self.tide_chart([[0, 1], [2, 2], [5, None], [8, 2], [10, 3]], now=5)
        self.assertIsNone(root.find("circle"))
        self.assertEqual([line.get("points") for line in root.findall("polyline")],
                         ["0.0,68.0 20.0,61.0", "80.0,61.0 100.0,54.0"])

    def test_non_increasing_tide_time_splits_the_curve_with_one_dot(self):
        for at in (5, 4):
            with self.subTest(at=at):
                root = self.tide_chart([[0, 1], [5, 1], [at, 3], [10, 3]], now=5)
                self.assertEqual([line.get("points") for line in root.findall("polyline")],
                                 ["0.0,68.0 50.0,68.0", f"{at * 10}.0,54.0 100.0,54.0"])
                self.assertEqual([(dot.get("cx"), dot.get("cy")) for dot in root.findall("circle")],
                                 [("50.0", "54.0")])

    def test_overlapping_tide_dot_at_the_chart_end_takes_the_first_run(self):
        root = self.tide_chart([[5, 1], [15, 1], [5, 3], [15, 3]], now=10)
        self.assertEqual([dot.get("cy") for dot in root.findall("circle")], ["68.0"])

    def test_tide_dot_reads_the_samples_as_sent_not_the_clipped_curve(self):
        for run, height in (([[5, 1], [10, 1], [15, 1], [5, 3], [15, 3]], "68.0"),
                            ([[0, 1], [10, 1], [10, 3], [20, 3]], "54.0"),
                            ([[0, 1], [10, 1], [10, 3]], "54.0"),
                            ([[0, 1], [5, 1], [10, 3]], "54.0")):
            with self.subTest(run=run):
                root = self.tide_chart(run, now=10)
                self.assertEqual([dot.get("cy") for dot in root.findall("circle")], [height])

    def test_combined_tide_dot_stays_inside_the_chart_span(self):
        for now in (-1, 0, 10, 11):
            with self.subTest(now=now):
                root = self.tide_chart([[-5, 0], [15, 4]], now)
                self.assertEqual(len(root.findall("circle")), int(0 <= now <= 10))

    def test_tide_curve_meets_the_interpolated_height_at_both_edges(self):
        run = [[-10, 4], [-5, 0], [15, 4], [20, 0]]
        standalone = self.tide_chart(run, now=5, combined=False)
        self.assertEqual(standalone.find("polyline").get("points"), "0.0,49.0 100.0,27.0")
        for now, edge in ((0, 0), (10, -1)):
            with self.subTest(now=now):
                root = self.tide_chart(run, now)
                points = root.find("polyline").get("points").split()
                self.assertEqual(points, ["0.0,68.0", "100.0,54.0"])
                dot = root.find("circle")
                self.assertEqual(points[edge], f"{dot.get('cx')},{dot.get('cy')}")

    def test_forecast_has_no_now_mark(self):
        chart = dict(ROWS[2]["chart"], kind="heat")
        root = ET.fromstring("<svg>" + scene.chart(chart, 0, 0, 400, 90, now=5) + "</svg>")
        self.assertEqual(len(root.findall("polyline")), 1)  # only the forecast curve
        self.assertNotIn("now", list(root.itertext()))

    def test_close_tide_captions_fit_at_both_edges(self):
        marks = [dict(at=at, value=value, text=f"{turn} {at:02}:00", detail=f"{value}.0 ft")
                 for at, value, turn in [(1, 4, "High"), (2, 4, "High"), (9, 0, "Low"), (10, 0, "Low")]]
        for width, combined in product((160, 392), (False, True)):
            with self.subTest(width=width, combined=combined):
                hours = [dict(at=5, temp="8°")] if combined else []
                data = scene.read_chart(dict(ROWS[2]["chart"], marks=marks, hours=hours), now=0)
                root = ET.fromstring("<svg>" + scene.chart(data, 20, 0, width, 110, now=0) + "</svg>")
                for high, times in ((True, ("01:00", "02:00")), (False, ("09:00", "10:00"))):
                    left = 20
                    for time in times:
                        node, = [t for t in root.findall("text") if time in t.text]
                        x = float(node.get("x"))
                        self.assertGreaterEqual(x, left - .1)
                        left = x + len(node.text) * 6.6 + 6
                        if width == 392:
                            self.assertTrue(node.text.endswith(" ft"))
                    self.assertLessEqual(left - 6, 20 + width + .1)

    def test_tide_now_label_fits_at_right_edge(self):
        root = ET.fromstring("<svg>" + scene.chart(ROWS[2]["chart"], 20, 0, 400, 90, now=9.9) + "</svg>")
        label = root.find("text[.='now']")
        self.assertEqual(label.get("text-anchor"), "end")
        self.assertEqual(float(label.get("x")), 20 + 400 * .99 - 3)

    @patch("time.time", return_value=0)
    def test_now_and_turn_captions_stay_apart(self, _):
        for turns, height in (([(1800, 4, "H"), (23400, 0, "L"), (45000, 6, "H")], 3.9),
                              ([(1800, 0, "L"), (23400, 6, "H"), (45000, 0, "L")], 0.1),
                              ([(60, 13, "H"), (22320, 0, "L"), (44700, 13, "H")], 13),
                              ([(9000, 4, "H"), (31320, 0, "L"), (53640, 6, "H")], 3.9),
                              ([(9000, 4, "H"), (31320, 0, "L"), (53640, 6, "H")], None),
                              ([(60, 11, "H"), (22320, 0, "L"), (44700, 11, "H")], None)):
            with self.subTest(turns=turns):
                card = dict(rows=collect.tide_row(turns, [] if height is None else [(0, height)], 0))
                root = ET.fromstring(scene.render(dict(cards=[card]), 1280, 750))
                spans = {}
                for node in root.iter(SVG + "text"):
                    if node.text == "now" or node.text.startswith(("High", "Low")):
                        x, wide = float(node.get("x")), len(node.text) * 5.5  # under librsvg's 11 px advance
                        left = x - wide if node.get("text-anchor") == "end" else x
                        spans[node.text, left] = (left, left + wide, float(node.get("y")))
                self.assertIn("now", [name for name, _ in spans])
                for (one, a), (other, b) in itertools.combinations(spans.items(), 2):
                    self.assertTrue(abs(a[2] - b[2]) >= 11 or a[1] <= b[0] or b[1] <= a[0], (one, a, other, b))

    def test_fully_clipped_runs_are_absent_before_layout(self):
        chart = dict(ROWS[2]["chart"], runs=[[[-5, 1], [0, 2]], [[10, 2], [15, 3]]], marks=[])
        self.assertIsNone(scene.read_chart(chart, now=5))

    def test_overflowing_time_span_is_absent_before_layout(self):
        chart = dict(ROWS[2]["chart"], start=-1e308, end=1e308, runs=[[[0, 1], [10, 3], [1e308, 3]]])
        card = dict(title="Beach", rows=[dict(text="Alert", color="bad")])
        expected = scene.render(dict(cards=[card]), 1280, 799)
        card["rows"].insert(0, dict(chart=chart))
        self.assertEqual(scene.render(dict(cards=[card]), 1280, 799), expected)

    def test_overflowing_tide_range_uses_fallback(self):
        extremes = dict(low=-1e308, high=1e308)
        chart = dict(ROWS[2]["chart"], **extremes, runs=[[[0, -1e308], [10, 1e308]]])
        data = dict(tide=dict(TIDE, **extremes, height=1e308), waves=WAVES)
        beach = dict(title="Beach", scene=data, rows=[dict(chart=chart)])
        root = ET.fromstring(scene.render({"cards": [beach]}, 1536, 830))
        self.assertIn("8 s", list(root.itertext()))
        self.assertNotRegex(ET.tostring(root, encoding="unicode"), r"\b(?:nan|inf)\b")

    @patch("time.time", return_value=1000)
    def test_stale_board_warns_after_five_minutes(self, _):
        for at, stale in ((None, False), (700, False), (699, True), (0, True)):
            root = ET.fromstring(scene.render(dict(BOARD, generated=at), 1536, 830))
            words = list(root.itertext())
            self.assertEqual("Not updated" in words, stale)
            self.assertIn("Beach", words)
            if stale:
                self.assertLess(words.index("Not updated"), words.index("Beach"))
                self.assertIn("see the log", " ".join(words))

    def test_spare_sightings_give_way_to_fish(self):
        rows = [dict(text="Warning", color="warn"), {"chart": ROWS[2]["chart"]}]
        for title, group, count, keep in (("Wildlife", "Wildlife", 12, 3), ("Seasonal catch chances", "Fish", 7, 2)):
            rows.append(dict(text=title, columns=["low", "range", "high", "now"]))
            rows.extend(dict(text=f"{group} {i}", season=ROWS[1]["season"], note="peak", spare=i > keep)
                        for i in range(1, count + 1))
        board = {"cards": [dict(title="Beach", scene={}, rows=rows)]}
        words = list(ET.fromstring(scene.render(board, 1536, 830)).itertext())
        for text in ("Wildlife 3", "Seasonal catch chances", "Fish 2"):
            self.assertIn(text, words)
        self.assertNotIn("Wildlife 4", words)
        taller = list(ET.fromstring(scene.render(board, 1536, 900)).itertext())
        self.assertIn("Wildlife 4", taller)
        self.assertNotIn("Fish 3", taller)
        self.assertIn("Fish 7", list(ET.fromstring(scene.render(board, 1536, 1800)).itertext()))

    def test_season_headings_trends_and_flat_ranges(self):
        animals = [dict(name=icon, icon=icon, chance=chances) for icon, chances in (
            ("coquina", [22] * 12), ("whiting", [30] + [60] * 11), ("flounder", [60] + [30] * 11))]
        rows, _ = collect.animals(animals, datetime(2026, 1, 16))
        card = dict(title="Beach", scene={}, rows=rows)
        root = ET.fromstring(scene.render(dict(cards=[card]), 1280, 900))
        words = list(root.itertext())
        for title in ("low", "range", "high", "now"):
            self.assertEqual(words.count(title), 2)
        for text in ("Seasonal catch chances", "↑", "↓", *(r["detail"] for r in rows if "columns" in r)):
            self.assertIn(text, words)
        row = next(g for g in root.iter(SVG + "g") if g.find(f"{SVG}text[.='coquina']") is not None)
        self.assertEqual(list(row.itertext()), ["coquina", "22%"])
        self.assertIsNone(row.find(SVG + "rect"))
        self.assertIsNone(row.find(SVG + "circle"))

    def test_tide_turn_drops_direction_but_keeps_the_reading(self):
        tide = dict(TIDE, station="Station")
        drawn = scene.read_scene(dict(tide=tide), tide["at"])["tide"]
        self.assertTrue({"to", "until", "togo"}.isdisjoint(drawn))
        self.assertEqual((drawn["level"], drawn["station"]), (tide["level"], tide["station"]))

    def test_countdowns_update_and_expire_at_draw_time(self):
        sky = load("sky")
        with patch.object(sky, "crossings", return_value=[(1060, False)]):
            data = collect.sky_now(sky, dict(lat=40, lon=-75), 1000)
        data.update(collect.tide_now([(910, 2, "H"), (1090, 0, "L")], [], 1000))
        board = dict(cards=[dict(title="Beach", scene=data)])
        for now in (1000, 1030, 1060, 1091):
            with patch("time.time", return_value=now):
                for height in (600, 830):
                    text = scene.render(board, 1536, height)
                    self.assertEqual("low water in 1m" in text, now <= 1030)
                    self.assertEqual("low water in 0m" in text, now == 1060)
                    self.assertIn(data["tide"]["level"], text)
                    for name in ("moonset", "sunset"):
                        self.assertEqual(name + " 1m" in text, height == 830 and now == 1000)
                        self.assertEqual(name + " 0m" in text, height == 830 and now == 1030)

    def test_moon_countdown_clears_wind(self):
        wind = dict(speed=10, toward=30, text="10 mph, gusts 15 mph")
        moon = dict(BODY, bearing=-60, up=60, text="moonset 10h 40m")
        data = dict(wind=wind, moon=moon, faces=0, air=dict(detail="clouds"))
        beach = scene.Beach(data, 520, 414, "b")
        root = ET.fromstring(beach.draw("Beach"))
        labels = {t.text: (float(t.get("x")), float(t.get("y")), len(t.text) * 6.82, 15)
                  for t in root.iter("text")}
        self.assertTrue(scene.free(labels[moon["text"]], [labels[wind["text"]]]))

    def test_habitats_and_exclusions(self):
        homes = dict(osprey="sky", bird="sky", gannet="sea", dolphin="sea", sanderling="edge", seal="sand",
                     whelk="finds", flounder="water")
        life = [{"icon": icon, "chance": 30} for icon in (*homes, "fiddler", "egret", "sparkles")]
        root = self.picture(life=life)
        self.assertEqual({g.get("data-icon"): g.get("data-habitat") for g in root.findall(".//*[@data-icon]")}, homes)
        self.assertEqual(ET.tostring(root), ET.tostring(self.picture(life=life)))
        self.assertIsNotNone(root.find(f".//*[@data-icon='bird']/{SVG}path"))  # flying silhouette

    def test_daytime_sightings(self):
        birds = {"osprey", "gannet", "pelican", "royaltern"}
        daytime = birds | {"monarch", "butterfly"}
        life = [dict(icon=name, chance=30) for name in sorted(daytime | {"seal"})]
        for up, kind, visible in ((-5, "", daytime), (-12, "", set()), (45, "storm", set()),
                                  (45, "rain", birds), (45, "snow", birds)):
            with self.subTest(up=up, kind=kind):
                root = self.picture(sun=dict(BODY, up=up, below=up < 0), air=dict(kind=kind), life=life)
                self.assertEqual({g.get("data-icon") for g in root.findall(".//*[@data-icon]")}, visible | {"seal"})

    def test_relative_sizes_even_at_opposite_sighting_chances(self):
        def size(icon, chance):
            root = self.picture(life=[dict(icon=icon, chance=chance)])
            group = root.find(f".//*[@data-icon='{icon}']")
            return float(group.get("transform").split("scale(")[1].rstrip(")"))

        self.assertGreater(size("horseshoe", 5), size("sanderling", 40))
        large = min(size(name, 5) for name in ("sanderling", "osprey", "whale", "seal"))
        for name in ("monarch", "butterfly", "shell", "coquina", "molecrab", "ghostcrab", "combjelly"):
            with self.subTest(icon=name):
                self.assertLess(size(name, 40), large * .8)
        drum = min(size(name, 5) for name in ("reddrum", "blackdrum"))
        for name in ("spot", "whiting", "croaker", "pompano", "puffer", "mullet"):
            with self.subTest(icon=name):
                self.assertLess(size(name, 40), drum)

    def test_laughing_gull_plumage_follows_render_time(self):
        for month in (3, 4, 9, 10):
            data = scene.read_scene(dict(life=[dict(icon="laughinggull", chance=30)]), datetime(2026, month, 15).timestamp())
            gull = ET.fromstring(scene.Beach(data, 420, 600, "b").draw("Beach")).find(".//*[@data-icon]")
            self.assertEqual(gull.find(".//*[@fill='#ee4340']") is not None, 4 <= month <= 9)

    def test_bottom_fish_follow_the_bed_or_stay_in_the_list(self):
        for icon in ("flounder", "whiting"):
            with self.subTest(icon=icon):
                life = [dict(icon=icon, chance=30)] * 20
                beach = scene.Beach(dict(life=life), 420, 600, "b")
                def bed(x):
                    return 180 if x < 310 else 240
                beach.inhabit({"water": (200, 50, 210, 190)}, bed)
                self.assertTrue(1 < len(beach.held) < len(life))
                for x, y, w, h in beach.held:
                    self.assertAlmostEqual(bed(x + w / 2) - (y + h), 3)
                self.assertEqual(len(life), 20)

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
        root = self.picture(sun=dict(BODY, bearing=110), moon=dict(BODY, below=True, limb=35,
                                                                  rise=-45, text="moonrise 2h"), faces=0, shore_faces=0)
        words = [node.text for node in root.iter(SVG + "text")]
        for word in ("sunset 4h, behind you", "moonrise 2h", "NW", "N", "NE"):
            self.assertIn(word, words)
        self.assertNotIn("E", words)
        self.assertIsNone(root.find(".//*[@transform='rotate(-55)']"))
        self.assertIsNotNone(root.find(f".//{SVG}circle[@stroke='#dfe3f5'][@fill='none'][@r='4']"))
        self.assertNotIn("sunset 4h", "".join(self.picture(sun=dict(BODY, below=True)).itertext()))

    def test_default_sky_view_does_not_imply_a_shore_direction(self):
        root = self.picture(sun=dict(BODY, bearing=110), faces=180, shore_faces=None)
        self.assertIn("sunset 4h", list(root.itertext()))
        self.assertTrue({"SE", "S", "SW"}.isdisjoint(root.itertext()))

    def test_reflections_and_stars(self):
        for up, cloud, expected in [(54, .74, True), (55, .74, False), (54, .75, False)]:
            root = self.picture(sun=dict(BODY, up=up), air=dict(cloud=cloud))
            self.assertEqual(root.find(".//*[@class='reflection']") is not None, expected)
        night = self.picture(sun=dict(BODY, up=-12, below=True, past=[[[0], []]]), air=dict(cloud=0))
        self.assertIsNotNone(night.find(".//*[@class='stars']"))
        self.assertIsNone(self.picture(air=dict(kind="fog")).find(".//*[@class='stars']"))

    def test_unknown_sky_keeps_positions_without_light(self):
        for data in ({}, dict(air=dict(text="10°C"))):
            with self.subTest(data=data):
                day = self.picture(sun=BODY, **data)
                night = self.picture(sun=dict(BODY, up=-12, below=True), moon=dict(BODY, text="moonset 2h"), **data)
                self.assertIsNotNone(day.find(f".//{SVG}circle[@stroke='#ffe0a0']"))
                self.assertIsNotNone(night.find(f".//{SVG}circle[@stroke='#f5e9cf']"))
                self.assertIsNone(day.find(f".//{SVG}radialGradient"))
                self.assertIsNone(night.find(".//*[@class='stars']"))
                self.assertNotIn("puff)", ET.tostring(day, encoding="unicode"))
                for root in (day, night):
                    self.assertIsNone(root.find(".//*[@class='reflection']"))

    def test_moonlight_follows_illumination_but_the_countdown_remains(self):
        for lit in (.1, .9):
            root = self.picture(moon=dict(BODY, below=True, rise=-45, text="moonrise 2h", lit=lit))
            self.assertIn(f"moonrise 2h, {lit:.0%} lit", list(root.itertext()))
        for lit in (0, .019, .02, .25, 1):
            moon = dict(BODY, text="moonset 2h", lit=lit, limb=35)
            root = self.picture(moon=moon, air=dict(cloud=.2))
            self.assertIn(moon["text"], list(root.itertext()))
            disc = root.find(".//*[@transform='rotate(-55)']")
            self.assertIsNotNone(disc)
            self.assertIsNotNone(disc.find(SVG + "circle"))
            self.assertEqual(disc.find(SVG + "path") is not None, lit >= .02)
            reflection = root.find(".//*[@class='reflection']")
            if lit < .02:
                self.assertIsNone(reflection)
            else:
                self.assertAlmostEqual(float(reflection.get("opacity")), .3 * lit * .8)

    @patch("time.time", return_value=5)
    def test_compact_beach_keeps_readings_and_alerts(self, _):
        beach = dict(BOARD["cards"][0], rows=[dict(text="Alert", color="warn"), *ROWS])
        root = ET.fromstring(scene.render({"cards": [beach]}, 1280, 799))
        self.assertIsNone(root.find(".//*[@class='reflection']"))
        words = list(root.itertext())
        self.assertLess(words.index("Alert"), words.index("low in 4h"))
        labels = {node.text: node.get("x") for node in root.iter(SVG + "text")}
        self.assertEqual(labels["low in 4h"], labels["Alert"])
        for text in ("low in 4h", "model seas 1.6 ft", "Modelled water 12°C", "High 02:08"):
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

    def test_sandy_bed_and_unmarked_wave_orbits(self):
        root = self.picture(waves=WAVES)
        self.assertIsNotNone(root.find(f".//{SVG}ellipse[@stroke='#bfeaf5']"))
        self.assertIsNone(root.find(f".//{SVG}ellipse[@fill='#bfeaf5'][@rx='1.50']"))
        self.assertIsNone(root.find(".//*[@stroke='#5f8f6a']"))

    def test_only_visible_wave_heights_break(self):
        for height in (0, 0.04, 0.1):
            waves = collect.sea_now({"current": dict(wave_height=height, wave_period=8)})["waves"]
            root = self.picture(waves=waves)
            self.assertIn(waves["text"], list(root.itertext()))
            self.assertEqual(any(node.get("id", "").endswith("breaker") for node in root.iter()), height == 0.1)
            self.assertEqual("breaks" in waves, height == 0.1)

    @patch("time.time", return_value=50)
    def test_tide_datum_and_estimate_in_both_layouts(self, _):
        for height, curve in product((799, 1080), ([], [(0, 1), (100, 3)])):
            with self.subTest(height=height, curve=curve):
                data = collect.tide_now([(0, 1, "L"), (100, 3, "H")], curve, 50)
                root = ET.fromstring(scene.render(dict(cards=[dict(scene=data)]), 1280, height))
                words = " ".join(root.itertext())
                self.assertIn("Predicted ft MLLW", words)
                self.assertIn("2.0 ft", words)
                self.assertEqual("estimated" in words, not curve)

    def test_modelled_water_and_cold_threshold_in_each_layout(self):
        for height, year, temp in product((799, 1080), (False, True), (12, 15, 15.1)):
            with self.subTest(height=height, year=year, temp=temp):
                data = dict(water_c=temp, waves=WAVES)
                if year:
                    data["water"] = dict(YEAR, now=temp, text=f"{temp:.0f}°C")
                root = ET.fromstring(scene.render(dict(cards=[dict(scene=data)]), 1280, height))
                words = " ".join(root.itertext()).lower()
                self.assertIn("modelled", words)
                self.assertEqual("cold water" in words, temp <= 15)

    def test_water_measurements(self):
        tide = {"height": 3, "low": 0, "high": 6, "from": 1, "to": 5, "rising": True, "level": "3 ft",
                "top": "5 ft", "bottom": "1 ft", "until": "high water in 3h", "togo": "2 of 4 ft to go"}
        words = list(self.picture(waves=dict(WAVES, offshore=2.5), tide=tide, water_c=12).itertext())
        for word in ("130 ft", "328 ft offshore", "8 s", "10 ft", "12°C top", "5 ft", "1 ft", tide["until"], tide["togo"]):
            self.assertIn(word, words)
        words = list(self.picture(waves=dict(WAVES, offshore=1.1), water=YEAR, water_c=12).itertext())
        self.assertNotIn("328 ft offshore", words)
        self.assertNotIn("12°C top", words)
        self.assertIn("20°", words)

    def section(self, tide, waves, water=None):
        beach = scene.Beach(dict(tide=tide, waves=waves, water_c=12, water=water), 420, 414, "b")
        return ET.fromstring(beach.draw("Beach"))

    def dimensions(self, root):
        # Position and length of each vertical dimension, from its first tick to its second.
        return [(float(m[1]), float(m[3]) - float(m[2])) for p in root.iter("path")
                if (m := re.match(r"M([\d.]+) ([\d.]+)L\1 ([\d.]+)M", p.get("d")))]

    def test_offshore_labels_leave_waves_on_the_tide_scale(self):
        for feet in (2, 5):
            root = self.section(dict(TIDE, height=6), dict(WAVES, offshore=2.5, height=feet))
            (_, tide), (_, wave), _ = self.dimensions(root)
            self.assertAlmostEqual(wave / tide, feet / 6)

    def test_offshore_height_stays_visible_when_the_drawing_is_depth_limited(self):
        root = self.section(TIDE, dict(WAVES, height=13, text="13.0 ft"))
        (_, tide), (_, wave), *_ = self.dimensions(root)
        self.assertGreater(wave, 0)
        self.assertLess(wave / tide, .78 * 10 / 6)  # the trough is over shallower water
        for reading in ("model seas 13.0 ft", "assumed depth 10 ft"):
            self.assertIn(reading, " ".join(root.itertext()))

    def test_height_guide_starts_at_the_measured_crest(self):
        root = self.section({}, dict(WAVES, height=13))
        guide, = root.findall(".//path[@stroke-dasharray='2 3']")
        span, = [p.get("d") for p in root.iter("path") if "m0 -4v8" in p.get("d")]
        second = span.split("L")[1].split()[0]  # right tick of the wavelength
        self.assertTrue(guide.get("d").startswith(f"M{second} "))

    def test_breakers_use_unrounded_depth_even_without_a_period(self):
        for extra in ({}, {"wave_period": 8}):
            with self.subTest(extra=extra):
                data = collect.sea_now({"current": dict(wave_height=2, **extra)}, depth=.1)
                card, = scene.read_board(dict(cards=[dict(scene=data)]), 0)
                beach = scene.Beach(card["scene"], 420, 414, "b")
                self.assertAlmostEqual(beach.swell, .78 * .1 / .3048)
                self.assertEqual(beach.waves["depth"], "0 ft")

    def test_breakers_stop_growing_at_the_assumed_depth_limit(self):
        def breakers(height):
            beach = scene.Beach(dict(waves=dict(WAVES, height=height, depth="2 ft", depth_ft=2)), 420, 414, "b")
            beach.sea()
            return beach.out
        self.assertEqual(breakers(13), breakers(.78 * 2))
        self.assertNotEqual(breakers(1), breakers(13))

    def test_low_tide_depth_reaches_the_labelled_depth(self):
        (_, tide), _, (x, depth) = self.dimensions(self.section(TIDE, WAVES))
        self.assertGreaterEqual(x, 0.86 * 420)  # the bed first reaches full depth here
        self.assertAlmostEqual(depth / tide, 10 / 6, delta=0.02)

    def test_depth_text_survives_a_collision_with_the_period(self):
        for height, waves in ((3, WAVES), (0, dict(WAVES, period=12, every="12 s"))):
            with self.subTest(height=height):
                root = self.section(dict(TIDE, height=height), waves)
                self.assertEqual(len(self.dimensions(root)), 2)
                self.assertIn("10 ft", list(root.itertext()))

    def test_depth_beyond_the_scale_is_text_only(self):
        for depth, count in ((40, 3), (41, 2)):
            with self.subTest(depth=depth):
                root = self.section(TIDE, dict(WAVES, depth=f"{depth} ft", depth_ft=depth))
                self.assertEqual(len(self.dimensions(root)), count)
                self.assertIn(f"{depth} ft", list(root.itertext()))

    def label_bottoms(self, root):
        """Check the boxes of the rendered labels, including those anchored at the right."""
        boxes, bottoms = [], {}
        for node in root.iter("text"):
            size = int(node.get("font-size"))
            width = len(node.text) * size * (0.69 if node.get("font-weight") else 0.62)
            x = float(node.get("x")) - (width if node.get("text-anchor") else 0)
            y = float(node.get("y")) - size
            rect = (x, y, width, size + 4)
            self.assertTrue(scene.free(rect, boxes), node.text)
            boxes.append(rect)
            bottoms[node.text] = y + size + 4
        return bottoms

    def test_small_tide_clears_the_depth_caption(self):
        tide = collect.tide_now([(0, 0, "L"), (21600, 1, "H")], [], 16200)["tide"]
        labels = self.label_bottoms(self.section(tide, dict(WAVES, height=.5, text="0.5 ft")))
        self.assertIn(tide["level"], labels)
        self.assertIn("assumed depth", labels)

    def test_swell_labels_fit_above_temperature(self):
        waves = dict(WAVES, height=25, text="25.0 ft", offshore=2.5, period=12, every="12 s")
        for height in (0, 6):
            for water in (None, YEAR):
                with self.subTest(height=height, water=water):
                    tide = dict(TIDE, height=height, level=f"{height}.0 ft", station="Station")
                    bottoms = self.label_bottoms(self.section(tide, waves, water))
                    self.assertIn("12°C" if water else "12°C top", bottoms)
                    self.assertIn("10 ft", bottoms)
                    self.assertLessEqual(max(bottoms.values()), 414)
                    self.assertLessEqual(bottoms["Station"], 414 - 27)
                    self.assertLessEqual(bottoms["12 s"], 414 - 41)

    def test_a_long_card_leaves_the_ones_below_it_in_sight(self):
        board = {"cards": [{"title": title, "column": 3, "rows": [{"text": "x\ufffe"}] * count}
                           for title, count in (("Agents", 60), ("Tokens", 3), ("Forecast", 3))]}
        root = ET.fromstring(scene.render(board, 1536, 830))
        text = [node.text for node in root.iter(SVG + "text")]
        self.assertLessEqual({"Agents", "Tokens", "Forecast"}, set(text))

    def test_empty_board(self):
        for board in (None, {}, {"cards": None}, {"cards": 1}, {"cards": [None, {}, {"rows": [{}]}]}):
            with self.subTest(board=board):
                root = ET.fromstring(scene.render(board, 800, 600))
                self.assertIn("no data", " ".join(root.itertext()).lower())
                self.assertIsNotNone(root.find(SVG + "rect"))

    def test_empty_board_on_a_narrow_screen(self):
        root = ET.fromstring(scene.render(None, 320, 640))
        self.assertIn("No data", list(root.itertext()))

    def test_long_text_is_cut(self):
        self.assertEqual(scene.fit("a" * 50, 10, 60), "a" * 9 + "…")
        self.assertEqual(scene.fit("abc", 10, 0), "")


if __name__ == "__main__":
    unittest.main()
