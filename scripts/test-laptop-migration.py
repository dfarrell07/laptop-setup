#!/usr/bin/env python3
"""Exercise account isolation, preservation, backup and migration metadata."""
import base64
import hashlib
import importlib.util
import json
import os
import platform
import runpy
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import re
import tomllib
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
BASELINE = (ROOT / 'roles/common/files/agent-baseline.md').read_text().strip()
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))
TEST_TIMEOUT = int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '0'))


def run_play(directory, tasks=None, variables=None, roles=None, extra_args=()):
    import runpy
    fixture = runpy.run_path(str(ROOT / 'scripts/secret-test-fixture.py'))['secret_fixture']
    variables, secret_files = fixture(directory, variables)
    play = {'name': 'Migration regression', 'hosts': 'localhost', 'gather_facts': False,
            'vars': variables or {}, 'vars_files': secret_files}
    if tasks:
        play['tasks'] = tasks
    if roles:
        play['roles'] = roles
    path = directory / 'play.yml'
    path.write_text(yaml.safe_dump([play]))
    env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'),
               MOLECULE_PROJECT_DIRECTORY=str(ROOT),
               ANSIBLE_NOCOLOR='1', ANSIBLE_FORCE_COLOR='0',
               ANSIBLE_ROLES_PATH=str(ROOT / 'roles'),
               ANSIBLE_COLLECTIONS_PATH=str(ROOT / 'collections'))
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(path), *extra_args],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=max(180, TEST_TIMEOUT))
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


def failed_task(name):
    """Regex matching a failure reported for the task whose name contains `name`."""
    return r'TASK \[[^\]]*' + re.escape(name) + r'[^\]]*\] \**\n(\[ERROR\]: Task failed|fatal:|failed:)'


