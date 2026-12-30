#!/usr/bin/env python3
"""The sway bar's token-stats helper (roles/desktop/files/i3status-agent-tokens)."""
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / 'roles/desktop/files/i3status-agent-tokens'
HELPER = runpy.run_path(str(PATH))
NOW = 1_000_000


def account(target, week, short=None, state='ahead', age=5.0, reset=NOW + 5 * 86400):
    pools = [{'name': 'week', 'left': week, 'window': 604800.0, 'reset': reset}]
    if short is not None:
        pools.append({'name': '5h', 'left': short, 'window': 18000.0, 'reset': NOW + 3600})
    return {'target': target, 'age': age, 'pools': pools, 'plan': [{'state': state}]}


class AgentTokensTests(unittest.TestCase):
    def line(self, *accounts, terminals=None, runs=None):
        return HELPER['line']({'accounts': list(accounts)}, terminals or {}, runs or {}, NOW)

    def test_shares_counts_order_and_the_shorter_window(self):
        color, text = self.line(account('agy:personal', 16, short=60), account('claude:personal', 65.6, short=30),
                                account('claude:personal2', 98, short=12), terminals={'claude': 4},
                                runs={'claude:personal': 1, 'agy:personal': 2})
        self.assertEqual((color, text), ('', 'AI CLD 65\u00d75 CLD2 12h\u00d70 GEM 16\u00d72'))

    def test_behind_pace_is_marked_and_red_only_when_idle_and_the_window_ends_soon(self):
        soon = NOW + 3600
        for running, reset, color in ((0, soon, 'red'), (1, soon, 'yellow'), (0, NOW + 4 * 86400, 'yellow')):
            with self.subTest(running=running, reset=reset):
                got = self.line(account('codex:personal', 33, state='behind', reset=reset),
                                runs={'codex:personal': running})
                self.assertEqual(got, (color, 'AI CDX 33\u00d7%d!' % running))

    def test_no_reading_shows_a_question_mark_and_an_idle_account_without_a_window_is_left_out(self):
        work = {'target': 'codex:work', 'age': 0.0, 'pools': [], 'plan': []}
        self.assertEqual(self.line(work, account('claude:personal', 50, age=3 * 3600)), ('', 'AI CLD ?\u00d70'))
        self.assertEqual(self.line(work, runs={'codex:work': 1}), ('', 'AI CDXW ?\u00d71'))
        self.assertIsNone(self.line(work))

    def test_delegate_runs_count_only_unfinished_targets_of_a_live_supervisor(self):
        with tempfile.TemporaryDirectory() as root:
            def run(name, pid, targets, *files, **plan):
                folder = Path(root) / name
                folder.mkdir()
                (folder / 'plan.json').write_text(json.dumps({'pid': pid, 'targets': targets, **plan}))
                for file in files:
                    (folder / file).write_text('')
            def supervisor(name):
                child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', str(Path(root) / name)])
                self.addCleanup(child.wait)
                self.addCleanup(child.kill)
                return child.pid
            run('live', supervisor('live'), ['agy:personal', 'codex:work'], '1.status')
            run('chain', supervisor('chain'), ['claude:work', 'agy:personal'], chain=True)
            run('done', supervisor('done'), ['agy:personal'], 'done')
            run('dead', 2 ** 30, ['agy:personal'])
            run('reused', os.getpid(), ['agy:personal'])
            (Path(root) / 'broken').mkdir()
            (Path(root) / 'broken' / 'plan.json').write_text('{')
            self.assertEqual(dict(HELPER['delegate_runs'](root)), {'codex:work': 1, 'claude:work': 1})

    def test_the_command_reads_tk_and_exits_1_without_an_answer(self):
        with tempfile.TemporaryDirectory() as home:
            def helper():
                return subprocess.run([sys.executable, str(PATH), 'claude=2', 'codex=0', 'agy=0'], capture_output=True,
                                      text=True, timeout=30, env=dict(os.environ, HOME=home))
            self.assertEqual((helper().returncode, helper().stdout), (1, ''))
            tk = Path(home) / '.local/bin/tk'
            tk.parent.mkdir(parents=True)
            answer = json.dumps({'accounts': [account('claude:personal', 40)]})
            for body, expected in (("echo '%s'" % answer, (0, '\tAI CLD 40\u00d72\n')), ('echo no', (1, '')),
                                   ('exit 3', (1, ''))):
                with self.subTest(body=body):
                    tk.write_text('#!/bin/sh\n' + body + '\n')
                    tk.chmod(0o755)
                    result = helper()
                    self.assertEqual((result.returncode, result.stdout), expected)


if __name__ == '__main__':
    unittest.main()
