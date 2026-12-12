#!/usr/bin/env python3
"""agent-deferred: one line per held-back change, shared by every agent on the machine."""
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-deferred.py'
PR = 'dfarrell07/evpn-gateway-appliance#87'


class AgentDeferredTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = {'HOME': str(self.home), 'PATH': os.environ['PATH']}
        self.file = self.home / '.local/state/agent-deferred.txt'

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self, *args):
        return subprocess.run(['python3', '-I', str(SCRIPT), *args], env=self.env, capture_output=True, text=True, timeout=30)

    def test_empty_list_prints_nothing(self):
        out = self.run_it('list')
        self.assertEqual((out.returncode, out.stdout), (0, ''))

    def test_add_writes_one_line_with_date_pr_change_and_place(self):
        self.assertEqual(self.run_it('add', PR, 'comment-only fix', 'commit abc1234 on branch evpn-x (Mac)').returncode, 0)
        rows = self.file.read_text().splitlines()
        self.assertEqual(len(rows), 1)
        date, pr, change, where = rows[0].split(' | ')
        self.assertRegex(date, r'^\d{4}-\d{2}-\d{2}$')
        self.assertEqual((pr, change, where), (PR, 'comment-only fix', 'commit abc1234 on branch evpn-x (Mac)'))
        self.assertEqual(self.run_it('list').stdout, rows[0] + '\n')

    def test_newlines_and_bars_cannot_split_or_forge_a_line(self):
        self.run_it('add', PR, 'a\nb | c', 'where\n2026-01-01 | other/repo#1 | x | y')
        rows = self.file.read_text().splitlines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0].split(' | ')), 4)

    def test_a_malformed_pr_is_refused(self):
        for bad in ('87', 'repo#87', 'a/b', 'a/b#x', 'a/b#1 | c', 'a/b#1\n', 'https://github.com/a/b/pull/1'):
            out = self.run_it('add', bad, 'change', 'where')
            self.assertEqual(out.returncode, 2, bad)
        self.assertFalse(self.file.exists())

    def test_done_removes_only_that_pr(self):
        self.run_it('add', PR, 'one', 'here')
        self.run_it('add', PR, 'two', 'there')
        self.run_it('add', 'dfarrell07/laptop-setup#1', 'other', 'elsewhere')
        out = self.run_it('done', PR, 'two')
        self.assertEqual((out.returncode, out.stdout), (0, 'removed 1\n'))
        out = self.run_it('done', PR)
        self.assertEqual((out.returncode, out.stdout), (0, 'removed 1\n'))
        rows = self.file.read_text().splitlines()
        self.assertEqual(len(rows), 1)
        self.assertIn('dfarrell07/laptop-setup#1', rows[0])
        self.assertEqual(self.run_it('done', PR).returncode, 1)

    def test_pr_number_prefix_is_not_a_match(self):
        self.run_it('add', 'a/b#12', 'x', 'y')
        self.assertEqual(self.run_it('done', 'a/b#1').returncode, 1)
        self.assertEqual(len(self.file.read_text().splitlines()), 1)

    def test_done_text_matches_the_change_only_and_never_empty(self):
        self.run_it('add', PR, 'comment-only fix', 'branch evpn-x on the Mac')
        self.run_it('add', PR, 'rename flag', 'branch evpn-y')
        for text in ('Mac', '2026', ' '):
            self.assertNotEqual(self.run_it('done', PR, text).returncode, 0, text)
        self.assertEqual(len(self.file.read_text().splitlines()), 2)
        self.assertEqual(self.run_it('done', PR, 'comment-only').stdout, 'removed 1\n')

    def test_the_pr_is_case_insensitive(self):
        self.run_it('add', 'Dfarrell07/Evpn#1', 'x', 'y')
        self.assertEqual(self.run_it('done', 'dfarrell07/EVPN#1').stdout, 'removed 1\n')

    def test_parallel_adds_all_land(self):
        with ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(lambda n: self.run_it('add', f'a/b#{n}', f'change {n}', 'here').returncode, range(16)))
        self.assertEqual(codes, [0] * 16)
        self.assertEqual(len(self.file.read_text().splitlines()), 16)


if __name__ == '__main__':
    unittest.main()