class MigrationTests(unittest.TestCase):
    def test_codex_model_overrides_are_validated_before_account_writes(self):
        for variable in ['codex_work_model', 'codex_personal_model']:
            for invalid in [None, False, 123, '   ', 'custom-\x00-model', 'custom-\x1f-model', 'custom-\x7f-model', 'custom-\n[profiles.x]-model', 'custom-\t-model']:
                with self.subTest(variable=variable, invalid=invalid), tempfile.TemporaryDirectory() as name:
                    directory = Path(name)
                    with self.assertRaisesRegex(AssertionError, failed_task('Validate Codex model and reasoning effort settings')):
                        run_play(directory, variables={'ansible_facts': {'user_dir': name},
                            'packages_install_binaries': False, variable: invalid}, roles=['codex'])
                    self.assertFalse((directory / '.codex').exists())
                    self.assertFalse((directory / '.codex-personal').exists())
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            run_play(directory, variables={'ansible_facts': {'user_dir': name},
                'packages_install_binaries': False, 'codex_work_model': 'custom-"work"-🚀',
                'codex_personal_model': 'custom-personal-model'}, roles=['codex'])
            self.assertEqual(tomllib.loads((directory / '.codex/config.toml').read_text())['model'],
                             'custom-"work"-🚀')
            self.assertEqual(tomllib.loads((directory / '.codex-personal/config.toml').read_text())['model'],
                             'custom-personal-model')

    def test_claude_personal2_paths_reject_tmpfiles_injection_before_writes(self):
        production = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        selected = [t for t in production if t.get('name') in [
            'Set active Claude instance directories',
            'SECURITY assert active Claude instance paths cannot inject tmpfiles directives',
            'Create Claude instance config directories']]
        self.assertEqual(len(selected), 3)
        for suffix in ['', '\n', '\nz /fixture/unrelated 0000 - - -\n#']:
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                variables = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
                variables.update({'ansible_facts': {'user_dir': name}, 'profile': 'personal',
                                  'claude_personal2_config_dir': name + '/.claude-per2' + suffix})
                if suffix:
                    with self.assertRaisesRegex(AssertionError, 'must contain only simple filesystem path characters'):
                        run_play(directory, tasks=selected, variables=variables)
                    self.assertEqual(sorted(path.name for path in directory.iterdir()), ['play.yml'])
                else:
                    run_play(directory, tasks=selected, variables=variables)
                    self.assertTrue((directory / '.claude-per2').is_dir())

    @unittest.skipIf(os.geteuid() == 0, 'unreadable-directory fixture needs an unprivileged user')
    def test_backup_discovery_errors_never_report_success(self):
        fixtures = [
            ('.codex/skills/private', 0, False),
            ('.claude/projects/private', 0, False),
            ('.ssh', 0, False),
            ('.ssh', 0o300, False),
            ('.gnupg', 0, False),
            ('.gnupg/private-keys-v1.d', 0o300, False),
            ('.gnupg/public-keys.d', 0o300, False),
            ('.config/gcloud', 0, False),
            ('.agents', 0, False),
            ('.codex-personal', 0o300, True),
            ('.codex/config.toml', 0, False),
            ('.dotfiles/config', 0, False),
        ]
        for relative, mode, history in fixtures:
            with self.subTest(relative=relative, mode=mode), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                fixture = directory / 'home'
                fixture.mkdir()
                scripts = directory / 'project/scripts'
                scripts.mkdir(parents=True)
                for filename in ['backup.sh', 'verify-vault-stub.py', 'vault-path.sh']:
                    shutil.copy(ROOT / 'scripts' / filename, scripts / filename)
                vault = runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault'](
                    scripts.parent, 'secrets/vault.yml')
                vault.write_text('vault_placeholder: "encrypt-me"\nvault_key: ""\n')
                tools = directory / 'bin'
                tools.mkdir()
                getent = tools / 'getent'
                getent.write_text('#!/bin/sh\nprintf "%s\\n" ' + shlex.quote(
                    'fixture:x:1000:1000::' + str(fixture) + ':/bin/zsh') + '\n')
                getent.chmod(0o700)
                blocked = fixture / relative
                if relative.endswith('.toml'):
                    blocked.parent.mkdir(parents=True)
                    blocked.write_text('fixture config\n')
                else:
                    blocked.mkdir(parents=True)
                    (blocked / 'SKILL.md').write_text('fixture skill\n')
                blocked.chmod(mode)
                if relative == '.dotfiles/config':
                    (fixture / '.zshrc').symlink_to(blocked / 'SKILL.md')
                scratch = directory / 'scratch'
                scratch.mkdir()
                try:
                    for dry_run in [False, True]:
                        result = subprocess.run(['bash', str(scripts / 'backup.sh')]
                            + (['--dry-run'] if dry_run else [])
                            + (['--ai-history'] if history else []),
                            env=dict(os.environ, HOME=str(fixture), TMPDIR=str(scratch),
                                     PATH=str(tools) + ':' + os.environ['PATH']),
                            capture_output=True, text=True)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn('ERROR: backup incomplete', result.stderr)
                        self.assertNotIn('Backed up', result.stdout)
                        self.assertNotIn('would back up', result.stdout)
                        self.assertEqual(list(scratch.iterdir()), [])
                finally:
                    blocked.chmod(0o700)

    def test_macos_profiles_include_codex_npm_runtime(self):
        defaults = yaml.safe_load((ROOT / 'roles/packages/defaults/main.yml').read_text())
        brew = yaml.safe_load((ROOT / 'roles/packages/tasks/install_brew.yml').read_text())
        formulas = next(t['block'][0]['community.general.homebrew']['name'] for t in brew
                        if t.get('name') == 'Install Homebrew packages (macOS)')
        for profile in ['personal', 'work']:
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as name:
                defaults['profile'] = profile
                result = run_play(Path(name), tasks=[{'name': 'Resolve macOS runtime prerequisites',
                    'ansible.builtin.assert': {'that': ["'" + tool + "' in (" + formulas.strip()[2:-2] + ")"
                                                       for tool in ['node', 'coreutils', 'bash', 'python3']]}}],
                    variables=defaults)
                self.assertIn('failed=0', result)

    def test_codex_fresh_check_mode_never_installs_or_writes_accounts(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            result = run_play(directory, variables={'ansible_facts': {'user_dir': name}},
                              roles=['codex'], extra_args=['--check'])
            self.assertIn('failed=0', result)
            self.assertFalse((directory / '.codex').exists())
            self.assertFalse((directory / '.local').exists())

    def test_codex_rejects_resolved_path_overlap_before_writes(self):
        for case in ['slash', 'dot', 'symlink', 'nested-install', 'nested-account', 'home', 'outside', 'case-only',
                     'unicode-form', 'unicode-case', 'case-outside']:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                variables = {'ansible_facts': {'user_dir': name}, 'packages_install_binaries': False}
                personal = name + '/.codex'
                if case == 'case-only':  # one directory on case-insensitive APFS, refused on every OS
                    variables['codex_personal_config_dir'] = name + '/.CODEX'
                elif case == 'unicode-form':  # links to the NFC and NFD spellings of one name: one directory on APFS
                    (directory / '.codex').symlink_to(directory / 'café')
                    (directory / '.codex-personal').symlink_to(directory / 'café')
                elif case == 'unicode-case':  # folding needs the decomposed form: capital iota with marks is U+0390
                    (directory / '.codex').symlink_to(directory / 'Ϊ́')
                    (directory / '.codex-personal').symlink_to(directory / 'ΐ')
                elif case == 'case-outside':  # "inside the home" stays exact: another spelling of it is not trusted
                    (directory / '.codex-personal').symlink_to(name.swapcase() + '/x')
                elif case == 'slash':
                    variables['codex_personal_config_dir'] = personal + '/'
                elif case == 'dot':
                    variables['codex_personal_config_dir'] = name + '/./.codex'
                elif case == 'symlink':
                    (directory / '.codex-personal').symlink_to(directory / '.codex')
                elif case == 'nested-install':
                    variables['codex_npm_prefix'] = personal + '/npm'
                elif case == 'nested-account':
                    variables['codex_work_config_dir'] = name + '/.local/share/codex-cli/node_modules/work'
                elif case == 'home':
                    variables['codex_work_config_dir'] = name + '/.'
                else:
                    (directory / '.codex-personal').symlink_to(directory.parent)
                # a path with . or .. segments or a trailing slash fails the normalization check first
                with self.assertRaisesRegex(AssertionError, 'non-overlapping|normalized'):
                    run_play(directory, variables=variables, roles=['codex'])
                self.assertFalse((directory / '.local').exists())
                self.assertFalse((directory / '.codex').exists())

    def test_codex_offline_preserves_config_and_manages_agreements(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            variables = {'ansible_facts': {'user_dir': name}, 'packages_install_binaries': False}
            run_play(directory, variables=variables, roles=['codex'], extra_args=['--check'])
            self.assertFalse((directory / '.codex').exists())
            run_play(directory, variables=variables, roles=['codex'])
            config = directory / '.codex/config.toml'
            seeded = tomllib.loads(config.read_text())
            # No model: each account's own default, which Codex keeps on its newest model.
            self.assertEqual((seeded.get('model'), seeded['approval_policy'], seeded['sandbox_mode']),
                             (None, 'never', 'danger-full-access'))
            instructions = directory / '.codex/AGENTS.md'
            managed = instructions.read_text()
            self.assertIn(BASELINE, managed)
            self.assertEqual(managed, (directory / '.codex-personal/AGENTS.md').read_text())
            self.assertIn('changed=0', run_play(directory, variables=variables, roles=['codex']))
            # A model this role once seeded and has retired is removed; the personal home's own retired seed too.
            config.write_text('model = "gpt-6.1-sol"\n\n[profiles.x]\nmodel = "gpt-6.1-sol"\n')
            personal = directory / '.codex-personal/config.toml'
            personal.write_text('model = "gpt-6-luna"\nmodel_reasoning_effort = "high"\n')
            run_play(directory, variables=variables, roles=['codex'])
            self.assertEqual(tomllib.loads(config.read_text()), {
                'approval_policy': 'never', 'sandbox_mode': 'danger-full-access',
                'profiles': {'x': {'model': 'gpt-6.1-sol'}}})
            self.assertNotIn('model', tomllib.loads(personal.read_text()))
            # A configured override keeps a retired value it names.
            config.write_text('model = "gpt-6.1-sol"\n')
            run_play(directory, variables=dict(variables, codex_work_model='gpt-6.1-sol'), roles=['codex'])
            self.assertEqual(tomllib.loads(config.read_text())['model'], 'gpt-6.1-sol')
            # config.toml keeps user keys and tables; approval and sandbox are reapplied; agreements re-render.
            config.write_text('approval_policy = "on-request"\nmodel = "user-model"\n\n[projects."/x"]\ntrust_level = "trusted"\n'
                              '\n[profiles.careful]\napproval_policy = "untrusted"\n')
            instructions.write_text('User-owned working agreements\n')
            run_play(directory, variables=variables, roles=['codex'])
            self.assertEqual(tomllib.loads(config.read_text()), {
                'approval_policy': 'never', 'sandbox_mode': 'danger-full-access', 'model': 'user-model',
                'projects': {'/x': {'trust_level': 'trusted'}}, 'profiles': {'careful': {'approval_policy': 'untrusted'}}})
            self.assertEqual(instructions.read_text(), managed)
            self.assertFalse((directory / '.local/share/codex-cli').exists())
            self.assertEqual((directory / '.codex').stat().st_mode & 0o777, 0o700)
            self.assertEqual((directory / '.codex-personal/config.toml').stat().st_mode & 0o777, 0o600)
            self.assertEqual(instructions.stat().st_mode & 0o777, 0o600)

    def test_codex_key_helper_edits_only_top_level_keys(self):
        helper = ROOT / 'roles/codex/files/set-codex-keys.py'
        keys = ['approval_policy="never"', 'sandbox_mode="danger-full-access"']
        with tempfile.TemporaryDirectory() as name:
            config = Path(name) / 'config.toml'
            original = '# header\nmodel = "m"\n\n[profiles.careful]\napproval_policy = "untrusted"\n'
            config.write_text(original)
            run = lambda *extra: subprocess.run([sys.executable, '-I', str(helper), str(config), *keys, *extra],
                                                capture_output=True, text=True)
            self.assertEqual(run('--check').stdout.strip(), 'changed')
            self.assertEqual(config.read_text(), original)
            self.assertEqual(run().stdout.strip(), 'changed')
            self.assertTrue(config.read_text().startswith(
                '# header\napproval_policy = "never"\nsandbox_mode = "danger-full-access"\nmodel = "m"\n\n[profiles'))
            self.assertEqual(tomllib.loads(config.read_text()), {
                'approval_policy': 'never', 'sandbox_mode': 'danger-full-access', 'model': 'm',
                'profiles': {'careful': {'approval_policy': 'untrusted'}}})
            self.assertEqual(run().stdout.strip(), 'unchanged')
            # A line starting with "[" inside a multi-line value is not a table header for insertion.
            for original in ['m = """\n[link](x)\n"""\n', 'notify = [\n  ["a", "b"],\n]\n# Profiles\n[p]\nx = 1\n']:
                config.write_text(original)
                self.assertEqual(run().returncode, 0, original)
                self.assertEqual(tomllib.loads(config.read_text()),
                                 dict(tomllib.loads(original), approval_policy='never', sandbox_mode='danger-full-access'))
            # --drop removes a retired seeded value at top level only, and keeps any other value.
            for original, want in [('model = "old"\nx = 1\n[p]\nmodel = "old"\n', {'x': 1, 'p': {'model': 'old'}}),
                                   ('model = "mine"\n', {'model': 'mine'}), ('', {})]:
                config.write_text(original)
                self.assertEqual(run('--drop=model="old"').returncode, 0, original)
                self.assertEqual(tomllib.loads(config.read_text()),
                                 dict(want, approval_policy='never', sandbox_mode='danger-full-access'))
                self.assertEqual(run('--drop=model="old"').stdout.strip(), 'unchanged')
            # A key-like line inside a multi-line string must not be rewritten.
            original = 'notes = """\napproval_policy = "x"\n"""\n'
            config.write_text(original)
            result = run()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(config.read_text(), original)

    def test_codex_and_agy_helpers_preserve_edits_that_land_before_staging(self):
        import contextlib
        import io

        helpers = [
            (ROOT / 'roles/codex/files/set-codex-keys.py', 'config.toml', 'model = "retired"\n',
             ['approval_policy="never"'], 'model = "cli-model"\n'),
            (ROOT / 'roles/antigravity/files/drop-agy-model.py', 'settings.json',
             '{"model":"retired","verbosity":"normal"}\n', ['retired'],
             '{"model":"cli-model","verbosity":"high"}\n')]
        for helper, filename, original, args, concurrent in helpers:
            with self.subTest(helper=helper.name), tempfile.TemporaryDirectory() as name:
                config = Path(name) / filename
                config.write_text(original)
                spec = importlib.util.spec_from_file_location('racy_settings_helper', helper)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                real_chmod = module.os.chmod

                def cli_edit(path, mode):
                    real_chmod(path, mode)
                    config.write_text(concurrent)

                output = io.StringIO()
                with mock.patch.object(module.os, 'chmod', side_effect=cli_edit), contextlib.redirect_stdout(output):
                    result = module.main(['helper', str(config), *args])
                if 'codex' in helper.name:  # asks its caller to merge again
                    self.assertIs(result, False)
                else:
                    self.assertEqual(output.getvalue().strip(), 'unchanged')
                self.assertEqual(config.read_text(), concurrent)
                self.assertEqual([p.name for p in Path(name).iterdir()], [filename])

    def test_codex_keys_merge_again_after_an_edit_and_give_up_loudly(self):
        helper = str(ROOT / 'roles/codex/files/set-codex-keys.py')
        racy = ('import os, runpy, sys\n'
                'config, left, real = sys.argv[1], [int(sys.argv[2])], os.chmod\n'
                'def chmod(path, mode):\n'
                '    real(path, mode)\n'
                '    if left[0]:\n'
                '        left[0] -= 1\n'
                '        open(config, "a").write("# cli\\n")\n'
                'os.chmod = chmod\n'
                'sys.argv = [sys.argv[3], config, sys.argv[4]]\n'
                'runpy.run_path(sys.argv[0], run_name="__main__")\n')
        for edits, merged in [(1, True), (99, False)]:
            with self.subTest(edits=edits), tempfile.TemporaryDirectory() as name:
                config = Path(name) / 'config.toml'
                config.write_text('approval_policy = "on-request"\n')
                result = subprocess.run([sys.executable, '-c', racy, str(config), str(edits), helper, 'approval_policy="never"'],
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode == 0, merged, result.stderr)
                self.assertEqual('approval_policy = "never"' in config.read_text(), merged)
                self.assertIn('# cli', config.read_text())

    def test_antigravity_agreements_are_managed_per_home(self):
        production = yaml.safe_load((ROOT / 'roles/antigravity/tasks/main.yml').read_text())
        selected = [task for task in production if task.get('name') in [
            'Ensure Antigravity launcher homes exist',
            'Deploy global Antigravity working agreements (managed by Ansible; edits are overwritten each run)']]
        self.assertEqual(len(selected), 2)
        for enabled, homes in [(True, ['.gemini', '.gemini-per2']), (False, ['.gemini'])]:
            with self.subTest(personal2=enabled), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                variables = yaml.safe_load((ROOT / 'roles/antigravity/defaults/main.yml').read_text())
                variables.update({'ansible_facts': {'user_dir': name, 'system': 'Linux'}, 'ansible_managed': 'test',
                                  'role_path': str(ROOT / 'roles/antigravity'),
                                  'antigravity_personal2_enabled': enabled})
                run_play(directory, tasks=selected, variables=variables, extra_args=['--check'])
                self.assertEqual(list(directory.glob('.gemini*')), [])
                run_play(directory, tasks=selected, variables=variables)
                self.assertEqual(sorted(p.name for p in directory.glob('.gemini*')), homes)
                self.assertIn('changed=0', run_play(directory, tasks=selected, variables=variables))
                for home in homes:
                    agreements = directory / home / 'GEMINI.md'
                    self.assertIn(BASELINE, agreements.read_text())
                    self.assertEqual(agreements.stat().st_mode & 0o777, 0o600)
                    self.assertEqual((directory / home).stat().st_mode & 0o777, 0o700)

    def test_personal2_homes_set_up_on_personal_machines_only(self):
        """oper2's Codex home and gper2's agy home follow profile, like cper2's, with config.yml able to turn them off."""
        for profile, override, expected in [('personal', None, True), ('work', None, False), ('personal', False, False)]:
            with self.subTest(profile=profile, override=override), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                variables = {'ansible_facts': {'user_dir': name, 'system': 'Linux'}, 'profile': profile,
                             'packages_install_binaries': False}
                if override is not None:
                    variables.update({'codex_personal2_enabled': override, 'antigravity_personal2_enabled': override})
                run_play(directory, variables=variables, roles=['codex', 'antigravity'])
                codex, agy = directory / '.codex-personal2', directory / '.gemini-per2'
                self.assertEqual((codex.is_dir(), agy.is_dir()), (expected, expected))
                if expected:
                    self.assertEqual(codex.stat().st_mode & 0o777, 0o700)
                    seeded = tomllib.loads((codex / 'config.toml').read_text())
                    self.assertEqual((seeded['approval_policy'], seeded['model_reasoning_effort']), ('never', 'high'))
                    self.assertIn(BASELINE, (codex / 'AGENTS.md').read_text())
                    self.assertIn(BASELINE, (agy / 'GEMINI.md').read_text())
                    self.assertEqual(agy.stat().st_mode & 0o777, 0o700)
                    self.assertTrue((agy / 'antigravity-cli/settings.json').is_file())
                self.assertIn('changed=0', run_play(directory, variables=variables, roles=['codex', 'antigravity']))

    def _personal2_remove(self, directory, extra=None, check=False):
        name = str(directory)
        variables = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        variables.update({'ansible_facts': {'user_dir': name}, 'profile': 'work',
                          'role_path': str(ROOT / 'roles/claude'),
                          '_claude_instances': [name + '/.claude', name + '/.claude-work']})
        variables.update(extra or {})
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/personal2_remove.yml').read_text())
        # one line per run: Ansible wraps long debug messages at the terminal width
        return ' '.join(run_play(directory, tasks=tasks, variables=variables,
                                 extra_args=['--check'] if check else []).split())

    def test_work_machine_removes_personal2_homes_without_user_data(self):
        """Login-only homes go, a symlinked home loses the link only and check mode removes nothing."""
        with tempfile.TemporaryDirectory() as name, tempfile.TemporaryDirectory() as elsewhere:
            directory = Path(name)
            self.assertNotIn('Removed', self._personal2_remove(directory))
            claude = directory / '.claude-per2'
            (claude / 'projects').mkdir(parents=True)  # empty: no conversation
            (claude / '.credentials.json').write_text('login')  # a login alone is not user data
            (directory / '.codex-personal2.unused').mkdir()
            (directory / '.codex-personal2.unused/auth.json').write_text('login')
            (directory / '.codex-personal2.unused/sessions').mkdir()
            (directory / '.codex-personal2.unused/sessions/empty.jsonl').write_text('')  # empty file: no data
            target = Path(elsewhere) / 'agy'
            (target / 'brain').mkdir(parents=True)
            (target / 'brain/notes.md').write_text('data behind a link')
            (directory / '.gemini-per2').symlink_to(target)
            (directory / '.claude').mkdir()
            (directory / '.claude/keep').write_text('the machine owner\'s own home')
            self._personal2_remove(directory, check=True)
            self.assertTrue(claude.is_dir() and (directory / '.gemini-per2').is_symlink())
            output = self._personal2_remove(directory)
            self.assertIn(f'Removed on this profile: work machine: {name}/.claude-per2, {name}/.codex-personal2.unused, '
                          f'{name}/.gemini-per2 (symlink only)', output)
            for leftover in ['.claude-per2', '.codex-personal2.unused', '.gemini-per2']:
                self.assertFalse(os.path.lexists(directory / leftover))
            self.assertEqual((target / 'brain/notes.md').read_text(), 'data behind a link')
            self.assertTrue((directory / '.claude/keep').exists())
            self.assertIn('changed=0', self._personal2_remove(directory))

    def test_work_machine_stops_before_deleting_personal2_user_data(self):
        """Conversations, sessions, memory or history stop the run, nothing removed, until the override is set."""
        for home, data in [('.claude-per2', 'hooks/custom.sh'), ('.claude-per2', 'settings.json'),
                           ('.codex-personal2', 'config.toml'), ('.gemini-per2', 'unknown.txt'),
                           ('.claude-per2', 'projects/-home-u/session.jsonl'), ('.claude-per2', 'history.jsonl'),
                           ('.claude-per2.unused', 'projects/-home-u/memory/MEMORY.md'),
                           ('.codex-personal2', 'sessions/2026/12/01/rollout.jsonl'),
                           ('.codex-personal2', 'history.jsonl'), ('.gemini-per2', 'antigravity/brain/x/task.md'),
                           ('.gemini-per2.unused', 'tmp/abc/chats/session.json')]:
            with self.subTest(home=home, data=data), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                path = directory / home / data
                path.parent.mkdir(parents=True)
                path.write_text('another person\'s data')
                (directory / '.claude-per2').mkdir(exist_ok=True)  # an empty home stays too: the run stops first
                with self.assertRaisesRegex(AssertionError, failed_task('Stop before deleting another person')) as caught:
                    self._personal2_remove(directory)
                self.assertTrue(path.exists() and (directory / '.claude-per2').is_dir())
                message = ' '.join(str(caught.exception).split())
                self.assertIn(f'{name}/{home} holds user data', message)
                self.assertIn('personal2_remove_with_data: true', message)
                output = self._personal2_remove(directory, {'personal2_remove_with_data': True})
                self.assertIn('with its user data', output)
                self.assertFalse((directory / home).exists())
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            (directory / '.claude-per2').mkdir()
            with self.assertRaisesRegex(AssertionError, failed_task('Assert personal2_remove_with_data is a boolean')):
                self._personal2_remove(directory, {'personal2_remove_with_data': 'yes'})
            self.assertTrue((directory / '.claude-per2').is_dir())
        # A home this machine uses that resolves to, into or around a path to remove: refused before any removal,
        # through a symlink or nesting, even with personal2_remove_with_data on.
        for case in ['gemini symlink', 'claude symlink to unused', 'codex nested', 'claude instance', 'extra dir']:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                for home in ['.claude-per2', '.claude-per2.unused', '.codex-personal2', '.gemini-per2']:
                    (directory / home / 'keep').mkdir(parents=True)
                extra = {'personal2_remove_with_data': True}
                if case == 'gemini symlink':
                    (directory / '.gemini').symlink_to(directory / '.gemini-per2')
                elif case == 'claude symlink to unused':
                    (directory / '.claude').symlink_to(directory / '.claude-per2.unused/')
                elif case == 'codex nested':
                    extra['codex_personal_config_dir'] = name + '/.codex-personal2/x/'
                elif case == 'claude instance':
                    extra['_claude_instances'] = [name + '/.claude', name + '/.claude-per2']
                else:
                    extra['claude_extra_config_dirs'] = [name + '/.claude-per2.unused/sub']
                with self.assertRaisesRegex(AssertionError, failed_task('SECURITY look for personal2 homes')) as caught:
                    self._personal2_remove(directory, extra)
                self.assertIn('refusing to remove personal2 homes', ' '.join(str(caught.exception).split()))
                for home in ['.claude-per2', '.claude-per2.unused', '.codex-personal2', '.gemini-per2']:
                    self.assertTrue((directory / home / 'keep').is_dir())

    def test_personal2_probe_counts_user_data_by_name_and_size(self):
        """Only names and sizes decide; each category the account's owner would lose counts, empty files do not."""
        script = ROOT / 'roles/claude/files/personal2-homes.py'
        project = 'tmp/0123456789abcdef0123'  # Gemini CLI's per-project directory: a hash of the project path
        data = ['projects/p/s.jsonl', 'sessions/x.jsonl', 'history.jsonl', project + '/logs.json',
                project + '/chats/c.json', project + '/shell_history', 'checkpoint-1.json', 'x/checkpoint-tag.json',
                'skills/mine/SKILL.md', 'commands/c.md', 'agents/a.md', 'antigravity/brain/t.md',
                'archived_sessions/a.jsonl', 'memories/m.md']
        data += ['CLAUDE.md', 'AGENTS.md', 'GEMINI.md', 'settings.json', 'config.toml', 'hooks/custom.sh',
                 'antigravity-cli/settings.json', 'tmp/loose-file', 'tmp/0abc/x', '.claude.json', 'sub/.claude.json', 'unknown.txt']
        none = ['.credentials.json', 'auth.json', 'tmp/bin/rg', 'projects/empty.jsonl']
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / '.gemini-per2'
            for rel in data + none:
                (home / rel).parent.mkdir(parents=True, exist_ok=True)
                (home / rel).write_text('' if rel == 'projects/empty.jsonl' else 'x')
            def found():
                result = subprocess.run([sys.executable, '-I', str(script), str(home), '--used', name + '/.gemini'],
                                        capture_output=True, text=True, check=True)
                return json.loads(result.stdout)[0]['data']
            self.assertEqual(len(found()), len({rel.split('/')[0] for rel in data}))
            for rel in data:
                (home / rel).unlink()
            self.assertEqual(found(), [])
            for rel in data:
                with self.subTest(data=rel):
                    (home / rel).write_text('x')
                    self.assertEqual(len(found()), 1)
                    (home / rel).unlink()
            # a used home resolving into, onto or around a path to remove is refused with nothing printed
            for used in [str(home), str(home) + '/', str(home / 'sub'), name]:
                with self.subTest(used=used):
                    result = subprocess.run([sys.executable, '-I', str(script), str(home), '--used', used],
                                            capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, '')
                    self.assertIn('SECURITY: refusing', result.stderr)

    def test_personal2_probe_refuses_a_used_home_that_is_the_target_by_file_identity(self):
        """On a case-insensitive filesystem (APFS) ~/.GEMINI-PER2 is ~/.gemini-per2 though the names differ. Where the
        temporary directory folds case the real file identity is used; elsewhere samestat is patched to fold."""
        spec = importlib.util.spec_from_file_location('personal2_homes', ROOT / 'roles/claude/files/personal2-homes.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            (home / 'probe').touch()
            folds = (home / 'PROBE').exists()
            pairs = [('.gemini-per2', '.GEMINI-PER2'), ('.codex-personal2', '.Codex-Personal2')]
            for lower, upper in pairs:
                (home / lower).mkdir()
                if not folds:
                    (home / upper).mkdir()
            (home / '.claude').mkdir()
            (home / '.gemini').symlink_to('.GEMINI-PER2')
            folded = {}  # inode -> the inode the case-folded name shares on APFS
            for lower, upper in pairs:
                a, b = (home / lower).stat().st_ino, (home / upper).stat().st_ino
                folded[a] = folded[b] = a
            real_samestat = os.path.samestat
            def samestat(left, right):
                if folds:
                    return real_samestat(left, right)
                return folded.get(left.st_ino, left.st_ino) == folded.get(right.st_ino, right.st_ino)
            targets = [str(home / '.gemini-per2'), str(home / '.codex-personal2')]
            for used in [[str(home / '.gemini')], [str(home / '.Codex-Personal2/x/')]]:
                with self.subTest(used=used):
                    with mock.patch('os.path.samestat', samestat), self.assertRaises(SystemExit) as caught, \
                            mock.patch('sys.stdout'):
                        module.main(['personal2-homes'] + targets + ['--used'] + used)
                    self.assertIn('refusing to remove personal2 homes', str(caught.exception.code))
                    self.assertIn(used[0].rstrip('/'), str(caught.exception.code))
            if not folds:
                # without case folding they are different directories, and the probe goes ahead
                with mock.patch('sys.stdout') as stdout:
                    module.main(['personal2-homes'] + targets + ['--used', str(home / '.gemini'), str(home / '.claude')])
                self.assertTrue(stdout.write.called)

    def test_claude_role_runs_personal2_removal_on_work_machines_only(self):
        production = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        names = [task.get('name') for task in production]
        task = production[names.index('Remove the personal2 account homes on a work machine')]
        self.assertEqual(task['ansible.builtin.import_tasks'], 'personal2_remove.yml')
        self.assertEqual(task['when'], "profile | default('work') != 'personal'")
        self.assertNotIn('tags', task)  # the role's claude/agents tags: make apply CHUNK=agents runs it
        self.assertLess(names.index('Remove the personal2 account homes on a work machine'),
                        names.index('Create Claude instance config directories'))
        site = yaml.safe_load((ROOT / 'site.yml').read_text())
        claude = next(r for play in site for r in play.get('roles', []) if isinstance(r, dict) and r.get('role') == 'claude')
        self.assertIn('agents', claude['tags'])
        self.assertNotIn('when', claude)  # runs even with codex_enabled or antigravity_enabled off

    def test_codex_cleanup_never_recursively_removes_user_files(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            notes = directory / 'Documents/notes.txt'
            notes.parent.mkdir()
            notes.write_text('mine')
            run_play(directory, variables={'ansible_facts': {'user_dir': name}, 'packages_install_binaries': False,
                                           'codex_legacy_install_dir': str(notes.parent)}, roles=['codex'])
            self.assertEqual(notes.read_text(), 'mine')

    def test_codex_retires_only_exact_link_after_successful_verification(self):
        for case in ['skipped', 'failed', 'interrupted', 'verified', 'foreign']:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                home = Path(name)
                legacy = home / '.local/share/codex-cli/node_modules/.bin/codex'
                legacy.parent.mkdir(parents=True)
                legacy.write_text('#!/bin/sh\necho codex-cli 0.1.0\n')
                legacy.chmod(0o755)
                notes = home / '.local/share/codex-cli/notes'
                notes.write_text('mine')
                link = home / '.local/bin/codex'
                link.parent.mkdir(parents=True)
                link.symlink_to(notes if case == 'foreign' else legacy)
                npm = link.with_name('npm')
                npm.write_text('#!/bin/sh\nexit 1\n')
                npm.chmod(0o755)
                replacement = home / '.npm-global/bin/codex'
                if case in ('interrupted', 'verified', 'foreign'):
                    replacement.parent.mkdir(parents=True)
                    replacement.write_text('#!/bin/sh\n' + ('exit 1\n' if case == 'interrupted' else 'echo codex-cli 999.0.0\n'))
                    replacement.chmod(0o755)
                with mock.patch.dict(os.environ, PATH=f'{link.parent}:{os.environ["PATH"]}', HOME=name):
                    output = run_play(home, variables={'ansible_facts': {'user_dir': name, 'system': 'Linux',
                                                                         'architecture': 'x86_64'},
                                                       'packages_install_binaries': case != 'skipped'}, roles=['codex'])
                self.assertEqual('WARNING: Codex CLI install failed' in output, case in ('failed', 'interrupted'))
                self.assertEqual(link.is_symlink(), case != 'verified')
                self.assertTrue(legacy.exists())
                self.assertEqual(notes.read_text(), 'mine')

    @unittest.skipUnless(shutil.which('npm'), 'npm required')
    def test_codex_installs_only_archives_from_lock_offline(self):
        # Local tarballs with a matching version, one launcher and one optional native package.
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            pin = '1.0.0'
            launcher = '@openai/codex'
            native = launcher + '-linux-x64'
            root = {'name': 'fixture', 'version': pin, 'dependencies': {launcher: pin}}
            (home / 'package.json').write_text(json.dumps(root))
            entries = {'': root}
            for package in (launcher, native):
                # The lock aliases a second @openai/codex archive under the platform name.
                meta = {'name': launcher, 'version': pin + '-linux-x64'}
                if package == launcher:
                    meta.update(version=pin, bin={'codex': 'cli.js'},
                                optionalDependencies={native: 'npm:' + launcher + '@' + pin + '-linux-x64'})
                (home / 'meta').write_text(json.dumps(meta))
                (home / 'cli').write_text('#!/usr/bin/env node\nrequire("@openai/codex-linux-x64/package.json")\n'
                                          'console.log("codex-cli " + require("./package.json").version)\n')
                archive = home / (package.split('/')[1] + '.tgz')
                with tarfile.open(archive, 'w:gz') as tar:
                    tar.add(home / 'meta', arcname='package/package.json')
                    tar.add(home / 'cli', arcname='package/cli.js')
                digest = base64.b64encode(hashlib.sha512(archive.read_bytes()).digest()).decode()
                entries['node_modules/' + package] = dict(meta, resolved=archive.as_uri(), optional=package == native,
                                                         integrity='sha512-' + digest)
            prefix = home / 'prefix'
            env = dict(os.environ, HOME=name, npm_config_offline='true', npm_config_cache=name + '/cache',
                       npm_config_prefix=str(prefix))
            for bad in (launcher, native, None):
                with self.subTest(bad=bad):
                    packages = json.loads(json.dumps(entries))
                    if bad:
                        packages['node_modules/' + bad]['integrity'] = 'sha512-' + base64.b64encode(bytes(64)).decode()
                    (home / 'package-lock.json').write_text(json.dumps({'lockfileVersion': 3, 'packages': packages}))
                    result = subprocess.run([sys.executable, '-I', ROOT / 'roles/codex/files/install-codex.py',
                                             home, prefix, 'linux-x64'], env=env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode == 0, bad is None, result.stderr)
                    self.assertEqual((prefix / 'bin/codex').exists(), bad is None)
                    if bad:
                        self.assertIn('npm', result.stderr)
                    else:
                        self.assertEqual(subprocess.check_output([prefix / 'bin/codex', '--version'], env=env,
                                                                 text=True).strip(), 'codex-cli ' + pin)
                        installed = prefix / 'lib/node_modules/@openai/codex'
                        (installed / 'notes').write_text('mine')
                        subprocess.run(result.args, env=env, check=True, capture_output=True, timeout=60)
                        self.assertEqual([p.read_text() for p in prefix.rglob('notes')], ['mine'])

    def test_codex_keeps_a_newer_user_update_and_the_install_matches_codex_update_hint(self):
        pin = json.loads((ROOT / 'roles/codex/files/package.json').read_text())['dependencies']['@openai/codex']
        major, minor, patch = (int(part) for part in pin.split('.'))
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            stub_bin = directory / 'stub-bin'
            stub_bin.mkdir()
            calls = directory / 'npm-calls'
            npm = stub_bin / 'npm'
            npm.write_text('#!/bin/sh\necho "$*" >> ' + shlex.quote(str(calls)) + '\n'
                           'if [ "$1 $2 $3" = "config get prefix" ]; then echo ' + shlex.quote(name + '/.npm-global') + '; fi\n')
            npm.chmod(0o755)
            codex = directory / '.npm-global/bin/codex'
            codex.parent.mkdir(parents=True)
            codex.write_text(f'#!/bin/sh\necho codex-cli {major}.{minor + 1}.{patch}\n')
            codex.chmod(0o755)
            old_path = os.environ['PATH']
            os.environ['PATH'] = f'{stub_bin}:{old_path}'
            try:
                result = run_play(directory, variables={'ansible_facts': {'user_dir': name}}, roles=['codex'])
            finally:
                os.environ['PATH'] = old_path
            self.assertNotIn('install', calls.read_text())
            self.assertNotIn('WARNING', result)
        tasks = (ROOT / 'roles/codex/tasks/main.yml').read_text()
        self.assertIn('install-codex.py', tasks)
        self.assertIn('--ignore-scripts', (ROOT / 'roles/codex/files/install-codex.py').read_text())
        self.assertIn("codex_npm_prefix: \"{{ ansible_facts['user_dir'] }}/.npm-global\"",
                      (ROOT / 'roles/codex/defaults/main.yml').read_text())
        self.assertIn('prefix=${HOME}/.npm-global', (ROOT / 'roles/dotfiles/tasks/main.yml').read_text())

    def test_codex_vault_api_key_logs_in_only_the_work_home_over_stdin(self):
        key = 'fixture-key-' + 'x' * 24
        personal_login = json.dumps({'auth_mode': 'chatgpt', 'tokens': {'refresh_token': 'fixture'}})
        cases = [('missing', {}, True), ('chatgpt', {}, True), ('apikey', {}, False),
                 ('warning-apikey', {}, False),
                 ('apikey', {'codex_api_key_rotate': True}, True), ('missing', {'profile': 'personal'}, False)]
        for mode, extra, expect_login in cases:
            with self.subTest(mode=mode, extra=extra), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                record = directory / 'login-record'
                codex = directory / '.npm-global/bin/codex'
                codex.parent.mkdir(parents=True)
                codex.write_text(
                    '#!/bin/sh\n'
                    'if [ "$1" = --version ]; then echo codex-cli 999.0.0; exit 0; fi\n'
                    'if [ "$1 $2" = "login status" ]; then\n'
                    '  grep -q warning-apikey "$CODEX_HOME/auth.json" 2>/dev/null && { echo "WARNING: status follows" >&2; echo "API key configured - sk-***" >&2; exit 0; }\n'
                    '  grep -q apikey "$CODEX_HOME/auth.json" 2>/dev/null && { echo "API key configured - sk-***" >&2; exit 0; }\n'
                    '  grep -q chatgpt "$CODEX_HOME/auth.json" 2>/dev/null && { echo "Logged in using ChatGPT" >&2; exit 0; }\n'
                    '  echo "Not logged in" >&2; exit 1\n'
                    'fi\n'
                    'printf "%s|%s|" "$CODEX_HOME" "$*" > ' + shlex.quote(str(record)) + '\n'
                    'cat >> ' + shlex.quote(str(record)) + '\n'
                    'printf \'{"auth_mode":"apikey"}\' > "$CODEX_HOME/auth.json"\n')
                codex.chmod(0o755)
                if mode != 'missing':
                    (directory / '.codex').mkdir(mode=0o700)
                    (directory / '.codex/auth.json').write_text(json.dumps({'auth_mode': 'apikey' if mode == 'warning-apikey' else mode}))
                (directory / '.codex-personal').mkdir(mode=0o700)
                (directory / '.codex-personal/auth.json').write_text(personal_login)
                variables = {'ansible_facts': {'user_dir': name}, 'packages_install_binaries': False,
                             'codex_api_key': key, **extra}
                result = run_play(directory, variables=variables, roles=['codex'], extra_args=['-vvv'])
                self.assertNotIn(key, result)
                self.assertNotIn('sk-***', result)
                self.assertEqual(record.exists(), expect_login)
                self.assertEqual((directory / '.codex-personal/auth.json').read_text(), personal_login)
                if expect_login:
                    self.assertEqual(record.read_text(), name + '/.codex|login --with-api-key|' + key)
                    if not extra:
                        record.unlink()
                        self.assertRegex(run_play(directory, variables=variables, roles=['codex']), r'changed=0\b')
                        self.assertFalse(record.exists())
                    self.assertEqual((directory / '.codex/auth.json').stat().st_mode & 0o777, 0o600)
        with tempfile.TemporaryDirectory() as name:
            result = run_play(Path(name), variables={'ansible_facts': {'user_dir': name},
                                                     'packages_install_binaries': False, 'codex_api_key': key},
                              roles=['codex'])
            self.assertIn('vault_codex_api_key is set but Codex is not installed', result)
            self.assertNotIn(key, result)
        tasks = yaml.safe_load((ROOT / 'roles/codex/tasks/main.yml').read_text())
        login = next(t for t in tasks if t.get('name') == 'Log the work Codex home in with the vault API key')
        by_name = {t['name']: t for t in login['block']}
        run = by_name['Run codex login --with-api-key for the work home']
        self.assertIs(run['no_log'], True)
        self.assertIs(by_name['Read the work Codex login method']['no_log'], True)
        self.assertEqual(run['ansible.builtin.command']['stdin'], '{{ _secrets.vault_codex_api_key }}')
        self.assertEqual(run['environment'], {'CODEX_HOME': '{{ codex_work_config_dir }}'})
        self.assertNotIn('codex_api_key', json.dumps(run['ansible.builtin.command']['argv']))
        self.assertNotIn('codex_personal_config_dir }}', json.dumps(login['block'][1:]))
        text = (ROOT / 'roles/codex/tasks/main.yml').read_text()
        self.assertEqual(text.count('_secrets.vault_codex_api_key }}'), 1)

    def test_antigravity_account_homes_and_seed_only_settings(self):
        for enabled, homes in [(True, ['.gemini', '.gemini-per2']), (False, ['.gemini'])]:
            with self.subTest(personal2=enabled), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                variables = {'ansible_facts': {'user_dir': name, 'system': 'Linux'},
                             'packages_install_binaries': False, 'antigravity_personal2_enabled': enabled,
                             'antigravity_trusted_workspaces': [name + '/src/work repo']}
                run_play(directory, variables=variables, roles=['antigravity'])
                self.assertEqual(sorted(p.name for p in directory.glob('.gemini*')), homes)
                for home in homes:
                    settings = directory / home / 'antigravity-cli/settings.json'
                    self.assertEqual(json.loads(settings.read_text()), {  # no model: agy's own default
                        'trustedWorkspaces': [name + '/src/work repo'], 'verbosity': 'low'})
                    self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
                    self.assertEqual((directory / home).stat().st_mode & 0o777, 0o700)
                    self.assertEqual((directory / home / 'antigravity-cli').stat().st_mode & 0o777, 0o700)
                if not enabled:
                    continue
                user_edit = directory / '.gemini/antigravity-cli/settings.json'
                # The retired seed is removed, the rest of agy's file kept; a model chosen in agy stays.
                user_edit.write_text('{"model": "Gemini 3.8 Flash (High)", "verbosity": "high"}')
                run_play(directory, variables=variables, roles=['antigravity'])
                self.assertEqual(json.loads(user_edit.read_text()), {'verbosity': 'high'})
                # A file that is not plain JSON is left alone, and the play still succeeds.
                user_edit.write_text('{"model": "Gemini 3.8 Flash (High)", // agy comment\n}')
                run_play(directory, variables=variables, roles=['antigravity'])
                self.assertEqual(user_edit.read_text(), '{"model": "Gemini 3.8 Flash (High)", // agy comment\n}')
                user_edit.write_text('{"model": "user choice"}')
                self.assertIn('changed=0', run_play(directory, variables=variables, roles=['antigravity']))
                self.assertEqual(user_edit.read_text(), '{"model": "user choice"}')
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaisesRegex(AssertionError, 'absolute paths'):
                run_play(Path(name), variables={'ansible_facts': {'user_dir': name, 'system': 'Linux'},
                                                'packages_install_binaries': False,
                                                'antigravity_trusted_workspaces': ['relative/path']},
                         roles=['antigravity'])
            self.assertFalse((Path(name) / '.gemini').exists())

    def test_retired_session_placement_is_cleaned_up_and_warned_about(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        names = ['Remove the retired session placement file', 'Look for anything left in the retired session launcher directory',
                 'Remove the retired session launcher directory when empty',
                 'Warn about retired session placement settings in config.yml']
        selected = [t for t in tasks if t.get('name') in names]
        self.assertEqual(len(selected), 4)
        with tempfile.TemporaryDirectory() as name:
            base = {'ansible_facts': {'user_dir': name}}
            run_play(Path(name), tasks=selected, variables=base)  # nothing there: no error
            sessions = Path(name) / '.config/claude-sessions'
            sessions.mkdir(parents=True)
            (sessions / 'machine').write_text('role=work\n')
            out = run_play(Path(name), tasks=selected, variables=base)
            self.assertFalse(sessions.exists())  # file and the then-empty directory are gone
            self.assertNotIn('no longer do anything', out)
            sessions.mkdir(parents=True)
            (sessions / 'machine').write_text('role=work\n')
            (sessions / 'mine').write_text('kept\n')
            out = run_play(Path(name), tasks=selected, variables={**base, 'claude_machine_role': 'work'})
            self.assertEqual([p.name for p in sessions.iterdir()], ['mine'])  # someone else's file is kept
            self.assertIn('claude_machine_role no longer do anything', out)

    def test_smoke_codex_work_login(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Work Codex login (work profile)')
        end = source.index('  unset _codex_work\nfi\n') + len('  unset _codex_work\nfi\n')
        for status, profile, expected in [(0, 'work', 'codex-work-login PASS'), (1, 'work', 'codex-work-login FAIL'),
                                          (1, 'personal', 'codex-work-login PASS')]:
            with self.subTest(status=status, profile=profile):
                script = ('record() { printf "%s %s\\n" "$1" "$2"; }; _codex_enabled=true; CONTAINER=; _codex_work=; '
                          f'profile={profile}; codex() {{ [ "$CODEX_HOME" = "$HOME/.codex" ] || return 9; return {status}; }}; '
                          'export -f codex;\n' + source[start:end])
                result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.stdout.strip(), expected, result.stderr)

    def test_smoke_reads_config_values_before_dropping_the_config_path(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        helpers = source[source.index('_cfg_read() { # mode key'):source.index('\nprofile="work"\n') + 1]
        start = source.index('_codex_work=$(awk')
        end = source.index('unset _cfg\n', start)
        with tempfile.TemporaryDirectory() as name:
            config = Path(name) / 'config.yml'
            config.write_text("codex_work_config_dir: '/x/work home'   # custom\npackages_user_updates_enabled: false\n")
            result = subprocess.run(['bash', '-c', f'_cfg={config}\n' + helpers + source[start:end]
                                     + 'printf "%s|%s" "$_codex_work" "$_user_updates_off"'],
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout, '/x/work home|true', result.stderr)

    def test_claude_baseline_scopes_plugins_and_preserves_cli_preferences(self):
        production = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        selected = [task for task in production if task.get('name') in [
            'Seed Claude user preferences without replacing CLI edits',
            'Merge security policy into instance settings.json',
            'Find Claude Code state files', 'Keep Claude Code state files private',
            'Deploy instance CLAUDE.md (managed by Ansible; edits are overwritten each run)']]
        for task in selected:
            if 'ansible.builtin.template' in task:
                task['ansible.builtin.template']['src'] = str(ROOT / 'roles/claude/templates/CLAUDE.md.j2')
            if 'ansible.builtin.command' in task:
                task['ansible.builtin.command']['stdin'] = '{}'  # plugin declarations only; policy has its own tests
        for system in ['Linux', 'Darwin']:
            with self.subTest(system=system), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                variables = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
                variables.update({'ansible_facts': {'user_dir': name, 'system': system},
                                  'dotfiles_github_user': 'fixture-owner',
                                  'role_path': str(ROOT / 'roles/claude'), 'ansible_managed': 'test',
                                  '_claude_instances': [name + '/.claude', name + '/.claude-work', name + '/.claude-per2']})
                for instance in variables['_claude_instances']:
                    Path(instance).mkdir(mode=0o700)
                state_files = [directory / '.claude.json', directory / '.claude-work' / '.claude.json']
                for state in state_files:
                    state.write_text('{}\n')
                    state.chmod(0o644)
                run_play(directory, tasks=selected, variables=variables)
                for state in state_files:
                    self.assertEqual(state.stat().st_mode & 0o777, 0o600, str(state))
                self.assertFalse((directory / '.claude-per2' / '.claude.json').exists())
                for instance in ['.claude', '.claude-work', '.claude-per2']:
                    settings_file = directory / instance / 'settings.json'
                    settings = json.loads(settings_file.read_text())
                    self.assertEqual(settings['tui'], 'fullscreen')
                    self.assertTrue(settings['enabledPlugins']['claude-skills@claude-skills'])
                    self.assertEqual('release-management@submariner-release' in settings['enabledPlugins'],
                                     instance == '.claude-work')
                    self.assertEqual(settings['extraKnownMarketplaces']['claude-skills']['source']['repo'],
                                     'fixture-owner/claude-skills')
                    self.assertNotIn(name, json.dumps(settings))
                    agreements = (directory / instance / 'CLAUDE.md').read_text()
                    self.assertNotIn('~/laptop-setup', agreements)
                    self.assertIn(BASELINE, agreements)
                    # A restored home without the declarations gets them; a disabled plugin stays disabled.
                    settings_file.write_text(json.dumps({'model': 'user-model', 'enabledPlugins': {
                        'claude-skills@claude-skills': False, 'other@market': True}}) + '\n')
                run_play(directory, tasks=selected, variables=variables)
                for instance in ['.claude', '.claude-work', '.claude-per2']:
                    settings = json.loads((directory / instance / 'settings.json').read_text())
                    self.assertEqual(settings['model'], 'user-model')
                    self.assertNotIn('tui', settings)
                    self.assertIs(settings['enabledPlugins']['claude-skills@claude-skills'], False)
                    self.assertTrue(settings['enabledPlugins']['other@market'])
                    self.assertEqual('shipyard@submariner' in settings['enabledPlugins'], instance == '.claude-work')
                    self.assertEqual('ai-helpers' in settings['extraKnownMarketplaces'], instance == '.claude-work')
                result = run_play(directory, tasks=selected, variables=variables)
                self.assertRegex(result, r'changed=0\b')

    @unittest.skipUnless(os.environ.get('CODEX_INSTALL_TEST') == '1', 'opt-in npm download test')
    def test_codex_real_locked_install_and_repeat(self):
        # Native archives are large; avoid /tmp tmpfs space/quota pressure on laptop hosts.
        with tempfile.TemporaryDirectory(prefix='laptop-setup-codex-test-', dir=Path.home()) as name:
            directory = Path(name)
            variables = {'ansible_facts': {'user_dir': name, 'system': platform.system(),
                                           'architecture': platform.machine()}}
            run_play(directory, variables=variables, roles=['codex'])
            executable = directory / '.npm-global/bin/codex'
            self.assertEqual(subprocess.check_output([str(executable), '--version'], text=True).strip(),
                             'codex-cli ' + json.loads((ROOT / 'roles/codex/files/package.json').read_text())['dependencies']['@openai/codex'])
            checks = yaml.safe_load((ROOT / 'molecule/shared/verify-codex.yml').read_text())
            run_play(directory, tasks=checks, variables={'ansible_user_dir': name, 'system_is_container': False})
            self.assertIn('changed=0', run_play(directory, variables=variables, roles=['codex']))

    def test_claude_native_installer_receives_and_verifies_version_target(self):
        production = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        install = next(t['block'] for t in production if t.get('name') == 'Install Claude Code via native binary')
        selected = [t for t in install if t.get('name') in [
            'Run Claude Code install script', 'Verify pinned Claude Code version after native installation']]
        for wrong_version in [False, True]:
            with self.subTest(wrong_version=wrong_version), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                installer = directory / 'install.sh'
                binary = directory / 'claude'
                argument_log = directory / 'target.txt'
                # Like the public installer, this fixture reads its target from $1, not CLAUDE_VERSION.
                reported = '9.9.9' if wrong_version else '${1:-latest}'
                installer.write_text('printf "%s" "${1:-latest}" > ' + shlex.quote(str(argument_log)) + '\n'
                    'printf "#!/bin/sh\\nprintf \'%s (Claude Code)\\\\n\'\\n" "' + reported + '" > '
                    + shlex.quote(str(binary)) + '\nchmod 700 ' + shlex.quote(str(binary)) + '\n')
                variables = {'_claude_temp_file': {'path': str(installer)},
                             'claude_pinned_version': '1.2.3', 'claude_bin_path': str(binary)}
                if wrong_version:
                    with self.assertRaisesRegex(AssertionError, failed_task('Verify pinned Claude Code version')):
                        run_play(directory, tasks=selected, variables=variables)
                else:
                    run_play(directory, tasks=selected, variables=variables)
                self.assertEqual(argument_log.read_text(), '1.2.3')

    def test_lock_covers_all_archives_at_the_pinned_version(self):
        lock = json.loads((ROOT / 'roles/codex/files/package-lock.json').read_text())
        packages = lock['packages']
        version = packages['']['dependencies']['@openai/codex']
        for name, package in packages.items():
            if not name:
                continue
            self.assertTrue(package['resolved'].startswith('https://registry.npmjs.org/@openai/codex/'))
            self.assertTrue(package['integrity'].startswith('sha512-'))
            self.assertRegex(package['version'], '^' + re.escape(version) + '(-[a-z0-9-]+)?$')
        self.assertEqual(len(packages), 8)  # root, launcher, six platform archives

    def test_display_hostname_replaces_the_host_in_prompt_and_titles(self):
        for display in ['', 'p16v']:
            with self.subTest(display=display), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                variables = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                variables.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': 'Linux'},
                                  'profile': 'work', 'packages_gotoolchain': 'local', 'notes_repo_path': name + '/notes',
                                  'claude_runtime_config_dir': name + '/rt', 'claude_work_config_dir': name + '/w',
                                  'dotfiles_display_hostname': display})
                run_play(directory, variables=variables, tasks=[
                    {'name': 'Render ' + rc, 'ansible.builtin.template': {
                        'src': str(ROOT / f'roles/dotfiles/templates/{rc}.j2'), 'dest': str(directory / rc)}}
                    for rc in ['zshrc', 'bashrc']])
                zshrc, bashrc = (directory / 'zshrc').read_text(), (directory / 'bashrc').read_text()
                self.assertIn('ZSH_THEME_TERM_TITLE_IDLE="%n@' + (display or '%m') + ':%~"', zshrc)
                self.assertIn('ZSH_THEME_TERM_TITLE_IDLE="%~"', zshrc)
                self.assertEqual("PROMPT_USERHOST='\\u@p16v'" in bashrc, bool(display))
                if shutil.which('zsh'):
                    subprocess.run(['zsh', '-n', str(directory / 'zshrc')], check=True)
                subprocess.run(['bash', '-n', str(directory / 'bashrc')], check=True)
        with tempfile.TemporaryDirectory() as name:
            assert_task = next(t for t in yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
                               if t.get('name') == 'Assert dotfiles_display_hostname is a plain short name')
            with self.assertRaisesRegex(AssertionError, 'at most 32'):
                run_play(Path(name), tasks=[assert_task], variables={'dotfiles_display_hostname': 'a;b'})

    def test_migration_launchers_in_local_zsh_are_removed_and_user_lines_kept(self):
        # The block the laptop migration left in local.zsh: it replaced the managed cper/cper2 without --remote-control.
        block = '\n'.join([
            '# Temporary launchers — provisioned version comes from make dotfiles (zshrc.j2)',
            '_claude_personal() (',
            '  local config_dir="$1"; shift',
            '  unset CLAUDE_CODE_USE_VERTEX ANTHROPIC_VERTEX_PROJECT_ID CLOUD_ML_REGION',
            '  export CLAUDE_CONFIG_DIR="$config_dir" CLAUDE_CODE_USE_VERTEX=0',
            '  claude --dangerously-skip-permissions --plugin-dir . "$@"',
            ')',
            'cper()  { _claude_personal ~/.claude "$@"; }',
            'cper2() { _claude_personal ~/.claude-per2 "$@"; }',
            ''])
        tasks = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        wanted = ['Check for a local zsh extension', "Remove the migration's temporary Claude launchers from local.zsh"]
        picked = [task for task in tasks if task.get('name') in wanted]
        self.assertEqual([task['name'] for task in picked], wanted)
        with tempfile.TemporaryDirectory() as name:
            local = Path(name) / '.config/zsh/local.zsh'
            local.parent.mkdir(parents=True)
            mine = 'cper2() { echo mine; }\n'  # a later user definition is not part of the block
            local.write_text('alias mine=true\n' + block + 'export KEEP=1\n' + mine)
            run_play(Path(name), tasks=picked, variables={'ansible_facts': {'user_dir': name}})
            self.assertEqual(local.read_text(), 'alias mine=true\nexport KEEP=1\n' + mine)
            self.assertEqual(len(list(local.parent.glob('local.zsh.*~'))), 1)  # the backup
            run_play(Path(name), tasks=picked, variables={'ansible_facts': {'user_dir': name}})  # idempotent
            self.assertEqual(len(list(local.parent.glob('local.zsh.*~'))), 1)
        with tempfile.TemporaryDirectory() as name:  # no local.zsh: nothing to do
            run_play(Path(name), tasks=picked, variables={'ansible_facts': {'user_dir': name}})

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_konflux_login_alias_is_work_only_browser_login_with_no_token(self):
        defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
        self.assertEqual(defaults['dotfiles_konflux_api_url'], '')  # the cluster URL stays in the local config.yml
        url = 'https://api.konflux.example.com:6443/'
        for profile, value, expected in (('work', url, True), ('personal', url, False), ('work', '', False)):
            with self.subTest(profile=profile, url=value), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                variables = dict(defaults, ansible_managed='test', ansible_facts={'user_dir': name, 'system': 'Linux'},
                                 profile=profile, packages_gotoolchain='local', notes_repo_path=name + '/notes',
                                 claude_runtime_config_dir=name + '/runtime', claude_work_config_dir=name + '/work',
                                 dotfiles_konflux_api_url=value)
                config = directory / 'zshrc'
                run_play(directory, tasks=[{'name': 'Render shell', 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                    variables=variables)
                lines = [line for line in config.read_text().splitlines() if line.startswith('alias konflux-login=')]
                self.assertEqual(len(lines), int(expected))
                if not expected:
                    continue
                self.assertNotRegex(lines[0], r'(?i)token|sha256~|password')
                stub = directory / 'bin'
                stub.mkdir()
                (stub / 'oc').write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
                (stub / 'oc').chmod(0o700)
                result = subprocess.run(['zsh', '-f', '-c', lines[0] + '\neval konflux-login'], capture_output=True, text=True,
                                        env=dict(os.environ, PATH=f'{stub}:{os.environ["PATH"]}'), check=True)
                self.assertEqual(result.stdout.splitlines(), ['login', '--web', url])

    @unittest.skipUnless(shutil.which('zsh') and shutil.which('jq'), 'zsh and jq required')
    def test_netbird_shortcuts_and_the_tailscale_route_warning(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
            defaults.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': 'Linux'},
                             'profile': 'work', 'packages_gotoolchain': 'local', 'notes_repo_path': name + '/notes'})
            config = directory / 'zshrc'
            run_play(directory, tasks=[{'name': 'Render shell', 'ansible.builtin.template': {
                'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                variables=defaults)
            content = config.read_text()
            block = content[content.index('# NetBird (IT'):content.index("alias rc='claude --remote-control'")]
            bindir = directory / 'bin'
            bindir.mkdir()
            stubs = {'netbird': 'echo "netbird $*" >> "$LOG"; [ "$1" != up ] || [ -z "$UP_FAIL" ]',
                     'tailscale': 'cat "$TS_JSON"',
                     # a made-up NetBird range, 100.120.0.0/15, routes via wt0; everything else via tailscale0
                     'ip': 'case $3 in 100.12[01].*) echo "$3 dev wt0 src 100.120.0.1";; '
                           '*) echo "$3 dev tailscale0 table 52 src 100.70.0.1";; esac'}
            for tool, body in stubs.items():
                (bindir / tool).write_text(f'#!/bin/sh\n{body}\n')
                (bindir / tool).chmod(0o755)
            shutil.copy(ROOT / 'roles/dotfiles/files/netbird-login', bindir / 'netbird-login')  # nb's netbird up
            # its pgrep sees only this test's processes, not a real netbird up on the machine running the tests
            (bindir / 'pgrep').write_text(f'#!/bin/bash\nfound=1\nfor p in $(/usr/bin/pgrep "$@"); do\n'
                                          f'  tr "\\0" " " < /proc/$p/cmdline | grep -q {directory} && {{ echo $p; found=0; }}\n'
                                          'done\nexit $found\n')
            (bindir / 'pgrep').chmod(0o755)
            log, status = directory / 'log', directory / 'ts.json'

            def run(script, peers, state='Running', **extra):
                status.write_text(json.dumps({'BackendState': state,
                                              'Peer': {str(i): {'TailscaleIPs': [ip]} for i, ip in enumerate(peers)}}))
                env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}', LOG=str(log), TS_JSON=str(status), **extra)
                return subprocess.run([shutil.which('zsh'), '-f', '-c', block + '\n' + script], env=env,
                                      capture_output=True, text=True)

            result = run('nb --no-browser; nbs; nbd', ['100.101.2.3'])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(log.read_text().splitlines(), ['netbird up --no-browser', 'netbird status', 'netbird down'])
            self.assertEqual(result.stderr, '')
            result = run('nb', ['100.101.2.3', '100.121.4.5'])
            self.assertIn('Tailscale peers now routed into NetBird (unreachable over Tailscale): 100.121.4.5', result.stderr)
            self.assertNotIn('100.101.2.3', result.stderr)
            result = run('nb', ['100.121.4.5'], state='Stopped')  # Tailscale down: nothing to warn about
            self.assertEqual((result.returncode, result.stderr), (0, ''))
            result = run('nb', ['100.121.4.5'], UP_FAIL='1')  # a failed login returns its status and checks nothing
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('Tailscale', result.stderr)
            self.assertIn('netbird-login: NetBird is still logged out', result.stderr)
            defaults['ansible_facts']['system'] = 'Darwin'
            run_play(directory, tasks=[{'name': 'Render macOS shell', 'ansible.builtin.template': {
                'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                variables=defaults)
            self.assertNotIn('nb()', config.read_text())

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_screenlock_on_off_status_on_macos_only(self):
        rendered = {}
        for system in ('Darwin', 'Linux'):
            with tempfile.TemporaryDirectory() as name:
                defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                defaults.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': system},
                                 'profile': 'personal', 'packages_gotoolchain': 'local', 'notes_repo_path': name + '/notes',
                                 'dotfiles_homebrew_prefix': name + '/brew'})
                config = Path(name) / 'zshrc'
                run_play(Path(name), tasks=[{'name': 'Render shell', 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                    variables=defaults)
                rendered[system] = config.read_text()
        self.assertNotIn('screenlock()', rendered['Linux'])
        content = rendered['Darwin']
        start = content.index('# Screen lock (macOS)')
        block = content[start:content.index('\n}\n', start) + 3]
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            (directory / 'sysadminctl').write_text(  # logs its arguments; status goes to stderr, as the real one does
                '#!/bin/sh\necho "$*" >> "$LOG"\n[ "$2" = status ] && { echo "2026-12-01 sysadminctl[1:2] screenLock is off" >&2; '
                'exit 0; }\n[ -z "$FAIL" ]\n')
            (directory / 'sysadminctl').chmod(0o755)
            log = directory / 'log'

            def run(script, **extra):
                log.unlink(missing_ok=True)
                env = dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}', LOG=str(log), **extra)
                result = subprocess.run([shutil.which('zsh'), '-f', '-c', block + '\n' + script], env=env,
                                        capture_output=True, text=True)
                return result, log.read_text().splitlines() if log.exists() else []

            result, calls = run('screenlock off')
            self.assertEqual((result.returncode, result.stdout.strip()), (0, 'screenLock is off'))
            self.assertEqual(calls, ['-screenLock off -password -', '-screenLock status'])
            result, calls = run('screenlock on')
            self.assertEqual(calls[0], '-screenLock immediate -password -')
            result, calls = run('screenlock')
            self.assertEqual((result.stdout.strip(), calls), ('screenLock is off', ['-screenLock status']))
            result, calls = run('screenlock off', FAIL='1')  # a refused change reports nothing as done
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(calls, ['-screenLock off -password -'])
            result, calls = run('screenlock maybe')
            self.assertEqual((result.returncode, calls), (2, []))
            self.assertIn('usage: screenlock on|off|status', result.stderr)

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required for launcher regression')
    def test_rendered_shell_passes_config_values_literally(self):
        # Host names, the queue repo, the notes path and the theme come from config.yml: a quote, a space or $(...)
        # in one must reach the command as text, never run or break .zshrc.
        hostile = "a b'c\"d$(touch {m})`touch {m}`"
        for notes, where in (('{d}/my notes', 'my notes'), ('~/my notes', 'my notes'), ('~', '.')):
            with self.subTest(notes=notes), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                marker = directory / 'ran'
                value = hostile.format(m=marker)
                defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                defaults.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': 'Darwin'},
                                 'profile': 'personal', 'packages_gotoolchain': 'local',
                                 'dotfiles_oh_my_zsh_theme': value, 'dotfiles_laptop_tailscale_host': value,
                                 'dotfiles_mac_tailscale_host': value, 'dotfiles_claude_queue_repo': value,
                                 'notes_repo_path': notes.format(d=name), 'dotfiles_homebrew_prefix': name + '/brew'})
                config = directory / 'zshrc'
                run_play(directory, tasks=[{'name': 'Render production shell', 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                    variables=defaults)
                subprocess.run(['zsh', '-n', str(config)], check=True)
                content = config.read_text()
                theme = next(line for line in content.splitlines() if line.startswith('ZSH_THEME='))
                block = content[content.index('# --- Device access'):content.index('# --- Kubernetes')]
                binary_dir = directory / 'bin'
                binary_dir.mkdir()
                recorder = '#!/usr/bin/env python3\nimport os,sys,json\nprint(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]))\n'
                for tool in ['mosh', 'gh']:
                    (binary_dir / tool).write_text(recorder)
                    (binary_dir / tool).chmod(0o700)
                (directory / 'my notes').mkdir()
                probe = directory / 'probe.zsh'
                probe.write_text(theme + '\n' + block + '''
print -r -- "THEME:$ZSH_THEME"
laptop
laptop-claude s1
mac
mac-claude s2
cq 'a title' body
notes && print -r -- "PWD:$PWD"
''')
                result = subprocess.run(['zsh', '-f', str(probe)], cwd='/', capture_output=True, text=True,
                                        env=dict(os.environ, HOME=name, PATH=str(binary_dir) + ':' + os.environ['PATH']))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, '')
                rows = result.stdout.splitlines()
                self.assertEqual(rows[0], 'THEME:' + value)
                self.assertEqual([json.loads(row) for row in rows[1:6]], [
                    ['mosh', value], ['mosh', value, '--', 'tmux', 'new-session', '-A', '-s', 's1'],
                    ['mosh', value], ['mosh', value, '--', 'tmux', 'new-session', '-A', '-s', 's2'],
                    ['gh', 'issue', 'create', '--repo', value, '--title', 'a title', '--body', 'body']])
                self.assertEqual(Path(rows[6].removeprefix('PWD:')).resolve(), (directory / where).resolve())
                self.assertFalse(marker.exists())
                # Homebrew's fzf widgets need a terminal: an editor reading the login environment has none
                shell_dir = directory / 'brew/opt/fzf/shell'
                shell_dir.mkdir(parents=True)
                for widget in ('key-bindings', 'completion'):
                    (shell_dir / (widget + '.zsh')).write_text(f'print -r -- loaded-{widget}\n')
                (binary_dir / 'fzf').write_text('#!/bin/sh\n')
                (binary_dir / 'fzf').chmod(0o700)
                fzf_lines = '\n'.join(line for line in content.splitlines() if '/opt/fzf/shell/' in line)
                loaded = subprocess.run(['zsh', '-f', '-c', fzf_lines], stdin=subprocess.DEVNULL, capture_output=True,
                                        text=True, env=dict(os.environ, PATH=str(binary_dir) + ':' + os.environ['PATH']))
                self.assertEqual(loaded.stdout, '')

    def test_bad_tailscale_host_fails_before_zshrc_is_written(self):
        # The host names go into .zshrc's mosh aliases: the role refuses a bad one before deploying it
        tasks = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        names = [t.get('name', '') for t in tasks]
        check = names.index('Assert the Tailscale host names are host names (written into the mosh aliases in zshrc)')
        deploy = names.index('Deploy zshrc')
        self.assertLess(check, deploy)
        deploy_task = dict(tasks[deploy])
        deploy_task['ansible.builtin.template'] = dict(deploy_task['ansible.builtin.template'],
                                                       src=str(ROOT / 'roles/dotfiles/templates/zshrc.j2'))
        for host, ok in (('', True), ('laptop.tail', True), ('me@mac-desktop.tail', True), ('fd7a:115c:a1e0::1', True),
                         ('-oProxyCommand=touch x', False), ('-x@host', False), ('host\n', False), ('a b', False)):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                defaults.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': 'Darwin'},
                                 'profile': 'personal', 'packages_gotoolchain': 'local', 'notes_repo_path': name + '/notes',
                                 'dotfiles_mac_tailscale_host': host})
                if ok:
                    run_play(directory, tasks=[tasks[check], deploy_task], variables=defaults)
                else:
                    with self.assertRaises(AssertionError):
                        run_play(directory, tasks=[tasks[check], deploy_task], variables=defaults)
                self.assertEqual((directory / '.zshrc').exists(), ok)

    def test_health_backup_dir_is_created_and_exported(self):
        # Health's `make backup` without TO= writes to HEALTH_BACKUP_DIR, a folder that must exist
        tasks = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        names = [t.get('name', '') for t in tasks]
        check = tasks[names.index('Assert dotfiles_health_backup_dir is a plain path (written into zshrc)')]
        create = tasks[names.index('Create the Health backup folder')]
        deploy = dict(tasks[names.index('Deploy zshrc')])
        deploy['ansible.builtin.template'] = dict(deploy['ansible.builtin.template'],
                                                  src=str(ROOT / 'roles/dotfiles/templates/zshrc.j2'))
        for value, ok in (('', True), ('~/drive/owner/health', True), ('/Volumes/Backup Disk/health', True),
                          ('relative/dir', False), ('~/$(touch x)', False), ("~/it's", False), ('~/a\nb', False)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                defaults.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': 'Darwin'},
                                 'profile': 'personal', 'packages_gotoolchain': 'local', 'notes_repo_path': name + '/notes',
                                 'dotfiles_health_backup_dir': value.replace('/Volumes', name + '/Volumes')})
                if not ok:
                    with self.assertRaises(AssertionError):
                        run_play(directory, tasks=[check, create, deploy], variables=defaults)
                    self.assertFalse((directory / '.zshrc').exists())
                    continue
                run_play(directory, tasks=[check, create, deploy], variables=defaults)
                zshrc = (directory / '.zshrc').read_text()
                if not value:
                    self.assertNotIn('HEALTH_BACKUP_DIR', zshrc)
                    continue
                want = value.replace('~', name, 1) if value.startswith('~') else value.replace('/Volumes', name + '/Volumes')
                self.assertTrue(Path(want).is_dir())
                self.assertEqual(Path(want).stat().st_mode & 0o777, 0o700)
                exported = subprocess.run(['zsh', '-fc', re.search(r'^export HEALTH_BACKUP_DIR=.*$', zshrc, re.M).group(0)
                                           + '; print -r -- "$HEALTH_BACKUP_DIR"'], capture_output=True, text=True).stdout
                self.assertEqual(exported.strip(), want)

    def test_rendered_shell_accounts_arguments_and_environment(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
            defaults.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': 'Linux'},
                             'profile': 'work', 'packages_gotoolchain': 'local', 'antigravity_personal2_enabled': True,
                             # rendering only: a real work machine is refused these by pre_flight_checks
                             'claude_personal2_instance_enabled': True, 'codex_personal2_enabled': True,
                             'claude_runtime_config_dir': name + "/runtime path's config",
                             'claude_work_config_dir': name + "/work account's config",
                             'notes_repo_path': name + '/notes'})
            config = directory / 'zshrc'
            run_play(directory, tasks=[{'name': 'Render production shell', 'ansible.builtin.template': {
                'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                variables=defaults)
            subprocess.run(['zsh', '-n', str(config)], check=True)
            if shutil.which('go'):
                go_env = directory / 'goenv'
                go_env.write_text('GONOSUMDB=*\nGOPRIVATE=stale.invalid\n')
                go_exports = '\n'.join(line for line in config.read_text().splitlines()
                                        if line.startswith(('export GONOSUMDB=', 'export GOPRIVATE=')))
                effective = subprocess.run(['zsh', '-f', '-c', go_exports + '\ncommand go env GONOSUMDB GOPRIVATE'],
                    cwd=directory, env=dict(os.environ, GOENV=str(go_env), GOTOOLCHAIN='local'),
                    capture_output=True, text=True, check=True)
                self.assertEqual(effective.stdout.splitlines(), ['none', 'none'])
            # Load the actual launcher block without starting plugins, tool hooks or compinit.
            content = config.read_text()
            launchers = content[content.index('claude_check_base_url()'):content.index('# --- Device access')]
            # An agent's shell snapshot drops _-prefixed functions, so a launcher calling one fails there.
            self.assertEqual(re.findall(r'^_\w*\(\)', launchers, re.M), [])
            binary_dir = directory / 'bin'
            binary_dir.mkdir()
            recorder = '#!/usr/bin/env python3\nimport os,sys,json\nprint(json.dumps({"tool":os.path.basename(sys.argv[0]),"args":sys.argv[1:],"env":{k:v for k,v in os.environ.items() if k.startswith(("CLAUDE_","ANTHROPIC_","GOOGLE_","CODEX_","OPENAI_","DBUS_","AGY_","TMPDIR"))}}))\n'
            for tool in ['claude', 'codex', 'agy']:
                path = binary_dir / tool
                path.write_text(recorder)
                path.chmod(0o700)
            work_env = Path(defaults['claude_runtime_config_dir']) / 'work-env'
            work_env.parent.mkdir(parents=True)
            production = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
            run_play(directory, tasks=[next(t for t in production if t.get('name') == 'Deploy Claude work-env file')],
                     variables=defaults)
            probe = directory / 'probe.zsh'
            probe.write_text(launchers + '''
cper 'argument with spaces'
cper2 second
cwork third
oper fourth
owork fifth
gper sixth
gper2 seventh
oper2 eighth
print -r -- "PARENT:$CLAUDE_CODE_USE_VERTEX:$CODEX_HOME:$ANTHROPIC_API_KEY:${DBUS_SESSION_BUS_ADDRESS-unset}:$TMPDIR"
''')
            env = dict(os.environ, HOME=name, DBUS_SESSION_BUS_ADDRESS='fixture-bus', PATH=str(binary_dir) + ':' + os.environ['PATH'],
                       CLAUDE_CODE_USE_VERTEX='1', CODEX_HOME='original', ANTHROPIC_API_KEY='fixture-key',
                       ANTHROPIC_AUTH_TOKEN='fixture-token', GOOGLE_APPLICATION_CREDENTIALS='/fixture/adc',
                       OPENAI_API_KEY='fixture-openai', ANTHROPIC_BASE_URL='', TMPDIR='fixture-tmp')
            (Path(name) / '.gemini-per2').mkdir()
            (Path(name) / '.gemini-per2').chmod(0o755)  # gper2 must tighten an existing dir
            result = subprocess.run(['zsh', '-f', str(probe)], env=env, capture_output=True, text=True, check=True)
            rows = result.stdout.splitlines()
            records = [json.loads(line) for line in rows[:-1]]
            self.assertEqual(records[0]['args'][-1], 'argument with spaces')
            self.assertEqual(records[0]['args'],
                             ['--remote-control', '--dangerously-skip-permissions', '--chrome', 'argument with spaces'])
            self.assertEqual(records[1]['args'], ['--remote-control', '--dangerously-skip-permissions', 'second'])
            self.assertEqual(records[2]['args'], ['--remote-control', '--dangerously-skip-permissions', 'third'])
            for record in records[3:5]:
                self.assertEqual(record['args'][:2], ['--ask-for-approval=never', '--sandbox=danger-full-access'])
            self.assertEqual(records[0]['env']['CLAUDE_CONFIG_DIR'], name + '/.claude')
            self.assertEqual(records[1]['env']['CLAUDE_CONFIG_DIR'], name + '/.claude-per2')
            for record in records[:2]:
                self.assertEqual(record['env']['CLAUDE_CODE_USE_VERTEX'], '0')
                self.assertNotIn('ANTHROPIC_API_KEY', record['env'])
                self.assertNotIn('ANTHROPIC_AUTH_TOKEN', record['env'])
                self.assertNotIn('GOOGLE_APPLICATION_CREDENTIALS', record['env'])
            self.assertEqual(records[2]['env']['CLAUDE_CONFIG_DIR'], defaults['claude_work_config_dir'])
            self.assertEqual(records[2]['env']['CLAUDE_CODE_USE_VERTEX'], '1')
            self.assertEqual(records[3]['env']['CODEX_HOME'], name + '/.codex-personal')
            self.assertNotIn('OPENAI_API_KEY', records[3]['env'])
            self.assertEqual(records[4]['env']['CODEX_HOME'], name + '/.codex')
            self.assertEqual(records[5]['tool'], 'agy')
            self.assertEqual(records[6]['tool'], 'agy')
            self.assertEqual(records[6]['args'], ['--gemini_dir=' + name + '/.gemini-per2',
                                                  '--mode=accept-edits', '--dangerously-skip-permissions', 'seventh'])
            self.assertEqual(records[6]['env']['DBUS_SESSION_BUS_ADDRESS'], 'unix:path=/dev/null')
            self.assertNotIn('AGY_CLI_FORCE_FILE_TOKEN_STORAGE', records[6]['env'])  # Linux: the null bus separates it
            self.assertEqual(oct((Path(name) / '.gemini-per2').stat().st_mode & 0o777), '0o700')
            self.assertEqual(records[7]['env']['CODEX_HOME'], name + '/.codex-personal2')
            self.assertEqual(records[7]['args'], ['--ask-for-approval=never', '--sandbox=danger-full-access', 'eighth'])
            self.assertNotIn('OPENAI_API_KEY', records[7]['env'])
            self.assertEqual(oct((Path(name) / '.codex-personal2').stat().st_mode & 0o777), '0o700')
            self.assertEqual(rows[-1], 'PARENT:1:original:fixture-key:fixture-bus:fixture-tmp')
            # Codex and agy get the on-disk agent temp root; Claude takes it from its settings, the caller keeps its own
            for record in records[3:8]:
                self.assertEqual(record['env']['TMPDIR'], name + '/tmp/t', record['tool'])
            for record in records[:3]:
                self.assertEqual(record['env']['TMPDIR'], 'fixture-tmp')
            self.assertEqual(oct((Path(name) / 'tmp/t').stat().st_mode & 0o777), '0o700')
            # Only listed plugin repositories load as plugins, from any subdirectory or linked worktree.
            git_env = dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
            listed = directory / 'src/CHANGE_ME/claude-skills'
            unlisted = directory / 'src/CHANGE_ME/claude-skills-fork'
            for repo in [listed, unlisted]:
                (repo / 'skills/notes').mkdir(parents=True)
                subprocess.run(['git', 'init', '-q', str(repo)], env=git_env, check=True)
                subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t.invalid',
                                'commit', '-q', '--allow-empty', '-m', 'init'], env=git_env, check=True)
            nested = listed / 'scratch-clone'
            subprocess.run(['git', 'init', '-q', str(nested)], env=git_env, check=True)
            worktree = directory / 'elsewhere/skills-wt'
            subprocess.run(['git', '-C', str(listed), 'worktree', 'add', '-q', str(worktree)], env=git_env, check=True)
            probe.write_text(launchers + '\ncper\ncper2\ncwork\n')
            for cwd, expected in [(listed / 'skills/notes', ['--plugin-dir', os.path.realpath(listed)]),
                                  (worktree, ['--plugin-dir', os.path.realpath(worktree)]),
                                  (nested, []), (unlisted, []), (directory, [])]:
                with self.subTest(cwd=str(cwd)):
                    dev = subprocess.run(['zsh', '-f', str(probe)], cwd=cwd, env=git_env,
                                         capture_output=True, text=True, check=True)
                    for index, line in enumerate(dev.stdout.splitlines()):
                        chrome = ['--chrome'] if index == 0 else []  # cper alone
                        self.assertEqual(json.loads(line)['args'],
                                         ['--remote-control', '--dangerously-skip-permissions', *expected, *chrome])
            # Exercise the extra shell parsing level used by tmux with the same custom paths.
            tmux = binary_dir / 'tmux'
            tmux.write_text('#!/usr/bin/env python3\nimport os,sys,subprocess\n'
                            'raise SystemExit(subprocess.call([os.environ["FIXTURE_ZSH"],"-f","-c",sys.argv[-1]]))\n')
            tmux.chmod(0o700)
            (binary_dir / 'zsh').write_text('#!/bin/sh\nexit 0\n')
            (binary_dir / 'zsh').chmod(0o700)
            probe.write_text(launchers + '\ncw\ncwt fixture-worktree\n')
            tmux_result = subprocess.run([shutil.which('zsh'), '-f', str(probe)],
                env=dict(env, FIXTURE_ZSH=shutil.which('zsh'), CLAUDE_CODE_USE_VERTEX='0'),
                capture_output=True, text=True, check=True)
            tmux_records = [json.loads(line) for line in tmux_result.stdout.splitlines()]
            self.assertEqual(len(tmux_records), 2)
            for record in tmux_records:
                self.assertEqual(record['env']['CLAUDE_CONFIG_DIR'], defaults['claude_work_config_dir'])
                self.assertEqual(record['env']['CLAUDE_CODE_USE_VERTEX'], '1')
                self.assertNotIn('ANTHROPIC_API_KEY', record['env'])
            self.assertEqual(tmux_records[0]['args'], ['--remote-control'])
            self.assertEqual(tmux_records[1]['args'], ['--remote-control', '--worktree', 'fixture-worktree'])
            defaults['ansible_facts']['system'] = 'Darwin'
            run_play(directory, tasks=[{'name': 'Render work macOS ' + rc, 'ansible.builtin.template': {
                'src': str(ROOT / f'roles/dotfiles/templates/{rc}.j2'), 'dest': str(directory / rc), 'mode': '0600'}}
                for rc in ['zshrc', 'zshenv']], variables=defaults)
            subprocess.run(['zsh', '-n', str(config)], check=True)
            content = config.read_text()
            self.assertIn('gper2()', content)  # macOS too: agy's file token store keeps it out of gper's Keychain item
            # macOS keeps its per-user TMPDIR: zshenv finds podman's machine socket through it
            self.assertIn('agent_tmpdir() { :; }', content)
            self.assertNotIn('TMPDIR="$HOME/tmp/t"', content)
            defaults['ansible_facts']['system'] = 'Linux'
            defaults['antigravity_personal2_enabled'] = False  # a personal machine that turns gper2 off
            run_play(directory, tasks=[{'name': 'Render Linux zshrc without personal2', 'ansible.builtin.template': {
                'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                variables=defaults)
            self.assertNotIn('gper2()', config.read_text())
            defaults['ansible_facts']['system'] = 'Darwin'
            # A login shell: ~/.zshenv, then /etc/zprofile's path_helper puts the system directories first, then .zshrc.
            brew = directory / 'brew'
            (brew / 'opt/coreutils/libexec/gnubin').mkdir(parents=True)
            zshenv = directory / 'zshenv'
            zshenv.write_text(zshenv.read_text().replace('/opt/homebrew', str(brew)))
            lines = content.splitlines()
            first = next(i for i, line in enumerate(lines) if '_laptop_path' in line and not line.startswith('#'))
            last = next(i for i, line in enumerate(lines) if line.startswith('typeset -U path PATH'))
            effective_path = subprocess.check_output([shutil.which('zsh'), '-f', '-c',
                'source "$1"; PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH\n'
                + '\n'.join(lines[first:last + 1]) + '\nprint -r -- "$PATH"', 'zsh', str(zshenv)],
                env={'HOME': name, 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}, text=True).strip().split(':')
            self.assertEqual(effective_path[0], name + '/.local/bin')
            self.assertLess(effective_path.index(name + '/go/bin'), effective_path.index(f'{brew}/bin'))
            self.assertLess(effective_path.index(f'{brew}/opt/coreutils/libexec/gnubin'), effective_path.index('/bin'))
            self.assertLess(effective_path.index(f'{brew}/bin'), effective_path.index('/usr/bin'))
            self.assertEqual(len(effective_path), len(set(effective_path)))
            launchers = content[content.index('claude_check_base_url()'):content.index('# --- Device access')]
            probe.write_text(launchers + '\ncwork mac-work\noper mac-personal\ngper2 mac-second\n'
                             + 'print -r -- "PARENT:${AGY_CLI_FORCE_FILE_TOKEN_STORAGE-unset}"\n')
            mac_result = subprocess.run([shutil.which('zsh'), '-f', str(probe)], env=env,
                                        capture_output=True, text=True, check=True)
            mac_rows = mac_result.stdout.splitlines()
            mac_records = [json.loads(line) for line in mac_rows[:-1]]
            self.assertEqual(mac_rows[-1], 'PARENT:unset')  # the file-store switch stays with gper2's agy
            self.assertEqual(mac_records[2]['args'], ['--gemini_dir=' + name + '/.gemini-per2',
                                                      '--mode=accept-edits', '--dangerously-skip-permissions', 'mac-second'])
            # one login file in gper2's home, not the Keychain item gper's login uses; the session bus is left alone
            self.assertEqual(mac_records[2]['env']['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'], '1')
            self.assertEqual(mac_records[2]['env']['DBUS_SESSION_BUS_ADDRESS'], 'fixture-bus')
            self.assertEqual(mac_records[0]['env']['CLAUDE_CONFIG_DIR'], defaults['claude_work_config_dir'])
            self.assertEqual(mac_records[0]['args'][-1], 'mac-work')
            self.assertEqual(mac_records[1]['env']['CODEX_HOME'], name + '/.codex-personal')
            defaults.update({'profile': 'personal', 'claude_personal2_instance_enabled': False,
                             'ansible_facts': {'user_dir': name, 'system': 'Darwin'}})
            run_play(directory, tasks=[{'name': 'Render personal macOS shell', 'ansible.builtin.template': {
                'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                variables=defaults)
            subprocess.run(['zsh', '-n', str(config)], check=True)
            personal = config.read_text()
            for function in ['cwork()', 'owork()', 'cper2()']:
                self.assertNotIn(function, personal)
            self.assertIn('oper()', personal)

    def test_personal2_launchers_follow_profile_by_default(self):
        """cper2, oper2 and gper2 (another person's accounts) render on personal machines only, from profile alone."""
        for profile, system, expected in [('work', 'Linux', []), ('work', 'Darwin', []),
                                          ('personal', 'Linux', ['cper2()', 'oper2()', 'gper2()']),
                                          ('personal', 'Darwin', ['cper2()', 'oper2()', 'gper2()'])]:
            with self.subTest(profile=profile, system=system), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                defaults.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': system},
                                 'profile': profile, 'packages_gotoolchain': 'local', 'notes_repo_path': name + '/notes',
                                 'claude_runtime_config_dir': name + '/.config/claude'})
                config = directory / 'zshrc'
                run_play(directory, tasks=[{'name': 'Render zshrc', 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                    variables=defaults)
                content = config.read_text()
                self.assertEqual([f for f in ['cper2()', 'oper2()', 'gper2()'] if f in content], expected)
                for word in ['per2', 'personal2'] if profile == 'work' else []:
                    self.assertNotIn(word, content)

    def test_cper_starts_with_chrome_where_the_agents_profile_is_used_without_asking(self):
        for variables, chrome in [({'profile': 'work'}, True), ({'profile': 'personal'}, False),
                                  ({'profile': 'work', 'agents_chrome_ask_first': True}, False),
                                  ({'profile': 'work', 'agents_chrome_ask_first': 'maybe'}, False),
                                  ({'profile': 'work', 'agents_chrome_context': 'personal'}, False),
                                  ({'profile': 'personal', 'agents_chrome_ask_first': 'no'}, True),
                                  ({'profile': 'work', 'dotfiles_claude_chrome': False}, False)]:
            with self.subTest(**variables), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                defaults = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                defaults.update({'ansible_managed': 'test', 'ansible_facts': {'user_dir': name, 'system': 'Linux'},
                                 'packages_gotoolchain': 'local', 'notes_repo_path': name + '/notes',
                                 'claude_runtime_config_dir': name + '/.config/claude', **variables})
                config = directory / 'zshrc'
                run_play(directory, tasks=[{'name': 'Render zshrc', 'ansible.builtin.template': {
                    'src': str(ROOT / 'roles/dotfiles/templates/zshrc.j2'), 'dest': str(config), 'mode': '0600'}}],
                    variables=defaults)
                (line,) = [row for row in config.read_text().splitlines() if row.startswith('cper()')]
                self.assertEqual(' --chrome ' in line, chrome, line)

    def test_backup_legacy_links_private_state_and_external_link_rejection(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            fixture = directory / 'fixture'
            fixture.mkdir()
            scripts = directory / 'project/scripts'
            scripts.mkdir(parents=True)
            shutil.copy(ROOT / 'scripts/backup.sh', scripts / 'backup.sh')
            shutil.copy(ROOT / 'scripts/vault-path.sh', scripts / 'vault-path.sh')
            shutil.copy(ROOT / 'scripts/verify-vault-stub.py', scripts / 'verify-vault-stub.py')
            (scripts.parent / 'config.yml').write_text("dotfiles_github_user: !unsafe 'fixture-owner'\n")
            vault = runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault'](
                scripts.parent, 'secrets/vault.yml')
            vault.write_text('vault_placeholder: "encrypt-me"\nvault_key: ""\n')
            dotfiles = fixture / '.dotfiles'
            dotfiles.mkdir()
            (dotfiles / '.zshrc').write_text('local alias\n')
            (fixture / '.zshrc').symlink_to(dotfiles / '.zshrc')
            ssh = fixture / '.ssh'
            ssh.mkdir()
            (dotfiles / 'ssh_config').write_text('Host fixture\n')
            (ssh / 'config').symlink_to(dotfiles / 'ssh_config')
            (ssh / 'id_ed25519_sk_yk0.priv').write_text('fixture private handle\n')
            (ssh / 'id_ed25519_sk_yk0.pub').write_text('fixture public handle\n')
            (ssh / 'alternate-key').write_text('fixture alternate key\n')
            outside = directory / 'outside'
            outside.write_text('outside\n')
            external_home = directory / 'external-home'
            external_home.mkdir()
            (external_home / 'auth.json').write_text('external fixture auth\n')
            (fixture / '.codex-personal').symlink_to(external_home)
            gpg = fixture / '.gnupg/public-keys.d'
            gpg.mkdir(parents=True)
            (gpg / 'pubring.db').symlink_to(outside)
            agents = fixture / '.local/share/laptop-setup/launchd'
            agents.mkdir(parents=True)
            (agents / 'com.fixture-owner.claude-queue.plist').write_text('fixture plist\n')
            (fixture / '.vimrc').symlink_to(outside)
            (fixture / '.codex').mkdir()
            (fixture / '.codex/config.toml').write_text('model = "fixture"\n')
            memory = fixture / '.claude-per2/projects/fixture/memory'
            memory.mkdir(parents=True)
            (memory / 'MEMORY.md').write_text('fixture memory\n')
            (memory.parent / 'transcript.jsonl').write_text('private transcript\n')
            (fixture / '.codex/skills').mkdir()
            (fixture / '.codex/skills/outside').symlink_to(outside)
            binary_dir = directory / 'bin'
            binary_dir.mkdir()
            getent = binary_dir / 'getent'
            getent.write_text('#!/bin/sh\nprintf "%s\\n" ' + shlex.quote('fixture:x:1000:1000::' + str(fixture) + ':/bin/zsh') + '\n')
            getent.chmod(0o700)
            date = binary_dir / 'date'
            date.write_text('#!/bin/sh\necho fixture-timestamp\n')
            date.chmod(0o700)
            env = dict(os.environ, HOME=str(fixture), PATH=str(binary_dir) + ':' + os.environ['PATH'])
            result = subprocess.run(['bash', str(scripts / 'backup.sh')], env=env, capture_output=True, text=True, check=True)
            backup = next(fixture.glob('laptop-setup-backup-*'))
            self.assertEqual((backup / '.zshrc').read_text(), 'local alias\n')
            self.assertFalse((backup / '.zshrc').is_symlink())
            self.assertEqual((backup / '.ssh/config').read_text(), 'Host fixture\n')
            for filename in ['id_ed25519_sk_yk0.priv', 'id_ed25519_sk_yk0.pub', 'alternate-key']:
                self.assertTrue((backup / '.ssh' / filename).is_file())
                self.assertEqual((backup / '.ssh' / filename).stat().st_mode & 0o777, 0o600)
            self.assertFalse((backup / '.vimrc').exists())
            self.assertTrue((backup / '.claude-per2/projects/fixture/memory/MEMORY.md').is_file())
            self.assertFalse((backup / '.claude-per2/projects/fixture/transcript.jsonl').exists())
            self.assertFalse((backup / '.codex/skills/outside').exists())
            self.assertFalse((backup / '.codex-personal/auth.json').exists())
            self.assertFalse((backup / '.gnupg/public-keys.d/pubring.db').exists())
            self.assertTrue((backup / '.local/share/laptop-setup/launchd/com.fixture-owner.claude-queue.plist').exists())
            self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
            self.assertEqual((backup / '.codex/config.toml').stat().st_mode & 0o777, 0o600)
            self.assertIn('skipping external', result.stderr)
            duplicate = subprocess.run(['bash', str(scripts / 'backup.sh')], env=env,
                                       capture_output=True, text=True)
            self.assertNotEqual(duplicate.returncode, 0)
            self.assertIn('destination already exists', duplicate.stderr)
            # A pre-existing destination symlink must not receive credential writes.
            shutil.rmtree(backup)
            backup.symlink_to(external_home)
            redirected = subprocess.run(['bash', str(scripts / 'backup.sh')], env=env,
                                        capture_output=True, text=True)
            self.assertNotEqual(redirected.returncode, 0)
            self.assertFalse((external_home / '.codex/config.toml').exists())
            vault.write_text('vault_placeholder: "encrypt-me"\nvault_key: fixture-secret\n')
            rejected = subprocess.run(['bash', str(scripts / 'backup.sh'), '--dry-run'],
                                      env=env, capture_output=True, text=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertNotIn('fixture-secret', rejected.stdout + rejected.stderr)

    def test_metadata_dirty_worktree_refs_and_remote_redaction(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            repo = directory / 'repo'
            repo.mkdir()
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(repo), *args], env=env, text=True)
            git('init', '-q')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@example.invalid')
            git('config', 'core.hooksPath', '/dev/null')
            (repo / 'tracked').write_text('old\n')
            git('add', 'tracked')
            git('commit', '-qm', 'fixture')
            git('remote', 'add', 'origin', 'https://user:fixture-secret@example.invalid/repo.git?token=fixture-token')
            git('remote', 'add', 'helper', 'https::https://user:helper-secret@example.invalid/repo.git?token=helper-token#private')
            (repo / 'tracked').write_text('changed\n')
            (repo / 'untracked').write_text('untracked content\n')
            git('worktree', 'add', '-qb', 'local-only', str(directory / 'worktree'))
            unborn = directory / 'unborn'
            subprocess.run(['git', 'init', '-q', str(unborn)], env=env, check=True)
            (unborn / 'draft').write_text('local work without any commits\n')
            config_repo = directory / '.claude'
            subprocess.run(['git', 'init', '-q', str(config_repo)], env=env, check=True)
            nested_cache = config_repo / 'cache/plugin'
            subprocess.run(['git', 'init', '-q', str(nested_cache)], env=env, check=True)
            output = directory / 'report.json'
            subprocess.run([sys.executable, str(ROOT / 'scripts/migration-inventory.py'), str(directory),
                            '--output', str(output)], env=env, check=True, capture_output=True)
            report = json.loads(output.read_text())
            self.assertNotIn('helper-secret', output.read_text())
            self.assertNotIn('helper-token', output.read_text())
            self.assertFalse(report['errors'])
            self.assertEqual(len(report['repositories']), 4)
            main = next(r for r in report['repositories'] if r['path'].endswith('/repo'))
            self.assertEqual(main['modified'], 1)
            self.assertEqual(main['untracked'], 1)
            self.assertTrue(any(r['gitfile'] for r in report['repositories']))
            empty = next(r for r in report['repositories'] if r['path'].endswith('/unborn'))
            self.assertTrue(any(r['path'].endswith('/.claude') for r in report['repositories']))
            self.assertFalse(any(r['path'].endswith('/cache/plugin') for r in report['repositories']))
            self.assertIsNone(empty['head'])
            self.assertEqual(empty['untracked'], 1)
            self.assertTrue(any(b['branch'] == 'local-only' for b in main['branches']))
            self.assertEqual(main['remotes']['origin'], 'https://example.invalid/repo.git')
            self.assertNotIn('fixture-secret', output.read_text())
            self.assertNotIn('fixture-token', output.read_text())
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            before = output.read_bytes()
            repeated = subprocess.run([sys.executable, str(ROOT / 'scripts/migration-inventory.py'), str(directory),
                                       '--output', str(output)], env=env, capture_output=True, text=True)
            self.assertNotEqual(repeated.returncode, 0)
            self.assertIn('FileExistsError', repeated.stderr)
            self.assertEqual(output.read_bytes(), before)

    def test_failed_change_count_keeps_repository_row(self):
        with tempfile.TemporaryDirectory() as name:
            repo = Path(name) / 'repo'
            repo.mkdir()
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(repo), *args], env=env, text=True)
            git('init', '-q')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@example.invalid')
            git('config', 'filter.fixture.clean', 'cat')
            git('config', 'filter.fixture.required', 'true')
            (repo / '.gitattributes').write_text('big.bin filter=fixture\n')
            (repo / 'big.bin').write_text('data\n')
            git('add', '.gitattributes', 'big.bin')
            git('commit', '-qm', 'fixture')
            git('remote', 'add', 'origin', 'https://example.invalid/repo.git')
            # A required clean filter that fails (a missing git-lfs binary) makes git diff exit 128.
            git('config', 'filter.fixture.clean', 'false')
            os.utime(repo / 'big.bin', (0, 0))
            output = Path(name) / 'report.json'
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/migration-inventory.py'), str(repo),
                                     '--output', str(output)], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            report = json.loads(output.read_text())
            self.assertEqual(len(report['repositories']), 1)
            row = report['repositories'][0]
            self.assertIsNone(row['modified'])
            self.assertEqual(row['remotes']['origin'], 'https://example.invalid/repo.git')
            self.assertTrue(any('probe failed' in e['error'] for e in report['errors']))

    def test_odd_remote_urls_keep_the_row_and_never_leak_passwords(self):
        with tempfile.TemporaryDirectory() as name:
            repo = Path(name) / 'repo'
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
            subprocess.run(['git', 'init', '-q', str(repo)], env=env, check=True)
            remotes = {'badport': 'https://example.invalid:70000/repo.git',
                       'digits': 'https://fixture-user:12/secretTail@example.invalid/repo.git',
                       'slash': 'https://fixture-user:pa/ssTail@example.invalid/repo.git',
                       'plain': 'https://example.invalid:8443/repo.git'}
            for remote, url in remotes.items():
                subprocess.run(['git', '-C', str(repo), 'remote', 'add', remote, url], env=env, check=True)
            output = Path(name) / 'report.json'
            subprocess.run([sys.executable, str(ROOT / 'scripts/migration-inventory.py'), str(repo),
                            '--output', str(output)], env=env, check=True, capture_output=True)
            report = json.loads(output.read_text())
            self.assertEqual(len(report['repositories']), 1)
            self.assertEqual(report['repositories'][0]['remotes'], {
                'badport': '<unparseable url>', 'digits': '<ambiguous url>',
                'slash': 'https://example.invalid/repo.git', 'plain': 'https://example.invalid:8443/repo.git'})
            for secret in ['fixture-user', 'secretTail', 'ssTail']:
                self.assertNotIn(secret, output.read_text())


class CompatibilityLinkTests(unittest.TestCase):
    """Run the production link tasks with temporary homes; never use host clones or registry credentials."""

    def repo_links(self, directory, repos, available=None, check=False):
        production = yaml.safe_load((ROOT / 'roles/git_repos/tasks/main.yml').read_text())
        names = ['Assert repository link paths are safe', 'Set available repo destinations fact',
                 'Create repository compatibility links']
        tasks = [dict(task) for task in production if task.get('name') in names]
        self.assertEqual([task['name'] for task in tasks], names)
        tasks[-1]['ansible.builtin.include_tasks'] = str(ROOT / 'roles/git_repos/tasks/link.yml')
        results = [{'item': repo, 'failed': repo['dest'] not in (available or [])} for repo in repos]
        return run_play(directory, tasks=tasks, variables={
            'ansible_facts': {'user_dir': str(directory)}, 'git_repos_base_dir': str(directory / 'src'),
            'git_repos_list': repos, 'git_repos_filtered': repos, 'git_repos_clone_results': {'results': results},
            '_git_repos_origins': {'results': []}},
            extra_args=['--check'] if check else [])

    def test_repo_links_create_once_and_keep_an_existing_root_mode(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            clone = directory / 'src/group/repo'
            clone.mkdir(parents=True)
            repos = [{'dest': 'group/repo', 'link': '~/konflux/repo'}]
            self.repo_links(directory, repos, ['group/repo'])
            self.assertEqual((directory / 'konflux/repo').readlink(), clone)
            self.assertEqual((directory / 'konflux').stat().st_mode & 0o777, 0o700)
            self.assertIn('changed=0', self.repo_links(directory, repos, ['group/repo']))
            # an existing ~/konflux keeps its mode
            (directory / 'konflux/repo').unlink()
            (directory / 'konflux').chmod(0o755)
            self.repo_links(directory, repos, ['group/repo'])
            self.assertEqual((directory / 'konflux').stat().st_mode & 0o777, 0o755)
            self.assertEqual((directory / 'konflux/repo').readlink(), clone)

    def test_repo_links_preserve_conflicts_and_warn_with_a_fix(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            clone = directory / 'src/group/repo'
            clone.mkdir(parents=True)
            root = directory / 'konflux'
            root.mkdir()
            (root / 'file').write_text('keep')
            (root / 'folder').mkdir()
            (directory / 'elsewhere').mkdir()
            (root / 'wrong-link').symlink_to(directory / 'elsewhere')
            (root / 'dangling-link').symlink_to(directory / 'missing')
            paths = ['file', 'folder', 'wrong-link', 'dangling-link']
            before = {path: (root / path).lstat() for path in paths}
            out = self.repo_links(directory, [{'dest': 'group/repo', 'link': '~/konflux/' + path}
                                              for path in paths], ['group/repo'])
            for path in paths:
                self.assertIn('WARNING: ' + str(root / path), ' '.join(out.split()))
                after = (root / path).lstat()
                self.assertEqual(after[:7], before[path][:7])
                self.assertEqual(after.st_mtime_ns, before[path].st_mtime_ns)
                self.assertEqual(after.st_ctime_ns, before[path].st_ctime_ns)
            self.assertIn('move or remove', out)
            self.assertEqual((root / 'file').read_text(), 'keep')

    def test_repo_links_compare_the_link_text_not_its_resolved_path(self):
        # ~/src a symlink: the correct link must not warn on every run (stat's lnk_source is the resolved path)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            (directory / 'real/group/repo').mkdir(parents=True)
            (directory / 'src').symlink_to(directory / 'real')
            repos = [{'dest': 'group/repo', 'link': '~/konflux/repo'}]
            self.repo_links(directory, repos, ['group/repo'])
            out = self.repo_links(directory, repos, ['group/repo'])
            self.assertNotIn('WARNING', out)
            self.assertIn('changed=0', out)

    def test_repo_links_refuse_a_symlinked_root(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            (directory / 'src/group/repo').mkdir(parents=True)
            (directory / 'outside').mkdir()
            (directory / 'konflux').symlink_to(directory / 'outside')
            out = self.repo_links(directory, [{'dest': 'group/repo', 'link': '~/konflux/repo'}], ['group/repo'])
            self.assertIn('WARNING: ' + str(directory / 'konflux') + ' is a symlink', ' '.join(out.split()))
            self.assertEqual(list((directory / 'outside').iterdir()), [])

    def test_repo_links_skip_failed_clones_missing_keys_and_check_mode(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            repos = [{'dest': 'failed', 'link': '~/konflux/failed'}, {'dest': 'plain'},
                     {'dest': 'fresh', 'link': '~/konflux/fresh'}]
            self.repo_links(directory, repos[:2], ['plain'])
            self.assertFalse((directory / 'konflux').exists())
            self.repo_links(directory, repos, ['plain', 'fresh'], check=True)
            self.assertFalse((directory / 'konflux').exists())
            self.assertFalse((directory / 'src').exists())

    # Links a tampered local_repos.yml could use to run code: PATH, hooks, agent settings, config files.
    BAD_LINKS = [None, False, 7, '', 'relative/repo', '~someone/repo', '~/', '~/konflux', '~/konflux/', '~/konflux//x',
                 '~/konflux/.x', '~/konflux/a/b', '~/konflux/../bin', '~/konflux/x/', '/etc/repo', '~/bin', '~/go/bin',
                 '~/a/.ssh', '~/.ssh/authorized_keys', '~/.config/x', '~/src/repo/.githooks', '~/src/repo/.claude',
                 '/x\\y', '~/konflux/x\x00', '~/konflux/x\n', '~/konflux/x ', '~/konflux/{{ x }}',
                 '~/konflux/{% x %}', '~/konflux/x y', '~/konflux/ｘ']

    def test_repo_link_validation_rejects_unsafe_paths_before_writes(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            # template markers fail Ansible's own templating first; parse-config and the SSTI guard stop them earlier
            for link in [x for x in self.BAD_LINKS if not (isinstance(x, str) and '{' in x)] + [str(directory / 'konflux/repo')]:
                with self.subTest(link=link), self.assertRaisesRegex(
                        AssertionError, failed_task('Assert repository link paths are safe')):
                    self.repo_links(directory, [{'dest': 'repo', 'link': link}], ['repo'])
            self.assertFalse((directory / 'src').exists())
            self.assertFalse((directory / 'konflux').exists())

    def test_local_repo_link_validation_runs_before_ansible_templates(self):
        spec = importlib.util.spec_from_file_location('config_parser_links', ROOT / 'scripts/parse-config.py')
        parser = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(parser)
        for link in self.BAD_LINKS + [os.path.expanduser('~/konflux/repo')]:
            with self.subTest(link=link):
                found = parser.local_repos_violations({'git_repos_local': [{'dest': 'group/repo', 'link': link}]})
                self.assertTrue(found, link)
        for link in ['~/konflux/konflux-release-data', '~/konflux/a.b_c-1']:
            self.assertEqual(parser.local_repos_violations({
                'git_repos_local': [{'dest': 'group/repo', 'link': link}]}), [])
        # the two validators must accept the same set
        task = next(t for t in yaml.safe_load((ROOT / 'roles/git_repos/tasks/main.yml').read_text())
                    if t.get('name') == 'Assert repository link paths are safe')
        pattern = re.search(r"is match\('\^(.*)\\Z'\)", ' '.join(task['ansible.builtin.assert']['that'])).group(1)
        self.assertEqual(pattern, parser.LINK_PATTERN.pattern)

    def docker_links(self, directory, **overrides):
        production = yaml.safe_load((ROOT / 'roles/containers/tasks/main.yml').read_text())
        start = next(i for i, task in enumerate(production) if task.get('name') == 'Stat auth.json')
        end = next(i for i, task in enumerate(production) if task.get('name') == 'Link Docker registry config')
        tasks = [dict(task) for task in production[start:end + 1]]
        tasks[-1]['ansible.builtin.include_tasks'] = str(ROOT / 'roles/containers/tasks/docker-config-link.yml')
        variables = yaml.safe_load((ROOT / 'roles/containers/defaults/main.yml').read_text())
        variables.update({'ansible_facts': {'user_dir': str(directory)}, 'is_linux': True, **overrides})
        return run_play(directory, tasks=[{'name': 'Registry auth and Docker config fixture', 'block': tasks,
                        'environment': {'PATH': str(directory / 'bin') + ':' + os.environ['PATH']}}],
                        variables=variables, extra_args=['--check'] if overrides.get('check') else [])

    def test_docker_link_uses_first_vault_login_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            auth = directory / '.config/containers/auth.json'
            auth.parent.mkdir(parents=True)
            tools = directory / 'bin'
            tools.mkdir()
            podman = tools / 'podman'
            podman.write_text('#!/bin/sh\nif [ "$4" = --get-login ]; then\n'
                              '  [ -f "$3" ] || exit 1\n  echo fixture\nelse\n  : > "$3"\nfi\n')
            podman.chmod(0o700)
            variables = {'registry_tokens': [{'registry': 'registry.example.invalid',
                                             'username': 'fixture', 'token': 'fixture'}]}
            self.docker_links(directory, **variables)
            link = directory / '.docker/config.json'
            self.assertEqual(link.readlink(), auth)
            self.assertEqual(link.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(auth.stat().st_mode & 0o777, 0o600)
            self.assertIn('changed=0', self.docker_links(directory, **variables))

    def test_docker_link_preserves_existing_configs_and_warns(self):
        for kind in ['file', 'directory', 'wrong-link', 'dangling-link']:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                auth = directory / 'auth.json'
                auth.touch()
                link = directory / '.docker/config.json'
                link.parent.mkdir()
                if kind == 'file':
                    link.write_text('keep')
                elif kind == 'directory':
                    link.mkdir()
                else:
                    other = directory / 'other'
                    if kind == 'wrong-link':
                        other.touch()
                    link.symlink_to(other)
                before = link.lstat()
                out = self.docker_links(directory, containers_auth_file=str(auth))
                after = link.lstat()
                self.assertEqual(after[:7], before[:7])
                self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
                self.assertEqual(after.st_ctime_ns, before.st_ctime_ns)
                for text in ['WARNING:', str(link), 'oc image extract', 'SRM preflight', 'podman logins']:
                    self.assertIn(text, ' '.join(out.split()))
                if kind == 'file':
                    self.assertEqual(link.read_text(), 'keep')

    def test_docker_link_never_follows_or_remodes_the_docker_directory(self):
        for kind in ['symlink', 'file', 'existing-0755']:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                auth = directory / 'auth.json'
                auth.touch()
                docker = directory / '.docker'
                elsewhere = directory / 'elsewhere'
                elsewhere.mkdir()
                elsewhere.chmod(0o755)
                if kind == 'symlink':
                    docker.symlink_to(elsewhere)
                elif kind == 'file':
                    docker.write_text('keep')
                else:
                    docker.mkdir()
                    docker.chmod(0o755)
                out = self.docker_links(directory, containers_auth_file=str(auth))
                if kind == 'existing-0755':
                    self.assertEqual((docker / 'config.json').readlink(), auth)
                    self.assertEqual(docker.stat().st_mode & 0o777, 0o755)
                else:
                    self.assertIn('WARNING: ' + str(docker) + ' is ' + ('a symlink' if kind == 'symlink'
                                                                         else 'not a directory'), ' '.join(out.split()))
                    self.assertEqual(list(elsewhere.iterdir()), [])
                    self.assertEqual(elsewhere.stat().st_mode & 0o777, 0o755)
                if kind == 'file':
                    self.assertEqual(docker.read_text(), 'keep')

    def test_docker_link_skips_missing_auth_disabled_nonlinux_and_check_mode(self):
        for case in ['missing-auth', 'disabled', 'nonlinux', 'check']:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                auth = directory / 'auth.json'
                if case != 'missing-auth':
                    auth.touch()
                variables = {'containers_auth_file': str(auth)}
                variables.update({'containers_docker_config_link': False} if case == 'disabled' else {})
                variables.update({'is_linux': False} if case == 'nonlinux' else {})
                variables.update({'check': True} if case == 'check' else {})
                self.docker_links(directory, **variables)
                self.assertFalse((directory / '.docker').exists())


if __name__ == '__main__':
    unittest.main()
