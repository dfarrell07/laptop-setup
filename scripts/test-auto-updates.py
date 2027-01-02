#!/usr/bin/env python3
"""Automatic updates: dnf-automatic config and CSB guard, Flatpak timer, the user updater and the bar's "Update failed" field."""
import atexit
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

# macOS has no timeout in /usr/bin or /bin: the step under test calls GNU's by that name (coreutils gnubin, which the Makefile
# puts on PATH), so its directory is added
_timeout = shutil.which('timeout', path='/usr/bin:/bin') or shutil.which('timeout')
TIMEOUT_DIR = '' if not _timeout or os.path.dirname(_timeout) in ('/usr/bin', '/bin') else ':' + os.path.dirname(_timeout)

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))

VPN_CLIENTS = ('tailscale', 'tailscaled', 'netbird', 'mullvad', 'mullvad-daemon', 'wg', 'wg-quick', 'nmcli', 'openvpn',
               'expressvpn')
_CLEAN_BIN = []


def clean_system_path():
    """Symlinks to /usr/bin and /bin without the VPN clients: after a test's stubs on PATH, so a client installed on the
    host never answers for a command the test left out (a "missing" VPN) and the result does not depend on the host."""
    if not _CLEAN_BIN:
        directory = Path(tempfile.mkdtemp(prefix='clean-bin-'))
        atexit.register(shutil.rmtree, directory, True)
        for source in ('/usr/bin', '/bin'):
            for entry in sorted(Path(source).iterdir()):
                if entry.name not in VPN_CLIENTS and not (directory / entry.name).exists():
                    (directory / entry.name).symlink_to(entry)
        _CLEAN_BIN.append(directory)
    return str(_CLEAN_BIN[0])


