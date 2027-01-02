#!/usr/bin/env python3
"""Exercise real AeroSpace seed/migration tasks without touching the real home."""
import copy
import json
import os
import plistlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    _found = shutil.which('ansible-playbook')
    ANSIBLE = Path(_found) if _found else None
TEST_TIMEOUT = int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '0'))


class AeroSpaceTests(unittest.TestCase):
    def test_fresh_repeat_and_replaced_hand_edits(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        tasks = copy.deepcopy(next(task['block'] for task in production if task['name'] == 'Deploy AeroSpace configuration (macOS)'))
        for task in tasks:
            if 'ansible.builtin.template' in task:
                task['ansible.builtin.template']['src'] = str(ROOT / 'roles/desktop/templates/aerospace.toml.j2')
            if 'ansible.builtin.copy' in task:
                task['ansible.builtin.copy']['src'] = str(ROOT / 'roles/desktop/files' / task['ansible.builtin.copy']['src'])
        for terminal, app in [('ghostty', 'Ghostty'), ('terminal', 'Terminal')]:
            with self.subTest(terminal=terminal), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                config = home / '.config/aerospace/aerospace.toml'
                play = home / 'test.yml'
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                    'vars_files': [str(ROOT / 'roles/desktop/defaults/main.yml')],
                    'vars': {'ansible_facts': {'user_dir': str(home), 'system': 'Darwin'}},
                    'tasks': [{'ansible.builtin.set_fact': {'desktop_terminal': terminal}}] + tasks}]))
                def run(expected_rc=0):
                    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                        env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                        capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, expected_rc, result.stdout + result.stderr)
                    return result.stdout
                run()
                expected = f'exec-and-forget open -na {app}'
                bindings = tomllib.loads(config.read_text())['mode']['main']['binding']
                self.assertEqual(bindings['alt-enter'], expected)
                for key in ('alt-d', 'alt-ctrl-l'):  # AeroSpace runs exec-and-forget through bash -c
                    command = bindings[key].removeprefix('exec-and-forget ')
                    self.assertEqual(subprocess.run(['bash', '-n', '-c', command]).returncode, 0, command)
                self.assertIn('/opt/homebrew/bin/choose |', bindings['alt-d'])
                # Run the launcher with stubs: choose prints the pick without a newline (as choose-gui does),
                # names keep spaces and quotes, and a cancelled pick (no output) opens nothing.
                for pick, opened in [('Say "It\'s" On', 'Say "It\'s" On'), ('', None)]:
                    stubs = home / 'stubs'
                    stubs.mkdir(exist_ok=True)
                    (stubs / 'ls').write_text('#!/bin/sh\nprintf "%s\\n" "/Applications:" "Say \\"It\'s\\" On.app" "x.txt"\n')
                    (stubs / 'open').write_text('#!/bin/sh\nprintf "%s" "$2" > "$OPENED"\n')
                    choose = stubs / 'choose'
                    choose.write_text('#!/bin/sh\ncat > "$LISTED"; printf "%s" "$PICK"\n')
                    for stub in stubs.iterdir():
                        stub.chmod(0o755)
                    record = home / 'opened'
                    record.unlink(missing_ok=True)
                    command = bindings['alt-d'].removeprefix('exec-and-forget ').replace('/opt/homebrew/bin/choose', str(choose))
                    listed = home / 'listed'
                    subprocess.run(['bash', '-c', command], env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', PICK=pick,
                                   OPENED=str(record), LISTED=str(listed)), check=False, timeout=30)
                    self.assertEqual(listed.read_text(), 'Say "It\'s" On\n')  # .app stripped, headings and files dropped
                    self.assertEqual(record.read_text() if record.exists() else None, opened)
                # locks by itself: no other application scripted, so no Automation prompt
                self.assertIn('SACLockScreenImmediate()', bindings['alt-ctrl-l'])
                self.assertNotRegex(bindings['alt-ctrl-l'], r'System Events|tell application')
                stubs = home / 'lock-stubs'  # what osascript receives: never the real call, it locks the screen
                stubs.mkdir(exist_ok=True)
                (stubs / 'osascript').write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
                (stubs / 'osascript').chmod(0o755)
                sent = subprocess.run(['bash', '-c', bindings['alt-ctrl-l'].removeprefix('exec-and-forget ')],
                                      env={'PATH': f'{stubs}:/usr/bin:/bin'}, capture_output=True, text=True, timeout=30)
                self.assertEqual(sent.stdout.splitlines(), ['-l', 'JavaScript', '-e',
                                 '$.NSBundle.bundleWithPath("/System/Library/PrivateFrameworks/login.framework").load; '
                                 'ObjC.bindFunction("SACLockScreenImmediate", ["void", []]); $.SACLockScreenImmediate()'])
                self.assertEqual(re.findall(r'changed=(\d+)', run())[-1], '0')
                # Managed like the Ghostty config: a re-run replaces hand edits and an old seeded copy (template
                # updates land), keeping the replaced file beside it
                managed = config.read_text()
                self.assertTrue(managed.startswith('# Ansible managed\n'), managed[:80])
                for edited in [managed.replace(expected, 'exec-and-forget open -na Alacritty'),
                               '# Seeded once by Ansible; edit freely\n' + managed.replace(expected, 'exec-and-forget my-term')]:
                    for old in config.parent.glob('aerospace.toml.*~'):
                        old.unlink()
                    config.write_text(edited)
                    self.assertEqual(re.findall(r'changed=(\d+)', run())[-1], '1')
                    self.assertEqual(config.read_text(), managed)
                    self.assertEqual([b.read_text() for b in config.parent.glob('aerospace.toml.*~')], [edited])
                    self.assertEqual(re.findall(r'changed=(\d+)', run())[-1], '0')
                before = config.read_text()
                for key, value in [('desktop_macos_terminal_app', 'Ghostty; touch /tmp/unsafe-terminal'),
                                   ('desktop_macos_terminal_path', '/tmp/untrusted.app')]:
                    fixture = yaml.safe_load(play.read_text())
                    fixture[0]['tasks'][0]['ansible.builtin.set_fact'] = {'desktop_terminal': terminal, key: value}
                    play.write_text(yaml.safe_dump(fixture))
                    run(2)
                    self.assertEqual(config.read_text(), before)

    def test_only_the_newest_config_backups_are_kept(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        block = next(task['block'] for task in production if task['name'] == 'Deploy AeroSpace configuration (macOS)')
        names = [task['name'] for task in block]
        tasks = [copy.deepcopy(block[names.index(n)]) for n in ('List the AeroSpace config backups (macOS)',
                                                                 'Keep only the newest AeroSpace config backups (macOS)')]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / '.config/aerospace'
            config.mkdir(parents=True)
            live = config / 'aerospace.toml'
            live.write_text('restored custom config')
            os.utime(live, (1, 1))
            tasks.insert(0, {'ansible.builtin.copy': {'dest': str(live), 'content': 'live', 'backup': True}})
            for age, stamp in enumerate(['2026-01-01@10:00:00', '2026-02-01@10:00:00', '2026-03-01@10:00:00',
                                         '2026-04-01@10:00:00']):
                old = config / f'aerospace.toml.{999 - age}.{stamp}~'
                old.write_text(stamp)
                os.utime(old, (1_000_000 + age, 1_000_000 + age))
            manual = config / 'aerospace.toml.mine~'
            manual.write_text('hand saved')
            os.utime(manual, (1, 1))
            (config / 'other.toml.1~').write_text('not ours')
            play = home / 'test.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars_files': [str(ROOT / 'roles/desktop/defaults/main.yml')],
                'vars': {'ansible_facts': {'user_dir': str(home)}}, 'tasks': tasks}]))
            for _ in range(2):  # the second run has nothing left to remove
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(sorted(p.read_text() for p in config.iterdir()),
                                 ['2026-04-01@10:00:00', 'hand saved', 'live', 'not ours', 'restored custom config'])

    def test_aerospace_starts_when_it_is_the_wm_and_not_running(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        block = next(task['block'] for task in production if task['name'] == 'Deploy AeroSpace configuration (macOS)')
        tasks = [task for task in block if 'AeroSpace' in task['name'] and ('running' in task['name']
                 or task['name'].startswith(('Start', 'Warn')))]
        self.assertEqual(len(tasks), 3)
        start = next(task for task in tasks if task['name'].startswith('Start'))
        self.assertNotIn('become', start)  # a user app: no sudo
        self.assertEqual(start['ansible.builtin.command']['argv'], ['/usr/bin/open', '-ga', 'AeroSpace'])
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            for task in tasks:  # Apple's tools by full path; run the stubs instead
                argv = task.get('ansible.builtin.command', {}).get('argv')
                if argv:
                    argv[0] = str(d / Path(argv[0]).name)
            log = d / 'calls'
            for name, body in [('pgrep', f'echo "pgrep $*" >> {log}; exit "$RUNNING"'),
                               ('open', f'echo "open $*" >> {log}; exit "$OPEN_RC"')]:
                (d / name).write_text('#!/bin/sh\n' + body + '\n')
                (d / name).chmod(0o755)
            play = d / 'test.yml'

            def run(wm, running, open_rc=0):
                log.unlink(missing_ok=True)
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                    'vars': {'desktop_macos_tiling_wm': wm}, 'tasks': tasks}]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                    env=dict(os.environ, RUNNING=str(running), OPEN_RC=str(open_rc),
                             ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return (log.read_text() if log.exists() else ''), result.stdout
            calls, out = run(True, 1)
            self.assertEqual(calls, 'pgrep -x AeroSpace\nopen -ga AeroSpace\n')
            self.assertEqual(re.findall(r'changed=(\d+)', out)[-1], '1')
            calls, out = run(True, 0)
            self.assertEqual(calls, 'pgrep -x AeroSpace\n')  # already running: left alone
            self.assertEqual(re.findall(r'changed=(\d+)', out)[-1], '0')
            self.assertEqual(run(False, 1)[0], '')  # another window manager: not probed, not started
            calls, out = run(True, 1, open_rc=1)  # not installed: warn, do not fail the chunk
            self.assertIn('open -ga AeroSpace', calls)
            self.assertIn('make apply CHUNK=packages', out)

    def test_aerospace_reloads_a_changed_config_by_full_path(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        block = next(task['block'] for task in production if task['name'] == 'Deploy AeroSpace configuration (macOS)')
        names = [task['name'] for task in block]
        deploy = copy.deepcopy(block[names.index('Deploy AeroSpace config (macOS)')])
        reload_task = block[names.index('Reload the changed AeroSpace config (macOS)')]
        self.assertEqual(names.index(reload_task['name']), names.index(deploy['name']) + 1)
        self.assertNotIn('become', reload_task)  # the user's AeroSpace: no sudo
        self.assertEqual(reload_task['ansible.builtin.command']['argv'],
                         ["{{ ansible_facts['user_dir'] }}/.local/bin/aerospace", 'reload-config'])
        deploy['ansible.builtin.template']['src'] = str(ROOT / 'roles/desktop/templates/aerospace.toml.j2')
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / '.config/aerospace').mkdir(parents=True)
            (home / '.local/bin').mkdir(parents=True)
            log = home / 'calls'
            (home / '.local/bin/aerospace').write_text(f'#!/bin/sh\necho "aerospace $*" >> {log}; exit "$RELOAD_RC"\n')
            (home / '.local/bin/aerospace').chmod(0o755)
            play = home / 'test.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars_files': [str(ROOT / 'roles/desktop/defaults/main.yml')],
                'vars': {'ansible_facts': {'user_dir': str(home), 'system': 'Darwin'}}, 'tasks': [deploy, reload_task]}]))

            def run(rc=0):
                log.unlink(missing_ok=True)
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                    env=dict(os.environ, RELOAD_RC=str(rc), ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return log.read_text() if log.exists() else ''
            self.assertEqual(run(), 'aerospace reload-config\n')  # new config: reloaded
            self.assertEqual(run(), '')  # unchanged: left alone
            config = home / '.config/aerospace/aerospace.toml'
            config.write_text(config.read_text() + '# edited\n')
            self.assertEqual(run(rc=1), 'aerospace reload-config\n')  # AeroSpace not running: the run still passes
            (home / '.local/bin/aerospace').unlink()
            config.write_text('')
            run()  # not installed yet: passes too

    def test_bar_and_borders_run_as_launch_agents_and_stop_when_turned_off(self):
        """macos_bar.yml with stub launchctl and binaries: load once, stay unchanged, reload an edited bar config
        without restarting its job, skip a job whose binary is missing, and unload and remove a job turned off."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            bin_dir, state = home / '.local/bin', home / 'loaded'
            bin_dir.mkdir(parents=True)
            state.mkdir()
            log = home / 'calls'
            launchctl = home / 'launchctl'
            launchctl.write_text(f"""#!/bin/sh
echo "launchctl $*" >> {log}
case "$1" in
  print) case "$2" in gui/*/*) [ -f "{state}/${{2##*/}}" ] ;; *) exit 0 ;; esac ;;
  print-disabled) [ ! -e "{home}/disabled" ] || echo '"com.laptop-setup.sketchybar" => disabled' ;;
  bootstrap) touch "{state}/$(basename "$3" .plist)" ;;
  bootout) [ -f "{state}/${{2##*/}}" ] || exit 113
           rm "{state}/${{2##*/}}" ;;
