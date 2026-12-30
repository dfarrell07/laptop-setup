#!/usr/bin/env python3
"""slot-watch: logs in, reports only new slots, never books, never leaks the credential (stub site, stub vault)."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/slot-watch.py'
CRED = ROOT / 'roles/claude/files/agent-cred.py'

_spec = importlib.util.spec_from_file_location('test_agent_cred', ROOT / 'scripts/test-agent-cred.py')
tac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tac)

USER, PASSWORD = tac.USER, tac.PASSWORD
SLOTS = {'slots': [{'id': 1, 'start': '07:00', 'lane': 'Lane 2'}, {'id': 2, 'start': '08:00', 'lane': 'Lane 4'}]}


class Site(BaseHTTPRequestHandler):
    """A stub booking site: POST /login sets a cookie when the form is right; GET /slots needs it; /book must never be hit."""
    hits = []
    page_html = False

    def log_message(self, *a):
        pass

    def do_POST(self):
        Site.hits.append(('POST', self.path))
        if self.path == '/login307':
            self.send_response(307)
            self.send_header('Location', '/login')
            self.end_headers()
            return
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get('Content-Length', 0))).decode())
        ok = form.get('u') == [USER] and form.get('p') == [PASSWORD] and form.get('remember') == ['0']
        self.send_response(200 if ok else 403)
        if ok:
            self.send_header('Set-Cookie', 'sid=abc; Path=/')
        self.end_headers()
        self.wfile.write(b'welcome' if ok else b'denied: you sent ' + form.get('p', [b''])[0].encode())

    def do_GET(self):
        Site.hits.append(('GET', self.path))
        if 'sid=abc' not in (self.headers.get('Cookie') or ''):
            self.send_response(302)
            self.send_header('Location', '/login')
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        if Site.page_html:
            self.wfile.write(b'<li>Sat 09:00 Lane 1</li><li>Sat 10:00 Lane 3</li>')
        else:
            self.wfile.write(json.dumps({'data': SLOTS}).encode())


class SlotWatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(('127.0.0.1', 0), Site)
        cls.base = f'http://127.0.0.1:{cls.srv.server_port}'
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Site.hits, Site.page_html = [], False
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / 'cfg').mkdir()
        (t / 'bin').mkdir()
        self.cfg = {'login_url': self.base + '/login', 'user_field': 'u', 'pass_field': 'p', 'extra_fields': {'remember': '0'},
                    'slots_url': self.base + '/slots', 'json_path': ['data', 'slots'], 'id': 'id', 'label': ['start', 'lane']}
        self.write_cfg(self.cfg)
        self.env = {'PATH': os.environ['PATH'], 'SLOT_WATCH_CONFIG': str(t / 'cfg'), 'SLOT_WATCH_STATE': str(t / 'state'),
                    'SLOT_WATCH_TEST': '1', 'SLOT_WATCH_ALLOW_HTTP': '1', 'SLOT_WATCH_USER': USER, 'SLOT_WATCH_PASS': PASSWORD}

    def tearDown(self):
        self.tmp.cleanup()

    def write_cfg(self, cfg, name='gym'):
        (Path(self.tmp.name) / 'cfg' / (name + '.json')).write_text(json.dumps(cfg))

    def watch(self, *args, env=None):
        e = dict(self.env)
        e.update(env or {})
        return subprocess.run([sys.executable, '-I', str(SCRIPT), *args], env=e, capture_output=True, text=True, timeout=60)

    def test_first_run_reports_every_slot_second_run_none(self):
        r = self.watch('gym')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ['NEW 07:00 Lane 2', 'NEW 08:00 Lane 4', 'SEEN 2'])
        r = self.watch('gym')
        self.assertEqual(r.stdout.splitlines(), ['SEEN 2'])

    def test_only_the_new_slot_is_reported(self):
        self.watch('gym')
        SLOTS['slots'].append({'id': 3, 'start': '09:00', 'lane': 'Lane 1'})
        try:
            r = self.watch('gym')
        finally:
            SLOTS['slots'].pop()
        self.assertEqual(r.stdout.splitlines(), ['NEW 09:00 Lane 1', 'SEEN 3'])

    def test_a_slot_that_closes_and_reopens_is_new_again(self):
        self.watch('gym')
        gone = SLOTS['slots'].pop()
        try:
            self.watch('gym')
        finally:
            SLOTS['slots'].append(gone)
        self.assertIn('NEW 08:00 Lane 4', self.watch('gym').stdout)

    def test_regex_pages(self):
        Site.page_html = True
        cfg = dict(self.cfg, slots_regex=r'<li>(?P<day>\w+) (?P<start>[\d:]+) (?P<lane>Lane \d)</li>')
        for k in ('json_path', 'id', 'label'):
            cfg.pop(k)
        self.write_cfg(cfg)
        r = self.watch('gym')
        self.assertEqual(r.stdout.splitlines(), ['NEW Sat 09:00 Lane 1', 'NEW Sat 10:00 Lane 3', 'SEEN 2'])

    def test_it_never_books(self):
        self.watch('gym')
        self.assertTrue(all('book' not in path for _m, path in Site.hits), Site.hits)
        self.assertNotIn('book', SCRIPT.read_text().lower().replace('never books', '').replace('booking', ''))

    def test_wrong_login_exits_3_and_leaks_nothing(self):
        r = self.watch('gym', env={'SLOT_WATCH_PASS': 'wrong-Passw0rd!'})
        self.assertEqual(r.returncode, 3)
        self.assertNotIn('wrong-Passw0rd', r.stdout + r.stderr)
        self.assertNotIn('denied', r.stdout + r.stderr)

    def test_no_credential_exits_2(self):
        r = self.watch('gym', env={'SLOT_WATCH_PASS': ''})
        self.assertEqual(r.returncode, 2)
        self.assertIn('agent-cred', r.stderr)

    def test_bad_name_and_missing_config(self):
        self.assertEqual(self.watch('../x').returncode, 2)
        self.assertEqual(self.watch('nope').returncode, 2)
        self.assertEqual(self.watch().returncode, 2)

    def test_http_refused_without_the_test_override(self):
        r = self.watch('gym', env={'SLOT_WATCH_ALLOW_HTTP': ''})
        self.assertEqual(r.returncode, 2)
        self.assertIn('https', r.stderr)

    def test_plain_http_needs_the_test_switch_too(self):
        r = self.watch('gym', env={'SLOT_WATCH_TEST': ''})
        self.assertEqual(r.returncode, 2)

    def test_login_307_is_not_followed_with_the_password(self):
        self.write_cfg(dict(self.cfg, login_url=self.base + '/login307'))
        r = self.watch('gym')
        self.assertEqual(r.returncode, 1)
        self.assertEqual(Site.hits, [('POST', '/login307')])

    def test_redirect_to_http_is_refused(self):
        spec = importlib.util.spec_from_file_location('slot_watch', SCRIPT)
        sw = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sw)
        os.environ.pop('SLOT_WATCH_TEST', None)
        with self.assertRaises(sw.Fail):
            sw._NoHttpDowngrade().redirect_request(
                urllib.request.Request('https://a.example/'), None, 302, 'x', {}, 'http://a.example/')

    def regex_cfg(self, pattern):
        cfg = dict(self.cfg, slots_regex=pattern)
        for k in ('json_path', 'id', 'label'):
            cfg.pop(k)
        self.write_cfg(cfg)

    def test_a_regex_page_that_goes_empty_and_reopens_announces_the_slot_again(self):
        Site.page_html = True
        self.regex_cfg(r'<li>(?P<day>\w+) (?P<start>[\d:]+) (?P<lane>Lane \d)</li>')
        self.assertIn('NEW Sat 09:00 Lane 1', self.watch('gym').stdout)
        self.regex_cfg(r'NOMATCH(?P<x>\d)')  # the page shows no slot
        empty = self.watch('gym')
        self.assertEqual((empty.returncode, empty.stdout.splitlines()), (0, ['SEEN 0']))
        self.assertEqual(json.loads((Path(self.tmp.name) / 'state' / 'gym.json').read_text()), [])
        self.regex_cfg(r'<li>(?P<day>\w+) (?P<start>[\d:]+) (?P<lane>Lane \d)</li>')  # the slot opens again
        self.assertEqual(self.watch('gym').stdout.splitlines(), ['NEW Sat 09:00 Lane 1', 'NEW Sat 10:00 Lane 3', 'SEEN 2'])

    def test_regex_slots_that_share_their_first_characters_stay_distinct(self):
        spec = importlib.util.spec_from_file_location('slot_watch', SCRIPT)
        sw = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sw)
        long = 'x' * 300
        slots = sw.parse_slots({'slots_regex': r'<b>(?P<t>[^<]+)</b>'}, f'<b>{long}A</b><b>{long}B</b>')
        self.assertEqual(len(slots), 2)
        self.assertTrue(all(len(label) <= sw.MAX_LABEL for label in slots.values()))
        self.assertTrue(all(len(sid) <= 64 for sid in slots))  # the state keeps short ids, not whole labels
        digest = next(iter(slots))
        # a page label spelling the digest id never collides with the long slot
        both = sw.parse_slots({'slots_regex': r'<b>(?P<t>[^<]+)</b>'}, f'<b>{long}A</b><b>{digest.strip(chr(0))}</b>')
        self.assertEqual(len(both), 2)
        many = sw.parse_slots({'slots_regex': r'(?P<t>\d+)'}, '1 ' * 5000 + ''.join(f'{n} ' for n in range(5000)))
        self.assertLessEqual(len(many), sw.MAX_SLOTS)
        exactly = ' '.join(str(n) for n in range(sw.MAX_SLOTS))
        self.assertEqual(len(sw.parse_slots({'slots_regex': r'(?P<t>\d+)'}, exactly)), sw.MAX_SLOTS)
        with self.assertRaisesRegex(sw.Fail, '1000 distinct slot limit'):
            sw.parse_slots({'slots_regex': r'(?P<t>\d+)'}, exactly + ' 1000')

    def test_text_mode_diffs_page_text_with_no_network_and_no_credential(self):
        self.write_cfg({'slots_regex': r'(?P<day>\w+) (?P<start>[\d:]+) (?P<lane>Lane \d)'})
        page = Path(self.tmp.name) / 'page.txt'
        page.write_text('Sat 09:00 Lane 1\nSat 10:00 Lane 3\n')
        env = {'SLOT_WATCH_USER': '', 'SLOT_WATCH_PASS': ''}
        Site.hits.clear()
        r = self.watch('gym', '--text', str(page), env=env)
        self.assertEqual((r.returncode, r.stdout.splitlines()), (0, ['NEW Sat 09:00 Lane 1', 'NEW Sat 10:00 Lane 3', 'SEEN 2']))
        page.write_text('Sat 09:00 Lane 1\nSun 08:00 Lane 2\n')
        self.assertEqual(self.watch('gym', '--text', str(page), env=env).stdout.splitlines(), ['NEW Sun 08:00 Lane 2', 'SEEN 2'])
        self.assertEqual(Site.hits, [])
        piped = subprocess.run([sys.executable, '-I', str(SCRIPT), 'gym', '--text', '-'], input='Sun 08:00 Lane 2', env=dict(self.env),
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(piped.stdout.splitlines(), ['SEEN 1'])

    def test_text_mode_keeps_state_on_a_page_that_matches_nothing_unless_it_says_empty(self):
        self.write_cfg({'slots_regex': r'(?P<s>Sat \d+)', 'empty_text': 'No openings'})
        page = Path(self.tmp.name) / 'page.txt'
        page.write_text('Sat 9')
        self.watch('gym', '--text', str(page))
        page.write_text('Just a moment...')  # a bot-check capture
        r = self.watch('gym', '--text', str(page))
        self.assertEqual((r.returncode, r.stdout.splitlines()), (0, ['SEEN 0']))
        self.assertEqual(json.loads((Path(self.tmp.name) / 'state' / 'gym.json').read_text()), ['Sat 9'])
        page.write_text('No openings today')
        self.assertEqual(self.watch('gym', '--text', str(page)).stdout.splitlines(), ['SEEN 0'])
        self.assertEqual(json.loads((Path(self.tmp.name) / 'state' / 'gym.json').read_text()), [])
        page.write_text('Sat 9')
        self.assertEqual(self.watch('gym', '--text', str(page)).stdout.splitlines(), ['NEW Sat 9', 'SEEN 1'])
        self.assertEqual(self.watch('gym', '--text', str(Path(self.tmp.name))).returncode, 2)  # a directory

    def test_text_mode_needs_a_regex_config_and_a_readable_file(self):
        self.write_cfg({'login_url': 'https://x.example/'})
        self.assertEqual(self.watch('gym', '--text', '/nonexistent').returncode, 2)
        self.write_cfg({'slots_regex': '('})
        self.assertEqual(self.watch('gym', '--text', '/nonexistent').returncode, 2)
        self.write_cfg({'slots_regex': r'(?P<x>\d)'})
        r = self.watch('gym', '--text', '/nonexistent')
        self.assertEqual((r.returncode, r.stdout), (2, ''))

    def test_labels_are_capped_and_control_characters_removed(self):
        SLOTS['slots'].append({'id': 9, 'start': 'x' * 500, 'lane': '\x1b[31mred'})
        try:
            r = self.watch('gym')
        finally:
            SLOTS['slots'].pop()
        new = [l for l in r.stdout.splitlines() if l.startswith('NEW x')][0]
        self.assertLessEqual(len(new), 205)
        self.assertNotIn('\x1b', r.stdout)

    def test_odd_config_types_exit_2_not_a_traceback(self):
        for bad in (dict(self.cfg, extra_fields=['a']), dict(self.cfg, id=['x']), dict(self.cfg, label=[1]), ['not', 'a', 'dict']):
            self.write_cfg(bad)
            r = self.watch('gym')
            self.assertEqual(r.returncode, 2, bad)
            self.assertNotIn('Traceback', r.stderr)

    def test_bad_config_shapes(self):
        for bad in (dict(self.cfg, slots_regex='x'), {k: v for k, v in self.cfg.items() if k != 'slots_url'},
                    dict(self.cfg, json_path='data')):
            self.write_cfg(bad)
            self.assertEqual(self.watch('gym').returncode, 2, bad)

    def test_unreachable_site_exits_1_without_a_traceback(self):
        self.write_cfg(dict(self.cfg, login_url='http://127.0.0.1:9/login'))
        r = self.watch('gym')
        self.assertEqual(r.returncode, 1)
        self.assertNotIn('Traceback', r.stderr)

    def test_state_holds_ids_only_and_is_private(self):
        self.watch('gym')
        f = Path(self.tmp.name) / 'state' / 'gym.json'
        self.assertEqual(json.loads(f.read_text()), ['1', '2'])
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    # --- the whole chain: stub vault -> agent-cred run -> slot-watch -> stub site ---
    def test_through_agent_cred_the_password_never_reaches_the_output(self):
        t = Path(self.tmp.name)
        for name, body in (('bws', tac.FAKE_BWS), ('keyring', tac.FAKE_KEYRING)):
            (t / name).write_text(body)
            (t / name).chmod(0o755)
        (t / 'log').write_text('')
        (t / 'token').write_text(tac.TOKEN + '\n')
        (t / 'secrets.json').write_text(json.dumps([{'key': 'gym', 'value': json.dumps(
            {'url': 'https://gym.example', 'username': USER, 'password': PASSWORD})}]))
        env = {k: v for k, v in self.env.items() if not k.startswith('SLOT_WATCH_USER') and k != 'SLOT_WATCH_PASS'}
        env.update({'AGENT_CRED_TEST': '1', 'AGENT_CRED_BWS': str(t / 'bws'), 'AGENT_CRED_SECURITY': str(t / 'keyring'),
                    'AGENT_CRED_SECRET_TOOL': str(t / 'keyring'), 'AGENT_CRED_BUSCTL': str(t / 'keyring'),
                    'FAKE_LOG': str(t / 'log'), 'FAKE_SECRETS': str(t / 'secrets.json'), 'FAKE_TOKEN': str(t / 'token'),
                    'FAKE_LOCKED': str(t / 'locked'), 'FAKE_STDIN': str(t / 'stdin')})
        r = subprocess.run([sys.executable, '-I', str(CRED), 'run', '--env', 'SLOT_WATCH_USER=gym.username',
                            '--env', 'SLOT_WATCH_PASS=gym.password', '--', sys.executable, '-I', str(SCRIPT), 'gym'],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], 'SEEN 2')
        self.assertNotIn(PASSWORD, r.stdout + r.stderr + (t / 'state' / 'gym.json').read_text())
        self.assertIn(('POST', '/login'), Site.hits)


if __name__ == '__main__':
    unittest.main()
