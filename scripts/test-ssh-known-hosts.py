#!/usr/bin/env python3
"""Exercise real SSH host-key tasks against an isolated home directory."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
SOURCE = yaml.safe_load((ROOT / 'roles/ssh/tasks/main.yml').read_text())
NAMES = [
    'Ensure SSH directory exists',
    'Ensure known_hosts has private permissions before seeding',
    'Check known_hosts exists before the read-only probe (including check mode)',
    'Terminate the last known_hosts entry before seeding',
    'Read current GitHub known_hosts entries',
    'Remove stale github.com known_hosts entries before re-seeding',
    'Pre-seed GitHub known_hosts',
]
TASKS = [next(task for task in SOURCE if task.get('name') == name) for name in NAMES]
KEY = yaml.safe_load((ROOT / 'roles/ssh/defaults/main.yml').read_text())['ssh_github_known_hosts_fallback'][0]
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = shutil.which('ansible-playbook')
STALE_KEY = yaml.safe_load((ROOT / 'molecule/shared/ci-default-vars.yml').read_text())['_secrets']['vault_ssh_signing_key_pub']


class KnownHostsTests(unittest.TestCase):
    def converge(self, home, tasks=TASKS):
        playbook = home / 'test.yml'
        playbook.write_text(yaml.safe_dump([{
            'name': 'Isolated production known_hosts tasks', 'hosts': 'localhost',
            'gather_facts': False,
            'vars': {'ansible_facts': {'user_dir': str(home)}, 'ssh_github_known_hosts_fallback': [KEY]},
            'tasks': tasks,
        }]))
        result = subprocess.run(
            [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
            cwd=ROOT, capture_output=True, text=True, timeout=max(60, int(os.environ.get("LAPTOP_SETUP_TEST_TIMEOUT", 0))),
            env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return int(re.findall(r'changed=([0-9]+)', result.stdout)[-1])

    def test_pin_removes_tofu_keys_but_preserves_markers_and_aliases(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / '.ssh').mkdir()
            hosts = home / '.ssh/known_hosts'
            host = 'git.example.com'
            key = home / 'stale'
            subprocess.run(['ssh-keygen', '-q', '-t', 'ecdsa', '-C', 'fixture', '-N', '', '-f', str(key)], check=True)
            stale = key.with_suffix('.pub').read_text().strip()
            hosts.write_text(f'{host} {stale}\n')
            subprocess.run(['ssh-keygen', '-q', '-H', '-f', str(hosts)], check=True, capture_output=True)
            markers = f'@revoked {host} {STALE_KEY}\n@cert-authority {host} {STALE_KEY}\n'
            with hosts.open('a') as out:
                out.write(f'{host},alias.example.com {stale}\n{host},shared.example.com {KEY}\n' + markers)
            pin = subprocess.check_output(['ssh-keygen', '-lf', '-'], input=KEY, text=True).split()[1]
            block = yaml.safe_load((ROOT / 'roles/ssh/tasks/keyscan_host.yml').read_text())[1]
            block['vars']['_keyscan_host'] = {'host': host, 'fingerprint': pin}
            for task in block['block']:
                if task.get('register') == '_ssh_keyscan_result':
                    task['ansible.builtin.command'] = {'argv': ['echo', f'{host} {KEY}']}
            self.converge(home, [block])
            matched = subprocess.check_output(['ssh-keygen', '-F', host, '-f', str(hosts)], text=True)
            self.assertIn(KEY, matched)
            self.assertNotIn(stale, matched)
            self.assertIn(markers, hosts.read_text())
            self.assertIn(stale, subprocess.check_output(['ssh-keygen', '-F', 'alias.example.com', '-f', str(hosts)], text=True))
            self.assertIn(KEY, subprocess.check_output(['ssh-keygen', '-F', 'shared.example.com', '-f', str(hosts)], text=True))
            self.assertEqual(self.converge(home, [block]), 0)

    def test_seed_preserves_unterminated_last_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = Path(directory) / 'known_hosts'
            hosts.write_text(f'other.example.com {STALE_KEY}')
            for repeat in (False, True):
                for task in TASKS:
                    if 'ansible.builtin.replace' in task and 'loop' not in task:
                        module = 'replace'
                        args = task['ansible.builtin.replace']
                    elif 'ansible.builtin.known_hosts' in task:
                        module = 'known_hosts'
                        args = dict(task['ansible.builtin.known_hosts'], key=f'github.com {KEY}')
                    else:
                        continue
                    result = subprocess.run([sys.executable, '-m', f'ansible.modules.{module}'],
                                            input=json.dumps({'ANSIBLE_MODULE_ARGS': dict(args, path=str(hosts))}),
                                            capture_output=True, text=True, check=True)
                    if repeat:
                        self.assertFalse(json.loads(result.stdout)['changed'])
                for host in ('other.example.com', 'github.com'):
                    result = subprocess.run(['ssh-keygen', '-F', host, '-l', '-f', str(hosts)], capture_output=True)
                    self.assertEqual(result.returncode, 0, host)

    def test_pinned_host_exclusion_preserves_indented_aliases(self):
        from ansible.template import Templar, trust_as_template

        block = yaml.safe_load((ROOT / 'roles/ssh/tasks/keyscan_host.yml').read_text())[1]
        task = next(t['ansible.builtin.replace'] for t in block['block'] if 'ansible.builtin.replace' in t)
        with tempfile.TemporaryDirectory() as directory:
            hosts = Path(directory) / 'known_hosts'
            for indent in ('  ', '\t'):
                with self.subTest(indent=indent):
                    line = f'{indent}git.example.com,alias.example.com {STALE_KEY} DOMAIN\\user'
                    renderer = Templar(variables={'item': line, '_ks_host': 'git.example.com', '_ks_shared': True})
                    pattern, replacement = [renderer.template(trust_as_template(task[k])) for k in ('regexp', 'replace')]
                    hosts.write_text(re.sub(pattern, replacement, line) + '\n')
                    for host, expected in [('alias.example.com', 0), ('git.example.com', 1)]:
                        result = subprocess.run(['ssh-keygen', '-F', host, '-f', str(hosts)], capture_output=True)
                        self.assertEqual(result.returncode, expected, hosts.read_text())

    def test_fresh_seed_is_private_and_repeat_is_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertGreater(self.converge(home), 0)
            hosts = home / '.ssh/known_hosts'
            self.assertEqual(hosts.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.converge(home), 0)

    def test_stale_keys_are_replaced_and_other_hosts_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / '.ssh').mkdir()
            hosts = home / '.ssh/known_hosts'
            hosts.write_text(f'github.com {STALE_KEY}\n  github.com,mirror.example.com {STALE_KEY} DOMAIN\\user \t\n'
                             f'other.example.com {STALE_KEY}\n')
            hosts.chmod(0o644)
            self.assertGreater(self.converge(home), 0)
            self.assertEqual(hosts.stat().st_mode & 0o777, 0o600)
            github = subprocess.check_output(['ssh-keygen', '-F', 'github.com', '-f', str(hosts)], text=True)
            self.assertIn(KEY, github)
            self.assertNotIn(STALE_KEY, github)
            mirror = subprocess.check_output(['ssh-keygen', '-F', 'mirror.example.com', '-f', str(hosts)], text=True)
            self.assertIn(STALE_KEY, mirror)
            self.assertIn('DOMAIN\\user', mirror)
            self.assertIn('other.example.com', hosts.read_text())
            self.assertEqual(self.converge(home), 0)


if __name__ == '__main__':
    unittest.main()
