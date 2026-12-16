#!/usr/bin/env python3
"""agent-review: validation, text safety, the fold, ranking, caps and the CLI against a fake agent-notes."""
import datetime
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('agent_review', ROOT / 'roles/claude/files/agent-review.py')
review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(review)

TODAY = datetime.date(2026, 12, 15)
NOW = datetime.datetime(2026, 12, 15, 12, 0, tzinfo=datetime.timezone.utc)
CONTEXT = 'PR 42 adds the retry wrapper; CI is green on the head sha and the reviewer asked for one more run. ' * 1


def item(ident='send-lgtm-42', **extra):
    base = {'id': ident, 'title': f'Send lgtm on PR {ident}', 'kind': 'send-lgtm', 'needs': ['decide'],
            'ready_evidence': 'gh pr view 42: green on abc1234', 'context': CONTEXT,
            'options': [{'what': 'send /lgtm', 'cost': '1 min', 'risk': 'low', 'reversible': 'yes'},
                        {'what': 'do nothing', 'cost': 'PR waits', 'risk': 'none'}],
            'recommendation': 'send /lgtm now', 'cost_to_decide': 1, 'recheck_by': '2026-12-20'}
    base.update(extra)
    return base


def event(ident, kind, payload, counter, ts, author='a'):
    return {'event_id': f'{author}-{counter}', 'author': author, 'counter': counter, 'ts': ts, 'area': 'review', 'id': ident,
            'event': kind, 'ref': None, 'payload': payload, 'sig': 'ok'}


class Validate(unittest.TestCase):
    def check(self, **extra):
        return review.validate(item(**extra), TODAY)

    def test_a_complete_item_passes_and_defaults_are_filled(self):
        out = self.check()
        self.assertEqual((out['acts'], out['visibility'], out['blocks']), ('owner-does', 'public', []))

    def test_missing_fields_are_named(self):
        bad = item()
        del bad['options'], bad['recheck_by']
        with self.assertRaisesRegex(review.ReviewError, 'missing: options, recheck_by'):
            review.validate(bad, TODAY)

    def test_each_rule_refuses_with_a_reason(self):
        for extra, message in (({'id': 'Bad Id'}, 'id:'), ({'kind': 'chat'}, 'kind:'), ({'needs': ['sleep']}, 'needs:'),
                               ({'context': 'short'}, 'context: at least'), ({'cost_to_decide': '5'}, 'cost_to_decide'),
                               ({'cost_to_decide': True}, 'cost_to_decide'), ({'recheck_by': '2026-12-01'}, 'already past'),
                               ({'recheck_by': '20261220'}, 'YYYY-MM-DD'), ({'recheck_by': '2026-13-45'}, 'not a real date'),
                               ({'options': [{'what': 'x'}]}, r'options\[0\]'), ({'acts': 'robot'}, 'acts:'),
                               ({'visibility': 'secret'}, 'visibility:'), ({'blocks': 'x'}, 'blocks:')):
            with self.subTest(extra=extra), self.assertRaisesRegex(review.ReviewError, message):
                self.check(**extra)

    def test_a_decision_must_list_do_nothing(self):
        with self.assertRaisesRegex(review.ReviewError, 'do nothing'):
            self.check(kind='decision', options=[{'what': 'ship it', 'cost': 'x', 'risk': 'y'}])
        self.check(kind='decision')

    def test_text_safety(self):
        for bad in ('esc \x1b[2J', 'bidi ‮', 'zero​width', 'blankㅤ', 'nbsp x', 'tab\tx', 'line\nbreak'):
            with self.subTest(bad=bad), self.assertRaises(review.ReviewError):
                self.check(title=bad)
        with self.assertRaisesRegex(review.ReviewError, 'NFC'):
            self.check(title='é')
        with self.assertRaisesRegex(review.ReviewError, 'longer than'):
            self.check(title='x' * 101)
        self.check(context=CONTEXT + '\nsecond line is fine in context')

    def test_secrets_are_refused(self):
        for bad in ('ghp_' + 'a' * 30, 'AKIA' + 'A' * 16, '-----BEGIN OPENSSH PRIVATE KEY-----', 'password: hunter2hunter2'):
            with self.subTest(bad=bad), self.assertRaisesRegex(review.ReviewError, 'secret'):
                self.check(ready_evidence=bad)


