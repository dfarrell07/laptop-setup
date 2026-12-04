#!/usr/bin/env python3
"""agent-handoff: one handoff file per checkout, reinjected by the SessionStart hook after a compaction or /clear."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-handoff.py'


class AgentHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = {'HOME': str(self.home), 'PATH': os.environ['PATH'], 'GIT_CONFIG_GLOBAL': '/dev/null',
                    'GIT_CONFIG_NOSYSTEM': '1'}
        self.repo = self.home / 'src/proj'
        (self.repo / 'sub').mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True, env=self.env)

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self, *args, cwd=None, stdin=''):
        return subprocess.run(['python3', '-I', str(SCRIPT), *args], cwd=cwd or self.repo, env=self.env,
                              input=stdin, capture_output=True, text=True, timeout=30)

    def hook(self, source, cwd):
        return self.run_it('session-start', cwd=self.home, stdin=json.dumps({'source': source, 'cwd': str(cwd)}))

    def test_one_file_per_checkout_outside_the_repo(self):
        path = self.run_it('path').stdout.strip()
        self.assertEqual(path, self.run_it('path', cwd=self.repo / 'sub').stdout.strip())
        self.assertEqual(Path(path).parent, self.home / '.local/state/agent-handoff')
        self.assertEqual(Path(path).name, 'src_proj.md')
        self.assertEqual(self.run_it('show').returncode, 1)

    def test_home_needs_a_name(self):
        self.assertEqual(self.run_it('path', cwd=self.home).returncode, 2)
        named = self.run_it('path', 'triage', cwd=self.home)
        self.assertEqual(Path(named.stdout.strip()).name, 'name-triage.md')

    def test_hook_reinjects_after_compact_and_clear_only(self):
        Path(self.run_it('path').stdout.strip()).write_text('goal: ship it\n')
        for source in ('compact', 'clear'):
            out = self.hook(source, self.repo / 'sub')
            self.assertEqual(out.returncode, 0)
            self.assertIn('goal: ship it', out.stdout)
        for source in ('startup', 'resume'):
            self.assertEqual(self.hook(source, self.repo).stdout, '')
        self.assertEqual(self.hook('compact', self.home).stdout, '')  # no file for the home folder

    def test_pre_compact_shapes_the_summary(self):
        out = self.run_it('pre-compact', stdin=json.dumps({'cwd': str(self.repo)}))
        self.assertIn('handoff', out.stdout)
        self.assertNotIn('put back', out.stdout)  # no file yet
        Path(self.run_it('path').stdout.strip()).write_text('goal\n')
        self.assertIn('put back', self.run_it('pre-compact', stdin=json.dumps({'cwd': str(self.repo)})).stdout)

    def test_hook_caps_size_and_never_fails(self):
        Path(self.run_it('path').stdout.strip()).write_text('x' * 20000)
        out = self.hook('compact', self.repo)
        self.assertLess(len(out.stdout), 9000)
        self.assertIn('[cut:', out.stdout)
        bad = self.run_it('session-start', stdin='not json')
        self.assertEqual((bad.returncode, bad.stdout), (0, ''))


if __name__ == '__main__':
    unittest.main()
