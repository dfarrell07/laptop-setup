#!/usr/bin/env python3
"""Tests for roles/desktop/files/widgets/collect.py, what the macOS desktop widgets show. No network."""
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('collect', ROOT / 'roles/desktop/files/widgets/collect.py')
collect = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collect)

NOW = 1_800_000_000


def account(target, pools, state='ahead', age=5):
    return {'target': target, 'age': age, 'plan': [{'state': state}],
            'pools': [{'left': left, 'window': window, 'reset': NOW + reset} for left, window, reset in pools]}


READING = collect.load_reading(ROOT / 'roles/desktop/files/bar-tokens.py')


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
        self.assertEqual(rows['five-hour']['detail'], 'week 80% 5d  ·  3% left, 1h')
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
        self.assertEqual(month['rows'][0]['detail'], 'month 80% 20d  ·  3% left, 1h')
        self.assertEqual([collect.left(s) for s in (-5, 59, 3599, 7199, 129599, 129600 + 86399)],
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
        self.assertEqual(len(curls), 2)
        for argv in curls:
            self.assertEqual(argv[1:12], ['-q', '-fsSL', '--max-redirs', '3', '--proto-redir', '=https', '--max-time', '10',
                                          '--max-filesize', '2000000', '-A'])  # -q first: no ~/.curlrc
            self.assertEqual(argv[12], collect.AGENT)
        self.assertTrue(curls[0][-1].endswith('point=12.35,-7.65'), curls[0][-1])
        self.assertIn('latitude=12.35&longitude=-7.65&', curls[1][-1])

    def tides(self, now, curve, extremes):
        """The card for NOAA's answers: predictions as (hours after the UTC midnight before now, feet)."""
        midnight = dt.datetime(2026, 12, 29, tzinfo=dt.timezone.utc)

        def get(url):
            found = extremes if 'interval=hilo' in url else curve
            return found if isinstance(found, dict) else {'predictions': [
                {'t': f'{midnight + dt.timedelta(hours=h):%Y-%m-%d %H:%M}', 'v': str(v)} for h, v in found]}
        with tempfile.TemporaryDirectory() as name:
            return collect.tides_card(Path(name), '1234567', now, get)['rows']

    def test_tides_draw_today_and_tomorrow_on_one_scale(self):
        now = dt.datetime(2026, 12, 29, 12, 15, tzinfo=dt.timezone.utc)
        curve = [(h / 2, 2 + h % 24 / 10) for h in range(-48, 192)]
        rows = self.tides(now, curve, [(h, -0.04 if h % 12 else 4.25) for h in range(-24, 96, 6)])
        self.assertEqual(len(rows), 2)
        today, tomorrow = (r['chart'] for r in rows)
        self.assertTrue(today['start'] <= now.timestamp() < today['end'] == tomorrow['start'])
        self.assertEqual({(c['low'], c['high']) for c in (today, tomorrow)}, {(-0.04, 4.3)})
        self.assertEqual([(len(c['points']), len(c['marks'])) for c in (today, tomorrow)], [(49, 4), (49, 4)])
        self.assertEqual({m['text'] for m in today['marks']}, {'0.0 ft', '4.2 ft'})  # never "-0.0"
        self.assertEqual([r['detail'] for r in rows], ['now 2.0 ft, rising', ''])

    def test_tides_draw_only_what_noaa_gave(self):
        now = dt.datetime(2026, 12, 29, 12, 15, tzinfo=dt.timezone.utc)
        none = {'error': {'message': 'No Predictions data was found.'}}  # a station with only highs and lows
        extremes = [(h, h % 12) for h in range(-24, 96, 6)]
        rows = self.tides(now, none, extremes)
        self.assertEqual([(r['chart']['points'], len(r['chart']['marks']), r['detail']) for r in rows],
                         [([], 4, '')] * 2)
        self.assertEqual(self.tides(now, [(0, 1), (1, 'nan')], extremes)[0]['chart']['points'], [])
        self.assertEqual([r['text'] for r in self.tides(now, none, none)], ['no tide answer'])
        self.assertEqual(collect.level([[0, 4.0], [10, 2.0]], 5), 'now 3.0 ft, falling')

    def test_weather_has_a_curve_of_hours_and_a_range_for_each_day(self):
        now = NOW + 900
        midnight = NOW - 40000
        data = {'utc_offset_seconds': -midnight % 86400,
                'current': {'temperature_2m': -0.3, 'apparent_temperature': 34.5, 'weather_code': 0, 'is_day': 0,
                            'wind_speed_10m': 9},
                'hourly': {'time': [midnight + h * 3600 for h in range(72)], 'weather_code': [61] * 72,
                           'temperature_2m': [40 + h % 24 for h in range(72)], 'is_day': [1] * 72},
                'daily': {'time': [midnight + d * 86400 for d in (-1, 0, 1)], 'weather_code': [3, 80, 12345],
                          'temperature_2m_max': [50, 60, 70], 'temperature_2m_min': [30, 35, 40],
                          'precipitation_probability_max': [0, 20, None]}}

        def card(data):
            with tempfile.TemporaryDirectory() as name:
                return collect.weather_card(Path(name), {'lat': 1.0, 'lon': 2.0}, now, lambda url: data)['rows']
        big, hours, *days = card(data)
        self.assertEqual((big['text'], big['icon']), ('0° Clear', 'moon.stars.fill'))
        chart = hours['chart']
        self.assertTrue(all(chart['start'] <= at <= chart['end'] for at, _ in chart['points']))
        self.assertEqual((len(chart['points']), len(chart['marks'])), (24, 8))
        self.assertEqual({m['icon'] for m in chart['marks']}, {'cloud.rain.fill'})
        # yesterday, in an answer kept through an outage, is gone; a code nobody knows still has an icon
        self.assertEqual([(d['detail'], d['icon'], d['range']['low'], d['range']['high']) for d in days],
                         [('20%', 'cloud.sun.rain.fill', 35, 60), ('', 'cloud.fill', 40, 70)])
        self.assertEqual({(d['range']['min'], d['range']['max']) for d in days}, {(30, 70)})
        # hours that cannot be read leave out the curve alone; a number that is none never reaches the file
        for bad in (None, {}, {**data['hourly'], 'temperature_2m': [float('nan')] * 72}):
            self.assertEqual([('chart' in r) for r in card({**data, 'hourly': bad})], [False] * 3)
        data['current']['temperature_2m'] = float('inf')
        self.assertEqual([r['text'] for r in card(data)], ['no weather answer'])
        self.assertEqual(set(collect.ICONS), set(collect.WEATHER))

    def test_alerts_drop_what_is_over_and_a_failed_card_is_alone(self):
        features = [{'properties': {'event': 'Over', 'ends': '2000-01-01T00:00:00Z'}},
                    {'properties': {'event': 'Surge', 'severity': 'Severe'}}, {'properties': None},
                    {'properties': {'event': 'Odd', 'ends': 'soon'}}, {'properties': {'event': 'Odder', 'ends': 5}}]
        with tempfile.TemporaryDirectory() as name:
            collect.cached.__defaults__ = (lambda url: {'features': features}, None)
            try:
                card = collect.alerts_card(Path(name), {'lat': 0.0, 'lon': 0.0})
            finally:
                collect.cached.__defaults__ = (collect.fetch, None)
        self.assertEqual([(r['text'], r['color']) for r in card['rows']], [('Surge', 'bad'), ('Alert', 'warn'), ('Odd', 'warn'), ('Odder', 'warn')])
        self.assertEqual(collect.guarded('Tides', lambda: [][0])['rows'][0]['color'], 'warn')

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
        self.assertEqual(self.todo([('a', 'you', 'x')], now=NOW + 7 * 3600)['rows'][-1]['text'], 'last update 7 h ago')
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

    def test_waiting_on_you_shows_five_of_a_group_and_counts_the_rest(self):
        steps = [('wait', 'root', 'NOT READY: x'), *((f's{i}', 'root', 'x') for i in range(7))]
        card = self.todo(steps)
        self.assertEqual([r['name'] for r in card['rows']], ['s0', 's1', 's2', 's3', 's4', '+3 more'])
        self.assertEqual((card['rows'][-1]['hidden'], card['title']), (3, 'Waiting on you  8'))
        self.assertEqual(len(self.todo(steps[1:6])['rows']), 5)

    def test_waiting_on_you_shows_a_step_listed_and_queued_once(self):
        listed = ('lamp', 'your click', 'Short reason. The long one follows')
        queued = ('lamp [Some Session]', 'in person', 'Replace the bulb in the hall lamp')
        for steps in ([listed, queued], [queued, listed]):
            card = self.todo(steps + [('other', 'you', 'x')])
            self.assertEqual(card['title'], 'Waiting on you  2')
            self.assertEqual([(r['name'], r['text']) for r in card['rows']],
                             [('lamp', 'Replace the bulb in the hall lamp'), ('other', 'x')])

    def test_notes_are_shortened_to_their_first_clause(self):
        self.assertEqual([collect.brief(t) for t in (
            'Water it (once, outside) today. Then more', 'Paint the fence; then wait', 'Read v1.2 (cut off',
            'Buy a long ladder for the gutters at the back, then put it away in the shed',
            'Short, with a comma')],
            ['Water it today', 'Paint the fence', 'Read v1.2',
             'Buy a long ladder for the gutters at the back', 'Short, with a comma'])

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
        self.assertEqual((board['cards'][0]['rows'][0]['detail'], marks), ('d?', [{'text': 'a b', 'detail': 'c?'}]))

    def test_without_a_location_there_are_no_weather_cards_and_no_request(self):
        with tempfile.TemporaryDirectory() as name:
            result = collect.collect({'location': {}, 'clocks': [{'label': 'UTC'}]}, Path(name), Path(name))
        self.assertFalse({'Alerts', 'Tides', 'Weather'} & {c['title'] for c in result['cards']})
        json.dumps(result)


if __name__ == '__main__':
    unittest.main()