class Fold(unittest.TestCase):
    def setUp(self):
        self.store = review.MemoryStore()

    def test_events_fold_into_open_items_and_updates_replace_the_fields(self):
        self.store.append('a', 'item', item('a'))
        self.store.append('a', 'update', item('a', title='New title'))
        state = review.fold(self.store.read())['a']
        self.assertEqual(state['fields']['title'], 'New title')
        self.assertIsNone(state['closed'])

    def test_resolve_closes_and_later_events_do_not_reopen(self):
        self.store.append('a', 'item', item('a'))
        self.store.append('a', 'resolve', {'outcome': 'done', 'note': 'merged'})
        self.store.append('a', 'update', item('a', title='Late'))
        state = review.fold(self.store.read())['a']
        self.assertEqual(state['closed']['outcome'], 'done')
        self.assertNotEqual(state['fields']['title'], 'Late')

    def test_junk_events_are_skipped(self):
        events = [event('a', 'item', item('a'), 1, 1797328800),
                  event('zzz', 'verify', {'status': 'ok'}, 2, 1797328860),  # no item
                  event('a', 'bogus', {}, 3, 1797328920),
                  event('a', 'verify', 'not a dict', 4, 1797328980),
                  event('a', 'verify', {'status': 'weird'}, 5, 1797329040),
                  event('a', 'answer', {'choice': 1}, 6, 1797329100)]
        state = review.fold(events)
        self.assertEqual(list(state), ['a'])
        self.assertIsNone(state['a']['verify'])
        self.assertIsNone(state['a']['closed'])

    def test_trust_levels(self):
        events = [event('a', 'item', item('a'), 1, 1797321600)]
        state = review.fold(events)['a']
        self.assertEqual(review.trust(state, NOW), 'unverified')
        events.append(event('a', 'verify', {'status': 'ok'}, 2, 1797325200))
        self.assertEqual(review.trust(review.fold(events)['a'], NOW), 'ok')
        events.append(event('a', 'verify', {'status': 'stale', 'note': 'head moved'}, 3, 1797328800))
        self.assertEqual(review.trust(review.fold(events)['a'], NOW), 'stale')
        old = [event('a', 'item', item('a'), 1, 1796112000), event('a', 'verify', {'status': 'ok'}, 2, 1796202000)]
        self.assertEqual(review.trust(review.fold(old)['a'], NOW), 'unverified')

    def test_ranking_blocks_then_cost_then_age_and_dependents_last(self):
        def at(ident, hour, **extra):
            return event(ident, 'item', item(ident, **extra), hour, f'2026-12-15T{hour:02d}:00:00+00:00')
        events = [at('cheap', 1, cost_to_decide=1), at('blocker', 2, blocks=['x', 'y'], cost_to_decide=30),
                  at('old-cheap', 0, cost_to_decide=1), at('waiting', 3, depends_on=['blocker'], blocks=['z', 'w', 'v'])]
        order = [(s['id'], w) for s, w in review.rank(review.fold(events), NOW)]
        self.assertEqual(order, [('blocker', False), ('old-cheap', False), ('cheap', False), ('waiting', True)])


