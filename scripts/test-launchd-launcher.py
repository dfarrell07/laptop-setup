#!/usr/bin/env python3
"""The one LaunchAgent that loads the others at login: its setup tasks, its script, and no other plist in ~/Library/LaunchAgents."""
import json
import os
from pathlib import Path
import plistlib
import re
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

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
        # an older checkout's apply writes it to the old place again: the file in the new place stays
        (agents / 'com.x.old.plist').write_text('again')
        self.assertEqual(self.play(), 1)
        self.assertEqual(moved.read_text(), 'com.x.old')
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
  print-disabled) cat "disabled-$2" 2>/dev/null || cat disabled 2>/dev/null ;;
  print) [ -f "loaded-${2##*/}" ] || exit 113 ;;
  bootout) rm -f "user-${2##*/}" ;;
  getenv)
    left=$(cat sock-after 2>/dev/null || echo 0)
    if [ "$left" -gt 0 ]; then echo $((left - 1)) > sock-after; else echo "$HOME/.ssh/ssh-agent.socket"; fi ;;
  bootstrap)
    label=${3##*/}; label=${label%.plist}
    # an apply that loads the job first
    if [ -f "race-$label" ]; then touch "loaded-$label"; echo "Bootstrap failed: 37"; exit 37; fi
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

    def test_a_user_domain_disabled_job_is_not_loaded(self):
        self.job('com.x.user-off')
        disabled = self.home / f'disabled-user/{os.getuid()}'
        disabled.parent.mkdir(parents=True, exist_ok=True)
        disabled.write_text('"com.x.user-off" => disabled\n')
        result, booted = self.load()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(booted, [])

    def test_ssh_agent_env_job_loads_first(self):
        for label in ('com.x.a', 'com.x.ssh-agent', 'com.x.ssh-agent.env'):
            self.job(label)
        self.assertEqual([Path(plist).stem for _, plist in self.load()[1]],
                         ['com.x.ssh-agent.env', 'com.x.a', 'com.x.ssh-agent'])

    def test_waits_for_the_agent_socket_before_the_next_job(self):
        for label in ('com.x.a', 'com.x.ssh-agent.env'):
            self.job(label)
        (self.home / 'sock-after').write_text('2')
        result, _ = self.load()
        calls = [line.split()[0] for line in (self.home / 'calls').read_text().splitlines()]
        first, second = [i for i, call in enumerate(calls) if call == 'bootstrap']
        self.assertEqual(calls[first:second].count('getenv'), 3)
        self.assertNotIn('SSH_AUTH_SOCK', result.stdout)

    def test_a_job_loaded_meanwhile_is_no_failure(self):
        self.job('com.x.a')
        (self.home / 'race-com.x.a').touch()
        result, booted = self.load()
        self.assertEqual((result.returncode, result.stdout, len(booted)), (0, '', 1))

    def test_the_user_domain_copy_goes_before_the_bootstrap(self):
        self.job('com.laptop-setup.user-update')
        self.load()
        calls = (self.home / 'calls').read_text().splitlines()
        out = calls.index(f'bootout user/{os.getuid()}/com.laptop-setup.user-update')
        self.assertLess(out, next(i for i, call in enumerate(calls) if call.startswith('bootstrap')))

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
    def test_a_job_turned_off_loses_its_plist_before_the_bootout(self):
        """The launcher can run between the two: a plist still there would load the job again."""
        cases = {  # file: (the task that takes the plist away, the bootout)
            'roles/containers/tasks/macos-cleanup.yml': ('Remove disabled Podman machine LaunchAgent plist', 'Unload disabled'),
            'roles/drive_sync/tasks/macos_off.yml': ('Remove the push agent plist', 'Unload the push agent'),
            'roles/desktop/tasks/macos_agent.yml': ('Remove the LaunchAgent plist', 'Unload the job'),
            'roles/dotfiles/tasks/auto_apply.yml': ('Remove the unattended apply files', 'Unload the unattended apply'),
            'roles/dotfiles/tasks/logins_scheduler.yml': ('Remove the owner count files', 'Unload the owner count'),
            'roles/packages/tasks/install_brew.yml': ('Remove the disabled update agent', 'Unload the disabled update job'),
            'roles/packages/tasks/main.yml': ('Remove the user updater script', 'Unload the user update job'),
            'roles/common/tasks/agent_config_sync.yml': ('Remove the agent instruction sync files',
                                                         'Unload the agent instruction sync launchd'),
            'roles/claude/tasks/launchd_cleanup.yml': ('Move the disabled launchd plist aside', 'Unload disabled'),
        }
        for path, (remove, unload) in cases.items():
            with self.subTest(path=path):
                text = (ROOT / path).read_text()
                self.assertLess(text.index(f'- name: {remove}'), text.index(f'- name: {unload}'))

    def test_fleet_ensure_off_removes_the_plist_before_the_bootout(self):
        fleet = runpy.run_path(str(ROOT / 'scripts/fleet-agents.py'))
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            plist = home / JOBS / 'com.x.claude-agent-swarm-ensure.plist'
            plist.parent.mkdir(parents=True)
            plist.write_text('')
            seen = []
            stop = fleet['stop_timer']
            with mock.patch.dict(stop.__globals__, {'mac_jobs': lambda _: [plist.stem],
                                                    'call': lambda *argv: seen.append((argv[1], plist.exists())) or 0}), \
                    mock.patch.object(stop.__globals__['sys'], 'platform', 'darwin'):
                self.assertTrue(stop(home))
        self.assertEqual(seen, [('bootout', False)])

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

    def test_included_launchd_loops_leave_the_callers_item_alone(self):
        # a caller loops over item and passes vars such as item.enabled, which are read lazily inside the include
        for path in (SETUP, SETUP.with_name('launchd-agent.yml'), ROOT / 'roles/claude/tasks/launchd_cleanup.yml'):
            tasks = yaml.safe_load(path.read_text())
            while tasks:
                task = tasks.pop()
                tasks += task.get('block', []) + task.get('rescue', []) + task.get('always', [])
                if 'loop' in task:
                    with self.subTest(path=path.name, task=task['name']):
                        self.assertNotEqual(task.get('loop_control', {}).get('loop_var', 'item'), 'item')


if __name__ == '__main__':
    unittest.main()
