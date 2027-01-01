#!/usr/bin/env python3
"""Pre-trusting managed repos in the Claude Code, Codex and Antigravity state files (roles/common)."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / 'roles/common/files/agent-trust.py'
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists() and shutil.which('ansible-playbook'):
    ANSIBLE = Path(shutil.which('ansible-playbook'))
TIMEOUT = int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '120'))


def helper(*args):
    return subprocess.run([sys.executable, '-I', str(HELPER), *map(str, args)], capture_output=True, text=True)


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()  # macOS temp dirs sit under /var, a link to /private/var
        self.addCleanup(shutil.rmtree, self.dir)

    def test_claude_adds_trust_and_keeps_everything_else(self):
        state = self.dir / '.claude.json'
        original = {'projects': {'/a': {'hasTrustDialogAccepted': False, 'allowedTools': ['x']}}, 'other': 'é'}
        state.write_text(json.dumps(original))
        state.chmod(0o644)
        self.assertEqual(helper('claude', state, '--check', '/a', '/b').stdout.strip(), 'changed')
        self.assertEqual(json.loads(state.read_text()), original)
        self.assertEqual(helper('claude', state, '/a', '/b').stdout.strip(), 'changed')
        data = json.loads(state.read_text())
        self.assertEqual(data['other'], 'é')
        self.assertEqual(data['projects']['/a'], {'hasTrustDialogAccepted': True, 'allowedTools': ['x']})
        self.assertIs(data['projects']['/b']['hasTrustDialogAccepted'], True)
        self.assertEqual(data['projects']['/b']['mcpServers'], {})
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        before = state.read_text()
        self.assertEqual(helper('claude', state, '/a', '/b').stdout.strip(), 'unchanged')
        self.assertEqual(state.read_text(), before)

    def test_codex_appends_project_tables_and_respects_existing_ones(self):
        state = self.dir / 'config.toml'
        state.write_text('model = "m"\n[projects."/a"]\ntrust_level = "untrusted"\n')
        self.assertEqual(helper('codex', state, '/a', '/b c').stdout.strip(), 'changed')
        self.assertEqual(tomllib.loads(state.read_text()), {
            'model': 'm', 'projects': {'/a': {'trust_level': 'untrusted'}, '/b c': {'trust_level': 'trusted'}}})
        self.assertEqual(helper('codex', state, '/a', '/b c').stdout.strip(), 'unchanged')

    def test_codex_check_says_declined_for_a_folder_its_owner_listed_as_anything_but_trusted(self):
        # an explicit "untrusted" (or a table with no trust level) is the owner's choice: no trust, and never edited
        state = self.dir / 'config.toml'
        text = ('[projects."/u"]\ntrust_level = "untrusted"\n[projects."/n"]\nother = 1\n'
                '[projects."/t"]\ntrust_level = "trusted"\n')
        state.write_text(text)
        for args in (['/u'], ['/n'], ['/t', '/u']):
            self.assertEqual(helper('codex', state, '--check', *args).stdout.strip(), 'declined', args)
        self.assertEqual(helper('codex', state, '--check', '/t').stdout.strip(), 'unchanged')
        self.assertEqual(helper('codex', state, '--check', '/new').stdout.strip(), 'changed')
        # a list with a folder to add is a change, as the edit then is (provisioning counts only `changed`)
        self.assertEqual(helper('codex', state, '--check', '/u', '/new').stdout.strip(), 'changed')
        self.assertEqual(state.read_text(), text)
        # adding leaves the owner's tables alone and still adds the folders that have none (provisioning passes them together)
        self.assertEqual(helper('codex', state, '/u', '/n').stdout.strip(), 'unchanged')
        self.assertEqual(helper('codex', state, '/u', '/new').stdout.strip(), 'changed')
        self.assertEqual(tomllib.loads(state.read_text())['projects']['/u'], {'trust_level': 'untrusted'})
        self.assertEqual(tomllib.loads(state.read_text())['projects']['/new'], {'trust_level': 'trusted'})
        # a folder listed under one spelling of a link is declined under the other too, and the other is not added
        real = self.dir / 'real'
        real.mkdir()
        link = self.dir / 'link'
        link.symlink_to(real)
        alias = self.dir / 'alias.toml'
        alias.write_text(f'[projects."{real}"]\ntrust_level = "untrusted"\n')
        self.assertEqual(helper('codex', alias, '--check', str(link)).stdout.strip(), 'declined')
        self.assertEqual(helper('codex', alias, str(link)).stdout.strip(), 'unchanged')
        self.assertEqual(alias.read_text(), f'[projects."{real}"]\ntrust_level = "untrusted"\n')
        # and a table that names the link is declined for its target, which the tools key trust by
        linked = self.dir / 'linked.toml'
        linked.write_text(f'[projects."{link}"]\ntrust_level = "untrusted"\n')
        self.assertEqual(helper('codex', linked, '--check', str(real)).stdout.strip(), 'declined')
        self.assertEqual(helper('codex', linked, str(real)).stdout.strip(), 'unchanged')
        # a trusted target beside an untrusted link to it: the refusal stands, whichever table comes first
        for first, second in ((real, link), (link, real)):
            both = self.dir / 'both.toml'
            levels = {real: 'trusted', link: 'untrusted'}
            both.write_text(''.join(f'[projects."{p}"]\ntrust_level = "{levels[p]}"\n' for p in (first, second)))
            self.assertEqual(helper('codex', both, '--check', str(real)).stdout.strip(), 'declined')
        # taking trust back is not asked about the owner's tables
        self.assertEqual(helper('codex', state, '--remove', '/n').stdout.strip(), 'unchanged')

    def test_agy_appends_trusted_workspaces_once(self):
        state = self.dir / 'settings.json'
        state.write_text('{"model": "m", "trustedWorkspaces": ["/a"]}')
        self.assertEqual(helper('agy', state, '/a', '/b').stdout.strip(), 'changed')
        self.assertEqual(json.loads(state.read_text()), {'model': 'm', 'trustedWorkspaces': ['/a', '/b']})
        self.assertEqual(helper('agy', state, '/b').stdout.strip(), 'unchanged')

    def test_remove_takes_back_only_the_trust_it_added(self):
        claude = self.dir / '.claude.json'
        claude.write_text(json.dumps({'projects': {'/keep': {'hasTrustDialogAccepted': True}}, 'other': 1}))
        helper('claude', claude, '/wt')
        self.assertEqual(helper('claude', claude, '--remove', '/wt').stdout.strip(), 'changed')
        self.assertEqual(json.loads(claude.read_text()),
                         {'projects': {'/keep': {'hasTrustDialogAccepted': True}}, 'other': 1})
        self.assertEqual(helper('claude', claude, '--remove', '/wt').stdout.strip(), 'unchanged')
        agy = self.dir / 'settings.json'
        agy.write_text('{"trustedWorkspaces": ["/keep", "/wt"]}')
        self.assertEqual(helper('agy', agy, '--remove', '/wt').stdout.strip(), 'changed')
        self.assertEqual(json.loads(agy.read_text()), {'trustedWorkspaces': ['/keep']})
        codex = self.dir / 'config.toml'
        codex.write_text('model = "m"\n[projects."/keep"]\ntrust_level = "trusted"\n')
        before = codex.read_text()
        helper('codex', codex, '/wt')
        self.assertEqual(helper('codex', codex, '--remove', '/wt').stdout.strip(), 'changed')
        self.assertEqual(tomllib.loads(codex.read_text()), tomllib.loads(before))
        # a table Codex itself changed is not this helper's to remove
        codex.write_text(before + '[projects."/wt"]\ntrust_level = "untrusted"\n')
        self.assertEqual(helper('codex', codex, '--remove', '/wt').stdout.strip(), 'unchanged')

    def test_claude_and_agy_need_no_tomllib(self):
        # an older python3 (macOS's 3.9) has no tomllib: only the Codex path imports it
        state = self.dir / 'settings.json'
        state.write_text('{"trustedWorkspaces": []}')
        blocker = self.dir / 'block'
        blocker.mkdir()
        (blocker / 'tomllib.py').write_text('raise ImportError("no tomllib")\n')
        result = subprocess.run([sys.executable, '-c', 'import runpy, sys; sys.path.insert(0, sys.argv[1]); '
                                 'sys.argv = sys.argv[2:]; runpy.run_path(sys.argv[0], run_name="__main__")',
                                 str(blocker), str(HELPER), 'agy', str(state), '/a'], capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), 'changed', result.stderr)

    def test_missing_files_bad_files_and_bad_paths_are_left_alone(self):
        self.assertEqual(helper('agy', self.dir / 'none.json', '/a').stdout.strip(), 'missing')
        self.assertFalse((self.dir / 'none.json').exists())
        broken = self.dir / 'broken.json'
        broken.write_text('{not json')
        self.assertNotEqual(helper('claude', broken, '/a').returncode, 0)
        self.assertEqual(broken.read_text(), '{not json')
        for bad in ['relative', '/a\nb']:
            self.assertNotEqual(helper('agy', broken, bad).returncode, 0, bad)

    def test_paths_are_normalized_and_symlinks_trusted_under_both_spellings(self):
        real = self.dir / 'real'
        (real / 'repo').mkdir(parents=True)
        (self.dir / 'link').symlink_to(real)
        state = self.dir / 'settings.json'
        state.write_text('{"trustedWorkspaces": []}')
        self.assertEqual(helper('agy', state, f'{self.dir}/link//repo/', '/x/./y').stdout.strip(), 'changed')
        self.assertEqual(json.loads(state.read_text())['trustedWorkspaces'],
                         [f'{self.dir}/link/repo', '/x/y', f'{real}/repo'])


@unittest.skipUnless(ANSIBLE.exists(), 'needs ansible-playbook')
class RoleTaskTests(unittest.TestCase):
    def run_play(self, home, variables, check=False):
        play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': variables,
                 'tasks': [{'ansible.builtin.include_tasks': str(ROOT / 'roles/common/tasks/agent_trust.yml')}]}]
        playbook = home / 'play.yml'
        playbook.write_text(yaml.safe_dump(play))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)]
                                + (['--check'] if check else []),
                                capture_output=True, text=True, timeout=TIMEOUT, cwd=home,
                                env={**os.environ, 'HOME': str(home), 'ANSIBLE_LOCAL_TEMP': str(home / 'tmp'),
                                     'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_own_repos_are_trusted_and_upstream_ones_only_with_all(self):
        shared = yaml.safe_load((ROOT / 'group_vars/all/vars.yml').read_text())
        with tempfile.TemporaryDirectory() as name:
            name = str(Path(name).resolve())  # macOS: /var is a link to /private/var, which trust adds as a second spelling
            home = Path(name)
            state = home / 'settings.json'
            state.write_text('{"trustedWorkspaces": []}')
            busy = home / 'broken.json'
            busy.write_text('{not json')
            variables = {key: shared[key] for key in ['agents_trust_repos', 'agents_trusted_dirs_extra', 'agent_monitor_dir',
                                                     'agents_trusted_dirs']}
            variables.update({
                'ansible_facts': {'user_dir': name}, 'role_path': str(ROOT / 'roles/antigravity'),
                'dotfiles_github_user': 'me', 'agents_trusted_dirs_extra': [name + '/checkout'],
                'git_repos_list': [{'url': 'https://github.com/me/mine', 'dest': 'me/mine'},
                                   {'url': 'git@github.com:me/other.git', 'dest': 'me/other'},
                                   {'url': 'https://github.com/upstream/thing', 'dest': 'upstream/thing'},
                                   {'url': 'https://github.com/meme/x', 'dest': 'meme/x'}],
                '_agent_trust_kind': 'agy', '_agent_trust_files': [str(state), str(busy), name + '/none.json']})
            output = self.run_play(home, variables, check=True)
            self.assertEqual(json.loads(state.read_text()), {'trustedWorkspaces': []})
            self.assertIn('WARNING', output)
            self.run_play(home, variables)
            self.assertEqual(json.loads(state.read_text())['trustedWorkspaces'],
                             [name + '/src/me/mine', name + '/src/me/other', name + '/src/agent-monitor', name + '/checkout'])
            self.assertIn('changed=0', self.run_play(home, variables))
            self.run_play(home, dict(variables, agents_trust_repos='all'))
            self.assertIn(name + '/src/upstream/thing', json.loads(state.read_text())['trustedWorkspaces'])


if __name__ == '__main__':
    unittest.main()