class Commands(unittest.TestCase):
    def setUp(self):
        self.store = review.MemoryStore()

    def add(self, payload):
        return review.cmd_add(self.store, json.dumps(payload))

    def test_add_then_the_same_id_is_an_update(self):
        self.assertEqual(self.add(item('a'))[0], 'added a')
        self.assertEqual(self.add(item('a', title='Retitled'))[0], 'updated a')
        self.assertEqual([e['event'] for e in self.store.read()], ['item', 'update'])

    def test_add_refuses_a_second_item_with_the_same_title(self):
        self.add(item('a'))
        with self.assertRaisesRegex(review.ReviewError, 'same title as open item a'):
            self.add(item('b', title='SEND lgtm on pr a!'))

    def test_add_refuses_bad_json_and_junk_without_writing(self):
        with self.assertRaisesRegex(review.ReviewError, 'not JSON'):
            review.cmd_add(self.store, '{nope')
        with self.assertRaises(review.ReviewError):
            self.add({'id': 'x'})
        self.assertEqual(self.store.read(), [])

    def test_a_closed_id_is_not_reused_and_a_declined_one_needs_a_changed_pin(self):
        self.add(item('a', pinned_to='head abc'))
        review.cmd_resolve(self.store, 'a', 'declined', 'not wanted')
        with self.assertRaisesRegex(review.ReviewError, 'is closed'):
            self.add(item('a'))
        with self.assertRaisesRegex(review.ReviewError, 'declined before'):
            self.add(item('b', title='Send lgtm on PR a', pinned_to='head abc'))
        self.assertEqual(self.add(item('c', title='Send lgtm on PR a', pinned_to='head def'))[0], 'added c')

    def test_resolve_refuses_decisions_and_unknown_or_closed_items(self):
        self.add(item('d', kind='decision'))
        with self.assertRaisesRegex(review.ReviewError, 'signed owner answer'):
            review.cmd_resolve(self.store, 'd', 'done', 'x')
        with self.assertRaisesRegex(review.ReviewError, 'no item'):
            review.cmd_resolve(self.store, 'zzz', 'done', 'x')
        self.add(item('s'))
        review.cmd_resolve(self.store, 's', 'done', 'merged')
        with self.assertRaisesRegex(review.ReviewError, 'already closed'):
            review.cmd_resolve(self.store, 's', 'done', 'again')

    def test_caps_warn_above_25_and_land_at_50(self):
        for n in range(26):
            message, warnings = self.add(item(f'i{n}', title=f'Item number {n}'))
        self.assertTrue(warnings and 'over 25' in warnings[0])
        for n in range(26, 50):
            message, warnings = self.add(item(f'i{n}', title=f'Item number {n}'))
        self.assertIn('over the cap of 50', warnings[0])
        self.assertEqual(len(review.open_items(review.fold(self.store.read()))), 50)

    def test_digest_counts_by_kind_names_the_top_three_and_flags_unverified(self):
        for n in range(4):
            self.add(item(f'i{n}', title=f'Item number {n}', blocks=['b'] * n))
        text = review.digest(review.fold(self.store.read()))
        self.assertTrue(text.startswith('4 open: 4 send-lgtm'))
        self.assertIn('Top: i3 (', text)
        self.assertIn('4 not verified ok', text)
        self.assertEqual(review.digest({}), 'Nothing waits for review.')

    def test_an_event_that_add_would_refuse_is_left_out_on_read(self):
        bad_payloads = [item('evil', title='ok\x1b[2Jevil\u202e'), item('evil', cost_to_decide='\x1b[2J'),
                        item('evil', cost_to_decide=None), item('evil', blocks=5), item('evil', depends_on=3),
                        item('evil', needs=7), item('evil', options='x'), item('evil', options=['x']),
                        item('evil', recheck_by=5), item('evil', title=7), item('other')]
        good = event('good', 'item', item('good'), 1, 1797328800)
        for number, payload in enumerate(bad_payloads, 2):
            events = [good, event('evil', 'item', payload, number, 1797328800 + number)]
            items = review.fold(events)
            self.assertEqual(list(items), ['good'], payload)
            review.digest(items, NOW)
            self.assertEqual(len(review.rank(items, NOW)), 1)

    def test_a_bad_update_leaves_the_item_as_it_was(self):
        events = [event('a', 'item', item('a'), 1, 1797328800), event('a', 'update', item('a', blocks=5), 2, 1797328801),
                  event('a', 'update', item('a', kind='step'), 3, 1797328802)]
        state = review.fold(events)['a']
        self.assertEqual((state['fields']['kind'], state['fields']['blocks']), ('send-lgtm', []))

    def test_events_in_the_same_second_are_ordered_by_counter_as_numbers(self):
        events = [event('a', 'update', item('a', title='Second'), 10, 1797328800), event('a', 'item', item('a', title='First'), 9, 1797328800)]
        self.assertEqual(review.fold(events)['a']['fields']['title'], 'Second')

    def test_the_oldest_item_ranks_first_among_equals(self):
        events = [event('new', 'item', item('new'), 1, 1797328900), event('old', 'item', item('old', title='Another one'), 2, 1797328800)]
        self.assertEqual([s['id'] for s, _ in review.rank(review.fold(events), NOW)], ['old', 'new'])

    def test_a_decision_is_not_closed_by_a_resolve_or_a_drop_event(self):
        decision = item('d', kind='decision', options=[{'what': 'pick A', 'cost': '1', 'risk': 'low'},
                                                       {'what': 'do nothing: it waits', 'cost': '0', 'risk': 'low'}])
        for kind in ('resolve', 'drop'):
            events = [event('d', 'item', decision, 1, 1797328800), event('d', kind, {'outcome': 'done', 'note': 'x'}, 2, 1797328801)]
            self.assertIsNone(review.fold(events)['d']['closed'])

    def test_a_resolve_with_an_unknown_outcome_does_not_close(self):
        events = [event('a', 'item', item('a'), 1, 1797328800), event('a', 'resolve', {'outcome': '\x1b]0;x\x07'}, 2, 1797328801)]
        self.assertIsNone(review.fold(events)['a']['closed'])

    def test_rendering_filters_what_the_store_holds_in_verify_and_resolve_notes(self):
        events = [event('a', 'item', item('a'), 1, 1797328800),
                  event('a', 'verify', {'status': 'ok', 'note': 'fine\x1b[2J', 'evidence': 'e\u202e'}, 2, 1797328801),
                  event('b', 'item', item('b', title='Other'), 3, 1797328802),
                  event('b', 'resolve', {'outcome': 'done', 'note': 'gone\x1b[2J'}, 4, 1797328803)]
        items = review.fold(events)
        text = review.digest(items, NOW) + review.show(items['a'], NOW) + review.show(items['b'], NOW)
        for char in ('\x1b', '\u202e'):
            self.assertNotIn(char, text)

    def test_show_json_survives_non_finite_numbers_in_any_stored_event(self):
        nan, inf = float('nan'), float('inf')
        events = [event('a', 'item', dict(item('a'), extra=nan), 1, 1797328800),
                  event('a', 'answer', {'v': nan, 'w': inf}, 2, 1797328801),
                  event('a', 'verify', {'status': 'ok', 'note': inf}, 3, inf),
                  event('a', 'intent', {'v': [nan]}, nan, 1797328803, author=inf)]
        state = review.fold(events)['a']
        json.dumps(state, allow_nan=False)
        self.assertEqual(set(state['history'][0]), {'event', 'ts', 'counter', 'author'})
        review.show(state, NOW)

    def test_a_bad_event_time_shows_as_unknown_not_as_1970(self):
        for bad in (True, 1.5, float('nan'), -1, None, 'x'):
            state = review.fold([event('a', 'item', item('a'), 1, bad)])['a']
            self.assertIsNone(state['created'])
            self.assertEqual(review.age(state, NOW), '?')
            self.assertNotIn('1970', review.show(state, NOW))

    def test_show_keeps_the_newlines_of_the_context_only(self):
        text = review.show(review.fold([event('a', 'item', item('a', context=CONTEXT + '\nsecond line'), 1, 1797328800)])['a'], NOW)
        self.assertIn('\nsecond line', text)

    def test_a_newline_in_a_title_cannot_draw_a_second_row(self):
        text = review.line({'id': 'a', 'fields': {'title': 'real\nfake-id | decision | root', 'kind': 'step', 'needs': ['read']},
                            'created': 1797328800, 'verify': None, 'closed': None}, False, NOW)
        self.assertEqual(text.count('\n'), 1)

    def test_titles_without_ascii_letters_are_not_all_the_same_title(self):
        store = review.MemoryStore()
        review.cmd_add(store, json.dumps(item('a', title='日本語の題')))
        self.assertEqual(review.cmd_add(store, json.dumps(item('b', title='中文标题')))[0], 'added b')
        with self.assertRaisesRegex(review.ReviewError, 'same title as open item a'):
            review.cmd_add(store, json.dumps(item('c', title='日本語の題!')))

    def test_an_update_cannot_take_another_items_title_or_change_the_kind(self):
        store = review.MemoryStore()
        review.cmd_add(store, json.dumps(item('a', title='First')))
        review.cmd_add(store, json.dumps(item('b', title='Second')))
        with self.assertRaisesRegex(review.ReviewError, 'same title as open item a'):
            review.cmd_add(store, json.dumps(item('b', title='first')))
        with self.assertRaisesRegex(review.ReviewError, 'its kind cannot change'):
            review.cmd_add(store, json.dumps(item('b', title='Second', kind='step')))

    def test_a_decision_cannot_be_turned_into_a_step_to_resolve_it(self):
        store = review.MemoryStore()
        options = [{'what': 'pick A', 'cost': '1', 'risk': 'low'}, {'what': 'do nothing: it waits', 'cost': '0', 'risk': 'low'}]
        review.cmd_add(store, json.dumps(item('d', kind='decision', options=options)))
        with self.assertRaises(review.ReviewError):
            review.cmd_add(store, json.dumps(item('d', kind='step', options=options)))
        with self.assertRaisesRegex(review.ReviewError, 'only a signed owner answer'):
            review.cmd_resolve(store, 'd', 'done', 'x')

    def test_an_id_with_a_trailing_newline_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.validate(item('abc\n'))


