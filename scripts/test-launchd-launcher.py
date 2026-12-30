#!/usr/bin/env python3
"""The one LaunchAgent that loads the others at login: its setup tasks, its script, and no other plist in ~/Library/LaunchAgents."""
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))
SETUP = ROOT / 'roles/common/tasks/launchd-setup.yml'
SCRIPT = ROOT / 'roles/common/files/laptop-launchd-load.sh'
JOBS = '.local/share/laptop-setup/launchd'
LAUNCHER = 'Library/LaunchAgents/com.laptop-setup.launcher.plist'


class Setup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / 'home'
        self.home.mkdir()

    def play(self, *args):
        play = self.home.parent / 'play.yml'
        play.write_text(json.dumps([{
            'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
            'vars': {'ansible_facts': {'user_dir': str(self.home)}, 'role_path': str(ROOT / 'roles/packages'),
                     '_launchd_setup_labels': ['com.x.old', 'com.x.new']},
            'tasks': yaml.safe_load(SETUP.read_text())}]))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', *args, str(play)], capture_output=True, text=True,
                                env={**os.environ, 'ANSIBLE_LOCALHOST_WARNING': 'false', 'ANSIBLE_NOCOLOR': '1',
                                     'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh'),
                                     'ANSIBLE_LOCAL_TEMP': str(self.home.parent / 'local'),
                                     'ANSIBLE_REMOTE_TEMP': str(self.home.parent / 'remote')}, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return int(re.search(r'changed=(\d+)', result.stdout).group(1))

    def test_moves_only_the_callers_jobs_and_is_idempotent(self):
        agents = self.home / 'Library/LaunchAgents'
        agents.mkdir(parents=True)
        for label in ('com.x.old', 'com.other.app'):
            (agents / f'{label}.plist').write_text(label)
        before = (agents / 'com.x.old.plist').stat()
        self.play('--check')
        self.assertFalse((self.home / JOBS).exists())
        self.play()
        moved = self.home / JOBS / 'com.x.old.plist'
        self.assertEqual((moved.read_text(), moved.stat().st_ino), ('com.x.old', before.st_ino))  # the same file: no reload
        self.assertEqual(sorted(p.name for p in agents.iterdir()), ['com.laptop-setup.launcher.plist', 'com.other.app.plist'])
        self.assertEqual((self.home / JOBS).stat().st_mode & 0o777, 0o700)
        launcher = plistlib.loads((self.home / LAUNCHER).read_bytes())
        self.assertEqual(launcher['ProgramArguments'], ['/bin/sh', str(self.home / '.local/bin/laptop-launchd-load')])
        self.assertTrue(launcher['RunAtLoad'])
        self.assertTrue(os.access(launcher['ProgramArguments'][1], os.X_OK))
        self.assertEqual(self.play(), 0)
        # an older checkout's apply writes it to the old place again: the newer file wins
        (agents / 'com.x.old.plist').write_text('again')
        self.assertEqual(self.play(), 1)
        self.assertEqual(moved.read_text(), 'again')
        self.assertFalse((agents / 'com.x.old.plist').exists())


class Load(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / JOBS).mkdir(parents=True)
        # a job is loaded while loaded-<label> exists; bad-<label> holds how many more bootstraps fail
        self.stub = self.home / 'launchctl'
        self.stub.write_text('''#!/bin/sh
cd "$HOME" || exit 1
echo "$*" >> calls
case $1 in
  print-disabled) cat disabled 2>/dev/null ;;
  print) [ -f "loaded-${2##*/}" ] || exit 113 ;;
  bootstrap)
    label=${3##*/}; label=${label%.plist}
    left=$(cat "bad-$label" 2>/dev/null || echo 0)
    if [ "$left" -gt 0 ]; then echo $((left - 1)) > "bad-$label"; echo "Bootstrap failed: 5"; exit 5; fi
    touch "loaded-$label" ;;
  *) exit 64 ;;
esac
''')
        self.stub.chmod(0o755)

    def job(self, label):
        (self.home / JOBS / f'{label}.plist').write_text('')

    def load(self):
        calls = self.home / 'calls'
        calls.unlink(missing_ok=True)
        result = subprocess.run(['/bin/sh', str(SCRIPT)], capture_output=True, text=True, timeout=60,
                                env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin', 'LAPTOP_LAUNCHCTL': str(self.stub)})
        booted = [line.split()[1:] for line in calls.read_text().splitlines() if line.startswith('bootstrap')]
        return result, booted

    def test_loads_what_is_neither_loaded_nor_disabled(self):
        for label in ('com.x.a', 'com.x.a.env', 'com.x.loaded', 'com.x.off', 'com.x.off-before'):
            self.job(label)
        (self.home / 'loaded-com.x.loaded').touch()
        (self.home / 'disabled').write_text('disabled services = {\n\t"com.x.off" => disabled\n\t"com.x.off-before" => true\n'
                                            '\t"com.x.a" => enabled\n\t"com.x.a.env" => false\n}\n')
        result, booted = self.load()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertCountEqual(booted, [[f'gui/{os.getuid()}', str(self.home / JOBS / f'{label}.plist')]
                                       for label in ('com.x.a', 'com.x.a.env')])
        self.assertEqual(self.load()[1], [])  # again: nothing left to load

    def test_ssh_agent_env_job_loads_first(self):
        for label in ('com.x.a', 'com.x.ssh-agent', 'com.x.ssh-agent.env'):
            self.job(label)
        self.assertEqual([Path(plist).stem for _, plist in self.load()[1]],
                         ['com.x.ssh-agent.env', 'com.x.a', 'com.x.ssh-agent'])

    def test_empty_directory(self):
        result, booted = self.load()
        self.assertEqual((result.returncode, result.stdout, result.stderr, booted), (0, '', '', []))

    def test_retries_and_a_failure_does_not_stop_the_rest(self):
        for label in ('com.x.a', 'com.x.b', 'com.x.c'):
            self.job(label)
        (self.home / 'bad-com.x.a').write_text('9')
        (self.home / 'bad-com.x.b').write_text('1')
        result, booted = self.load()
        self.assertEqual(result.returncode, 1)
        # every job once, then only the failures
        self.assertEqual([Path(plist).stem for _, plist in booted], [f'com.x.{n}' for n in 'abcaba'])
        self.assertIn('could not load com.x.a: Bootstrap failed: 5', result.stdout)
        self.assertEqual(sorted(p.name for p in self.home.glob('loaded-*')), ['loaded-com.x.b', 'loaded-com.x.c'])


class Roles(unittest.TestCase):
    def test_no_role_puts_another_job_in_library_launchagents(self):
        """macOS posts a notice for each one; agentd_migrate.yml only removes jobs of an old name from there."""
        found = {str(p.relative_to(ROOT)) for p in ROOT.glob('roles/*/tasks/*.yml')
                 if re.search(r'^[^#\n]*Library/LaunchAgents', p.read_text(), re.M)}
        self.assertEqual(found, {'roles/common/tasks/launchd-setup.yml', 'roles/claude/tasks/agentd_migrate.yml'})

    def test_every_file_that_loads_a_job_prepares_the_directory(self):
        helpers = ('launchd-agent.yml', 'launchd_load.yml', 'macos_agent.yml')  # their callers prepare it
        for path in ROOT.glob('roles/*/tasks/*.yml'):
            text = path.read_text()
            if path.name not in helpers and re.search(rf'include_tasks: .*({"|".join(helpers)})', text):
                with self.subTest(path=path.name):
                    self.assertIn('tasks/launchd-setup.yml', text)


if __name__ == '__main__':
    unittest.main()
