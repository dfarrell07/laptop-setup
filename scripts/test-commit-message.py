#!/usr/bin/env python3
"""Exercise the real commit hook and commitlint with isolated Git configuration."""
import os
from pathlib import Path
import re
import subprocess
import shutil
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parent.parent


class CommitMessageTests(unittest.TestCase):
    @unittest.skipUnless((ROOT / 'node_modules/.bin/commitlint').exists(),
                         'commitlint is installed by npm ci --ignore-scripts')
    def test_scope_parser(self):
        for header, accepted in [('Desktop: repair terminal setup', True),
                                 ('Molecule/Desktop: repair terminal setup', True),
                                 ('Repos-dnf: repair repository setup', True),
                                 ('WIP', False), ('desktop: repair terminal setup', False),
                                 ('Desktop: ', False), ('Desktop: repair setup.', False)]:
            with self.subTest(header=header):
                result = subprocess.run([str(ROOT / 'node_modules/.bin/commitlint')], input=header + '\n',
                                        cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)

    def test_effective_signing_configuration_and_policy_follows_index(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            (repo / 'scripts').mkdir()
            shutil.copy2(ROOT / 'scripts/gpg-policy.sh', repo / 'scripts/gpg-policy.sh')
            (repo / 'scripts/verify-collections.sh').write_text('fixture')
            subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
            message = repo / 'message'
            message.write_text('Security: repair verifier\n\nSigned-off-by: Test <test@ci.invalid>\n')
            global_config = repo / 'global'
            global_config.write_text('[commit]\n gpgsign = true\n')
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(global_config), GIT_CONFIG_NOSYSTEM='1')
            for name in list(env):
                if name.startswith('GIT_CONFIG_') and name not in {'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM'}:
                    del env[name]
            subprocess.run(['git', '-C', str(repo), 'config', 'commit.gpgsign', 'false'], check=True)
            def check(signing, accepted):
                test_env = dict(env)
                if signing:
                    test_env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='commit.gpgsign', GIT_CONFIG_VALUE_0='true')
                result = subprocess.run(['/bin/bash', str(ROOT / '.githooks/commit-msg'), str(message)],
                                        cwd=repo, env=test_env, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)
                if not accepted:
                    self.assertIn('GPG signing not configured', result.stderr)
            check(False, False)  # Local false must override global true.
            check(True, True)  # Command configuration is the effective Git setting.
            policy = repo / '.gpg-enforcement'
            policy.write_text('disabled\n')
            check(False, False)  # An unstaged policy cannot weaken commit enforcement.
            subprocess.run(['git', '-C', str(repo), 'add', '.gpg-enforcement'], check=True)
            check(False, True)
            policy.write_text('enabled\n')
            check(False, True)  # Commit checks follow the index, not the working tree.
            message.write_text('Security: repair verifier\n')
            result = subprocess.run(['/bin/bash', str(ROOT / '.githooks/commit-msg'), str(message)],
                                    cwd=repo, env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Missing Signed-off-by', result.stderr)

    @unittest.skipUnless((ROOT / 'node_modules/.bin/commitlint').exists(),
                         'commitlint is installed by npm ci --ignore-scripts')
    def test_ci_runs_the_hook_on_every_commit_of_a_pull_request(self):
        # read without PyYAML: Node Lint runs this suite with the runner's own python3
        workflow = (ROOT / '.github/workflows/linting.yml').read_text()
        script = textwrap.dedent(re.search(r'(?s)- name: Run the commit-msg hook on every commit\n.*?run: \|\n(.*?)\n\n', workflow)[1])
        signed = '\n\nSigned-off-by: Test <test@ci.invalid>'
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / 'repo'
            env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
            env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t', GIT_COMMITTER_NAME='t',
                       GIT_AUTHOR_EMAIL='t@ci.invalid', GIT_COMMITTER_EMAIL='t@ci.invalid', RUNNER_TEMP=directory)

            def git(*args):
                return subprocess.run(['git', '-C', str(repo), *args], env=env, check=True, capture_output=True,
                                      text=True).stdout.strip()

            for name in ('.githooks/commit-msg', 'scripts/gpg-policy.sh', 'commitlint.config.js'):
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, repo / name)
            git('init', '-q')
            git('add', '-A')
            (repo / 'node_modules').symlink_to(ROOT / 'node_modules')
            tree = git('write-tree')
            base = git('commit-tree', tree, '-m', 'base')
            git('update-ref', 'HEAD', base)  # nothing staged, as after a checkout
            good = git('commit-tree', tree, '-p', base, '-m', 'Desktop: terminal repair' + signed)
            for message in ('Desktop: Updated terminal' + signed, 'Fixed: terminal repair' + signed,
                            'Desktop: terminal repair', 'Desktop: terminal repair\nno blank line' + signed, None):
                with self.subTest(message=message):
                    # the bad commit is an older one: the newest alone says nothing
                    parent = git('commit-tree', tree, '-p', good, '-m', message) if message else good
                    head = git('commit-tree', tree, '-p', parent, '-m', 'Desktop: font repair' + signed)
                    result = subprocess.run(['bash', '-e', '-c', script], cwd=repo, capture_output=True, text=True,
                                            env=dict(env, BASE_SHA=base, HEAD_SHA=head))
                    self.assertEqual(result.returncode == 0, message is None, result.stdout + result.stderr)
                    self.assertEqual(result.stdout.count('::error::'), 0 if message is None else 1, result.stdout)


if __name__ == '__main__':
    unittest.main()
