#!/usr/bin/env python3
"""Tests for roles/desktop/files/widgets/collect.py, what the macOS desktop widgets show. No network."""
import datetime as dt
import http.client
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
        self.assertEqual(rows['on-pace']['text'], 'on-pace  64% left, resets 6d')
        self.assertNotIn('color', rows['on-pace'])
        self.assertEqual((rows['lapsing']['color'], rows['behind']['color'], rows['spent']['color']),
                         ('bad', 'warn', 'dim'))
        self.assertEqual(rows['five-hour']['text'], 'five-hour  3% left, resets 1h, week or more 80%, resets 5d')
        self.assertEqual([rows[n]['text'] for n in ('old', 'none', 'reset', 'gone')],
                         ['old  50% left, resets 24h (old reading)', 'none  ?', 'reset  80% left, resets 24h',
                          'gone  logged out'])
        self.assertEqual((rows['lapsing']['used'], rows['lapsing']['target']), (0.02, 0.762))
        self.assertEqual(collect.tokens_card(None)['rows'][0]['color'], 'warn')

    def test_network_totals_come_from_the_bars_samples(self):
        mib, at = 2**20, NOW * 1000
        with tempfile.TemporaryDirectory() as name:
            samples = Path(name, '.cache/sketchybar/netsum')
            samples.parent.mkdir(parents=True)

            def moved(*lines, now=NOW):
                samples.write_text(''.join(f'{at - ago} {dev} {rx} {tx}\n' for ago, dev, rx, tx in lines))
                card = collect.net_card(samples, now)
                return card and [r['text'].partition(':  ')[2] for r in card['rows']]

            last = (0, 'en0', 2000 * mib, 2048)
            # 1 min: the other interface is passed over; 5 min: too old for its window; 15 min: none
            self.assertEqual(moved((331000, 'en0', 0, 0), (70000, 'en0', 800 * mib, 0), (65000, 'en1', 5, 5), last),
                             ['down 1.1G, up 0.0M', 'not yet known', 'not yet known'])
            # a counter that went back: nothing before counts, though the latest is above the old sample
            self.assertEqual(moved((300000, 'en0', 1000 * mib, 0), (200000, 'en0', 1, 0), last), ['not yet known'] * 3)
            self.assertEqual(moved((300000, 'en0', 0, 4096), (200000, 'en0', 1, 0), last), ['not yet known'] * 3)  # tx only
            self.assertEqual(moved((65000, 'en0', 0, 0), last, (-1000, 'en0', 9999 * mib, 4096))[0], 'down 1.9G, up 0.0M')
            self.assertEqual(collect.amount(1023 * mib), '1023M')
            self.assertEqual(collect.amount(mib - 1), '0.9M')
            self.assertIsNotNone(moved(last, now=NOW + 119))
            self.assertIsNone(moved(last, now=NOW + 121))
            samples.write_text(f'junk\n\n{at} en0 1 1\n')
            self.assertIsNotNone(collect.net_card(samples, NOW))
            samples.write_text(f'{int(time.time() * 1000)} en0 1 1\n')
            self.assertIn('Network', [c['title'] for c in collect.collect({}, Path(name), Path(name))['cards']])
            self.assertIsNone(collect.net_card(Path(name, 'none'), NOW))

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
                raise http.client.IncompleteRead(b'')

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

    def test_tides_lists_the_next_four(self):
        now = dt.datetime(2026, 12, 29, 12, 0, tzinfo=dt.timezone.utc)
        predictions = [{'t': f'2026-12-{day} {hour:02d}:00', 'v': '4.25', 'type': kind}
                       for day in (29, 30) for hour, kind in ((6, 'H'), (13, 'L'), (19, 'H'))]
        with tempfile.TemporaryDirectory() as name:
            rows = collect.tides_card(Path(name), '1234567', now, lambda url: {'predictions': predictions})['rows']
        first = dt.datetime(2026, 12, 29, 13, 0, tzinfo=dt.timezone.utc).astimezone()
        self.assertEqual(rows[0]['text'], f'Low   {first:%a %H:%M}  4.2 ft')
        self.assertEqual(len(rows), 4)
        self.assertNotIn('last update', rows[-1]['text'])

    def test_alerts_drop_what_is_over_and_a_failed_card_is_alone(self):
        features = [{'properties': {'event': 'Over', 'ends': '2000-01-01T00:00:00Z'}},
                    {'properties': {'event': 'Surge', 'severity': 'Severe'}}, {'properties': None}]
        with tempfile.TemporaryDirectory() as name:
            collect.cached.__defaults__ = (lambda url: {'features': features}, None)
            try:
                card = collect.alerts_card(Path(name), {'lat': 0.0, 'lon': 0.0})
            finally:
                collect.cached.__defaults__ = (collect.fetch, None)
        self.assertEqual([(r['text'], r['color']) for r in card['rows']], [('Surge', 'bad'), ('Alert', 'warn')])
        self.assertEqual(collect.guarded('Tides', lambda: [][0])['rows'][0]['color'], 'warn')

    def test_todo_and_agents_cards(self):
        card = collect.todo_card({'items': [{'needs': ['YubiKey touch'], 'what': f'step {i}'} for i in range(8)]})
        self.assertEqual((card['title'], len(card['rows']), card['rows'][-1]['text']),
                         ('Waiting on you (8)', 7, 'and 2 more'))
        with tempfile.TemporaryDirectory() as name:
            now = time.time()
            for file, age, body in (('named-Mac_Setup-aa.md', 60, '# h\n- Standing: bar work\n'),
                                    ('named-Idle-bb.md', 120, '# h\n'), ('named-Old-cc.md', 13 * 3600, 'Standing: x\n'),
                                    ('named-Done-dd.md', 90, 'Standing: x\n'), ('named-Done-dd.done', 30, '{}')):
                path = Path(name, file)
                path.write_text(body)
                os.utime(path, (now - age, now - age))
            rows = collect.agents_card(Path(name), now)['rows']
        self.assertEqual([r['text'] for r in rows], ['Mac Setup (1m ago): bar work', 'Idle (2m ago): nothing standing'])

    def test_without_a_location_there_are_no_weather_cards_and_no_request(self):
        with tempfile.TemporaryDirectory() as name:
            result = collect.collect({'location': {}, 'clocks': [{'label': 'UTC'}]}, Path(name), Path(name))
        self.assertFalse({'Alerts', 'Tides', 'Weather'} & {c['title'] for c in result['cards']})
        json.dumps(result)


if __name__ == '__main__':
    unittest.main()
