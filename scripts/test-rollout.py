#!/usr/bin/env python3
"""Verify the chunk registry and scripts/rollout.py: shape, order, enabled-list resolution, CLI."""
import atexit
import importlib.util
import json
import os
import platform
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('rollout', ROOT / 'scripts/rollout.py')
rollout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollout)

CATALOG, DEFAULT = rollout.load_catalog()
# In-process tests model a Linux host unless they pass linux=False; subprocess tests of system chunks need Linux
rollout.host_is_linux = lambda: True


def closure_of(name):
    return rollout.closure(CATALOG, name)


def config(text):
    handle = tempfile.NamedTemporaryFile('w', suffix='.yml', delete=False)
    handle.write(text)
    handle.close()
    atexit.register(os.unlink, handle.name)
    return handle.name


ANSIBLE_TMP = tempfile.mkdtemp(prefix='rollout-test-ansible-')  # keep ansible out of the real ~/.ansible
atexit.register(shutil.rmtree, ANSIBLE_TMP, True)
ANSIBLE_ENV = {'ANSIBLE_LOCAL_TEMP': ANSIBLE_TMP, 'ANSIBLE_REMOTE_TEMP': ANSIBLE_TMP}


class RegistryTests(unittest.TestCase):
    def test_default_enables_everything(self):
        self.assertEqual(DEFAULT, 'all')

    def test_requires_are_listed_earlier(self):
        # load_catalog enforces this; a registry that violates it must not load
        broken = config('rollout_catalog:\n  a: {desc: x, risk: low, requires: [b]}\n  b: {desc: y, risk: low}\n')
        with self.assertRaises(rollout.RolloutError):
            rollout.load_catalog(broken)

    def test_higher_risk_never_precedes_lower_risk_it_does_not_depend_on(self):
        order = ['low', 'medium', 'high']
        names = list(CATALOG)
        for i, name in enumerate(names):
            for later in names[i + 1:]:
                if order.index(CATALOG[later]['risk']) < order.index(CATALOG[name]['risk']):
                    self.assertIn(name, closure_of(later), f'{later} ({CATALOG[later]["risk"]}) is listed '
                                  f'after {name} ({CATALOG[name]["risk"]}); order is the recommended order')

    def test_verify_names_exist_in_smoke_test_and_can_pass(self):
        script = (ROOT / 'scripts/smoke-test.sh').read_text()
        for name, entry in CATALOG.items():
            for check in entry.get('verify', []) + entry.get('verify_macos', []):
                with self.subTest(chunk=name, check=check):
                    if re.search(r'^\s*_ug_chk ' + re.escape(check) + ' ', script, re.M):
                        continue  # recorded by the _ug_chk helper, which records PASS generically
                    if re.search(r'^\s*_sysctl_check "[^"]+"\s+"[^"]*"\s+"' + re.escape(check) + '"', script, re.M):
                        continue  # recorded by the _sysctl_check helper
                    if re.search(r'firewall_rule_check "' + re.escape(check) + r'"', script):
                        self.assertIn('record "$name" "PASS"', script)
                        continue  # boolean firewalld queries share the recorder
                    self.assertRegex(script, r'record "' + re.escape(check) + r'"')
                    # --only treats anything but PASS as unverified: a check that can never PASS is useless here
                    self.assertRegex(script, r'record [\'"]' + re.escape(check) + r'[\'"] [\'"]PASS[\'"]')

    def test_kernel_cmdline_check_runs_in_system_scope(self):
        # sys_lockdown verifies it; --user-only skips the system block, so it must not sit in user-level code
        script = (ROOT / 'scripts/smoke-test.sh').read_text()
        opener = script.index('if ! $USER_ONLY && [[ -z "$CONTAINER" ]] && $IS_LINUX; then')
        closer = script.index('\nunset _csb_non_fedora', opener)
        self.assertTrue(opener < script.index('record "kernel-cmdline" "PASS"') < closer)

    def test_repos_requires_the_ssh_setup_it_reads(self):
        # git_repos reads ssh -G (dotfiles' ~/.ssh/config), the keys and known_hosts (ssh_client); without them it skips hosts
        self.assertTrue({'packages', 'ssh_client', 'dotfiles'} <= set(CATALOG['repos'].get('requires', [])))

    def test_libvirt_zone_loses_ssh_where_libvirt_starts(self):
        # packages starts libvirt; sys_remote_access (last) also removes ssh from the zone, but VMs must not reach sshd until then
        tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/install_virtualization.yml').read_text())
        names = [t['name'] for t in tasks]
        task = tasks[names.index('Remove ssh service from libvirt zone')]
        self.assertGreater(names.index('Remove ssh service from libvirt zone'),
                           names.index('Enable virtqemud.socket and virtnetworkd.socket after libvirt package install'))
        self.assertEqual((task['ansible.posix.firewalld']['zone'], task['ansible.posix.firewalld']['state']),
                         ('libvirt', 'disabled'))
        self.assertEqual((task['become'], task['tags']), (True, ['become']))
        self.assertIn("(_packages_firewalld_active.stdout | default('')) == 'active'", task['when'])
        probe = tasks[names.index('Check whether firewalld is running (libvirt zone)')]
        self.assertIn('system_firewall_manage_zone | bool', probe['when'])
        self.assertIn('ssh_port | int != 22', probe['when'])

    def test_ssh_client_verify_checks_what_the_ssh_role_writes(self):
        # ~/.ssh/config belongs to the dotfiles role; an ssh_client check on it passes or skips whatever ssh_client did
        checks = CATALOG['ssh_client']['verify']
        self.assertIn('known-hosts-github', checks)
        self.assertFalse([c for c in checks if c.startswith('ssh-config')], checks)


