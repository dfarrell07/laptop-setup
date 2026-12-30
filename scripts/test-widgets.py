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
        self.assertEqual(rows['on-pace']['text'], 'on-pace  64% 6d')
        self.assertNotIn('color', rows['on-pace'])
        self.assertEqual((rows['lapsing']['color'], rows['behind']['color'], rows['spent']['color']),
                         ('bad', 'warn', 'dim'))
        self.assertEqual(rows['five-hour']['text'], 'five-hour  3% 1h · week 80% 5d')
        self.assertEqual([rows[n]['text'] for n in ('old', 'none', 'reset', 'gone')],
                         ['old  50% (old) 24h', 'none  ?', 'reset  80% 24h',
                          'gone  logged out'])
        self.assertEqual((rows['lapsing']['used'], rows['lapsing']['target']), (0.02, 0.762))
        self.assertEqual(collect.tokens_card(None)['rows'][0]['color'], 'warn')

    def test_a_passed_week_beside_a_live_short_window_keeps_the_card(self):
        card = collect.tokens_card({'accounts': [account('a', [(3, 18000, 3600), (80, 604800, -60)])]},
                                   now=NOW, reading=READING)
        self.assertEqual([r['text'] for r in card['rows']], ['a  3% 1h'])
        month = collect.tokens_card({'accounts': [account('m', [(3, 18000, 3600), (80, 30 * 86400, 20 * 86400)])]},
                                    now=NOW, reading=READING)
        self.assertEqual(month['rows'][0]['text'], 'm  3% 1h · month 80% 20d')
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

    def test_tides_lists_the_next_four(self):
        now = dt.datetime(2026, 12, 29, 12, 0, tzinfo=dt.timezone.utc)
        predictions = [{'t': f'2026-12-{day} {hour:02d}:00', 'v': '-0.04' if hour == 19 else '4.25', 'type': kind}
                       for day in (29, 30) for hour, kind in ((6, 'H'), (13, 'L'), (19, 'H'))]
        with tempfile.TemporaryDirectory() as name:
            rows = collect.tides_card(Path(name), '1234567', now, lambda url: {'predictions': predictions})['rows']
        first = dt.datetime(2026, 12, 29, 13, 0, tzinfo=dt.timezone.utc).astimezone()
        self.assertEqual(rows[0]['text'], f'Low   {first:%a %H:%M}  4.2 ft')
        self.assertEqual(len(rows), 4)
        self.assertTrue(rows[1]['text'].endswith('  0.0 ft'), rows[1]['text'])
        self.assertNotIn('last update', rows[-1]['text'])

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

    def test_waiting_on_you_is_what_the_bar_counts(self):
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name)
            self.assertEqual(collect.todo_card(cache)['rows'][0]['color'], 'warn')  # no count yet
            (cache / 'owner-count').write_text(f'9 {NOW} 1\n')
            (cache / 'owner-steps').write_text(''.join(f'step{i}\troot\tmake x\tdo {i}\n' for i in range(9))
                                               + 'short\tline\n')
            card = collect.todo_card(cache, NOW + 60)
            self.assertEqual((card['title'], card['wide'], len(card['rows'])), ('Waiting on you (9)', True, 10))
            self.assertEqual([card['rows'][i]['text'] for i in (0, -1)], ['root: do 0', '1 could not be checked'])
            self.assertEqual(collect.todo_card(cache, NOW + 7 * 3600)['rows'][-1]['text'], 'last update 7 h ago')
            (cache / 'owner-count').write_text(f'0 {NOW} 0\n')
            (cache / 'owner-steps').write_text('')
            self.assertEqual([r['text'] for r in collect.todo_card(cache, NOW)['rows']], ['nothing'])
            (cache / 'owner-count').write_text(f'3 {NOW} 0\n')  # a count with no steps is not 'nothing'
            self.assertEqual([r['text'] for r in collect.todo_card(cache, NOW)['rows']], ['3 left: make owner-todo'])

    def test_agents_card_lists_every_recent_session(self):
        with tempfile.TemporaryDirectory() as name:
            now = time.time()
            for file, age, body in (('named-Mac_Setup-aa.md', 60, '# h\n- Standing: bar work\n'),
                                    ('named-Idle-bb.md', 120, '# h\n'), ('named-Old-cc.md', 13 * 3600, 'Standing: x\n'),
                                    ('named-Done-dd.md', 90, 'Standing: x\n'), ('named-Done-dd.done', 30, '{}'),
                                    *((f'named-N{i}-ee.md', 200 + i, '') for i in range(20))):
                path = Path(name, file)
                path.write_text(body)
                os.utime(path, (now - age, now - age))
            rows = collect.agents_card(Path(name), now)['rows']
        self.assertEqual([r['text'] for r in rows[:2]], ['Mac Setup (1m ago): bar work', 'Idle (2m ago): nothing standing'])
        self.assertEqual(len(rows), 22)

    def test_no_string_swift_cannot_read_reaches_the_file(self):
        board = collect.readable({'clocks': [{'label': 5}, {'label': 'a\ud800b', 'timezone': 'UTC'}, 'junk'],
                                  'cards': [{'title': 't\ud800', 'rows': [{'text': 'two\n lines  ' + 'x' * 300}]}]})
        self.assertEqual(board['clocks'], [{'label': '5', 'timezone': ''}, {'label': 'a?b', 'timezone': 'UTC'}])
        self.assertEqual(board['cards'][0]['title'], 't?')
        self.assertEqual(board['cards'][0]['rows'][0]['text'], ('two lines  ' + 'x' * 300)[:200])
        json.dumps(board, ensure_ascii=False).encode()

    def test_without_a_location_there_are_no_weather_cards_and_no_request(self):
        with tempfile.TemporaryDirectory() as name:
            result = collect.collect({'location': {}, 'clocks': [{'label': 'UTC'}]}, Path(name), Path(name))
        self.assertFalse({'Alerts', 'Tides', 'Weather'} & {c['title'] for c in result['cards']})
        json.dumps(result)


if __name__ == '__main__':
    unittest.main()
