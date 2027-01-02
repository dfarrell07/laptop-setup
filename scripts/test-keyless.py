#!/usr/bin/env python3
"""Key selection and secret loading regressions, using isolated fixtures only."""
import importlib.util
import json
import os
import re
import shlex
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('rollout', ROOT / 'scripts/rollout.py')
rollout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollout)


class SelectionTests(unittest.TestCase):
    def fields(self, tags=('all',), skipped=(), config=None, linux=True):
        catalog, _ = rollout.load_catalog()
        return rollout.secret_fields(catalog, list(catalog), tags, skipped, config or {}, linux)

    def test_no_eager_password_in_config(self):
        self.assertNotIn('vault_password_file', (ROOT / 'ansible.cfg').read_text())

    def test_secret_is_reserved(self):
        self.assertIn('secret', rollout.RESERVED)

    def test_default_full_selection_needs_secret_fields(self):
        self.assertIn('vault_codex_api_key', self.fields())
        self.assertIn('vault_registry_tokens', self.fields())

    def test_personal_codex_and_disabled_logins_are_keyless(self):
        self.assertEqual(self.fields(('codex',), config={'profile': 'personal'}), [])
        self.assertEqual(self.fields(('codex',), config={'codex_work_login_enabled': False}), [])
        self.assertEqual(self.fields(('containers',), config={'containers_registry_login_enabled': False}), [])

    def test_nonsecret_chunk_needs_no_key(self):
        self.assertEqual(self.fields(('common', 'packages')), [])

    def test_dotfiles_template_uses_only_presence_marker(self):
        source = (ROOT / 'roles/dotfiles/templates/gitconfig.j2').read_text()
        self.assertNotIn('_secrets', source)
        self.assertIn('_dotfiles_signing_ready', source)

    def test_remote_hardening_skipping_grub_needs_no_secret(self):
        self.assertEqual(self.fields(('common', 'system'), skipped=['sys_optional'],
                                     config={'system_grub_password_enabled': False}), [])

    def test_status_needs_includes_all_four_values(self):
        catalog, _ = rollout.load_catalog()
        rows = rollout.status_table(catalog, list(catalog), linux=True)
        self.assertIn('needs', rows[0])
        for name, need in [('packages', 'root'), ('ssh_client', 'key'), ('containers', 'both'), ('desktop', 'root')]:
            self.assertRegex(next(row for row in rows if ' ' + name + ' ' in row), r'\s' + need + r'\s')

    def test_all_root_tasks_carry_the_become_skip_tag(self):
        def walk(tasks, inherited=()):
            for task in tasks:
                tags = set(inherited) | set(task.get('tags', []))
                if task.get('become') is True:
                    self.assertIn('become', tags, task.get('name'))
                for key in ('block', 'rescue', 'always'):
                    walk(task.get(key, []), tags)
        for filename in ('roles/desktop/tasks/main.yml', 'roles/packages/tasks/install_dnf_packages.yml',
                         'roles/packages/tasks/install_brew.yml'):
            walk(yaml.safe_load((ROOT / filename).read_text()))

    def test_no_task_is_both_secret_and_root_only(self):
        # owner-todo offers NOKEY=1 for a root-only rerun and NOSUDO=1 for a key-only one: both rely on the secret and the
        # root-only (become) tasks being apart in the chunks that can run without sudo, the Play 2 roles. Walk each from
        # its main.yml through static imports, carrying tags and become from blocks, imports and apply:.
        class Loader(yaml.SafeLoader):
            pass
        Loader.add_multi_constructor('!', lambda loader, suffix, node: None)

        def as_list(value):
            return value if isinstance(value, list) else [] if value is None else [value]

        seen, checked = set(), []

        def walk(tasks, where, tags, root):
            for task in as_list(tasks):
                if not isinstance(task, dict):
                    continue
                applied = task.get('apply') if isinstance(task.get('apply'), dict) else {}
                mine = set(tags) | set(as_list(task.get('tags'))) | set(as_list(applied.get('tags')))
                became = root or task.get('become') is True or applied.get('become') is True or 'become' in mine
                checked.append(where)
                self.assertFalse(became and 'secret' in mine, f"{where}: {task.get('name')}")
                for key in ('block', 'rescue', 'always'):
                    walk(task.get(key), where, mine, became)
                for key in ('import_tasks', 'include_tasks', 'ansible.builtin.import_tasks', 'ansible.builtin.include_tasks'):
                    target = task.get(key)
                    target = target.get('file') if isinstance(target, dict) else target
                    if isinstance(target, str) and '{' not in target:
                        path = (where.parent / target).resolve()
                        if path.is_file() and (path, frozenset(mine), became) not in seen:
                            seen.add((path, frozenset(mine), became))
                            walk(yaml.load(path.read_text(), Loader=Loader), path, mine, became)

        plays = yaml.load((ROOT / 'site.yml').read_text(), Loader=Loader)
        user = next(play for play in plays if play.get('become') is False and play.get('hosts') == 'localhost')
        roles = [entry['role'] if isinstance(entry, dict) else entry for entry in user['roles']]
        self.assertIn('containers', roles)
        for role in roles:
            main = ROOT / 'roles' / role / 'tasks/main.yml'
            if main.is_file():
                walk(yaml.load(main.read_text(), Loader=Loader), main, set(), False)
        self.assertIn(ROOT / 'roles/common/tasks/rootless_podman.yml', {Path(w) for w in checked})

    def test_secret_skip_never_requires_fields(self):
        for skipped in ('secret', 'all', 'tagged'):
            with self.subTest(skipped=skipped):
                self.assertEqual(self.fields(skipped=[skipped]), [])

    def test_only_selected_ssh_tasks_require_authentication_key(self):
        self.assertNotIn('vault_ssh_auth_key_pub', self.fields(('codex',)))
        self.assertNotIn('vault_ssh_auth_key_pub', self.fields(('codex',), skipped=['ssh_client']))

    def test_bad_optional_switch_is_rejected_even_without_key(self):
        with self.assertRaises(rollout.RolloutError):
            self.fields(skipped=['secret'], config={'acli_login_enabled': 'garbage'})

    def test_role_tags_select_their_secret_fields(self):
        self.assertIn('vault_ssh_auth_key', self.fields(('common', 'ssh')))

    def test_agents_chunk_loads_the_optional_review_token_field(self):
        # work profile reads it by default; personal reads no vault for it unless swarm_gh_token_enabled says so
        for tags in (('agents',), ('claude',), ('swarm_gh',)):
            for config, expected in (({'profile': 'work'}, True), ({}, True), ({'profile': 'personal'}, False),
                                     ({'profile': 'personal', 'swarm_gh_token_enabled': True}, True),
                                     ({'profile': 'work', 'swarm_gh_token_enabled': 'false'}, False)):
                with self.subTest(tags=tags, config=config):
                    fields = self.fields(tags, config=config)
                    self.assertEqual('vault_gh_review_token' in fields, expected, fields)
        with self.assertRaises(rollout.RolloutError):
            self.fields(('agents',), config={'swarm_gh_token_enabled': 'maybe'})
        catalog, _ = rollout.load_catalog()
        enabled = list(catalog)
        self.assertFalse(rollout.needs_key(catalog, enabled, 'agents', {'profile': 'personal'}, linux=False))
        self.assertTrue(rollout.needs_key(catalog, enabled, 'agents', {'profile': 'personal', 'swarm_gh_token_enabled': True}, linux=False))
        self.assertTrue(rollout.needs_key(catalog, enabled, 'agents', {'profile': 'work'}, linux=False))
        # the task include follows the same switch, so a personal apply does not even try the token
        include = next(task for task in yaml.safe_load((ROOT / 'roles/claude/tasks/swarm_gh.yml').read_text())
                       if task.get('ansible.builtin.include_tasks', {}).get('file') == 'swarm_gh_token.yml')
        self.assertEqual(include['when'], 'swarm_gh_token_enabled | bool')
        self.assertNotIn('vault_gh_review_token', self.fields(('common', 'packages')))
        # an empty or absent value must not fail the load: the field is exempt from the key and non-empty assertions
        tasks = {task['name']: task for task in yaml.safe_load((ROOT / 'common/tasks/load_secrets.yml').read_text())}

        def exempt(expression):
            listed = re.search(r"difference\(\[([^\]]*)\]\)", expression)
            return listed is not None and "'vault_gh_review_token'" in listed.group(1)
        presence = tasks['Refuse the stub or missing selected fields before any provisioning write']
        self.assertTrue(any('_secret_fields' in line and exempt(line) for line in presence['ansible.builtin.assert']['that']))
        scalar = tasks['Validate each selected scalar secret']
        self.assertTrue(exempt(scalar['loop']))
        # and when it is set, its shape is checked, for this field only
        shape = tasks['Validate the optional review-agent GitHub token when set']
        self.assertIn('github_pat_', json.dumps(shape['ansible.builtin.assert']['that']))
        self.assertIn("'vault_gh_review_token' in _secrets", shape['when'])

    def test_notes_toggle_and_role_selector(self):
        self.assertEqual(self.fields(('notes',), config={'notes_enabled': False}), [])
        self.assertEqual(self.fields(('notes',), config={'notes_enabled': True}),
                         ['vault_notes_transcrypt_password'])

    def test_drive_can_authorize_first_machine_without_a_seed_token(self):
        fields = self.fields(('drive_sync',), config={'profile': 'personal', 'drive_sync_accounts': ['owner'],
                                                     'drive_sync_seed_tokens': False})
        self.assertEqual(fields, ['vault_drive_oauth_client_id', 'vault_drive_oauth_client_secret'])

    def test_drive_pull_only_accounts_need_the_oauth_client_on_any_profile_and_never_a_token(self):
        client = ['vault_drive_oauth_client_id', 'vault_drive_oauth_client_secret']
        for profile in ('work', 'personal'):
            fields = self.fields(('drive_sync',), config={'profile': profile, 'drive_sync_readonly_accounts': ['owner']})
            self.assertEqual(fields, client, profile)
        # with write accounts too, the seed token follows the write accounts' rule only
        both = {'profile': 'personal', 'drive_sync_accounts': ['a'], 'drive_sync_readonly_accounts': ['b']}
        self.assertEqual(self.fields(('drive_sync',), config=both), client + ['vault_drive_tokens'])
        self.assertEqual(self.fields(('drive_sync',), config={**both, 'drive_sync_seed_tokens': False}), client)
        self.assertEqual(self.fields(('drive_sync',), config={'profile': 'work', 'drive_sync_accounts': ['a'],
                                                             'drive_sync_readonly_accounts': ['b']}), client)
        self.assertEqual(self.fields(('drive_sync',), config={'profile': 'work', 'drive_sync_readonly_accounts': ['owner'],
                                                             'drive_sync_oauth_enabled': False}), [])
        self.assertEqual(self.fields(('drive_sync',), config={'profile': 'work', 'drive_sync_readonly_accounts': []}), [])

    def test_disabled_macos_machine_has_no_registry_secret_tasks(self):
        self.assertEqual(self.fields(('containers',), config={'containers_macos_machine_enabled': False}, linux=False), [])

    def test_effective_registry_list_controls_macos_secret_selection(self):
        for config, required in [({'profile': 'personal'}, False),
                                 ({'profile': 'work', 'containers_macos_machine_registries': []}, False),
                                 ({'profile': 'personal', 'containers_macos_machine_registries': ['registry.example.test']}, True)]:
            with self.subTest(config=config):
                self.assertEqual('vault_registry_tokens' in self.fields(('containers',), config=config, linux=False), required)

    def test_grub_csb_host_probe_matches_unit_and_ca_criteria(self):
        from unittest import mock
        with tempfile.TemporaryDirectory(prefix='keyless-csb-facts-') as directory:
            root = Path(directory)
            release = root / 'os-release'
            release.write_text('ID="rhel"\n')
            ca = root / 'Root-CA.pem'
            ca.write_text('fixture CA')
            anchors = root / 'anchors'
            anchors.mkdir()
            real_path = Path
            def path(value):
                return {'/etc/os-release': release,
                        '/etc/pki/ca-trust/source/anchors': anchors}.get(str(value), real_path(value))
            with mock.patch.object(rollout, 'Path', side_effect=path), \
                    mock.patch.object(rollout, 'load_yaml', return_value={'csb_ca_cert_paths': [str(ca)]}), \
                    mock.patch.object(rollout.subprocess, 'run') as probe:
                probe.return_value = subprocess.CompletedProcess([], 0, 'fapolicyd.service disabled', '')
                self.assertFalse(rollout.host_grub_eligible())
                probe.return_value = subprocess.CompletedProcess([], 0, '0 unit files listed', '')
                self.assertTrue(rollout.host_grub_eligible())
                release.write_text('ID=fedora\n')
                self.assertTrue(rollout.host_grub_eligible())

    def test_needs_key_follows_the_fields_a_one_chunk_apply_selects(self):
        catalog, _ = rollout.load_catalog()
        enabled = list(catalog)
        # agents: the API key and Jira token are work-profile secrets; a personal apply loads no vault, so asks no touch
        self.assertTrue(rollout.needs_key(catalog, enabled, 'agents', {'profile': 'work'}, linux=False))
        self.assertFalse(rollout.needs_key(catalog, enabled, 'agents', {'profile': 'personal'}, linux=False))
        self.assertTrue(rollout.needs_key(catalog, enabled, 'ssh_client', {'profile': 'personal'}, linux=False))
        self.assertFalse(rollout.needs_key(catalog, enabled, 'desktop', {'profile': 'work'}, linux=False))  # no secrets
        # the same selection chunk_args makes
        tags, skip = rollout.chunk_selection(catalog, 'agents')
        args = rollout.chunk_args(catalog, enabled, 'agents', linux=False)
        self.assertEqual(args[:2], ['--tags', tags])
        self.assertEqual(args[3].split(','), skip + ['become'])
        # a setting it cannot judge counts as needing the key
        self.assertTrue(rollout.needs_key(catalog, enabled, 'agents', {'codex_enabled': 'maybe'}, linux=False))

    def test_grub_host_eligibility_overrides_enabled_toggle(self):
        catalog, _ = rollout.load_catalog()
        self.assertEqual(rollout.secret_fields(catalog, list(catalog), ['sys_optional'],
                         config={'system_grub_password_enabled': True}, linux=True, grub_eligible=False), [])

    def test_platform_and_grub_toggle(self):
        for config in ({'system_grub_password_enabled': False}, {}):  # removal needs the key, not a hash
            self.assertEqual(self.fields(('sys_optional',), config=config), ['grub_password_removal'])
        self.assertEqual(self.fields(('sys_optional',), config={'system_grub_password_enabled': True}, linux=False), [])
        self.assertEqual(self.fields(('sys_optional',), skipped=['ssh_client'],
                                     config={'system_grub_password_enabled': True}), ['vault_grub_password_hash'])


