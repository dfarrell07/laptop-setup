#!/usr/bin/env python3
"""Tests for scripts/push-checked.py in a throwaway repository with a bare remote and fake tests."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts/push-checked.py'


class PushChecked(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='push-checked-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remote = self.tmp / 'remote.git'
        self.repo = self.tmp / 'repo'
        (self.repo / 'scripts').mkdir(parents=True)
        shutil.copy(SCRIPT, self.repo / 'scripts/push-checked.py')
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_SYSTEM='/dev/null', HOME=str(self.tmp))
        self.git('init', '-q', '--bare', str(self.remote), cwd=self.tmp)
        self.git('init', '-q', '-b', 'work', cwd=self.repo)
        self.git('remote', 'add', 'origin', str(self.remote), cwd=self.repo)
        (self.repo / 'Makefile').write_text('lint:\n\t@echo linting\n')
        (self.repo / 'scripts/test-ok.py').write_text('import sys\nsys.exit(0)\n')
        (self.repo / 'scripts/test-bad.py').write_text('import sys\nsys.exit(3)\n')
        self.git('add', '.', cwd=self.repo)
        self.git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'init', cwd=self.repo)

    def git(self, *args, cwd):
        return subprocess.run(['git', *args], cwd=cwd, env=self.env, capture_output=True, text=True, check=True)

    def failing_lint(self):
        (self.repo / 'Makefile').write_text('lint:\n\t@exit 7\n')
        self.git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-a', '-m', 'lint fails', cwd=self.repo)

    def run_tool(self, *args):
        return subprocess.run([sys.executable, 'scripts/push-checked.py', *args], cwd=self.repo, env=self.env,
                              capture_output=True, text=True, timeout=120)

    def pushed(self):
        return subprocess.run(['git', 'rev-parse', '--verify', '-q', 'work'], cwd=self.remote, env=self.env,
                              capture_output=True).returncode == 0

    def test_a_passing_test_and_lint_push(self):
        done = self.run_tool('--test', 'scripts/test-ok.py', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.pushed())
        default = self.run_tool()
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertIn(':refs/heads/work', default.stdout)

    def test_hook_cannot_be_disabled(self):
        hook = self.repo / '.git/hooks/pre-push'
        hook.write_text('#!/bin/sh\necho rejecting >&2\nexit 1\n')
        hook.chmod(0o755)
        for option in ('--no-verify', '--no-ver'):
            done = self.run_tool('--', option, 'origin', 'work')
            self.assertEqual(done.returncode, 2, done.stdout)
            self.assertFalse(self.pushed())
        done = self.run_tool('--', 'origin', 'work')
        self.assertEqual(done.returncode, 3)
        self.assertIn('rejecting', done.stderr)
        self.assertIn('git push --verify', done.stdout)
        self.assertFalse(self.pushed())

    def test_only_the_tested_branch_can_be_sent(self):
        self.git('branch', 'other', cwd=self.repo)
        for args in [('origin', 'other'), ('origin', 'other:work'), ('origin', 'work', 'other'),
                     ('--all', 'origin'), ('origin', 'HEAD:refs/tags/release'), ('origin', ':work')]:
            with self.subTest(args=args):
                self.assertEqual(self.run_tool('--', *args).returncode, 2)
        self.assertFalse(self.git('branch', '--list', cwd=self.remote).stdout)

    def test_lint_cannot_change_the_commit_or_tracked_files(self):
        for action in ('echo changed >> Makefile', 'git -c user.name=t -c user.email=t@t commit --allow-empty -qm changed'):
            with self.subTest(action=action):
                (self.repo / 'Makefile').write_text(f'lint:\n\t@{action}\n')
                self.git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qam', 'lint', cwd=self.repo)
                done = self.run_tool('--', 'origin', 'work')
                self.assertEqual(done.returncode, 2, done.stdout)
                self.assertFalse(self.pushed())

    def test_push_pins_the_checked_commit_and_sets_upstream(self):
        head = self.git('rev-parse', 'HEAD', cwd=self.repo).stdout.strip()
        done = self.run_tool('--', '-u', 'origin', 'HEAD:topic')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(head + ':refs/heads/topic', done.stdout)
        self.assertEqual(self.git('rev-parse', 'topic', cwd=self.remote).stdout.strip(), head)
        self.assertEqual(self.git('rev-parse', '--abbrev-ref', '@{u}', cwd=self.repo).stdout.strip(), 'origin/topic')

    def test_a_failing_test_stops_the_push_and_says_so(self):
        done = self.run_tool('--test', 'scripts/test-ok.py', '--test', 'scripts/test-bad.py', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 1)
        self.assertIn('NOT PUSHED: scripts/test-bad.py exited 3', done.stderr)
        self.assertFalse(self.pushed())

    def test_a_failing_lint_stops_the_push(self):
        self.failing_lint()
        done = self.run_tool('--test', 'scripts/test-ok.py', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 1)
        self.assertIn('make lint exited', done.stderr)
        self.assertFalse(self.pushed())

    def test_no_lint_skips_the_lint(self):
        self.failing_lint()
        done = self.run_tool('--no-lint', '--test', 'scripts/test-ok.py', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.pushed())

    def test_an_abbreviated_option_does_not_skip_the_lint(self):
        self.failing_lint()
        done = self.run_tool('--no', '--test', 'scripts/test-ok.py', '--', '-u', 'origin', 'work')
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertFalse(self.pushed(), '--no must not count as --no-lint')

    def test_nothing_to_check_is_refused(self):
        done = self.run_tool('--no-lint', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 2)
        self.assertFalse(self.pushed())

    def test_a_test_outside_the_repository_is_refused(self):
        done = self.run_tool('--test', '../remote.git/HEAD', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 2)
        self.assertFalse(self.pushed())

    def test_a_rejected_push_is_exit_3_not_the_check_failure_code(self):
        done = self.run_tool('--test', 'scripts/test-ok.py', '--', 'nowhere', 'work')
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertIn('git push failed', done.stderr)

    def test_an_uncommitted_change_to_a_tracked_file_is_refused_before_any_check(self):
        (self.repo / 'scripts/test-ok.py').write_text('import sys\nsys.exit(0)  # edited, not committed\n')
        done = self.run_tool('--test', 'scripts/test-ok.py', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 2)
        self.assertIn('uncommitted', done.stderr)
        self.assertNotIn('push-checked: ' + sys.executable, done.stdout, 'no check ran')
        self.assertFalse(self.pushed())

    def test_a_failed_git_status_stops_the_push_instead_of_skipping_the_check(self):
        shutil.rmtree(self.repo / '.git')
        done = self.run_tool('--test', 'scripts/test-ok.py', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 2)
        self.assertIn('git status failed', done.stderr)

    def test_an_untracked_file_does_not_block_the_push(self):
        (self.repo / 'scratch.txt').write_text('x\n')
        done = self.run_tool('--test', 'scripts/test-ok.py', '--', '-u', 'origin', 'work')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.pushed())


if __name__ == '__main__':
    unittest.main()
