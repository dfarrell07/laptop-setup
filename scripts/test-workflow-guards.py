#!/usr/bin/env python3
"""Exercise CI hook-write detection and Go checksum defaults with real tools."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
JOBS = yaml.safe_load((ROOT / '.github/workflows/linting.yml').read_text())['jobs']


# Top-level paths that cannot change what the molecule scenarios converge, so a PR touching only them may skip molecule
MOLECULE_SKIPPABLE = {'.ansible-lint', '.claude', '.githooks', '.github', '.gitignore', '.gitleaks.toml', '.gpg-enforcement',
                      '.markdownlint.yml', '.npmrc', '.yamllint', 'AGENTS.md', 'CLAUDE.md', 'LICENSE', 'Makefile.sha256',
                      'README.md', 'SECURITY.md', 'commitlint.config.js', 'docs', 'package-lock.json', 'package.json',
                      'chrome-bookmarks', 'local_bookmarks.yml.example', 'references', 'test-var-override.sh'}


class WorkflowGuardTests(unittest.TestCase):
    def test_suites_that_run_ansible_pin_the_ci_vault_password(self):
        """ansible.cfg points at scripts/vault-pass.sh, which make setup-yubikeys turns into the YubiKey script: a suite
        that runs ansible-playbook without ANSIBLE_VAULT_PASSWORD_FILE would call it from make gate (a touch, a hang). This is a
        file-level check; run-tests.py also pins it for every suite, which covers a missed call in a pinned file."""
        unpinned = [path.name for path in sorted((ROOT / 'scripts').glob('test-*.py'))
                    if 'ansible-playbook' in (text := path.read_text(encoding='utf-8'))
                    and 'vault-pass-ci.sh' not in text]
        self.assertEqual(unpinned, [], 'set ANSIBLE_VAULT_PASSWORD_FILE to scripts/vault-pass-ci.sh for every ansible run')
        # The backstop for make test-scripts: a missed call in a file that pins others still gets the CI script there
        runner = (ROOT / 'scripts/run-tests.py').read_text(encoding='utf-8')
        self.assertRegex(runner, r"os\.environ\['ANSIBLE_VAULT_PASSWORD_FILE'\] = .*\n.*'vault-pass-ci\.sh'")

    def test_the_runner_keeps_isolated_suites_from_writing_bytecode(self):
        """python3 -I ignores PYTHONDONTWRITEBYTECODE, so a suite importing a script would leave __pycache__ in the
        checkout mid-run (test-checkout-guard refuses it); run-tests.py adds -B to every python3 -I command."""
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / 'mod.py').write_text('VALUE = 1\n')
            (work / 'suite.py').write_text('import importlib.util, sys\n'
                                           f'spec = importlib.util.spec_from_file_location("mod", {str(work / "mod.py")!r})\n'
                                           'spec.loader.exec_module(importlib.util.module_from_spec(spec))\n')
            result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/run-tests.py'), '--jobs', '1',
                                     f'{sys.executable} -I {work / "suite.py"}'],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((work / '__pycache__').exists(), 'run-tests.py let a python3 -I suite write bytecode')

    def test_every_top_level_path_runs_molecule_or_is_listed_as_skippable(self):
        steps = yaml.safe_load((ROOT / '.github/workflows/molecule.yml').read_text())['jobs']['changes']['steps']
        script = next(s['run'] for s in steps if s.get('id') == 'filter')
        assignments = '\n'.join(l for l in script.splitlines() if l.strip().startswith('ANSIBLE_PATHS'))
        tracked = subprocess.run(['git', 'ls-files'], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        tops = {}
        for path in tracked.splitlines():
            top, _, rest = path.partition('/')
            tops.setdefault(top, path if rest else top)  # a directory is probed through one of its files
        for top, probe in sorted(tops.items()):
            with self.subTest(path=top):
                runs = subprocess.run(['bash', '-c', assignments + '\ngrep -Eq "$ANSIBLE_PATHS" <<< "$1"', '_', probe]).returncode == 0
                self.assertTrue(runs != (top in MOLECULE_SKIPPABLE),
                                f'{top}: ' + ('listed as skippable but runs molecule' if runs else
                                             'skips molecule: add it to ANSIBLE_PATHS or MOLECULE_SKIPPABLE'))

    def test_hook_reads_and_documentation_are_allowed_but_writes_fail(self):
        script = JOBS['git-config-guards']['steps'][2]['run']
        cases = [('# git config --local core.hooksPath /dev/null\n', True),
                 ('value=$(git config --local --get core.hooksPath || true)\n', True),
                 ('git config --local core.hooksPath /dev/null\n', False),
                 ('git config core.hooksPath /dev/null\n', False),
                 ('git config --local --unset core.hooksPath\n', False),
                 ('echo okay; git config core.hooksPath /dev/null\n', False)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.githooks').mkdir()
            for content, accepted in cases:
                with self.subTest(content=content):
                    (root / '.githooks/test').write_text(content)
                    result = subprocess.run(['bash', '-eu', '-c', script], cwd=root, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0 if accepted else 1, result.stderr)

    @unittest.skipUnless(shutil.which('go'), 'Go is needed to verify its effective settings')
    def test_go_default_passes_and_disabled_verification_fails(self):
        script = JOBS['gpg-signatures']['steps'][2]['run']
        with tempfile.TemporaryDirectory() as directory:
            for value, accepted in [(None, True), ('off', False)]:
                with self.subTest(value=value):
                    env = dict(os.environ, GOENV='off')
                    env.pop('GOSUMDB', None)
                    if value is not None:
                        env['GOSUMDB'] = value
                    result = subprocess.run(['bash', '-eu', '-c', script], cwd=directory, env=env,
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0 if accepted else 1, result.stderr)


def load_runner():
    spec = importlib.util.spec_from_file_location('run_tests', ROOT / 'scripts/run-tests.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ScriptTestShardTests(unittest.TestCase):
    """CI runs make test-scripts as N parallel slices: no suite may fall between them."""

    def listed(self, *args):
        # make reads the environment as variables: a CI slice's SHARD must not narrow the full list
        env = {k: v for k, v in os.environ.items()
               if k not in ('MAKEFLAGS', 'MFLAGS', 'MAKELEVEL', 'SHARD', 'SHARDS', 'TEST_LIST')}
        result = subprocess.run(['make', '-s', '--no-print-directory', 'test-scripts', 'TEST_LIST=1', *args], cwd=ROOT,
                                env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.splitlines()

    def test_slices_partition_every_command_list(self):
        shard = load_runner().shard
        commands = [f'python3 scripts/test-{n}.py' for n in range(25)] + ['bash x.sh', 'python3 scripts/test-config-parser.py']
        for count in range(1, 7):
            with self.subTest(count=count):
                slices = [shard(commands, index, count) for index in range(1, count + 1)]
                self.assertEqual(sorted(sum(slices, [])), sorted(commands))
                self.assertEqual(slices, [shard(commands, index, count) for index in range(1, count + 1)])

    def test_ci_slices_together_run_exactly_the_full_suite_list(self):
        job = JOBS['script-tests']
        shards = job['strategy']['matrix']['shard']
        step = next(s for s in job['steps'] if 'make test-scripts' in s.get('run', ''))
        count = int(step['env']['SHARDS'])
        self.assertEqual(shards, list(range(1, count + 1)), 'the matrix must list every slice 1..SHARDS')
        self.assertIn('script-tests', JOBS['all-checks-pass']['needs'])
        self.assertIn(f'/{count})', job['name'], 'the job name shows the slice count')
        full = self.listed()
        slices = [self.listed(f'SHARD={index}/{count}') for index in range(1, count + 1)]
        self.assertTrue(all(slices), 'every slice runs something')
        self.assertEqual(sorted(sum(slices, [])), sorted(full), 'slices must cover each command exactly once')


if __name__ == '__main__':
    unittest.main()
