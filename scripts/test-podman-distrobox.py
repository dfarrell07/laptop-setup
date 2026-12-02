#!/usr/bin/env python3
"""Check runtime option compatibility against real Podman without creating containers."""
from pathlib import Path
import configparser
import os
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
        for host_network in [True, False]:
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
                self.assertEqual(networks, ['host' if host_network else 'pasta'])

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
class SubordinateIdTests(unittest.TestCase):
    """roles/common/tasks/rootless_podman.yml keeps an existing range and gives a new user one that overlaps none."""

    def run_play(self, directory, user, files):
        play = [{'hosts': 'localhost', 'gather_facts': False,
                 'vars': {'is_linux': True, 'csb_rhel': False, 'system_is_container': False, 'real_user_id': user,
                          '_rootless_podman_files': [str(f) for f in files], '_rootless_podman_linger': False},
                 'tasks': [{'ansible.builtin.import_tasks': str(ROOT / 'roles/common/tasks/rootless_podman.yml')}]}]
        playbook = directory / 'play.yml'
        playbook.write_text(yaml.safe_dump(play))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
                                capture_output=True, text=True, cwd=directory,
                                timeout=int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '300')),
                                env={**os.environ, 'ANSIBLE_LOCAL_TEMP': str(directory / 'tmp'),
                                     'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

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


if __name__ == '__main__':
    unittest.main()
