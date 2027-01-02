#!/usr/bin/env python3
"""Check runtime option compatibility against real Podman without creating containers."""
from pathlib import Path
import configparser
import json
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / 'roles/distrobox/files/podman-distrobox.py'
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))


class PodmanRuntimeTests(unittest.TestCase):
    def test_template_selects_exactly_one_network(self):
        for host_network in [True, False, 'true', 'false']:
            with self.subTest(host_network=host_network), tempfile.TemporaryDirectory() as directory:
                directory = Path(directory)
                ini = directory / 'distrobox.ini'
                play = directory / 'render.yml'
                play.write_text(yaml.safe_dump([{
                    'name': 'Render production Distrobox network configuration',
                    'hosts': 'localhost', 'gather_facts': False,
                    'vars': {'distrobox_container_name': 'network-fixture',
                             'distrobox_container_image': 'fixture-image',
                             'distrobox_use_host_network': host_network,
                             'distrobox_packages': [], 'distrobox_host_exec_commands': []},
                    'tasks': [{'ansible.builtin.template': {
                        'src': str(ROOT / 'roles/distrobox/templates/distrobox.ini.j2'),
                        'dest': str(ini), 'mode': '0600'}}],
                }]))
                env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)],
                                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                config = configparser.ConfigParser()
                config.read(ini)
                section = config['network-fixture']
                # Distrobox supplies host networking unless unshare_netns is set.
                networks = [] if section.getboolean('unshare_netns', fallback=False) else ['host']
                for flag in shlex.split(section['additional_flags']):
                    if flag.startswith('--network='):
                        networks.append(flag.split('=', 1)[1])
                self.assertEqual(networks, ['host' if host_network in (True, 'true') else 'pasta'])

    def test_helper_moves_runtime_first_and_drops_remote_settings(self):
        remote = {'CONTAINER_HOST': '', 'CONTAINER_CONNECTION': 'untrusted-fixture',
                  'CONTAINER_SSHKEY': '/fixture/key', 'DOCKER_HOST': 'tcp://fixture'}
        with mock.patch.dict(os.environ, remote), \
                mock.patch.object(sys, 'argv', [str(HELPER), 'create', '--runtime=crun', '--name', 'x']), \
                mock.patch('os.execv') as execv:
            runpy.run_path(str(HELPER), run_name='__main__')
            for name in remote:
                self.assertNotIn(name, os.environ)
        execv.assert_called_once_with('/usr/bin/podman', ['/usr/bin/podman', '--runtime=crun', 'create', '--name', 'x'])

    @unittest.skipUnless(shutil.which('podman') and Path('/usr/bin/podman').exists(), 'Native Podman unavailable')
    def test_real_global_runtime_option(self):
        for arguments in [['create', '--runtime=crun', '--help'], ['create', '--help']]:
            with self.subTest(arguments=arguments):
                env = dict(os.environ, CONTAINER_HOST='', CONTAINER_CONNECTION='untrusted-fixture', CONTAINER_SSHKEY='/fixture/key')
                result = subprocess.run([sys.executable, str(HELPER), *arguments], env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('Create', result.stdout)


@unittest.skipUnless(ANSIBLE.exists(), 'needs ansible-playbook')
class ContainerTaskTests(unittest.TestCase):
    def run_tasks(self, directory, tasks, expect_error=None, check=False, container_tasks=None, **variables):
        play = [{'hosts': 'localhost', 'gather_facts': False,
                 'vars': {'is_linux': True, 'system_is_container': False, **variables}, 'tasks': tasks}]
        if container_tasks:
            play.append({'hosts': 'containers', 'gather_facts': False, 'vars': {'ansible_connection': 'local'},
                         'tasks': container_tasks})
        playbook = directory / 'play.yml'
        playbook.write_text(yaml.safe_dump(play))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)] + (['--check'] if check else []),
                                capture_output=True, text=True, cwd=directory,
                                timeout=int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '300')),
                                env={**os.environ, 'HOME': str(directory), 'PATH': f"{directory}:{os.environ['PATH']}",
                                     'ANSIBLE_LOCAL_TEMP': str(directory / 'tmp'),
                                     'ANSIBLE_REMOTE_TEMP': str(directory / 'tmp'),
                                     'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})
        if expect_error:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(expect_error, result.stdout + result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_prune_cleanup_preserves_custom_units(self):
        source = (ROOT / 'roles/containers/tasks/main.yml').read_text()
        tasks = yaml.safe_load(source.split('# --- Disable podman-prune')[1].split('\n', 1)[1].split('# --- environment.d')[0])
        for task in tasks:
            if 'ansible.builtin.systemd' in task:
                action = task.pop('ansible.builtin.systemd')
                task['ansible.builtin.debug'] = {'msg': 'timer stopped' if 'state' in action else 'reloaded'}
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            for folder in ('templates', 'files'):
                (home / folder).symlink_to(ROOT / 'roles/containers' / folder)
            service, timer = home / 'podman-prune.service', home / 'podman-prune.timer'
            variables = dict(_containers_systemd_user_dir=name, containers_prune_enabled=False,
                             containers_prune_schedule='weekly', ansible_managed='Ansible managed')
            deploy = [t for t in yaml.safe_load(source) if t['name'].startswith('Deploy podman-prune.')]
            self.run_tasks(home, deploy, **dict(variables, containers_prune_enabled=True))
            originals = {unit: unit.read_text() for unit in (service, timer)}
            for custom in (True, False):
                with self.subTest(custom=custom):
                    for unit, content in originals.items():
                        unit.write_text(content + '# local edit\n' if custom else content)
                    output = self.run_tasks(home, tasks, **variables)
                    self.assertEqual('timer stopped' in output, not custom)
                    for unit, content in originals.items():
                        self.assertEqual(unit.exists(), custom)
                        if custom:
                            self.assertEqual(unit.read_text(), content + '# local edit\n')
                    if custom:
                        self.assertIn('WARNING', output)
            with self.subTest('generated with a schedule config no longer names'):
                for unit in originals:
                    unit.unlink(missing_ok=True)
                self.run_tasks(home, deploy, **dict(variables, containers_prune_enabled=True,
                                                    containers_prune_schedule='daily'))
                self.assertIn('timer stopped', self.run_tasks(home, tasks, **variables))
                self.assertFalse(timer.exists() or service.exists())

    def test_system_registry_policy_removes_only_generated_dropin(self):
        source = (ROOT / 'roles/containers/tasks/main.yml').read_text()
        tasks = yaml.safe_load(source[source.index('- name: Set FQIN'):source.index('# Migration: older releases')])
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            (home / 'templates').symlink_to(ROOT / 'roles/containers/templates')
            dropin = home / 'registries.conf.d/50-fqin.conf'

            def apply(system):
                self.run_tasks(home, tasks, containers_config_dir=name, containers_enforce_fqin=True,
                               containers_enforce_fqin_override=False, ansible_managed='Ansible managed',
                               containers_registries_system_stat={'stat': {'exists': system}})

            apply(False)
            self.assertTrue(dropin.exists())
            apply(True)
            self.assertFalse(dropin.exists())
            custom = 'unqualified-search-registries = ["example.org"]\n'
            dropin.write_text(custom)
            apply(True)
            self.assertTrue(dropin.exists())
            self.assertEqual(dropin.read_text(), custom)

    @staticmethod
    def stub(home, command, body):
        path = home / command
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)

    def test_toolbox_checks_image_before_removing_container(self):
        role = yaml.safe_load((ROOT / 'roles/distrobox/tasks/main.yml').read_text())
        tasks = [role[0], next(t for t in role if t['name'] == 'Create container via Toolbx')]
        defaults = yaml.safe_load((ROOT / 'roles/distrobox/defaults/main.yml').read_text())
        defaults.update(distrobox_container_exists={'rc': 0}, distrobox_use_toolbox=True,
                        distrobox_container_replace=True, is_linux=True)
        for digest, pull, create, expected in [('abcd', 0, 1, []), ('a' * 64 + ':tag', 0, 1, []),
                                                ('a' * 64, 1, 0, ['pull']), (None, 0, 1, ['pull', 'rm', 'create']),
                                                (None, 0, 0, ['pull', 'rm', 'create'])]:
            with self.subTest(digest=digest, pull=pull, create=create), tempfile.TemporaryDirectory() as name:
                home = Path(name)
                self.stub(home, 'podman', f'echo "$1" >> "$HOME/log"\nexit {pull}')
                self.stub(home, 'toolbox', f'echo "$1" >> "$HOME/log"\nif [ "$1" = create ]; then exit {create}; fi')
                error = 'SECURITY: distrobox' if not expected else 'toolbox create failed' if pull or create else None
                variables = dict(defaults)
                if digest:
                    variables['distrobox_container_image'] = 'quay.io/example/dev@sha256:' + digest
                self.run_tasks(home, tasks, error, **variables)
                log = home / 'log'
                self.assertEqual(log.read_text().splitlines() if log.exists() else [], expected)

    def test_oc_download_uses_reviewed_pin(self):
        role = yaml.safe_load((ROOT / 'roles/distrobox/tasks/main.yml').read_text())
        register = next(t for t in role if 'ansible.builtin.add_host' in t)
        provision = yaml.safe_load((ROOT / 'roles/distrobox/tasks/container-provision.yml').read_text())
        block = next(t['block'] for t in provision if t['name'] == 'Download and install oc + kubectl')
        # Supply the mirror's answer without a network request and inspect the actual download argument.
        probes = [t for t in block if 'ansible.builtin.set_fact' in t or 'ansible.builtin.assert' in t]
        checksum = next(t['ansible.builtin.get_url']['checksum'] for t in block if 'ansible.builtin.get_url' in t)
        probes.append({'ansible.builtin.debug': {'msg': checksum}})
        defaults = yaml.safe_load((ROOT / 'roles/distrobox/defaults/main.yml').read_text())
        packages = yaml.safe_load((ROOT / 'roles/packages/defaults/main.yml').read_text())
        for pin in (None, 'b' * 64):
            with self.subTest(pin=pin), tempfile.TemporaryDirectory() as name:
                register['ansible.builtin.add_host']['container_oc_checksums'] = {
                    'content': 'c' * 64 + '  openshift-client-linux.tar.gz'}
                if pin:
                    defaults['packages_oc_sha256'] = pin
                output = self.run_tasks(Path(name), [register], container_tasks=probes, **defaults,
                                        distrobox_tool='toolbox', distrobox_python={'rc': 0, 'stdout': '/usr/bin/python3'},
                                        real_user_id='fixture', real_user_home=name)
                self.assertIn('sha256:' + (pin or packages['packages_oc_sha256']), output)

    def test_missing_python_reaches_bootstrap(self):
        role = yaml.safe_load((ROOT / 'roles/distrobox/tasks/main.yml').read_text())
        tasks = role[next(i for i, t in enumerate(role) if t['name'] == 'Check if container is running'):]
        pre = yaml.safe_load((ROOT / 'site.yml').read_text())[-1]['pre_tasks']
        names = [t['name'] for t in pre]
        bootstrap = pre[names.index('Bootstrap Python inside container'):names.index('Gather minimal facts')]
        bootstrap.append({'ansible.builtin.debug': {'msg': 'ready for facts with {{ ansible_python_interpreter }}'}})
        defaults = yaml.safe_load((ROOT / 'roles/distrobox/defaults/main.yml').read_text())
        for succeeds, check in [(True, False), (False, False), (False, True)]:
            with self.subTest(succeeds=succeeds, check=check), tempfile.TemporaryDirectory() as name:
                home = Path(name)
                self.stub(home, 'podman', 'if [ "$1" = inspect ]; then echo true; else exit 127; fi')
                # Only the simulated container's commands are visible to raw sh -c.
                self.stub(home, 'sh', 'PATH="$HOME" exec /bin/sh "$@"')
                self.stub(home, 'sudo', '/bin/ln -sf /bin/true "$HOME/python3"' if succeeds else 'exit 1')
                output = self.run_tasks(home, tasks, None if succeeds or check else 'No working Python', check=check,
                                        container_tasks=bootstrap,
                                        **dict(defaults, fapolicyd_enforcing=True), distrobox_tool='toolbox',
                                        real_user_id='fixture', real_user_home=name)
                self.assertEqual(f'ready for facts with {home}/python3' in output, succeeds)

    def test_golangci_checksum_failure_stops_provisioning(self):
        tasks = yaml.safe_load((ROOT / 'roles/distrobox/tasks/container-provision.yml').read_text())
        tasks = [t for t in tasks if t['name'] in ('Install golangci-lint via go install', 'Report go install failures')]
        for message, fatal in [('checksum mismatch', True), ('SECURITY ERROR', True), ('connection timed out', False)]:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as name:
                home = Path(name)
                self.stub(home, 'go', f'echo "{message}" >&2\nexit 1')
                output = self.run_tasks(home, tasks, message if fatal else None, ansible_env={'HOME': name},
                                        distrobox_golangci_lint_version='v2.12.2', proxy_url='',
                                        container_golangci_lint_check={'rc': 1}, container_subctl_result={})
                if not fatal:
                    self.assertIn('go install FAILED', output)
                    self.assertIn(message, output)

    def test_oc_checksum_mismatch_stops_and_check_mode_skips_download(self):
        provision = yaml.safe_load((ROOT / 'roles/distrobox/tasks/container-provision.yml').read_text())
        tasks = [next(t for t in provision if t['name'] == 'Download and install oc + kubectl')]
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            (home / '4.22.8').mkdir()
            (home / '4.22.8/openshift-client-linux.tar.gz').write_bytes(b'not the reviewed archive')
            variables = dict(ansible_facts={'user_id': 'root'}, container_oc_check={'rc': 1},
                             distrobox_oc_version='4.22.8', distrobox_oc_sha256='0' * 64,
                             distrobox_oc_mirror_url=home.as_uri(), distrobox_oc_fetch_retries=1,
                             distrobox_oc_fetch_delay=0)
            self.run_tasks(home, tasks, 'SECURITY', **variables)
            self.run_tasks(home, tasks, check=True, **variables)
            summary = [t for t in provision if t['name'] in ('Install golangci-lint via go install', 'Provisioning summary')]
            skipped = {'skipped': True}
            output = self.run_tasks(home, summary, check=True, **variables, ansible_env={'HOME': name},
                                    container_dnf_result=skipped, proxy_url='',
                                    distrobox_golangci_lint_version='v2.12.2', distrobox_subctl_version='v0.24.0',
                                    container_subctl_result=skipped, container_golangci_lint_check={'rc': 2},
                                    container_subctl_check={'rc': 0, 'stdout': 'subctl version: v0.24.0-rc1'}, container_host_exec={'stat': {'exists': False}},
                                    container_oc_export_stat={'results': []})
            self.assertIn('golangci-lint: installation pending', output)
            self.assertIn('subctl       : installation pending', output)

    def test_oc_pending_export_in_check_mode(self):
        source = (ROOT / 'roles/distrobox/tasks/container-provision.yml').read_text()
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            tasks = yaml.safe_load(source[source.index('- name: Export container tools'):source.index(
                '- name: Confirm oc is available (container side)')].replace('/run/host/', name + '/'))
            tasks.append(next(t for t in yaml.safe_load(source) if t.get('name') == 'Provisioning summary'))
            variables = dict(ansible_env={'HOME': name}, container_host_exec={'stat': {'exists': True}})
            self.stub(home, 'distrobox-host-exec', 'exit 1')
            self.stub(home, 'distrobox-export', 'exit 1')
            output = self.run_tasks(home, tasks, check=True, **variables)
            self.assertIn('export pending', output)
            self.run_tasks(home, tasks, 'oc was not exported', **variables)
            self.stub(home, 'distrobox-export', 'mkdir -p "$HOME/.local/bin"; touch "$HOME/.local/bin/$TOOL"')
            self.run_tasks(home, tasks, **variables)
            self.assertTrue((home / '.local/bin/oc').exists())

    def test_disabled_environment_d_removes_only_the_generated_file(self):
        tasks = [t for t in yaml.safe_load((ROOT / 'roles/containers/tasks/main.yml').read_text())
                 if 'environment.d' in t.get('name', '')]
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            config = home / '.config/environment.d/containers.conf'
            config.parent.mkdir(parents=True)

            def apply(enabled):
                self.run_tasks(home, tasks, ansible_facts={'user_dir': name}, containers_environment_d_enabled=enabled)

            apply(True)
            generated = config.read_text()
            apply(False)
            self.assertFalse(config.exists())
            custom = generated + 'MY_SETTING=keep\n'
            config.write_text(custom)
            apply(False)
            self.assertTrue(config.exists())
            self.assertEqual(config.read_text(), custom)
            apply(True)
            self.assertEqual([f.read_text() for f in config.parent.glob('containers.conf.*~')], [custom])

    def test_distrobox_ini_ownership(self):
        tasks = yaml.safe_load((ROOT / 'roles/distrobox/tasks/main.yml').read_text())
        tasks = [t for t in tasks if 'distrobox_ini_path' in str(t) and 'block' not in t]
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            ini = home / 'config/distrobox.ini'
            ini.parent.mkdir()
            (home / 'distrobox.ini.j2').symlink_to(ROOT / 'roles/distrobox/templates/distrobox.ini.j2')
            header = yaml.safe_load((ROOT / 'group_vars/all/vars.yml').read_text())['ansible_managed']

            def apply(installed, error=None, image='fixture'):
                self.run_tasks(home, tasks, error, distrobox_ini_path=str(ini), distrobox_check={'rc': int(not installed)},
                               distrobox_use_distrobox=installed, fapolicyd_enforcing=False, ansible_managed=header,
                               distrobox_container_name='dev', distrobox_container_image=image,
                               distrobox_use_host_network=True, distrobox_packages=[], distrobox_host_exec_commands=[])

            custom = f'# Ansible managed by me\n[mine]\n# {header}\nimage=keep\n'
            for installed in (True, False):
                with self.subTest(installed=installed):
                    ini.write_text(custom)
                    apply(installed, 'unmanaged' if installed else None)
                    self.assertEqual(ini.read_text(), custom)
            ini.unlink(missing_ok=True)
            apply(True)
            generated = ini.read_text()
            apply(True, image='replacement')
            self.assertIn('image=replacement', ini.read_text())
            self.assertEqual([f.read_text() for f in ini.parent.glob('distrobox.ini.*~')], [generated])
            apply(False)
            self.assertFalse(ini.exists())
            for installed in (True, False):
                with self.subTest(legacy=True, installed=installed):
                    ini.write_text('# Ansible managed\n[old]\n')
                    apply(installed)
                    if installed:
                        self.assertEqual(ini.read_text(), generated)
                    else:
                        self.assertFalse(ini.exists())

    def test_oc_host_locations(self):
        source = (ROOT / 'roles/distrobox/tasks/container-provision.yml').read_text()
        verify = source.split('# --- Verify ---')[1].split('- name: Confirm oc is available (container side)')[0]
        for location in ('usr/bin', 'usr/local/bin', '.local/bin', None):
            with self.subTest(location=location), tempfile.TemporaryDirectory() as name:
                if location:
                    oc = Path(name) / location / 'oc'
                    oc.parent.mkdir(parents=True)
                    oc.touch()
                checks = yaml.safe_load(verify.replace('/run/host/', name + '/'))
                checks.append(next(t for t in yaml.safe_load(source) if t.get('name') == 'Provisioning summary'))
                output = self.run_tasks(Path(name), checks, None if location else 'oc was not exported',
                                        ansible_env={'HOME': name}, container_host_exec={'stat': {'exists': True}})
                if location:
                    self.assertIn('~/.local/bin/oc present' if location == '.local/bin' else 'N/A (host provides oc)', output)

    def run_play(self, directory, user, files):
        self.run_tasks(directory, [{'ansible.builtin.import_tasks': str(ROOT / 'roles/common/tasks/rootless_podman.yml')}],
                       csb_rhel=False, real_user_id=user, _rootless_podman_files=[str(f) for f in files],
                       _rootless_podman_linger=False)

    def test_existing_range_is_kept_and_a_new_one_overlaps_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            subuid, subgid = d / 'subuid', d / 'subgid'
            subuid.write_text('# comment\nalice:524288:65536\nme:100000:65536\n')
            subgid.write_text('alice:100000:65536\nbob:300000:70000\n')
            self.run_play(d, 'me', [subuid, subgid])
            # an existing range is never rewritten; the other file gets a block above the highest end (370000)
            self.assertEqual(subuid.read_text(), '# comment\nalice:524288:65536\nme:100000:65536\n')
            self.assertEqual(subgid.read_text().splitlines()[-1], 'me:370000:65536')
            self.run_play(d, 'me', [subuid, subgid])  # idempotent
            self.assertEqual(subgid.read_text().count('me:'), 1)
            # a user without any entry and no file yet: created at the 165536 floor
            fresh = d / 'fresh'
            self.run_play(d, 'newuser', [fresh])
            self.assertEqual(fresh.read_text(), 'newuser:165536:65536\n')


@unittest.skipUnless(ANSIBLE.exists(), 'needs ansible-playbook')
class RoleGateTests(unittest.TestCase):
    """Evaluate the production `when:` (and debug messages) of selected distrobox tasks without running their bodies."""

    def gates(self, filename, select, variables):
        tasks = yaml.safe_load((ROOT / filename).read_text())
        probes = []
        for index, task in enumerate(tasks):
            if not select(task):
                continue
            message = (task.get('ansible.builtin.debug') or {}).get('msg', 'ran')
            probe = {'name': task['name'], 'ansible.builtin.debug': {'msg': 'GATE %d: %s' % (index, message)},
                     'when': task['when']}
            if 'vars' in task:
                probe['vars'] = task['vars']
            probes.append(probe)
        self.assertTrue(probes)
        with tempfile.TemporaryDirectory() as directory:
            playbook = Path(directory) / 'gates.yml'
            playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': variables,
                                                 'tasks': probes}]))
            result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
                                    capture_output=True, text=True, cwd=directory,
                                    timeout=int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '300')),
                                    env={**os.environ, 'ANSIBLE_LOCAL_TEMP': str(Path(directory) / 'tmp'),
                                         'ANSIBLE_STDOUT_CALLBACK': 'ansible.builtin.default',
                                         'ANSIBLE_CALLBACK_RESULT_FORMAT': 'json',
                                         'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        messages = [json.loads(text) for text in re.findall(r'"msg": ("GATE (?:[^"\\]|\\.)*")', result.stdout)]
        return {tasks[int(index)]['name']: message
                for index, message in (text[len('GATE '):].split(': ', 1) for text in messages)}

    def test_fapolicyd_enforcing_given_as_a_string_gates_like_the_boolean(self):
        """-e fapolicyd_enforcing=false arrives as a string; every gate must read it as the boolean it names."""
        def uses_fapolicyd(task):
            return 'fapolicyd_enforcing' in yaml.safe_dump(task)
        for exists_rc in [0, 1]:
            base = {'distrobox_tool': 'distrobox', 'distrobox_use_distrobox': True, 'distrobox_use_toolbox': True,
                    'distrobox_check': {'rc': 0}, 'distrobox_toolbox_check': {'rc': 1},
                    'distrobox_container_exists': {'rc': exists_rc}, 'distrobox_container_replace': True,
                    'distrobox_container_name': 'fixture', 'packages_install_binaries': True,
                    '_distrobox_ini': {'stat': {'exists': False}}, '_distrobox_ini_changed': {'changed': True}}
            for boolean, text in [(False, 'false'), (True, 'true')]:
                with self.subTest(exists_rc=exists_rc, enforcing=text):
                    expected = self.gates('roles/distrobox/tasks/main.yml', uses_fapolicyd,
                                          dict(base, fapolicyd_enforcing=boolean))
                    self.assertTrue(expected)
                    self.assertEqual(self.gates('roles/distrobox/tasks/main.yml', uses_fapolicyd,
                                                dict(base, fapolicyd_enforcing=text)), expected)

    def test_offline_skips_the_container_downloads(self):
        """make offline (-e packages_install_binaries=false) downloads no binaries in Play 3 either."""
        downloads = {'Download and install oc + kubectl', 'Install golangci-lint via go install',
                     'Build and install the subctl CLI with its pinned version'}
        missing = 'Record that oc is missing while binary installs are disabled'
        base = {'container_oc_check': {'rc': 1, 'stdout': ''}, 'container_golangci_lint_check': {'rc': 1, 'stdout': ''},
                'container_subctl_check': {'rc': 1, 'stdout': ''}, 'distrobox_oc_version': '4.22.8',
                'distrobox_golangci_lint_version': 'v2.12.2', 'distrobox_subctl_version': 'v0.24.0'}
        for setting, ran in [({}, downloads), ({'packages_install_binaries': True}, downloads),
                             ({'packages_install_binaries': 'true'}, downloads),
                             ({'packages_install_binaries': False}, {missing}),
                             ({'packages_install_binaries': 'false'}, {missing})]:
            with self.subTest(setting=setting):
                result = self.gates('roles/distrobox/tasks/container-provision.yml',
                                    lambda task: task.get('name') in downloads | {missing}, dict(base, **setting))
                self.assertEqual(set(result), ran)
        # oc already present: nothing to record, and the export of the existing oc still runs
        result = self.gates('roles/distrobox/tasks/container-provision.yml', lambda task: task.get('name') == missing,
                            dict(base, packages_install_binaries=False, container_oc_check={'rc': 0, 'stdout': ''}))
        self.assertEqual(result, {})


if __name__ == '__main__':
    unittest.main()