class StaticTests(unittest.TestCase):
    def test_ci_without_a_base_checks_only_the_head_commit(self):
        # History before the stub migration holds an old-format vault; a manual run has no base to start from.
        workflow = (ROOT / '.github/workflows/linting.yml').read_text()
        self.assertIn('git rev-list -1 "$VAULT_HISTORY_HEAD"', workflow)
        self.assertNotIn('git rev-list "$VAULT_HISTORY_HEAD"', workflow)

    def test_disabled_grub_removal_suppresses_previous_password(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/grub_password.yml').read_text())
        removal = next(t for t in tasks if 'Remove the dedicated password hook' in t['name'])
        legacy = next(t for t in tasks if 'Remove only the legacy' in t['name'])
        for task in (removal, legacy):
            self.assertIs(task.get('diff'), False)
            self.assertIs(task.get('no_log'), True)
            self.assertIn('secret', task['tags'])
        self.assertIn('not system_grub_password_enabled', removal['when'])
        enable = next(t for t in tasks if 'Add root to superusers' in t['name'])
        self.assertEqual(enable['ansible.builtin.copy']['dest'], removal['ansible.builtin.file']['path'])
        self.assertIn('system_grub_password_enabled', enable['when'])
        # A missing or edited marker must never authorize removing a user's root credentials.
        stanza = ('set superusers="root"\npassword_pbkdf2 root grub.pbkdf2.sha512.200000.ABCD.ABCD\n')
        self.assertIsNone(re.search(legacy['ansible.builtin.replace']['regexp'], stanza, re.MULTILINE))

    def test_csb_audit_preflight_is_keyless(self):
        source = (ROOT / 'Makefile').read_text()
        target = source.split('csb-audit:', 1)[1].split('\n\n', 1)[0]
        self.assertNotIn('guard-not-root preflight', target)
        self.assertIn('scripts/preflight.sh --no-key', target)


    def test_alias_map_reserves_fields_once_and_leaves_accounts_public(self):
        mapping = json.loads((ROOT / 'scripts/secret-vars.json').read_text())
        self.assertEqual(len(mapping), len(set(mapping.values())))
        self.assertNotIn('drive_sync_accounts', mapping)
        import re
        fields = set()
        for filename in (ROOT / 'roles').rglob('*'):
            if filename.suffix in ('.yml', '.j2') and filename.is_file():
                fields.update(re.findall(r'_secrets\.(vault_[a-z0-9_]+)', filename.read_text()))
        self.assertEqual(set(mapping.values()), fields)
        spec = importlib.util.spec_from_file_location('keyless_policy', ROOT / 'scripts/parse-config.py')
        policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(policy)
        self.assertEqual(policy.policy_violations({'drive_sync_accounts': ['owner']}), [])

    def test_credential_inputs_and_results_use_protected_registers(self):
        roles = ('notes', 'ssh', 'drive_sync', 'codex')
        paths = [p for role in roles for p in (ROOT / 'roles' / role / 'tasks').rglob('*.yml')]
        paths.append(ROOT / 'roles/claude/tasks/acli.yml')
        containers = list((ROOT / 'roles/containers/tasks').rglob('*.yml'))
        def walk(tasks, all_registers):
            for task in tasks:
                direct = {k: v for k, v in task.items() if k not in ('block', 'rescue', 'always')}
                credential_input = any(name in json.dumps(direct) for name in ('containers_auth_file', '_secrets'))
                if task.get('register') and (all_registers or credential_input or 'secret' in task.get('tags', [])):
                    self.assertTrue(task['register'].startswith('_'), task['register'])
                for key in ('block', 'rescue', 'always'):
                    walk(task.get(key, []), all_registers)
        for path in paths + containers:
            with self.subTest(path=path.relative_to(ROOT)):
                walk(yaml.safe_load(path.read_text()) or [], path in paths)

    def test_namespace_readers_are_secret_tagged_including_templates(self):
        failures = []
        def walk(tasks, inherited, filename):
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                tags = inherited | set(task.get('tags', []))
                direct = {k: v for k, v in task.items() if k not in ('block', 'rescue', 'always')}
                reads = '_secrets.' in json.dumps(direct) or '_secrets[' in json.dumps(direct)
                template = task.get('ansible.builtin.template', {})
                if isinstance(template, dict) and isinstance(template.get('src'), str):
                    role_root = ROOT / 'roles' / filename.relative_to(ROOT / 'roles').parts[0]
                    path = role_root / 'templates' / template['src']
                    if path.is_file() and '_secrets' in path.read_text():
                        reads = True
                if reads and 'secret' not in tags:
                    failures.append(str(filename.relative_to(ROOT)) + ': ' + task.get('name', '?'))
                if 'secret' in tags and task.get('register') and not task['register'].startswith('_'):
                    failures.append(str(filename.relative_to(ROOT)) + ': unprotected credential register ' + task['register'])
                for section in ('block', 'rescue', 'always'):
                    walk(task.get(section, []), tags, filename)
        for filename in sorted((ROOT / 'roles').glob('*/tasks/**/*.yml')):
            walk(yaml.safe_load(filename.read_text()) or [], set(), filename)
        for filename in sorted((ROOT / 'common/tasks').rglob('*.yml')):
            walk(yaml.safe_load(filename.read_text()) or [], set(), filename)
        self.assertEqual(failures, [])

    def test_each_catalog_secret_flag_matches_its_roles_and_task_imports(self):
        # The optional dependency closure is checked separately by selection tests.
        # These booleans describe tasks hosted by each chunk itself.
        catalog, _ = rollout.load_catalog()
        roles = {'ssh_client': ['ssh'], 'ssh_authorized_keys': ['ssh'], 'dotfiles': ['dotfiles'],
                 'repos': ['git_repos', 'notes'], 'agents': ['claude', 'codex', 'antigravity']}
        for name, entry in catalog.items():
            with self.subTest(chunk=name):
                found = False
                for role in roles.get(name, [] if name.startswith('sys_') else [name]):
                    for filename in (ROOT / 'roles' / role / 'tasks').glob('*.yml'):
                        found |= '_secrets.' in filename.read_text()
                    for filename in (ROOT / 'roles' / role / 'templates').glob('*.j2'):
                        found |= '_secrets.' in filename.read_text()
                if name.startswith('sys_'):
                    # sys_optional owns the only system secret consumer, GRUB.
                    def imported_readers(filename, inherited=()):
                        result = set()
                        for task in yaml.safe_load(filename.read_text()) or []:
                            tags = set(inherited) | set(task.get('tags', []))
                            if '_secrets.' in json.dumps(task):
                                result.update(tags)
                            target = task.get('ansible.builtin.import_tasks')
                            if isinstance(target, str) and '{{' not in target:
                                result.update(imported_readers(filename.parent / target, tags))
                        return result
                    found = name in imported_readers(ROOT / 'roles/system/tasks/main.yml')
                self.assertIs(type(entry.get('secrets')), bool)
                self.assertEqual(entry['secrets'], found)


class GrubProtectionTests(unittest.TestCase):
    def test_enabled_to_disabled_nokey_preserves_all_deployed_protection(self):
        import copy
        source = yaml.safe_load((ROOT / 'roles/system/tasks/grub_password.yml').read_text())
        with tempfile.TemporaryDirectory(prefix='keyless-grub-disable-') as directory:
            root = Path(directory)
            tasks = [copy.deepcopy(t) for t in source if 'secret' in t.get('tags', []) and 'ansible.builtin.assert' not in t]
            for task in tasks:
                for module in ('ansible.builtin.copy', 'ansible.builtin.stat', 'ansible.builtin.replace', 'ansible.builtin.file'):
                    args = task.get(module, {})
                    for field in ('path', 'dest'):
                        if field in args:
                            args[field] = str(root / Path(args[field]).name)
                    args.pop('owner', None)
                    args.pop('group', None)
            variables = dict(system_grub_password_enabled=True, system_is_container=False, csb_rhel=False,
                             is_dnf=True, _secrets={'vault_grub_password_hash': '.'.join(
                                 ['grub', 'pbkdf2', 'sha512', '200000', os.urandom(8).hex(), os.urandom(32).hex()])})
            # A GRUB retry must leave unrelated handlers queued until the end of the play.
            tasks.insert(0, {'ansible.builtin.debug': {'msg': 'queue'}, 'changed_when': True, 'notify': 'Unrelated'})
            tasks.append({'ansible.builtin.assert': {'that': 'unrelated_ran is not defined'}})
            cfg = root / 'grub.cfg'
            play = root / 'play.yml'
            regen = yaml.safe_load((ROOT / 'roles/system/tasks/grub_regenerate.yml').read_text())[0]
            regen.pop('become')
            regen['ansible.builtin.shell'] = 'test ! -e fail && echo {{ system_grub_password_enabled }} > grub.cfg'
            (root / 'grub_regenerate.yml').write_text(yaml.safe_dump([regen]))
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars': variables, 'tasks': tasks, 'handlers': [
                    {'name': 'Unrelated', 'ansible.builtin.set_fact': {'unrelated_ran': True}}]}]))
            (root / 'ansible.cfg').write_text('[defaults]\ninterpreter_python = auto_silent\n')
            env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
            env.update(ANSIBLE_CONFIG=str(root / 'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(root / 'local'),
                       ANSIBLE_REMOTE_TEMP=str(root / 'remote'))
            command = [str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local', str(play)]
            custom = root / '40_custom'
            header = '#!/bin/sh\nexec tail -n +3 $0\n'
            legacy = ('# GRUB bootloader password protection (CIS 1.4.2)\nset superusers="root"\n'
                      'password_pbkdf2 root grub.pbkdf2.sha512.200000.ABCD.ABCD\n')
            site = 'set superusers="admin"\npassword_pbkdf2 admin site-value\nmenuentry fixture {\n  echo fixture\n}\n'
            custom.write_text(header + legacy + site)
            # Fail regeneration after all hook changes. The next run has no file changes to trigger it.
            failure = root / 'fail'
            failure.touch()
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Regenerate GRUB configuration', result.stdout + result.stderr)
            self.assertEqual(custom.read_text(), header + site)
            self.assertFalse(cfg.exists())
            failure.unlink()
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(cfg.exists(), 'unchanged hooks must retry failed regeneration')
            failure.touch()  # a clean run must skip regeneration
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            failure.unlink()
            self.assertIn('RUNNING HANDLER [Unrelated]', result.stdout)
            password = root / '40_laptop_setup_password'
            self.assertIn(variables['_secrets']['vault_grub_password_hash'], password.read_text())
            # grub-mkconfig concatenates the hooks' output in filename order.
            generated = ''.join(subprocess.check_output(['sh', p], text=True) for p in sorted((custom, password)))
            checker = shutil.which('grub2-script-check') or shutil.which('grub-script-check')
            if checker:
                subprocess.run([checker], input=generated, text=True, check=True)
            users = ''
            for value in re.findall(r'^set superusers="(.*)"$', generated, re.MULTILINE):
                users = value.replace('${superusers}', users)
            self.assertEqual(users.split(), ['admin', 'root'])
            # Simulate a legacy deployment also present when disabling.
            custom.write_text(header + legacy + site)
            protected = [custom, root / '41_protect_entries', cfg, password]
            before = [(p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in protected]
            disable = command + ['-e', json.dumps({'system_grub_password_enabled': False})]
            result = subprocess.run(disable + ['--skip-tags', 'secret'], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(all(p.exists() for p in protected), result.stdout + result.stderr)
            self.assertEqual([(p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in protected], before)
            result = subprocess.run(disable, cwd=root, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)  # stub vault: no key, no removal
            self.assertEqual([(p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in protected], before)
            result = subprocess.run(disable + ['-e', '{"_secrets_vault_encrypted": true}'], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(custom.read_text(), header + site)
            self.assertFalse(password.exists())
            self.assertFalse((root / '41_protect_entries').exists())
            self.assertNotEqual(cfg.read_bytes(), before[2][0])


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='keyless-wrapper-_')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for filename in ('scripts/verify-ansible-args.sh', 'scripts/parse-config.py', 'scripts/rollout.py',
                         'scripts/secret-vars.json', 'group_vars/all/rollout.yml'):
            dest = self.root / filename
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / filename, dest)
        (self.root / 'scripts/verify-collections.sh').write_text('#!/bin/sh\nexit 0\n')
        (self.root / 'scripts/verify-collections.sh').chmod(0o755)
        (self.root / 'inventory').mkdir()
        (self.root / 'inventory/localhost.yml').write_text('all:\n  hosts:\n    localhost: {}\n')
        (self.root / 'secrets').mkdir()
        (self.root / 'secrets/vault.yml').write_text('vault_placeholder: encrypt-me\n')
        (self.root / 'site.yml').write_text('[]\n')
        (self.root / 'ansible.cfg').write_text('[defaults]\ninventory = inventory/\n')
        (self.root / '.gitignore').write_text('.venv/\nconfig.yml\n')
        self.bin = self.root / '.venv/bin'
        self.bin.mkdir(parents=True)
        # A wrapper, not a symlink: macOS loses a venv when its python is run through a symlink elsewhere.
        (self.bin / 'python3').write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        (self.bin / 'python3').chmod(0o700)
        self.command = self.bin / 'ansible-playbook'
        self.command.write_text('#!' + sys.executable + '\nimport json, os, subprocess, sys\n'
                                'helper = os.environ.get("ANSIBLE_VAULT_PASSWORD_FILE")\n'
                                'print(json.dumps(dict(helper=helper, args=sys.argv[1:])), flush=True)\n'
                                'if helper: subprocess.run([helper], stdout=subprocess.DEVNULL, check=True)\n')
        self.command.chmod(0o755)
        # These commits belong to a throwaway fixture, never the implementation checkout.
        for arguments in (['init', '-q'], ['add', '.'], ['commit', '-qm', 'fixture']):
            subprocess.run(['git', '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.test',
                            '-c', 'commit.gpgsign=false', *arguments], cwd=self.root,
                           env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1'),
                           capture_output=True, check=True)
        self.marker = self.root / 'tmp/helper-called'
        (self.root / 'tmp').mkdir()
        self.helper = self.root / 'scripts/vault-pass.sh'
        self.helper.write_text('#!/bin/sh\ntouch ' + str(self.marker) + '\necho fixture-password\n')
        self.helper.chmod(0o700)

    def run_wrapper(self, args, config=None, nokey=False, fail_helper=False, command=None):
        (self.root / 'config.yml').write_text(yaml.safe_dump(config or {}))
        if fail_helper:
            self.helper.write_text('#!/bin/sh\ntouch ' + str(self.marker) + '\necho UNEXPECTED-HELPER >&2\nexit 91\n')
        if self.marker.exists():
            self.marker.unlink()
        result = subprocess.run([str(self.root / 'scripts/verify-ansible-args.sh'),
                                 str(command or self.command), 'site.yml', *args], cwd=self.root,
                                env=dict(os.environ, NOKEY='1' if nokey else '0'),
                                capture_output=True, text=True, timeout=60)
        return result

    def test_every_nonsecret_chunk_is_keyless_with_a_failing_helper(self):
        catalog, _ = rollout.load_catalog()
        for name, entry in catalog.items():
            if entry['secrets']:
                continue
            with self.subTest(chunk=name):
                args = rollout.chunk_args(catalog, list(catalog), name, linux=True)
                args = [a for a in args if a != '--ask-become-pass']
                result = self.run_wrapper(args + ['--check'], fail_helper=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIsNone(json.loads(result.stdout)['helper'])
                self.assertFalse(self.marker.exists())

    def test_csb_audit_selection_never_calls_helper(self):
        result = self.run_wrapper(['--tags', 'common', '--check', '-v', '--skip-tags', 'become'], fail_helper=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(json.loads(result.stdout)['helper'])
        self.assertFalse(self.marker.exists())

    def test_untrusted_venv_never_starts_before_checkout_guard(self):
        marker = self.root / 'tmp/venv-started'
        python = self.bin / 'python3'
        python.write_text('#!/bin/sh\ncase " $* " in *" -S "*) ;; *) touch ' + str(marker) + ';; esac\n'
                          + 'exec ' + shlex.quote(sys.executable) + ' "$@"\n')
        # The checkout guard must stop before an ordinary venv startup can run .pth files.
        (self.root / 'planted.yml').write_text('fixture: true\n')
        result = self.run_wrapper(['--tags', 'packages'], fail_helper=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists(), result.stdout + result.stderr)

    def commit_fixture_selector(self):
        for arguments in (['add', 'scripts/rollout.py'], ['commit', '-qm', 'fixture host facts']):
            subprocess.run(['git', '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.test',
                            '-c', 'commit.gpgsign=false', *arguments], cwd=self.root,
                           env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1'),
                           capture_output=True, check=True)

    def test_rhel_csb_effective_ca_paths_never_call_helper(self):
        release = self.root / 'tmp/os-release'
        release.write_text('ID=rhel\n')
        anchors = self.root / 'tmp/anchors'
        anchors.mkdir()
        ca = self.root / 'tmp/custom-ca.pem'
        ca.write_text('fixture CA\n')
        systemctl = self.root / 'tmp/systemctl'
        systemctl.write_text('#!/bin/sh\necho fapolicyd.service disabled\n')
        systemctl.chmod(0o755)
        script = self.root / 'scripts/rollout.py'
        source = script.read_text().replace("Path('/etc/os-release')", 'Path(' + repr(str(release)) + ')')
        source = source.replace("Path('/etc/pki/ca-trust/source/anchors')", 'Path(' + repr(str(anchors)) + ')')
        source = source.replace("['systemctl',", '[' + repr(str(systemctl)) + ',')
        script.write_text(source)
        defaults = self.root / 'group_vars/all/vars.yml'
        defaults.write_text(yaml.safe_dump({'csb_ca_cert_paths': [str(self.root / 'missing-ca')]}))
        subprocess.run(['git', 'add', 'group_vars/all/vars.yml'], cwd=self.root, check=True)
        self.commit_fixture_selector()
        for extra in (False, True):
            with self.subTest(extra=extra):
                config = {'system_grub_password_enabled': True,
                          'csb_ca_cert_paths': [str(self.root / 'missing-ca')] if extra else [str(ca)]}
                args = ['--tags', 'sys_optional']
                if extra:
                    # Keep the fixture's absolute path out of the conservative protected-name scan.
                    args += ['-e', json.dumps({'csb_ca_cert_paths': [str(ca.relative_to(self.root))]})]
                result = self.run_wrapper(args, config=config, fail_helper=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIsNone(json.loads(result.stdout)['helper'])
                self.assertFalse(self.marker.exists())

    def test_personal_mac_empty_registries_never_call_helper(self):
        # Override only the fixture's host probe; the wrapper and selector run normally.
        script = self.root / 'scripts/rollout.py'
        script.write_text(script.read_text().replace('def host_is_linux():', 'def host_is_linux():\n    return False\n'))
        self.commit_fixture_selector()
        result = self.run_wrapper(['--tags', 'containers'], config={'profile': 'personal'}, fail_helper=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(json.loads(result.stdout)['helper'])
        self.assertFalse(self.marker.exists())

    def test_explicit_nokey_never_exports_or_calls_helper(self):
        result = self.run_wrapper(['--tags', 'common,ssh', '--skip-tags', 'become'], nokey=True, fail_helper=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(json.loads(result.stdout)['helper'])
        self.assertFalse(self.marker.exists())

    def test_secret_role_gets_exact_pinned_helper(self):
        result = self.run_wrapper(['--tags', 'common,ssh', '--skip-tags', 'become'])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['helper'], str(self.helper))
        self.assertTrue(self.marker.exists())

    def test_disabled_notes_does_not_need_key(self):
        result = self.run_wrapper(['--tags', 'common,notes'], {'notes_enabled': False}, fail_helper=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.marker.exists())

    def test_extra_var_toggle_is_used_including_clustered_options(self):
        for extra in (['-e', 'notes_enabled=true'], ['-vve', 'notes_enabled=true']):
            with self.subTest(extra=extra):
                result = self.run_wrapper(['--tags', 'common,notes', *extra], {'notes_enabled': False})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(self.marker.exists())

    def test_reserved_positive_secret_and_password_options_are_rejected(self):
        for args in (['--tags', 'secret'], ['--tags=secret,packages'], ['--ask-vault-pass'], ['-J'],
                     ['--ask-vault-p'], ['--ask-vault-password'], ['--vault-password-file=x'], ['--vault-id=x']):
            with self.subTest(args=args):
                result = self.run_wrapper(args, fail_helper=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.marker.exists())

    def test_all_former_aliases_and_internal_names_are_rejected(self):
        aliases = list(json.loads((ROOT / 'scripts/secret-vars.json').read_text()))
        for key in aliases + ['vault_unlisted', '_secrets', 'real_user_home', 'is_linux']:
            with self.subTest(key=key):
                result = self.run_wrapper(['-e', json.dumps({key: 'fixture'})], fail_helper=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('rejected', result.stderr)
                self.assertFalse(self.marker.exists())

    def test_preflight_uses_the_same_effective_secret_selection(self):
        source = (ROOT / 'scripts/preflight.sh').read_text()
        block = source.split('# secret-selection: begin\n', 1)[1].split('# secret-selection: end', 1)[0]
        for config, nokey, expected in [({'rollout_enable': ['packages']}, '0', '1'),
                                       ({'rollout_enable': ['ssh_client']}, '0', '0'),
                                       ({}, '1', '1')]:
            with self.subTest(config=config, nokey=nokey):
                (self.root / 'config.yml').write_text(yaml.safe_dump(config))
                script = 'JSON=false PROFILE=work; record() { :; }; SCRIPT_DIR="$1"; NOKEY="$2"\n'
                result = subprocess.run(['bash', '-c', script + block + '\nprintf "%s" "$NOKEY"', 'fixture',
                                         str(self.root / 'scripts'), nokey], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)
                self.assertFalse(self.marker.exists())

    def test_legacy_inventory_vault_is_refused_by_checkout_guard(self):
        legacy = self.root / 'group_vars/all/vault.yml'
        legacy.write_text('$ANSIBLE_VAULT;1.1;AES256\n6162\n')
        result = subprocess.run([sys.executable, '-I', str(self.root / 'scripts/parse-config.py'),
                                 '--vars-files', '--mode', 'check'], cwd=self.root,
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('legacy vault', result.stdout)

    def test_ansible_vault_still_gets_pinned_helper(self):
        command = self.bin / 'ansible-vault'
        shutil.copy2(self.command, command)
        result = self.run_wrapper([], nokey=True, command=command)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['helper'], str(self.helper))
        self.assertTrue(self.marker.exists())


def generated_public_key():
    with tempfile.TemporaryDirectory(prefix='keyless-public-key-') as directory:
        key = Path(directory) / 'key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'fixture', '-f', str(key)], check=True)
        return key.with_suffix('.pub').read_text().strip()


class PublicKeyDecodeTests(unittest.TestCase):
    def test_plain_cert_options_and_decoded_type(self):
        public = generated_public_key()
        with tempfile.TemporaryDirectory(prefix='keyless-cert-') as directory:
            root = Path(directory)
            (root / 'key.pub').write_text(public)
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'fixture', '-f', str(root / 'ca')], check=True)
            subprocess.run(['ssh-keygen', '-q', '-s', str(root / 'ca'), '-I', 'fixture', '-n', 'fixture',
                            str(root / 'key.pub')], check=True)
            cert = (root / 'key-cert.pub').read_text()
            for mode, value, accepted in [('--all', public, True), ('--any', cert, False), ('--all', cert, False),
                                          ('--any', public.replace(' ', '\u00a0', 1), False),
                                          ('--all', '\u00a0' + public, False),
                                          ('--any', 'restrict,command="echo fixture" ' + public, False),
                                          ('--any', 'expiry-time="20000101000000" ' + public, False),
                                          ('--all', 'expiry-time="20000101000000" ' + public, False),
                                          ('--any', 'from="192.0.2.99" ' + public, False),
                                          ('--all', 'from="192.0.2.99" ' + public, False),
                                          ('--any', 'restrict,FROM="192.0.2.99" ' + public, False),
                                          ('--any', 'cert-authority ' + public, False),
                                          *[(mode, option + ' ' + public, False)
                                            for mode in ('--any', '--all')
                                            for option in ('command="/bin/false"', 'no-ptyy', 'restrict', 'no-pty')],
                                          ('--all', 'ssh-ed25519 AAAA fixture', False),
                                          ('--all', public.replace('ssh-ed25519 ', 'sk-ssh-ed25519@openssh.com ', 1), False),
                                          ('--all', public + '\nssh-ed25519 AAAA fixture', False)]:
                with self.subTest(mode=mode, accepted=accepted):
                    result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/validate-ssh-keys.py'), mode],
                                            input=value, text=True, capture_output=True)
                    self.assertEqual(result.returncode == 0, accepted, result.stderr)


class KeylessLockoutTests(unittest.TestCase):
    def run_guard(self, contents=None, symlink=False, replacement=False, tags=('all',)):
        with tempfile.TemporaryDirectory(prefix='keyless-lockout-') as directory:
            root = Path(directory)
            (root / '.ssh').mkdir()
            key = root / '.ssh/authorized_keys'
            if contents is not None:
                if symlink:
                    (root / 'target').write_text(contents)
                    key.symlink_to(root / 'target')
                else:
                    key.write_text(contents)
            tasks = yaml.safe_load((ROOT / 'common/tasks/ssh_lockout_guard.yml').read_text())
            marker = root / 'write-reached'
            tasks += [{'ansible.builtin.copy': {'dest': str(marker), 'content': 'write', 'mode': '0600'}}]
            for task in tasks:
                task['tags'] = ['always']
            play = root / 'play.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars': {'is_linux': True, 'real_user_home': str(root), 'common_project_root': str(ROOT),
                         '_secret_authorized_keys_ready': replacement}, 'tasks': tasks}]))
            (root / 'ansible.cfg').write_text('[defaults]\ninterpreter_python = auto_silent\n')
            env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
            env.update(ANSIBLE_CONFIG=str(root / 'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(root / 'local'),
                       ANSIBLE_REMOTE_TEMP=str(root / 'remote'), SSH_CONNECTION='192.0.2.1 50000 192.0.2.2 22')
            result = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local',
                                     str(play), '--skip-tags', 'secret', '--tags', ','.join(tags)], env=env, cwd=root,
                                    capture_output=True, text=True, timeout=60)
            if contents is not None:
                self.assertEqual(key.read_text(), contents)
            return result, marker.exists()

    def test_keyless_remote_guard_uses_actual_keys_before_any_write(self):
        for contents, accepted in [(None, False), ('ssh-rsa AAAA fixture\n', False),
                                   ('ssh-ed25519 AAAA fixture\n', False),
                                   (generated_public_key() + '\n', True)]:
            with self.subTest(contents=contents):
                result, wrote = self.run_guard(contents)
                self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)
                self.assertIs(wrote, accepted)

    def test_restricted_ed25519_cannot_allow_remote_hardening(self):
        public = generated_public_key()
        for option in ('expiry-time="20000101000000"', 'from="192.0.2.99"',
                       'command="/bin/false"', 'no-ptyy', 'restrict', 'no-pty'):
            with self.subTest(option=option):
                result, wrote = self.run_guard('ssh-rsa AAAA fixture\n' + option + ' ' + public)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(wrote)
                self.assertIn('optionless ed25519', result.stdout)

    def test_optioned_entry_is_kept_when_an_optionless_key_exists(self):
        public = generated_public_key()
        result, wrote = self.run_guard('restrict ' + public + '\n' + public + '\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(wrote)

    def test_future_replacement_cannot_allow_hardening_before_writer(self):
        for tags in (('all',), ('system',), ('sys_remote_access',), ('ssh', 'sys_remote_access')):
            with self.subTest(tags=tags):
                result, wrote = self.run_guard('ssh-rsa AAAA fixture', replacement=True, tags=tags)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(wrote)
                self.assertIn('apply CHUNK=ssh_authorized_keys first', result.stdout)

    def test_authorized_keys_only_selection_can_bootstrap_without_hardening(self):
        result, wrote = self.run_guard(replacement=True, tags=('ssh_authorized_keys',))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(wrote)

    def test_keyless_remote_guard_rejects_symlinked_keys(self):
        result, wrote = self.run_guard('ssh-ed25519 AAAA fixture\n', symlink=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(wrote)


class GitSigningConfigTests(unittest.TestCase):
    def scan(self, root):
        return subprocess.run(['/usr/bin/python3', '-I',
                               str(ROOT / 'roles/dotfiles/files/git-signing-config.py'), str(root)],
                              capture_output=True, text=True, timeout=10)

    def test_absent_or_unsigned_git_config_is_unchanged(self):
        with tempfile.TemporaryDirectory(prefix='unsigned-git-') as directory:
            root = Path(directory)
            self.assertEqual(self.scan(root).returncode, 1)
            gitdir = root / '.config/git'
            gitdir.mkdir(parents=True)
            (root / '.gitconfig').write_text('[include]\n path = missing\n')
            (gitdir / 'config').write_text('[user]\n name = Fixture\n[include]\n path = config-work\n')
            (gitdir / 'config-work').write_text('[user]\n email = work@example.test\n[include]\n path = config\n')
            (gitdir / 'helper').write_text('#!/bin/sh\nexit 1\n')
            self.assertEqual(self.scan(root).returncode, 1)

    def test_textual_policy_includes_false_comments_and_gpg_format(self):
        with tempfile.TemporaryDirectory(prefix='signing-git-') as directory:
            root = Path(directory)
            for text in ('[commit]\n GpgSign = false\n', '# SigningKey was used\n',
                         '# gPg.FoRmAt\n', '[GPG]\n Format = openpgp\n'):
                with self.subTest(text=text):
                    (root / '.gitconfig').write_text(text)
                    result = self.scan(root)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_relative_includes_use_the_symlink_location(self):
        with tempfile.TemporaryDirectory(prefix='symlink-git-') as directory:
            root = Path(directory)
            (root / 'other').mkdir()
            (root / 'other/config').write_text('[include]\n path = policy\n')
            (root / '.gitconfig').symlink_to(root / 'other/config')
            (root / 'policy').write_text('[user]\n SigningKey = fixture\n')
            result = self.scan(root)
            self.assertEqual(result.returncode, 0, result.stderr)


class SigningMigrationTests(unittest.TestCase):
    def test_all_git_configs_preserved_for_unmatched_conditional_include(self):
        self.check_all_git_configs('conditional')

    def test_all_git_configs_preserved_for_config_work_signing(self):
        self.check_all_git_configs('work')

    def test_all_git_configs_preserved_for_textual_signing_mentions(self):
        self.check_all_git_configs('text')

    def test_unsigned_and_absent_configs_still_deploy(self):
        self.check_all_git_configs('unsigned')
        self.check_all_git_configs('absent')

    def check_all_git_configs(self, location):
        import copy
        source = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        for nokey in (False, True):
            with self.subTest(nokey=nokey, location=location), tempfile.TemporaryDirectory(prefix='keyless-all-git-') as directory:
                root = Path(directory).resolve()
                gitdir = root / '.config/git'
                gitdir.mkdir(parents=True)
                policy = root / 'outside/policy with spaces'
                policy.parent.mkdir()
                repository = root / 'work/project'
                repository.mkdir(parents=True)
                subprocess.run(['git', 'init', '-q', str(repository)], check=True)
                (gitdir / 'config').write_text('[user]\n name = Fixture\n')
                (gitdir / 'config-work').write_text('[user]\n email = work@example.test\n')
                (gitdir / 'config-personal').write_text('[user]\n email = personal@example.test\n')
                (root / '.gitconfig').write_text('[user]\n name = Legacy Fixture\n')
                if location == 'conditional':
                    (root / '.gitconfig').write_text('[includeIf "gitdir:' + str(root / 'work') + '/"]\n'
                                                    ' path = ~/outside/first\n')
                    (policy.parent / 'first').write_text('[include]\n path = "policy with spaces"\n')
                    policy.write_text('[commit]\n GpgSign = true\n[tag]\n GpgSign = true\n')
                elif location == 'work':
                    (gitdir / 'config').write_text('[include]\n path = config-work\n')
                    (gitdir / 'config-work').write_text('[commit]\n gpgsign = true\n[tag]\n gpgsign = true\n')
                elif location == 'text':
                    (gitdir / 'nested').mkdir()
                    (gitdir / 'nested/unreferenced').write_text('# GPG.FORMAT was configured here\n')
                if location == 'absent':
                    for path in (root / '.gitconfig', *gitdir.iterdir()):
                        path.unlink()
                protected = [p for p in (root / '.gitconfig', *gitdir.rglob('*')) if p.is_file()]
                protected.extend(p for p in policy.parent.iterdir() if p.is_file())
                before = {p: p.read_bytes() for p in protected}
                before_paths = set(gitdir.rglob('*'))
                # Include the complete signing guard, every Git config template write,
                # and the legacy migration, rather than only the main-config template.
                begin = next(i for i, t in enumerate(source) if t.get('name') ==
                             'Check whether legacy gitconfig requires signing before migration')
                end = next(i for i, t in enumerate(source) if t.get('name') == 'Migrate legacy dotfiles to XDG paths')
                tasks = copy.deepcopy(source[begin:end])
                tasks += copy.deepcopy([t for t in source if 'ansible.builtin.template' in t and
                                        '/.config/git/' in t['ansible.builtin.template'].get('dest', '')])
                self.assertEqual(len([t for t in tasks if 'ansible.builtin.template' in t]), 2)
                for task in tasks:
                    if 'ansible.builtin.template' in task:
                        template = task['ansible.builtin.template']
                        template['src'] = str(ROOT / 'roles/dotfiles/templates') + '/' + template['src']
                    if task.get('ansible.builtin.include_tasks') == 'xdg_migrate.yml':
                        task['ansible.builtin.include_tasks'] = str(ROOT / 'roles/dotfiles/tasks/xdg_migrate.yml')
                        for key, value in task['vars'].items():
                            task['vars'][key] = value.replace('~', str(root), 1)
                variables = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                variables.update(_dotfiles_signing_ready=False, profile='personal',
                                 role_path=str(ROOT / 'roles/dotfiles'), ssh_signing_key_basename='replacement',
                                 ansible_managed='fixture', dotfiles_user_name='Fixture', dotfiles_github_user='fixture',
                                 ansible_facts={'system': 'Linux', 'user_dir': str(root)})
                play = root / 'play.yml'
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                                 'vars': variables, 'tasks': tasks}]))
                (root / 'ansible.cfg').write_text('[defaults]\ninterpreter_python = auto_silent\n')
                env = {k: v for k, v in os.environ.items() if not k.startswith(('ANSIBLE_', 'GIT_CONFIG', 'XDG_CONFIG'))}
                env.update(ANSIBLE_CONFIG=str(root / 'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(root / 'local'),
                           ANSIBLE_REMOTE_TEMP=str(root / 'remote'), HOME=str(root), GIT_CONFIG_NOSYSTEM='1')
                if location == 'conditional':
                    unmatched = subprocess.run(['git', '-C', str(root), 'config', '--get', 'commit.gpgsign'],
                                               env=env, capture_output=True, text=True)
                    self.assertEqual(unmatched.returncode, 1, unmatched.stderr)
                if location in ('conditional', 'work'):
                    for section in ('commit', 'tag'):
                        self.assertEqual(subprocess.check_output(['git', '-C', str(repository), 'config', '--get',
                                                                  section + '.gpgsign'], env=env, text=True).strip(), 'true')
                command = [str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local', str(play)]
                if nokey:
                    command += ['--skip-tags', 'secret']
                result = subprocess.run(command, env=env, cwd=root, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                if location in ('unsigned', 'absent'):
                    for name in ('config', 'config-work', 'config-personal'):
                        self.assertIn('# fixture', (gitdir / name).read_text())
                    self.assertFalse((root / '.gitconfig').exists())
                    self.assertEqual((root / '.gitconfig.pre-xdg-migration').exists(), location == 'unsigned')
                    self.assertNotIn('WARNING: existing Git configuration mentions signing', result.stdout)
                    continue
                after = {p: p.read_bytes() for p in protected if p.exists()}
                self.assertEqual(after, before)
                self.assertEqual(set(gitdir.rglob('*')), before_paths)
                self.assertFalse((root / '.gitconfig.pre-xdg-migration').exists())
                self.assertIn('ssh_client', result.stdout)
                self.assertIn('replacement.pub', result.stdout)
                self.assertIn('allowed_signers', result.stdout)
                if location in ('conditional', 'work'):
                    for section in ('commit', 'tag'):
                        self.assertEqual(subprocess.check_output(['git', '-C', str(repository), 'config', '--get',
                                                                  section + '.gpgsign'], env=env, text=True).strip(), 'true')

    def test_xdg_signing_stays_active_until_replacement_files_exist(self):
        self.check_xdg_signing(included=False)

    def test_xdg_included_signing_preserves_config_until_replacement(self):
        self.check_xdg_signing(included=True)

    def check_xdg_signing(self, included):
        import copy
        source = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        names = {'Check whether legacy gitconfig requires signing before migration',
                 'Record whether existing signing must be preserved', 'Deploy gitconfig'}
        with tempfile.TemporaryDirectory(prefix='keyless-xdg-signing-') as directory:
            root = Path(directory)
            config = root / '.config/git/config'
            config.parent.mkdir(parents=True)
            original = '[commit]\n gpgsign = true\n[tag]\n gpgsign = true\n[gpg]\n format = openpgp\n[user]\n signingkey = fixture-old-key\n'
            if included:
                (root / '.config/git/signing.inc').write_text(original)
                original = '[include]\n path = signing.inc\n'
            config.write_text(original)
            tasks = [copy.deepcopy(t) for t in source if t.get('name') in names]
            for task in tasks:
                template = task.get('ansible.builtin.template')
                if template:
                    template['src'] = str(ROOT / 'roles/dotfiles/templates/gitconfig.j2')
            variables = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
            variables.update(role_path=str(ROOT / 'roles/dotfiles'), profile='personal',
                             _dotfiles_signing_ready=False, ssh_signing_key_basename='replacement',
                             dotfiles_user_name='Fixture', dotfiles_github_user='fixture',
                             dotfiles_user_email_personal='fixture@example.test', ansible_managed='fixture',
                             ansible_facts={'system': 'Linux', 'user_dir': str(root)})
            play = root / 'play.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                             'vars': variables, 'tasks': tasks}]))
            (root / 'ansible.cfg').write_text('[defaults]\ninterpreter_python = auto_silent\n')
            env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
            env.update(ANSIBLE_CONFIG=str(root / 'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(root / 'local'),
                       ANSIBLE_REMOTE_TEMP=str(root / 'remote'))
            for ready in (False, True):
                result = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local',
                                         str(play), '--skip-tags', 'secret', '-e', json.dumps({'_dotfiles_signing_ready': ready})],
                                        env=env, cwd=root, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                if not ready:
                    self.assertEqual(config.read_text(), original)
                else:
                    self.assertIn('signingkey = ~/.ssh/replacement.pub', config.read_text())
                for section in ('commit', 'tag'):
                    self.assertEqual(subprocess.check_output(['git', 'config', '--includes', '--file', str(config),
                                                              '--get', section + '.gpgsign'], text=True).strip(), 'true')


    def test_keyless_preserves_legacy_signing_until_marker_is_ready(self):
        self.check_legacy_signing(included=False)

    def test_legacy_included_signing_preserves_include_until_replacement(self):
        self.check_legacy_signing(included=True)

    def check_legacy_signing(self, included):
        import copy
        source = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        for nokey in (True, False):
            with self.subTest(nokey=nokey), tempfile.TemporaryDirectory(prefix='keyless-xdg-') as directory:
                root = Path(directory)
                before = '[commit]\n gpgsign = true\n'
                if included:
                    (root / 'signing.inc').write_text(before)
                    before = '[include]\n path = signing.inc\n'
                (root / '.gitconfig').write_text(before)
                (root / '.tmux.conf').write_text('fixture tmux\n')
                tasks = []
                for raw in source:
                    if raw.get('name') in ('Check whether legacy gitconfig requires signing before migration',
                                           'Record whether existing signing must be preserved'):
                        tasks.append(copy.deepcopy(raw))
                        continue
                    include = raw.get('ansible.builtin.include_tasks')
                    filename = include.get('file') if isinstance(include, dict) else include
                    if filename != 'xdg_migrate.yml':
                        continue
                    task = copy.deepcopy(raw)
                    path = str(ROOT / 'roles/dotfiles/tasks/xdg_migrate.yml')
                    if isinstance(include, dict):
                        task['ansible.builtin.include_tasks']['file'] = path
                    else:
                        task['ansible.builtin.include_tasks'] = path
                    for entry in task.get('loop', []):
                        for key in ('legacy', 'backup'):
                            entry[key] = entry[key].replace('~', str(root), 1)
                    for key, value in task.get('vars', {}).items():
                        if isinstance(value, str) and value.startswith('~/'):
                            task['vars'][key] = value.replace('~', str(root), 1)
                    tasks.append(task)
                self.assertTrue(tasks)
                play = root / 'play.yml'
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': {'_dotfiles_signing_ready': not nokey, 'role_path': str(ROOT / 'roles/dotfiles'), 'ansible_facts': {'user_dir': str(root)}}, 'tasks': tasks}]))
                (root / 'ansible.cfg').write_text('[defaults]\ninterpreter_python = auto_silent\n')
                env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
                env.update(ANSIBLE_CONFIG=str(root / 'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(root / 'local'),
                           ANSIBLE_REMOTE_TEMP=str(root / 'remote'))
                command = [str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local', str(play)]
                if nokey:
                    command += ['--skip-tags', 'secret']
                result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((root / '.gitconfig').exists(), nokey)
                self.assertFalse((root / '.tmux.conf').exists())
                self.assertEqual((root / ('.gitconfig' if nokey else '.gitconfig.pre-xdg-migration')).read_text(), before)

    def test_signing_presence_on_linux_and_darwin_before_and_after_ssh(self):
        import copy
        dotfiles = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        start = next(i for i, task in enumerate(dotfiles) if task.get('register') == '_dotfiles_signing_files')
        probe = dotfiles[start:start + 2] + [next(t for t in dotfiles if t.get('name') == 'Deploy gitconfig')]
        ssh = yaml.safe_load((ROOT / 'roles/ssh/tasks/main.yml').read_text())
        names = {'Ensure SSH directory exists', 'Deploy SSH signing public key',
                 'Ensure git signing directory exists', 'Deploy allowed signers file'}
        deploy = [task for task in ssh if task.get('name') in names]
        self.assertEqual(len(deploy), 4)
        for system in ('Linux', 'Darwin'):
            with self.subTest(system=system), tempfile.TemporaryDirectory(prefix='signing-presence-') as directory:
                root = Path(directory)
                (root / '.config/git').mkdir(parents=True)
                tasks = []
                for phase in ('before', 'deployed', 'symlink', 'wrong_owner'):
                    if phase == 'deployed':
                        tasks += copy.deepcopy(deploy)
                    if phase == 'symlink':
                        tasks += [{'ansible.builtin.file': {'path': str(root / '.config/git/allowed_signers'), 'state': 'absent'}},
                                  {'ansible.builtin.file': {'path': str(root / '.config/git/allowed_signers'),
                                   'src': str(root / '.ssh/alias_signing.pub'), 'state': 'link'}}]
                    if phase == 'wrong_owner':
                        tasks += [{'ansible.builtin.file': {'path': str(root / '.config/git/allowed_signers'), 'state': 'absent'}}]
                        tasks += copy.deepcopy(deploy)
                        tasks += [{'ansible.builtin.set_fact': {'ansible_facts': {'system': system, 'user_dir': str(root),
                                                                                'user_uid': os.getuid() + 1}}}]
                    tasks += copy.deepcopy(probe)
                    tasks += [{'ansible.builtin.copy': {'src': str(root / '.config/git/config'),
                               'dest': str(root / phase), 'mode': '0600'}}]
                for task in tasks:
                    template = task.get('ansible.builtin.template')
                    if template:
                        role = 'ssh' if template['src'] == 'allowed_signers.j2' else 'dotfiles'
                        template['src'] = str(ROOT / 'roles' / role / 'templates' / template['src'])
                variables = yaml.safe_load((ROOT / 'roles/dotfiles/defaults/main.yml').read_text())
                variables.update(profile='personal', ssh_signing_key_basename='alias_signing',
                                 dotfiles_user_name='Fixture', dotfiles_github_user='fixture',
                                 dotfiles_user_email_work='work@example.test', dotfiles_user_email_personal='home@example.test',
                                 ansible_managed='fixture', ansible_facts={'system': system, 'user_dir': str(root), 'user_uid': os.getuid()},
                                 _secrets={'vault_ssh_signing_key_pub': 'ssh-ed25519 AAAA fixture'})
                play = root / 'play.yml'
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': variables, 'tasks': tasks}]))
                (root / 'ansible.cfg').write_text('[defaults]\ninterpreter_python = auto_silent\n')
                env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
                env.update(ANSIBLE_CONFIG=str(root / 'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(root / 'local'),
                           ANSIBLE_REMOTE_TEMP=str(root / 'remote'))
                result = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local', str(play)],
                                        cwd=root, env=env, capture_output=True, text=True, timeout=90)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                for phase in ('before', 'deployed', 'symlink', 'wrong_owner'):
                    rendered = (root / phase).read_text()
                    self.assertEqual('gpgsign = true' in rendered, phase == 'deployed', phase)
                    self.assertNotIn('gpg.ssh.program', rendered)
                self.assertIn('signingkey = ~/.ssh/alias_signing.pub', (root / 'deployed').read_text())


class LoaderTests(unittest.TestCase):
    def run_loader(self, data, fields, password=True, keyless=False, selection=False, encrypt=True):
        # vault-pass-ci.sh is never needed here: encryption uses an isolated dummy
        # password, and the keyless helper fails loudly if Ansible ever invokes it.
        from ansible.parsing.vault import VaultLib, VaultSecret
        with tempfile.TemporaryDirectory(prefix='keyless-loader-') as directory:
            root = Path(directory)
            (root / 'secrets').mkdir()
            (root / 'scripts').mkdir()
            shutil.copy2(ROOT / 'scripts/validate-ssh-keys.py', root / 'scripts/validate-ssh-keys.py')
            vault = root / 'secrets/vault.yml'
            plain = yaml.safe_dump(data).encode()
            vault.write_bytes(VaultLib([('default', VaultSecret(b'fixture-password'))]).encrypt(plain) if encrypt else plain)
            vault.chmod(0o600)
            helper = root / 'password'
            marker = root / 'helper-called'
            helper.write_text('#!/bin/sh\n' + ('echo fixture-password\n' if password else
                              'touch ' + str(marker) + '\necho UNEXPECTED-HELPER >&2\nexit 91\n'))
            helper.chmod(0o700)
            writes = root / 'write-reached'
            play = root / 'play.yml'
            tasks = [{'ansible.builtin.import_tasks': str(ROOT / 'common/tasks/load_secrets.yml'), 'tags': ['secret']}]
            if selection:
                for filename in ('scripts/rollout.py', 'group_vars/all/rollout.yml', 'common/tasks/load_secrets.yml'):
                    dest = root / filename
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ROOT / filename, dest)
                tasks = [t for t in yaml.safe_load((ROOT / 'pre-flight.yml').read_text())[0]['tasks']
                         if t.get('name') in ('Resolve the selected secret fields on localhost',
                                               'Load and validate selected secrets before any provisioning write')]
                self.assertEqual(len(tasks), 2)
            tasks += [{'ansible.builtin.copy': {'content': 'encrypted={{ _secrets_vault_encrypted | default(false) }}',
                                                'dest': str(writes), 'mode': '0600'},
                       'tags': ['always']}]
            # Real runs load group_vars/all, where some variables cannot be templated until a role sets their inputs
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars_files': [str(ROOT / 'group_vars/all/logins.yml')] if selection else [],
                'vars': {'common_project_root': str(root), '_secret_fields': fields, 'drive_sync_accounts': ['personal'],
                         'rollout_enable': ['packages', 'agents'] if selection else 'all', 'is_linux': True,
                         'system_is_container': False, 'csb_rhel': False}, 'tasks': tasks}]))
            env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
            (root / 'ansible.cfg').write_text('[defaults]\ninterpreter_python = auto_silent\n')
            env.update(ANSIBLE_CONFIG=str(root / 'ansible.cfg'), ANSIBLE_LOCAL_TEMP=str(root / 'local'), ANSIBLE_REMOTE_TEMP=str(root / 'remote'))
            if password or keyless:
                env['ANSIBLE_VAULT_PASSWORD_FILE'] = str(helper)
            if keyless:
                # The real keyless wrapper removes the password environment entirely.
                env.pop('ANSIBLE_VAULT_PASSWORD_FILE', None)
            command = [str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local', str(play)]
            if selection:
                catalog, _ = rollout.load_catalog()
                disabled = rollout.skip_tags(catalog, ['packages', 'agents'])
                command += ['--tags', 'common,codex', '--skip-tags', ','.join(disabled)]
            if keyless:
                command += ['--skip-tags', 'secret', '--check']
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=60)
            self.written = writes.read_text() if writes.exists() else ''
            return result, writes.exists(), marker.exists()

    def test_exclusive_replacements_and_signing_keys_validate_before_write(self):
        for field, value in [('vault_ssh_auth_key_pub', 'ssh-rsa AAAA incompatible'),
                             ('vault_ssh_auth_key_pub', 'ssh-ed25519 AAAA fixture'),
                             ('vault_ssh_auth_key_pub', 'ssh-ed25519 AAAA good\nssh-rsa AAAA incompatible'),
                             ('vault_ssh_signing_key_pub', '/home/user/.ssh/signing.pub'),
                             ('vault_ssh_signing_key', '/home/user/.ssh/signing')]:
            with self.subTest(field=field, value=value):
                result, wrote, _ = self.run_loader({field: value}, [field])
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(wrote)

    def test_valid_decoded_replacement_is_accepted(self):
        value = generated_public_key()
        result, wrote, _ = self.run_loader({'vault_ssh_auth_key_pub': value}, ['vault_ssh_auth_key_pub'])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(wrote)

    def test_grub_hash_format_and_rounds_fail_before_write(self):
        for value in ('typo', 'grub.pbkdf2.sha512.199999.ABCD.ABCD',
                      'grub.pbkdf2.sha512.200000.NOTHEX.HASH'):
            with self.subTest(value=value):
                result, wrote, _ = self.run_loader({'vault_grub_password_hash': value}, ['vault_grub_password_hash'])
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(wrote)
        import hashlib
        salt = b'fixture-salt'
        digest = hashlib.pbkdf2_hmac('sha512', b'fixture-password', salt, 200000).hex()
        valid = 'grub.pbkdf2.sha512.200000.' + salt.hex() + '.' + digest
        result, wrote, _ = self.run_loader({'vault_grub_password_hash': valid}, ['vault_grub_password_hash'])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(wrote)

    def test_grub_removal_needs_the_key_but_no_hash(self):
        result, wrote, _ = self.run_loader({'vault_codex_api_key': 'fixture-only-token'}, ['grub_password_removal'])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(wrote)
        self.assertEqual(self.written, 'encrypted=True')
        result, wrote, _ = self.run_loader({}, ['grub_password_removal'], password=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(wrote)
        # The plaintext stub still loads (first provision without secrets) but authorizes no removal
        result, wrote, called = self.run_loader({'vault_placeholder': 'encrypt-me'}, ['grub_password_removal'],
                                                password=False, encrypt=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.written, called), ('encrypted=False', False))

    def test_play_zero_selects_and_validates_before_write(self):
        result, wrote, _ = self.run_loader({'vault_codex_api_key': 'fixture-only-token'}, [], selection=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(wrote)

    def test_play_zero_refuses_stub_before_write(self):
        result, wrote, _ = self.run_loader({'vault_placeholder': 'encrypt-me'}, [], selection=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(wrote)

    def test_initialized_vault_can_keep_the_legacy_stub_marker(self):
        result, wrote, _ = self.run_loader({'vault_placeholder': 'encrypt-me',
                                            'vault_codex_api_key': 'fixture-only-token'}, ['vault_codex_api_key'])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(wrote)

    def test_encrypted_selected_secret_is_loaded(self):
        result, wrote, called = self.run_loader({'vault_codex_api_key': 'fixture-only-token'}, ['vault_codex_api_key'])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(wrote)
        self.assertFalse(called)

    def test_missing_password_fails_before_write(self):
        result, wrote, _ = self.run_loader({'vault_codex_api_key': 'fixture-only-token'}, ['vault_codex_api_key'], password=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(wrote)

    def test_keyless_encrypted_fixture_does_not_call_password_helper(self):
        result, wrote, called = self.run_loader({}, ['vault_codex_api_key'], password=False, keyless=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(wrote)
        self.assertFalse(called)

    def test_stub_missing_empty_and_wrong_type_fail_before_write(self):
        for data in ({'vault_placeholder': 'encrypt-me'}, {}, {'vault_codex_api_key': ''},
                     {'vault_codex_api_key': '  '}, {'vault_codex_api_key': []}, {'vault_codex_api_key': 'CHANGE_ME'}):
            with self.subTest(data=data):
                result, wrote, _ = self.run_loader(data, ['vault_codex_api_key'])
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(wrote)

    def test_unselected_collections_are_never_expanded(self):
        for empty in (None, ''):
            with self.subTest(empty=empty):
                result, wrote, _ = self.run_loader({'vault_codex_api_key': 'fixture-only-token', 'vault_registry_tokens': empty,
                                                    'vault_drive_tokens': empty}, ['vault_codex_api_key'])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(wrote)

    def test_registry_entries_are_validated_before_write(self):
        for entry in ({'registry': 'registry.example.test', 'username': 'fixture', 'token': ''},
                      {'registry': 'https://evil.example.test', 'username': 'fixture', 'token': 'fixture'},
                      {'registry': 'registry.example.test', 'username': 7, 'token': 'fixture'}):
            with self.subTest(entry=entry):
                result, wrote, _ = self.run_loader({'vault_registry_tokens': [entry]}, ['vault_registry_tokens'])
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(wrote)


if __name__ == '__main__':
    unittest.main()
