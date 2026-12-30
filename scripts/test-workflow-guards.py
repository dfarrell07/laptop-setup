#!/usr/bin/env python3
"""Exercise CI hook-write detection and Go checksum defaults with real tools."""
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
JOBS = yaml.safe_load((ROOT / '.github/workflows/linting.yml').read_text())['jobs']


# Top-level paths that cannot change what the molecule scenarios converge, so a PR touching only them may skip molecule
# (test_every_file_a_scenario_reads_runs_it finds the few files under scripts/ that can)
MOLECULE_SKIPPABLE = {'.ansible-lint', '.claude', '.githooks', '.github', '.gitignore', '.gitleaks.toml',
                      '.markdownlint.yml', '.npmrc', '.yamllint', 'AGENTS.md', 'CLAUDE.md', 'LICENSE', 'Makefile',
                      'README.md', 'SECURITY.md', 'commitlint.config.js', 'docs', 'package-lock.json', 'package.json',
                      'chrome-bookmarks', 'local_bookmarks.yml.example', 'plans', 'pre-flight.yml', 'references', 'scripts',
                      'site.yml', 'test-var-override.sh'}


def step_run(job, name):
    return next(step['run'] for step in JOBS[job]['steps'] if step.get('name') == name)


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

    def test_ci_requires_the_canonical_vault_to_remain_a_stub(self):
        # Build fixtures outside the checkout so the checkout guard never sees them.
        script = next(step['run'] for job in JOBS.values() for step in job.get('steps', [])
                      if step.get('name') == 'Vault Encryption Check — Ensure vault files are encrypted')
        with tempfile.TemporaryDirectory(prefix='ci-vault-stub-') as directory:
            root = Path(directory)
            (root / 'secrets').mkdir()
            (root / 'scripts').mkdir()
            shutil.copy2(ROOT / 'scripts/verify-vault-stub.py', root / 'scripts/verify-vault-stub.py')
            shutil.copy2(ROOT / 'scripts/verify-vault-history.py', root / 'scripts/verify-vault-history.py')
            subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
            subprocess.run(['git', '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.test',
                            '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'fixture'], cwd=root, check=True)
            env = dict(os.environ, VAULT_HISTORY_BASE='', VAULT_HISTORY_HEAD='HEAD', RUNNER_TEMP=str(root))
            cases = [('vault_placeholder: "encrypt-me"\nvault_key: \'\'\n', True),
                     ('$ANSIBLE_VAULT;1.1;AES256\n6162\n', False),
                     ('vault_placeholder: "encrypt-me"\nvault_key: populated\n', False)]
            for content, accepted in cases:
                with self.subTest(accepted=accepted, content=content):
                    (root / 'secrets/vault.yml').write_text(content)
                    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', script], cwd=root, env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)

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

    def test_the_runner_hands_no_stdin_to_a_suite(self):
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/run-tests.py'), '--jobs', '1', 'test -z "$(cat)"'],
                                input='typed ahead', capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def filter_step(self):
        steps = yaml.safe_load((ROOT / '.github/workflows/molecule.yml').read_text())['jobs']['changes']['steps']
        return next(s for s in steps if s.get('id') == 'filter')

    def path_list(self, name):
        """The value of a *_PATHS list, as the Detect Changes step builds it."""
        lines = [line for line in self.filter_step()['run'].splitlines() if re.match(r'\s*[A-Z]+_PATHS\+?=', line)]
        return re.compile(subprocess.run(['bash', '-euc', '\n'.join(lines) + f'\nprintf %s "${name}"'], check=True,
                                         capture_output=True, text=True).stdout)

    def test_every_top_level_path_runs_molecule_or_is_listed_as_skippable(self):
        ansible = self.path_list('ANSIBLE_PATHS')
        tracked = subprocess.run(['git', 'ls-files'], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        tops = {}
        for path in tracked.splitlines():
            top, _, rest = path.partition('/')
            tops.setdefault(top, path if rest else top)  # a directory is probed through one of its files
        for top, probe in sorted(tops.items()):
            with self.subTest(path=top):
                runs = bool(ansible.search(probe))
                self.assertTrue(runs != (top in MOLECULE_SKIPPABLE),
                                f'{top}: ' + ('listed as skippable but runs molecule' if runs else
                                             'skips molecule: add it to ANSIBLE_PATHS or MOLECULE_SKIPPABLE'))

    def scenarios(self, paths, event='pull_request'):
        """Run the Detect Changes step as written, with git diff answering `paths`; the scenarios it starts."""
        step = self.filter_step()
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / 'git'
            fake.write_text('#!/bin/sh\nprintf "%s" "$FAKE_PATHS"\n')
            fake.chmod(0o755)
            output = Path(directory) / 'output'
            env = dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}', GITHUB_OUTPUT=str(output), LEGS=step['env']['LEGS'],
                       EVENT_NAME=event, BASE_SHA='b', HEAD_SHA='h', FAKE_PATHS='\n'.join(paths) + '\n')
            subprocess.run(['bash', '-e', '-c', step['run']], env=env, check=True, capture_output=True)
            outputs = dict(line.split('=', 1) for line in output.read_text().splitlines())
            self.assertEqual(set(outputs), {'legs'})
            return {leg['scenario'] for leg in json.loads(outputs['legs'])}

    @unittest.skipUnless(shutil.which('jq'), 'jq is not installed')
    def test_a_scenario_runs_only_for_a_path_it_reads(self):
        legs = json.loads(self.filter_step()['env']['LEGS'])
        every = {leg['scenario'] for leg in legs}
        # vm needs libvirt and runs on no hosted runner
        self.assertEqual(every, {p.parent.name for p in (ROOT / 'molecule').glob('*/molecule.yml')} - {'vm'})
        self.assertEqual({leg['scenario']: leg['gate'] for leg in legs if 'gate' in leg},
                         {'macos': 'macos', 'packages-binaries': 'packages'})
        gated = {'macos', 'packages-binaries'}
        cases = [(['docs/x.md'], set()),
                 (['plans/x.md'], set()),
                 (['Makefile', 'site.yml', 'pre-flight.yml'], set()),  # no scenario reads them
                 (['scripts/pr-land.py', 'scripts/run-tests.py', 'scripts/test-chrome.py'], set()),
                 (['scripts/not-smoke-test.sh', 'scripts/smoke-test.sh.md', 'docs/common/x'], set()),
                 (['molecule/fedora/converge.yml', 'scripts/test-chrome.py'], every - gated),
                 (['roles/redhat/tasks/main.yml', 'README.md'], every - gated),
                 (['roles/drive_sync/tasks/main.yml'], every - gated),  # no scenario converges it
                 (['roles/system/tasks/main.yml', 'Makefile'], every - gated),
                 (['molecule/macos/converge.yml'], every - {'packages-binaries'}),
                 (['roles/system/defaults/main.yml'], every - {'packages-binaries'}),
                 (['roles/common/files/agent-baseline.md'], every - gated),
                 (['roles/desktop/templates/sway-config.j2'], every - {'packages-binaries'}),
                 (['molecule/fedora/verify.yml', 'roles/dotfiles/templates/zshrc.j2'], every - {'packages-binaries'}),
                 (['molecule/packages-binaries/verify.yml'], every - {'macos'}),
                 (['roles/packages/defaults/main.yml'], every),
                 (['molecule/shared/verify-common.yml'], every),
                 (['scripts/smoke-test.sh'], every),
                 (['scripts/secret-vars.json'], every),  # parse-config.py reads it
                 (['.github/actions/ci-setup/action.yml'], every),
                 (['.github/workflows/molecule.yml'], every)]
        for paths, expected in cases:
            with self.subTest(paths=paths):
                self.assertEqual(self.scenarios(paths), expected)
        for event, expected in (('push', every - {'macos'}), ('schedule', every), ('workflow_dispatch', every)):
            with self.subTest(event=event):
                self.assertEqual(self.scenarios([], event=event), expected)

    @unittest.skipUnless(shutil.which('jq'), 'jq is not installed')
    def test_a_file_moved_out_of_the_macos_paths_still_runs_macos(self):
        # git pairs a rename and names only the new path: the filter must see the one that disappeared too
        step = self.filter_step()
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / 'repo'
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t',
                       GIT_AUTHOR_EMAIL='t@example.invalid', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid')

            def git(*args):
                return subprocess.run(['git', '-C', str(repo), *args], env=env, check=True, capture_output=True,
                                      text=True).stdout.strip()

            def commit(*parents):  # plumbing: no hook runs in this throwaway repository
                git('add', '-A')
                return git('commit-tree', git('write-tree'), '-m', 'fixture', *parents)

            old, new = repo / 'roles/desktop/templates/x.j2', repo / 'roles/drive_sync/files/x.j2'
            old.parent.mkdir(parents=True)
            new.parent.mkdir(parents=True)
            git('init', '-q')
            old.write_text('the same content on both sides\n' * 5)
            base = commit()
            old.rename(new)
            head = commit('-p', base)
            output = Path(directory) / 'output'
            env.update(EVENT_NAME='pull_request', LEGS=step['env']['LEGS'], BASE_SHA=base, HEAD_SHA=head, GITHUB_OUTPUT=str(output))
            subprocess.run(['bash', '-e', '-c', step['run']], cwd=repo, env=env, check=True, capture_output=True)
            self.assertIn('"macos"', output.read_text())

    def test_every_file_a_scenario_reads_runs_it(self):
        legs = json.loads(self.filter_step()['env']['LEGS'])
        for gate in ('ansible', 'macos', 'packages'):
            scenarios = [leg['scenario'] for leg in legs if leg.get('gate', 'ansible') == gate]
            with self.subTest(gate=gate):
                self.assertTrue(scenarios)
                self.check_reads(f'{gate.upper()}_PATHS', scenarios)

    def check_reads(self, paths, scenarios):
        """Every file `scenarios` read matches the list `paths`."""
        reads = self.path_list(paths)
        if paths == 'ANSIBLE_PATHS':  # it takes every role, so what any of them names counts
            roles = sorted(p.name for p in (ROOT / 'roles').iterdir() if p.is_dir())
        else:
            roles = [entry['role'] for name in scenarios
                     for entry in yaml.safe_load((ROOT / f'molecule/{name}/converge.yml').read_text())[0]['roles']]
        # Named by a file a scenario reads, without it reading them: messages, comments in a value, or a path only a
        # provisioned machine's own run uses. A new name fails until it joins the *_PATHS list or this one.
        mentioned = {'Makefile', 'site.yml', 'roles/repos_dnf/defaults/main.yml', 'scripts/machine-state.py',
                     'scripts/owner-todo.py', 'scripts/vault-pass.sh',
                     'scripts/rollout.py'}  # parse-config.py only reads the wrapper that runs it
        if paths == 'PACKAGES_PATHS':
            # install_brew.yml: macOS only, this scenario is Linux
            mentioned |= {'roles/common/tasks/launchd-agent.yml', 'roles/common/tasks/launchd-setup.yml'}
        # vault-shared.sh: the smoke test runs only `refresh-helper --check`, which reaches none of these
        unreached = {f'scripts/{name}' for name in (
            'agent-notes-init.py', 'vault-merge.py', 'vault-set-acli-token.py', 'vault-set-agent-notes.py', 'vault-set-drive-token.py',
            'vault-set-gh-review-token.py', 'vault-set-signing-key.py', 'vault-set-ssh-auth-keys.py', 'verify-ansible-args.sh',
            'yubikey-check.py')}
        tops = [f'molecule/{name}' for name in scenarios] + ['group_vars'] + [f'roles/{r}' for r in roles]
        sources = [ROOT / name for name in ('default.config.yml', 'ansible.cfg', '.github/actions/ci-setup/action.yml')]
        # Every script on the list is read too, so what it names must be on the list as well
        # but for what packages-binaries does not run: the smoke test and the config guard
        others = {'smoke-test.sh', 'vault-shared.sh', 'parse-config.py', 'verify-ansible-args.sh'}
        sources += [p for p in sorted((ROOT / 'scripts').iterdir()) if reads.search(f'scripts/{p.name}')
                    and not (paths == 'PACKAGES_PATHS' and p.name in others)]
        if paths != 'PACKAGES_PATHS':  # packages-binaries runs only the shared files it names
            tops += ['molecule/shared', 'common']
        for top in tops:
            own = [p for p in (ROOT / top).rglob('*') if p.is_file() and p.suffix not in ('.md', '.txt', '.pyc')]
            sources += own
            for path in own:
                self.assertRegex(str(path.relative_to(ROOT)), reads, 'a scenario reads it')
        # a repository path written out, and a script's neighbour named through its own folder
        named = re.compile(r'(?:scripts|roles|molecule|secrets|inventory|collections-dist|common|group_vars|\.github)'
                           r'/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*|\b(?:Makefile|site\.yml|pre-flight\.yml)\b')
        beside = re.compile(r'(?:\$\{?SCRIPT_DIR\}?|\$\(dirname "\$0"\)|\bLIB=scripts|\$\{BASH_SOURCE\[0\]%/\*\}[^/\s]*(?: && pwd -P\))?)'
                            r'/([A-Za-z0-9_.-]+\.(?:sh|py))')
        for path in sources:  # grows: a shared file that a source names is a source too
            if path.match('roles/claude/files/*posture*.json'):
                continue  # deny rules name the commands to refuse: no scenario reads what they name
            # Comments may name a test suite or another role; only code and data can make a scenario read a path
            text = '\n'.join(re.sub(r'(^|\s)#.*', '', line)
                             for line in path.read_text(encoding='utf-8', errors='replace').splitlines())
            if path == ROOT / 'group_vars/all/rollout.yml':
                # machine-state passes literal catalog paths to git diff. Only a template
                # in this field could make loading the vars read another file.
                registry = yaml.safe_load(text)
                for chunk in registry['rollout_catalog'].values():
                    for key in ('paths', 'user_paths'):
                        chunk[key] = [p for p in chunk.get(key, []) if '{{' in p or '{%' in p]
                text = yaml.safe_dump(registry)
            text = text.replace('../shared/', 'molecule/shared/')  # beside a scenario's own folder
            # another role, beside this one: {{ role_path }}/../x, role_path ~ '/../x' or ../../x from its tasks
            text = re.sub(r'''role_path(\s*\}\}|\s*[~+]\s*["'])/\.\./(?!\.\.)''', 'roles/', text)
            text = re.sub(rf"(?<![\w/.])\.\./\.\./(?=(?:{'|'.join(p.name for p in (ROOT / 'roles').iterdir())})/)", 'roles/', text)
            found = {m.group(0).rstrip('.') for m in named.finditer(text)}
            found |= {f'scripts/{name}' for name in beside.findall(text)}
            for name in sorted(found):
                if path.name == 'vault-shared.sh' and name in unreached:
                    continue
                if name.startswith(('molecule/shared/', 'common/')) and (ROOT / name).is_file() and ROOT / name not in sources:
                    sources.append(ROOT / name)
                if (ROOT / name).is_file() and not name.startswith('.github/') and name not in mentioned:
                    with self.subTest(source=str(path.relative_to(ROOT)), reference=name):
                        self.assertRegex(name, reads, f'a scenario names this file: add it to {paths}')
            # A role named bare: `role: x`, include_role/import_role `name: x`, a meta dependency `- x` or `[x, ...]`
            # (a `- x` elsewhere is a list entry such as a package name)
            if path.is_relative_to(ROOT / 'group_vars'):
                continue  # a vars file runs no role: a `name: claude` there is data
            item = r'|^\s*-\s*["\']?{0}["\']?\s*$' if 'meta' in path.parts else ''
            for role in sorted(p.name for p in (ROOT / 'roles').iterdir() if p.name not in roles):
                bare = (rf'(?m)(?:\b(?:role|name)\s*:\s*["\']?{role}["\']?\s*(?:$|[,}}])'
                        rf'{item.format(role)}|\bdependencies\s*:\s*\[[^\]]*\b{role}\b)')
                with self.subTest(source=str(path.relative_to(ROOT)), role=role):
                    self.assertNotRegex(text, bare, f'a scenario runs this role: add it to {paths}')

    def test_a_newer_push_cancels_the_run_before_it_but_no_scheduled_one(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/molecule.yml').read_text())
        self.assertIn('github.event_name', workflow['concurrency']['group'])  # else a push cancels the daily run
        self.assertEqual(workflow['concurrency']['cancel-in-progress'],
                         "${{ github.event_name == 'pull_request' || github.event_name == 'push' }}")
        # a run that a newer push cancelled must not open a "failed on main" issue
        self.assertTrue(workflow['jobs']['notify-failure']['if'].startswith('!cancelled() && failure() && '))

    @unittest.skipUnless(shutil.which('jq'), 'jq is not installed')
    def test_a_macos_job_that_never_got_a_runner_files_no_issue(self):
        step = next(step for step in yaml.safe_load((ROOT / '.github/workflows/molecule.yml').read_text())['jobs'][
            'notify-failure']['steps'] if step.get('name') == 'Create or update the failure issue')

        def job(name, conclusion, runner='GitHub Actions 1', steps=3):
            return {'name': name, 'conclusion': conclusion, 'runner_name': runner, 'steps': [{}] * steps}

        always = [job('Detect Changes', 'success'), job('All Molecule Checks Pass', 'failure'),
                  job('Create Issue on Failure', None)]
        starved = job('Molecule (macOS)', 'cancelled', None, 0)
        cases = [('starved', [starved], False),
                 ('starved on the last attempt', [starved], True),
                 ('starved on a push', [starved], True),
                 ('starved and a real failure', [starved, job('Molecule (Fedora)', 'failure')], True),
                 ('macOS ran and failed', [job('Molecule (macOS)', 'failure')], True),
                 ('macOS ran and hit its time limit', [job('Molecule (macOS)', 'cancelled')], True),
                 ('another job without a runner', [starved, job('Molecule (Fedora)', 'cancelled', None, 0)], True),
                 ('another job not reported yet', [starved, job('Molecule (Fedora)', None)], True),
                 ('the jobs cannot be read', None, True)]
        with tempfile.TemporaryDirectory(prefix='molecule-notify-') as directory:
            root = Path(directory)
            gh = root / 'gh'
            gh.write_text('#!/bin/sh\ncase "$1 $2" in\n'
                          "'issue list') ;;\n'issue create') echo filed >> \"$FILED\" ;;\n"
                          'api*) [ -f "$JOBS" ] || exit 1; jq -r "$4" "$JOBS" ;;\nesac\n')
            gh.chmod(0o755)
            for name, jobs, files in cases:
                with self.subTest(name):
                    fixture, filed = root / 'jobs.json', root / 'filed'
                    fixture.unlink(missing_ok=True)
                    filed.unlink(missing_ok=True)
                    if jobs is not None:
                        fixture.write_text(json.dumps({'jobs': always + jobs}))
                    env = dict(os.environ, PATH=f'{root}{os.pathsep}{os.environ["PATH"]}', JOBS=str(fixture), FILED=str(filed),
                               GH_REPO='o/r', EVENT_NAME='push' if 'push' in name else 'schedule', SHA='0' * 40,
                               GITHUB_RUN_ID='1', GITHUB_RUN_ATTEMPT='4' if 'last attempt' in name else '1', GITHUB_SERVER_URL='https://github.com', GITHUB_REPOSITORY='o/r')
                    result = subprocess.run(['bash', '-e', '-c', step['run']], env=env, capture_output=True, text=True,
                                            check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(filed.exists(), files, result.stdout + result.stderr)

    def test_repository_scripts_run_after_the_security_checks(self):
        """A step running a large repository script could rewrite $GITHUB_PATH or a downloaded tool for later steps."""
        commands = [step.get('run', '') for step in JOBS['repository-guards']['steps']]
        checks = ('scripts/verify-vault-history.py', 'gh api "repos/', 'gitleaks" git .', './zizmor .github/')
        last = max(next(i for i, command in enumerate(commands) if check in command) for check in checks)
        for invocation in ('make shellcheck', 'make test-poller', 'bash scripts/preflight.sh', 'bash scripts/smoke-test.sh'):
            self.assertTrue(any(invocation in c for c in commands[last + 1:]), invocation)
        for command in commands[:last + 1]:
            self.assertNotRegex(command, r'(?m)^[^#\n]*\b(?:make\s|bash scripts/(?:preflight|smoke-test)\.sh)')

    def test_hook_reads_and_documentation_are_allowed_but_writes_fail(self):
        script = step_run('repository-guards', 'Git Config Guards — Validate hook files for git config modifications')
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
        script = step_run('repository-guards', 'GPG Signature Verification — Validate Go module checksum database (GOSUMDB)')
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


class GalaxyLiveCheckTests(unittest.TestCase):
    """The live Galaxy comparison runs on a change to what it reads, and daily on main; every doubt keeps it on."""

    ZERO = '0' * 40
    GIT_ENV = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid',
                   GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid')
    # What the live comparison reads, and what changes how those files check out
    READ = ['collections-dist/community-general-13.5.0.tar.gz', 'collections-dist/SHA256SUMS', 'collections-dist/SHA256SUMS.asc',
            'collections-dist/PYTHON_MANIFEST.json', 'collections-dist/signing-key.asc', 'collections-dist/new-1.0.0.tar.gz',
            'requirements.yml', 'scripts/verify-collections-galaxy.sh', 'scripts/verify-collections-galaxy.sh.sha256',
            'scripts/verify-collections.sh', 'scripts/verify-collections.sh.sha256', 'scripts/verify-vendor-tarball.sh',
            'scripts/gen-collection-manifest.py', 'scripts/gpg-policy.sh', '.gpg-enforcement',
            'molecule/fedora/collections.yml', 'molecule/x/requirements.yml', '.gitattributes', 'roles/x/.gitattributes', '.gitmodules']
    NOT_READ = ['docs/x.md', 'README.md', 'SECURITY.md', 'Makefile', 'GNUmakefile', '.github/workflows/linting.yml',
                '.github/workflows/galaxy-live.yml', '.github/actions/ci-setup/action.yml', 'roles/system/tasks/main.yml', 'scripts/pr-land.py',
                'scripts/test-verify-collections-galaxy.py', 'scripts/verify-collection.txt', 'scripts/not-gpg-policy.sh',
                'molecule/fedora/converge.yml', 'molecule/fedora/deep/collections.yml', 'my-collections-dist/x', 'requirements.yml.bak', 'collections-dist-old/x']

    def step(self, name):
        return next(s for s in JOBS['repository-guards']['steps'] if s.get('name', '').startswith(name + ' — Verify'))

    def scope_step(self):
        return next(s for s in JOBS['repository-guards']['steps'] if s.get('id') == 'galaxy_scope')

    def repo(self, directory, base_files, head_files):
        """A throwaway repository with a base commit and a head commit; returns (repo path, base sha, head sha)."""
        repo = Path(directory) / 'repo'
        env = dict(os.environ, **self.GIT_ENV)

        def git(*args):
            return subprocess.run(['git', '-C', str(repo), *args], env=env, check=True, capture_output=True, text=True).stdout.strip()

        def commit(files, *parents):  # plumbing: no hook runs in this throwaway repository
            for path in repo.rglob('*'):
                if path.is_file() and '.git' not in path.relative_to(repo).parts:
                    path.unlink()
            for name, content in files.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(content)
            git('add', '-A')
            return git('commit-tree', git('write-tree'), '-m', 'fixture', *parents)

        repo.mkdir()
        git('init', '-q')
        base = commit(base_files)
        head = commit(head_files, '-p', base)
        git('update-ref', 'HEAD', head)
        return repo, base, head

    def scope(self, base_files, head_files, **kwargs):
        with tempfile.TemporaryDirectory() as directory:
            return self.run_scope(*self.repo(directory, base_files, head_files), **kwargs)

    def run_scope(self, repo, base_sha, head_sha, event='pull_request', base=None, head=None, path=None):
        """Run the scope step as written; its live output is empty if it wrote none."""
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'output'
            env = dict(os.environ, **self.GIT_ENV, EVENT_NAME=event, BASE_SHA=base_sha if base is None else base,
                       HEAD_SHA=head_sha if head is None else head, GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(Path(directory) / 'sum'))
            if path:
                env['PATH'] = path(directory) + os.pathsep + env['PATH']
            result = subprocess.run(['bash', '-e', '-c', self.scope_step()['run']], cwd=repo, env=env, capture_output=True, text=True)
            written = dict(line.split('=', 1) for line in output.read_text().splitlines()) if output.exists() else {}
            self.reason = written.get('reason', '')
            return written.get('live', ''), result

    def test_galaxy_read_paths(self):
        # Run the workflow's matcher on each name in one shell. The Git cases below cover diff handling.
        step = self.scope_step()['run']
        assignments = '\n'.join(line for line in step.splitlines() if line.startswith('READ'))
        match = next(line.split(' ||')[0] for line in step.splitlines() if 'grep -Eiq "$READ"' in line)
        script = assignments + '\nfor changed; do if ' + match + '; then echo yes; else echo no; fi; done'
        read = self.READ + ['Collections-Dist/x.tar.gz', 'COLLECTIONS-DIST/SHA256SUMS', 'Requirements.YML',
                            'Scripts/GPG-Policy.sh', 'collections-dist/dir name/é ü.tar.gz', 'collections-dist/"q"']
        result = subprocess.run(['bash', '-eu', '-c', script, '_', *read, *self.NOT_READ],
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), ['yes'] * len(read) + ['no'] * len(self.NOT_READ))

    def test_adding_or_deleting_a_read_file_runs_it(self):
        for path in self.READ[:1] + self.READ[6:7] + self.READ[-3:]:
            with self.subTest(path=path, change='added or deleted'):
                self.assertEqual(self.scope({'docs/a.md': 'a\n'}, {'docs/a.md': 'a\n', path: 'new\n'})[0], 'true')
                self.assertEqual(self.scope({'docs/a.md': 'a\n', path: 'old\n'}, {'docs/a.md': 'a\n'})[0], 'true')

    def test_a_grep_error_does_not_count_as_no_match(self):
        def broken_grep(directory):  # exits 2 as grep does on an error, only for the match against the read paths
            fake = Path(directory) / 'bin'
            fake.mkdir()
            (fake / 'grep').write_text('#!/bin/sh\n[ "$1" = -Eiq ] && exit 2\nexec /usr/bin/grep "$@"\n')
            (fake / 'grep').chmod(0o755)
            return str(fake)
        live, result = self.scope({'docs/a.md': 'a\n'}, {'docs/a.md': 'b\n'}, path=broken_grep)
        self.assertEqual(live, 'true', result.stderr)
        self.assertIn('could not be matched', self.reason)

    def test_a_change_to_other_files_skips_it_and_says_why(self):
        live, result = self.scope({'docs/a.md': 'a\n', 'docs/b.md': 'b\n'}, {'docs/a.md': 'a\n', 'docs/b.md': 'c\n', 'README.md': 'r\n'})
        self.assertEqual(live, 'false')
        self.assertIn('skipped', result.stdout + result.stderr)

    def test_one_read_file_among_many_others_runs_it(self):
        base = {f'docs/{n}.md': 'a\n' for n in range(30)}
        head = dict(base, **{f'docs/{n}.md': 'b\n' for n in range(30)}, **{'collections-dist/SHA256SUMS': 'x\n'})
        self.assertEqual(self.scope(base, head)[0], 'true')

    def test_a_file_moved_out_of_a_read_path_or_renamed_runs_it(self):
        body = 'the same content on both sides\n' * 8
        for src, dst in [('collections-dist/x.tar.gz', 'docs/x.tar.gz'), ('docs/x.tar.gz', 'collections-dist/x.tar.gz'),
                         ('scripts/verify-collections-galaxy.sh', 'scripts/old/verify.sh'), ('requirements.yml', 'docs/r.yml'),
                         ('scripts/gpg-policy.sh', 'docs/gpg-policy.sh')]:
            with self.subTest(src=src, dst=dst):
                self.assertEqual(self.scope({src: body}, {dst: body})[0], 'true')

    def test_path_spelling_does_not_hide_a_read_file(self):
        for path in ['collections-dist/a\nb', 'docs/a\ncollections-dist/b']:
            with self.subTest(path=path):
                self.assertEqual(self.scope({'docs/a.md': 'a\n'}, {'docs/a.md': 'a\n', path: 'x\n'})[0], 'true')

    def test_a_changed_symlink_in_place_of_a_read_directory_runs_it(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, base, head = self.repo(directory, {'collections-dist/SHA256SUMS': 'x\n', 'docs/a.md': 'a\n'}, {'docs/a.md': 'a\n'})
            env = dict(os.environ, **self.GIT_ENV)
            shutil.rmtree(repo / 'collections-dist', ignore_errors=True)
            (repo / 'collections-dist').symlink_to('docs')
            subprocess.run(['git', '-C', str(repo), 'add', '-A'], env=env, check=True)
            tree = subprocess.run(['git', '-C', str(repo), 'write-tree'], env=env, check=True, capture_output=True, text=True).stdout.strip()
            head = subprocess.run(['git', '-C', str(repo), 'commit-tree', tree, '-p', head, '-m', 'link'], env=env, check=True,
                                  capture_output=True, text=True).stdout.strip()
            output = Path(directory) / 'output'
            env.update(EVENT_NAME='pull_request', BASE_SHA=base, HEAD_SHA=head, GITHUB_OUTPUT=str(output))
            subprocess.run(['git', '-C', str(repo), 'checkout', '-q', head], env=env, check=True, capture_output=True)
            subprocess.run(['bash', '-e', '-c', self.scope_step()['run']], cwd=repo, env=env, check=True, capture_output=True)
            self.assertIn('live=true', output.read_text())

    def test_when_the_changed_files_cannot_be_determined_it_runs(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fixture = self.repo(directory.name, {'docs/a.md': 'a\n'}, {'docs/a.md': 'b\n'})
        for event in ('schedule', 'workflow_dispatch', 'merge_group', '', 'pull_request_target', 'push'):
            with self.subTest(event=event):
                self.assertEqual(self.run_scope(*fixture, event=event)[0], 'true')
        cases = {'no base': dict(base=''), 'zero base': dict(base=self.ZERO), 'unknown base': dict(base='1' * 40),
                 'not a sha': dict(base='main'), 'option as base': dict(base='--output=/dev/null'), 'short base': dict(base='abc123'),
                 'no head': dict(head=''), 'unknown head': dict(head='2' * 40), 'option as head': dict(head='-h'),
                 'an upper case sha': dict(base='A' * 40)}
        for label, kwargs in cases.items():
            with self.subTest(case=label):
                self.assertEqual(self.run_scope(*fixture, **kwargs)[0], 'true')

    def test_an_empty_diff_runs_it(self):
        # nothing to compare is not proof that nothing changed: an empty list from a base that differs is unexpected
        self.assertEqual(self.scope({'docs/a.md': 'a\n'}, {'docs/a.md': 'a\n'})[0], 'true')

    def test_the_check_step_reads_the_scope_output_only_as_the_word_false(self):
        step = self.step('Collections Integrity Check')
        self.assertEqual(step['env']['LIVE'], '${{ steps.galaxy_scope.outputs.live }}')
        self.assertEqual(step.get('if'), '${{ !cancelled() }}', 'the step must run whatever the scope step did')

    def integrity(self, live, galaxy_ok=True, local_ok=True, enforce_gpg=False):
        """Run the Collections Integrity step with stub scripts; (returncode, which scripts ran, output)."""
        step = self.step('Collections Integrity Check')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'scripts').mkdir()
            (root / 'collections-dist').mkdir()
            (root / 'collections-dist/signing-key.asc').write_text('a real key\n' if enforce_gpg else 'INVALID-STUB-KEY-PLACEHOLDER\n')
            for name, ok in (('verify-collections-galaxy.sh', galaxy_ok), ('verify-collections.sh', local_ok)):
                (root / 'scripts' / name).write_text(f'#!/bin/sh\necho {name} >> "$RAN"\nexit {0 if ok else 1}\n')
                (root / 'scripts' / name).chmod(0o755)
            (root / 'scripts/gpg-policy.sh').write_text('#!/bin/sh\necho %s\n' % ('enabled' if enforce_gpg else 'disabled'))
            (root / 'bin').mkdir()
            (root / 'bin/gpg').write_text('#!/bin/sh\necho gpg-import >> "$RAN"\n')
            (root / 'bin/gpg').chmod(0o755)
            (root / 'scripts/gpg-policy.sh').chmod(0o755)
            env = dict(os.environ, RAN=str(root / 'ran'), PATH=str(root / 'bin') + os.pathsep + os.environ['PATH'])
            env.pop('LIVE', None)
            for key, value in step.get('env', {}).items():
                env[key] = value if '${{' not in str(value) else ''
            if live is not None:
                env['LIVE'] = live
                env['LIVE_REASON'] = 'no read file changed'
            result = subprocess.run(['bash', '-e', '-c', step['run']], cwd=root, env=env, capture_output=True, text=True)
            ran = (root / 'ran').read_text().split() if (root / 'ran').exists() else []
            return result.returncode, ran, result.stdout + result.stderr

    def test_only_the_word_false_skips_the_live_comparison_and_the_local_check_always_runs(self):
        code, ran, out = self.integrity('false')
        self.assertEqual((code, ran), (0, ['verify-collections.sh']), out)
        self.assertIn('skipped', out)
        for live in ('true', '', 'False', 'FALSE', ' false', 'false ', 'no', '0', 'null', None):
            with self.subTest(live=live):
                code, ran, out = self.integrity(live)
                self.assertEqual((code, ran), (0, ['verify-collections.sh', 'verify-collections-galaxy.sh']), out)

    def test_an_enforced_signing_key_is_imported_before_the_local_check_reads_the_signature(self):
        # SKIP_GPG_VERIFY=1 makes verify-collections.sh only warn about a signature whose key is not in the keyring
        code, ran, out = self.integrity('true', enforce_gpg=True)
        self.assertEqual((code, ran), (0, ['gpg-import', 'verify-collections.sh', 'verify-collections-galaxy.sh']), out)

    def test_a_failing_local_check_does_not_stop_the_live_comparison(self):
        code, ran, out = self.integrity('true', local_ok=False)
        self.assertNotEqual(code, 0)
        self.assertEqual(ran, ['verify-collections.sh', 'verify-collections-galaxy.sh'], out)

    def test_a_failing_live_comparison_or_local_check_fails_the_step(self):
        self.assertNotEqual(self.integrity('true', galaxy_ok=False)[0], 0)
        self.assertNotEqual(self.integrity('true', local_ok=False)[0], 0)
        self.assertNotEqual(self.integrity('false', local_ok=False)[0], 0)
        self.assertEqual(self.integrity('false', galaxy_ok=False)[0], 0)  # not run, so its stub's exit is never reached

    def test_the_scope_step_precedes_the_check_and_runs_even_when_an_earlier_step_failed(self):
        names = [s.get('name', '') for s in JOBS['repository-guards']['steps']]
        scope = next(i for i, s in enumerate(JOBS['repository-guards']['steps']) if s.get('id') == 'galaxy_scope')
        self.assertEqual(scope, 1, 'right after the checkout: no script of the change may run before it')
        self.assertIn('actions/checkout', JOBS['repository-guards']['steps'][0]['uses'])
        check = next(i for i, n in enumerate(names) if n.startswith('Collections Integrity Check — Verify'))
        self.assertEqual(check, scope + 1, 'before any step that runs a script or the Makefile of the change')
        self.assertEqual(self.scope_step().get('if'), '${{ !cancelled() }}')
        self.assertEqual(JOBS['repository-guards']['steps'][0].get('with', {}).get('fetch-depth'), 0)  # the base commit is there

    def test_the_scope_step_takes_the_event_base_not_a_value_a_change_can_set(self):
        env = self.scope_step()['env']
        self.assertEqual(env['EVENT_NAME'], '${{ github.event_name }}')
        self.assertEqual(env['BASE_SHA'], '${{ github.event.pull_request.base.sha }}')
        self.assertEqual(env['HEAD_SHA'], '${{ github.event.pull_request.head.sha }}')

    def test_a_push_to_main_always_runs_the_live_comparison(self):
        # pending runs of rapid pushes are cancelled, so a push's own diff can miss an earlier push's archive change
        live, _ = self.scope({'docs/a.md': 'a\n'}, {'docs/a.md': 'b\n'}, event='push')
        self.assertEqual(live, 'true')

    def test_a_daily_run_on_main_compares_every_archive_and_files_an_issue(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/galaxy-live.yml').read_text())
        triggers = workflow.get('on', workflow.get(True))
        self.assertEqual(set(triggers), {'schedule', 'workflow_dispatch'})
        (cron,) = triggers['schedule']
        minute, hour, dom, month, dow = cron['cron'].split()
        self.assertTrue(minute.isdigit() and hour.isdigit() and (dom, month, dow) == ('*', '*', '*'), 'a fixed time, every day')
        self.assertEqual(workflow['permissions'], {'contents': 'read'})
        job = workflow['jobs']['galaxy-live']
        runs = [s.get('run', '') for s in job['steps']]
        self.assertIn('scripts/verify-collections-galaxy.sh', [r.strip() for r in runs])
        self.assertNotIn('if', job)
        self.assertFalse([s for s in job['steps'] if 'continue-on-error' in s or 'if' in s], 'no step may be skipped or tolerated')
        self.assertNotIn('continue-on-error', job)
        report = workflow['jobs']['report']
        self.assertEqual(report['needs'], 'galaxy-live')
        self.assertEqual(report['if'], 'failure()')
        self.assertEqual(report['permissions'], {'issues': 'write'})
        for step in job['steps']:
            if 'uses' in step:
                self.assertRegex(step['uses'], r'@[0-9a-f]{40}$')

    def test_a_pull_request_leaves_out_the_galaxy_site_from_the_link_check_and_the_weekly_run_does_not(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/links.yml').read_text())
        step = next(s for s in workflow['jobs']['links']['steps'] if s.get('name') == 'Check links')
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'lychee').write_text('#!/bin/sh\nprintf "%s\\n" "$@" > args\n')
            Path(directory, 'lychee').chmod(0o755)
            seen = {}
            for event in ('pull_request', 'schedule', 'workflow_dispatch'):
                env = dict(os.environ, EVENT_NAME=event)
                subprocess.run(['bash', '-e', '-c', step['run']], cwd=directory, env=env, check=True, capture_output=True)
                seen[event] = Path(directory, 'args').read_text().splitlines()
        exclude = '^https://galaxy\\.ansible\\.com(/|$)'
        self.assertIn(exclude, seen['pull_request'])
        self.assertNotIn(exclude, seen['schedule'])
        self.assertNotIn(exclude, seen['workflow_dispatch'])
        self.assertEqual(sum('galaxy' in a for a in seen['pull_request']), 1)
        for args in seen.values():
            self.assertIn('registry\\.redhat\\.io', args)
            self.assertEqual(args[-1], '**/*.md')
            self.assertIn('100..=103,200..=299,429', args)  # no 5xx is accepted anywhere
        self.assertEqual(step['env']['EVENT_NAME'], '${{ github.event_name }}')


class AggregatorTests(unittest.TestCase):
    """Branch protection requires only the aggregators, so each must fail unless every check it stands for passed."""

    WORKFLOWS = {'linting.yml': 'all-checks-pass', 'molecule.yml': 'all-molecule-pass'}

    def verdict(self, script, results):
        needs = json.dumps({job: {'result': result, 'outputs': {}} for job, result in results.items()})
        return subprocess.run(['bash', '-e', '-c', script], env=dict(os.environ, NEEDS=needs),
                              capture_output=True, text=True).returncode == 0

    def test_aggregators_pass_only_when_every_needed_job_succeeded(self):
        for workflow, key in self.WORKFLOWS.items():
            jobs = yaml.safe_load((ROOT / '.github/workflows' / workflow).read_text())['jobs']
            aggregator = jobs[key]
            script = aggregator['steps'][-1]['run']
            needs = aggregator['needs']
            with self.subTest(workflow=workflow):
                self.assertEqual(aggregator.get('if'), '${{ !cancelled() }}',
                                 'it must report when a needed job fails, and hold no runner in a cancelled run')
                # Every job except the aggregator and what runs after it is needed, so no check can drop out of the gate
                after = {job for job, value in jobs.items() if key in (value.get('needs') or [])}
                self.assertEqual(set(needs), set(jobs) - {key} - after)
                # A needed job with an `if:` would be skipped, which the aggregator rejects but for the case tested below
                self.assertEqual({job: jobs[job]['if'] for job in needs if 'if' in jobs[job]},
                                 {'molecule': "needs.changes.outputs.legs != '[]'"} if workflow == 'molecule.yml' else {})
                self.assertTrue(self.verdict(script, dict.fromkeys(needs, 'success')))
                self.assertFalse(self.verdict(script, {}))
            for job in needs:
                for result in ('failure', 'cancelled', 'skipped'):
                    with self.subTest(workflow=workflow, job=job, result=result):
                        self.assertFalse(self.verdict(script, dict(dict.fromkeys(needs, 'success'), **{job: result})))

    def test_skipped_scenarios_pass_only_when_the_changed_paths_reach_none(self):
        script = yaml.safe_load((ROOT / '.github/workflows/molecule.yml').read_text())['jobs']['all-molecule-pass']['steps'][-1]['run']
        cases = [('success', '[]', 'skipped', True), ('success', '[]', 'failure', False), ('success', '[]', 'cancelled', False),
                 ('success', '[{"scenario": "debian"}]', 'skipped', False), ('success', '', 'skipped', False),
                 ('success', None, 'skipped', False), ('failure', '[]', 'skipped', False), ('cancelled', '[]', 'skipped', False),
                 ('skipped', '[]', 'skipped', False)]
        for changes, legs, molecule, passes in cases:
            with self.subTest(changes=changes, legs=legs, molecule=molecule):
                needs = {'changes': {'result': changes, 'outputs': {} if legs is None else {'legs': legs}},
                         'molecule': {'result': molecule, 'outputs': {}}}
                result = subprocess.run(['bash', '-e', '-c', script], env=dict(os.environ, NEEDS=json.dumps(needs)),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, passes, result.stdout + result.stderr)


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

    def test_discovery_uses_tracked_suites_and_excludes_the_separate_scanner_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
            (root / 'scripts').mkdir()
            for name in ('z', 'a', 'gitleaks-config'):
                (root / f'scripts/test-{name}.py').touch()
            subprocess.run(['git', 'add', 'scripts'], cwd=root, check=True)
            (root / 'scripts/test-untracked.py').touch()
            result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/run-tests.py'), '--discover', '--list',
                                     '--', 'bash x.sh'], cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ['.venv/bin/python3 -I scripts/test-a.py',
                                                          '.venv/bin/python3 -I scripts/test-z.py', 'bash x.sh'])

    def test_split_discovery_uses_the_same_interpreter_flags_and_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            suite = Path(directory) / 'test-isolated.py'
            suite.write_text('import os, sys, unittest\n'
                             'class Case(unittest.TestCase):\n'
                             '    def test_ok(self): pass\n'
                             '    if sys.flags.isolated and os.environ.get("ANSIBLE_VAULT_PASSWORD_FILE", "").endswith("vault-pass-ci.sh"):\n'
                             '        def test_failure(self): self.fail()\n'
                             'if __name__ == "__main__": unittest.main()\n')
            result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/run-tests.py'), '--split', suite.name,
                                     '--', f'{sys.executable} -I {suite}'], env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=''),
                                    capture_output=True, text=True)
            self.assertIn('1/2 passed', result.stdout)
            self.assertEqual(result.returncode, 1)

    def test_a_missing_tool_fails_the_agent_suites_in_ci_instead_of_skipping_them(self):
        """run-tests.py counts a suite whose tests were all skipped as passed: without ssh-keygen or tmux on the runner, every
        signature, snapshot and start test would drop out of a green CI run."""
        for name, gate in (('test-agent-swarm.py', 'SSH_KEYGEN'), ('test-agentd.py', 'TMUX'), ('test-agent-start.py', 'TMUX')):
            line = re.search(rf'^{gate} = .*$', (ROOT / 'scripts' / name).read_text(), re.M).group()
            for ci in ('true', ''):
                scope = {'shutil': mock.Mock(which=lambda _tool: None), 'os': mock.Mock(environ={'CI': ci})}
                exec(line, scope)  # noqa: S102 (one assignment of a suite of ours)
                self.assertEqual(bool(scope[gate]), bool(ci), f'{name}: {line}')
        for name in ('test-agent-swarm.py', 'test-delegate-cron.py'):  # the touch flag tests sign with the cryptography package
            source = (ROOT / 'scripts' / name).read_text()
            self.assertRegex(source, r"except ImportError:.*\n    if os.environ.get\('CI'\):\n        raise\n    Ed25519PrivateKey = None", name)

    def test_shard_and_listing_come_only_from_the_command_line(self):
        """A SHARD or TEST_LIST left in the environment must not turn make gate into one slice or a mere listing."""
        env = {k: v for k, v in os.environ.items() if k not in ('MAKEFLAGS', 'MFLAGS', 'MAKELEVEL')}
        env['LAPTOP_SETUP_HEAVY_JOB'] = str(os.getpid())  # two no-op suites: no queueing behind a gate (scripts/machine-lock.py)
        suites = "TEST_SCRIPTS='true' 'bash -c true'"
        for name, value in [('TEST_LIST', '1'), ('SHARD', '2/2')]:
            with self.subTest(variable=name):
                result = subprocess.run(['make', '-s', '--no-print-directory', 'test-scripts', suites], cwd=ROOT,
                                        env=dict(env, **{name: value}), capture_output=True, text=True, timeout=300)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('2/2 passed', result.stdout, 'both suites ran, not a listing or a slice')
        self.assertEqual(self.listed(suites, 'SHARD=2/2'), ['bash -c true'])

    def test_slices_partition_every_command_list(self):
        shard = load_runner().shard
        commands = [f'python3 scripts/test-{n}.py' for n in range(25)] + ['bash x.sh', 'python3 scripts/test-config-parser.py']
        for count in range(1, 7):
            with self.subTest(count=count):
                slices = [shard(commands, index, count) for index in range(1, count + 1)]
                self.assertEqual(sorted(sum(slices, [])), sorted(commands))
                self.assertEqual(slices, [shard(commands, index, count) for index in range(1, count + 1)])

    def test_split_names_inherited_tests_and_keeps_a_shared_fixture_in_one_command(self):
        with tempfile.TemporaryDirectory() as directory:
            suite = Path(directory) / 'test-x.py'
            body = ('import unittest\n'
                    'class Base(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n'
                    'class Child(Base):\n    pass\n'
                    'class Shared(Base):\n    @classmethod\n    def setUpClass(cls): pass\n'
                    'class SharedToo(Shared):\n    def test_c(self): pass\n')
            command = f'{sys.executable} -I {suite}'
            split = load_runner().split
            suite.write_text(body)
            self.assertEqual(split(command), [f'{command} {unit}' for unit in (
                'Base.test_a', 'Base.test_b', 'Child.test_a', 'Child.test_b', 'Shared', 'SharedToo')])
            for whole in (body + 'def setUpModule(): pass\n', body + 'Child = type("Hidden", (Base,), {})\n', body + 'raise SystemExit(1)\n', ''):
                with self.subTest(suite=whole[-30:]):
                    suite.write_text(whole)
                    self.assertEqual(split(command), [command], 'a suite it cannot list runs whole')

    def test_every_suite_marked_to_split_really_splits(self):
        """The fallback to one command is silent: two of these suites ran whole while listed here."""
        names = re.search(r'(?m)^TEST_SPLIT := ((?:.*\\\n)*.*)', (ROOT / 'Makefile').read_text())[1].replace('\\', '').split()
        self.assertGreater(len(names), 10)
        listed = self.listed()
        for name in names:
            with self.subTest(suite=name):
                commands = [command for command in listed if f'scripts/{name}' in command]
                self.assertTrue(commands)
                self.assertEqual([command for command in commands if command.endswith(name)], [])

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


class TestNameTests(unittest.TestCase):
    def test_no_test_class_defines_a_method_name_twice(self):
        """The second def replaces the first: the first test never runs, and what it guarded stays unguarded without a failure."""
        import ast
        import collections
        repeated = []
        for path in sorted((ROOT / 'scripts').glob('test-*.py')):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ClassDef):
                    names = collections.Counter(f.name for f in node.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)))
                    repeated += ['%s %s.%s' % (path.name, node.name, name) for name, count in names.items() if count > 1]
        self.assertEqual(repeated, [])


if __name__ == '__main__':
    unittest.main()
