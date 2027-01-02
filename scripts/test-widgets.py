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
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('collect', ROOT / 'roles/desktop/files/widgets/collect.py')
collect = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collect)

NOW = 1_800_000_000
SPECIES = {
    'bird': 'gannet loon scoter pelican osprey sanderling willet '
            'laughinggull ringbill cormorant royaltern turnstone oystercatcher skimmer egret',
    'whale': 'rightwhale humpback', 'shell': 'shellbed eggcase coquina sharktooth whelk sanddollar seastar',
    'turtle': 'seaturtle turtletracks',
    'jellyfish': 'jelly manowar combjelly', 'crab': 'ghostcrab molecrab horseshoe fiddler', 'shark': '',
    'fish': 'smallshark dogfish whiting blackdrum reddrum speckledtrout bluefish spot '
            'croaker sheepshead flounder spanish kingmackerel pompano weakfish stingray puffer',
    'leaper': 'mullet',
    'dolphin': 'dolphin', 'seal': 'seal', 'ray': 'ray', 'butterfly': 'monarch',
}


def utc(*when):
    return dt.datetime(*when, tzinfo=dt.timezone.utc).timestamp()


def account(name, left=None, level=None, target=None, resets=(), **more):
    """An account as `delegate tokens --json` summarizes it; resets are (seconds from now, binds)."""
    told = {'state': 'unknown' if left is None else 'ok', 'left': left, 'target': target, 'level': level,
            'blocked': False, 'stale': False, 'resets': [{'at': NOW + at, 'binds': binds} for at, binds in resets]}
    return {'target': name, 'summary': told | more}


SKY = collect.load('sky')


def said(row):
    """What stands beside an account: what is left, and its times, the one that counts in brackets."""
    return ' '.join([row['note'], *(f"[{t['text']}]" if t['binds'] else t['text'] for t in row.get('times', []))])