class FakeNotes(unittest.TestCase):
    """The CLI against a stand-in `agent-notes` that keeps JSON lines in a file."""

    SCRIPT = '''#!/usr/bin/env python3
import json, os, sys
db = os.environ['FAKE_NOTES_DB']
args = sys.argv[1:]
if args[0] == 'append':
    payload = json.loads(sys.stdin.read())
    if payload.get('title') == 'REFUSE ME':
        print('class not open', file=sys.stderr); sys.exit(3)
    rows = open(db).read().splitlines() if os.path.exists(db) else []
    n = len(rows) + 1
    row = {'event_id': 'm1-%d' % n, 'author': 'm1', 'counter': n, 'ts': 1765792800 + 60 * n, 'area': 'review',
           'id': args[args.index('--id') + 1], 'event': args[args.index('--event') + 1], 'ref': None, 'payload': payload, 'sig': 'ok'}
    open(db, 'a').write(json.dumps(row) + '\\n')
    print(row['event_id'])
elif args[0] == 'read':
    if os.path.exists(db):
        sys.stdout.write(open(db).read())
        print(json.dumps({'event_id': 'x', 'sig': 'bad', 'id': 'forged', 'event': 'item', 'payload': {}}))
        print('not json')
'''

    def run_cli(self, args, stdin=None, env=None):
        return subprocess.run([sys.executable, '-I', str(ROOT / 'roles/claude/files/agent-review.py')] + args, input=stdin,
                              capture_output=True, text=True, env=env, timeout=60)

    def test_add_list_show_resolve_digest_end_to_end_and_forged_events_are_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            tool = Path(directory) / 'agent-notes'
            tool.write_text(self.SCRIPT)
            tool.chmod(stat.S_IRWXU)
            env = dict(os.environ, AGENT_NOTES=str(tool), FAKE_NOTES_DB=str(Path(directory) / 'db'))
            recheck = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
            out = self.run_cli(['add'], json.dumps(item('one', recheck_by=recheck)), env)
            self.assertEqual((out.returncode, out.stdout.strip()), (0, 'added one'), out.stderr)
            out = self.run_cli(['add'], json.dumps(item('two', title='REFUSE ME', recheck_by=recheck)), env)
            self.assertEqual(out.returncode, 1)
            self.assertIn('notes store refused it: class not open', out.stderr)
            listing = self.run_cli(['list', '--json'], env=env)
            self.assertEqual([row['id'] for row in json.loads(listing.stdout)], ['one'])
            self.assertIn('Send lgtm', self.run_cli(['show', 'one'], env=env).stdout)
            self.assertIn('1 open: 1 send-lgtm', self.run_cli(['digest'], env=env).stdout)
            self.assertEqual(self.run_cli(['resolve', 'one', '--outcome', 'done', '--note', 'merged'], env=env).returncode, 0)
            self.assertIn('Nothing waits', self.run_cli(['list'], env=env).stdout)
            self.assertEqual(self.run_cli(['show', 'nope'], env=env).returncode, 1)

    def test_a_missing_agent_notes_is_a_clear_error_not_a_traceback(self):
        out = self.run_cli(['digest'], env=dict(os.environ, AGENT_NOTES='/nonexistent/agent-notes'))
        self.assertEqual(out.returncode, 1)
        self.assertIn('agent-notes could not run', out.stderr)
        self.assertNotIn('Traceback', out.stderr)


if __name__ == '__main__':
    unittest.main()
