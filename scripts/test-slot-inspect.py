#!/usr/bin/env python3
"""slot-inspect: prints form shape and booking links, never hidden values, refuses plain http outside the tests."""
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / 'roles/claude/files/slot-inspect.py'
PAGE = b'''<html><a href="/swim/schedule">Lap swim schedule</a><a href="/about">About</a>
<form method="post" action="/login"><input name="user_name" type="text"><input name="pw" type="password">
<input name="csrf" type="hidden" value="SECRETTOKEN123"><input type="submit"><select name="club"></select></form></html>'''
OTHER = b'''<a href="/schedule?token=TOKEN9">go</a><form action="/login?t=TOKEN9"><input name="a"><input name="empty" type="">
</form><input name="stray"></html>'''


class Site(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == '/gone':
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(OTHER if self.path == '/other' else PAGE)


class InspectTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(('127.0.0.1', 0), Site)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f'http://127.0.0.1:{cls.srv.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def run_it(self, *args, test=True):
        env = dict(os.environ)
        env.pop('SLOT_WATCH_TEST', None)
        env.pop('SLOT_WATCH_ALLOW_HTTP', None)
        if test:
            env.update(SLOT_WATCH_TEST='1', SLOT_WATCH_ALLOW_HTTP='1')
        return subprocess.run([sys.executable, '-I', str(SCRIPT), *args], capture_output=True, text=True, env=env)

    def test_prints_form_fields_and_links_but_not_hidden_values(self):
        r = self.run_it(self.base + '/')
        self.assertEqual(r.returncode, 0)
        self.assertIn('form 1: POST /login', r.stdout)
        for line in ('user_name text', 'pw password', 'csrf hidden', 'club select'):
            self.assertIn(line, r.stdout)
        self.assertIn('Lap swim schedule -> /swim/schedule', r.stdout)
        self.assertNotIn('SECRETTOKEN123', r.stdout + r.stderr)

    def test_query_strings_inputs_after_the_form_and_bad_urls(self):
        r = self.run_it(self.base + '/other')
        self.assertEqual(r.returncode, 0)
        self.assertIn('form 1: GET /login\n', r.stdout)  # the query string is dropped here too
        self.assertIn('go -> /schedule', r.stdout)  # the query string is dropped
        self.assertNotIn('TOKEN9', r.stdout)
        self.assertIn('  a text', r.stdout)
        self.assertNotIn('stray', r.stdout)  # an input after </form> belongs to no form
        self.assertIn('  empty text', r.stdout)  # type="" reads as text
        bad = self.run_it('https://[x')
        self.assertEqual((bad.returncode, bad.stdout), (2, ''))
        self.assertNotIn('Traceback', bad.stderr)

    def test_plain_http_is_refused_outside_the_tests(self):
        r = self.run_it(self.base + '/', test=False)
        self.assertEqual((r.returncode, r.stdout), (2, ''))

    def test_usage_and_http_errors(self):
        self.assertEqual(self.run_it().returncode, 2)
        self.assertEqual(self.run_it('--x').returncode, 2)
        r = self.run_it(self.base + '/gone')
        self.assertEqual(r.returncode, 1)
        self.assertIn('HTTP 404', r.stderr)


if __name__ == '__main__':
    unittest.main()