esac
""")
            for stub in ('sketchybar', 'borders'):
                (bin_dir / stub).write_text(f'#!/bin/sh\necho "{stub} $*" >> {log}\n')
            # defaults(1) for the menu bar setting, never the real one: the value lives in a file
            stub_dir, menu_bar = home / 'stubs', home / 'hide-menu-bar'
            stub_dir.mkdir()
            (stub_dir / 'defaults').write_text(f"""#!/bin/sh
case "$1" in
  read-type) [ -f {menu_bar} ] && echo "Type is boolean" || exit 1 ;;
  read) [ -f {menu_bar} ] && cat {menu_bar} || exit 1 ;;
  write) echo "defaults $*" >> {log}; case "$5" in TRUE|true|YES|1) echo 1 ;; *) echo 0 ;; esac > {menu_bar} ;;
esac
""")
            (stub_dir / 'osascript').write_text(f'#!/bin/sh\necho "osascript notify" >> {log}\n')  # the change notification
            swiftc = stub_dir / 'swiftc'  # "builds" its -o file; fails while the flag file is there
            swiftc.write_text(f'#!/bin/sh\n[ -e {home}/no-swiftc ] && exit 1\necho swiftc >> {log}\ntouch "$3"\n')
            for stub in [launchctl, bin_dir / 'sketchybar', bin_dir / 'borders', stub_dir / 'defaults', stub_dir / 'osascript',
                         swiftc]:
                stub.chmod(0o755)
            main = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
            probe = next(t for t in main if t.get('register') == '_desktop_bar_disabled')
            play = home / 'test.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars': {'ansible_facts': {'user_dir': str(home), 'user_uid': '501', 'system': 'Darwin',
                                           'processor_vcpus': 8},
                         'is_macos': True, '_desktop_launchctl': str(launchctl), '_desktop_defaults_path': str(stub_dir),
                         '_desktop_osascript': str(stub_dir / 'osascript'), '_desktop_swiftc': str(swiftc),
                         # what main.yml's stat registers once the packages chunk built SketchyBar
                         '_desktop_sketchybar_bin': {'stat': {'executable': True}}},
                # A public static import exposes the role defaults to the preceding probe, as in main.yml.
                'tasks': [probe, {'ansible.builtin.import_role': {'name': str(ROOT / 'roles/desktop'),
                                                                  'public': True, 'tasks_from': 'macos_bar'}}]}]))
            agents = home / '.local/share/laptop-setup/launchd'

            def run(*extra, failed=False):
                log.unlink(missing_ok=True)
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play),
                                         '-e', 'desktop_environment=aerospace', *extra], cwd=ROOT,
                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(120, TEST_TIMEOUT))
                self.assertEqual(result.returncode != 0, failed, result.stdout + result.stderr)
                return (log.read_text() if log.exists() else ''), int(re.findall(r'changed=(\d+)', result.stdout)[-1])

            bar = home / '.config/sketchybar'
            (bar / 'plugins').mkdir(parents=True)
            custom = ['sketchybarrc', 'plugins/status.sh', 'plugins/owner.sh', 'plugins/tokens.py']
            for name in custom:
                (bar / name).write_text('custom ' + name)
            (home / 'no-swiftc').touch()
            calls, _ = run()  # a failed build does not stop the bar
            for name in custom:
                with self.subTest(name=name):
                    path = bar / name
                    if name in ('plugins/owner.sh', 'plugins/tokens.py'):
                        self.assertEqual(path.read_text(), 'custom ' + name)
                    else:
                        self.assertIn('Ansible managed', path.read_text())
                        self.assertEqual([p.read_text() for p in bar.glob(name + '.*~')], ['custom ' + name])
            self.assertNotIn('swiftc', calls)
            self.assertIn('bootstrap', calls)
            (home / 'no-swiftc').unlink()
            for plist in agents.glob('*.plist'):
                (state / plist.stem).unlink(missing_ok=True)
                plist.unlink()
            menu_bar.unlink(missing_ok=True)
            calls, _ = run()
            self.assertIn('swiftc', calls)  # built on the next run
            for name in ('sketchybar', 'borders'):
                plist = agents / f'com.laptop-setup.{name}.plist'
                self.assertIn(f'<string>{bin_dir / name}</string>', plist.read_text())
                self.assertIn(f'launchctl bootstrap gui/501 {plist}', calls)
            self.assertIn('<string>active_color=0xff89b4fa</string>', (agents / 'com.laptop-setup.borders.plist').read_text())
            run('-e', 'desktop_bar_focused_ws_bg=#285577ff')  # sway's #RRGGBBAA: the alpha is dropped
            self.assertIn('<string>active_color=0xff285577</string>', (agents / 'com.laptop-setup.borders.plist').read_text())
            run()
            for name in ('sketchybarrc', 'plugins/status.sh', 'plugins/workspaces.sh', 'plugins/click.sh',
                         'plugins/memory.sh'):
                self.assertTrue(os.access(home / '.config/sketchybar' / name, os.X_OK), name)
            self.assertNotIn('sketchybar --reload', calls)  # a job that just started read the new config
            self.assertEqual(menu_bar.read_text().strip(), '1')  # the menu bar hides behind the built bar
            self.assertIn('osascript notify', calls)  # running apps hide it at once
            self.assertLess(calls.index('launchctl bootstrap gui/501'), calls.index('defaults write'))  # bar first
            calls, changed = run()
            self.assertEqual((changed, 'bootstrap' in calls, 'bootout' in calls), (0, False, False))

            (home / 'disabled').touch()
            calls, _ = run()
            self.assertIn('launchctl print-disabled gui/501', calls)
            self.assertEqual(menu_bar.read_text().strip(), '0')
            self.assertNotIn('bootstrap', calls)
            (home / 'disabled').unlink()
            run()
            self.assertEqual(menu_bar.read_text().strip(), '1')

            rc = home / '.config/sketchybar/sketchybarrc'
            rc.write_text(rc.read_text() + '# edited\n')
            calls, _ = run()
            self.assertIn('sketchybar --reload', calls)  # restored config reloaded, job left running
            self.assertNotIn('bootout', calls)

            calls, _ = run('-e', 'desktop_macos_borders=false')
            self.assertIn('launchctl bootout gui/501/com.laptop-setup.borders', calls)
            self.assertFalse((agents / 'com.laptop-setup.borders.plist').exists())
            self.assertTrue((agents / 'com.laptop-setup.sketchybar.plist').exists())

            (bin_dir / 'borders').unlink()  # packages chunk not applied yet: warn, no job that would crash-loop
            calls, _ = run()
            self.assertFalse((agents / 'com.laptop-setup.borders.plist').exists())
            self.assertNotIn('com.laptop-setup.borders', calls)

            # A turned-off bar's apply that fails later: the menu bar already shows again
            menu_bar.write_text('1\n')
            plist = agents / 'com.laptop-setup.sketchybar.plist'
            saved = plist.read_text()
            (bin_dir / 'borders').write_text('#!/bin/sh\n')
            (bin_dir / 'borders').chmod(0o755)
            real = launchctl.read_text()
            launchctl.write_text(real.replace('bootstrap) touch', 'bootstrap) exit 5; touch'))
            run('-e', 'desktop_macos_bar=false', failed=True)
            self.assertEqual(menu_bar.read_text().strip(), '0')
            launchctl.write_text(real)
            plist.write_text(saved)
            menu_bar.write_text('1\n')
            # The bar turned off: its job goes and the menu bar shows again; after that the setting is the user's
            calls, _ = run('-e', 'desktop_macos_bar=false')
            self.assertIn('launchctl bootout gui/501/com.laptop-setup.sketchybar', calls)
            self.assertFalse((agents / 'com.laptop-setup.sketchybar.plist').exists())
            self.assertEqual(menu_bar.read_text().strip(), '0')
            self.assertIn('osascript notify', calls)
            menu_bar.write_text('1\n')  # hidden by hand in System Settings
            calls, changed = run('-e', 'desktop_macos_bar=false')
            self.assertEqual((changed, 'defaults' in calls), (0, False))
            self.assertEqual(menu_bar.read_text().strip(), '1')

    def test_agent_layout_daemon_runs_as_a_launch_agent_and_stops_when_turned_off(self):
        """macos_layout.yml with a stub launchctl: load once, stay unchanged, restart for a changed script or config
        without rewriting the plist, and unload and remove the job when the daemon is off."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            state, log, launchctl = home / 'loaded', home / 'calls', home / 'launchctl'
            state.mkdir()
            (home / '.local/bin').mkdir(parents=True)
            (home / '.local/bin/agent-layout').write_text('#!/bin/sh\n')
            (home / '.local/bin/agent-layout').chmod(0o755)
            launchctl.write_text(f"""#!/bin/sh
echo "launchctl $*" >> {log}
case "$1" in
  print) case "$2" in gui/*/*) [ -f "{state}/${{2##*/}}" ] ;; *) exit 0 ;; esac ;;
  bootstrap) touch "{state}/$(basename "$3" .plist)" ;;
  bootout) [ -f "{state}/${{2##*/}}" ] || exit 113
           [ ! -e "{home}/fail-once" ] || exit 5
           rm "{state}/${{2##*/}}" ;;
esac
""")
            launchctl.chmod(0o755)
            defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
            play = home / 'test.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars': {'ansible_facts': {'user_dir': str(home), 'user_uid': '501', 'system': 'Darwin'},
                         'is_macos': True, '_desktop_launchctl': str(launchctl)},
                'tasks': [{'ansible.builtin.include_role': {'name': str(ROOT / 'roles/desktop'),
                                                            'tasks_from': 'macos_layout'}}]}]))
            plist = home / '.local/share/laptop-setup/launchd/com.laptop-setup.agent-layout.plist'
            self.assertTrue(defaults['desktop_agent_layout_defaults']['open_started'])

            def run(failed=False, **extra):
                log.unlink(missing_ok=True)
                variables = {'desktop_environment': 'aerospace', 'desktop_terminal': 'ghostty', **extra}
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play),
                                         '-e', json.dumps(variables)], cwd=ROOT,
                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(120, TEST_TIMEOUT))
                if failed:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    return
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return (log.read_text() if log.exists() else ''), int(re.findall(r'changed=(\d+)', result.stdout)[-1])

            calls, _ = run()
            self.assertIn(f'<string>{home}/.local/bin/agent-layout</string>\n    <string>daemon</string>', plist.read_text())
            self.assertIn(f'launchctl bootstrap gui/501 {plist}', calls)
            self.assertNotIn('kickstart', calls)
            calls, changed = run()
            self.assertEqual((changed, 'bootstrap' in calls, 'kickstart' in calls), (0, False, False))
            calls, _ = run(_desktop_agent_layout_script={'changed': True})
            self.assertIn('launchctl kickstart -k gui/501/com.laptop-setup.agent-layout', calls)
            self.assertNotIn('bootstrap', calls)
            loaded = state / plist.stem
            (home / 'fail-once').touch()
            run(failed=True, desktop_agent_layout_enabled=False)
            self.assertTrue(loaded.exists())
            self.assertFalse(plist.exists())
            (home / 'fail-once').unlink()
            run(desktop_agent_layout_enabled=False)
            self.assertFalse(loaded.exists())
            self.assertEqual(run(desktop_agent_layout_enabled=False)[1], 0)

            for off in ({'desktop_agent_layout': {'open_started': False}}, {'desktop_agent_layout_enabled': False},
                        {'desktop_terminal': 'terminal'}):
                with self.subTest(off=off):
                    run()
                    calls, _ = run(**off)
                    self.assertIn('launchctl bootout gui/501/com.laptop-setup.agent-layout', calls)
                    self.assertFalse(plist.exists())

    def test_source_builds_skip_the_pinned_version_and_plan_a_pending_one(self):
        """install_macos_source_build.yml without the network: an installed pinned version is left alone, check mode
        reports a missing or older one as a change without downloading, and a malformed entry stops the run."""
        defaults = yaml.safe_load((ROOT / 'roles/packages/defaults/main.yml').read_text())
        entry = next(e for e in defaults['packages_macos_source_builds'] if e['name'] == 'borders')
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / '.local/bin').mkdir(parents=True)
            binary = home / '.local/bin/borders'
            play = home / 'test.yml'

            def run(build, *extra, rc=0):
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                    'vars': {'ansible_facts': {'user_dir': str(home), 'user_uid': '4294967294'},
                             'desktop_macos_agent_prefix': 'com.laptop-setup'},
                    'tasks': [{'ansible.builtin.include_tasks': str(ROOT / 'roles/packages/tasks/install_macos_source_build.yml'),
                               'vars': {'_src_build': build}}]}]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play), *extra], cwd=ROOT,
                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
                self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
                return result.stdout

            binary.write_text(f'#!/bin/sh\necho borders-v{entry["version"]}\n')
            binary.chmod(0o755)
            out = run(entry)
            self.assertEqual(re.findall(r'changed=(\d+)', out)[-1], '0')
            self.assertNotIn('Download source tarball', out.split('PLAY RECAP')[0].replace('skipping', ''))
            binary.write_text('#!/bin/sh\necho borders-v0.0.1\n')  # a version bump is pending
            out = run(entry, '--check')
            self.assertIn('would be downloaded and built', out)
            self.assertEqual(re.findall(r'changed=(\d+)', out)[-1], '1')
            self.assertEqual(binary.read_text(), '#!/bin/sh\necho borders-v0.0.1\n')  # check mode changed nothing
            binary.write_text(f'#!/bin/sh\necho borders-v{entry["version"]}\nexit 1\n')  # matching output but rc != 0
            out = run(entry, '--check')
            self.assertIn('would be downloaded and built', out)
            self.assertEqual(re.findall(r'changed=(\d+)', out)[-1], '1')
            for bad in [{'sha256': 'abc'}, {'repo': 'a/b; rm -rf ~'}, {'version': '1.9'}]:
                with self.subTest(bad=bad):
                    run({**entry, **bad}, '--check', rc=2)

        # The toggle is checked in packages/tasks/main.yml before the include reads it: a wrong toggle that is false
        # (profile is "work") would otherwise skip the build without a word
        tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/main.yml').read_text())
        assert_task = next(t for t in tasks if t.get('name') == 'Validate the source build toggles (macOS)')
        check = {k: v for k, v in assert_task.items() if k != 'when'}
        for builds, ok in [(defaults['packages_macos_source_builds'], True),
                           ([{**entry, 'toggle': 'profile'}], False), ([{k: v for k, v in entry.items() if k != 'toggle'}], False)]:
            with self.subTest(builds=builds), tempfile.TemporaryDirectory() as directory:
                play = Path(directory) / 'test.yml'
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                                 'vars': {'packages_macos_source_builds': builds}, 'tasks': [check]}]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
                self.assertEqual(result.returncode == 0, ok, result.stdout)

    def test_aerospace_legacy_cli_cleanup_only_removes_our_legacy_install(self):
        """Legacy /usr/local/bin/aerospace cleanup must keep directories, symlinks, user files and unrelated binaries,
        and remove only a root-owned regular executable identifying as the AeroSpace CLI."""
        brew = yaml.safe_load((ROOT / 'roles/packages/tasks/install_brew.yml').read_text())
        aerospace = next(t for t in brew if str(t.get('name', '')).startswith('AeroSpace window manager'))
        install = next(t for t in aerospace['block'] if str(t.get('name', '')).startswith('AeroSpace present at'))
        tasks = install['block']
        start = next(i for i, t in enumerate(tasks) if t.get('name') == 'Check for the CLI an earlier run put in /usr/local/bin')
        end = next(i for i, t in enumerate(tasks) if str(t.get('name', '')).startswith('Ensure ~/.local/bin exists'))
        cleanup = tasks[start:end]

        def run_cleanup(legacy_path, extra_vars=None, skip_stat=False):
            picked = copy.deepcopy(cleanup[1:] if skip_stat else cleanup)
            rendered = yaml.safe_load(yaml.safe_dump(picked).replace('/usr/local/bin/aerospace', str(legacy_path)))
            for t in rendered:
                t.pop('become', None)
            with tempfile.TemporaryDirectory() as d:
                play = Path(d) / 'play.yml'
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                                                 'vars': extra_vars or {}, 'tasks': rendered}]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                                        env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                                        capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout

        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            with self.subTest('directory is kept'):
                legacy = base / 'dir-aerospace'
                legacy.mkdir()
                (legacy / 'keep').write_text('data')
                out = run_cleanup(legacy)
                self.assertTrue((legacy / 'keep').exists())
                self.assertIn(str(legacy), out)
            with self.subTest('symlink is kept'):
                target = base / 'brew-aerospace'
                target.write_text('#!/bin/sh\necho "aerospace CLI client version: 0.19.0 abc"\n')
                target.chmod(0o755)
                legacy = base / 'link-aerospace'
                legacy.symlink_to(target)
                out = run_cleanup(legacy)
                self.assertTrue(legacy.is_symlink())
                self.assertIn(str(legacy), out)
            with self.subTest('user-owned regular file is kept'):
                legacy = base / 'user-aerospace'
                legacy.write_text('#!/bin/sh\necho "aerospace CLI client version: 0.19.0 abc"\n')
                legacy.chmod(0o755)
                out = run_cleanup(legacy)
                self.assertTrue(legacy.exists())
                self.assertIn(str(legacy), out)
            root_stat = {'stat': {'exists': True, 'isreg': True, 'islnk': False, 'uid': 0, 'executable': True}}
            with self.subTest('root-owned unrelated binary is kept'):
                legacy = base / 'other-root-aerospace'
                legacy.write_text('#!/bin/sh\necho "other tool 1.0"\n')
                legacy.chmod(0o755)
                out = run_cleanup(legacy, extra_vars={'_aerospace_legacy_cli': root_stat}, skip_stat=True)
                self.assertTrue(legacy.exists())
                self.assertIn(str(legacy), out)
            with self.subTest('root-owned AeroSpace CLI is removed'):
                legacy = base / 'our-legacy-aerospace'
                legacy.write_text('#!/bin/sh\necho "aerospace CLI client version: 0.19.0 abc"\n')
                legacy.chmod(0o755)
                run_cleanup(legacy, extra_vars={'_aerospace_legacy_cli': root_stat}, skip_stat=True)
                self.assertFalse(legacy.exists())

    def test_firewall_enabled_and_disabled_output_formats(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        task = next(task for task in production if task['name'] == 'Enable macOS firewall settings')
        condition = task['when'][1]
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        setting = next(item for item in defaults['desktop_macos_firewall_settings'] if item['name'] == 'stealth')
        cases = [('Stealth Mode = 1', False), ('Stealth mode enabled', False),
                 ('Firewall stealth mode is on', False), ('Stealth mode disabled', True),
                 ('Stealth mode not enabled', True), ('Stealth Mode = 0', True)]
        tasks = [{'ansible.builtin.assert': {'that': f'({condition}) == {str(enable).lower()}'},
                  'vars': {'item': setting, 'ansible_loop': {'index0': 0},
                           '_fw_check_results': {'results': [{'stdout': output}]}}} for output, enable in cases]
        with tempfile.TemporaryDirectory() as directory:
            play = Path(directory) / 'test.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'tasks': tasks}]))
            result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ghostty_config_matches_alacritty_and_is_idempotent(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        tasks = copy.deepcopy(next(task['block'] for task in production if task['name'] == 'Deploy Ghostty configuration (macOS)'))
        for task in tasks:
            if 'ansible.builtin.template' in task:
                task['ansible.builtin.template']['src'] = str(ROOT / 'roles/desktop/templates/ghostty.config.j2')
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            play = home / 'test.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars_files': [str(ROOT / 'roles/desktop/defaults/main.yml')],
                'vars': {'ansible_facts': {'user_dir': str(home), 'system': 'Darwin'}}, 'tasks': tasks}]))
            def run():
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout
            run()
            lines = (home / '.config/ghostty/config').read_text().splitlines()
            settings = [line.split(' = ', 1) for line in lines if line and not line.startswith('#')]
            self.assertTrue(all(len(pair) == 2 for pair in settings), lines)
            values = dict(settings)
            self.assertEqual(values['font-family'], defaults['desktop_alacritty_font_family'])
            self.assertEqual(values['background'], defaults['desktop_alacritty_color_bg'])
            self.assertEqual(values['clipboard-read'], 'deny')  # Alacritty osc52 = OnlyCopy
            self.assertEqual(values['term'], 'xterm-256color')
            # a notification from a program in the terminal makes macOS ask the owner (docs/macos-prompts.md)
            self.assertEqual(values['desktop-notifications'], 'false')
            self.assertIn('no-attention', values['bell-features'].split(','))  # a bell badges the Dock icon
            self.assertNotIn('notify-on-command-finish', values)
            palette = [value for key, value in settings if key == 'palette']
            self.assertEqual([entry.split('=')[0] for entry in palette], [str(n) for n in range(16)])
            self.assertTrue(all(re.fullmatch(r'\d+=#[0-9a-f]{6}', entry) for entry in palette), palette)
            self.assertEqual(re.findall(r'changed=(\d+)', run())[-1], '0')

    def test_macos_defaults_are_user_space_and_restart_their_service(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        task = next(task for task in production if task['name'] == 'Set macOS defaults')
        self.assertNotIn('become', task)
        self.assertEqual(task['register'], '_desktop_macos_defaults')  # the restart below reads it
        self.assertIs(task['community.general.osx_defaults']['check_type'], False)
        self.assertIn('item.manage', task['when'])
        restart = next(task for task in production if task['name'] == 'Restart macOS UI services whose defaults changed')
        self.assertNotIn('become', restart)
        restarted = {domain for item in restart['loop'] for domain in item['domains']}
        keys = set()
        for item in defaults['desktop_macos_defaults']:
            self.assertIn(item['type'], {'bool', 'int', 'float', 'string'}, item)
            self.assertNotIn((item['domain'], item['key']), keys, 'duplicate default')
            keys.add((item['domain'], item['key']))
        self.assertIn(('NSGlobalDomain', 'ApplePressAndHoldEnabled'), keys)
        for domain in ('com.apple.dock', 'com.apple.screencapture'):
            self.assertIn(domain, {domain for domain, _ in keys})
            self.assertIn(domain, restarted)
        condition = restart['when'][2]
        results = {'results': [{'changed': True, 'item': {'domain': 'com.apple.dock'}},
                               {'changed': False, 'item': {'domain': 'com.apple.screencapture'}}]}
        cases = [({'service': 'Dock', 'domains': ['com.apple.dock']}, True),
                 ({'service': 'SystemUIServer', 'domains': ['com.apple.screencapture']}, False)]
        tasks = [{'ansible.builtin.assert': {'that': f'({condition}) == {str(want).lower()}'},
                  'vars': {'item': item, '_desktop_macos_defaults': results}} for item, want in cases]
        with tempfile.TemporaryDirectory() as directory:
            play = Path(directory) / 'test.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'tasks': tasks}]))
            result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                                    capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_desktop_macs_stay_on_and_unlocked_and_laptops_keep_the_idle_lock(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        by_name = {task['name']: task for task in production if 'name' in task}
        probe = by_name['Read the Mac model name (macOS)']
        self.assertIn('-detailLevel', probe['ansible.builtin.command']['argv'])  # no serial number in the output
        self.assertIs(probe['check_mode'], False)
        self.assertIs(probe['failed_when'], False)  # a failed probe means a laptop, never a failed run
        self.assertIn('| lower', probe['when'])  # auto, Auto and AUTO all probe
        validate = dict(by_name['Validate desktop_macos_stay_unlocked (macOS)'], when='true')
        decide = dict(by_name['Decide whether this Mac stays on and unlocked (macOS)'], when='true')
        power = by_name['Apply macOS power settings (display sleep; desktop and always-on when enabled)']
        idle = next(item for item in defaults['desktop_macos_defaults'] if item['key'] == 'idleTime')
        bare = lambda template: template.strip().removeprefix('{{').removesuffix('}}')  # noqa: E731
        profiler = '{}:\n\n    Hardware Overview:\n\n      Model Name: {}\n      Model Identifier: Mac14,3\n'
        laptop = {'displaysleep': 65}
        desktop = {'displaysleep': 0, 'sleep': 0}
        # (setting, model name, always_on, unlocked, pmset loop)
        cases = [('auto', 'Mac mini', False, True, desktop),
                 ('auto', 'Mac Studio', False, True, desktop),
                 ('auto', 'iMac', False, True, desktop),
                 ('auto', 'MacBook Pro', False, False, laptop),
                 ('auto', 'MacBook Air', True, False, dict(laptop, **defaults['desktop_macos_always_on_pmset'])),
                 ('auto', 'Apple Virtual Machine 1', False, False, laptop),
                 ('auto', None, False, False, laptop),  # probe failed
                 (False, 'Mac mini', False, False, laptop),
                 (True, 'MacBook Pro', False, True, desktop),
                 ('auto', 'Mac mini', True, True, dict(defaults['desktop_macos_always_on_pmset'], displaysleep=0))]
        tasks = [dict(validate, vars={'desktop_macos_stay_unlocked': value})
                 for value in ('auto', 'AUTO', True, False, 'yes', 'off', 1, 0)]
        for setting, model, always_on, unlocked, pmset in cases:
            hardware = {'stdout': profiler.format('Hardware', model)} if model else {'stdout': '', 'rc': 1}
            case = {'desktop_macos_stay_unlocked': setting, '_desktop_macos_hardware': hardware,
                    'desktop_macos_always_on': always_on}
            tasks.append(dict(decide, vars=dict(decide['vars'], **case)))
            tasks.append({'ansible.builtin.assert': {'that': [
                f'desktop_macos_unlocked | bool == {unlocked}',
                f'({bare(power["loop"])}) | items2dict == {pmset}',
                f'({bare(idle["value"])}) | int == {0 if unlocked else defaults["desktop_wm_idle_lock_timeout"]}']},
                'vars': case})
        def play(tasks):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'test.yml'
                path.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                    'vars_files': [str(ROOT / 'roles/desktop/defaults/main.yml')], 'tasks': tasks}]))
                return subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(path)], cwd=ROOT,
                    env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                    capture_output=True, text=True, timeout=max(60, TEST_TIMEOUT))
        result = play(tasks)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = play([dict(validate, vars={'desktop_macos_stay_unlocked': 'atuo'})])  # a typo stops the run
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('must be auto, true or false, not atuo', result.stdout)


    def test_terminal_app_closes_the_window_when_the_shell_exits(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        tasks = [t for t in production if t.get('name') in ('Set what Terminal.app does when the shell exits (macOS)',
                                                           'Warn about Terminal.app profiles not saved yet (macOS)')]
        self.assertEqual(len(tasks), 2)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            store = home / 'terminal.plist'
            stub = home / 'defaults'  # export prints the stored domain, import replaces it, as /usr/bin/defaults does
            stub.write_text('#!/bin/sh\ncase $1 in export) cat "$STORE";; import) cat > "$STORE";; *) exit 2;; esac\n')
            stub.chmod(0o755)
            store.write_bytes(plistlib.dumps({
                'Default Window Settings': 'Clear Dark', 'Startup Window Settings': 'Pro', 'Other': True,
                'Window Settings': {'Clear Dark': {'name': 'Clear Dark', 'Font': b'\x00archived'},
                                    'Pro': {'shellExitAction': 2}, 'Grass': {'shellExitAction': 2}}}))
            play = home / 'test.yml'

            def run(*extra, action=0):
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': True, 'vars': {
                    'role_path': str(ROOT / 'roles/desktop'), 'is_macos': True,
                    'desktop_macos_terminal_shell_exit_action': action},
                    'tasks': tasks}]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play), *extra], cwd=ROOT,
                                        env=dict(os.environ, LAPTOP_SETUP_DEFAULTS=str(stub), STORE=str(store),
                                                 ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                                        capture_output=True, text=True, timeout=max(120, TEST_TIMEOUT))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return re.findall(r'changed=(\d+)', result.stdout)[-1], result.stdout

            before = store.read_bytes()
            self.assertEqual(run('--check')[0], '1')
            self.assertEqual(store.read_bytes(), before)  # a dry run writes nothing
            self.assertEqual(run()[0], '1')
            prefs = plistlib.loads(store.read_bytes())
            self.assertEqual(prefs['Window Settings']['Clear Dark'],
                             {'name': 'Clear Dark', 'Font': b'\x00archived', 'shellExitAction': 0})  # data kept
            self.assertEqual(prefs['Window Settings']['Pro'], {'shellExitAction': 0})
            self.assertEqual(prefs['Window Settings']['Grass'], {'shellExitAction': 2})  # not default or startup
            self.assertTrue(prefs['Other'])
            self.assertEqual(run()[0], '0')
            prefs['Startup Window Settings'] = 'Homebrew'  # built in, never saved: reported, not created
            store.write_bytes(plistlib.dumps(prefs))
            changed, out = run()
            self.assertEqual(changed, '0')
            self.assertIn('Terminal.app has not saved profile(s) Homebrew', out)
            self.assertNotIn('Homebrew', plistlib.loads(store.read_bytes())['Window Settings'])
            run(action='')  # '' leaves Terminal alone
            self.assertEqual(plistlib.loads(store.read_bytes()), prefs)


    def test_macos_updates_are_set(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        task = next(t for t in production if t.get('name') == 'Set macOS automatic updates')
        task = {k: v for k, v in task.items() if k not in ('become', 'tags')}  # no sudo here: a stub defaults(1)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            # stores each value as a file named after its domain and key, and reads it back as defaults(1) prints it
            (home / 'defaults').write_text(
                '#!/bin/sh\nf="$STORE/$(echo "$2" | tr / _).$3"\ncase $1 in\n'
                '  read-type) [ -f "$f" ] && echo "Type is boolean" || exit 1 ;;\n'
                '  read) [ -f "$f" ] && cat "$f" || exit 1 ;;\n'
                '  write) case $5 in TRUE|true|YES|1) echo 1 ;; *) echo 0 ;; esac > "$f" ;;\n'
                '  *) exit 2 ;;\nesac\n')
            (home / 'defaults').chmod(0o755)
            store = home / 'store'
            store.mkdir()
            (store / '_Library_Preferences_com.apple.SoftwareUpdate.AutomaticDownload').write_text('1\n')  # already on
            play = home / 'test.yml'

            def run(enabled=True):
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                    'vars_files': [str(ROOT / 'roles/desktop/defaults/main.yml')],
                    'tasks': [dict(task, vars={'is_macos': True, '_desktop_defaults_path': str(home),  # task vars win
                                               'desktop_macos_auto_updates': enabled})]}]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                                        env=dict(os.environ, STORE=str(store),
                                                 ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                                        capture_output=True, text=True, timeout=max(120, TEST_TIMEOUT))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout.count('changed: [localhost] => (item=')  # loop items, not tasks
            self.assertEqual(run(enabled=False), 0)
            self.assertEqual(len(list(store.iterdir())), 1)  # off: System Settings' choices left alone
            self.assertEqual(run(), 5)  # all but the one already as wanted
            on = {p.name: p.read_text().strip() for p in store.iterdir()}
            self.assertEqual(sorted(on), sorted(f"{i['domain'].replace('/', '_')}.{i['key']}" for i in
                             yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())[
                                 'desktop_macos_update_settings']))
            self.assertEqual({k.rsplit('.', 1)[1]: v for k, v in on.items() if v != '1'},
                             {'AutomaticallyInstallMacOSUpdates': '0'})  # never restarts by itself
            self.assertEqual(run(), 0)

    def test_macos_hostname_is_set_only_when_unset_or_local(self):
        production = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        names = ('Check the configured macOS host name', 'Read the macOS host names', 'Set the macOS HostName')
        tasks = [next(t for t in production if t.get('name') == n) for n in names]
        self.assertEqual((tasks[2]['become'], tasks[2]['tags']), (True, ['become']))
        tasks = [{k: v for k, v in t.items() if k not in ('become', 'tags')} for t in tasks]  # no sudo: a stub scutil
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            name = home / 'stored-name'
            (home / 'scutil').write_text(
                '#!/bin/sh\ncase "$1 $2" in\n  "--get LocalHostName") echo Own-Mac ;;\n'
                '  "--get HostName") [ -f "$STORE" ] && cat "$STORE" || exit 1 ;;\n'
                '  "--set HostName") echo "$3" > "$STORE" ;;\n  *) exit 2 ;;\nesac\n')
            (home / 'scutil').chmod(0o755)
            play = home / 'test.yml'
            for task in tasks[1:]:  # the role names /usr/sbin/scutil: run the stub instead
                argv = task['ansible.builtin.command']['argv']
                self.assertEqual(argv[0], '/usr/sbin/scutil')
                task['ansible.builtin.command'] = {'argv': [str(home / 'scutil'), *argv[1:]]}

            def run(before, configured=''):
                name.unlink(missing_ok=True)
                if before:
                    name.write_text(before + '\n')
                variables = {'is_macos': True, 'desktop_macos_hostname': configured}
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': variables,
                                                 'tasks': tasks}]))
                result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)], cwd=ROOT,
                                        env=dict(os.environ, STORE=str(name),
                                                 ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                                        capture_output=True, text=True, timeout=max(120, TEST_TIMEOUT))
                return result.returncode, name.read_text().strip() if name.exists() else ''

            for before, configured, after in (('', '', 'Own-Mac'), ('', None, 'Own-Mac'), ('mini.LOCAL', '', 'Own-Mac'),
                                              ('chosen.example', '', 'chosen.example'),
                                              ('chosen.example', 'studio', 'studio')):
                with self.subTest(before=before, configured=configured):
                    self.assertEqual(run(before, configured), (0, after))
            code, after = run('chosen.example', 'mini.local')
            self.assertNotEqual(code, 0)
            self.assertEqual(after, 'chosen.example')


if __name__ == '__main__':
    unittest.main()
