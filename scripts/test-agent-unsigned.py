#!/usr/bin/env python3
"""Agents commit and tag unsigned (signing needs the YubiKey's PIN or touch); the owner's own git keeps signing."""
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UNSIGNED = "'commit.gpgsign=false' 'tag.gpgsign=false'"

spec = importlib.util.spec_from_file_location('agent_tmp_tests', ROOT / 'scripts/test-agent-tmp.py')
agent_tmp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_tmp)


def read(path):
    return (ROOT / path).read_text()


class GitTests(unittest.TestCase):
    def test_agent_commits_and_tags_where_the_signer_fails_and_the_owner_still_signs(self):
        with tempfile.TemporaryDirectory() as home:
            Path(home, '.gitconfig').write_text(
                '[user]\n\tname = t\n\temail = t@example.invalid\n\tsigningkey = /nonexistent\n'
                '[gpg]\n\tformat = ssh\n[gpg "ssh"]\n\tprogram = false\n'
                '[commit]\n\tgpgsign = true\n[tag]\n\tgpgsign = true\n')
            owner = {'HOME': home, 'PATH': os.environ['PATH'], 'GIT_CONFIG_NOSYSTEM': '1'}
            agent = dict(owner, GIT_CONFIG_PARAMETERS=UNSIGNED)
            repo = home + '/r'

            def git(env, *args):
                return subprocess.run(['git', '-C', repo, *args], env=env, capture_output=True, text=True).returncode

            subprocess.run(['git', 'init', '-q', repo], env=owner, check=True)
            self.assertEqual(git(owner, 'config', 'commit.gpgsign', 'true'), 0)  # a repository's own setting too
            self.assertNotEqual(git(owner, 'commit', '--allow-empty', '-qm', 'owner'), 0)
            self.assertEqual(git(agent, 'commit', '--allow-empty', '-qm', 'agent'), 0)
            self.assertEqual(git(agent, '-c', 'core.abbrev=9', 'commit', '--allow-empty', '-qm', 'with -c'), 0)
            self.assertEqual(git(agent, 'tag', '-a', '-m', 'x', 'v1'), 0)
            # a repository that requires signatures is still served by an explicit -S
            self.assertNotEqual(git(agent, 'commit', '-S', '--allow-empty', '-qm', 'signed'), 0)


class ClaudeTests(unittest.TestCase):
    def test_every_instance_gets_the_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = tmp + '/home'
            instances = [home + '/.claude', home + '/.claude-work']
            for system in ['Linux', 'Darwin']:
                for item in instances:
                    with self.subTest(system=system, item=item):
                        data = json.loads(agent_tmp.render(
                            'settings-policy.json.j2', tmp, item=item, _claude_instances=instances,
                            claude_default_mode='bypassPermissions', is_linux=system == 'Linux',
                            is_macos=system == 'Darwin',
                            ansible_facts={'user_dir': home, 'user_uid': 1000, 'system': system}))
                        self.assertEqual(data['env']['GIT_CONFIG_PARAMETERS'], UNSIGNED)


class ShellTests(unittest.TestCase):
    def setUp(self):
        self.zshrc = read('roles/dotfiles/templates/zshrc.j2')

    def test_every_codex_and_agy_launch_sets_the_override_first(self):
        launches = [m.start() for m in re.finditer(r'command (?:codex|agy)\b', self.zshrc)]
        self.assertGreaterEqual(len(launches), 5)
        for at in launches:
            # from the start of the enclosing function to the launch
            start = list(re.finditer(r'(?m)^\w+\(\) \(', self.zshrc[:at]))[-1].start()
            self.assertIn('agent_unsigned', self.zshrc[start:at], self.zshrc[start:at + 40])
        for name in ['codex', 'agy']:  # typed by hand
            self.assertIn(f'\n{name}() ( agent_unsigned; command {name} "$@" )\n', self.zshrc)

    def test_launcher_function_exports_it_and_the_owner_shell_does_not(self):
        line = re.search(r'(?m)^agent_unsigned\(\) .*$', self.zshrc).group(0)
        out = subprocess.run(['bash', '-c', f'{line}\nagent_unsigned; printf %s "$GIT_CONFIG_PARAMETERS"'],
                             env={'PATH': os.environ['PATH']}, capture_output=True, text=True, check=True).stdout
        self.assertEqual(out, UNSIGNED)
        # an inherited value (git -c entries) is kept, and a second call adds nothing
        inherited = "'core.pager=cat'"
        out = subprocess.run(['bash', '-c', f'{line}\nagent_unsigned; agent_unsigned; printf %s "$GIT_CONFIG_PARAMETERS"'],
                             env={'PATH': os.environ['PATH'], 'GIT_CONFIG_PARAMETERS': inherited},
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out, f'{inherited} {UNSIGNED}')
        # the pair inherited but followed by a signing entry: the pair is added again, last, so it wins
        later = f"{UNSIGNED} 'commit.gpgsign=true'"
        out = subprocess.run(['bash', '-c', f'{line}\nagent_unsigned; printf %s "$GIT_CONFIG_PARAMETERS"'],
                             env={'PATH': os.environ['PATH'], 'GIT_CONFIG_PARAMETERS': later},
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out, f'{later} {UNSIGNED}')
        for rc in ['zshrc.j2', 'zshenv.j2', 'bashrc.j2']:
            path = ROOT / 'roles/dotfiles/templates' / rc
            if path.exists():
                self.assertNotRegex(path.read_text(), r'(?m)^\s*export GIT_CONFIG', rc)


if __name__ == '__main__':
    unittest.main()
