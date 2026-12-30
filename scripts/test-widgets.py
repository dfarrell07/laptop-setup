#!/usr/bin/env python3
"""Tests for roles/desktop/files/widgets/collect.py, what the macOS desktop widgets show. No network."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('collect', ROOT / 'roles/desktop/files/widgets/collect.py')
collect = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collect)

NOW = 1_800_000_000


def utc(*when):
    return dt.datetime(*when, tzinfo=dt.timezone.utc).timestamp()


def account(target, pools, state='ahead', age=5):
    return {'target': target, 'age': age, 'plan': [{'state': state}],
            'pools': [{'left': left, 'window': window, 'reset': NOW + reset} for left, window, reset in pools]}


READING = collect.load('tokens', ROOT / 'roles/desktop/files/bar-tokens.py').reading
SKY = collect.load('sky')


class CollectTests(unittest.TestCase):
    def test_tokens_shows_idle_subscriptions_and_flags_quota_about_to_lapse(self):
        week, five = 604800, 18000
        card = collect.tokens_card({'accounts': [
            account('on-pace', [(60, five, 3600), (64, week, 6 * 86400)]),
            account('lapsing', [(98, week, 40 * 3600)], 'behind'),
            account('behind', [(90, week, 5 * 86400)], 'behind'),
            account('five-hour', [(3, five, 3600), (80, week, 5 * 86400)]),
            account('spent', [(0, week, 86400)]),
            account('old', [(50, week, 86400)], age=3 * 3600),
            account('reset', [(3, five, -60), (80, week, 86400)]),
            account('none', []),
        ], 'unauthenticated': [{'target': 'gone'}]}, now=NOW, reading=READING)
        rows = {r['text'].split()[0]: r for r in card['rows']}
        self.assertEqual(rows['on-pace']['detail'], '64% left, 6d')
        self.assertNotIn('color', rows['on-pace'])
        self.assertEqual((rows['lapsing']['color'], rows['behind']['color'], rows['spent']['color']),
                         ('bad', 'warn', 'dim'))
        self.assertEqual(rows['five-hour']['detail'], '5h limit 3% (1h)  ·  80% left, 5d')
        # the meter and its tick are the week's, as the color is
        self.assertEqual((rows['five-hour']['left'], rows['five-hour']['target']), (0.8, 0.714))
        self.assertEqual([rows[n]['detail'] for n in ('old', 'reset')], ['50% left (old), 24h', '80% left, 24h'])
        self.assertEqual([rows[n]['text'] for n in ('none', 'gone')], ['none  ?', 'gone  logged out'])
        self.assertEqual((rows['lapsing']['left'], rows['lapsing']['target']), (0.98, 0.238))
        self.assertEqual(collect.tokens_card(None)['rows'][0]['color'], 'warn')

    def test_a_passed_week_beside_a_live_short_window_keeps_the_card(self):
        card = collect.tokens_card({'accounts': [account('a', [(3, 18000, 3600), (80, 604800, -60)])]},
                                   now=NOW, reading=READING)
        self.assertEqual([(r['text'], r['detail']) for r in card['rows']], [('a', '3% left, 1h')])
        month = collect.tokens_card({'accounts': [account('m', [(3, 18000, 3600), (80, 30 * 86400, 20 * 86400)])]},
                                    now=NOW, reading=READING)
        self.assertEqual(month['rows'][0]['detail'], '5h limit 3% (1h)  ·  80% left, 20d')
        self.assertEqual([collect.left(s) for s in (-5, 59, 3599, 7199, 129599, 129600 + 86399)],
                         ['0m', '0m', '59m', '1h', '35h', '2d'])

    def test_a_figure_that_is_none_takes_only_its_own_row(self):
        card = collect.tokens_card({'accounts': [account('nan', [(float('nan'), 604800, 3600)]),
                                                 account('good', [(50, 604800, 86400)])]}, now=NOW, reading=READING)
        self.assertEqual([r['text'] for r in card['rows']], ['nan  ?', 'good'])
        json.dumps(card, allow_nan=False)

    def test_network_answers_are_cached_and_a_failure_keeps_the_last_good_one(self):
        with tempfile.TemporaryDirectory() as name:
            cache, calls = Path(name), []
            good = collect.has('n', int)

            def get(url):
                calls.append(url)
                return {'n': len(calls)}

            def ask(url, max_age, get, key=None):
                return collect.cached(cache, 'x', url, max_age, good, get, key)[0]

            def fail(url):
                return None  # curl failed

            self.assertEqual(ask('u', 60, get), {'n': 1})
            self.assertEqual(ask('u', 60, get), {'n': 1})
            self.assertEqual(ask('u', 0, get), {'n': 2})
            self.assertEqual(ask('u', 0, fail), {'n': 2})
            self.assertEqual(ask('u', 0, lambda url: {'error': 'no'}), {'n': 2})
            self.assertEqual(ask('u', 60, fail), {'n': 2})  # the error answer was not saved
            # another place: the old place's answer is never shown for it
            self.assertIsNone(ask('other', 60, fail))
            self.assertEqual(ask('today', 0, get, 'station'), {'n': 3})
            self.assertEqual(ask('tomorrow', 0, fail, 'station'), {'n': 3})
            # a weak answer (1, 2) is kept when there is no better one, and never replaces one
            self.assertEqual([collect.cached(cache, 'y', 'u', 0, good, lambda url: {'n': n}, weak=lambda data: data['n'] < 3)
                              [0]['n'] for n in (1, 4, 2)], [1, 4, 4])
            # the clock was set back: an answer from the future is asked again, and one kept says its age is unknown
            saved = json.loads((cache / 'x.json').read_text())
            (cache / 'x.json').write_text(json.dumps({**saved, 'at': time.time() + 3600}))
            self.assertLess(collect.cached(cache, 'x', 'u', 60, good, fail, 'station')[1], 0)
            self.assertEqual(collect.stale(-1, 900)[0]['text'], 'last update at an unknown time')
            self.assertEqual(ask('u', 60, get, 'station'), {'n': 4})

    def test_requests_go_through_curl_with_a_rounded_place(self):
        asked, run_json = [], collect.run_json
        collect.run_json = asked.append
        try:
            with tempfile.TemporaryDirectory() as name:
                collect.collect({'location': {'lat': 12.3456789, 'lon': '-7.654321'}}, Path(name), Path(name))
        finally:
            collect.run_json = run_json
        curls = [argv for argv in asked if argv[0] == '/usr/bin/curl']
        self.assertEqual(len(curls), 3)
        for argv in curls:
            self.assertEqual(argv[1:12], ['-q', '-fsSL', '--max-redirs', '3', '--proto-redir', '=https', '--max-time', '10',
                                          '--max-filesize', '2000000', '-A'])  # -q first: no ~/.curlrc
            self.assertEqual(argv[12], collect.AGENT)
        self.assertTrue(curls[1][-1].endswith('point=12.35,-7.65'), curls[1][-1])
        for i in (0, 2):
            self.assertIn('latitude=12.35&longitude=-7.65&', curls[i][-1])

    def test_the_sun_and_the_moon_are_where_the_almanac_has_them(self):
        # US Naval Observatory: phases, and the sun at 40 N 75 W on 2026-06-21
        for phase, *when in ((180, 2026, 1, 3, 10, 3), (180, 2026, 12, 24, 1, 28), (0, 2026, 8, 12, 17, 37),
                             (0, 2026, 12, 9, 0, 52), (270, 2026, 12, 30, 18, 59)):
            at = utc(*when)
            self.assertLess(abs(SKY.nearest_phase(phase, at + 5 * 86400) - at), 15 * 60, when)
            self.assertAlmostEqual(SKY.lit(at), {0: 0, 180: 1, 270: 0.5}[phase], delta=0.02)
        crossings = SKY.crossings(utc(2026, 6, 21), utc(2026, 6, 22), 40, -75)
        for (at, rises), (expected, up) in zip(crossings, ((utc(2026, 6, 21, 0, 32), False), (utc(2026, 6, 21, 9, 31), True))):
            self.assertLess(abs(at - expected), 120)
            self.assertEqual(rises, up)
        altitude, azimuth = SKY.place(SKY.sun, utc(2026, 6, 21, 17, 2), 40, -75)
        self.assertAlmostEqual(altitude, 73.4, delta=0.2)
        self.assertAlmostEqual(azimuth, 180, delta=1)
        for at, name in ((utc(2026, 12, 14), 'Geminid'), (utc(2026, 8, 13), 'Perseid'), (utc(2027, 1, 4), 'Quadrantid')):
            peaks = {n: t for n, t in SKY.showers(at, 40)}
            peak = next(t for n, t in peaks.items() if n.startswith(name))
            self.assertLess(abs(peak - at), 1.5 * 86400, name)

    def beach(self, now, get, weather=None, station='1234567', **more):
        with tempfile.TemporaryDirectory() as name:
            return collect.beach_card(Path(name), {'lat': 40.0, 'lon': -75.0}, station, weather, now=now, get=get, **more)

    def sources(self, now, **answers):
        """A get() that answers as each source does: tides that turn every 6 hours from 0 to 4 ft, low at UTC midnight."""
        start = (now // 86400 - 1) * 86400

        def tide(url):
            hilo = 'interval=hilo' in url
            return {'predictions': [
                {'t': f'{dt.datetime.fromtimestamp(start + i * (21600 if hilo else 1800), dt.timezone.utc):%Y-%m-%d %H:%M}',
                 'v': str(4 * (i % 2) if hilo else 2 - 2 * math.cos(math.pi * i / 12)), 'type': 'LH'[i % 2]}
                for i in range(1500 if hilo else 240)]}
        answers = {'alerts': {'features': []}, 'tides': tide, 'marine': {'current': {
            'wave_height': 3.44, 'wave_period': 6.2, 'sea_surface_temperature': 54.6}}, **answers}

        def get(url):
            found = answers['tides' if 'tidesandcurrents' in url else 'marine' if 'marine' in url else 'alerts']
            return found(url) if callable(found) else found
        return get

    AIR = {'temperature_2m': 40.4, 'apparent_temperature': 33, 'weather_code': 65, 'cloud_cover': 86, 'wind_speed_10m': 9,
           'wind_direction_10m': 315, 'wind_gusts_10m': 25}

    def test_the_beach_is_drawn_from_every_source(self):
        now = utc(2026, 12, 29, 15)  # halfway from the low at 12 to the high at 18
        card = self.beach(now, self.sources(now), ({'current': self.AIR}, 0), faces=135)
        scene = card['scene']
        self.assertEqual((scene['tide']['height'], scene['tide']['rising'], scene['tide']['last'], scene['tide']['next']),
                         (2.0, True, 0.0, 4.0))
        self.assertEqual(scene['air'], {'text': '40°', 'detail': 'Heavy rain, feels 33°', 'cloud': 0.86, 'kind': 'rain',
                                        'heavy': True})
        self.assertEqual((scene['wind']['text'], scene['wind']['across']), ('9 mph NW, gusts 25', 1.0))  # out to sea
        self.assertEqual((scene['waves']['text'], scene['water']), ('waves 3.4 ft', 'water 55°'))
        self.assertEqual((scene['tide']['way'], scene['tide']['turn']), ('Tide coming in', 'high in 3h 00m'))
        chart = card['rows'][0]['chart']
        self.assertEqual((len(chart['runs']), len(chart['marks']), len(chart['nights'])), (1, 4, 1))
        self.assertEqual({(m['text'], m['above']) for m in chart['marks']}, {('0.0 ft', True), ('4.0 ft', False)})
        self.assertGreater(scene['sun']['up'], 0)
        self.assertNotIn('across', self.beach(now, self.sources(now), ({'current': self.AIR}, 0))['scene']['wind'])

    def test_a_missing_source_leaves_out_only_its_part(self):
        now = utc(2026, 12, 29, 15)
        parts = {'air', 'wind', 'waves', 'water', 'tide'}

        def left(card):
            return parts & set(card['scene']), [r['text'] for r in card['rows'] if r.get('color') == 'warn']
        good = ({'current': self.AIR}, 0)
        self.assertEqual(left(self.beach(now, self.sources(now), None)), (parts - {'air', 'wind'}, ['no answer: weather']))
        self.assertEqual(left(self.beach(now, self.sources(now), (good[0], 7200))),
                         (parts - {'air', 'wind'}, ['out of date: weather 2 h ago']))
        self.assertEqual(left(self.beach(now, self.sources(now, marine=None), good)),
                         (parts - {'waves', 'water'}, ['no answer: waves']))
        half = {'current': {'wave_height': None, 'wave_period': 5, 'sea_surface_temperature': 60}}
        self.assertEqual(left(self.beach(now, self.sources(now, marine=half), good)), (parts - {'waves'}, []))
        card = self.beach(now, self.sources(now, tides=None), good)
        self.assertEqual(left(card), (parts - {'tide'}, ['no answer: tides']))
        self.assertIn('the waterline is not known, only drawn', [r['text'] for r in card['rows']])

        def broken(url):
            raise OSError('no curl')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(left(self.beach(now, broken)), (set(), ['no answer: alerts, weather, waves, tides']))

    def test_tides_draw_only_what_noaa_gave(self):
        now = utc(2026, 12, 29, 15)
        full = self.sources(now)

        def tide(url, change):
            data = full(url)
            return change(data['predictions'], 'interval=hilo' in url) or data

        def drop(points, hilo):  # one height that is none and an outage of three hours
            if not hilo:
                points[80]['v'] = 'nan'
                del points[90:96]
        rows = self.beach(now, self.sources(now, tides=lambda url: tide(url, drop)))['rows']
        chart = next(r['chart'] for r in rows if 'chart' in r)
        self.assertEqual([len(run) > 1 for run in chart['runs']], [True] * 3)
        # a station with only highs and lows: no curve, and the height between two turns
        none = {'error': {'message': 'No Predictions data was found.'}}
        card = self.beach(now, self.sources(now, tides=lambda url: tide(url, lambda points, hilo: None if hilo else none)))
        chart = next(r['chart'] for r in card['rows'] if 'chart' in r)
        self.assertEqual((chart['runs'], card['scene']['tide']['height']), ([], 2.0))
        # just before a turn the direction is still that of the turn to come
        self.assertTrue(self.beach(now + 3 * 3600 - 60, full)['scene']['tide']['rising'])
        self.assertFalse(self.beach(now + 3 * 3600 + 60, full)['scene']['tide']['rising'])

    def test_events_are_announced_when_they_are_near(self):
        turns = [(NOW + i * 21600, (5 if i != 9 else 7) if i % 2 else 1 - (i == 8), 'LH'[i % 2]) for i in range(1400)]
        # past the chart's day a row says the height; on the chart it does not, except a low under the boat
        for now, high, low in ((NOW, ', 7.0 ft', ', 0.0 ft'), (NOW + 5 * 21600, '', ''),
                               (NOW + 8 * 21600 - 3600, '', ', 0.0 ft')):
            rows = [r['text'].rsplit(' ', 2)[0] for r in collect.tide_events(turns, now)]
            self.assertEqual(rows, [f'Unusually high tide{high}', f'Unusually low tide{low}'])
        self.assertEqual(collect.tide_events(turns, NOW + 20 * 21600), [])
        self.assertEqual(collect.tide_events(turns[:100], NOW), [])  # too few to say what is usual
        place = {'lat': 40.0, 'lon': -75.0}
        names = [r['text'].split(' ')[0] for r in collect.sky_events(SKY, place, utc(2026, 12, 13, 20))]
        self.assertEqual(names, ['Geminid'])
        self.assertIn('Full moon', collect.sky_events(SKY, place, utc(2026, 12, 23, 20))[0]['text'])
        self.assertEqual(collect.sky_events(SKY, place, utc(2026, 12, 18, 20)), [])

    def test_beach_notes_follow_the_month_and_take_turns(self):
        self.assertEqual([m for m in range(1, 13) if collect.in_season('11-4', m)], [1, 2, 3, 4, 11, 12])
        self.assertEqual([m for m in range(1, 13) if collect.in_season(6, m)], [6])
        notes = [{'months': '1-12', 'text': f'n{i}', 'icon': 'whale' if i else 'virus'} for i in range(5)]
        shown = [[r['text'] for r in collect.seasonal(notes, dt.date(2026, 12, d))[0]] for d in range(1, 6)]
        self.assertTrue(all(len(set(day)) == 3 for day in shown))
        self.assertEqual({text for day in shown for text in day}, {f'n{i}' for i in range(5)})
        rows, wrong = collect.seasonal([notes[0], {'months': '0-13', 'text': 'x'}, {'text': 'y'}, 5], dt.date(2026, 6, 1))
        self.assertEqual((rows, wrong), ([{'text': 'n0'}], 3))

    def test_weather_has_a_curve_of_hours_and_a_range_for_each_day(self):
        now = NOW + 900
        midnight = NOW - 40000
        data = {'utc_offset_seconds': -midnight % 86400,
                'hourly': {'time': [midnight + h * 3600 for h in range(72)], 'weather_code': [61] * 72,
                           'temperature_2m': [40 + h % 24 for h in range(72)], 'is_day': [1] * 72},
                'daily': {'time': [midnight + d * 86400 for d in (-1, 0, 1)], 'weather_code': [3, 80, 12345],
                          'temperature_2m_max': [50, 60, 70], 'temperature_2m_min': [30, 35, 40],
                          'precipitation_probability_max': [0, 20, None]}}

        def card(data):
            return collect.weather_card(data, 0, now)['rows']
        hours, *days = card(data)
        chart = hours['chart']
        self.assertTrue(all(chart['start'] <= at <= chart['end'] for at, _ in chart['runs'][0]))
        self.assertEqual((len(chart['runs'][0]), len(chart['marks'])), (24, 8))
        self.assertEqual({m['icon'] for m in chart['marks']}, {'cloud.rain.fill'})
        # yesterday, in an answer kept through an outage, is gone; a code nobody knows still has an icon
        self.assertEqual([(d['detail'], d['icon'], d['range']['low'], d['range']['high']) for d in days],
                         [('20%', 'cloud.sun.rain.fill', 35, 60), ('', 'cloud.fill', 40, 70)])
        self.assertEqual({(d['range']['min'], d['range']['max']) for d in days}, {(35, 70)})
        # hours that cannot be read leave out the curve alone; a number that is none never reaches the file
        for bad in (None, {}, {**data['hourly'], 'temperature_2m': [float('nan')] * 72}):
            self.assertEqual([('chart' in r) for r in card({**data, 'hourly': bad})], [False] * 2)
        # one hour or one day without a number is that one alone, and the curve does not cross the gap
        temperatures = [None if h == 20 else 50 for h in range(72)]
        days = {**data['daily'], 'temperature_2m_max': [50, None, 70]}
        hours, *days = card({**data, 'hourly': {**data['hourly'], 'temperature_2m': temperatures}, 'daily': days})
        self.assertEqual((len(hours['chart']['runs']), len(days)), (2, 1))
        self.assertEqual([r['text'] for r in collect.weather_card(None, 0)['rows']], ['no weather answer'])
        self.assertEqual(set(collect.ICONS), set(collect.WEATHER))

    def test_alerts_drop_what_is_over_and_a_failed_card_is_alone(self):
        features = [{'properties': {'event': 'Over', 'ends': '2000-01-01T00:00:00Z'}},
                    {'properties': {'event': 'Surge', 'severity': 'Severe'}}, {'properties': None},
                    {'properties': {'event': 'Odd', 'ends': 'soon'}}, {'properties': {'event': 'Odder', 'ends': 5}}]
        now = utc(2026, 12, 29, 15)
        rows = self.beach(now, self.sources(now, alerts={'features': features}))['rows']
        self.assertEqual([(r['text'], r['color']) for r in rows[:4]],
                         [('Surge', 'bad'), ('Alert', 'warn'), ('Odd', 'warn'), ('Odder', 'warn')])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(collect.guarded('Beach', lambda: [][0])['rows'][0]['color'], 'warn')

    def test_a_bad_alert_hides_no_other_one(self):
        now = utc(2026, 12, 29, 15)
        storm = {'properties': {'event': 'Hurricane Warning', 'severity': 'Extreme'}}
        with contextlib.redirect_stderr(io.StringIO()):
            rows = self.beach(now, self.sources(now, alerts={'features': [None, storm, {'properties': 'x'}]}))['rows']
            self.assertEqual([r['text'] for r in rows[:2]], ['Hurricane Warning', 'an alert cannot be read'])
            alert_rows, collect.alert_rows = collect.alert_rows, lambda data: [][0]
            try:
                rows = self.beach(now, self.sources(now), ({'current': self.AIR}, 0))['rows']
            finally:
                collect.alert_rows = alert_rows
        self.assertIn('no answer: alerts', [r['text'] for r in rows])

    def collected(self, config):
        run_json, collect.run_json = collect.run_json, lambda argv: None
        try:
            with tempfile.TemporaryDirectory() as name, contextlib.redirect_stderr(io.StringIO()):
                return collect.collect(config, Path(name), Path(name))['cards']
        finally:
            collect.run_json = run_json

    def test_a_location_that_cannot_be_read_stops_no_other_card(self):
        for location in ({'lat': '12,3', 'lon': 1}, 'Town', {'lat': 'nan', 'lon': 1}):
            cards = self.collected({'location': location})
            self.assertEqual([c['title'] for c in cards], ['Tokens', 'Forecast', 'Waiting on you', 'Agents'])
            self.assertEqual(cards[1]['rows'], [{'text': 'the location cannot be read', 'color': 'warn'}])

    def test_tokens_stand_above_the_forecast_which_a_short_screen_cuts(self):
        cards = self.collected({'location': {'lat': 40, 'lon': -75}})
        self.assertEqual([c['title'] for c in cards][:3], ['Beach', 'Tokens', 'Forecast'])

    def test_the_way_the_beach_faces_is_a_number_or_said_to_be_none(self):
        now = utc(2026, 12, 29, 15)
        for faces, across, warned in (('135', 1.0, False), ('', None, False), ('nan', None, True), ('south', None, True)):
            with contextlib.redirect_stderr(io.StringIO()):
                card = self.beach(now, self.sources(now), ({'current': self.AIR}, 0), faces=faces)
            self.assertEqual(card['scene']['wind'].get('across'), across, faces)
            self.assertEqual('the way the beach faces cannot be read' in [r['text'] for r in card['rows']], warned, faces)

    def test_the_sun_crosses_a_tropical_sky_without_a_jump(self):
        # the noon sun of late June stands north of 21 N, and that of late December south of 21 S
        for lat, now in ((21.0, utc(2026, 6, 21, 12)), (-21.0, utc(2026, 12, 21, 12))):
            xs = [p['x'] for p in collect.sky_now(SKY, {'lat': lat, 'lon': 0.0}, now)['path']]
            self.assertLess(max(abs(b - a) for a, b in zip(xs, xs[1:])), 0.1, lat)
            # as seen toward the equator: rising at the left north of it, at the right south of it
            self.assertEqual((xs[0] < 0.5, xs[-1] > 0.5), (lat > 0, lat > 0), xs)

    def test_inland_and_without_a_station_nothing_is_missing(self):
        now = utc(2026, 12, 29, 15)
        dry = {'current': dict.fromkeys(('wave_height', 'wave_period', 'sea_surface_temperature'))}
        card = self.beach(now, self.sources(now, marine=dry), ({'current': self.AIR}, 0), station='')
        self.assertEqual([r['text'] for r in card['rows'] if r.get('color') in ('warn', 'dim')], [])

    def todo(self, steps, count=None, unknown=0, now=NOW):
        """The card for owner-todo's files: steps as (name, needs, what)."""
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name)
            (cache / 'owner-count').write_text(f'{len(steps) if count is None else count} {NOW} {unknown}\n')
            (cache / 'owner-steps').write_text(''.join(f'{n}\t{needs}\tmake x\t{what}\n' for n, needs, what in steps)
                                               + 'short\tline\n')
            return collect.todo_card(cache, now)

    def test_waiting_on_you_is_what_the_bar_counts(self):
        with tempfile.TemporaryDirectory() as name:
            self.assertEqual(collect.todo_card(Path(name))['rows'][0]['color'], 'warn')  # no count yet
        card = self.todo([('a', 'root password', 'do a')], unknown=1, now=NOW + 60)
        self.assertEqual((card['title'], card['detail'], card['wide']),
                         ('Waiting on you  1', '1 could not be checked', True))
        self.assertEqual([(r['name'], r['text']) for r in card['rows']], [('a', 'do a')])
        self.assertEqual(self.todo([('a', 'you', 'x')], now=NOW + 7 * 3600)['rows'][0]['text'], 'last update 7 h ago')
        card = self.todo([])
        self.assertEqual((card['title'], [r['text'] for r in card['rows']]), ('Waiting on you', ['nothing']))
        self.assertNotIn('detail', card)
        self.assertEqual([r['text'] for r in self.todo([], unknown=2)['rows']],
                         ['nothing found, but not every check ran'])
        self.assertEqual([r['text'] for r in self.todo([], count=3)['rows']], ['3 left: make owner-todo'])

    def test_waiting_on_you_is_grouped_by_what_each_step_needs(self):
        card = self.todo([('hands', 'your click in System Settings', 'x'), ('pr', 'your review', 'x'),
                          ('web', 'SSO', 'x'), ('key', 'a YubiKey touch', 'x'), ('later', 'root', 'NOT READY: x'),
                          ('sudo [Some Session]', 'root password', 'x')])
        self.assertEqual([(r.get('lead'), r['name'], r.get('color')) for r in card['rows']],
                         [('root password', 'sudo', None), (None, 'later', 'dim'), ('YubiKey', 'key', None),
                          ('browser', 'web', None), ('review', 'pr', None), ('in person', 'hands', None)])
        self.assertEqual([r['gap'] for r in card['rows'] if 'gap' in r], [4, 10, 10, 10, 10])

    def test_waiting_on_you_shows_three_of_a_group_and_counts_the_rest(self):
        steps = [('wait', 'root', 'NOT READY: x'), *((f's{i}', 'root', 'x') for i in range(7))]
        card = self.todo(steps)
        self.assertEqual([r['name'] for r in card['rows']], ['s0', 's1', 's2', '+5 more'])
        self.assertEqual((card['rows'][-1]['hidden'], card['title']), (5, 'Waiting on you  8'))
        self.assertEqual(len(self.todo(steps[1:4])['rows']), 3)

    def test_waiting_on_you_shows_a_step_listed_and_queued_once(self):
        listed = ('lamp', 'your click', 'Short reason. The long one follows')
        queued = ('lamp [Some Session]', 'in person', 'Replace the bulb in the hall lamp')
        for steps in ([listed, queued], [queued, listed]):
            card = self.todo(steps + [('other', 'you', 'x')])
            self.assertEqual(card['title'], 'Waiting on you  2')
            self.assertEqual([(r['name'], r['text']) for r in card['rows']],
                             [('lamp', 'Replace the bulb in the hall lamp'), ('other', 'x')])

    def test_notes_are_shortened_to_their_first_clause(self):
        self.assertEqual([collect.brief(collect.clause(t)) for t in (
            'Water it (once, outside) today. Then more', 'Paint the fence; then wait', 'Read v1.2 (cut off',
            'Buy a long ladder for the gutters at the back, then put it away in the shed',
            'Short, with a comma')],
            ['Water it today', 'Paint the fence', 'Read v1.2',
             'Buy a long ladder for the gutters at the back\u2026', 'Short, with a comma'])

    def test_a_shortened_note_ends_at_a_word_with_nothing_left_open(self):
        for text, short in (
                ('Replace every one of the old bulbs in the long upstairs hallway', 'Replace every one of the old bulbs in the long\u2026'),
                ('Press the button that is labelled "Allow this computer always"', 'Press the button that is labelled\u2026'),
                ('Say "yes. and no" to it', 'Say yes\u2026'),
                ('Open the panel [the second one', 'Open the panel the second one\u2026'),
                ('Wait for the parts,', 'Wait for the parts\u2026'),
                ("Check the neighbours' gate isn't 'stuck'", "Check the neighbours' gate isn't 'stuck'"),
                ('x' * 60, 'x' * 47 + '\u2026')):
            clause = collect.clause(text)
            self.assertEqual(collect.brief(clause), short)
            self.assertLessEqual(len(collect.brief(clause)), collect.NOTE)

    def test_a_standing_line_that_wraps_is_joined(self):
        for lines, whole in (
                (['- Standing: the "new', '  bar" work', '- Done: x'], 'the "new bar" work'),
                (['Standing: tidy the', 'shed', '', 'more'], 'tidy the shed'),
                (['Standing: tidy', 'Next: paint'], 'tidy'), (['Standing: tidy', '## Done'], 'tidy'),
                (['# h'], None)):
            self.assertEqual(collect.standing(lines), whole)
        with tempfile.TemporaryDirectory() as name:
            Path(name, 'named-A-bb.md').write_text('Standing: answer "why does the meter\n  jump when the'
                                                   ' laptop wakes from a long sleep" for good\n')
            self.assertEqual(collect.agents_card(Path(name))['rows'][0]['text'], 'answer why does the meter jump when the laptop\u2026')

    def test_agents_card_lists_every_recent_session(self):
        with tempfile.TemporaryDirectory() as name:
            now = time.time()
            for file, age, body in (('named-Mac_Setup-aa.md', 5, '# h\n- Standing: bar work (widgets); then more\n'),
                                    ('named-Sam_s_Health-bb.md', 120, '# h\n'),
                                    ('named-Old-cc.md', 13 * 3600, 'Standing: x\n'),
                                    ('named-Done-dd.md', 90, 'Standing: x\n'), ('named-Done-dd.done', 30, '{}'),
                                    *((f'named-N{i}-ee.md', 200 + i, '') for i in range(20))):
                path = Path(name, file)
                path.write_text(body)
                os.utime(path, (now - age, now - age))
            card = collect.agents_card(Path(name), now)
        self.assertEqual([(r['lead'], r['name'], r['text'], r.get('color')) for r in card['rows'][:2]],
                         [('now', 'Mac Setup', 'bar work', None), ('2m ago', "Sam's Health", 'nothing standing', 'dim')])
        self.assertEqual((len(card['rows']), card['detail']), (22, 'by last handoff'))
        with tempfile.TemporaryDirectory() as name:
            self.assertEqual([r['text'] for r in collect.agents_card(Path(name))['rows']], ['no handoff in the last 12 h'])

    def test_no_string_swift_cannot_read_reaches_the_file(self):
        board = collect.readable({'clocks': [{'label': 5}, {'label': 'a\ud800b', 'timezone': 'UTC'}, 'junk'],
                                  'cards': [{'title': 't\ud800', 'rows': [{'text': 'two\n lines  ' + 'x' * 300}]}]})
        self.assertEqual(board['clocks'], [{'label': '5', 'timezone': ''}, {'label': 'a?b', 'timezone': 'UTC'}])
        self.assertEqual(board['cards'][0]['title'], 't?')
        self.assertEqual(board['cards'][0]['rows'][0]['text'], ('two lines  ' + 'x' * 300)[:200])
        json.dumps(board, ensure_ascii=False).encode()
        card = collect.readable({'clocks': [], 'cards': [{'title': '', 'detail': 'a\nb', 'rows': [
            {'text': '', 'lead': 'c\td', 'name': 'e\ud800'}]}]})['cards'][0]
        self.assertEqual((card['detail'], card['rows'][0]['lead'], card['rows'][0]['name']), ('a b', 'c d', 'e?'))
        marks = [{'text': 'a\nb', 'detail': 'c\ud800'}]
        board = collect.readable({'clocks': [], 'cards': [{'title': '', 'rows': [
            {'text': '', 'detail': 'd\ud800', 'chart': {'marks': marks}}]}]})
        row = board['cards'][0]['rows'][0]
        self.assertEqual((row['detail'], row['chart']['marks']), ('d?', [{'text': 'a b', 'detail': 'c?'}]))

    def test_without_a_location_there_are_no_weather_cards_and_no_request(self):
        with tempfile.TemporaryDirectory() as name:
            result = collect.collect({'location': {}, 'clocks': [{'label': 'UTC'}]}, Path(name), Path(name))
        self.assertFalse({'Beach', 'Forecast'} & {c['title'] for c in result['cards']})
        json.dumps(result)

    def test_a_warning_is_never_the_trailing_row_which_a_short_screen_cuts(self):
        now = utc(2026, 12, 29, 15)
        notes = [{'months': '1-12', 'text': 'n'}, {}]
        with contextlib.redirect_stderr(io.StringIO()):
            beach = self.beach(now, self.sources(now, marine=None), ({'current': self.AIR}, 7200), notes=notes,
                               faces='south')['rows']
        hours = {'time': [NOW], 'temperature_2m': [50], 'weather_code': [3], 'is_day': [1]}
        forecast = collect.weather_card({'hourly': hours}, 7200, NOW)['rows']
        todo = self.todo([('a', 'you', 'x')], now=NOW + 7 * 3600)['rows']
        tokens = collect.tokens_card({'accounts': [account('a', [(50, 604800, 86400)])],
                                      'unauthenticated': [{'target': 'gone'}]}, now=NOW, reading=READING)['rows']
        for rows, first in ((beach, 4), (forecast, 1), (todo, 1), (tokens, 1)):
            status = [r.get('color') in ('warn', 'dim') for r in rows]
            self.assertEqual(status, [True] * first + [False] * (len(rows) - first), rows)

    def test_a_setting_of_the_wrong_type_is_said_and_stops_nothing(self):
        warning = [{'text': 'the clocks cannot all be read', 'color': 'warn'}]
        for clocks, kept in ((5, 0), ('UTC', 0), (['UTC'], 0), ({'label': 'a'}, 0), ([{'label': 'a'}, 'UTC'], 1)):
            run_json, collect.run_json = collect.run_json, lambda argv: None
            try:
                with tempfile.TemporaryDirectory() as name, contextlib.redirect_stderr(io.StringIO()):
                    result = collect.collect({'clocks': clocks}, Path(name), Path(name))
            finally:
                collect.run_json = run_json
            self.assertEqual((len(result['clocks']), result['cards'][0]['rows']), (kept, warning), clocks)
        for clocks in (None, [], [{'label': 'a'}]):
            self.assertEqual(self.collected({'clocks': clocks})[0]['title'], 'Tokens')
        now = utc(2026, 12, 29, 15)
        for notes in (5, 'whales', {'months': '1-12', 'text': 'x'}):
            card = self.beach(now, self.sources(now), ({'current': self.AIR}, 0), notes=notes)
            self.assertIn('1 of the beach notes cannot be read', [r['text'] for r in card['rows']], notes)

    def test_only_an_empty_location_leaves_the_weather_out_silently(self):
        for location in ({'lat': 40, 'long': -75}, {'name': 'Town'}, {'lat': 40, 'lon': None}):
            cards = self.collected({'location': location})
            self.assertEqual(cards[1]['rows'], [{'text': 'the location cannot be read', 'color': 'warn'}], location)
        for location in (None, {}):
            self.assertNotIn('Forecast', [c['title'] for c in self.collected({'location': location})])

    def test_a_failed_program_is_named_in_the_log_without_its_arguments(self):
        secret = 'https://example.invalid/?latitude=12.35'
        token = 'sk-' + 'a1' * 30
        script = f'echo "first" >&2; echo "bad {secret} {token}" >&2; exit 3'
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        curl = os.path.join(folder.name, 'curl')  # only curl's stderr is logged
        os.symlink('/bin/sh', curl)
        with contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertIsNone(collect.run_json(['/bin/sh', '-c', script, secret]))
        self.assertEqual(log.getvalue(), 'sh: exit 3\n')
        for argv, said in (([curl, '-c', script, secret], ('curl: ', '3', 'bad ')),
                           (['/nonexistent/prog', secret], ('prog: ', 'No such file')),
                           (['/bin/echo', secret], ('echo: ', 'Expecting value'))):
            with contextlib.redirect_stderr(io.StringIO()) as log:
                self.assertIsNone(collect.run_json(argv))
            for part in said:
                self.assertIn(part, log.getvalue())
            for hidden in ('12.35', 'example.invalid', token):
                self.assertNotIn(hidden, log.getvalue())

    def test_the_calendar_card_shows_a_few_of_today_and_tomorrow(self):
        now = dt.datetime(2027, 1, 15, 12).timestamp()  # local time, as the card's days are
        hour = 3600

        def event(title, start, length=hour, all_day=False):
            return {'title': title, 'start': now + start, 'end': now + start + length, 'allDay': all_day}

        events = [event('over', -3 * hour), event('running', -hour / 2), event('a', hour), event('b', 2 * hour),
                  event('c', 3 * hour), event('d', 4 * hour), event('whole', -12 * hour, 24 * hour, True),
                  event('next', 24 * hour), event('', 25 * hour), event('later', 48 * hour)]

        def card(data):
            with tempfile.TemporaryDirectory() as name:
                return collect.calendar_card(Path(name), Path('app'), now, lambda _: data)

        rows = card({'access': 'full', 'events': events})['rows']
        self.assertEqual([(r['text'], r.get('detail')) for r in rows],
                         [('whole', 'all day'), ('running', 'now'), ('a', '13:00'), ('+3 more', None),
                          ('Tomorrow', None), ('next', '12:00'), ('(no title)', '13:00')])
        self.assertEqual(card({'access': 'full', 'events': [event('t', 24 * hour)]})['rows'][0]['text'],
                         'nothing more today')
        self.assertEqual([r['text'] for r in card({'access': 'full', 'events': []})['rows']],
                         ['nothing today or tomorrow'])
        for access in ('notDetermined', 'denied', 'restricted', 'writeOnly'):
            self.assertEqual(card({'access': access, 'events': events})['rows'],
                             [{'text': 'no access: make calendar-access', 'color': 'dim'}])
        self.assertEqual(card(None)['rows'][0]['color'], 'warn')

    def test_the_calendar_card_is_there_only_when_turned_on(self):
        asked, events = [], collect.calendar_events
        collect.calendar_events = lambda app, answer: asked.append(app) or {'access': 'notDetermined', 'events': []}
        try:
            for config in ({}, {'calendar': False}, {'calendar': 'true'}):
                self.assertNotIn('Calendar', [c['title'] for c in self.collected(config)], config)
            self.assertEqual(asked, [])
            self.assertIn('Calendar', [c['title'] for c in self.collected({'calendar': True})])
            self.assertEqual(len(asked), 1)
        finally:
            collect.calendar_events = events
        defaults = (ROOT / 'roles/desktop/defaults/main.yml').read_text()
        self.assertIn('\ndesktop_widgets_calendar: false\n', defaults)

    def test_the_calendar_app_is_signed_hardened_with_only_the_calendar_entitlement(self):
        tasks = (ROOT / 'roles/desktop/tasks/macos_widgets.yml').read_text()
        self.assertRegex(tasks, r'- --options\n +- runtime\n +- --entitlements\n')
        granted = plistlib.loads((ROOT / 'roles/desktop/files/widgets/calendar.entitlements').read_bytes())
        self.assertEqual(granted, {'com.apple.security.personal-information.calendars': True})

    def test_only_the_owners_target_asks_for_calendar_access(self):
        folder = ROOT / 'roles/desktop/files/widgets'
        source = (folder / 'calendar.swift').read_text()
        self.assertEqual(source.count('requestFullAccessToEvents'), 1)
        self.assertIn('if arguments[0] == "request" {', source.split('requestFullAccessToEvents')[0])
        for path in (folder / 'collect.py', ROOT / 'roles/desktop/tasks/macos_widgets.yml'):
            self.assertNotRegex(path.read_text(), r"'request'|--args,? +request")
        plist = plistlib.loads((folder / 'calendar-Info.plist').read_bytes())
        self.assertTrue(plist['LSUIElement'])
        self.assertIn('NSCalendarsFullAccessUsageDescription', plist)
        # no terminal: it stops before anything is opened
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run(['make', '-s', '-C', str(ROOT), 'calendar-access'], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, env={**os.environ, 'HOME': home})
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('terminal' if sys.platform == 'darwin' else 'macOS', done.stderr)

    @unittest.skipUnless(sys.platform == 'darwin' and Path('/usr/bin/swiftc').exists(), 'needs swiftc')
    def test_the_swift_sources_type_check(self):  # checks only: nothing runs
        for name in ('Widgets.swift', 'calendar.swift'):
            done = subprocess.run(['/usr/bin/swiftc', '-typecheck', str(ROOT / 'roles/desktop/files/widgets' / name)],
                                  capture_output=True, text=True, timeout=300)
            self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == '__main__':
    unittest.main()
