#!/usr/bin/env python3
"""Exercise the production tmpfiles template without changing the real home."""
from pathlib import Path
import json
import shlex
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

from jinja2 import Environment, StrictUndefined

ROOT = Path(__file__).resolve().parent.parent


class ClaudePrivacyTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('systemd-tmpfiles'), 'Requires Linux systemd-tmpfiles')
    def test_recursive_privacy_preserves_file_modes_and_does_not_follow_links(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            default = home / '.claude'
            personal = home / '.claude-per2'
            nested = default / 'nested'
            nested.mkdir(parents=True)
            personal.mkdir()
            for path in [default, nested, personal]:
                path.chmod(0o755)
            modes = {default / 'CLAUDE.md': 0o600, default / 'settings.json': 0o644,
                     nested / 'session.json': 0o644, nested / 'run.sh': 0o755,
                     personal / 'settings.json': 0o644}
            for path, mode in modes.items():
                path.write_text('public test fixture\n')
                path.chmod(mode)
            outside = home / 'outside.txt'
            outside.write_text('public outside fixture\n')
            outside.chmod(0o644)
            (nested / 'outside-link').symlink_to(outside)
            template = Environment(undefined=StrictUndefined).from_string(
                (ROOT / 'roles/claude/templates/claude-privacy.conf.j2').read_text())
            config = home / 'privacy.conf'
            config.write_text(template.render(ansible_facts={'user_dir': str(home)},
                                              _claude_instances=[str(default), str(personal)],
                                              claude_default_config_dir=str(default)).replace('%h', str(home)))
            for _ in range(2):
                result = subprocess.run(['systemd-tmpfiles', '--user', '--create', str(config)],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                for path in [default, nested]:
                    self.assertEqual(path.stat().st_mode & 0o777, 0o700)
                for path in modes:
                    expected = 0o700 if path.name == 'run.sh' else 0o600
                    self.assertEqual(path.stat().st_mode & 0o777, expected, str(path))
                self.assertEqual(outside.stat().st_mode & 0o777, 0o644)

    def test_tmpfiles_covers_configured_default_once(self):
        template = Environment(undefined=StrictUndefined).from_string(
            (ROOT / 'roles/claude/templates/claude-privacy.conf.j2').read_text())
        for default in ['/home/u/.claude', '/home/u/.claude-alt']:
            text = template.render(ansible_facts={'user_dir': '/home/u'},
                                   _claude_instances=[default, '/home/u/.claude-work'], claude_default_config_dir=default)
            self.assertEqual([line.split()[1] for line in text.splitlines() if line.startswith('Z ')],
                             list(dict.fromkeys(['/home/u/.claude', default, '/home/u/.claude-work'])))

    def test_resolved_instance_directories_must_not_overlap(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        task = next(t for t in tasks if t.get('name', '').startswith('SECURITY check Claude config dirs resolve'))
        code = task['ansible.builtin.command']['argv'][3]
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            base = home / '.claude'
            base.mkdir()
            alias = home / '.claude-work'
            alias.symlink_to(base, target_is_directory=True)
            instances = [str(base), str(alias)]
            all_paths = instances + [str(home / '.claude-queue'), str(home / '.claude-runtime')]
            result = subprocess.run([sys.executable, '-I', '-c', code, str(home), str(home / 'repo'),
                                     '\n'.join(all_paths), '\n'.join(instances)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('separate, non-overlapping', result.stderr)

    def test_policy_targets_user_settings_not_local_settings(self):
        tasks = (ROOT / 'roles/claude/tasks/main.yml').read_text()
        defaults = (ROOT / 'roles/claude/defaults/main.yml').read_text()
        template = (ROOT / 'roles/claude/templates/settings-policy.json.j2').read_text()
        self.assertIn('merge-claude-settings.py', tasks)
        self.assertIn("item ~ '/settings.json'", tasks)
        self.assertNotRegex(tasks, r'dest:\s*"?\{\{ item \}\}/settings\.local\.json')
        for key in ['"sandbox"', '"enableAllProjectMcpServers"', '"crossSessionInbound"', '"deny"']:
            self.assertIn(key, template)
        self.assertIn('"**/.githooks/**"', defaults)
        self.assertIn('"**/.git/hooks/**"', defaults)
        for rule in ['"**/.claude/settings.json"', '"**/.claude/settings.local.json"', '"**/.mcp.json"']:
            self.assertIn(rule, defaults)
        self.assertNotIn('Write(', template)

    def test_weaker_nested_sandbox_only_in_containers(self):
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        ansible = ROOT / '.venv/bin/ansible'
        if not ansible.exists():
            self.skipTest('no .venv ansible')
        for in_container, tier, expected, mode in [(False, 'host-only', False, 'bypassPermissions'),
                                                   (False, 'hybrid', False, 'default'),
                                                   (True, 'host-only', True, 'bypassPermissions'),
                                                   (False, 'container', True, 'bypassPermissions')]:
            defaults['claude_default_mode'] = mode
            with tempfile.TemporaryDirectory() as tmp:
                vars_file = Path(tmp) / 'v.json'
                vars_file.write_text(json.dumps({
                    **defaults, 'system_is_container': in_container, 'needs_container_tier': tier,
                    'ansible_facts': {'user_dir': tmp, 'user_uid': 1000}, '_claude_instances': [],
                    'item': f'{tmp}/.claude' if tier == 'host-only' else tmp}))
                out = Path(tmp) / 'o.json'
                result = subprocess.run(
                    [str(ansible), 'localhost', '-m', 'template', '-a',
                     f'src={ROOT}/roles/claude/templates/settings-policy.json.j2 dest={out}',
                     '-e', f'@{vars_file}', '-i', 'localhost,', '-c', 'local'],
                    capture_output=True, text=True, timeout=120, cwd=tmp,
                    env={**os.environ, 'ANSIBLE_LOCAL_TEMP': tmp, 'ANSIBLE_REMOTE_TEMP': tmp, 'HOME': tmp})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                rendered = json.loads(out.read_text())
                sandbox = rendered['sandbox']
                bypass = defaults['claude_default_mode'] == 'bypassPermissions'
                self.assertEqual(rendered.get('skipDangerousModePermissionPrompt'), True if bypass else None)
                self.assertEqual(rendered['permissions']['defaultMode'], defaults['claude_default_mode'])
                self.assertEqual(rendered['crossSessionInbound'], 'accept')
                self.assertNotIn('remoteControlAtStartup', rendered)  # seeded through --defaults, never enforced
                self.assertEqual(rendered['hooks']['PreToolUse'], [
                    {'matcher': 'Bash', 'hooks': [
                        {'type': 'command', 'command': f'/usr/bin/python3 -I {tmp}/.config/claude/hooks/file-heredoc-guard.py'},
                        {'type': 'command', 'command': f'/usr/bin/python3 -I {tmp}/.config/claude/hooks/background-guard.py'}]},
                    {'matcher': 'AskUserQuestion', 'hooks': [{
                        'type': 'command', 'command': f'/usr/bin/python3 -I {tmp}/.config/claude/hooks/ask-guard.py'}]}])
                # the settings merge knows its own hooks by the command's last word: keep it stable
                first, *resumed = rendered['hooks']['SessionStart']
                starts = first['hooks']
                self.assertTrue(starts[0]['command'].endswith(' agent-handoff'), starts[0]['command'])
                (pre,) = [h for g in rendered['hooks']['PreCompact'] for h in g['hooks']]
                self.assertTrue(pre['command'].endswith(' agent-handoff') and 'pre-compact' in pre['command'])
                (stop,) = [h for g in rendered['hooks']['Stop'] for h in g['hooks']]
                self.assertTrue(stop['command'].endswith(' agent-handoff') and ' stop ' in stop['command'])
                self.assertEqual(rendered['env']['CLAUDE_CODE_AUTO_COMPACT_WINDOW'], '200000')
                # the subagent model and the main model only in the owner's default home
                self.assertEqual(rendered['env'].get('CLAUDE_CODE_SUBAGENT_MODEL'),
                                 'sonnet' if tier == 'host-only' else None)
                # the merge keys hooks on the command's last word, and each command runs and never fails
                (failed,) = [h for g in rendered['hooks']['StopFailure'] for h in g['hooks']]
                self.assertTrue(' stop-failure ' in failed['command'] and ' stop ' not in failed['command'], failed['command'])
                for event in ('SessionStart', 'PreCompact', 'Stop', 'StopFailure'):
                    for h in [h for g in rendered['hooks'][event] for h in g['hooks']]:
                        self.assertIn(shlex.split(h['command'])[-1],
                                      ('agent-handoff', 'delegate-nudge', 'agent-review', 'agent-issue'))
                        if shlex.split(h['command'])[-1] == 'agent-handoff':
                            ran = subprocess.run(h['command'], shell=True, input='{}', capture_output=True,
                                                 text=True, env={**os.environ, 'HOME': tmp})
                            self.assertEqual((ran.returncode, ran.stderr), (0, ''))
                self.assertNotIn('BASH_MAX_OUTPUT_LENGTH', rendered['env'])
                self.assertEqual(rendered.get('model'), 'sonnet' if tier == 'host-only' else None)
                # the delegate and review nudges, only in the owner's default home: one line, never errors, never a failure
                if tier != 'host-only':
                    self.assertEqual((len(starts), resumed), (1, []))
                else:
                    (group,) = resumed  # a resumed developer is told to look at its pull request again
                    self.assertEqual(group['matcher'], 'resume')
                    self.assertTrue(group['hooks'][0]['command'].endswith(' agent-issue'))
                    for hook, tool in zip(starts[1:], ('delegate', 'agent-review'), strict=True):
                        self.assertTrue(hook['command'].endswith(f' {tool}' if tool != 'delegate' else ' delegate-nudge'),
                                        hook['command'])
                        stub = Path(tmp) / '.local/bin' / tool
                        stub.parent.mkdir(parents=True, exist_ok=True)
                        for body, out in ((f'[ "$1" = nudge ] && echo "{tool}: a line"', f'{tool}: a line\n'),
                                          (f'echo "{tool}: unknown command nudge" >&2; exit 2', '')):
                            stub.write_text(f'#!/bin/sh\n{body}\n')
                            stub.chmod(0o755)
                            ran = subprocess.run(hook['command'], shell=True, capture_output=True, text=True)
                            self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (0, out, ''))
                self.assertEqual(rendered['permissions']['deny'][:len(defaults['claude_deny_bash'])],
                                 defaults['claude_deny_bash'])
                self.assertTrue(set(defaults['claude_deny_bash']).isdisjoint(defaults['claude_retired_deny']))
                for direct in ('Bash(bws *)', 'Bash(security find-generic-password *)', 'Bash(secret-tool lookup *)'):
                    self.assertIn(direct, rendered['permissions']['deny'])  # secrets go through agent-cred
                self.assertFalse([e for e in rendered['permissions'].get('allow', []) if 'agent-cred' in e or 'bws' in e])
                # The personal2 home is denied even when it is not an instance (a work machine that kept it).
                self.assertIn('Read(~/.claude-per2/**)', rendered['permissions']['deny'])
                self.assertIn('Edit(~/.claude-per2/**)', rendered['permissions']['deny'])
                # macOS protected folders: agents search them (the agent hosts hold Full Disk Access), and the old
                # denies are retired from existing settings.
                for folder in ('Desktop', 'Documents', 'Downloads', 'Music', 'Pictures', 'Movies'):
                    for tool in ('Read', 'Edit'):
                        self.assertNotIn(f'{tool}(~/{folder}/**)', rendered['permissions']['deny'])
                        self.assertIn(f'{tool}(~/{folder}/**)', defaults['claude_retired_deny'])
                self.assertIs(sandbox['enableWeakerNestedSandbox'], expected, (in_container, tier))
                self.assertEqual({k: v for k, v in sandbox.items() if k != 'enableWeakerNestedSandbox'},
                                 {'enabled': False, 'allowUnsandboxedCommands': False, 'failIfUnavailable': True})

    # Files a Chrome profile holds (Linux and macOS): the secret stores, and the ones make chrome-bookmarks-*
    # reads. A deny glob names a file or dir at any depth, and a denied dir covers everything in it.
    CHROME_SECRETS = ['Default/Cookies', 'Default/Cookies-journal', 'Default/Network/Cookies', 'Default/Extension Cookies',
                      'Default/Safe Browsing Cookies', 'Default/Login Data', 'Default/Login Data For Account',
                      'Default/Login Data-journal', 'Default/Web Data', 'Default/Account Web Data', 'Default/History',
                      'Default/Media History', 'Default/Sessions/Session_1', 'Default/Current Session', 'Default/Last Tabs',
                      'Default/Local Storage/leveldb/000003.log', 'Default/Session Storage/MANIFEST-000001',
                      'Default/IndexedDB/https_x_0.indexeddb.leveldb/000003.ldb', 'Default/Extension State/LOG',
                      'Default/Local Extension Settings/abc/000003.log', 'Default/Sync Extension Settings/abc/x',
                      'Default/Extension Rules/x', 'Default/Sync Data/LevelDB/000005.ldb',
                      'Default/Trust Tokens', 'Default/Service Worker/CacheStorage/x', 'Default/File System/000/t',
                      'Default/databases/Databases.db', 'Default/GCM Store/Encryption/LOG', 'Default/Shared Dictionary/db',
                      'Default/Affiliation Database', 'Default/Top Sites', 'Default/Visited Links', 'Default/Shortcuts',
                      'Default/Favicons', 'Default/Network Action Predictor', 'Profile 1/Cookies', 'Safe Browsing/x.pb',
                      'Default/shared_proto_db/000003.log', 'Default/blob_storage/x', 'Default/WebStorage/QuotaManager',
                      'Default/trusted_vault.pb', 'Default/DIPS', 'Default/Conversions', 'Default/InterestGroups',
                      'Default/BrowsingTopicsSiteData', 'Default/PrivateAggregation',
                      'Default/heavy_ad_intervention_opt_out.db', 'Default/Network Persistent State',
                      'Default/TransportSecurity', 'Default/Reporting and NEL', 'Default/QuotaManager',
                      'Crashpad/completed/x.dmp', 'Crash Reports/x.dmp',
                      'Default/Policy/User Policy', 'Policy/Enrollment/CloudManagementEnrollmentToken']
    CHROME_READABLE = ['Local State', 'Default/Bookmarks', 'Default/AccountBookmarks', 'Profile 1/Bookmarks',
                       'Default/Bookmarks.bak', 'Default/Preferences', 'Default/Secure Preferences',
                       'Default/Extensions/abc/1.0_0/manifest.json']

    def test_chrome_profiles_deny_secret_stores_and_leave_bookmarks_readable(self):
        import fnmatch
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        ansible = ROOT / '.venv/bin/ansible'
        if not ansible.exists():
            self.skipTest('no .venv ansible')
        for system, data_dir, other in [
                ('Darwin', '~/Library/Application Support/Google/Chrome', '~/.config/google-chrome'),
                ('Darwin', '~/Library/Application Support/Chromium', '~/.config/chromium'),
                ('Linux', '~/.config/google-chrome', '~/Library/Application Support/Google/Chrome'),
                ('Linux', '~/.config/chromium', '~/Library/Application Support/Chromium')]:
            with tempfile.TemporaryDirectory() as tmp:
                vars_file = Path(tmp) / 'v.json'
                vars_file.write_text(json.dumps({
                    **defaults, 'system_is_container': False, 'needs_container_tier': 'host-only',
                    'ansible_facts': {'user_dir': tmp, 'user_uid': 1000, 'system': system}, '_claude_instances': [], 'item': tmp}))
                out = Path(tmp) / 'o.json'
                result = subprocess.run(
                    [str(ansible), 'localhost', '-m', 'template', '-a',
                     f'src={ROOT}/roles/claude/templates/settings-policy.json.j2 dest={out}',
                     '-e', f'@{vars_file}', '-i', 'localhost,', '-c', 'local'],
                    capture_output=True, text=True, timeout=120, cwd=tmp,
                    env={**os.environ, 'ANSIBLE_LOCAL_TEMP': tmp, 'ANSIBLE_REMOTE_TEMP': tmp, 'HOME': tmp})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                deny = json.loads(out.read_text())['permissions']['deny']
            prefix = data_dir + '/**/'
            globs = [d[len('Read(' + prefix):-1] for d in deny if d.startswith('Read(' + prefix)]
            self.assertEqual(sorted(globs), sorted(defaults['claude_chromium_deny_globs']), system)
            self.assertFalse([d for d in deny if d.startswith('Edit(' + prefix)], system)  # reads only
            self.assertFalse([d for d in deny if d.startswith('Read(' + other)], system)  # only this OS's dirs
            self.assertNotIn(f'Read({data_dir}/**)', deny)  # no wholesale read rule
            self.assertIn(f'Edit({data_dir}/**)', deny)  # writes stay denied wholesale (NativeMessagingHosts)
            if data_dir != '~/Library/Application Support/Chromium':  # the one dir earlier releases did not deny
                self.assertIn(f'Read({data_dir}/**)', defaults['claude_retired_deny'])
            self.assertNotIn(f'Edit({data_dir}/**)', defaults['claude_retired_deny'])

            def denied(rel):
                return any(fnmatch.fnmatchcase(part, glob) for part in rel.split('/') for glob in globs)
            self.assertEqual([f for f in self.CHROME_SECRETS if not denied(f)], [], system)
            self.assertEqual([f for f in self.CHROME_READABLE if denied(f)], [], system)

    def test_retired_wholesale_chrome_rules_leave_existing_settings(self):
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        old = ['Read(~/Library/Application Support/Google/Chrome/**)', 'Edit(~/Library/Application Support/Google/Chrome/**)',
               'Read(~/.config/google-chrome/**)', 'Read(~/.ssh/**)']
        new = ['Read(~/Library/Application Support/Google/Chrome/**/*Cookies*)', 'Read(~/.ssh/**)',
               'Edit(~/Library/Application Support/Google/Chrome/**)']
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / 'settings.json'
            settings.write_text(json.dumps({'permissions': {'deny': old}}))
            result = subprocess.run(
                [sys.executable, '-I', str(ROOT / 'roles/claude/files/merge-claude-settings.py'), str(settings),
                 '--retire', json.dumps(defaults['claude_retired_deny'])],
                input=json.dumps({'permissions': {'deny': new}}), capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(settings.read_text())['permissions']['deny'], new)

    def test_remote_control_is_seeded_only_in_the_owners_personal_homes(self):
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        merge = next(t for t in tasks if t.get('name') == 'Merge security policy into instance settings.json')
        seed = merge['vars']['_claude_settings_seed']
        ansible = ROOT / '.venv/bin/ansible'
        if not ansible.exists():
            self.skipTest('no .venv ansible')
        for home, expected in [('.claude', True), ('.claude-per2', True), ('.claude-work', None),
                               ('.claude-friend', None)]:
            with tempfile.TemporaryDirectory() as tmp:
                vars_file = Path(tmp) / 'v.json'
                vars_file.write_text(json.dumps({
                    **defaults, 'ansible_facts': {'user_dir': tmp, 'user_uid': 1000}, 'item': f'{tmp}/{home}', 'seed': seed}))
                (Path(tmp) / 'seed.j2').write_text('{{ seed | to_json }}')
                out = Path(tmp) / 'o.json'
                result = subprocess.run(
                    [str(ansible), 'localhost', '-m', 'template', '-a', f'src={tmp}/seed.j2 dest={out}',
                     '-e', f'@{vars_file}', '-i', 'localhost,', '-c', 'local'],
                    capture_output=True, text=True, timeout=120, cwd=tmp,
                    env={**os.environ, 'ANSIBLE_LOCAL_TEMP': tmp, 'ANSIBLE_REMOTE_TEMP': tmp, 'HOME': tmp})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(out.read_text()).get('remoteControlAtStartup'), expected, home)

    def test_context_settings_reach_each_home_as_intended(self):
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        ansible = ROOT / '.venv/bin/ansible'
        if not ansible.exists():
            self.skipTest('no .venv ansible')
        # home: (compact window, idle compact minimum, subagent model, main model, claude.ai connectors); then connectors switched back on,
        # which must write 'true' (the merge keeps an env key a later policy leaves out, so omitting it keeps 'false')
        for home, expected, extra in [('.claude', ('200000', '100000', 'sonnet', 'sonnet', 'false'), {}),
                                      ('.claude-work', ('200000', None, None, None, None), {}),
                                      ('.claude-manager', ('100000', None, None, None, 'false'), {}),
                                      ('.claude-per2', (None, None, None, None, None), {}),
                                      ('.claude-friend', ('200000', None, None, None, None), {}),
                                      ('.claude', ('200000', '100000', 'sonnet', 'sonnet', 'true'),
                                       {'claude_claudeai_connectors': True}),
                                      ('.claude-manager', ('100000', None, None, None, 'true'),
                                       {'claude_claudeai_connectors': True}),
                                      ('.claude', ('200000', '100000', 'sonnet', 'sonnet', 'false'),
                                       {'claude_api_max_retries': ''}),
                                      ('.claude', ('200000', '100000', 'sonnet', 'sonnet', 'false'),
                                       {'claude_artifacts': True, 'claude_claudeai_skills': True,
                                        'claude_workflows': True, 'claude_unused_tools': []})]:
            with tempfile.TemporaryDirectory() as tmp:
                vars_file = Path(tmp) / 'v.json'
                vars_file.write_text(json.dumps({
                    **defaults, **extra, 'claude_extra_config_dirs': [f'{tmp}/.claude-friend'],
                    'system_is_container': False, 'needs_container_tier': 'host-only',
                    'ansible_facts': {'user_dir': tmp, 'user_uid': 1000}, '_claude_instances': [],
                    'item': f'{tmp}/{home}'}))
                out = Path(tmp) / 'o.json'
                result = subprocess.run(
                    [str(ansible), 'localhost', '-m', 'template', '-a',
                     f'src={ROOT}/roles/claude/templates/settings-policy.json.j2 dest={out}',
                     '-e', f'@{vars_file}', '-i', 'localhost,', '-c', 'local'],
                    capture_output=True, text=True, timeout=120, cwd=tmp,
                    env={**os.environ, 'ANSIBLE_LOCAL_TEMP': tmp, 'ANSIBLE_REMOTE_TEMP': tmp, 'HOME': tmp})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                rendered = json.loads(out.read_text())
                got = (rendered['env'].get('CLAUDE_CODE_AUTO_COMPACT_WINDOW'),
                       rendered['env'].get('CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS'),
                       rendered['env'].get('CLAUDE_CODE_SUBAGENT_MODEL'), rendered.get('model'),
                       rendered['env'].get('ENABLE_CLAUDEAI_MCP_SERVERS'))
                self.assertEqual(got, expected, (home, extra))
                # Rarely used features off in the owner's homes only; written either way so true undoes false
                switches = tuple(rendered.get(key) for key in (
                    'enableArtifact', 'syncClaudeAiSkills', 'syncClaudeAiPlugins', 'disableWorkflows'))
                on = extra.get('claude_artifacts', False)
                theirs = home in ('.claude-per2', '.claude-friend')
                # enableArtifact stays true either way: false would also take the session scratchpad
                self.assertEqual(switches, (None,) * 4 if theirs else (True, on, on, not on), home)
                artifacts = set(defaults['claude_artifact_tools'])
                self.assertEqual(artifacts & set(rendered['permissions']['deny']),
                                 set() if theirs or on else artifacts, (home, extra))
                denied = {'ReportFindings', 'ScheduleWakeup', 'AskUserQuestion'} & set(rendered['permissions']['deny'])
                self.assertEqual(len(denied), 0 if theirs or on else 3, (home, extra))
                # Riding out network outages: every home but the second person's, unless switched off. The watchdog
                # lifts the 15-retry cap, so its overload and usage-limit waits must stay bounded.
                retries = {key: value for key, value in rendered['env'].items()
                           if key.startswith(('CLAUDE_CODE_MAX_RETRIES', 'CLAUDE_CODE_RETRY_WATCHDOG'))}
                off = home == '.claude-per2' or extra.get('claude_api_max_retries') == ''
                self.assertEqual(retries, {} if off else {
                    'CLAUDE_CODE_MAX_RETRIES': '60', 'CLAUDE_CODE_RETRY_WATCHDOG': '1',
                    'CLAUDE_CODE_RETRY_WATCHDOG_MAX_WAIT_MS': '600000',
                    'CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS': '1',
                    'CLAUDE_CODE_RETRY_WATCHDOG_MAX_SUBAGENT_MODEL_LIMIT_WAIT_MS': '1'}, (home, extra))

    def test_turning_a_tool_back_on_removes_its_deny_rule(self):
        """Deny lists are unioned, so each merge task must retire the names its policy may stop denying."""
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        removable = set(defaults['claude_unused_tools']) | set(defaults['claude_artifact_tools'])
        main = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        manager = yaml.safe_load((ROOT / 'roles/claude/tasks/agentd.yml').read_text())

        def walk(tasks):
            for task in tasks:
                yield task
                yield from walk(task.get('block', []))

        merges = [(next(t for t in main if t.get('name') == 'Merge security policy into instance settings.json'),
                   ['.claude', '.claude-work', '.claude-manager', '.claude-per2', '.claude-friend']),
                  (next(t for t in walk(manager) if t.get('name') == "Merge the security policy into the machine manager's settings.json"),
                   ['.claude-manager'])]
        env = Environment(undefined=StrictUndefined)
        env.filters['to_json'] = json.dumps
        for task, homes in merges:
            argv = env.compile_expression(task['ansible.builtin.command']['argv'].strip()[2:-2])
            for home in homes:
                words = argv(
                    ansible_facts={}, lookup=lambda *_: '', role_path='', item=home, ansible_check_mode=False,
                    _claude_settings_seed={}, claude_retired_deny=defaults['claude_retired_deny'],
                    claude_artifact_tools=defaults['claude_artifact_tools'], claude_default_config_dir='.claude',
                    claude_work_config_dir='.claude-work', agentd_home='.claude-manager')
                retire = words[words.index('--retire') + 1]
                with tempfile.TemporaryDirectory() as tmp:
                    settings = Path(tmp) / 'settings.json'
                    settings.write_text(json.dumps({'permissions': {'deny': sorted(removable)}}))
                    subprocess.run(
                        ['python3', '-I', str(ROOT / 'roles/claude/files/merge-claude-settings.py'), str(settings),
                         '--retire', retire], input='{"permissions": {"deny": []}}',
                        capture_output=True, text=True, timeout=60, check=True)
                    left = set(json.loads(settings.read_text())['permissions']['deny'])
                theirs = home in ('.claude-per2', '.claude-friend')
                self.assertEqual(left, removable if theirs else set(), home)

    def test_a_seeded_key_never_overrides_the_users_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / 'settings.json'
            settings.write_text('{"remoteControlAtStartup": false}')
            result = subprocess.run(
                ['python3', '-I', str(ROOT / 'roles/claude/files/merge-claude-settings.py'), str(settings),
                 '--defaults', '{"remoteControlAtStartup": true}'],
                input='{"crossSessionInbound": "accept"}', capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIs(json.loads(settings.read_text())['remoteControlAtStartup'], False)

if __name__ == '__main__':
    unittest.main()