class EnabledTests(unittest.TestCase):
    def test_all_skips_nothing(self):
        enabled = rollout.enabled_chunks(CATALOG, 'all')
        self.assertEqual(rollout.skip_tags(CATALOG, enabled), [])

    def test_subset_skips_the_complement_in_registry_order(self):
        enabled = rollout.enabled_chunks(CATALOG, ['ssh_client', 'packages'])
        self.assertEqual(enabled, ['packages', 'ssh_client'])
        self.assertEqual(rollout.skip_tags(CATALOG, enabled), [n for n in CATALOG if n not in enabled])

    def test_empty_list_enables_nothing(self):
        self.assertEqual(rollout.enabled_chunks(CATALOG, []), [])

    def test_bad_values_fail_closed(self):
        for bad in ['All', 'none', True, 5, None, {'a': 1}, ['dotfiles', 7]]:
            with self.subTest(value=bad), self.assertRaises(rollout.RolloutError):
                rollout.enabled_chunks(CATALOG, bad)

    def test_unknown_chunk_gets_a_suggestion(self):
        with self.assertRaises(rollout.RolloutError) as ctx:
            rollout.enabled_chunks(CATALOG, ['packges'])
        self.assertIn("did you mean 'packages'", str(ctx.exception))

    def test_duplicates_rejected(self):
        with self.assertRaises(rollout.RolloutError):
            rollout.enabled_chunks(CATALOG, ['packages', 'packages'])

    def test_prerequisites_are_never_implied(self):
        with self.assertRaises(rollout.RolloutError) as ctx:
            rollout.enabled_chunks(CATALOG, ['agents'])
        self.assertIn('agents needs packages', str(ctx.exception))


class CliTests(unittest.TestCase):
    def run_cli(self, command, text=None):
        args = [sys.executable, str(ROOT / 'scripts/rollout.py'), command]
        if text is not None:
            args += ['--config', config(text)]
        else:
            args += ['--config', '/nonexistent/config.yml']
        return subprocess.run(args, capture_output=True, text=True)

    def test_missing_config_means_all(self):
        result = self.run_cli('skip-tags')
        self.assertEqual((result.returncode, result.stdout.strip()), (0, ''))

    def test_skip_tags_for_a_list(self):
        result = self.run_cli('skip-tags', 'rollout_enable: [packages, ssh_client]\n')
        self.assertEqual(result.returncode, 0)
        self.assertNotIn('packages', result.stdout.strip().split(','))
        self.assertIn('login_shell', result.stdout.strip().split(','))

    def test_invalid_config_exits_2_with_one_message(self):
        result = self.run_cli('skip-tags', 'rollout_enable: [packges]\n')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr.count('ERROR'), 1)
        self.assertIn("did you mean 'packages'", result.stderr)

    def test_bad_secret_fields_request_exits_2_with_one_message(self):
        for request in ['{not json', '[]', '"all"', 'null']:
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/rollout.py'), 'secret-fields', '--request',
                                     request], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, request)
            self.assertEqual(result.stderr.count('ERROR'), 1, request)
            self.assertNotIn('Traceback', result.stderr, request)

    def test_status_lists_every_chunk(self):
        result = self.run_cli('status', 'rollout_enable: [packages]\n')
        self.assertEqual(result.returncode, 0)
        for name in CATALOG:
            self.assertIn(name, result.stdout)
        self.assertIn('make all applies only the ON chunks (1 of', result.stdout)


class PlayZeroAssertTests(unittest.TestCase):
    """Run the real chunk-selection tasks of pre-flight.yml with and without --skip-tags."""

    TASKS = ['Resolve disabled chunks', 'Chunk selection is valid and every disabled chunk is skipped']

    def check(self, enable, skip, accepted):
        pre = yaml.safe_load((ROOT / 'pre-flight.yml').read_text())[0]['tasks']
        tasks = [t for t in pre if t.get('name') in self.TASKS]
        self.assertEqual(len(tasks), 2)
        with tempfile.TemporaryDirectory() as directory:
            play = Path(directory) / 'play.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                             'vars_files': [str(ROOT / 'group_vars/all/rollout.yml')],
                                             'tasks': tasks}]))
            ansible = ROOT / '.venv/bin/ansible-playbook'
            command = [str(ansible) if ansible.exists() else shutil.which('ansible-playbook'),
                       '-i', 'localhost,', '-c', 'local', str(play),
                       '-e', json.dumps({'rollout_enable': enable})]  # -e outranks vars_files, like config.yml
            if skip:
                command += ['--skip-tags', ','.join(skip)]
            result = subprocess.run(command, cwd=directory, capture_output=True, text=True, env=dict(os.environ, **ANSIBLE_ENV))
            # 2: a task refused; 1 would be Ansible itself failing
            self.assertEqual(result.returncode, 0 if accepted else 2, result.stdout + result.stderr)

    def test_default_passes_without_skip_tags(self):
        self.check('all', [], accepted=True)

    def test_list_passes_with_the_complement_skipped(self):
        enabled = rollout.enabled_chunks(CATALOG, ['packages', 'ssh_client'])
        self.check(['packages', 'ssh_client'], rollout.skip_tags(CATALOG, enabled), accepted=True)

    def test_disabled_chunk_without_skip_tags_fails_closed(self):
        self.check(['packages'], [], accepted=False)

    def test_partial_skip_fails_closed(self):
        enabled = rollout.enabled_chunks(CATALOG, ['packages'])
        self.check(['packages'], rollout.skip_tags(CATALOG, enabled)[:-1], accepted=False)

    def test_bad_values_fail_closed(self):
        for bad in ['All', 'none', ['nosuchchunk'], {'packages': True}, 5]:
            with self.subTest(value=bad):
                self.check(bad, [], accepted=False)


