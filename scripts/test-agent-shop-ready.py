#!/usr/bin/env python3
"""agent-shop-ready: reports ok, gap and owner lines from stub tools; fails only on a gap; reads nothing private."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / 'roles/claude/files/agent-shop-ready.py'


def stub(d, name, body):
    p = Path(d) / name
    p.write_text('#!/bin/sh\n' + body + '\n')
    p.chmod(0o755)


class ReadyTest(unittest.TestCase):
    def run_it(self, tools):
        with tempfile.TemporaryDirectory() as d:
            for name, body in tools.items():
                stub(d, name, body)
            env = {'PATH': d + ':/usr/bin:/bin'}
            return subprocess.run([sys.executable, '-I', str(SCRIPT)], capture_output=True, text=True, env=env, timeout=60)

    def test_everything_present_but_no_token_lists_owner_steps_and_passes(self):
        r = self.run_it({'chrome-agents': 'echo "personal profile: ask the owner before using it"', 'playwright-cli': 'true',
                         'agent-cred': 'exit 4', 'bws': 'true'})
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn('owner agent vault token (agent-cred): no token yet (exit 4)', r.stdout)
        self.assertIn('the agent stops before paying', r.stdout)
        self.assertIn('asks before using the browser', r.stdout)

    def test_missing_tools_are_gaps_and_fail(self):
        r = self.run_it({})
        self.assertEqual(r.returncode, 1)
        for name in ('chrome-agents', 'agent-cred', 'public browsing', 'bws'):
            self.assertRegex(r.stdout, rf'(?m)^gap\s+.*{name}')

    def test_a_ready_vault_is_ok(self):
        r = self.run_it({'chrome-agents': 'echo "work profile: use without asking"', 'playwright-cli': 'true',
                         'agent-cred': 'exit 0', 'bws': 'true'})
        self.assertEqual(r.returncode, 0)
        self.assertIn('ok    agent vault token (agent-cred): ready', r.stdout)


if __name__ == '__main__':
    unittest.main()