def run_play(directory, tasks, variables, *args):
    play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': variables, 'tasks': tasks}]
    (directory / 'play.yml').write_text(yaml.safe_dump(play))
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', *args, str(directory / 'play.yml')], cwd=ROOT,
                            env=dict(os.environ, ANSIBLE_ROLES_PATH=str(ROOT / 'roles'), ANSIBLE_NOCOLOR='1',
                                     ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                            capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


def render(directory, src, variables, name):
    run_play(directory, [{'name': 'render', 'ansible.builtin.template': {
        'src': str(ROOT / src), 'dest': str(directory / name)}}], variables)
    return (directory / name).read_text()


def stub(directory, command, body):
    path = directory / command
    path.write_text('#!/bin/sh\n' + body + '\n')
    path.chmod(0o755)


class AutoUpdateTests(unittest.TestCase):
    def test_launchd_cleanup_always_boots_out_by_argv_and_only_removes_existing_plists(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/launchd_cleanup.yml').read_text())
        unload = next(task for task in tasks if task.get('name', '').startswith('Unload disabled'))
        self.assertEqual(unload['ansible.builtin.command']['argv'],
                         ['launchctl', 'bootout', "gui/{{ ansible_facts['user_uid'] }}/{{ _launchd_service }}"])
        self.assertNotIn('_launchd_plist_stat.stat.exists', unload.get('when', []))
        remove = next(task for task in tasks if task.get('name', '').startswith('Remove disabled'))
        self.assertTrue(any(condition.startswith('_launchd_plist_stat.stat.exists') for condition in remove['when']))

    def test_launchd_cleanup_removes_the_plist_only_when_the_job_or_its_domain_is_gone(self):
        for print_rc, removed in [(113, True), (112, True), (0, False), (5, False)]:
            with self.subTest(print_rc=print_rc), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                stub(directory, 'launchctl', f'[ "$1" = print ] && exit {print_rc}; exit 5')
                plist = directory / 'com.example.job.plist'
                plist.touch()
                (directory / 'play.yml').write_text(yaml.safe_dump([{
                    'hosts': 'localhost', 'gather_facts': False,
                    'vars': {'ansible_facts': {'user_uid': '501'}, '_launchd_label': 'job',
                             '_launchd_plist_path': str(plist), '_launchd_enabled': False},
                    'tasks': yaml.safe_load((ROOT / 'roles/claude/tasks/launchd_cleanup.yml').read_text())}]))
                result = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local',
                                         str(directory / 'play.yml')], cwd=ROOT, capture_output=True, text=True,
                                        timeout=120, env=dict(os.environ, PATH=f"{directory}:{os.environ['PATH']}"))
                self.assertEqual(result.returncode == 0, removed, result.stdout + result.stderr)
                self.assertEqual(plist.exists(), not removed)

    def test_launchd_cleanup_waits_for_a_job_launchd_is_still_ending(self):
        for has_plist in (True, False):
            with tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                count = directory / 'prints'
                stub(directory, 'launchctl', f'[ "$1" = print ] || exit 36; echo x >>"{count}"; '
                     f'[ "$(wc -l <"{count}")" -lt 3 ] && exit 0; exit 113')
                plist = directory / 'com.example.job.plist'
                if has_plist:
                    plist.touch()
                (directory / 'play.yml').write_text(yaml.safe_dump([{
                    'hosts': 'localhost', 'gather_facts': False,
                    'vars': {'ansible_facts': {'user_uid': '501'}, '_launchd_label': 'job',
                             '_launchd_plist_path': str(plist), '_launchd_enabled': False},
                    'tasks': yaml.safe_load((ROOT / 'roles/claude/tasks/launchd_cleanup.yml').read_text())}]))
                result = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), '-i', 'localhost,', '-c', 'local',
                                         str(directory / 'play.yml')], cwd=ROOT, capture_output=True, text=True,
                                        timeout=120, env=dict(os.environ, PATH=f"{directory}:{os.environ['PATH']}"))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(plist.exists())
                self.assertEqual(len(count.read_text().split()), 3)

    def test_disabled_podman_machine_has_launchd_cleanup(self):
        tasks = yaml.safe_load((ROOT / 'roles/containers/tasks/main.yml').read_text())
        task = next(task for task in tasks if task.get('name') == 'Remove disabled Podman machine LaunchAgent (macOS)')
        self.assertEqual(task['ansible.builtin.include_tasks'], 'macos-cleanup.yml')
        self.assertIn('not (containers_macos_machine_enabled | bool)', task['when'])
        cleanup = yaml.safe_load((ROOT / 'roles/containers/tasks/macos-cleanup.yml').read_text())
        unload = next(task for task in cleanup if task.get('name', '').startswith('Unload'))
        self.assertEqual(unload['ansible.builtin.command']['argv'],
                         ['/bin/launchctl', 'bootout',
                          "gui/{{ ansible_facts['user_uid'] }}/{{ containers_macos_machine_label }}"])

    def test_dnf_automatic_applies_all_updates_and_runs_on_csb_fedora_only_not_rhel_csb(self):
        defaults = yaml.safe_load((ROOT / 'roles/system/defaults/main.yml').read_text())
        self.assertEqual(defaults['system_dnf_automatic_upgrade_type'], 'default')
        with tempfile.TemporaryDirectory() as name:
            conf = render(Path(name), 'roles/system/templates/dnf-automatic.conf.j2',
                          {**defaults, 'proxy_url': '', 'ansible_managed': 'test'}, 'automatic.conf')
        self.assertIn('upgrade_type = default', conf)
        self.assertIn('apply_updates = yes', conf)
        self.assertIn('reboot = never', conf)
        main = yaml.safe_load((ROOT / 'roles/system/tasks/main.yml').read_text())
        task = next(t for t in main if t.get('name') == 'Dnf-automatic')
        self.assertEqual(task['when'], 'not csb_rhel')

    def test_flatpak_update_timer_is_daily_and_noninteractive(self):
        service = (ROOT / 'roles/system/files/flatpak-update.service').read_text()
        timer = (ROOT / 'roles/system/files/flatpak-update.timer').read_text()
        self.assertIn('ExecStart=/usr/bin/flatpak update --system --noninteractive --assumeyes', service)
        self.assertIn('OnCalendar=daily', timer)
        self.assertIn('Persistent=true', timer)
        self.assertIn('ExecStartPre=-/usr/bin/nm-online -q -t 120', service)

    def test_user_update_units_deploy_and_validate(self):
        tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/user_updates.yml').read_text())
        for task in tasks:
            module = task.get('ansible.builtin.copy') or task.get('ansible.builtin.template')
            if module:
                module['src'] = str(ROOT / 'roles/packages' / ('files' if 'ansible.builtin.copy' in task else 'templates')
                                    / module['src'])
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            variables = {'ansible_facts': {'user_dir': name, 'user_uid': '4294967294'}, 'ansible_managed': 'test',
                         'is_linux': True, 'is_macos': False,
                         'packages_user_updates_calendar': 'daily', 'packages_user_updates_container': 'fedora-dev',
                         'packages_user_updates_pipx_skip': ['yamllint', 'ansible-lint'],
                         'packages_user_updates_npm': ['@openai/codex']}
            run_play(home, tasks, variables)
            script = home / '.local/bin/laptop-user-update'
            self.assertEqual(script.stat().st_mode & 0o777, 0o755)
            service = (home / '.config/systemd/user/laptop-user-update.service').read_text()
            self.assertIn('ExecStart=%h/.local/bin/laptop-user-update fedora-dev', service)
            self.assertIn('Environment="LAPTOP_UPDATE_PIPX_SKIP=yamllint ansible-lint"', service)
            self.assertIn('Environment="LAPTOP_UPDATE_NPM=@openai/codex"', service)
            self.assertIn('ExecStartPre=-/usr/bin/nm-online -q -t 120', service)
            self.assertIn('OnCalendar=daily', (home / '.config/systemd/user/laptop-user-update.timer').read_text())
            with self.assertRaisesRegex(AssertionError, 'container name'):
                run_play(home, tasks, {**variables, 'packages_user_updates_container': 'x;rm'})
            self.assertFalse((home / 'Library').exists())  # no launchd agent on Linux

    def test_user_update_launchd_agent_on_macos(self):
        import plistlib
        tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/user_updates.yml').read_text())

        def fix_src(task):
            module = task.get('ansible.builtin.copy') or task.get('ansible.builtin.template')
            if module:
                module['src'] = str(ROOT / 'roles/packages' / ('files' if 'ansible.builtin.copy' in task else 'templates')
                                    / module['src'])
            for inner in task.get('block', []):
                fix_src(inner)
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            stubs = home / 'stubs'
            stubs.mkdir()

            def stub_launchctl(task):  # Apple's launchctl by full path; run the stub instead
                argv = task.get('ansible.builtin.command', {}).get('argv')
                if argv:
                    self.assertEqual(argv[0], '/bin/launchctl')
                    argv[0] = str(stubs / 'launchctl')
                for inner in task.get('block', []):
                    stub_launchctl(inner)
            for task in tasks:
                fix_src(task)
                stub_launchctl(task)
            log = home / 'launchctl.log'
            # gui domain present; a job is loaded once bootstrapped; the first two bootstraps fail as launchd's
            # teardown race does ("Bootstrap failed: 5")
            stub(stubs, 'launchctl', f'echo "$*" >> {log}\ncase "$1 $2" in\n'
                 '  "print gui/501") exit 0 ;;\n'
                 f'  "print gui/501/com.laptop-setup.user-update") [ -f {home}/loaded ] ;;\n'
                 f'  "bootstrap gui/501") echo x >> {home}/tries; [ "$(wc -l < {home}/tries)" -gt 2 ] || exit 5\n'
                 f'    touch {home}/loaded ;;\n'
                 f'  "bootout gui/501/com.laptop-setup.user-update") rm {home}/loaded ;;\n'
                 '  *) exit 1 ;;\nesac\n')
            # role_path for the shared launchd helper's include; the stub stands in for its /bin/launchctl too
            variables = {'ansible_facts': {'user_dir': name, 'user_uid': '501'}, 'ansible_managed': 'test',
                         'role_path': str(ROOT / 'roles/packages'), '_launchd_agent_launchctl': str(stubs / 'launchctl'),
                         'is_linux': False, 'is_macos': True, 'dotfiles_homebrew_prefix': '/opt/homebrew',
                         'packages_user_updates_calendar': 'daily', 'packages_user_updates_container': 'fedora-dev',
                         'packages_user_updates_pipx_skip': ['yamllint', 'ansible-lint'],
                         'packages_user_updates_npm': ['@openai/codex']}
            first = run_play(home, tasks, variables)
            self.assertNotIn('would be bootstrapped', first)  # the check-mode report stays out of a real run
            bootstrap = f'bootstrap gui/501 {name}/.local/share/laptop-setup/launchd/com.laptop-setup.user-update.plist'
            calls = log.read_text().splitlines()
            self.assertIn('bootout user/501/com.laptop-setup.user-update', calls)
            self.assertLess(calls.index('bootout user/501/com.laptop-setup.user-update'), calls.index(bootstrap))
            self.assertEqual(log.read_text().splitlines()[-3:], [bootstrap] * 3)  # retried until it loaded
            log.unlink()
            again = run_play(home, tasks, variables)
            self.assertNotIn('bootstrap', log.read_text())  # loaded and unchanged: left alone
            self.assertRegex(again, r'changed=0 ')
            (home / 'loaded').unlink()  # booted out by hand: the plan reports the load, and only looks
            log.unlink()
            plan = run_play(home, tasks, variables, '--check')
            self.assertRegex(plan, r'changed=1 ')
            self.assertIn('would be bootstrapped', plan)
            self.assertEqual({l.split()[0] for l in log.read_text().splitlines()}, {'print', 'print-disabled'})  # reads only
            (home / 'loaded').touch()
            run_play(home, tasks, {**variables, 'packages_user_updates_npm': ['@openai/codex', 'other']})
            self.assertEqual([l.split()[0] for l in log.read_text().splitlines()][-2:], ['bootout', 'bootstrap'])
            self.assertFalse((home / '.config/systemd').exists())  # no systemd units on macOS
            script = home / '.local/bin/laptop-user-update'
            self.assertEqual(script.stat().st_mode & 0o777, 0o755)
            agent = plistlib.loads((home / '.local/share/laptop-setup/launchd/com.laptop-setup.user-update.plist').read_bytes())
            # the wrapper, then the log and the script with no container argument (no distrobox on macOS)
            wrapper, logfile = agent['ProgramArguments'][:3], name + '/.local/state/log/laptop-user-update.log'
            self.assertEqual(agent['ProgramArguments'][3:], ['laptop-user-update', logfile, str(script)])
            self.assertEqual(wrapper[:2], ['/bin/sh', '-c'])
            self.assertNotIn('StandardOutPath', agent)  # the wrapper's own redirection: the log is replaced when trimmed
            # the wrapper keeps the last 2000 lines, appends the run's output and returns its exit code
            fake = home / 'fake-update'
            fake.write_text('#!/bin/sh\necho run; echo oops >&2; exit 3\n')
            fake.chmod(0o755)
            trimmed = home / 'trim.log'
            for lines, kept in [(2500, [f'line {n}' for n in range(501, 2501)]), (3, ['line 1', 'line 2', 'line 3']),
                                (None, [])]:
                with self.subTest(lines=lines):
                    trimmed.unlink(missing_ok=True)
                    if lines:
                        trimmed.write_text(''.join(f'line {n}\n' for n in range(1, lines + 1)))
                    result = subprocess.run(wrapper + ['laptop-user-update', str(trimmed), str(fake)], capture_output=True,
                                            text=True, env={'PATH': '/usr/bin:/bin'})
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (3, '', ''))
                    self.assertEqual(trimmed.read_text().splitlines(), kept + ['run', 'oops'])
                    self.assertFalse(Path(str(trimmed) + '.tmp').exists())
            self.assertEqual(agent['StartCalendarInterval'], {'Hour': 0, 'Minute': 0})
            self.assertEqual(agent['EnvironmentVariables'], {
                'LAPTOP_UPDATE_PATH': '/opt/homebrew/bin:/usr/bin:/bin', 'LAPTOP_UPDATE_NPM': '@openai/codex other',
                'LAPTOP_UPDATE_PIPX_SKIP': 'yamllint ansible-lint'})
            self.assertTrue((home / '.local/state/log').is_dir())

    def test_launchd_job_waits_for_a_graphical_login(self):
        tasks = yaml.safe_load((ROOT / 'roles/common/tasks/launchd-agent.yml').read_text())
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            log = home / 'launchctl.log'
            # gui/501 exists only when the file gui does; the job is loaded once bootstrapped
            stub(home, 'launchctl', f'echo "$*" >> {log}\ncase "$1 $2" in\n'
                 f'  "print gui/501") [ -f {home}/gui ] ;;\n'
                 f'  "print gui/501/job") [ -f {home}/loaded ] ;;\n'
                 f'  "bootstrap gui/501") touch {home}/loaded ;;\n'
                 '  *) exit 1 ;;\nesac\n')
            variables = {'ansible_facts': {'user_uid': '501'}, '_launchd_agent_launchctl': str(home / 'launchctl'),
                         '_launchd_agent_label': 'job', '_launchd_agent_plist': f'{name}/job.plist',
                         '_launchd_agent_changed': False}
            ssh = run_play(home, tasks, variables)  # over SSH alone: left for launchd to load at the next login
            self.assertIn('No graphical login: job loads at the next one', ssh)
            self.assertRegex(ssh, r'changed=0 ')
            self.assertEqual(log.read_text().splitlines(), ['print gui/501'])
            (home / 'gui').touch()  # with a graphical login it loads there
            run_play(home, tasks, variables)
            self.assertEqual(log.read_text().splitlines()[-1], f'bootstrap gui/501 {name}/job.plist')
            self.assertRegex(run_play(home, tasks, variables), r'changed=0 ')

    def test_launchd_unload_still_in_progress_is_waited_for(self):
        tasks = yaml.safe_load((ROOT / 'roles/common/tasks/launchd-agent.yml').read_text())
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            log = home / 'launchctl.log'
            # bootout answers 36 (operation in progress) and the job is gone only at the second bootstrap; 5 is another failure
            stub(home, 'launchctl', f'echo "$*" >> {log}\ncase $1 in\n'
                 f'  bootout) exit "$(cat {home}/rc)" ;;\n'
                 f'  bootstrap) [ "$(grep -c ^bootstrap {log})" -ge 2 ] || exit 5 ;;\nesac\n')
            variables = {'ansible_facts': {'user_uid': '501'}, '_launchd_agent_launchctl': str(home / 'launchctl'),
                         '_launchd_agent_label': 'job', '_launchd_agent_plist': f'{name}/job.plist', '_launchd_agent_changed': True}
            (home / 'rc').write_text('36')
            run_play(home, tasks, variables)
            self.assertEqual([line.split()[0] for line in log.read_text().splitlines()], ['print', 'print-disabled', 'print-disabled', 'print', 'bootout', 'bootstrap', 'bootstrap'])
            (home / 'rc').write_text('5')
            with self.assertRaises(AssertionError):
                run_play(home, tasks, variables)
            # still going after every retry: print finds the old job, which is not a loaded new one
            (home / 'rc').write_text('36')
            stub(home, 'launchctl', 'case $1 in bootout) exit 36 ;; bootstrap) echo still-ending >&2; exit 5 ;; esac\n')
            pending = list(tasks)
            while pending:
                task = pending.pop()
                pending += task.get('block', []) + task.get('rescue', [])
                if 'delay' in task:
                    task['delay'] = 0
            with self.assertRaises(AssertionError) as failed:
                run_play(home, tasks, variables)
            self.assertIn('still-ending', str(failed.exception))

    def test_launchd_job_loaded_meanwhile_or_disabled(self):
        tasks = yaml.safe_load((ROOT / 'roles/common/tasks/launchd-agent.yml').read_text())
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            log = home / 'launchctl.log'
            # bootstrap always fails; with the file race, the job is loaded by someone else meanwhile
            stub(home, 'launchctl', f'echo "$*" >> {log}\ncase "$1" in\n'
                 f'  print) [ -f {home}/loaded ] ;;\n'
                 f'  print-disabled) cat {home}/disabled 2>/dev/null; true ;;\n'
                 f'  bootstrap) [ ! -f {home}/race ] || touch {home}/loaded; echo "Bootstrap failed: 5" >&2; exit 5 ;;\n'
                 '  *) exit 1 ;;\nesac\n')
            variables = {'ansible_facts': {'user_uid': '501'}, '_launchd_agent_launchctl': str(home / 'launchctl'),
                         '_launchd_agent_label': 'com.x.job', '_launchd_agent_plist': f'{name}/job.plist',
                         '_launchd_agent_changed': False, '_launchd_agent_domain': 'gui/501'}
            (home / 'race').touch()
            run_play(home, tasks, variables)
            self.assertIn('bootstrap gui/501', log.read_text())
            for unwanted in ('race', 'loaded'):
                (home / unwanted).unlink()
            with self.assertRaises(AssertionError) as failed:
                run_play(home, tasks, variables)
            self.assertIn('Bootstrap failed: 5', str(failed.exception))
            for word in ('disabled', 'true'):
                with self.subTest(word=word):
                    (home / 'disabled').write_text(f'\t"com.x.job" => {word}\n')
                    log.unlink()
                    self.assertIn('com.x.job is disabled', run_play(home, tasks, variables))
                    self.assertNotIn('bootstrap', log.read_text())

    def run_updater(self, home, npm_rc=0, container_exists=True, podman_broken=False, outdated_fails=False, container='fedora-dev',
                    distrobox_hangs=False, runtime_dir=True):
        bin_dir = home / '.local/bin'
        bin_dir.mkdir(parents=True)
        (home / '.npm-global/lib/node_modules').mkdir(parents=True)
        log = home / 'calls'
        for command, rc in [('pipx', 0), ('distrobox', 0)]:
            stub(bin_dir, command, f'echo "{command} $*" >> {log}; ' + ('exec sleep 30' if distrobox_hangs and command == 'distrobox' else f'exit {rc}'))
        stub(bin_dir, 'systemd-run', f'echo "systemd-run $*" >> {log}; while [ "${{1#-}}" != "$1" ]; do shift; done; exec "$@"')
        stub(bin_dir, 'npm', f'echo "npm $* user=$NPM_CONFIG_USERCONFIG global=$NPM_CONFIG_GLOBALCONFIG" >> {log}\n'
             + ('if [ "$1" = outdated ]; then echo "registry unreachable" >&2; exit 1; fi\n' if outdated_fails else '')
             + 'if [ "$1" = outdated ]; then\n'
             f'  echo "{home}/.npm-global/lib/node_modules/@openai/codex:@openai/codex@0.170.0:@openai/codex@0.169.0:'
             '@openai/codex@0.170.0:global"\n'
             f'  echo "{home}/.npm-global/lib/node_modules/semver:semver@7.8.6:semver@7.8.6:semver@7.8.6:global"\n'
             f'  echo "{home}/.npm-global/lib/node_modules/inherits:inherits@2.0.4:inherits@2.0.3:inherits@2.0.4:global"\n'
             f'  echo "{home}/.npm-global/lib/node_modules/ms:ms@2.1.3:ms@3.0.0-beta.2:ms@2.1.3:global"\n'
             f'  echo "{home}/.npm-global/lib/node_modules/rc:rc@1.4.0:rc@1.4.0-alpha.2:rc@1.4.0:global"\n'
             f'  echo "{home}/.npm-global/lib/node_modules/tag:tag@0.2.0-alpha.2:tag@0.2.0:tag@0.2.0-alpha.2:global"\n'
             '  exit 1\nfi\n'
             f'exit {npm_rc}')
        stub(bin_dir, 'podman', f'echo "podman $*" >> {log}; ' + (
            'echo "Error: cannot open the database" >&2; exit 125' if podman_broken else
            'case "$*" in *ExecIDs*) echo 0;; *State.Running*) echo false;; esac; exit 0'
            if container_exists else 'exit 1'))
        result = subprocess.run(['bash', str(ROOT / 'roles/packages/files/laptop-user-update.sh')] + ([container] if container else []),
                                env={'HOME': str(home), 'PATH': '/usr/bin:/bin', **({'XDG_RUNTIME_DIR': str(home)} if runtime_dir else {}), 'LAPTOP_UPDATE_PATH': f'{bin_dir}:/usr/bin:/bin{TIMEOUT_DIR}',
                                     'LAPTOP_UPDATE_PIPX_SKIP': 'yamllint ansible-lint',
                                     'LAPTOP_UPDATE_NPM': '@openai/codex ms rc tag',
                                     **({'LAPTOP_UPDATE_CONTAINER_TIMEOUT': '1'} if distrobox_hangs else {})},
                                capture_output=True, text=True,
                                timeout=30)
        return result, (log.read_text() if log.exists() else '')

    def test_user_updater_runs_each_step_and_fails_visibly(self):
        with tempfile.TemporaryDirectory() as name:
            result, calls = self.run_updater(Path(name))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('npm install --global --prefix=' + name + '/.npm-global --registry=https://registry.npmjs.org '
                          '--ignore-scripts --no-audit --no-fund @openai/codex@0.170.0 rc@1.4.0 user=/dev/null global=/', calls)
            global_config = calls.split('global=')[1].split()[0]
            self.assertNotEqual(global_config, '/dev/null')
            self.assertFalse(Path(global_config).exists())  # temp config removed
            installed = calls.split('npm install')[1]
            self.assertNotIn('semver', installed)  # current
            self.assertNotIn('inherits', installed)  # not allowlisted (may come from git or a private registry)
            self.assertNotIn('ms@', installed)  # a newer prerelease is never moved back to latest
            self.assertIn('rc@1.4.0', installed)  # a prerelease moves to its own final release
            self.assertNotIn('tag@', installed)  # a mis-tagged prerelease latest never replaces a release
            self.assertIn('podman stop --time 10 fedora-dev', calls)  # the stopped container is stopped again
            self.assertIn('pipx upgrade-all --skip yamllint ansible-lint', calls)
            self.assertIn('distrobox upgrade fedora-dev', calls)
        with tempfile.TemporaryDirectory() as name:
            result, calls = self.run_updater(Path(name), npm_rc=3, container_exists=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn('== npm: FAILED (exit 3)', result.stdout)
            self.assertIn('pipx upgrade-all', calls)  # later steps still run
            self.assertNotIn('distrobox upgrade', calls)
        with tempfile.TemporaryDirectory() as name:  # macOS: the launchd agent passes no container
            result, calls = self.run_updater(Path(name), container='')
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('pipx upgrade-all --skip yamllint ansible-lint', calls)
            self.assertNotIn('podman', calls)
            self.assertNotIn('distrobox', calls)
        with tempfile.TemporaryDirectory() as name:
            result, calls = self.run_updater(Path(name), outdated_fails=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('== npm: FAILED to check for updates (exit 1): registry unreachable', result.stdout)
            self.assertNotIn('npm install', calls)

    def test_user_updater_fails_when_podman_cannot_look_for_the_container(self):
        with tempfile.TemporaryDirectory() as name:  # 1 is "no such container", 125 an error of podman's own
            result, calls = self.run_updater(Path(name), podman_broken=True)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn('== distrobox: FAILED to look for fedora-dev (podman exit 125): Error: cannot open the database',
                          result.stdout)
            self.assertIn('FAILED: distrobox\n', result.stdout)
            self.assertNotIn('distrobox upgrade', calls)
        with tempfile.TemporaryDirectory() as name:
            result, calls = self.run_updater(Path(name), container_exists=False)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertNotIn('distrobox upgrade', calls)

    def test_user_updater_bounds_the_container_step_and_leaves_its_dnf_alone(self):
        with tempfile.TemporaryDirectory() as name:  # a hung upgrade is cut off before the unit's own timeout
            result, calls = self.run_updater(Path(name), distrobox_hangs=True)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn('== distrobox: FAILED (exit 124)', result.stdout)
            self.assertIn('timed out or killed (exit 124); the container\'s own dnf may still be running and is left alone', result.stdout)
            self.assertIn('systemd-run --user --scope --quiet -- timeout', calls)  # the container's conmon leaves the unit's cgroup
            self.assertNotIn('podman stop', calls)  # stopping the container would cut the dnf transaction in half
        with tempfile.TemporaryDirectory() as name:  # an upgrade that finishes in time still stops the container
            result, calls = self.run_updater(Path(name))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('podman stop --time 10 fedora-dev', calls)
        with tempfile.TemporaryDirectory() as name:  # a manual run without the user bus skips the scope
            result, calls = self.run_updater(Path(name), runtime_dir=False)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('distrobox upgrade fedora-dev', calls)
            self.assertNotIn('systemd-run', calls)
        unit = (ROOT / 'roles/packages/templates/laptop-user-update.service.j2').read_text()
        self.assertIn('TimeoutStartSec=1h\n', unit)
        self.assertNotIn('KillMode', unit)  # a unit timeout still kills a hung npm or pipx step

    def test_smoke_user_updates_check(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Daily user-space updater')
        end = source.index('\nfi\n', source.index('record "user-updates" "WARN"')) + 4
        # systemctl is a shell function, not a PATH stub: a temp dir may be mounted noexec.
        disabled = tempfile.NamedTemporaryFile('w', suffix='.yml', delete=False)
        disabled.write('packages_user_updates_enabled: false\n')
        disabled.close()
        self.addCleanup(os.unlink, disabled.name)
        for state, body, cfg, expected in [('failed', 'return 0', '/dev/null', 'user-updates FAIL'),
                                           ('enabled', '[ "$2" = is-enabled ]', '/dev/null', 'user-updates PASS'),
                                           ('off', 'return 1', '/dev/null', 'user-updates WARN'),
                                           ('disabled-clean', 'return 1', disabled.name, 'user-updates PASS'),
                                           ('disabled-left', '[ "$2" = is-enabled ]', disabled.name, 'user-updates WARN')]:
            with self.subTest(state=state):
                run = subprocess.run(['bash', '-c', 'record() { printf "%s %s\\n" "$1" "$2"; }; IS_LINUX=true; CONTAINER=; '
                                      f'_user_updates_off={"false" if cfg == "/dev/null" else "true"}; '
                                      f'systemctl() {{ ' + body + '; };\n' + source[start:end]],
                                     capture_output=True, text=True)
                self.assertEqual(run.stdout.strip(), expected, run.stderr)

    def test_smoke_user_updates_check_on_macos(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  _uu_label=com.laptop-setup.user-update')
        end = source.index('  unset _uu_label _uu_job', start)
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            stubs = home / 'stubs'
            stubs.mkdir()
            # launchctl print: only the user domain (SSH session) holds the job, with $EXIT as its last exit code
            (stubs / 'id').symlink_to(shutil.which('id'))
            stub(stubs, 'launchctl', 'case "$2" in user/*) [ -n "$EXIT" ] || exit 113; '
                 'printf "\\tstate = not running\\n\\tlast exit code = %s\\n" "$EXIT" ;; *) exit 113 ;; esac')
            (home / '.local/share/laptop-setup/launchd').mkdir(parents=True)
            for off, exit_code, agent, expected in [
                    ('false', '(never exited)', False, 'user-updates PASS'), ('false', '0', False, 'user-updates PASS'),
                    ('false', '1', False, 'user-updates FAIL'), ('false', '', False, 'user-updates WARN'),
                    ('true', '', False, 'user-updates PASS'), ('true', '', True, 'user-updates WARN')]:
                with self.subTest(off=off, exit_code=exit_code, agent=agent):
                    plist = home / '.local/share/laptop-setup/launchd/com.laptop-setup.user-update.plist'
                    plist.write_text('') if agent else plist.unlink(missing_ok=True)
                    run = subprocess.run([shutil.which('bash'), '-eu', '-o', 'pipefail', '-c',
                                          'record() { printf "%s %s\\n" "$1" "$2"; };'
                                          f' _user_updates_off={off};\n' + source[start:end]],
                                         env=dict(os.environ, HOME=name, EXIT=exit_code, PATH=str(stubs)),
                                         capture_output=True, text=True)
                    self.assertEqual(run.stdout.strip(), expected, run.stderr)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_shows_upd_only_when_an_update_unit_failed(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        for failed in [None, 'user', 'system']:
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                script = render(directory, 'roles/desktop/templates/i3status-bar.sh.j2',
                                {**defaults, 'ansible_managed': 'test'}, 'bar-status')
                stubs = directory / 'stubs'
                stubs.mkdir()
                stub(stubs, 'i3status', 'printf \'{"version":1}\\n[\\n[{"name":"wireless","full_text":"W"}]\\n\'')
                stub(stubs, 'systemctl', {
                    None: 'exit 1',
                    'user': 'if [ "$1 $2 $3" = "--user is-failed --quiet" ] && [ "$4" = laptop-user-update.service ]; '
                            'then exit 0; fi; exit 1',
                    'system': 'if [ "$1 $2" = "is-failed --quiet" ] && echo "$*" | grep -q " dnf5-automatic.service "; '
                              'then exit 0; fi; exit 1'}[failed])
                for quiet in ['nmcli', 'tailscale', 'rpm', 'podman']:
                    stub(stubs, quiet, 'exit 1')
                (directory / 'bar-status').write_text(script)
                result = subprocess.run(['bash', str(directory / 'bar-status')], capture_output=True, text=True,
                                        timeout=30, env=dict(os.environ, PATH=f'{stubs}:{clean_system_path()}', HOME=name))
                self.assertEqual('"full_text":"Update failed"' in result.stdout.splitlines()[-1], failed is not None)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_shows_every_configured_vpn_with_its_own_state(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        extra = [{'name': 'Mullvad', 'command': ['mullvad', 'status'], 'connected': '^Connected'}]  # not installed here
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            script = render(directory, 'roles/desktop/templates/i3status-bar.sh.j2',
                            {**defaults, 'csb_detected': True, 'desktop_i3status_vpns_extra': extra,
                             'ansible_managed': 'test'}, 'bar-status')
            stubs = directory / 'stubs'
            stubs.mkdir()
            # two updates, so the second one comes from the 15 s cache: the VPN commands run once
            stub(stubs, 'i3status', 'printf \'{"version":1}\\n[\\n[{"name":"wireless","full_text":"W"}]\\n'
                 ',[{"name":"wireless","full_text":"W"}]\\n\'')
            stub(stubs, 'netbird', f'echo run >> {directory}/netbird.calls; '
                 'printf "OS: linux\\nManagement: Connected\\nSignal: Connected\\n"')
            stub(stubs, 'tailscale', 'printf \'{"BackendState": "Stopped"}\\n\'; exit 1')  # down exits non-zero
            stub(stubs, 'nmcli', 'echo "wireguard:corp-wg"')
            for quiet in ['systemctl', 'rpm', 'podman']:
                stub(stubs, quiet, 'exit 1')
            (directory / 'bar-status').write_text(script)
            result = subprocess.run(['bash', str(directory / 'bar-status')], capture_output=True, text=True,
                                    timeout=30, env=dict(os.environ, PATH=f'{stubs}:{clean_system_path()}', HOME=name))
            lines = result.stdout.splitlines()
            for line in lines[-2:]:
                blocks = json.loads(line.lstrip(','))
                vpn = [(b['full_text'], b.get('color')) for b in blocks if b['name'].startswith('vpn')]
                palette = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
                green, yellow = (palette[f'desktop_alacritty_color_normal_{c}'] for c in ('green', 'yellow'))
                self.assertEqual(vpn, [('NetBird up', green), ('Tailscale down', None),
                                       ('Mullvad missing', yellow), ('corp-wg up', green)], result.stderr)
                self.assertEqual(blocks[-1]['name'], 'wireless')  # VPN blocks go before the Wi-Fi field
            self.assertEqual((directory / 'netbird.calls').read_text().count('run'), 1)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, timeout')
    def test_bar_vpn_that_times_out_keeps_its_last_state(self):
        # A busy machine once showed a connected NetBird as down: the status call hit its 2 s timeout
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            script = render(directory, 'roles/desktop/templates/i3status-bar.sh.j2',
                            {**defaults, 'csb_detected': True, 'ansible_managed': 'test'}, 'bar-status')
            stubs = directory / 'stubs'
            stubs.mkdir()
            # two updates more than the 15 s VPN cache apart, so the VPN commands run twice
            stub(stubs, 'i3status', 'printf \'{"version":1}\\n[\\n[{"name":"wireless","full_text":"W"}]\\n\'; sleep 16; '
                 'printf \',[{"name":"wireless","full_text":"W"}]\\n\'')
            # NetBird: connected, then its status call times out (timeout(1) exits 124); Tailscale: times out first
            stub(stubs, 'netbird', f'n=$(cat {directory}/n 2>/dev/null || echo 0); echo $((n + 1)) > {directory}/n; '
                 '[ "$n" = 0 ] || exit 124; printf "Management: Connected\\n"')
            stub(stubs, 'tailscale', 'exit 124')
            for quiet in ['systemctl', 'rpm', 'podman', 'nmcli']:
                stub(stubs, quiet, 'exit 1')
            (directory / 'bar-status').write_text(script)
            result = subprocess.run(['bash', str(directory / 'bar-status')], capture_output=True, text=True,
                                    timeout=60, env=dict(os.environ, PATH=f'{stubs}:{clean_system_path()}', HOME=name))
            first, second = ([b['full_text'] for b in json.loads(line.lstrip(',')) if b['name'].startswith('vpn')]
                             for line in result.stdout.splitlines()[-2:])
            self.assertEqual(first, ['NetBird up', 'Tailscale ?'], result.stderr)
            self.assertEqual(second, ['NetBird up', 'Tailscale ?'])  # the timeout kept "up"
            self.assertEqual((directory / 'n').read_text().strip(), '2')

    def test_bar_vpn_assert_refuses_entries_that_would_break_the_bar(self):
        tasks = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        found = [t for block in tasks for t in block.get('block', [block]) if t.get('name') == 'Validate desktop_i3status_vpns']
        self.assertEqual(len(found), 1)
        check = {k: v for k, v in found[0].items() if k != 'when'}
        good = {'name': 'Mullvad', 'command': ['mullvad', 'status'], 'connected': '^Connected'}
        cases = [(good, True), ({**good, 'name': 'Mullvad\n'}, False), ({**good, 'connected': '^Connected\n'}, False),
                 ({**good, 'name': 'a"b'}, False), ({**good, 'command': 'mullvad status'}, False),
                 ({**good, 'command': []}, False), ({**good, 'connected': ''}, False),
                 ({**good, 'alert_down': True}, True), ({**good, 'alert_down': False}, True),
                 ({**good, 'alert_down': 'yes'}, False), ({**good, 'alert_down': 1}, False)]
        for entry, ok in cases:
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as name:
                if ok:
                    run_play(Path(name), [check], {'desktop_i3status_vpns': [entry], 'desktop_i3status_vpn_names': {}})
                else:
                    with self.assertRaises(AssertionError):
                        run_play(Path(name), [check], {'desktop_i3status_vpns': [entry], 'desktop_i3status_vpn_names': {}})

    def test_bar_vpn_assert_runs_wherever_a_bar_renders_the_list(self):
        tasks = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        task = next(t for t in tasks if t.get('name') == 'Validate desktop_i3status_vpns')
        # the assert's own when, applied to a debug task that reports whether it ran
        probe = {'name': 'probe', 'ansible.builtin.debug': {'msg': 'ASSERT-RAN'}, 'when': task['when']}
        for env, macos, bar, vpn, runs in [('sway', False, False, True, True), ('i3', False, False, True, True),
                                           ('gnome', False, False, True, False), ('aerospace', True, True, True, True),
                                           ('aerospace', True, False, True, False), ('sway', False, False, False, False)]:
            with self.subTest(env=env, bar=bar, vpn=vpn), tempfile.TemporaryDirectory() as name:
                out = run_play(Path(name), [probe], {'desktop_environment': env, 'is_macos': macos,
                                                     'desktop_macos_bar': bar, 'desktop_i3status_vpn': vpn})
                self.assertEqual('ASSERT-RAN' in out, runs)

    def test_bar_vpn_list_has_netbird_only_on_csb_machines(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        for csb, mac, names in [(False, False, 'Tailscale ExpressVPN'), (True, False, 'NetBird Tailscale ExpressVPN'),
                                (False, True, 'Tailscale ExpressVPN')]:
            with self.subTest(csb=csb, mac=mac), tempfile.TemporaryDirectory() as name:
                script = render(Path(name), 'roles/desktop/templates/i3status-bar.sh.j2',
                                {**defaults, 'csb_detected': csb, 'is_macos': mac, 'ansible_managed': 'test'}, 'bar-status')
                line = next(l for l in script.splitlines() if l.startswith('vpn_names='))
                self.assertEqual(line, f'vpn_names=({names} )')

    def test_bar_vpn_list_has_mullvad_only_on_personal_machines_outside_csb(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        mullvad = {'name': 'mullvad', 'command': ['mullvad', 'status'], 'connected': 'Connected$'}
        tailscale = {'name': 'TAILSCALE', 'command': ['tailscale', 'status'], 'connected': 'Running'}
        netbird = {'name': 'Netbird', 'command': ['netbird', 'status'], 'connected': '^Management: Connected'}
        fedora = {'is_fedora': True, 'is_dnf': True, 'repo_mullvad': True, 'install_vpn': True}
        for profile, csb, extra, names, alerts, commands in [
                ('personal', False, [], 'Tailscale Mullvad ExpressVPN', '0 0 0', None),
                ('work', False, [], 'Tailscale ExpressVPN', '0 0', None),
                ('personal', True, [], 'NetBird Tailscale ExpressVPN', '1 0 0', None),  # never on a CSB machine, whatever the profile
                ('work', True, [], 'NetBird Tailscale ExpressVPN', '1 0 0', None),
                # an extra entry of the same name (any case) replaces that default entry, whichever it is: listed once,
                # with the extra's own command and no alert unless it sets one
                ('personal', False, [mullvad], 'Tailscale ExpressVPN mullvad', '0 0 0', 'mullvad status'),
                ('work', False, [mullvad], 'Tailscale ExpressVPN mullvad', '0 0 0', 'mullvad status'),
                ('personal', False, [tailscale], 'Mullvad ExpressVPN TAILSCALE', '0 0 0', 'tailscale status'),
                ('work', True, [netbird], 'Tailscale ExpressVPN Netbird', '0 0 0', 'netbird status'),
                ('personal', True, [tailscale, netbird], 'ExpressVPN TAILSCALE Netbird', '0 0 0', 'netbird status')]:
            with self.subTest(profile=profile, csb=csb, extra=bool(extra)), tempfile.TemporaryDirectory() as name:
                script = render(Path(name), 'roles/desktop/templates/i3status-bar.sh.j2',
                                {**defaults, **fedora, 'profile': profile, 'csb_detected': csb,
                                 'desktop_i3status_vpns_extra': extra, 'ansible_managed': 'test'}, 'bar-status')
                lines = {l.split('=')[0]: l for l in script.splitlines() if l.startswith(('vpn_names=', 'vpn_alert=', 'vpn_cmd_'))}
                self.assertEqual(lines['vpn_names'], f'vpn_names=({names} )')
                self.assertEqual(lines['vpn_alert'].split('#')[0].strip(), f'vpn_alert=({alerts} )')
                self.assertEqual(sum(1 for l in script.splitlines() if l.startswith('vpn_cmd_')), len(names.split()))
                if commands:
                    self.assertEqual(lines[f'vpn_cmd_{len(names.split()) - 1}'], f'vpn_cmd_{len(names.split()) - 1}=({commands})')

    def test_bar_vpn_list_has_mullvad_only_where_it_is_installed(self):
        """A personal Debian or RHEL host, a Fedora with repo_mullvad off and any host with install_vpn off get no
        permanent yellow "Mullvad missing"; a personal Mac gets the field (its cask is the owner's step)."""
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        fedora = {'is_fedora': True, 'is_dnf': True, 'repo_mullvad': True, 'install_vpn': True}
        for host, shown in [(fedora, True),
                            ({**fedora, 'install_vpn': False}, False),
                            ({**fedora, 'repo_mullvad': False}, False),
                            ({**fedora, 'system_is_container': True}, False),  # the install skips containers
                            ({**fedora, 'is_fedora': False, 'is_rhel': True}, False),
                            ({**fedora, 'is_fedora': False, 'is_dnf': False, 'is_apt': True}, False),
                            ({'is_macos': True, 'install_vpn': True}, True),
                            ({'is_macos': True, 'install_vpn': False}, False)]:
            with self.subTest(host=host), tempfile.TemporaryDirectory() as name:
                script = render(Path(name), 'roles/desktop/templates/i3status-bar.sh.j2',
                                {**defaults, **host, 'profile': 'personal', 'csb_detected': False, 'ansible_managed': 'test'},
                                'bar-status')
                line = next(l for l in script.splitlines() if l.startswith('vpn_names='))
                self.assertEqual(line, f'vpn_names=(Tailscale {"Mullvad " if shown else ""}ExpressVPN )')

    def test_mullvad_cask_is_only_a_warning_because_make_apply_cannot_answer_sudo(self):
        brew = yaml.safe_load((ROOT / 'roles/packages/tasks/install_brew.yml').read_text())
        defaults = yaml.safe_load((ROOT / 'roles/packages/defaults/main.yml').read_text())
        look = next(t for t in brew if str(t.get('name', '')).startswith('Look for the Mullvad VPN app'))
        warn = next(t for t in brew if str(t.get('name', '')).startswith('Warn the pkg cask'))
        self.assertEqual(defaults['packages_brew_cask_pkg_personal'], ['mullvad-vpn'])
        # nothing installs it: homebrew_cask's sudo_password has no become password to read under make apply (the
        # variable is unset in tasks even with --ask-become-pass), and a worker has no terminal for sudo's prompt
        self.assertNotIn('sudo_password', str(brew))  # task content, not the comment explaining why
        self.assertEqual([t for t in brew if 'community.general.homebrew_cask' in t
                          and 'pkg_personal' in str(t['community.general.homebrew_cask'])], [])
        everywhere = [defaults[k] for k in ('packages_brew_cask', 'packages_brew_cask_work', 'packages_brew_cask_personal')]
        self.assertNotIn('mullvad-vpn', str(everywhere))  # not in the loop whose failure fails the play
        # the real two tasks: the warning names the exact command, and only a personal, non-CSB Mac with install_vpn gets it
        self.assertEqual(look['loop'], '{{ packages_mullvad_app_paths }}')
        self.assertEqual(defaults['packages_mullvad_app_paths'], ['/Applications/Mullvad VPN.app', '/usr/local/bin/mullvad'])
        # fixture paths stand in for the app's two, so the result never depends on a Mullvad installed on this host
        for macos, profile, csb, vpn, installed, runs in [(True, 'personal', False, True, None, True),
                                                          (True, 'personal', False, True, 'app', False),
                                                          (True, 'personal', False, True, 'cli', False),
                                                          (True, 'work', False, True, None, False),
                                                          (True, 'personal', True, True, None, False),
                                                          (True, 'personal', False, False, None, False),
                                                          (False, 'personal', False, True, None, False)]:
            with self.subTest(macos=macos, profile=profile, csb=csb, vpn=vpn, installed=installed), \
                    tempfile.TemporaryDirectory() as name:
                fixture = Path(name) / 'fixture'
                fixture.mkdir()
                paths = [str(fixture / 'Mullvad VPN.app'), str(fixture / 'mullvad')]
                if installed == 'app':
                    Path(paths[0]).mkdir()
                elif installed == 'cli':
                    Path(paths[1]).touch()
                out = run_play(Path(name), [look, warn], {**defaults, 'is_macos': macos, 'profile': profile,
                                                          'csb_detected': csb, 'install_vpn': vpn,
                                                          'packages_mullvad_app_paths': paths})
                self.assertEqual('brew install --cask mullvad-vpn' in ' '.join(out.split()), runs, out)
                self.assertNotIn('it asks', out)

    def test_aide_rebaselines_only_after_an_rpm_transaction(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/dnf_automatic.yml').read_text())
        hook = next(t for t in tasks if t.get('name') == 'Deploy AIDE update hook for dnf-automatic')
        lines = (ROOT / 'roles/system/files' / hook['ansible.builtin.copy']['src']).read_text().splitlines()
        post = next(l for l in lines if l.startswith('ExecStopPost=-'))[len('ExecStopPost=-'):]
        self.assertIn('ExecStartPre=-/usr/bin/touch /run/dnf-automatic-aide.stamp', lines)
        self.assertIn('After=aide-rebaseline.service', lines)
        self.assertIn('Wants=aide-rebaseline.service', lines)
        self.assertFalse([l for l in lines if l.startswith('TimeoutStopSec')])  # the scan is not in the stop phase
        self.assertNotRegex(post.replace('$$', ''), r'\$')  # systemd would expand a single $
        for touched, expect in [(None, False), ('rpmdb.sqlite-shm', False), ('rpmdb.sqlite', True),
                                ('rpmdb.sqlite-wal', True)]:
            with self.subTest(touched=touched), tempfile.TemporaryDirectory() as name:
                d = Path(name)
                (d / 'rpm').mkdir()
                for f in ['rpmdb.sqlite', 'rpmdb.sqlite-shm', 'rpmdb.sqlite-wal']:
                    (d / 'rpm' / f).touch()
                    os.utime(d / 'rpm' / f, (500, 500))
                stamp = d / 'stamp'
                stamp.touch()
                os.utime(stamp, (1000, 1000))
                if touched:
                    os.utime(d / 'rpm' / touched, None)
                cmd = (post.replace('$$', '$').replace('/usr/lib/sysimage/rpm /var/lib/rpm', str(d / 'rpm'))
                       .replace('/run/dnf-automatic-aide.stamp', str(stamp)).replace('/var/lib/aide', str(d))
                       .replace('systemctl start --no-block aide-rebaseline.service', f'touch {d}/started')
                       .replace('/usr/bin/bash', 'bash'))
                subprocess.run(cmd, shell=True, check=False)
                self.assertEqual((d / 'rebaseline-pending').exists(), expect)
                self.assertEqual((d / 'started').exists(), expect)

    def test_dnf_automatic_waits_for_csb_cron_and_keeps_its_delay_across_reloads(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/dnf_automatic.yml').read_text())
        block = next(t for t in tasks if t.get('name') == "Keep dnf-automatic off IT's csb-cron run")
        self.assertIn('csb_detected | default(false) | bool', block['when'])
        self.assertIn('not system_is_container', block['when'])
        by_name = {t['name']: t for t in block['block']}
        timer = by_name["Fix the dnf-automatic timer's random delay across daemon-reload"]['ansible.builtin.copy']
        self.assertIn('[Timer]\nFixedRandomDelay=true', timer['content'])
        self.assertRegex(timer['dest'], r"replace\('.service', '.timer'\) }}\.d/fixed-random-delay\.conf$")
        hold = by_name['Hold dnf-automatic while csb-cron runs']['ansible.builtin.copy']
        self.assertTrue(hold['dest'].endswith('_dnf_auto_svc }}.d/00-wait-for-csb-cron.conf'))
        pre = next(l for l in hold['content'].splitlines() if l.startswith('ExecStartPre=-'))[len('ExecStartPre=-'):]
        self.assertTrue(pre.startswith('/usr/bin/bash -c '))
        self.assertNotRegex(pre.replace('$$', ''), r'\$')  # systemd would expand a single $
        for state, waits in [('inactive', False), ('failed', False), ('activating', True), ('active', True),
                             ('reloading', True), ('deactivating', True)]:
            with self.subTest(state=state), tempfile.TemporaryDirectory() as name:
                d = Path(name)
                stub(d, 'systemctl', f'echo {state}')
                # one nap, then csb-cron is "done"
                stub(d, 'sleep', f"touch {d}/slept; printf '#!/bin/sh\\necho inactive\\n' > {d}/systemctl")
                cmd = pre.replace('$$', '$').replace('/usr/bin/bash', 'bash')
                subprocess.run(cmd, shell=True, check=False, env=dict(os.environ, PATH=f'{d}:{os.environ["PATH"]}'),
                               timeout=30)
                self.assertEqual((d / 'slept').exists(), waits)

    def test_aide_rebaseline_service_installs_only_a_clean_update(self):
        unit = (ROOT / 'roles/system/files/aide-rebaseline.service').read_text().splitlines()
        self.assertIn('ConditionPathExists=|/var/lib/aide/rebaseline-pending', unit)
        self.assertIn('ConditionPathExists=|/var/lib/aide/rebaseline-pending.run', unit)  # an interrupted run resumes
        self.assertFalse([l for l in unit if l.startswith('WantedBy')])  # static: pulled in, never holds boot
        check = (ROOT / 'roles/system/files/aide-check.service').read_text().splitlines()
        self.assertIn('Wants=aide-rebaseline.service', check)  # a pending rebaseline runs before every check
        start = next(l for l in unit if l.startswith('ExecStart='))[len('ExecStart='):]
        self.assertIn('ConditionPathExists=/var/lib/aide/aide.db.gz', unit)  # no baseline yet: skip, don't fail
        self.assertIn('After=aide-rebaseline.service', check)
        self.assertIn('After=dnf5-automatic.service dnf-automatic.service', check)
        for aide_rc, during, marker, ok, pending in [
                (0, False, 'rebaseline-pending', True, False), (4, False, 'rebaseline-pending', True, False),
                (9, False, 'rebaseline-pending', False, True),
                (0, True, 'rebaseline-pending', True, True),  # a dnf run during the scan leaves a new marker
                (0, False, 'rebaseline-pending.run', True, False),  # a run that shutdown interrupted resumes
                (0, 'dnf', 'rebaseline-pending', False, True),  # skipped while a dnf transaction runs
                (0, 'dnf-ending', 'rebaseline-pending', True, False)]:  # runs when dnf's ExecStopPost starts it
            with self.subTest(aide_rc=aide_rc, during=during, marker=marker), tempfile.TemporaryDirectory() as name:
                d = Path(name)
                (d / marker).touch()
                again = f'touch {d}/rebaseline-pending; ' if during is True else ''
                state = {'dnf': 'activating', 'dnf-ending': 'deactivating'}.get(during, 'inactive')
                cmd = (start.replace('$$', '$').replace('/var/lib/aide', str(d)).replace('/usr/bin/bash', 'bash')
                       .replace('systemctl show -P ActiveState dnf5-automatic.service dnf-automatic.service',
                                f'printf "inactive\\n{state}\\n"')
                       .replace('aide --update', f'{again}touch {d}/aide.db.new.gz; (exit {aide_rc})'))
                rc = subprocess.run(cmd, shell=True, check=False).returncode
                self.assertEqual(rc == 0, ok or during == 'dnf')  # skipping is not a failure
                self.assertEqual((d / 'aide.db.gz').exists(), ok)
                self.assertFalse((d / 'aide.db.new.gz').exists())
                self.assertFalse((d / 'rebaseline-pending.run').exists())
                self.assertEqual((d / 'rebaseline-pending').exists(), pending)

if __name__ == '__main__':
    unittest.main()