class CollectTests(unittest.TestCase):
    def test_tokens_card_reports_the_summary_as_it_is_told(self):
        legend = {'marker': 'target pace', 'levels': [['good', 'on pace'], ['warn', 'underused']]}
        card = collect.tokens_card({'legend': legend, 'total': {'left': 0.3, 'target': 0.41}, 'accounts': [
            account('on-pace', 0.84, 'good', 0.65, [(3600, True), (6 * 86400, False)]),
            account('waiting', 0.58, 'low', resets=[(18 * 3600, True)], blocked=True),
            account('spent', 0.0, 'blocked', resets=[(86400, True), (-60, False)]),
            account('old', 0.5, stale=True),
            account('unread'),
            account('nan', float('nan'), 'good'),
        ], 'unauthenticated': [{'target': 'gone'}, {'target': 'bare', 'why': 'not set up (no claude on PATH)'}]}, now=NOW)
        rows = {r['text']: r for r in card['rows'] if r['text']}
        self.assertIn('bare  not set up', rows)
        self.assertIn('gone  logged out', rows)
        self.assertEqual((said(rows['on-pace']), rows['on-pace']['color'], rows['on-pace']['left'],
                          rows['on-pace']['target']), ('84% [1h] 6d', 'good', 0.84, 0.65))
        self.assertEqual((said(rows['waiting']), rows['waiting']['blocked']), ('58% [18h]', True))
        # nothing left is no "blocked" mark, and a reset already past is not shown
        self.assertEqual((said(rows['spent']), rows['spent']['color'], rows['spent'].get('blocked')),
                         ('0% [24h]', 'dim', None))
        self.assertEqual([said(rows[n]) for n in ('old', 'unread', 'nan')], ['50%, old', '?', '?'])
        total = rows['All together']
        self.assertEqual((total['note'], total['left'], total['target']), ('30%', 0.3, 0.41))
        key = next(r['legend'] for r in card['rows'] if 'legend' in r)
        self.assertEqual(key[:-1], [['tick', legend['marker']], *legend['levels']])
        self.assertEqual(card['rows'][0]['text'], 'gone  logged out')
        self.assertNotIn('detail', card)
        json.dumps(card, allow_nan=False)

    def test_tokens_card_without_a_total_an_answer_or_a_loss(self):
        card = collect.tokens_card({'total': None, 'accounts': [account('a', 0.1)]}, NOW)
        self.assertEqual([r['text'] for r in card['rows']], ['a'])
        lost = account('gone', 0.98, 'bad') | {'pacing': {'level': 'bad', 'detail': '9% can no longer be used'}}
        self.assertEqual(collect.tokens_card({'accounts': [lost]}, NOW)['detail'], 'gone: 9% can no longer be used')
        self.assertEqual(collect.tokens_card(None)['rows'][0]['color'], 'warn')
        self.assertEqual([collect.left(n) for n in (-5, 59, 3599, 7199, 129599, 129600 + 86399)],
                         ['0m', '0m', '59m', '1h', '35h', '2d'])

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
        query = parse_qs(urlsplit(curls[0][-1]).query)
        self.assertEqual(query['wind_speed_unit'], ['mph'])
        self.assertTrue({'wind_gusts_10m', 'visibility', 'weather_code'} <= set(query['hourly'][0].split(',')))
        for i in (0, 2):
            self.assertIn('latitude=12.35&longitude=-7.65&', curls[i][-1])
            self.assertNotIn('fahrenheit', curls[i][-1])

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
            'wave_height': 3.44, 'wave_period': 6.2, 'sea_surface_temperature': 12.6}}, **answers}

        def get(url):
            found = answers['tides' if 'tidesandcurrents' in url else 'marine' if 'marine' in url else 'alerts']
            return found(url) if callable(found) else found
        return get

    AIR = {'temperature_2m': 10.4, 'apparent_temperature': 3, 'weather_code': 65, 'cloud_cover': 86, 'wind_speed_10m': 9,
           'wind_direction_10m': 315, 'wind_gusts_10m': 25}

    def test_the_beach_is_drawn_from_every_source(self):
        now = utc(2026, 12, 29, 15)  # halfway from the low at 12 to the high at 18
        card = self.beach(now, self.sources(now), ({'current': self.AIR}, 0), faces=135)
        scene = card['scene']
        self.assertEqual([scene['tide'][k] for k in ('height', 'rising', 'from', 'to', 'level')], [2.0, True, 0.0, 4.0, '2.0 ft'])
        self.assertEqual(scene['air'], {'text': '10°C', 'detail': 'Heavy rain, feels 3°', 'cloud': 0.86, 'kind': 'rain',
                                        'heavy': True})
        self.assertEqual(scene['wind']['text'], '9 mph NW, gusts 25')
        self.assertNotIn('bugs', scene['wind'])
        self.assertEqual({k: scene['waves'][k] for k in ('every', 'text', 'length')},
                         {'every': '6 s', 'text': '3.4 ft', 'length': '105 ft'})
        self.assertEqual(scene['waves']['depth'], '10 ft')
        self.assertEqual([scene['tide'][k] for k in ('until', 'togo')], ['high water in 3h 00m', '2.0 of 4.0 ft to go'])
        falling = self.beach(now + 8.5 * 3600, self.sources(now))['scene']['tide']
        self.assertEqual((falling['until'], falling['rising']), ('low water in 30m', False))
        chart = next(r['chart'] for r in card['rows'] if 'chart' in r)
        self.assertEqual((len(chart['runs']), chart['start'] < now < chart['end']), (1, True))
        # the turns to come alone, each with what it is
        self.assertTrue(all(m['at'] > now for m in chart['marks']))
        self.assertEqual([(m['text'].split()[0], m['detail']) for m in chart['marks']],
                         [('High', '4.0 ft'), ('Low', '0.0 ft')] * 2)
        self.assertGreater(scene['sun']['up'], 0)
        wind = self.beach(now, self.sources(now), ({'current': self.AIR}, 0))['scene']['wind']  # no way it faces is known
        self.assertEqual((wind['text'], 'toward' in wind), ('9 mph NW, gusts 25', False))

    def test_a_storm_survives_missing_temperatures_or_cloud_cover(self):
        air = dict(self.AIR, weather_code=95)
        for missing in ({'temperature_2m': None}, {'apparent_temperature': None}, {'cloud_cover': None},
                        {'temperature_2m': 'bad', 'apparent_temperature': None}):
            with self.subTest(missing=missing):
                reading = collect.air_now({'current': air | missing})['air']
                self.assertEqual((reading['kind'], reading['heavy']), ('storm', True))
                self.assertEqual(reading['cloud'], 1 if 'cloud_cover' in missing else 0.86)
                self.assertEqual(reading['text'], '—' if 'temperature_2m' in missing else '10°C')
                self.assertEqual(reading['detail'], 'Thunderstorm' if 'apparent_temperature' in missing
                                 else 'Thunderstorm, feels 3°')

    def test_air_without_a_weather_code_keeps_the_readings(self):
        current = dict(self.AIR)
        del current['weather_code']
        for air in (current, dict(current, weather_code=None)):
            with self.subTest(air=air):
                self.assertEqual(collect.air_now({'current': air})['air'],
                                 {'text': '10°C', 'detail': 'feels 3°', 'cloud': .86, 'kind': '', 'heavy': False})
        self.assertEqual(collect.air_now({'current': {}}), {})

    def test_temperature_alone_does_not_imply_clear_sky(self):
        current = dict(self.AIR, weather_code=None, cloud_cover=None)
        scene = collect.air_now({'current': current})
        self.assertNotIn('air', scene)  # Swift requires a numeric cloud whenever air is present
        self.assertEqual(scene['wind']['speed'], 9)

    def test_only_numeric_weather_codes_in_the_table_describe_the_sky(self):
        for code in (98.6, 98, 1e308, True, '95', [], {}):
            with self.subTest(code=code):
                self.assertEqual(collect.air_now({'current': {'weather_code': code}}), {})
                air = dict(self.AIR, weather_code=code)
                self.assertEqual(collect.air_now({'current': air}), collect.air_now({'current': dict(air, weather_code=None)}))
                hours = dict(time=[0, 3600, 7200], weather_code=[code, 61, 0], is_day=[1] * 3)
                self.assertEqual(collect.hour_icon(hours, 0), collect.icon(61))
        self.assertTrue(collect.air_now({'current': {'weather_code': 95.0}})['air']['heavy'])

    def test_the_weather_code_gives_the_sky_when_no_cover_came(self):
        for code, cover in ((0, 0), (2, .5), (3, 1), (61, 1), (95, 1)):
            with self.subTest(code=code):
                air = dict(self.AIR, weather_code=code, cloud_cover=None)
                self.assertEqual(collect.air_now({'current': air})['air']['cloud'], cover)

    def test_wind_direction_and_gusts_are_independent(self):
        wind = collect.air_now({'current': {'wind_speed_10m': 9, 'wind_gusts_10m': 25}})['wind']
        self.assertEqual((wind['text'], wind['gusts']), ('9 mph', 'gusts 25'))
        wind = collect.air_now({'current': {'wind_speed_10m': 9, 'wind_direction_10m': 0}})['wind']
        self.assertEqual((wind['text'], wind['gusts']), ('9 mph N', ''))

    def test_calm_wind_keeps_the_hourly_direction_without_shore_or_bugs(self):
        now = dt.datetime(2026, 1, 1).timestamp()
        for speed in (0, 0.4):
            air = dict(self.AIR, wind_speed_10m=speed, wind_gusts_10m=0)
            wind = self.beach(now, self.sources(now), ({'current': air}, 0), faces=135)['scene']['wind']
            self.assertEqual(wind, {'speed': 0, 'text': '0 mph'})
            hours = {key: [value] for key, value in dict(air, time=now, is_day=1).items()}
            mark, = collect.hour_marks(hours, now, now, 135)
            self.assertEqual((mark['mph'], mark['from']), ('0', 315))
            self.assertNotIn('shore', mark)
        del hours['wind_speed_10m']
        mark, = collect.hour_marks(hours, now, now, 135)
        self.assertEqual(mark['from'], 315)
        self.assertFalse({'mph', 'shore'} & mark.keys())

    def test_the_wind_blows_as_it_is_seen_from_the_beach(self):
        now = utc(2026, 12, 29, 15)
        # a beach that faces south: a north wind comes off what lies inland, a south wind off the ocean, a west wind along the shore
        for source, faces, toward, buggy in ((0, 180, 0, True), (180, 180, -180, False), (270, 180, -90, False),
                                             (90, 180, 90, False), (225, 180, -135, False), (315, 190, -55, True),
                                             (270, 350, 100, False), (350, 10, 160, False)):
            air = {'current': {**self.AIR, 'temperature_2m': 18, 'wind_direction_10m': source}}
            wind = self.beach(now, self.sources(now), (air, 0), faces=faces)['scene']['wind']
            self.assertEqual((wind['toward'], wind.get('bugs', False)), (toward, buggy), (source, faces))
            self.assertEqual('bugs likely' in wind['text'], buggy)
        # Apply the thresholds before rounding for display.
        for temp, speed, buggy in ((17.9, 9, False), (18, 9.9, True), (18, 10, False)):
            with self.subTest(temp=temp, speed=speed):
                air = dict(self.AIR, wind_direction_10m=0, temperature_2m=temp, wind_speed_10m=speed)
                wind = self.beach(now, self.sources(now), ({'current': air}, 0), faces=180)['scene']['wind']
                self.assertEqual('bugs likely' in wind['text'], buggy)

    def test_gusts_compare_the_displayed_speeds(self):
        for gust, said in ((9.4, ''), (9.6, 'gusts 10')):
            wind = collect.air_now({'current': {**self.AIR, 'wind_gusts_10m': gust}})['wind']
            self.assertEqual(wind['gusts'], said)

    def test_wave_height_stands_alone(self):
        for extra in ({}, {'wave_period': None}, {'wave_period': 'bad'}, {'wave_period': 1e200}, {'wave_period': 1e-200}):
            with self.subTest(extra=extra):
                sea = collect.sea_now({'current': {'wave_height': 2, 'sea_surface_temperature': 12, **extra}})
                self.assertEqual(sea['waves'], {'text': '2.0 ft', 'height': 2, 'period': 0,
                                                'depth': '10 ft', 'depth_ft': 3 / 0.3048})
                self.assertEqual(sea['water_c'], 12)
        for current, station in (({'sea_surface_temperature': 12}, ''), ({'wave_height': None}, '1234567')):
            card = self.beach(NOW, self.sources(NOW, marine={'current': current}), station=station)
            self.assertIn('Waves unavailable', [r['text'] for r in card['rows']])

    def test_model_time_can_be_old_even_on_a_fresh_fetch(self):
        sea = {'current': {'time': NOW - 7201, 'wave_height': 2, 'sea_surface_temperature': 14}}
        for age in (7200, 7201):
            weather = ({'current': {**self.AIR, 'time': NOW - age}}, 0)
            card = self.beach(NOW, self.sources(NOW, marine=sea), weather)
            said = ' '.join(r['text'] for r in card['rows'])
            self.assertIn('waves as of ' + collect.clock(NOW - 7201), said)
            self.assertEqual('weather as of' in said, age > 7200)
            self.assertTrue({'waves', 'water_c'}.isdisjoint(card['scene']))
            for key in ('air', 'wind'):
                self.assertEqual(key in card['scene'], age <= 7200)

    def test_null_readings_do_not_replace_cached_measurements(self):
        for ask, key in ((collect.forecast, 'weather_code'), (collect.waves, 'wave_height')):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as name:
                cache, place = Path(name), dict(lat=1, lon=2)
                good = {'current': {'time': NOW, key: 0}}
                with mock.patch('time.time', return_value=NOW):
                    ask(cache, place, lambda url: good)
                with mock.patch('time.time', return_value=NOW + 901):
                    empty = {'current': {'time': NOW + 900, 'interval': 900, key: None}}
                    self.assertEqual(ask(cache, place, lambda url: empty), (good, 901))

    def test_usable_forecasts_replace_the_cache_without_current_readings(self):
        hourly = {'time': [NOW + 3600], 'temperature_2m': [0], 'weather_code': [3], 'is_day': [1]}
        daily = {'time': [NOW], 'temperature_2m_min': [0], 'temperature_2m_max': [8], 'weather_code': [3]}
        for part in ({'hourly': hourly}, {'daily': daily}):
            with self.subTest(part=part), tempfile.TemporaryDirectory() as name:
                cache, place = Path(name), dict(lat=1, lon=2)
                with mock.patch('time.time', return_value=NOW):
                    collect.forecast(cache, place, lambda url: {'current': self.AIR})
                fresh = {'current': {'temperature_2m': None}, 'utc_offset_seconds': 0, **part}
                with mock.patch('time.time', return_value=NOW + 901):
                    self.assertEqual(collect.forecast(cache, place, lambda url: fresh), (fresh, 0))
                    self.assertEqual(collect.forecast(cache, place, lambda url: None), (fresh, 0))

    def test_negative_waves_leave_the_water_temperature_and_tide(self):
        for height in (-2, -0.01):
            sea = {'current': {'wave_height': height, 'wave_period': 6, 'sea_surface_temperature': 12}}
            scene = self.beach(NOW, self.sources(NOW, marine=sea))['scene']
            self.assertNotIn('waves', scene)
            self.assertEqual(scene['water_c'], 12)
            self.assertIn('tide', scene)

    def test_wave_length_uses_fractional_depth_and_period_before_rounding(self):
        now = utc(2026, 12, 29, 15)
        for period, depth, length in ((6, 0.5, '43 ft'), (6.45, 3, '109 ft')):
            marine = {'current': {'wave_height': 2, 'wave_period': period}}
            waves = self.beach(now, self.sources(now, marine=marine), depth=depth)['scene']['waves']
            self.assertEqual((waves['length'], waves['period']), (length, period))

    def test_the_length_of_waves_is_that_of_linear_theory(self):
        # the Shore Protection Manual's example, a 10 s wave from deep water to 3 m; then both limits: gT²/2π and T√(gd)
        for period, depth, metres in ((10, 200, 156.1), (10, 3, 53.2), (5, 100, 39.03), (20, 1, 20 * math.sqrt(9.81))):
            self.assertAlmostEqual(collect.wavelength(period, depth), metres, delta=metres * 0.005)
        now = utc(2026, 12, 29, 15)
        for depth, said in ((2, ('87 ft', '7 ft')), (None, ('105 ft', '10 ft')), ('deep', ('105 ft', '10 ft'))):
            with contextlib.redirect_stderr(io.StringIO()):
                waves = self.beach(now, self.sources(now), depth=depth)['scene']['waves']
            self.assertEqual((waves['length'], waves['depth']), said)
        calm = {'current': {'wave_height': 0, 'wave_period': 0, 'sea_surface_temperature': 12}}
        self.assertNotIn('every', self.beach(now, self.sources(now, marine=calm))['scene']['waves'])

    def test_waves_say_how_long_they_get_offshore_and_where_they_break(self):
        waves = collect.sea_now({'current': {'wave_height': 1.6, 'wave_period': 8}})['waves']
        self.assertEqual((waves['length'], waves['far'], waves['breaks']), ('138 ft', '328 ft', 2.1))
        self.assertAlmostEqual(waves['offshore'], 328 / 138, delta=0.02)

    def test_both_forecasts_mark_the_worst_of_three_hours(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        codes = [0, 67, 95, 45, 86, 82, 61, 45, 3, 0, 61, 2, 0, 3, 0, 0, 80, 0]
        times = [start + i * 3600 for i in range(len(codes))]
        hours = {'time': times, 'temperature_2m': [10] * len(codes), 'weather_code': codes, 'is_day': [0] * len(codes)}
        for marks in (collect.hours_row(hours, start)[0]['chart']['marks'], collect.hour_marks(hours, start, times[-1], None)):
            self.assertEqual([m['icon'] for m in marks], [collect.icon(c, False) for c in (95, 86, 45, 61, 3, 80)])
        hours |= {'weather_code': [0, 51, 80, 3] + codes[4:], 'is_day': [0, 0, 1] + [0] * (len(codes) - 3)}
        self.assertEqual(collect.hour_icon(hours, start), collect.icon(80, True))
        hours['weather_code'][:4] = [0, 61, 80, 3]
        self.assertEqual(collect.hour_icon(hours, start), collect.icon(61, False))

    def test_hour_ending_hazards_and_rain_use_the_three_samples_ending_in_the_block(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        times = [start + i * 3600 for i in range(7)]
        base = dict(time=times, temperature_2m=[10] * 7, is_day=[1] * 7)
        # Thunder, precipitation codes and precipitation probability are hour-ending (i+1..i+3).
        hours = base | dict(weather_code=[95, 0, 0, 61, 0, 0, 95],
                            precipitation_probability=[90, 10, 20, 80, 0, 0, 0])
        first, second = collect.hour_marks(hours, start, times[3], None)
        self.assertEqual((first.get('thunder'), first['icon'], first['rain']), (None, collect.icon(61), .8))
        self.assertEqual((second.get('thunder'), second['icon'], second['rain']), (True, collect.icon(95), 0))
        # Fog, visibility and cloud stay instants (i..i+2).
        hours = base | dict(weather_code=[0, 0, 0, 45, 0, 0, 3],
                            visibility=[5000, 5000, 5000, 1000, 5000, 5000, 5000])
        first, second = collect.hour_marks(hours, start, times[3], None)
        self.assertEqual((first.get('fog'), first.get('low_vis'), first['icon']), (None, None, collect.icon(0)))
        self.assertEqual((second.get('fog'), second.get('low_vis'), second['icon']), (True, True, collect.icon(45)))
        hours = base | dict(weather_code=[0, 0, 0, 3, 0, 0, 0])
        first, second = collect.hour_marks(hours, start, times[3], None)
        self.assertEqual((first['icon'], second['icon']), (collect.icon(0), collect.icon(3)))

    def test_overflow_in_the_combined_forecast_costs_only_that_reading(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        hours = dict(time=[start + i * 3600 for i in range(7)], temperature_2m=[10**400] + [10] * 6,
                     weather_code=[3] * 7, is_day=[1] * 7, wind_speed_10m=[7] * 7,
                     precipitation_probability=[20] * 5 + [80, 10**400])
        first, last = collect.hour_marks(hours, start, hours['time'][-1], None)
        self.assertEqual((first['at'], first['rain']), (start + 10800, .8))
        self.assertEqual((last['temp'], last['mph']), ('10°', '7'))
        self.assertNotIn('rain', last)

    def test_rain_uses_the_known_maximum_in_each_block(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        for bad in (None, 'bad', True, -1, 101, float('nan'), float('inf'), 10**400):
            with self.subTest(bad=bad):
                hours = dict(time=[start + i * 3600 for i in range(12)], temperature_2m=[10] * 12,
                             weather_code=[3] * 12, is_day=[1] * 12,
                             precipitation_probability=[20, 10, 80, 30, 0, bad, 0, bad, bad, bad, 20, 30])
                marks = collect.hour_marks(hours, start, hours['time'][-1], None)
                self.assertEqual([m.get('rain') for m in marks], [.8, None, None, .3])
        # A complete zero block keeps 0, while an incomplete zero tail or gap omits rain.
        zero = dict(time=[start + i * 3600 for i in range(6)], temperature_2m=[10] * 6,
                    precipitation_probability=[90, 0, 0, 0, 0, 0])
        self.assertEqual([m.get('rain') for m in collect.hour_marks(zero, start, zero['time'][-1], None)], [0, None])
        # A gap in the timeline keeps in-block probabilities without pulling the following block's.
        hours = dict(time=[start + i * 3600 for i in (0, 1, 3, 4)], temperature_2m=[10] * 4,
                     precipitation_probability=[0, 10, 20, 90])
        self.assertEqual(collect.hour_marks(hours, start, start, None)[0]['rain'], .2)
        hours = dict(time=[start + i * 3600 for i in (0, 4, 5, 6)], temperature_2m=[10] * 4,
                     precipitation_probability=[0, 90, 90, 90])
        self.assertNotIn('rain', collect.hour_marks(hours, start, start, None)[0])

    def test_missing_hour_keeps_samples_in_their_timestamp_block(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        times = [start + i * 3600 for i in (0, 1, 3, 4)]  # hour 2 missing
        hours = dict(time=times, temperature_2m=[10] * 4, is_day=[1] * 4,
                     weather_code=[0, 0, 45, 95], visibility=[5000, 5000, 500, 5000],
                     wind_gusts_10m=[0, 15, 25, 99], precipitation_probability=[0, 0, 0, 90])
        first, second = collect.hour_marks(hours, start, times[-1], None)
        self.assertEqual((first.get('fog'), first.get('low_vis'), first.get('thunder')), (None, None, None))
        self.assertEqual((first['icon'], first['gust'], first.get('rain')), ('', '25+', None))
        self.assertEqual(collect.hours_row(hours, start)[0]['chart']['marks'][0]['icon'], '')
        self.assertEqual((second.get('fog'), second.get('low_vis'), second.get('thunder')), (True, True, True))
        self.assertEqual((second['icon'], second['gust'], second['rain']), (collect.icon(95), '99+', .9))
        # A clear icon still needs every expected timestamp even when all present codes are clear.
        clear = hours | dict(weather_code=[0, 0, 0, 0])
        self.assertEqual(collect.hour_marks(clear, start, start, None)[0]['icon'], '')
        # In-block hazards survive the missing hour.
        self.assertEqual(collect.hour_marks(hours | dict(weather_code=[0, 45, 0, 0]), start, start, None)[0]['icon'],
                         collect.icon(45))
        self.assertEqual(collect.hour_marks(hours | dict(weather_code=[0, 0, 95, 0]), start, start, None)[0]['icon'],
                         collect.icon(95))

    def test_forecast_uses_the_three_gusts_ending_after_each_mark(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        hours = dict(time=[start + i * 3600 for i in range(16)], temperature_2m=[10] * 16,
                     weather_code=[3] * 16, is_day=[1] * 16)
        for bad in (None, '30', True, -1, float('nan'), float('inf'), 10**400):
            with self.subTest(bad=bad):
                hours['wind_gusts_10m'] = [99, 18, 22, 25.6, 0, bad, 0, 18, bad, 45, bad, bad, bad, 0, 0, 0]
                marks = collect.hour_marks(hours, start, start + 15 * 3600, None)
                self.assertEqual([m.get('gust') for m in marks], ['26', '0+', '45+', None, '0', None])
                self.assertFalse(any('mph' in m for m in marks))
        # A short tail or timeline gap marks the known peak with "+" without pulling the next block's gust.
        tail = dict(time=[start + i * 3600 for i in range(3)], temperature_2m=[10] * 3, wind_gusts_10m=[99, 18, 45])
        self.assertEqual(collect.hour_marks(tail, start, start, None)[0]['gust'], '45+')
        gap = dict(time=[start + i * 3600 for i in (0, 1, 3, 4)], temperature_2m=[10] * 4,
                   wind_gusts_10m=[0, 15, 25, 99])
        self.assertEqual(collect.hour_marks(gap, start, start, None)[0]['gust'], '25+')
        empty_gap = dict(time=[start + i * 3600 for i in (0, 4, 5, 6)], temperature_2m=[10] * 4,
                         wind_gusts_10m=[0, 99, 99, 99])
        self.assertNotIn('gust', collect.hour_marks(empty_gap, start, start, None)[0])

    def test_visibility_and_thunder_survive_the_worst_sky_in_the_block(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        hours = dict(time=[start + i * 3600 for i in range(13)], temperature_2m=[10] * 13, is_day=[1] * 13,
                     visibility=[None] * 6 + [4000, 1851, None, 1852, -1, False, 5000])
        for storm in (95, 96, 97, 99):
            hours['weather_code'] = [0, 45, storm, 48, 67, 3, 61, 3, 0, '95', None, 0, 0]
            marks = collect.hour_marks(hours, start, start + 11 * 3600, None)
            self.assertEqual([m.get('fog') for m in marks], [True, True, None, None])
            self.assertEqual([m.get('low_vis') for m in marks], [None, None, True, None])
            self.assertEqual([m.get('thunder') for m in marks], [True, None, None, None])
            self.assertEqual(marks[1]['icon'], collect.icon(67))
            self.assertEqual(marks[3]['icon'], '')
            self.assertFalse(any('gust' in m for m in marks))

    def test_missing_weather_codes_suppress_clear_sky_but_keep_hazards(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        times = [start + i * 3600 for i in range(4)]
        base = dict(time=times, temperature_2m=[10] * 4, is_day=[1] * 4)
        for codes in ([None, 0, 0, 0], [0, None, 0, 0], [0, 0, None, 0], [0, 0, 0, None], [0, 0, 0], [1, None, 0, 0],
                      [3, None, 0, 0]):
            with self.subTest(codes=codes):
                mark, = collect.hour_marks(base | dict(weather_code=codes, visibility=[1000, 5000, 5000, 5000]),
                                           start, start, None)
                self.assertEqual((mark['icon'], mark['low_vis']), ('', True))
        for codes, key, expected in (([45, None, 0, 0], 'fog', 45), ([0, None, 0, 95], 'thunder', 95)):
            with self.subTest(codes=codes):
                mark, = collect.hour_marks(base | dict(weather_code=codes), start, start, None)
                self.assertEqual((mark.get(key), mark['icon']), (True, collect.icon(expected)))

    def test_visibility_and_gusts_without_sky_data(self):
        start = dt.datetime(2026, 1, 1).timestamp()
        hours = dict(time=[start + i * 3600 for i in range(4)], temperature_2m=[10, 11, 12, 13],
                     visibility=[None, 0, None, None], wind_gusts_10m=[None, 21, 15, 18])
        mark, = collect.hour_marks(hours, start, start, None)
        self.assertEqual(mark, dict(at=start, temp='10°', icon='', low_vis=True, gust='21'))
        hours.update(temperature_2m=[None, 11, 12, 13], weather_code=[0, 97, None, None])
        mark, = collect.hour_marks(hours, start, start, None)
        self.assertEqual((mark['temp'], mark['thunder'], mark['gust']), ('', True, '21'))

    def test_the_noon_sun_does_not_set_the_shore_for_the_forecast(self):
        now = dt.datetime(2026, 1, 1).timestamp()
        hours = {k: [v] for k, v in dict(self.AIR, time=now, is_day=1, wind_direction_10m=180).items()}
        beach = self.beach(now, self.sources(now), ({'current': self.AIR}, 0))
        self.assertEqual(beach['scene']['faces'], 180)
        collect.unite(beach, {'rows': []}, hours, {'lat': 40, 'lon': -75})
        mark, = next(r['chart'] for r in beach['rows'] if 'chart' in r)['hours']
        self.assertEqual(mark['from'], 180)
        self.assertNotIn('shore', mark)

    def test_tide_chart_keeps_the_active_forecast_mark_after_two_hours(self):
        start = dt.datetime(2026, 1, 1, 12).timestamp()
        now = start + 10799
        beach = {'rows': collect.tide_row([], [[now, 2]], now)}
        hours = dict(time=[start + i * 3600 for i in range(4)], temperature_2m=[10] * 4, weather_code=[0, 0, 0, 95])
        collect.unite(beach, {'rows': []}, hours, {'lat': 40, 'lon': -75})
        first = beach['rows'][0]['chart']['hours'][0]
        self.assertEqual((first['at'], first.get('thunder')), (start, True))

    def test_the_tide_and_the_weather_share_one_band(self):
        at = [NOW + 3600 * i for i in range(30)]
        hours = {'time': at, 'temperature_2m': [10] * 30, 'weather_code': [61] * 30, 'is_day': [1] * 30,
                 'precipitation_probability': [20, 80, 30] * 10, 'wind_speed_10m': [7] * 30,
                 'wind_direction_10m': [180] * 30}
        beach = {'scene': {'shore_faces': 180}, 'rows': [{'chart': {'kind': 'sea', 'start': at[0], 'end': at[-1]}}]}
        ahead = {'rows': [{'chart': {'kind': 'heat'}}, {'days': []}]}
        collect.unite(beach, ahead, hours, {'lat': 33.9, 'lon': -78.1})
        tide = beach['rows'][0]['chart']
        self.assertTrue(tide['hours'])
        for mark in tide['hours']:
            self.assertEqual(dt.datetime.fromtimestamp(mark['at']).hour % 3, 0)
            self.assertEqual((mark['mph'], mark['shore']), ('7', 'on'))
            idx = at.index(mark['at'])
            ahead_rain = hours['precipitation_probability'][idx + 1:idx + 4]
            self.assertEqual(mark.get('rain'), max(ahead_rain) / 100 if ahead_rain else None)
        self.assertEqual({rises for _, rises, _ in tide['sun']}, {0, 1})
        self.assertEqual(ahead['rows'], [{'days': []}])
        # with no tide to share it, the forecast keeps its temperatures
        ahead = {'rows': [{'chart': {'kind': 'heat'}}]}
        collect.unite({'rows': []}, ahead, hours, {'lat': 33.9, 'lon': -78.1})
        self.assertEqual(len(ahead['rows']), 1)

    def test_the_water_is_set_among_a_year_of_its_own_and_not_an_old_one(self):
        times = [f'2026-{month:02}-{day:02}T00:00' for month in range(1, 13) for day in range(1, 28)]
        data = {'hourly': {'time': times, 'sea_surface_temperature': [20] * (len(times) - 1) + [-0.4]}}
        with tempfile.TemporaryDirectory() as folder:
            cache, place = Path(folder), {'lat': 1, 'lon': 2}
            year = collect.water_year(cache, place, NOW, -0.2, lambda url: data)
            self.assertEqual((year['text'], year['least'], year['most']), ('0\u00b0C', '0\u00b0', '20\u00b0'))
            saved = json.loads((cache / 'water-year.json').read_text())
            (cache / 'water-year.json').write_text(json.dumps(saved | {'at': saved['at'] - 15 * 86400}))
            self.assertIsNone(collect.water_year(cache, place, NOW, 5, lambda url: None))

    def test_a_missing_source_leaves_out_only_its_part(self):
        now = utc(2026, 12, 29, 15)
        parts = {'air', 'wind', 'waves', 'water_c', 'tide'}

        def left(card):
            return parts & set(card['scene']), [r['text'] for r in card['rows'] if r.get('color') == 'warn']
        good = ({'current': self.AIR}, 0)
        self.assertEqual(left(self.beach(now, self.sources(now), None)), (parts - {'air', 'wind'}, ['no answer: weather']))
        self.assertEqual(left(self.beach(now, self.sources(now), (good[0], 7200))),
                         (parts - {'air', 'wind'}, ['out of date: weather 2 h ago']))
        self.assertEqual(left(self.beach(now, self.sources(now, marine=None), good)),
                         (parts - {'waves', 'water_c'}, ['no answer: waves']))
        half = {'current': {'wave_height': None, 'wave_period': 5, 'sea_surface_temperature': 60}}
        self.assertEqual(left(self.beach(now, self.sources(now, marine=half), good)), (parts - {'waves'}, ['Waves unavailable']))
        card = self.beach(now, self.sources(now, tides=None), good)
        self.assertEqual(left(card), (parts - {'tide'}, ['no answer: tides']))
        self.assertIn('the waterline is not known, only drawn', [r['text'] for r in card['rows']])

        def broken(url):
            raise OSError('no curl')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(left(self.beach(now, broken)), (set(), ['no answer: alerts, weather, waves, tides']))

    def test_a_gap_between_turns_is_unknown_but_a_measured_curve_still_counts(self):
        turns = [(NOW, 0, 'L'), (NOW + 18 * 3600, 4, 'H')]
        self.assertAlmostEqual(collect.level(turns, [], NOW + 9 * 3600), 2)
        turns[1] = (NOW + 19 * 3600, 4, 'H')
        self.assertEqual(collect.tide_now(turns, [], NOW + 900), {})
        self.assertEqual(collect.level(turns, [[NOW, 0], [NOW + 1800, 1]], NOW + 900), 0.5)
        turns[1] = (NOW + 6 * 3600, 4, 'H')
        gap = [[NOW, 0], [NOW + 1800, 1], [NOW + 7200, 2]]
        self.assertIsNone(collect.level(turns, gap, NOW + 3600))
        self.assertEqual([collect.level(turns, gap, NOW + s) for s in (1800, 7200)], [1, 2])

    def test_a_curve_without_reliable_turns_gives_only_the_level(self):
        curve = [[NOW - 900, 4], [NOW + 900, 5]]
        for left, right, hours in (('L', 'L', 12), ('H', 'H', 12), ('L', 'H', 19)):
            with self.subTest(left=left, right=right, hours=hours):
                turns = [(NOW - 3600, 6 if left == 'H' else 0, left),
                         (NOW + (hours - 1) * 3600, 6 if right == 'H' else 0, right)]
                with mock.patch.object(collect, 'tides', return_value=(turns, curve, 0)):
                    card = self.beach(NOW, self.sources(NOW), ({'current': self.AIR}, 0))
                self.assertNotIn('tide', card['scene'])  # Swift requires a direction with it
                self.assertEqual(card['scene']['waterline']['height'], 4.5)
                self.assertIn('4.5 ft', card['rows'][0]['text'])
                self.assertEqual(collect.tide_now(turns, [], NOW), {})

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
        self.assertTrue(card['scene']['tide'].get('estimated'))
        self.assertFalse(collect.tide_now([(0, 1, 'L'), (100, 3, 'H')], [(50, 2)], 50)['tide'].get('estimated'))
        # just before a turn the direction is still that of the turn to come
        self.assertTrue(self.beach(now + 3 * 3600 - 60, full)['scene']['tide']['rising'])
        self.assertFalse(self.beach(now + 3 * 3600 + 60, full)['scene']['tide']['rising'])

    def test_past_events_on_the_same_night_are_gone(self):
        now = dt.datetime(2026, 12, 14, 2).timestamp()
        sky = mock.Mock()
        sky.nearest_phase.side_effect = [now - 60, now + 86400]
        sky.showers.return_value = [('Geminid', now - 60)]
        sky.lit.return_value = 0
        rows = collect.sky_events(sky, {'lat': 40}, now)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['text'].startswith('New moon'))

    def test_events_are_announced_when_they_are_near(self):
        turns = [(NOW + i * 21600, (5 if i != 9 else 7) if i % 2 else 1 - (i == 8), 'LH'[i % 2]) for i in range(1400)]
        # the row says the height on the chart's day too: a short screen has no chart
        for now, high, low in ((NOW, ', 7.0 ft', ', 0.0 ft'), (NOW + 5 * 21600, ', 7.0 ft', ', 0.0 ft')):
            rows = [r['text'].rsplit(' ', 2)[0] for r in collect.tide_events(turns, now)]
            self.assertEqual(rows, [f'Unusually high tide{high}', f'Unusually low tide{low}'])
        self.assertEqual(collect.tide_events(turns, NOW + 20 * 21600), [])
        self.assertEqual(collect.tide_events(turns[:100], NOW), [])  # too few to say what is usual
        place = {'lat': 40.0, 'lon': -75.0}
        names = [r['text'].split(' ')[0] for r in collect.sky_events(SKY, place, utc(2026, 12, 13, 20))]
        self.assertEqual(names, ['Geminid'])
        self.assertIn('Full moon', collect.sky_events(SKY, place, utc(2026, 12, 23, 20))[0]['text'])
        self.assertEqual(collect.sky_events(SKY, place, utc(2026, 12, 18, 20)), [])

    def test_the_sun_and_the_moon_say_how_long_until_they_rise_or_set(self):
        place, met = {'lat': 40.0, 'lon': -75.0}, set()
        for hour in range(0, 30 * 24, 5):  # a month has every pair of up and down
            now = utc(2026, 12, 1) + hour * 3600
            sky = collect.sky_now(SKY, place, now)
            met.add((sky['sun']['below'], sky['moon']['below']))
            for name, body in (('sun', SKY.sun), ('moon', SKY.moon)):
                spot = sky[name]
                self.assertEqual(spot['below'], spot['up'] < -0.833, (name, now))
                word, text = spot['text'].split(' ', 1)
                self.assertEqual(word, name + ('rise' if spot['below'] else 'set'))
                left = sum(int(part[:-1]) * {'h': 60, 'm': 1}[part[-1]] for part in text.split()) * 60
                # at that time and not before it, it is at the horizon
                self.assertAlmostEqual(SKY.place(body, now + left, 40, -75)[0], -0.833, delta=0.25)
                # what is ahead ends where it sets, and starts here or, from below, where it will rise
                first, last = spot['ahead'][0][0], spot['ahead'][-1][-1]
                self.assertEqual(last[0], spot['set'])
                self.assertEqual(first, [spot['bearing'], round(spot['up'], 2)] if not spot['below'] else [spot['rise'], first[1]])
                self.assertAlmostEqual(last[1], -0.833, delta=0.05)
                self.assertEqual(bool(spot['past']), not spot['below'])
                self.assertTrue(all(alt > -0.9 for run in spot['past'] + spot['ahead'] for _, alt in run))
        self.assertEqual(len(met), 4)

    def test_a_brief_moonrise_survives_a_refresh(self):
        start = utc(2026, 12, 5)
        for offset in (0, 300):
            events = SKY.crossings(start + offset, start + 86400, 73.21, 0, SKY.moon)
            self.assertEqual([rise for _, rise in events], [True, False])
            for (at, _), expected in zip(events, (utc(2026, 12, 5, 8, 40, 52), utc(2026, 12, 5, 8, 49, 41))):
                self.assertAlmostEqual(at, expected, delta=5)

    def test_a_day_without_a_moonrise_counts_down_to_the_next_one(self):
        days = [utc(2026, 12, d, 5) for d in range(1, 31)]  # from midnight to midnight there
        bare = [d for d in days if not any(rises for _, rises in SKY.crossings(d, d + 86400, 40, -75, SKY.moon))]
        self.assertTrue(bare)
        for day in bare:
            moons = [collect.sky_now(SKY, {'lat': 40.0, 'lon': -75.0}, day + h * 3600)['moon'] for h in range(24)]
            self.assertTrue(all('text' in moon for moon in moons))
            self.assertTrue(moons[-1]['text'].startswith('moonrise'))

    def test_a_sun_that_does_not_set_has_light_and_no_countdown(self):
        for month, up in ((6, True), (12, False)):
            sun = collect.sky_now(SKY, {'lat': 80.0, 'lon': 0.0}, utc(2026, month, 21))['sun']
            self.assertEqual((sun['up'] > 0, 'text' in sun, 'ahead' in sun), (up, False, up))

    def test_the_sky_is_where_it_is_from_the_way_the_beach_faces(self):
        def sun(*when, faces=180.0, lat=40.0, body='sun'):
            return collect.sky_now(SKY, {'lat': lat, 'lon': -75.0}, utc(*when), faces)[body]
        # azimuths of the rising and the setting sun at 40 N: 58 and 302 in midsummer, 120.5 and 239.5 in midwinter
        for month, day, rise, setting, noon in ((6, 21, -122.1, 122.1, 73.4), (12, 21, -59.5, 59.5, 26.6), (3, 20, -90.7, 90.9, 50.0)):
            high = sun(2026, month, day, 17, 2)
            self.assertAlmostEqual(high['up'], noon, delta=0.3)
            self.assertLess(abs(high['bearing']), 4, month)
            self.assertAlmostEqual(high['rise'], rise, delta=0.6)
            self.assertAlmostEqual(high['set'], setting, delta=0.6)
        # a summer morning is behind who looks south, the same sun ahead of who looks east; facing west it is behind
        for faces, bearing in ((180, -115), (90, -25), (270, 155)):
            self.assertAlmostEqual(sun(2026, 6, 21, 10, 30, faces=faces)['bearing'], bearing, delta=4)
        # below, the next rise is told and nothing lies behind it
        night = sun(2026, 12, 22, 4)
        self.assertTrue(night['below'])
        self.assertEqual((round(night['rise']), round(night['set']), night['past']), (-60, 60, []))
        # a path that crosses what is straight behind is two runs, none of them jumping over the view
        path = sun(2026, 6, 21, 17, faces=0.0)['ahead'] + sun(2026, 6, 21, 17, faces=0.0)['past']
        self.assertTrue(all(abs(b[0] - a[0]) < 180 for run in path for a, b in zip(run, run[1:])))
        # no way it faces is known: toward the noon sun, north of the equator and south of it
        for lat, faces in ((40.0, 180), (-40.0, 0)):
            sky = collect.sky_now(SKY, {'lat': lat, 'lon': -75.0}, utc(2026, 3, 20, 17))
            self.assertEqual(sky['faces'], faces)
            self.assertLess(abs(sky['sun']['bearing']), 5)

    def test_the_default_view_faces_the_noon_sun_in_the_tropics(self):
        for lat in (10, -10):
            for month, faces in ((6, 0), (12, 180)):
                sky = collect.sky_now(SKY, {'lat': lat, 'lon': 0}, utc(2026, month, 21, 12))
                self.assertEqual(sky['faces'], faces, (lat, month))
                self.assertLess(abs(sky['sun']['bearing']), 5)

    YEAR = [60, 60, 50, 20, 5, 1, 0, 0, 1, 5, 30, 50]

    def test_a_chance_goes_from_the_middle_of_one_month_to_the_next(self):
        for day, chance in ((dt.date(2027, 1, 16), 60), (dt.date(2027, 4, 1), 35), (dt.date(2026, 12, 31), 55), (dt.date(2027, 1, 1), 55),
                            (dt.date(2026, 7, 16), 0)):
            self.assertAlmostEqual(collect.chance_on(self.YEAR, day), chance, delta=0.6)
        whole = [collect.chance_on(self.YEAR, dt.date(2028, 1, 1) + dt.timedelta(days=d)) for d in range(366)]
        self.assertLess(max(abs(b - a) for a, b in zip(whole, whole[1:])), 1.2)
        self.assertEqual([collect.percent(c) for c in (0, 0.02, 0.4, 1, 56.7, 100)], ['0%', '0.1%', '0.4%', '1%', '57%', '100%'])

    def test_animals_stand_by_what_is_worth_knowing_now(self):
        def animal(name, *chance, icon='bird', **more):
            return {'name': name, 'icon': icon, 'chance': list(chance) if len(chance) == 12 else list(chance) * 12, **more}
        given = [animal('Always', 90), animal('Gannet', *self.YEAR, where='offshore', note='steep dives'),
                 animal('Whale', *[c / 100 for c in self.YEAR], icon='whale'), animal('Summer', *self.YEAR[6:], *self.YEAR[:6]),
                 animal('Drum (catch)', *self.YEAR, icon='fish'), animal('Glow', 8, icon='no such'), animal('Jelly', 3, icon='jelly')]
        rows, wrong = collect.animals(given, dt.date(2027, 1, 16))
        self.assertEqual([r['text'] for r in rows],
                         ['Wildlife', 'Gannet', 'Always', 'Glow', 'Jelly', 'Whale', 'Seasonal catch chances', 'Drum'])
        self.assertEqual(wrong, 0)
        shown = {r['text']: r for r in rows}
        self.assertEqual(shown['Always']['season']['trend'], 0)
        self.assertEqual(shown['Gannet'], {'text': 'Gannet', 'icon': 'bird', 'note': 'Offshore. Steep dives', 'season': {
            'now': 60, 'low': 0, 'high': 60, 'text': '60%', 'least': '0%', 'most': '60%', 'trend': 0}})
        self.assertEqual([shown[n]['icon'] for n in ('Whale', 'Glow', 'Jelly', 'Drum')], ['whale', 'sparkles', 'jelly', 'fish'])
        self.assertEqual((shown['Whale']['season']['text'], shown['Whale']['season']['most']), ('0.6%', '0.6%'))
        self.assertEqual([r['text'] for r in rows if r.get('spare')], ['Jelly', 'Whale'])  # what a short screen leaves out
        self.assertTrue(all('hour' in shown[n]['detail'] for n in ('Wildlife', 'Seasonal catch chances')))
        self.assertIn('monthly', shown['Seasonal catch chances']['detail'])
        self.assertIn('check rules', shown['Seasonal catch chances']['detail'])
        rare, common = animal('Rare', 0.3, *[0.1] * 11), animal('Common', 60, *[80] * 5, 30, *[80] * 5)
        self.assertEqual([r['text'] for r in collect.animals([rare, common], dt.date(2027, 1, 16))[0][1:]], ['Common', 'Rare'])
        trends = [collect.animals(given[1:2], dt.date(2026, month, 20))[0][1]['season']['trend'] for month in (11, 3)]
        self.assertEqual(trends, [1, -1])
        for bad in ({'name': 'x'}, 5, animal('x', *[1] * 11, 101), animal('x', 10**400),
                    {'name': 'x', 'chance': [1] * 11}, {'name': 'x', 'chance': [None] * 12}):
            self.assertEqual(collect.animals([bad], dt.date(2027, 1, 16)), ([], 1), bad)
        rows, _ = collect.animals([rare] * 12 + [given[0], common], dt.date(2027, 1, 16))
        self.assertEqual([r['text'] for r in rows[1:3]], ['Always', 'Common'])
        now = utc(2027, 1, 16, 15)
        card = self.beach(now, self.sources(now), creatures=given)
        self.assertEqual([one['icon'] for one in card['scene']['life']], ['bird', 'bird', 'fish', 'sparkles'])  # not what takes luck

    def test_species_keep_their_icons_and_share_the_scene(self):
        now = utc(2027, 1, 16, 15)
        for kind, names in SPECIES.items():
            for key in {kind, *names.split()}:
                with self.subTest(key=key):
                    given = [{'name': key, 'icon': key, 'chance': [10] * 12}]
                    card = self.beach(now, self.sources(now), creatures=given)
                    self.assertEqual(card['scene']['life'], [{'icon': key, 'chance': 10}])
                    rows = card['rows']
                    i = next(i for i, r in enumerate(rows) if 'season' in r)
                    self.assertEqual(rows[i]['icon'], key)
                    self.assertEqual(rows[i - 1]['text'], 'Seasonal catch chances' if kind == 'fish' else 'Wildlife')

    def test_an_animal_says_the_line_of_the_month(self):
        def note(day, **more):
            rows, wrong = collect.animals([{'name': 'x', 'chance': [5] * 12, 'note': 'plain', **more}], day)
            return rows[1].get('note') if not wrong else wrong
        lines = {'11-2': 'winter', '6': 'June'}
        self.assertEqual([note(dt.date(2027, m, 9), lines=lines) for m in (10, 11, 1, 2, 3, 6)],
                         ['Plain', 'winter', 'winter', 'winter', 'Plain', 'June'])
        for bad in ('text', {'x-2': 'no'}, {'0': 'no'}, {'13': 'no'}, {'1-2-3': 'no'}, {'1': None}):
            self.assertEqual(collect.animals([{'name': 'x', 'chance': [5] * 12, 'lines': bad}], dt.date(2027, 1, 9)), ([], 1))

    def test_each_part_of_the_list_keeps_only_its_first_rows(self):
        given = [{'name': f'{icon}{i}', 'icon': icon, 'chance': [5] * 12} for icon in ('bird', 'fish') for i in range(14)]
        rows = collect.animals(given, dt.date(2027, 1, 16))[0]
        split = [r['text'] for r in rows].index('Seasonal catch chances')
        self.assertEqual((split - 1, len(rows) - split - 1), (12, 7))
        self.assertEqual([sum(not r.get('spare') for r in part) for part in (rows[1:split], rows[split + 1:])], [3, 2])

    def test_catch_marker_overrides_the_drawing(self):
        given = [dict(name='Ray (catch)', icon='ray', chance=[12] * 12)]
        rows, _ = collect.animals(given, dt.date(2027, 1, 16))
        self.assertEqual([r['text'] for r in rows], ['Seasonal catch chances', 'Ray'])
        self.assertEqual(rows[1]['icon'], 'ray')

    def test_a_shark_that_is_caught_stands_with_the_fish(self):
        given = [{'name': icon, 'icon': icon, 'chance': [5] * 12} for icon in ('dogfish', 'smallshark', 'shark')]
        texts = [r['text'] for r in collect.animals(given, dt.date(2027, 1, 16))[0]]
        split = texts.index('Seasonal catch chances')
        self.assertEqual((texts[1:split], sorted(texts[split + 1:])), (['shark'], ['dogfish', 'smallshark']))

    def test_a_resident_stays_among_twelve_at_their_peak(self):
        resident = {'name': 'Resident', 'chance': [30] * 12}
        visitors = [{'name': str(i), 'chance': [3] + [1] * 11} for i in range(12)]
        rows = collect.animals([*visitors, resident], dt.date(2027, 1, 16))[0]
        self.assertEqual(rows[1]['text'], 'Resident')

    def test_animals_balance_the_chance_now_with_the_time_of_year(self):
        def animal(name, january, rest):
            return {'name': name, 'chance': [january] + [rest] * 11}
        given = [animal('Common at its low', 90, 99), animal('Rare at its best', 5, 1)]
        rows = collect.animals(given, dt.date(2027, 1, 16))[0]
        self.assertEqual([r['text'] for r in rows[1:]], ['Common at its low', 'Rare at its best'])
        self.assertEqual(rows[0]['columns'], ['low', 'range', 'high', 'now'])

    def test_weather_has_a_curve_of_hours_and_the_days_side_by_side(self):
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
        hours, coming = card(data)
        days, chart = coming['days'], hours['chart']
        self.assertTrue(all(chart['start'] <= at <= chart['end'] for at, _ in chart['runs'][0]))
        self.assertEqual((len(chart['runs'][0]), len(chart['marks'])), (24, 8))
        self.assertEqual({m['icon'] for m in chart['marks']}, {'cloud.rain.fill'})
        # yesterday, in an answer kept through an outage, is gone; a code nobody knows still has an icon
        self.assertEqual([(d['icon'], d['low'], d['high']) for d in days], [('cloud.sun.rain.fill', 35, 60), ('cloud.fill', 40, 70)])
        # hours that cannot be read leave out the curve alone; a number that is none never reaches the file
        for bad in (None, {}, {**data['hourly'], 'temperature_2m': [float('nan')] * 72}):
            self.assertEqual([('chart' in r) for r in card({**data, 'hourly': bad})], [False])
        # one hour or one day without a number is that one alone, and the curve does not cross the gap
        for bad in (None, 10**400):
            temperatures = [bad if h == 20 else 50 for h in range(72)]
            days = {**data['daily'], 'temperature_2m_max': [50, bad, 70]}
            hours, coming = card({**data, 'hourly': {**data['hourly'], 'temperature_2m': temperatures}, 'daily': days})
            self.assertEqual((len(hours['chart']['runs']), len(coming['days'])), (2, 1))
        self.assertEqual([r['text'] for r in collect.weather_card(None, 0)['rows']], ['no weather answer'])
        self.assertEqual(set(collect.ICONS), set(collect.WEATHER))

    def test_the_marine_zone_adds_only_new_alerts(self):
        storm = {'id': 'one', 'properties': {'event': 'Storm'}}
        craft = {'properties': {'id': 'two', 'event': 'Small Craft Advisory'}}
        for zone in ('ANZ335', 'anz335', 'ANZ335&x', 'ANZ٣٣٥', 335, None):
            urls = []

            def alerts(url):
                urls.append(url)
                return {'features': [storm, craft, craft] if '?zone=' in url else [storm]}
            card = self.beach(NOW, self.sources(NOW, alerts=alerts), marine_zone=zone)
            self.assertIn('Storm', [r['text'] for r in card['rows']])
            if zone == 'ANZ335':
                self.assertIn('https://api.weather.gov/alerts/active?zone=ANZ335', urls)
                self.assertEqual([r['text'] for r in card['rows'][:2]], ['Storm', 'Small Craft Advisory'])
            else:
                self.assertEqual(len(urls), 1)

    def test_point_and_marine_alerts_report_failures_separately(self):
        note = collect.row('Marine alerts not checked', 'dim')
        missing = collect.row('no answer: alerts', 'warn')
        for zone, failed, expected in ((None, '', [note]), ('XYZ123', '?zone=', [note]), ('XYZ123', '?point=', [missing]),
                                       ('XYZ123', '?', [missing, note]), ('XYZ123', '', [])):
            with self.subTest(zone=zone, failed=failed):
                def alerts(url):
                    return None if failed and failed in url else {'features': []}
                card = self.beach(NOW, self.sources(NOW, alerts=alerts), ({'current': self.AIR}, 0), marine_zone=zone)
                self.assertEqual([r for r in card['rows'] if 'color' in r], expected)

    def test_failed_refresh_keeps_cached_warnings_but_marks_the_gap(self):
        with tempfile.TemporaryDirectory() as name:
            def beach(alerts):
                return collect.beach_card(Path(name), {}, '', None, marine_zone='XYZ123', get=lambda url: alerts)
            with mock.patch('time.time', return_value=NOW):
                beach({'features': [{'properties': {'event': 'Storm'}}]})
            with mock.patch('time.time', return_value=NOW + 301):
                rows = beach(None)['rows']
            self.assertEqual([r['text'] for r in rows], ['Storm', 'Marine alerts not checked'])

    @mock.patch('time.time', return_value=NOW)
    def test_only_future_onsets_precede_the_end_time(self, _):
        def date(at):
            return dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()
        for onset in (date(NOW + 60), date(NOW), 'bad'):
            info = dict(event='Gale', onset=onset, ends=date(NOW + 7200))
            alert, = collect.alert_rows({'features': [{'properties': info}]})
            first, last = (dt.datetime.fromtimestamp(NOW + later) for later in (60, 7200))
            until = f'{last:%H:%M}' if last.date() == first.date() else f'{last:%a %H:%M}'
            when = f'{first:%a %H:%M}\u2013{until}' if onset == date(NOW + 60) else f'until {last:%a %H:%M}'
            self.assertEqual(alert['text'], f'Gale {when}')

    def test_alert_expiry_is_an_update_deadline(self):
        date = '2099-01-01T00:00:00Z'
        rows = collect.alert_rows({'features': [{'properties': {'expires': date, **extra}} for extra in ({}, {'ends': date})]})
        self.assertTrue(rows[0]['text'].startswith('Alert update due '))
        self.assertTrue(rows[1]['text'].startswith('Alert until '))

    def test_a_replaced_or_overdue_alert(self):
        def alerts(*properties):
            return [r['text'] for r in collect.alert_rows({'features': [{'properties': p} for p in properties]})]
        old = {'id': 'one', 'event': 'Gale Warning'}
        new = {'id': 'two', 'event': 'Storm Warning', 'references': [{'identifier': 'one'}]}
        self.assertEqual(alerts(old, new), ['Storm Warning'])
        self.assertEqual(alerts({'event': 'Winter Storm Watch', 'urgency': 'Past'}), [])
        new = {'id': 'two', 'event': 'Storm Warning',
               'parameters': {'expiredReferences': ['w@noaa.gov,one,2026-01-01T00:00:00-05:00']}}
        self.assertEqual(alerts(old, new), ['Storm Warning'])

        def ago(hours):
            return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat()
        self.assertIn('update overdue since', alerts({'expires': ago(1)})[0])
        self.assertEqual(alerts({'expires': ago(13)}, {'ends': ago(1)}), [])

    def test_the_marine_zone_warns_without_a_location(self):
        storm = {'features': [{'properties': {'event': 'Storm'}}]}
        with tempfile.TemporaryDirectory() as name:
            card = collect.beach_card(Path(name), {}, '1234567', None, now=NOW,
                                      get=self.sources(NOW, alerts=storm), marine_zone='ANZ335')
        self.assertIn('Storm', [r['text'] for r in card['rows']])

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

    def test_a_late_collector_creates_nothing_after_disable(self):
        with tempfile.TemporaryDirectory() as name, mock.patch.object(os, 'umask'):
            home = Path(name)
            with mock.patch.object(Path, 'home', return_value=home), mock.patch.object(collect, 'run_json', return_value=None):
                collect.main(['collect', home / 'config.json', home / 'state/widgets.json'])
            self.assertFalse((home / 'state').exists())

    def test_a_bad_config_warns_and_keeps_the_local_cards(self):
        for data in (b'{', b'null', b'\xff'):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as name:
                config, out = Path(name) / 'config', Path(name) / 'board'
                config.write_bytes(data)
                with mock.patch.object(Path, 'home', return_value=Path(name)), mock.patch.object(os, 'umask'):
                    with mock.patch.object(collect, 'run_json', return_value=None):
                        collect.main(['collect', config, out])
                cards = json.loads(out.read_text())['cards']
                self.assertEqual([card['title'] for card in cards], ['Widgets', 'Waiting on you', 'Agents', 'Tokens'])
                self.assertEqual(cards[0]['rows'][0], {'text': 'the config cannot be read', 'color': 'warn'})

    def test_a_location_that_cannot_be_read_stops_no_other_card(self):
        for location in ({'lat': '12,3', 'lon': 1}, 'Town', {'lat': 'nan', 'lon': 1}):
            cards = self.collected({'location': location})
            self.assertEqual([c['title'] for c in cards], ['Waiting on you', 'Agents', 'Tokens', 'Forecast'])
            self.assertEqual(cards[-1]['rows'], [{'text': 'the location cannot be read', 'color': 'warn'}])

    def test_the_forecast_stands_last_in_the_right_column(self):
        cards = self.collected({'location': {'lat': 40, 'lon': -75}})
        self.assertEqual([c['title'] for c in cards], ['Beach', 'Waiting on you', 'Agents', 'Tokens', 'Forecast'])
        self.assertEqual({c['title']: c.get('column') for c in cards[-2:]}, {'Tokens': 3, 'Forecast': 3})

    def test_the_way_the_beach_faces_is_a_number_or_said_to_be_none(self):
        now = utc(2026, 12, 29, 15)
        for faces, toward, warned in (('135', 0, False), ('', None, False), ('nan', None, True), ('south', None, True)):
            with contextlib.redirect_stderr(io.StringIO()):
                card = self.beach(now, self.sources(now), ({'current': self.AIR}, 0), faces=faces)
            self.assertEqual(card['scene']['wind'].get('toward'), toward, faces)
            self.assertEqual('the way the beach faces cannot be read' in [r['text'] for r in card['rows']], warned, faces)

    def test_inland_and_without_a_station_nothing_is_missing(self):
        now = utc(2026, 12, 29, 15)
        dry = {'current': dict.fromkeys(('wave_height', 'wave_period', 'sea_surface_temperature'))}
        card = self.beach(now, self.sources(now, marine=dry), ({'current': self.AIR}, 0), station='')
        self.assertEqual([r['text'] for r in card['rows'] if r.get('color') in ('warn', 'dim')], [])

        failed = self.sources(now, marine=dry, alerts=None)
        card = self.beach(now, failed, ({'current': self.AIR}, 0), station='')
        self.assertIn('no answer: alerts', [r['text'] for r in card['rows']])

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
        self.assertEqual((card['title'], card['detail'], card['column']),
                         ('Waiting on you  1', '1 could not be checked', 2))
        self.assertEqual(card['color'], 'warn')
        self.assertEqual([(r['name'], r['text']) for r in card['rows']], [('a', 'Do a')])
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
                         [('root password  2', 'sudo', None), (None, 'later', 'dim'), ('YubiKey  1', 'key', None),
                          ('browser  1', 'web', None), ('review  1', 'pr', None), ('in person  1', 'hands', None)])
        self.assertEqual([r['gap'] for r in card['rows'] if 'gap' in r], [4, 10, 10, 10, 10])

    def test_waiting_on_you_shows_every_step(self):
        card = self.todo([('wait', 'root', 'NOT READY: x'), *((f's{i}', 'root', 'x') for i in range(30))])
        self.assertEqual([r['name'] for r in card['rows']], [*(f's{i}' for i in range(30)), 'wait'])
        self.assertEqual((card['rows'][0]['lead'], card['title']), ('root password  31', 'Waiting on you  31'))

    def test_waiting_on_you_keeps_both_accounts_from_owner_todo(self):
        owner = collect.load('owner_todo', ROOT / 'scripts/owner-todo.py')
        queue = {'items': [{'id': 'renew', 'by': 'Session', 'account': account, 'uid': os.geteuid() + i,
                            'command': 'make renew', 'what': f'Renew {account}', 'needs': 'SSO'}
                           for i, account in enumerate(('work', 'home'), 1)]}
        items, notes = owner.todo_items(queue, [])
        self.assertEqual(notes, [])
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name)
            owner.write_count({'items': items}, cache / 'owner-count')
            card = collect.todo_card(cache)
        self.assertEqual(card['title'], 'Waiting on you  2')
        self.assertEqual([(r['name'], r['text']) for r in card['rows']],
                         [('[work, Session] renew', 'Renew work'), ('[home, Session] renew', 'Renew home')])

    def test_a_note_that_fits_its_column_is_not_cut(self):
        note = 'Replace every one of the old bulbs in the long upstairs hallway, then the two by the back door'
        self.assertEqual(collect.brief(note), note)

    @mock.patch.object(collect, 'NOTE', 48)
    def test_notes_are_shortened_to_their_first_clause(self):
        self.assertEqual([collect.brief(collect.clause(t)) for t in (
            'Water it (once, outside) today. Then more', 'Paint the fence; then wait', 'Read v1.2 (cut off',
            'Buy a long ladder for the gutters at the back, then put it away in the shed',
            'Short, with a comma')],
            ['Water it today', 'Paint the fence', 'Read v1.2',
             'Buy a long ladder for the gutters at the back\u2026', 'Short, with a comma'])

    @mock.patch.object(collect, 'NOTE', 48)
    def test_a_shortened_note_ends_at_a_word_with_nothing_left_open(self):
        for text, short in (
                ('Replace every one of the old bulbs in the long upstairs hallway', 'Replace every one of the old bulbs in the long\u2026'),
                ('Press the button that is labelled "Allow this computer always"', 'Press the button that is labelled\u2026'),
                ('Say "yes. and no" to it', 'Say yes\u2026'),
                ('Open the panel [the second one', 'Open the panel the second one\u2026'),
                ('Wait for the parts,', 'Wait for the parts\u2026'),
                ("Check the neighbours' gate isn't 'stuck'", "Check the neighbours' gate isn't 'stuck'"),
                ('x' * 60, 'X' + 'x' * 46 + '\u2026')):
            clause = collect.clause(text)
            self.assertEqual(collect.brief(clause), short)
            self.assertLessEqual(len(collect.brief(clause)), collect.NOTE)

    @mock.patch.object(collect, 'NOTE', 48)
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
            self.assertEqual(collect.agents_card(Path(name))['rows'][0]['body'][0]['text'],
                             'Answer why does the meter jump when the laptop\u2026')

    def test_agents_card_lists_every_recent_session(self):
        with tempfile.TemporaryDirectory() as name:
            now = time.time()
            Path(name, 'owner-steps').write_text('a [Mac Setup]\troot\tx\ty\nb [Mac Setup]\troot\tx\ty\nc\troot\tx\ty\n')
            for file, age, body in (('named-Mac_Setup-aa.md', 5, '# h\n- Standing: bar work (widgets); then more\n'
                                     '## Now\n- **paint** the bar\n'),
                                    ('named-Sam_s_Health-bb.md', 120, '# h\n'),
                                    ('named-Old-cc.md', 13 * 3600, 'Standing: x\n'),
                                    ('named-Done-dd.md', 90, 'Standing: x\n'), ('named-Done-dd.done', 30, '{}'),
                                    *((f'named-N{i}-ee.md', 200 + i, 'Standing: x\n') for i in range(20))):
                path = Path(name, file)
                path.write_text(body)
                os.utime(path, (now - age, now - age))
            card = collect.agents_card(Path(name), Path(name), now)
        self.assertEqual([(r['text'], r['detail'], [(b['text'], b.get('color')) for b in r['body']]) for r in card['rows'][:3]], [
            ('Mac Setup', 'now', [('Paint the bar', None), ('Bar work', 'dim'), ('2 steps waiting on you', 'warn')]),
            ("Sam's Health", '2m ago', [('Its notes do not say what it is doing', 'dim')]), ('N0', '3m ago', [('X', None)])])
        self.assertEqual((len(card['rows']), card['column'], 'detail' in card), (22, 3, False))
        with tempfile.TemporaryDirectory() as name:
            self.assertEqual([r['text'] for r in collect.agents_card(Path(name))['rows']], ['no notes from any in the last 12 h'])

    def test_what_an_agent_is_doing_is_found_in_its_notes(self):
        for lines, what in (
                (['## In flight', '- a', 'Next: paint', '  the shed', '- b'], 'paint the shed'),
                (['## Done', '- a', '## Now', '- PR 5 merged', '1. 10:30 review', '   it', '- c'], 'review it'),
                (['## Update (late)', '- a', '- ~11:xx b', '- c done'], 'b'),
                (['## Update', '- a', '### Next steps', '- b'], 'b'),
                (['## Limits', '- a'], None), ([], None)):
            self.assertEqual(collect.doing(lines), what, lines)

    def test_no_string_swift_cannot_read_reaches_the_file(self):
        board = collect.tidy({'cards': [{'title': 't\ud800', 'rows': [{'text': 'two\n lines  ' + 'x' * 300}]}]})
        self.assertEqual(board['cards'][0]['title'], 't?')
        self.assertEqual(board['cards'][0]['rows'][0]['text'], ('two lines  ' + 'x' * 300)[:200])
        json.dumps(board, ensure_ascii=False).encode()
        card = collect.tidy({'cards': [{'title': '', 'detail': 'a\nb', 'rows': [
            {'text': '', 'lead': 'c\td', 'name': 'e\ud800'}]}]})['cards'][0]
        self.assertEqual((card['detail'], card['rows'][0]['lead'], card['rows'][0]['name']), ('a b', 'c d', 'e?'))
        marks = [{'text': 'a\nb', 'detail': 'c\ud800'}]
        board = collect.tidy({'cards': [{'title': '', 'rows': [
            {'text': '', 'detail': 'd\ud800', 'chart': {'marks': marks}}]}]})
        row = board['cards'][0]['rows'][0]
        self.assertEqual((row['detail'], row['chart']['marks']), ('d?', [{'text': 'a b', 'detail': 'c?'}]))

    def test_without_a_location_there_are_no_weather_cards_and_no_request(self):
        with tempfile.TemporaryDirectory() as name:
            result = collect.collect({'location': {}}, Path(name), Path(name))
        self.assertFalse({'Beach', 'Forecast'} & {c['title'] for c in result['cards']})
        json.dumps(result)

    def test_a_warning_is_never_the_trailing_row_which_a_short_screen_cuts(self):
        now = utc(2026, 12, 29, 15)
        creatures = [{'name': 'n', 'icon': 'bird', 'chance': [50] * 12}, {}]
        with contextlib.redirect_stderr(io.StringIO()):
            beach = self.beach(now, self.sources(now, marine=None), ({'current': self.AIR}, 7200), creatures=creatures,
                               faces='south')['rows']
        hours = {'time': [NOW], 'temperature_2m': [50], 'weather_code': [3], 'is_day': [1]}
        forecast = collect.weather_card({'hourly': hours}, 7200, NOW)['rows']
        todo = self.todo([('a', 'you', 'x')], now=NOW + 7 * 3600)['rows']
        tokens = collect.tokens_card({'accounts': [account('a', 0.14, 'low')],
                                      'unauthenticated': [{'target': 'gone'}]}, now=NOW)['rows']
        for rows, first in ((beach, 5), (forecast, 1), (todo, 1), (tokens, 1)):
            status = [r.get('color') in ('warn', 'dim') and r['text'] != 'Wildlife' for r in rows]
            self.assertEqual(status, [True] * first + [False] * (len(rows) - first), rows)

    def test_a_setting_of_the_wrong_type_is_said_and_stops_nothing(self):
        now = utc(2026, 12, 29, 15)
        for creatures in (5, 'whales', {'name': 'x', 'chance': [1] * 12}):
            card = self.beach(now, self.sources(now), ({'current': self.AIR}, 0), creatures=creatures)
            self.assertIn('1 of the beach animals cannot be read', [r['text'] for r in card['rows']], creatures)

    def test_only_an_empty_location_leaves_the_weather_out_silently(self):
        for location in ({'lat': 40, 'long': -75}, {'name': 'Town'}, {'lat': 40, 'lon': None}):
            cards = self.collected({'location': location})
            self.assertEqual(cards[-1]['rows'], [{'text': 'the location cannot be read', 'color': 'warn'}], location)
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

    def test_calendar_access_clears_the_cached_denial(self):
        with tempfile.TemporaryDirectory() as name, mock.patch.object(collect, 'run_json', return_value=None), \
                mock.patch.object(collect, 'calendar_events') as events:
            home = Path(name)
            cache = home / '.cache/laptop-setup/widgets/cache'
            (cache / 'calendar').mkdir(parents=True)
            events.side_effect = [{'access': access, 'events': []} for access in ('denied', 'full')]

            def message():
                return collect.collect({'calendar': True}, cache, home)['cards'][0]['rows'][0]['text']

            self.assertIn('no access', message())
            # Only the successful grant's cleanup line, with a temporary cache and no permission prompt.
            cleanup = next(line for line in (ROOT / 'Makefile').read_text().splitlines() if 'Calendar access given.' in line)
            subprocess.run(['sh', '-ec', cleanup.strip().rstrip('\\').replace('$$', '$')], check=True,
                           env={'cache': str(cache), 'answer': str(cache / 'calendar-access.json')}, capture_output=True)
            self.assertEqual(message(), 'nothing today or tomorrow')

    def test_the_toggle_explains_how_to_restore_desktop_widgets(self):
        config = (ROOT / 'default.config.yml').read_text().split('desktop_macos_widgets:', 1)[1]
        self.assertIn('Show Widgets > On Desktop', config.split('desktop_widgets_location:', 1)[0])

    def test_widget_config_changes_are_reported_without_a_location_diff(self):
        import yaml
        tasks = yaml.safe_load((ROOT / 'roles/desktop/tasks/macos_widgets.yml').read_text())
        copies = [task for block in tasks for task in block.get('block', [])
                  if 'desktop_widgets_location' in task.get('ansible.builtin.copy', {}).get('content', '')]
        self.assertEqual(len(copies), 1)
        self.assertIs(copies[0].get('diff'), False)
        self.assertEqual(copies[0]['register'], '_desktop_widgets_config')
        self.assertNotIn('changed_when', copies[0])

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


# prints where BoardView.arrange puts each card: title, left edge, height, rows, last row
LAYOUT = '''
let view = BoardView()
if CommandLine.arguments[1] == "animals" {
    let rows = try! JSONDecoder().decode([Row].self, from: FileHandle.standardInput.readDataToEndOfFile())
    let image = NSImage(size: NSSize(width: Double(CommandLine.arguments[2])!, height: 40))
    image.lockFocus()
    for row in rows { view.draw(row, NSRect(origin: .zero, size: image.size)) }
    image.unlockFocus()
    exit(0)
}
if CommandLine.arguments[1] == "hours" {
    let chart = try! JSONDecoder().decode(Chart.self, from: FileHandle.standardInput.readDataToEndOfFile())
    let image = NSImage(size: NSSize(width: Double(CommandLine.arguments[2])!, height: 160))
    image.lockFocus()
    view.draw(chart, NSRect(origin: .zero, size: image.size))
    image.unlockFocus()
    exit(0)
}
if CommandLine.arguments[1] == "tide" {
    let chart = try! JSONDecoder().decode(Chart.self, from: FileHandle.standardInput.readDataToEndOfFile())
    let image = NSImage(size: NSSize(width: Double(CommandLine.arguments[2])!, height: 60))
    image.lockFocus()
    view.draw(chart, NSRect(origin: .zero, size: image.size))
    image.unlockFocus()
    exit(0)
}
if CommandLine.arguments[1] == "board" {
    view.board = try! JSONDecoder().decode(Board.self, from: FileHandle.standardInput.readDataToEndOfFile())
    let size = ProcessInfo.processInfo.environment["BOUNDS"]?.split(separator: "x").compactMap { Double($0) } ?? [1512, 1200]
    view.frame = NSRect(x: 0, y: 0, width: size[0], height: size[1])
    let image = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
    view.cacheDisplay(in: view.bounds, to: image)
    if CommandLine.arguments.count > 2 {
        try! image.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: CommandLine.arguments[2]))
    }
    exit(0)
}
if CommandLine.arguments[1] == "icons" {
    let image = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 72, pixelsHigh: 56, bitsPerSample: 8,
        samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 288, bitsPerPixel: 32)!
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: image)
    precondition(view.creature("leaper", NSPoint(x: 36, y: 28), 14, .white))
    var drawings = Set<Data>()
    for key in CommandLine.arguments.dropFirst(2) {
        let rect = NSRect(x: 0, y: 0, width: 72, height: 56)
        rect.fill(using: .clear)
        precondition(view.species(key, rect), key)
        let pixels = Data(bytes: image.bitmapData!, count: image.bytesPerPlane)
        precondition(pixels.contains { $0 != 0 } && drawings.insert(pixels).inserted, key)
    }
    exit(0)
}
view.board = try! JSONDecoder().decode(Board.self, from: FileManager.default.contents(atPath: CommandLine.arguments[1])!)
view.frame = NSRect(x: 0, y: 0, width: Double(CommandLine.arguments[2])!, height: Double(CommandLine.arguments[3])!)
for (card, rect) in view.arrange(view.board.cards) {
    if CommandLine.arguments.last == "rows" {
        let width = rect.width - 2 * view.pad
        for row in card.rows {
            if row.name != nil {
                view.draw(row, NSRect(x: 0, y: 0, width: width, height: view.height(row, width)))
            } else {
                print(row.text, row.detail ?? "", separator: "|")
            }
        }
        continue
    }
    if let scene = card.scene {
        let image = NSImage(size: rect.size)
        image.lockFocus()
        view.draw(scene, NSRect(origin: .zero, size: rect.size))
        image.unlockFocus()
    }
    print(card.title, Int(rect.minX), Int(rect.height), card.rows.count, card.rows.last?.text ?? "", separator: "|")
}
'''


@unittest.skipUnless(sys.platform == 'darwin' and shutil.which('swiftc'), 'the viewer builds on macOS alone')
class LayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        source = (ROOT / 'roles/desktop/files/widgets/Widgets.swift').read_text()
        # Record the actual text boxes and curve points in the test viewer.
        for before, record in [('let style = NSMutableParagraphStyle()', 'print("box", rect.minX, rect.minY, rect.width, rect.height)'),
                               ('path.move(to: at(run', 'for p in run { let q = at(p[0], p[1]); print("point", q.x, q.y) }')]:
            source = source.replace(before, 'if CommandLine.arguments[1] == "tide" { ' + record + ' }\n' + before)
        source = source.replace('let style = NSMutableParagraphStyle()', """
            if CommandLine.arguments[1] == "animals" || CommandLine.arguments[1] == "hours" {
                print(s, ceil(self.size(s, type).width), rect.width, separator: "|")
            }
            if CommandLine.arguments[1] == "board" { print(s, Int(rect.minY), separator: "|") }
            let style = NSMutableParagraphStyle()""")
        source = source.replace('(s as NSString).draw(with: rect', """
            if mono && CommandLine.arguments.last == "rows" {
                let cell = ("M" as NSString).size(withAttributes: [.font: font]).width
                print(s.prefix(Int(rect.width / cell) - 1))  // reserve one character for the ellipsis
            }
            if CommandLine.arguments[1] == "board" && ProcessInfo.processInfo.environment["BOUNDS"] != nil {
                let used = (s as NSString).size(withAttributes: [.font: font])
                let x = align == .right ? rect.maxX - used.width : align == .center ? rect.midX - used.width / 2 : rect.minX
                print("bounds", s, x, rect.minY, used.width, used.height, separator: "|")
            }
            (s as NSString).draw(with: rect""")
        (cls.folder / 'main.swift').write_text(source.split('let arguments = Array(CommandLine.arguments.dropFirst())')[0] + LAYOUT)
        subprocess.run(['swiftc', str(cls.folder / 'main.swift'), '-o', str(cls.folder / 'layout')], check=True, timeout=300)

    def placed(self, cards, width, height, *, rows=False):
        (self.folder / 'board.json').write_text(json.dumps({'cards': cards}))
        args = [str(self.folder / 'layout'), str(self.folder / 'board.json'), str(width), str(height)]
        return subprocess.run(args + (['rows'] if rows else []), check=True,
                              capture_output=True, text=True, timeout=60).stdout.splitlines()

    CHART = {'kind': 'heat', 'start': 0, 'end': 1, 'low': 0, 'high': 1, 'runs': [], 'marks': []}
    LINE = [{'text': f'r{i}'} for i in range(10)]
    SHORT = [{'title': 'A', 'rows': LINE}, {'title': 'B', 'rows': [{'text': 'curve', 'chart': CHART}, *LINE[:4]]}]  # 252 and 194
    AGENTS = {'title': 'G', 'column': 3, 'rows': LINE[:3]}  # 112

    def test_fit_reports_a_line_too_long_for_one_row(self):
        viewer = str(self.folder / 'viewer')
        subprocess.run(['swiftc', str(ROOT / 'roles/desktop/files/widgets/Widgets.swift'), '-o', viewer], check=True,
                       timeout=300)
        for lines, code, verdict in [('short\n', 0, '0 too long'), ('short\n' + 'much too long ' * 40 + '\n', 1, '1 too long')]:
            done = subprocess.run([viewer, 'fit'], input=lines, capture_output=True, text=True, timeout=60)
            if done.returncode == 2:
                self.skipTest('no screen to measure for')
            self.assertEqual(done.returncode, code, done.stdout)
            self.assertIn(verdict, done.stdout)

    def test_animal_headings_and_names_fit(self):
        given = [{'name': name, 'icon': icon, 'chance': [90] * 12} for name, icon in (
            ('American oystercatcher', 'oystercatcher'), ('Atlantic sharpnose shark', 'smallshark'),
            ('North Atlantic right whale', 'rightwhale'))]
        rows = collect.animals(given, dt.date(2027, 1, 16))[0]
        for width in (392, 632):
            done = subprocess.run([str(self.folder / 'layout'), 'animals', str(width)], input=json.dumps(rows),
                                  capture_output=True, text=True, check=True, timeout=60)
            self.assertTrue(done.stdout)
            for line in done.stdout.splitlines():
                label, needed, available = line.split('|')
                with self.subTest(width=width, label=label):
                    self.assertLessEqual(float(needed), float(available))

    def test_two_digit_winds_fit_the_band(self):
        start = time.time()
        chart = collect.tide_row([(start - 3600, 5, 'H'), (start + 18000, 0, 'L'), (start + 40000, 5, 'H')],
                                 [[start + i * 1800, 2] for i in range(48)], start)[0]['chart']
        shores = ('on', 'off', 'side')
        chart['hours'] = [{'at': chart['start'] + i * 10800 + 3600, 'icon': 'sun', 'temp': '-12°', 'mph': '25',
                           'from': 180, 'shore': shores[i % 3], 'rain': 0.5} for i in range(8)]
        for width in (392, 632):
            done = subprocess.run([str(self.folder / 'layout'), 'hours', str(width)], input=json.dumps(chart),
                                  capture_output=True, text=True, check=True, timeout=60)
            labels = [line.split('|') for line in done.stdout.splitlines() if line.startswith(('25', '-12'))]
            self.assertTrue(labels)
            for label, needed, available in labels:
                with self.subTest(width=width, label=label):
                    self.assertLessEqual(float(needed), float(available))

    def test_tide_labels_clear_the_curve(self):
        now = time.time()
        for width in (392, 632):
            for hours, levels in [([3 + i * 6.2 for i in range(-1, 5)], (5, 0, 5, 0)),
                                  ([3 + i * 6.2 for i in range(-1, 5)], (5, -0.5, 4, 0.4)),
                                  ([-5, 0.1, 3.1, 6.1, 13, 19, 25, 31], (5, 4.8, 5, 0))]:
                with self.subTest(width=width, levels=levels):
                    turns = [(now + h * 3600, levels[i % 4], 'L' if i % 2 else 'H') for i, h in enumerate(hours, -1)]
                    curve = [[now + i * 1800, collect.level(turns, [], now + i * 1800)] for i in range(-4, 53)]
                    chart = collect.tide_row(turns, curve, now)[0]['chart']
                    done = subprocess.run([str(self.folder / 'layout'), 'tide', str(width)], input=json.dumps(chart),
                                          capture_output=True, text=True, check=True, timeout=60)
                    boxes, points = [], []
                    for line in done.stdout.splitlines():
                        kind, *coords = line.split()
                        (boxes if kind == 'box' else points).append(list(map(float, coords)))
                    self.assertTrue(points)
                    self.assertEqual(len(boxes), 1 + 2 * len(chart['marks']))  # now, then time and height for each turn
                    for i, (x, y, w, h) in enumerate(boxes):
                        self.assertTrue(0 <= x < x + w <= width and 0 <= y < y + h <= 60)
                        for a, b, u, v in boxes[:i]:
                            self.assertTrue(x + w <= a or a + u <= x or y + h <= b or b + v <= y)
                        self.assertTrue(all(b < y - 1 or b > y + h + 1 for _, b in points))

    def test_a_numeric_location_name_decodes_as_beach(self):
        with mock.patch.object(collect, 'run_json', return_value=None), contextlib.redirect_stderr(io.StringIO()):
            board = collect.collect({'location': {'lat': 0, 'lon': 0, 'name': 42}}, self.folder, self.folder)
        self.assertTrue(self.placed(board['cards'], 1512, 1200)[0].startswith('Beach|'))

    def test_the_forecast_that_is_collected_decodes(self):
        data = {'utc_offset_seconds': 0, 'daily': {'time': [NOW], 'weather_code': [3], 'temperature_2m_max': [50],
                'temperature_2m_min': [30]}}
        card = collect.weather_card(data, 0, NOW)
        self.assertTrue(card['bare'])
        self.assertTrue(self.placed([card], 1512, 900)[0].startswith('Forecast|'))

    def test_a_scene_that_is_wrong_draws_and_stops_nothing(self):
        scene = {'waves': {'height': 3, 'period': 6, 'text': '3 ft', 'depth': '-7 ft'}, 'water_c': 12, 'air': {'cloud': -1, 'text': '', 'detail': '', 'kind': '', 'heavy': False},
                 'sun': {'up': 5, 'bearing': 0, 'below': False, 'past': [[[0], [0]]], 'ahead': [[[]]]}}
        self.assertTrue(self.placed([{'title': 'Beach', 'scene': scene, 'rows': self.LINE[:1]}], 1512, 1200))

    def test_an_old_board_with_negative_waves_draws(self):
        scene = {'waves': {'height': -2, 'period': 6, 'text': '-2 ft'}, 'water_c': 12}
        self.assertTrue(self.placed([{'title': 'Beach', 'scene': scene, 'rows': self.LINE[:1]}], 1512, 1200))

    def bounds(self, card, size):
        done = subprocess.run([str(self.folder / 'layout'), 'board'], input=json.dumps({'cards': [card, {'title': 'F', 'rows': []}]}), check=True,
                              capture_output=True, text=True, timeout=60, env={**os.environ, 'BOUNDS': size})
        return {s: list(map(float, box)) for kind, s, *box in
                (line.split('|') for line in done.stdout.splitlines() if line.startswith('bounds|'))}

    def test_the_cold_water_caption_clears_the_wave_period(self):
        year = {'now': 12, 'low': 8, 'high': 28, 'text': '12\u00b0C', 'least': '8\u00b0', 'most': '28\u00b0', 'trend': 0}
        for size, depth, water in ((s, d, y) for s in ('1280x800', '1512x945') for d in ('1 ft', '3 ft', '7 ft', '30 ft')
                                   for y in (None, year)):
            for level in range(-1, 8):
                scene = {'water_c': 12, 'water': water, 'waterline': {'height': level, 'low': 0, 'high': 6},
                         'waves': {'height': 1, 'period': 6, 'text': '2.5 ft', 'every': '6 s', 'depth': depth}}
                boxes = self.bounds({'title': 'Beach', 'scene': scene, 'rows': []}, size)
                names = ('Modelled \u00b7 cold water', '2.5 ft', '6 s')
                with self.subTest(size=size, depth=depth, level=level, water=water is not None):
                    for i, one in enumerate(names):
                        for other in names[:i]:
                            (x, y, w, h), (a, b, u, v) = boxes[one], boxes[other]
                            self.assertTrue(x + w <= a or a + u <= x or y + h <= b or b + v <= y, (one, other, boxes[one], boxes[other]))

    def test_a_dim_notice_leads_and_survives_a_short_screen(self):
        notice = 'Marine alerts not checked'
        beach = [{'title': 'Beach', 'scene': {}, 'rows': [*self.LINE, {'text': notice, 'color': 'dim'}]}]
        for height in (700, 850):
            self.assertEqual(self.placed(beach, 1512, height, rows=True)[0], notice + '|', height)

    def test_dim_rows_are_alerts_on_the_beach_card_alone(self):
        def placed(color):
            rows = [{'text': f'd{i}', **color} for i in range(8)]
            return self.placed([{'title': 'A', 'rows': rows}, {'title': 'B', 'rows': self.LINE}], 1512, 300)
        # dim rows on another card reserve nothing from the card after it
        self.assertEqual(placed({'color': 'dim'}), placed({}))

    def steps(self, count):
        return {'title': 'W', 'column': 2, 'rows': [{'text': 'x ' * 150, 'name': f's{i}'} for i in range(count - 1)]
                + [{'text': 'last', 'name': 'end'}]}

    def test_what_waits_has_the_middle_and_the_three_columns_stand_together(self):
        for width, weather, middle, right in ((1512, 0, 434, 1092), (2560, 0, 1076, 2140)):
            self.assertEqual(self.placed([*self.SHORT, self.steps(5), self.AGENTS], width, 600),
                             [f'A|{weather}|252|10|r9', f'B|{weather}|194|5|r3', f'W|{middle}|600|5|last',
                              f'G|{right}|112|3|r2'])

    def test_truncated_step_names_show_the_account(self):
        name = 'renew-the-session-for-the-desktop-widgets'
        card = CollectTests().todo([(f'{name} [{account}, Session]', 'SSO', 'Renew') for account in ('work', 'home')])
        for width in (1512, 1280):
            labels = self.placed([card], width, 800, rows=True)
            self.assertEqual([label.split(',')[0] for label in labels], ['[work', '[home'], width)
            self.assertTrue(all(name not in label for label in labels), width)

    def test_every_step_shows_while_it_can_fit(self):
        self.assertEqual(self.placed([self.steps(38)], 1512, 920), ['W|434|920|38|last'])  # on one line each
        self.assertEqual(self.placed([self.steps(50)], 1512, 920)[0].split('|')[4], 'and 12 more')

    def test_a_card_too_high_for_its_column_is_cut_there_and_never_shows_a_title_alone(self):
        cards = [*self.SHORT, self.AGENTS]
        self.assertEqual(self.placed(cards, 1512, 420), ['A|0|212|8|and 3 more', 'B|0|194|5|r3', 'G|1092|112|3|r2'])
        self.assertEqual(self.placed(cards, 1512, 300), ['A|0|132|4|and 7 more', 'B|0|154|3|and 3 more', 'G|1092|112|3|r2'])

    def test_a_short_screen_drops_the_picture_and_keeps_the_warnings(self):
        warned = [{'title': 'Beach', 'rows': [{'text': 'Tsunami Warning', 'color': 'bad'}, *self.LINE[:5]], 'scene': {}}]
        self.assertEqual(self.placed(warned, 1280, 700)[0].split('|')[3:], ['6', 'r4'])

    def test_a_warning_behind_a_note_is_not_cut_off(self):
        rows = [{'text': 'note', 'color': 'dim', 'detail': 'heading'}, *self.LINE, {'text': 'late warning', 'color': 'warn'}]
        beach = [{'title': 'Beach', 'rows': rows, 'scene': {}}]
        for height in (700, 850):
            shown = self.placed(beach, 1512, height, rows=True)
            self.assertEqual(shown[:2], ['late warning|', 'note|heading'], height)

    def test_the_calendar_and_the_count_never_displace_a_warning(self):
        rows = [*[{'text': f'warning {i}', 'color': 'warn'} for i in range(7)], {'text': 'note', 'color': 'dim'}]
        cards = [{'title': 'Beach', 'rows': rows, 'scene': {}},
                 {'title': 'Calendar', 'rows': [{'text': f'meeting {i}'} for i in range(9)], 'column': None}]
        shown = self.placed(cards, 1280, 420, rows=True)
        self.assertEqual([r for r in shown if r.startswith('warning')], [f'warning {i}|' for i in range(7)])

    def test_the_picture_never_crowds_out_alerts_above_a_full_calendar(self):
        alerts = [{'text': 'Tsunami Warning', 'color': 'bad'}] * 4
        beach = {'title': 'Beach', 'scene': {}, 'rows': [*alerts, {'text': 'note'}]}
        calendar = {'title': 'Calendar', 'rows': self.LINE[:9]}
        forecast = {'title': 'Forecast', 'column': 3, 'rows': [{'text': '', 'chart': self.CHART}, *self.LINE[:5]]}
        for height in range(799, 834):
            cards = self.placed([beach, calendar, self.steps(2), self.AGENTS, forecast], 1512, height)
            self.assertEqual(cards[0].split('|')[3:], ['5', 'note'], height)
            self.assertEqual(cards[1].split('|')[3:], ['9', 'r8'], height)

    def test_a_short_screen_shows_conditions_and_the_next_tide_without_the_picture(self):
        scene = {'air': {'text': '10°C', 'detail': 'Clear', 'cloud': 0, 'kind': '', 'heavy': False},
                 'wind': {'speed': 9, 'text': '9 mph NW'},
                 'tide': {'height': 2, 'low': 0, 'high': 4, 'from': 0, 'to': 4, 'rising': True,
                          'top': '4 ft', 'bottom': '0 ft', 'level': '2 ft', 'togo': '2 ft', 'until': 'high in 3h'}}
        beach = {'title': 'Beach', 'scene': scene, 'rows': [{'text': '', 'chart': self.CHART | {'kind': 'sea'}}]}
        for height in (700, 799):
            self.assertEqual(self.placed([beach], 1280, height, rows=True),
                             ['10°C · 9 mph NW|Clear', 'Predicted ft MLLW|2 ft', 'high in 3h|', '|'])
        del scene['tide']
        self.assertEqual(self.placed([beach], 1280, 700, rows=True), ['10°C · 9 mph NW|Clear', '|'])

    TIDE = {'height': 2, 'low': 0, 'high': 4, 'from': 0, 'to': 4, 'rising': True,
            'top': '4 ft', 'bottom': '0 ft', 'level': '2 ft', 'togo': '2 ft', 'until': 'high water in 3h 00m'}

    def test_compact_rows_say_what_is_predicted_and_modelled(self):
        for water, words in ((15, ' · cold water'), (16, '')):
            beach = {'title': 'Beach', 'scene': {'tide': self.TIDE | {'estimated': True}, 'water_c': water}, 'rows': []}
            self.assertEqual(self.placed([beach], 1280, 700, rows=True),
                             ['Predicted ft MLLW · estimated|2 ft', 'high water in 3h 00m|',
                              f'Modelled water {water}°C{words}|'])

    def test_a_countdown_that_ran_out_is_not_left_up(self):
        for ahead, until in ((-60, []), (3630, ['high water in 1h 00m|'])):
            beach = {'title': 'Beach', 'scene': {'tide': self.TIDE | {'at': time.time() + ahead}}, 'rows': []}
            self.assertEqual(self.placed([beach], 1280, 700, rows=True), ['Predicted ft MLLW|2 ft', *until])

    def drawn(self, mode, given, *more):
        done = subprocess.run([str(self.folder / 'layout'), mode, *more], input=json.dumps(given),
                              capture_output=True, text=True, check=True, timeout=60)
        return [line.split('|') for line in done.stdout.splitlines()]

    def test_the_strip_says_now_and_mph_and_leaves_out_past_weather(self):
        now = time.time()
        hours = [{'at': now + h * 3600, 'icon': 'sun', 'temp': f'{h}°', 'mph': '9'} for h in (-6, 6)]
        chart = self.CHART | {'kind': 'sea', 'start': now - 43200, 'end': now + 43200, 'hours': hours}
        words = [line[0] for line in self.drawn('hours', chart, '632')]
        self.assertTrue({'now', 'N↑ · wind mph', '6°'} <= set(words), words)
        self.assertNotIn('-6°', words)

    def test_a_year_of_one_number_has_no_range(self):
        season = {'now': 5, 'low': 5, 'high': 5, 'text': '5%', 'least': '5%', 'most': '5%', 'trend': 0}
        words = [line[0] for line in self.drawn('animals', [{'text': 'Gannet', 'season': season}], '392')]
        self.assertEqual(words, ['Gannet', '5%'])

    def test_strip_warnings_and_gusts_never_overlap(self):
        now = time.time()
        start = now // 3600 * 3600
        kinds = [{'thunder': True, 'fog': True}, {'low_vis': True}, {'fog': True, 'temp': '', 'icon': ''}, {'thunder': True}, {}]
        hours = [{'at': start + i * 10800 + 3600, 'icon': 'sun.max.fill', 'temp': '-12°', 'mph': '25', 'gust': '100+',
                  'from': 180, 'shore': 'on', **kinds[i % 5]} for i in range(9)]
        chart = self.CHART | {'kind': 'sea', 'start': start, 'end': start + 28 * 3600, 'hours': hours}
        for size in ('1280x800', '1512x945'):
            done = subprocess.run([str(self.folder / 'layout'), 'board'], check=True, capture_output=True, text=True,
                                  input=json.dumps({'cards': [{'title': 'Beach', 'rows': [{'text': '', 'chart': chart}]}]}),
                                  timeout=60, env={**os.environ, 'BOUNDS': size})
            boxes = [(line.split('|')[1], *map(float, line.split('|')[2:])) for line in done.stdout.splitlines()
                     if line.startswith('bounds|') and line.split('|')[1]]
            self.assertTrue({'Fog', 'Vis↓', '100+', 'onshore', 'offshore'} <= {b[0] for b in boxes}, boxes)
            for i, (one, x, y, w, h) in enumerate(boxes):
                for other, a, b, u, v in boxes[:i]:
                    with self.subTest(size=size, one=one, other=other):
                        self.assertTrue(x + w <= a or a + u <= x or y + h <= b or b + v <= y, (x, y, w, h, a, b, u, v))

    def picture(self, scene, size='1512x945'):
        target = self.folder / 'scene.png'
        done = subprocess.run([str(self.folder / 'layout'), 'board', str(target)], check=True, capture_output=True, text=True,
                              input=json.dumps({'cards': [{'title': 'Beach', 'scene': scene, 'rows': []}]}),
                              timeout=60, env={**os.environ, 'BOUNDS': size})
        return target.read_bytes(), {line.split('|')[1] for line in done.stdout.splitlines() if line.startswith('bounds|')}

    def test_shore_wording_needs_a_shore_and_moonrise_says_its_phase(self):
        moon = {'up': -10, 'bearing': 20, 'rise': -120, 'below': True, 'lit': 0.45, 'text': 'moonrise in 5h'}
        for faces, caption in ((None, 'moonrise in 5h, 45% lit'), (90, 'moonrise in 5h, 45% lit, behind you')):
            words = self.picture({'moon': moon, 'shore_faces': faces, 'faces': 180})[1]
            self.assertIn(caption, words)
            self.assertEqual('E' in words, faces is not None, words)

    def test_day_animals_are_not_drawn_at_night_or_in_storms(self):
        def scene(up, kind, *names):
            return {'sun': {'up': up, 'bearing': 0, 'below': up < 0},
                    'air': {'text': '', 'detail': '', 'cloud': 1, 'kind': kind, 'heavy': False},
                    'life': [{'icon': name, 'chance': 20} for name in names]}
        for up, kind, name, shown in ((-30, '', 'pelican', False), (30, 'storm', 'gannet', False),
                                      (30, 'rain', 'monarch', False), (30, 'rain', 'pelican', True)):
            with self.subTest(up=up, kind=kind, name=name):
                self.assertEqual(self.picture(scene(up, kind, name))[0] != self.picture(scene(up, kind))[0], shown)

    def test_warnings_are_drawn_over_the_picture(self):
        beach = {'title': 'Beach', 'detail': 'here', 'scene': {}, 'rows': [{'text': 'Rip', 'color': 'bad'}]}
        found = {line[0]: int(line[1]) for line in self.drawn('board', {'cards': [beach]}) if len(line) == 2}
        self.assertLess(found['Rip'], found['here'])

    def test_a_sea_chart_with_no_reading_says_its_datum(self):
        chart = self.CHART | {'kind': 'sea', 'hours': []}
        beach = {'title': 'Beach', 'rows': [{'text': '', 'chart': chart}]}
        self.assertIn('Predicted ft MLLW', [line[0] for line in self.drawn('board', {'cards': [beach]})])

    def test_compact_wind_moves_below_a_long_storm_detail_only_when_needed(self):
        detail, wind = 'Thunderstorm, hail, feels 32°', '14 mph NW, gusts 35 · bugs likely'
        scene = {'air': {'text': '28°C', 'detail': detail, 'cloud': 1, 'kind': 'storm', 'heavy': True},
                 'wind': {'speed': 14, 'text': wind}}
        beach = {'title': 'Beach', 'scene': scene, 'rows': []}
        self.assertEqual(self.placed([beach], 1280, 700, rows=True), [f'28°C|{detail}', f'{wind}|'])
        self.assertEqual(self.placed([beach], 2560, 700, rows=True), [f'28°C · {wind}|{detail}'])

    def test_wildlife_stays_together_and_does_not_displace_the_picture(self):
        air = {'text': '10°C', 'detail': 'Clear', 'cloud': 0, 'kind': '', 'heavy': False}
        animals, _ = collect.animals([{'name': 'Gannet', 'icon': 'gannet', 'chance': [90] * 12}], dt.date(2027, 1, 16))
        beach = {'title': 'Beach', 'scene': {'air': air}, 'rows': animals}
        self.assertEqual(self.placed([beach], 1280, 700, rows=True),
                         ['10°C|Clear', 'Wildlife|' + animals[0]['detail'], 'Gannet|'])
        calendar = {'title': 'Calendar', 'rows': self.LINE + self.LINE[:2]}
        self.assertGreater(int(self.placed([beach, calendar], 1280, 800)[0].split('|')[2]), 424)

    def test_each_species_has_a_distinct_drawing(self):
        keys = ' '.join(SPECIES.values()).split()
        subprocess.run([str(self.folder / 'layout'), 'icons', *keys], check=True, timeout=60)

    def test_a_short_screen_leaves_out_spare_animals_and_a_tall_one_says_more_of_them(self):
        season = {'now': 1, 'low': 0, 'high': 2, 'text': '1%', 'least': '0%', 'most': '2%', 'trend': 0}
        animals = [{'text': f'a{i}', 'icon': key, 'season': season, 'note': 'n', **({'spare': True} if i > 2 else {})}
                   for i, key in enumerate(('ray', 'bird', 'gannet', 'fish', 'reddrum', 'seal'))]
        beach = [{'title': 'Beach', 'rows': animals, 'scene': {}}]
        heights = {height: self.placed(beach, 1512, height)[0].split('|')[2:] for height in (150, 210, 310)}
        # spare animals go before the notes of the others do
        self.assertEqual({height: found[1:] for height, found in heights.items()},
                         {150: ['3', 'a2'], 210: ['4', 'a3'], 310: ['6', 'a5']})
        self.assertEqual(int(heights[310][0]) - int(heights[210][0]), 2 * (21 + 16))  # two more, each with its note
        self.assertLess(int(heights[150][0]), int(heights[210][0]))  # and where even three do not fit, notes go

    def test_a_screen_too_narrow_for_three_columns_has_the_agents_under_what_waits(self):
        self.assertEqual([line.split('|')[:2] for line in self.placed([self.SHORT[0], self.steps(5), self.AGENTS], 1280, 600)],
                         [['A', '0'], ['W', '434'], ['G', '434']])


if __name__ == '__main__':
    unittest.main()