class TagTests(unittest.TestCase):
    """Chunk names are real tags on the real playbook (ansible-playbook --list-tasks)."""

    @classmethod
    def setUpClass(cls):
        ansible = ROOT / '.venv/bin/ansible-playbook'
        env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'),
                   ANSIBLE_COLLECTIONS_PATH=str(ROOT / 'collections'), **ANSIBLE_ENV)
        result = subprocess.run([str(ansible) if ansible.exists() else shutil.which('ansible-playbook'),
                                 '-i', 'inventory/localhost.yml', 'site.yml', '--list-tasks'],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        assert result.returncode == 0, result.stderr
        cls.tasks = []
        for line in result.stdout.splitlines():
            match = re.match(r'^\s{6}(.*)\tTAGS: \[(.*)\]$', line)
            if match:
                cls.tasks.append((match.group(1), {t.strip() for t in match.group(2).split(',') if t.strip()}))

    def tagged(self, chunk):
        return [name for name, tags in self.tasks if chunk in tags]

    def test_every_chunk_tags_at_least_one_task(self):
        for chunk in CATALOG:
            with self.subTest(chunk=chunk):
                self.assertTrue(self.tagged(chunk), f'no task carries the tag {chunk}; skipping it would do nothing')

    def test_intra_role_features_stay_inside_their_role(self):
        for chunk, role in {'login_shell': 'desktop', 'ssh_authorized_keys': 'ssh', 'chrome': 'desktop',
                            'agents_swarm': 'claude', 'delegate_cron': 'claude'}.items():
            with self.subTest(chunk=chunk):
                names = self.tagged(chunk)
                self.assertTrue(names)
                self.assertTrue(all(name.startswith(f'{role} : ') for name in names), names)

    def test_tailscale_trusted_zone_is_in_the_packages_chunk_and_sys_remote_access(self):
        # tailscaled starts with packages; its inbound traffic must not wait for the high-risk chunk that runs last
        def selected(chunk, no_sudo=False):
            args = rollout.chunk_args(CATALOG, list(CATALOG), chunk, no_sudo=no_sudo)
            positive = set(args[args.index('--tags') + 1].split(','))
            skip = set(args[args.index('--skip-tags') + 1].split(',')) if '--skip-tags' in args else set()
            return [n for n, t in self.tasks if (t & positive or 'always' in t) and not t & skip]
        packages = selected('packages')
        self.assertIn("packages : Check whether firewalld is running for Tailscale's zone", packages)
        self.assertIn('packages : Assign tailscale0 to the firewall trusted zone', packages)
        self.assertIn('system : Assign tailscale0 to firewall trusted zone', selected('sys_remote_access'))
        self.assertNotIn('system : Assign tailscale0 to firewall trusted zone', packages)
        # NOSUDO=1 skips the root-only assignment (a later sudo run applies it)
        self.assertNotIn('packages : Assign tailscale0 to the firewall trusted zone', selected('packages', no_sudo=True))
        self.assertIn('tailscale-trusted-zone', rollout.checks_for(CATALOG['packages'], linux=True))

    UNTAGGED_SYSTEM_TASKS = {
        'system : Gather service facts',
        'system : Ensure policycoreutils-python-utils is installed',
        'system : Apply pending handlers (hardening core)',
        'system : Apply pending handlers (GRUB)',
        'system : Apply pending handlers (auditd)',
        'system : Apply pending handlers (chrony)',
        'system : Apply pending handlers (baseline, USBGuard)',
    }

    def test_system_tasks_belong_to_a_chunk_or_are_allowed_prerequisites(self):
        # A new untagged system task would run for every chunk selection; make that a conscious decision.
        for name, tags in self.tasks:
            if name.startswith('system : ') and 'always' not in tags and not any(t.startswith('sys_') for t in tags):
                self.assertIn(name, self.UNTAGGED_SYSTEM_TASKS, name)

    def test_chunk_selection_keeps_the_chunks_own_tasks_and_no_other_chunks(self):
        # Emulates ansible's rule (skip wins; --tags selects tagged and always tasks) on the real tag sets.
        for chunk in CATALOG:
            with self.subTest(chunk=chunk):
                args = rollout.chunk_args(CATALOG, list(CATALOG), chunk)
                positive = set(args[args.index('--tags') + 1].split(','))
                skip = set(args[args.index('--skip-tags') + 1].split(',')) if '--skip-tags' in args else set()
                selected = [(n, t) for n, t in self.tasks if (t & positive or 'always' in t) and not t & skip]
                own = [n for n, t in selected if chunk in t]
                self.assertTrue(own, f'selecting {chunk} would run none of its tasks')
                others = {c for n, t in selected for c in t if c in CATALOG and c != chunk}
                self.assertTrue(others <= closure_of(chunk), f'{chunk} selection also runs {others - closure_of(chunk)}')

    def test_selection_tasks_are_not_themselves_skippable(self):
        for name, tags in self.tasks:
            if name.startswith(('Resolve disabled chunks', 'Chunk selection')):
                self.assertEqual(tags, {'always'}, name)

    def selected(self, chunk, no_sudo=False):
        args = rollout.chunk_args(CATALOG, list(CATALOG), chunk, no_sudo=no_sudo)
        positive = set(args[args.index('--tags') + 1].split(','))
        skip = set(args[args.index('--skip-tags') + 1].split(',')) if '--skip-tags' in args else set()
        return [n for n, t in self.tasks if (t & positive or 'always' in t) and not t & skip]

    def test_redhat_nosudo_skips_failure_handlers_for_skipped_tasks(self):
        handlers = [name for name in self.selected('redhat') if name.startswith('redhat : Record ')]
        self.assertEqual(len(handlers), 3)
        self.assertFalse(set(handlers) & set(self.selected('redhat', no_sudo=True)))

    def test_containers_provides_its_own_root_prerequisites(self):
        # Rootless podman and rootless kind need these before sys_signin and sys_sysctl, which come much later in the order
        own = ['containers : Add a subordinate ID range for the user where it has none',
               'containers : Enable session lingering for rootless podman socket persistence',
               'containers : Load kind kernel modules at boot', 'containers : Load kernel modules for kind']
        selected = self.selected('containers')
        for name in own:
            self.assertIn(name, selected)
        self.assertIn('system : Add a subordinate ID range for the user where it has none', self.selected('sys_signin'))
        no_sudo = self.selected('containers', no_sudo=True)
        self.assertFalse([n for n in own if n in no_sudo], 'NOSUDO=1 must skip the root-only steps')
        self.assertTrue(CATALOG['containers'].get('sudo', True), 'containers writes /etc/subuid: it needs sudo')


class ChunkArgsTests(unittest.TestCase):
    ENABLED = list(CATALOG)

    def args(self, name):
        return rollout.chunk_args(CATALOG, self.ENABLED, name)

    def skipped(self, name):
        args = self.args(name)
        return args[args.index('--skip-tags') + 1].split(',')

    def test_no_sudo_chunk_selects_its_tag_and_skips_become(self):
        args = self.args('dotfiles')
        self.assertEqual(args[:2], ['--tags', 'common,dotfiles'])
        self.assertIn('become', self.skipped('dotfiles'))
        self.assertNotIn('--ask-become-pass', args)

    def test_sudo_chunk_asks_for_the_password(self):
        args = self.args('packages')
        self.assertIn('--ask-become-pass', args)
        self.assertNotIn('become', self.skipped('packages'))

    def test_every_other_chunk_is_skipped(self):
        skipped = self.skipped('agents')
        self.assertNotIn('agents', skipped)
        self.assertIn('dotfiles', skipped)

    def test_required_chunks_are_not_skipped_because_features_inherit_their_tag(self):
        self.assertNotIn('desktop', self.skipped('login_shell'))
        self.assertNotIn('ssh_client', self.skipped('ssh_authorized_keys'))

    def test_system_chunks_use_the_system_tag_and_skip_their_siblings(self):
        name = 'sys_signin'
        args = self.args(name)
        self.assertEqual(args[:2], ['--tags', 'common,system'])
        skipped = self.skipped(name)
        self.assertNotIn(name, skipped)
        for other in CATALOG:
            if other != name:
                self.assertIn(other, skipped)

    def test_disabled_and_unknown_chunks_are_refused(self):
        with self.assertRaises(rollout.RolloutError):
            rollout.chunk_args(CATALOG, ['packages'], 'dotfiles')
        with self.assertRaises(rollout.RolloutError) as ctx:
            self.args('dotfils')
        self.assertIn("did you mean 'dotfiles'", str(ctx.exception))

    @unittest.skipUnless(platform.system() == 'Linux', 'system chunks are linux_only: refused before the prompt elsewhere')
    def test_high_risk_chunk_needs_a_terminal_unless_previewing(self):
        base = [sys.executable, str(ROOT / 'scripts/rollout.py'), 'chunk-args', '--config', config('')]
        refused = subprocess.run(base + ['sys_signin'], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(refused.returncode, 2)
        self.assertIn('run it from a terminal', refused.stderr)
        preview = subprocess.run(base + ['--preview', 'sys_signin'], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(preview.returncode, 0)
        low = subprocess.run(base + ['dotfiles'], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(low.returncode, 0)


class VerifyAndDocsTests(unittest.TestCase):
    def test_verify_command_scopes_by_chunk_kind(self):
        user = rollout.verify_command(CATALOG, list(CATALOG), 'dotfiles')
        self.assertIn('--user-only', user)
        self.assertIn('dotfile-gitconfig', user[-1])
        system = rollout.verify_command(CATALOG, list(CATALOG), 'sys_mounts')
        self.assertIn('--system-only', system)

    def test_chunk_without_checks_is_unknown_not_healthy(self):
        bare = next(n for n, e in CATALOG.items() if not e.get('verify'))
        self.assertIsNone(rollout.verify_command(CATALOG, list(CATALOG), bare))

    def test_root_hint_reruns_only_system_checks(self):
        # user checks read $HOME, which is root's under sudo: the sudo hint must never include them
        mixed = rollout.root_command(CATALOG, ['dotfiles', 'sys_mounts'])
        self.assertIn('--system-only', mixed)
        self.assertNotIn('dotfile-gitconfig', mixed[-1])
        self.assertIsNone(rollout.root_command(CATALOG, list(CATALOG), 'dotfiles'))
        self.assertEqual(rollout.root_command(CATALOG, list(CATALOG), 'sys_mounts'),
                         rollout.verify_command(CATALOG, list(CATALOG), 'sys_mounts'))

    def test_next_step_sends_unmapped_chunks_to_plan_not_verify(self):
        bare = next(n for n, e in CATALOG.items() if not e.get('verify'))
        self.assertIn(f'make plan CHUNK={bare}', rollout.next_step(CATALOG, bare))
        self.assertEqual(rollout.next_step(CATALOG, 'dotfiles'), 'Next: make verify CHUNK=dotfiles')
        sys_hint = rollout.next_step(CATALOG, 'sys_auditd')
        self.assertTrue(sys_hint.startswith('Next: make verify CHUNK=sys_auditd'))
        self.assertIn('sudo ' + ' '.join(rollout.root_command(CATALOG, ['sys_auditd'])), sys_hint)

    def test_status_hint_is_a_start_not_progress(self):
        # status cannot tell which chunks were applied, so it must not present one chunk as the next step forever
        first = next(n for n, e in CATALOG.items() if not e.get('sudo', True) and not e.get('secrets', False))
        hint = rollout.next_hint(CATALOG, list(CATALOG), linux=True)
        self.assertTrue(hint.startswith(f'Start with: make plan CHUNK={first},'), hint)
        self.assertIn('table order', hint)
        # never a chunk that asks for the key: ssh_client needs a touch on every profile
        self.assertNotIn('CHUNK=ssh_client', hint)
        # on a personal Mac, agents asks for nothing, so it may come first; a Linux-only chunk never does
        mac = rollout.next_hint(CATALOG, ['sys_auditd', 'ssh_client', 'agents'], linux=False, config={'profile': 'personal'})
        self.assertTrue(mac.startswith('Start with: make plan CHUNK=agents,'), mac)

    def test_status_needs_follow_this_machines_settings(self):
        def need(rows, name):
            return next(line for line in rows if f' {name} ' in line).split()[4]
        personal = {'profile': 'personal'}
        mac = rollout.status_table(CATALOG, list(CATALOG), linux=False, config=personal)
        linux = rollout.status_table(CATALOG, list(CATALOG), linux=True, config=personal)
        self.assertEqual((need(mac, 'agents'), need(linux, 'agents'), need(mac, 'ssh_client')), ('none', 'root', 'key'))
        work = rollout.status_table(CATALOG, list(CATALOG), linux=False, config={'profile': 'work'})
        self.assertEqual(need(work, 'agents'), 'key')
        # an off chunk shows what it would ask for once enabled; an n/a one shows nothing
        off = rollout.status_table(CATALOG, ['dotfiles'], linux=True, config={'profile': 'work'})
        self.assertEqual((need(off, 'ssh_client'), need(off, 'containers')), ('key', 'both'))
        self.assertEqual(need(mac, 'sys_optional'), '-')

    def test_default_config_sets_no_setting_that_selects_secrets(self):
        # the wrapper reads only config.yml for these, the owner-todo prediction reads default.config.yml too
        defaults = rollout.load_yaml(rollout.ROOT / 'default.config.yml')
        self.assertEqual([key for key in rollout.SECRET_SETTINGS if key in defaults and key != 'profile'], [])

    def test_every_chunk_has_a_recovery_section(self):
        text = (ROOT / 'docs/rollout-recovery.md').read_text()
        for name in CATALOG:
            with self.subTest(chunk=name):
                self.assertRegex(text, r'(?m)^## ' + re.escape(name) + r'$')

    def test_dotfiles_recovery_restores_macos_ssh_agent(self):
        text = (ROOT / 'docs/rollout-recovery.md').read_text().split('## dotfiles\n')[1].split('\n## ')[0]
        for domain in ('gui', 'user'):
            self.assertIn(f'launchctl enable {domain}/$(id -u)/com.openssh.ssh-agent', text)
        for suffix in ('', '.env'):
            self.assertIn(f'launchctl bootout gui/$(id -u)/<ssh-agent label>{suffix}`', text)
            self.assertIn(f'<ssh-agent label>{suffix}.plist', text)

    def test_packages_recovery_uninstalls_one_pipx_environment_at_a_time(self):
        text = (ROOT / 'docs/rollout-recovery.md').read_text().split('## packages\n')[1].split('\n## ')[0]
        self.assertCountEqual(re.findall(r'`pipx uninstall ([^`]+)`', text), ['yamllint', 'ansible-lint'])

    def test_renamed_chunk_and_empty_request_hint(self):
        self.assertIn("renamed to 'agents_swarm'", rollout.suggest('agents_fleet', list(CATALOG)))
        res = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/rollout.py'), 'secret-fields', '--request', ''],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 2)
        self.assertIn('not valid JSON', res.stderr)



class SmokeOnlyTests(unittest.TestCase):
    def smoke(self, *args):
        return subprocess.run([str(ROOT / 'scripts/smoke-test.sh'), '--user-only', *args], capture_output=True, text=True)

    def test_unseen_selected_check_is_skip_and_fails(self):
        result = self.smoke('--only', 'no-such-check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('SKIP  no-such-check', result.stdout)

    def test_malformed_selection_is_refused(self):
        for bad in ['', 'a b', 'a,,b', ',a']:
            with self.subTest(value=bad):
                self.assertEqual(self.smoke('--only', bad).returncode, 2)

    def test_only_records_nothing_else(self):
        result = self.smoke('--only', 'no-such-check')
        self.assertEqual(result.stdout.count('SKIP'), 2)  # the line and the summary
        self.assertNotIn('PASS  ', result.stdout)


class MakeInjectionTests(unittest.TestCase):
    """The chunk name reaches the recipe through the environment, never as shell text."""

    def run_make(self, *args):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'injected'
            self.assertNotIn(' ', str(marker))
            # make re-expands a CHUNK= value, so $$ reaches the recipe as $: it would create the marker file if the
            # recipe put the value into the shell command line.
            # -o .venv: never build one here, where a failed pip would read as the refusal
            result = subprocess.run(['make', '-o', '.venv', *[a.replace('PAYLOAD', f'$$(>{marker})') for a in args]], cwd=ROOT,
                                    capture_output=True, text=True, timeout=120)
            return result, marker.exists()  # evaluate before the temporary directory disappears

    def test_chunk_variable_is_not_executed(self):
        for target in ('verify', 'plan', 'apply'):
            with self.subTest(target=target):
                result, created = self.run_make(target, 'CHUNK=PAYLOAD')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('unknown chunk', result.stderr)
                self.assertFalse(created, 'CHUNK was executed as shell text')

    def test_container_variable_is_not_executed(self):
        result, created = self.run_make('smoke-test-container', 'CONTAINER=PAYLOAD')
        self.assertIn('invalid CONTAINER name', result.stderr)
        self.assertFalse(created, 'CONTAINER was executed as shell text')


@unittest.skipUnless(platform.system() == 'Linux', 'system chunks are linux_only: refused before the prompt elsewhere')
class ConfirmationTests(unittest.TestCase):
    """The high-risk prompt must reach the terminal (stderr), never the arguments make captures (stdout)."""

    def run_with_tty(self, answer):
        master, slave = pty.openpty()
        try:
            process = subprocess.Popen([sys.executable, str(ROOT / 'scripts/rollout.py'), 'chunk-args', 'sys_signin',
                                        '--config', config('')],
                                       stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            os.write(master, (answer + '\n').encode())
            out, err = process.communicate(timeout=60)
            return process.returncode, out, err
        finally:
            os.close(master)
            os.close(slave)

    def test_correct_name_prints_only_arguments_on_stdout(self):
        code, out, err = self.run_with_tty('sys_signin')
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith('--tags common,system'), out)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn('high risk', err)

    def test_wrong_name_is_refused(self):
        code, out, err = self.run_with_tty('yes')
        self.assertEqual(code, 2)
        self.assertEqual(out, '')
        self.assertIn('not confirmed', err)

    def test_mixed_verify_set_has_no_scope_flag(self):
        command = rollout.verify_command(CATALOG, ['dotfiles', 'sys_mounts'])
        self.assertNotIn('--user-only', command)
        self.assertNotIn('--system-only', command)

    def test_malformed_yaml_is_a_clean_error(self):
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/rollout.py'), 'skip-tags',
                                 '--config', config('rollout_enable: [unclosed\n')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('not valid YAML', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_a_missing_ansible_or_an_unreadable_file_is_not_called_bad_yaml(self):
        code = ("import runpy, sys; sys.modules['ansible'] = None; sys.argv = ['rollout.py', 'status']; "
                "runpy.run_path(%r, run_name='__main__')" % str(ROOT / 'scripts/rollout.py'))
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertRegex(result.stderr, r'^ERROR: rollout\.yml needs ansible to be read, which does not load in .*make bootstrap\n$')
        with tempfile.TemporaryDirectory() as directory:  # a folder in the file's place: unreadable for root too
            with self.assertRaisesRegex(rollout.RolloutError, r'^cannot read .*: Is a directory$'):
                rollout.load_yaml(directory)


class UxTests(unittest.TestCase):
    def test_bad_type_error_names_config_and_echoes_the_value(self):
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/rollout.py'), 'skip-tags', '--config',
                                 config("rollout_enable: 'All'\n")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("config.yml: rollout_enable is 'All' (str)", result.stderr)

    def test_config_is_validated_before_preflight_and_any_sudo_prompt(self):
        makefile = (ROOT / 'Makefile').read_text()
        for target in ('all', 'update', 'check'):
            with self.subTest(target=target):
                line = re.search(rf'(?m)^{target}: (.*)$', makefile).group(1).split()
                self.assertLess(line.index('rollout-banner'), line.index('preflight'))
        self.assertIn('rollout-banner', re.search(r'(?m)^system: (.*)$', makefile).group(1))
        self.assertIn('rollout-banner', re.search(r'(?m)^plan: (.*)$', makefile).group(1))


class LinuxOnlyTests(unittest.TestCase):
    """linux_only chunks: n/a in status, passed over by verify and refused by plan/apply on macOS."""

    LINUX_ROLES = {'distrobox', 'login_shell', 'redhat', 'repos_dnf'}

    def test_linux_only_marks_exactly_the_roles_gated_to_linux(self):
        marked = {n for n, e in CATALOG.items() if e.get('linux_only')}
        self.assertEqual(marked, self.LINUX_ROLES | {n for n in CATALOG if n.startswith('sys_')})

    def test_linux_only_must_be_a_bool(self):
        broken = config('rollout_catalog:\n  a: {desc: x, risk: low, linux_only: "yes"}\n')
        with self.assertRaisesRegex(rollout.RolloutError, 'linux_only must be true or false'):
            rollout.load_catalog(Path(broken))

    def test_sudo_must_be_a_bool(self):
        for value in ('', '"no"', '0'):  # an empty one read as false: no password asked, root tasks left out
            with self.subTest(value=value), self.assertRaisesRegex(rollout.RolloutError, 'sudo must be true or false'):
                rollout.load_catalog(Path(config('rollout_catalog:\n  a: {desc: x, risk: low, sudo: %s}\n' % value)))

    def test_macos_only_checks_count_only_on_macos(self):
        # on Linux a chunk with only verify_macos checks has no smoke check: make verify sends it to make plan
        self.assertEqual(rollout.checks_for({'verify_macos': ['macos-firewall']}, linux=True), [])
        self.assertEqual(rollout.checks_for(CATALOG['desktop'], linux=True), [])
        self.assertEqual(rollout.checks_for(CATALOG['chrome'], linux=True), ['chrome-profiles', 'chrome-policy'])
        self.assertIn('macos-firewall', rollout.checks_for(CATALOG['desktop'], linux=False))
        self.assertEqual(rollout.checks_for(CATALOG['containers'], linux=False)[-3:],
                         ['podman-machine', 'docker-shim', 'podman-machine-registry-login'])

    def test_nothing_is_not_here_on_linux(self):
        self.assertEqual(rollout.not_here(CATALOG, list(CATALOG), linux=True), [])

    def test_status_shows_na_on_macos_only(self):
        mac = rollout.status_table(CATALOG, list(CATALOG), linux=False)
        linux = rollout.status_table(CATALOG, list(CATALOG), linux=True)
        row = next(line for line in mac if ' sys_auditd ' in line)
        self.assertIn(' n/a ', row)
        self.assertIn(' ON ', next(line for line in mac if ' dotfiles ' in line))
        self.assertFalse(any(' n/a ' in line for line in linux))

    def test_plan_and_apply_refuse_linux_only_chunks_on_macos(self):
        with self.assertRaisesRegex(rollout.RolloutError, 'Linux-only'):
            rollout.chunk_args(CATALOG, list(CATALOG), 'sys_mounts', linux=False)
        self.assertIn('--tags', rollout.chunk_args(CATALOG, list(CATALOG), 'dotfiles', linux=False))
        self.assertIn('--tags', rollout.chunk_args(CATALOG, list(CATALOG), 'sys_mounts', linux=True))



class UserPathsTests(unittest.TestCase):
    """user_paths: a change there leaves a chunk's root part done, so only tasks that run without root may read them."""

    @staticmethod
    def load(path):
        loader = type('Loader', (yaml.SafeLoader,), {})
        loader.add_multi_constructor('!', lambda loader, suffix, node: loader.construct_scalar(node)
                                     if isinstance(node, yaml.ScalarNode) else None)
        return yaml.load(path.read_text(), Loader=loader) or []  # noqa: S506 - SafeLoader subclass

    @classmethod
    def tasks(cls, items, become=False):
        """Every task in a task list with its effective become, blocks and their rescue/always included."""
        for task in items or []:
            if not isinstance(task, dict):
                continue
            here = bool(task.get('become', become))
            yield task, here
            for key in ('block', 'rescue', 'always'):
                yield from cls.tasks(task.get(key), here)

    def test_files_in_user_paths_are_read_only_by_tasks_that_run_without_root(self):
        plays = self.load(ROOT / 'site.yml')
        root_roles = {(r['role'] if isinstance(r, dict) else r) for play in plays for r in play.get('roles', [])
                      if play.get('become') or (isinstance(r, dict) and r.get('become'))}  # play- or role-level become
        listed = 0
        for name, entry in CATALOG.items():
            for pattern in entry.get('user_paths', []):
                matches = [p for p in ROOT.glob(pattern) if p.is_file()]
                self.assertTrue(matches, f'{name}: user_paths {pattern} matches no file')
                self.assertTrue(set(entry.get('user_paths', [])) <= set(entry.get('paths', [])) or any(
                    Path(pattern).match(path) or pattern.startswith(path.rstrip('*')) for path in entry.get('paths', [])),
                    f'{name}: user_paths {pattern} is not under its paths')
                for path in matches:
                    listed += 1
                    rel = path.relative_to(ROOT)
                    self.assertEqual(rel.parts[0], 'roles', f'{rel}: user_paths holds role files only')
                    role = rel.parts[1]
                    self.assertNotIn(role, root_roles, f'{rel}: role {role} runs in a play with become')
                    if rel.parts[2] == 'tasks':
                        for task, become in self.tasks(self.load(path)):
                            self.assertFalse(become, f'{rel}: task {task.get("name")} runs with become')
                    # every task that names the file (template src, include) must run without root
                    users = 0
                    readers = [f for d in ('tasks', 'handlers') for ext in ('yml', 'yaml') for f in ROOT.glob(f'roles/*/{d}/**/*.{ext}')]
                    for task_file in readers:  # every role's tasks and handlers: another role may name the file too
                        for task, become in self.tasks(self.load(task_file)):
                            body = {k: v for k, v in task.items() if k not in ('block', 'rescue', 'always')}
                            if path.name in json.dumps(body, default=str):
                                users += 1
                                self.assertFalse(become, f'{rel}: read by {task_file.name} task {task.get("name")}, which runs with become')
                    if rel.parts[2] == 'templates':  # a template another one includes is read wherever that one is
                        covered = {q for pat in entry['user_paths'] for q in ROOT.glob(pat)}
                        for other in (ROOT / 'roles' / role / 'templates').rglob('*'):
                            pull = r'\{%-?\s*(?:include|import|from)\s+[\'"]' + re.escape(path.name) + '[\'"]'
                            if other != path and other.is_file() and re.search(pull, other.read_text(errors='replace')):
                                users += 1
                                self.assertIn(other, covered, f'{rel}: included by {other.name}, which is not in user_paths')
                    self.assertTrue(users or rel.parts[2] != 'templates', f'{rel}: no task reads it')
        self.assertTrue(listed, 'no chunk lists user_paths: the test checks nothing')


class NoSudoTests(unittest.TestCase):
    """make NOSUDO=1: a sudo chunk runs without a password and skips its root-only (become) tasks."""

    def test_no_sudo_skips_become_and_drops_the_password_prompt(self):
        args = rollout.chunk_args(CATALOG, list(CATALOG), 'packages', no_sudo=True)
        self.assertNotIn('--ask-become-pass', args)
        self.assertIn('become', args[args.index('--skip-tags') + 1].split(','))
        self.assertIn('--ask-become-pass', rollout.chunk_args(CATALOG, list(CATALOG), 'packages'))

    def test_no_sudo_refuses_chunks_where_every_task_needs_root(self):
        for name in ['sys_auditd', 'repos_dnf', 'login_shell']:
            with self.subTest(chunk=name), self.assertRaisesRegex(rollout.RolloutError, 'NOSUDO=1 would apply nothing'):
                rollout.chunk_args(CATALOG, list(CATALOG), name, no_sudo=True)

    def test_no_sudo_cli_keeps_stdout_to_the_arguments(self):
        # make captures stdout as ansible-playbook arguments: the NOSUDO note must go to stderr only
        base = [sys.executable, str(ROOT / 'scripts/rollout.py'), 'chunk-args', '--config', config('')]
        for extra in ([], ['--preview']):
            with self.subTest(extra=extra):
                result = subprocess.run(base + extra + ['--no-sudo', 'packages'], capture_output=True, text=True,
                                        stdin=subprocess.DEVNULL, env=dict(os.environ, **ANSIBLE_ENV))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith('--tags common,packages --skip-tags '), result.stdout)
                self.assertNotIn('--ask-become-pass', result.stdout)
                self.assertIn('NOSUDO: root-only tasks', result.stderr)

    def test_no_sudo_leaves_no_sudo_chunks_unchanged(self):
        self.assertEqual(rollout.chunk_args(CATALOG, list(CATALOG), 'dotfiles', no_sudo=True),
                         rollout.chunk_args(CATALOG, list(CATALOG), 'dotfiles'))

    def test_sudo_macos_false_drops_the_prompt_only_on_macos(self):
        # containers' root steps (subuid/subgid, linger, kind modules) are Linux-only: no password prompt on macOS
        linux = rollout.chunk_args(CATALOG, list(CATALOG), 'containers', linux=True)
        mac = rollout.chunk_args(CATALOG, list(CATALOG), 'containers', linux=False)
        self.assertIn('--ask-become-pass', linux)
        self.assertNotIn('become', linux[linux.index('--skip-tags') + 1].split(','))
        self.assertNotIn('--ask-become-pass', mac)
        self.assertIn('become', mac[mac.index('--skip-tags') + 1].split(','))
        row = next(line for line in rollout.status_table(CATALOG, list(CATALOG), linux=False) if ' containers ' in line)
        self.assertRegex(row, r'containers\s+medium\s+ON\s+key\s')
        bad = config('rollout_catalog:\n  a: {desc: x, risk: low, sudo_macos: maybe}\n')
        with self.assertRaises(rollout.RolloutError):
            rollout.load_catalog(bad)

    # The chunks each Ansible tag of a role target applies
    TAG_CHUNKS = {'dotfiles': ['dotfiles'], 'packages': ['packages'], 'git_repos': ['repos'], 'notes': ['repos'],
                  'ssh': ['ssh_client'], 'desktop': ['desktop'], 'repos_dnf': ['repos_dnf'], 'redhat': ['redhat'],
                  'containers': ['containers'], 'claude': ['agents'], 'codex': ['agents'], 'acli': ['agents'],
                  'distrobox': ['distrobox'], 'system': [n for n in CATALOG if n.startswith('sys_')]}

    USER_PART_ONLY = ('acli-login', 'codex')

    def test_targets_that_run_tagged_plays_ask_for_sudo_exactly_when_their_chunks_need_it(self):
        # Every Makefile recipe running `ansible-playbook site.yml --tags ...`: on each platform the password prompt
        # (after expanding the Darwin conditional) must match rollout.needs_sudo for the chunks its tags apply
        makefile = (ROOT / 'Makefile').read_text()
        found = {}
        for rule in re.finditer(r'(?m)^([\w%.-]+):[^\n]*\n((?:\t[^\n]*\n)+)', makefile):
            tags = re.search(r'ansible-playbook site\.yml\b[^\n]*?--tags (\S+)', rule.group(2))
            if tags:
                found[rule.group(1)] = (tags.group(1).split(','), rule.group(2))
        for expected in ('minimal', 'repos-%', 'acli-login', 'containers', 'claude', 'system', 'dotfiles'):
            self.assertIn(expected, found)
        for target, (tags, recipe) in found.items():
            chunks = []
            for tag in tags:
                if tag != 'common':
                    self.assertIn(tag, self.TAG_CHUNKS, f'{target}: map the tag {tag} to its chunks in TAG_CHUNKS')
                    chunks += self.TAG_CHUNKS[tag]
            for linux in (False, True):
                with self.subTest(target=target, linux=linux):
                    expanded = re.sub(r'\$\(if \$\(filter Darwin,\$\(shell uname -s\)\),([^,()]*),([^,()]*)\)',
                                      lambda m: m.group(2 if linux else 1), recipe)
                    self.assertNotIn('$(if', expanded)
                    wanted = any(rollout.needs_sudo(CATALOG[c], linux=linux) for c in chunks)
                    if linux and target in self.USER_PART_ONLY:
                        wanted = False  # runs the agents chunk's user-level tasks only; its root part is make apply CHUNK=agents
                    self.assertEqual('--ask-become-pass' in expanded, wanted, expanded)

    def test_makefile_passes_no_sudo_only_for_nosudo_1(self):
        makefile = (ROOT / 'Makefile').read_text()
        for target in ('plan', 'apply'):
            with self.subTest(target=target):
                recipe = re.search(rf'(?ms)^{target}: .*?(?=^\S)', makefile).group(0)
                self.assertIn('$(if $(filter 1,$(NOSUDO)),--no-sudo)', recipe)


if __name__ == '__main__':
    unittest.main()
