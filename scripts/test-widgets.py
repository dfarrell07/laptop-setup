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
            account('none', []),
        ]}, now=NOW)
        rows = {r['text'].split()[0]: r for r in card['rows']}
        self.assertEqual(rows['on-pace']['text'], 'on-pace  64% left, resets 6d')
        self.assertNotIn('color', rows['on-pace'])
        self.assertEqual((rows['lapsing']['color'], rows['behind']['color'], rows['spent']['color']),
                         ('bad', 'warn', 'dim'))
        self.assertEqual(rows['five-hour']['text'], 'five-hour  3% left, resets 1h')
        self.assertEqual((rows['old']['text'], rows['none']['text']), ('old  ?', 'none  ?'))
        self.assertEqual((rows['lapsing']['used'], rows['lapsing']['target']), (0.02, 0.762))
        self.assertEqual(collect.tokens_card(None)['rows'][0]['color'], 'warn')

    def test_network_answers_are_cached_and_a_failure_keeps_the_last_one(self):
        with tempfile.TemporaryDirectory() as name:
            cache, calls = Path(name), []

            def get(url):
                calls.append(url)
                return {'n': len(calls)}

            self.assertEqual(collect.cached(cache, 'x', 'u', 60, get)[0], {'n': 1})
            self.assertEqual(collect.cached(cache, 'x', 'u', 60, get)[0], {'n': 1})
            self.assertEqual(collect.cached(cache, 'x', 'u', 0, get)[0], {'n': 2})

            def fail(url):
                raise OSError('offline')

            self.assertEqual(collect.cached(cache, 'x', 'u', 0, fail)[0], {'n': 2})
            # another place: the old place's answer is never shown for it
            self.assertEqual(collect.cached(cache, 'x', 'other', 60, fail), (None, 0))

    def test_tides_lists_the_next_four(self):
        now = dt.datetime(2026, 12, 29, 12, 0)
        with tempfile.TemporaryDirectory() as name:
            predictions = [{'t': f'2026-12-{day} {hour:02d}:00', 'v': '4.25', 'type': kind}
                           for day in (29, 30) for hour, kind in ((6, 'H'), (13, 'L'), (19, 'H'))]
            cache = Path(name)
            original = collect.fetch
            data = {'predictions': predictions}
            collect.cached.__defaults__ = (lambda url: data,)
            try:
                rows = collect.tides_card(cache, '1234567', now)['rows']
            finally:
                collect.cached.__defaults__ = (original,)
        self.assertEqual([r['text'] for r in rows][:2], ['Low   Tue 13:00  4.2 ft', 'High  Tue 19:00  4.2 ft'])
        self.assertEqual(len(rows), 4)

    def test_todo_and_agents_cards(self):
        card = collect.todo_card({'items': [{'needs': ['YubiKey touch'], 'what': f'step {i}'} for i in range(8)]})
        self.assertEqual((card['title'], len(card['rows']), card['rows'][-1]['text']),
                         ('Waiting on you (8)', 7, 'and 2 more'))
        with tempfile.TemporaryDirectory() as name:
            now = time.time()
            for file, age, body in (('named-Mac_Setup-aa.md', 60, '# h\nStanding: bar work\n'),
                                    ('named-Idle-bb.md', 120, '# h\n'), ('named-Old-cc.md', 13 * 3600, 'Standing: x\n')):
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
