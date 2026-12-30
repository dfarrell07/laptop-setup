#!/usr/bin/env python3
"""claude-skills marketplace refresh (roles/claude/files/claude-marketplace-refresh, roles/claude/tasks/marketplace_refresh.yml,
docs/auto-updates.md): the real script against a fake `claude` and a fake `git` on PATH, the timer and LaunchAgent that run
it every 30 minutes, and the places that wire them."""
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/claude-marketplace-refresh'
TASKS = ROOT / 'roles/claude/tasks/marketplace_refresh.yml'
ANSIBLE = ROOT / '.venv/bin/ansible'
DEFAULTS = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
BASH = shutil.which('bash')
CLONE = 'plugins/marketplaces/claude-skills'

# FAIL_MKT and FAIL_PLUGIN list the homes (by folder name) whose marketplace update and plugin update fail, FAIL_GIT those
# whose git pull fails
FAKE_CLAUDE = """#!/bin/sh
h=${CLAUDE_CONFIG_DIR##*/}
echo "$h claude $* prompt=$GIT_TERMINAL_PROMPT" >> "$FAKE_LOG"
ssh -T git@github.com >/dev/null 2>&1
echo "$h ssh=$? proto=$GIT_ALLOW_PROTOCOL agent=${SSH_AUTH_SOCK:-none}" >> "$FAKE_LOG.ssh"
case "$1 $2" in
  "plugin marketplace") case " $FAIL_MKT " in *" $h "*) echo "marketplace down" >&2; exit 1;; esac;;
  "plugin update") case " $FAIL_PLUGIN " in *" $h "*) echo "plugin broken" >&2; exit 1;; esac;;
esac
exit 0
"""
FAKE_GIT = """#!/bin/sh
clone=$2
h=${clone%/CLONE_PATH}
h=${h##*/}
echo "$h git $* prompt=$GIT_TERMINAL_PROMPT" >> "$FAKE_LOG"
case " $FAIL_GIT " in *" $h "*) echo "fatal: unable to access" >&2; exit 1;; esac
exit 0
""".replace('CLONE_PATH', CLONE)


class Env:
    """A scratch tree of Claude homes with a fake claude and git first on PATH."""

    def __init__(self, test, clones=('a', 'b'), bare=('c',), claude=True):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.bin = base / 'bin'
        self.bin.mkdir()
        self.log = base / 'log'
        self.homes = {}
        for name in (*clones, *bare):
            home = base / name
            home.mkdir()
            self.homes[name] = home
        for name in clones:
            (self.homes[name] / CLONE / '.git').mkdir(parents=True)
        if claude:
            self.fake('claude', FAKE_CLAUDE)
        self.fake('git', FAKE_GIT)

    def fake(self, name, text, where=None):
        path = (where or self.bin) / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def run(self, *homes, path=None, **env):
        names = homes or tuple(self.homes)
        paths = [str(self.homes[n]) if n in self.homes else n for n in names]
        # no real claude on PATH: /usr/bin and /bin hold bash and the coreutils only
        path = path or f'{self.bin}:/usr/bin:/bin'
        result = subprocess.run([BASH, str(SCRIPT), *paths], capture_output=True, text=True, timeout=60,
                                env={'PATH': path, 'HOME': self.tmp.name, 'TMPDIR': self.tmp.name,
                                     'FAKE_LOG': str(self.log), **env})
        return result

    def lock(self):
        return Path(self.tmp.name) / '.local/state/laptop-setup/claude-marketplace-refresh.lock'

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


class ScriptTests(unittest.TestCase):
    def test_ssh_never_reaches_a_real_ssh_so_no_key_waits_for_a_touch(self):
        env = Env(self, clones=('a',), bare=())
        env.fake('ssh', '#!/bin/sh\necho real >> "$FAKE_LOG.ssh"\nexit 0\n')  # a real ssh would log and succeed
        result = env.run('a', SSH_AUTH_SOCK='/run/agent.sock')
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = Path(f'{env.log}.ssh').read_text().splitlines()
        self.assertIn('a ssh=255 proto=https agent=none', seen)
        self.assertNotIn('real', seen)
        self.assertEqual([], [p.name for p in Path(env.tmp.name).glob('claude-marketplace-refresh-ssh.*')])  # cleaned up

    def test_refreshes_each_home_with_a_clone_and_skips_the_others(self):
        env = Env(self)
        result = env.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f'{env.homes["a"]}: refreshed', f'{env.homes["b"]}: refreshed'])
        self.assertEqual(result.stderr, '')
        self.assertEqual(env.calls(), [
            'a claude plugin marketplace update claude-skills prompt=0',
            'a claude plugin update -s user claude-skills@claude-skills prompt=0',
            'b claude plugin marketplace update claude-skills prompt=0',
            'b claude plugin update -s user claude-skills@claude-skills prompt=0'])  # no git, no call for home c

    def test_a_failed_marketplace_update_falls_back_to_a_fast_forward_of_the_clone(self):
        env = Env(self)
        result = env.run(FAIL_MKT='a')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f'{env.homes["a"]}: refreshed', f'{env.homes["b"]}: refreshed'])
        self.assertEqual(env.calls()[:3], [
            'a claude plugin marketplace update claude-skills prompt=0',
            f'a git -C {env.homes["a"]}/{CLONE} pull --ff-only -q prompt=0',
            'a claude plugin update -s user claude-skills@claude-skills prompt=0'])
        self.assertEqual(len(env.calls()), 5)

    def test_one_failing_home_is_reported_and_the_others_still_run(self):
        env = Env(self, clones=('a', 'b', 'd'), bare=())
        for broken, env_name in (('b', 'FAIL_PLUGIN'), ('b', 'FAIL_MKT')):
            env.log.unlink(missing_ok=True)
            variables = {env_name: broken}
            if env_name == 'FAIL_MKT':
                variables['FAIL_GIT'] = 'b'  # the fallback fails too
            result = env.run(**variables)
            self.assertEqual(result.returncode, 0, result.stderr)  # not every home failed
            self.assertEqual(result.stdout.splitlines(), [f'{env.homes["a"]}: refreshed', f'{env.homes["b"]}: failed',
                                                          f'{env.homes["d"]}: refreshed'], env_name)
            self.assertIn(f'{env.homes["b"]}: ', result.stderr)
            self.assertRegex(result.stderr, r'plugin broken|marketplace down|unable to access')
            self.assertIn('d claude plugin update -s user claude-skills@claude-skills prompt=0', env.calls())

    def test_exit_status_is_one_only_when_every_home_with_a_clone_failed(self):
        env = Env(self)
        result = env.run(FAIL_PLUGIN='a b')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines(), [f'{env.homes["a"]}: failed', f'{env.homes["b"]}: failed'])
        self.assertEqual(result.stderr.count('plugin broken'), 2)

    def test_no_clone_anywhere_is_a_quiet_success_and_no_homes_is_a_usage_error(self):
        env = Env(self, clones=(), bare=('a', 'b'))
        result = env.run()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        self.assertEqual(env.calls(), [])
        none = subprocess.run([BASH, str(SCRIPT)], capture_output=True, text=True, timeout=60)
        self.assertEqual(none.returncode, 2)
        self.assertIn('usage: claude-marketplace-refresh HOME...', none.stderr)

    def test_a_relative_home_is_skipped(self):
        env = Env(self)
        result = subprocess.run([BASH, str(SCRIPT), 'a'], capture_output=True, text=True, timeout=60, cwd=env.tmp.name,
                                env={'PATH': f'{env.bin}:/usr/bin:/bin', 'HOME': env.tmp.name, 'TMPDIR': env.tmp.name, 'FAKE_LOG': str(env.log)})
        self.assertEqual((result.returncode, result.stdout), (0, ''))
        self.assertEqual(env.calls(), [])

    def test_a_second_run_skips_while_the_lock_is_held_and_the_lock_is_released_after_a_run(self):
        env = Env(self)
        env.lock().mkdir(parents=True)
        result = env.run()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        self.assertEqual(env.calls(), [])
        env.lock().rmdir()
        self.assertEqual(env.run().returncode, 0)
        self.assertEqual(len(env.calls()), 4)
        self.assertFalse(env.lock().exists())  # released on exit

    def test_different_temporary_directories_share_the_same_home_lock(self):
        env = Env(self)
        env.lock().mkdir(parents=True)
        other = Path(env.tmp.name) / 'other-tmp'
        other.mkdir()
        result = env.run(TMPDIR=str(other))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        self.assertEqual(env.calls(), [])

    def test_a_lock_left_by_a_killed_run_is_taken_over_after_30_minutes(self):
        env = Env(self)
        env.lock().mkdir(parents=True)
        old = time.time() - 31 * 60
        os.utime(env.lock(), (old, old))
        result = env.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(env.calls()), 4)
        self.assertFalse(env.lock().exists())

    def test_claude_bin_wins_over_path_and_a_missing_claude_fails_the_homes(self):
        env = Env(self, claude=False)
        result = env.run()  # no claude on PATH at all
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines(), [f'{env.homes["a"]}: failed', f'{env.homes["b"]}: failed'])
        self.assertIn('claude not found', result.stderr)
        self.assertEqual(env.calls(), [])
        elsewhere = Path(env.tmp.name) / 'elsewhere'
        elsewhere.mkdir()
        stub = env.fake('claude-custom', FAKE_CLAUDE, elsewhere)
        result = env.run(CLAUDE_BIN=str(stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(env.calls()), 4)

    def test_a_hung_call_is_limited_by_timeout_else_perl_else_not_at_all(self):
        # macOS ships no timeout: the script falls back to perl's alarm, and with neither it still refreshes (unlimited).
        # A PATH of only the tools the script itself uses, so which limiter exists is the test's choice.
        env = Env(self, clones=('a',), bare=())
        tools = Path(env.tmp.name) / 'tools'
        tools.mkdir()
        for name in ('mkdir', 'rmdir', 'rm', 'find', 'mktemp', 'chmod', 'id'):
            (tools / name).symlink_to(shutil.which(name))
        # a fake limiter logs itself, then runs the command after its own arguments (timeout -k 10 60, perl -e CODE 60: three each)
        wrapper = '#!/bin/sh\necho "$0 limiter $*" >> "$FAKE_LOG.limiter"\nshift %d\nexec "$@"\n'
        path = f'{env.bin}:{tools}'
        result = env.run(path=path)  # neither
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f'{env.homes["a"]}: refreshed'])
        self.assertEqual(len(env.calls()), 2)  # marketplace update and plugin update
        self.assertFalse(Path(f'{env.log}.limiter').exists())
        env.fake('perl', wrapper % 3, tools)
        result = env.run(path=path)  # perl only
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(env.calls()), 4)
        perl = Path(f'{env.log}.limiter').read_text().splitlines()
        self.assertEqual(len(perl), 2)
        for line in perl:  # perl -e CODE 60 CMD...
            self.assertRegex(line, r'perl limiter -e .*alarm.* 60 ')
        env.fake('timeout', wrapper % 3, tools)
        Path(f'{env.log}.limiter').unlink()
        result = env.run(path=path)  # both: timeout wins
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(env.calls()), 6)
        limiter = Path(f'{env.log}.limiter').read_text()
        self.assertEqual(limiter.count('timeout limiter -k 10 60 '), 2)
        self.assertNotIn('perl limiter', limiter)

    def test_a_git_prompt_is_never_allowed_whatever_the_caller_sets(self):
        env = Env(self)
        env.run(GIT_TERMINAL_PROMPT='1')
        self.assertTrue(env.calls() and all(line.endswith('prompt=0') for line in env.calls()))

    def test_script_reads_no_credential_files_and_hardcodes_no_path(self):
        text = SCRIPT.read_text()
        self.assertTrue(text.startswith('#!/bin/bash\n'))
        code = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))
        for banned in ('/home/', '/Users/', '.local/bin', '.credentials', '.claude.json', 'token', 'secret', '/usr/local/bin'):
            self.assertNotIn(banned, code)
        self.assertIn('CLAUDE_BIN', code)
        self.assertIn('command -v claude', code)


def render(template, tmp, **variables):
    if not ANSIBLE.exists():
        raise unittest.SkipTest('no .venv ansible')
    vars_file = Path(tmp) / f'vars-{time.monotonic_ns()}.json'
    vars_file.write_text(json.dumps({**DEFAULTS, **variables}))
    out = Path(tmp) / f'out-{time.monotonic_ns()}'
    result = subprocess.run(
        [str(ANSIBLE), 'localhost', '-m', 'template', '-a', f'src={ROOT}/roles/claude/templates/{template} dest={out}',
         '-e', f'@{vars_file}', '-i', 'localhost,', '-c', 'local'],
        capture_output=True, text=True, timeout=120, cwd=tmp,
        env={**os.environ, 'ANSIBLE_LOCAL_TEMP': tmp, 'ANSIBLE_REMOTE_TEMP': tmp, 'HOME': tmp})
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return out.read_text()


def task_named(name, path=TASKS):
    def walk(tasks):
        for task in tasks:
            if task.get('name') == name:
                return task
            found = walk(task.get('block', []))
            if found:
                return found
        return None
    return walk(yaml.safe_load(path.read_text()))


class WiringTests(unittest.TestCase):
    def test_units_and_launch_agent_run_the_script_every_30_minutes_in_every_home(self):
        homes = ['/home/u/.claude', '/home/u/.claude-work']
        with tempfile.TemporaryDirectory() as tmp:
            variables = dict(ansible_managed='managed', ansible_facts={'user_dir': '/home/u'}, _claude_instances=homes,
                             dotfiles_github_user='someone')
            service = render('claude-marketplace-refresh.service.j2', tmp, **variables)
            timer = render('claude-marketplace-refresh.timer.j2', tmp, **variables)
            plist = plistlib.loads(render('claude-marketplace-refresh.plist.j2', tmp, **variables).encode())
        self.assertIn('Type=oneshot\n', service)
        self.assertIn('Environment=PATH=%h/.local/bin:%h/.npm-global/bin:/usr/local/bin:/usr/bin:/bin\n', service)
        self.assertIn('Environment=CLAUDE_BIN=/home/u/.local/bin/claude\n', service)
        self.assertIn('ExecStart=/bin/bash %h/.local/bin/claude-marketplace-refresh /home/u/.claude /home/u/.claude-work\n',
                      service)
        for line in ['OnBootSec=5min', 'OnUnitActiveSec=30min', 'WantedBy=timers.target']:
            self.assertIn(line + '\n', timer)
        self.assertNotIn('Persistent', timer)
        self.assertEqual(plist['Label'], 'com.someone.claude-marketplace-refresh')
        self.assertEqual(plist['ProgramArguments'],
                         ['/bin/bash', '/home/u/.local/bin/claude-marketplace-refresh', *homes])
        self.assertEqual(plist['StartInterval'], 1800)
        self.assertIs(plist['RunAtLoad'], True)
        self.assertEqual(plist['EnvironmentVariables']['CLAUDE_BIN'], '/home/u/.local/bin/claude')
        self.assertTrue(plist['EnvironmentVariables']['PATH'].startswith('/home/u/.local/bin:'))
        self.assertEqual(plist['StandardOutPath'], '/home/u/Library/Logs/claude-marketplace-refresh.log')
        self.assertEqual(plist['StandardErrorPath'], plist['StandardOutPath'])

    def test_tasks_deploy_the_script_and_run_the_timer_on_every_machine_but_not_in_containers(self):
        deploy = task_named('Deploy claude-marketplace-refresh')['ansible.builtin.copy']
        self.assertEqual(deploy, {'src': 'claude-marketplace-refresh', 'mode': '0755',
                                  'dest': "{{ ansible_facts['user_dir'] }}/.local/bin/claude-marketplace-refresh"})
        block = task_named('Refresh the claude-skills marketplace on a timer (Linux)')
        self.assertEqual(block['when'], 'is_linux and not system_is_container')
        enable = task_named('Enable the marketplace refresh timer (Linux)')
        self.assertEqual(enable['ansible.builtin.systemd']['name'], 'claude-marketplace-refresh.timer')
        self.assertEqual(enable['ansible.builtin.systemd']['scope'], 'user')
        self.assertTrue(enable['ignore_errors'])
        self.assertIn('_claude_marketplace_timer.failed', task_named(
            'Warn if the marketplace refresh timer could not be enabled (Linux)')['when'])
        units = ['claude-marketplace-refresh.service', 'claude-marketplace-refresh.timer']
        self.assertEqual(task_named('Deploy the marketplace refresh units (Linux)')['loop'], units)
        removal = task_named('Remove the marketplace refresh units (disabled)')
        self.assertEqual(removal['loop'], units)
        self.assertEqual(removal['when'], 'not (claude_marketplace_refresh_enabled | bool)')
        self.assertEqual(task_named('Stop the marketplace refresh timer (disabled)')['when'],
                         'not (claude_marketplace_refresh_enabled | bool)')
        # not tied to the claude/manager pair, unlike agent-start-reap
        self.assertNotIn('agent_getty_pairs', TASKS.read_text().replace('\n#', '\n'))
        self.assertIs(DEFAULTS['claude_marketplace_refresh_enabled'], True)

    def test_main_runs_the_script_at_each_apply_and_lists_the_launch_agent(self):
        main_path = ROOT / 'roles/claude/tasks/main.yml'
        main = yaml.safe_load(main_path.read_text())
        names = [t.get('name') for t in main]
        include = names.index('Deploy claude-marketplace-refresh and its 30-minute timer')
        run = names.index('Refresh the claude-skills marketplace and installed plugin in each Claude home')
        self.assertLess(include, run)  # the script is deployed before the apply runs it
        self.assertEqual(main[include]['ansible.builtin.include_tasks'], 'marketplace_refresh.yml')
        task = main[run]
        self.assertEqual(task['ansible.builtin.command']['argv'],
                         "{{ [ansible_facts['user_dir'] ~ '/.local/bin/claude-marketplace-refresh'] + _claude_instances }}")
        self.assertEqual(task['environment'], {'CLAUDE_BIN': '{{ claude_bin_path }}'})
        self.assertIs(task['changed_when'], False)
        self.assertIs(task['failed_when'], False)
        agent = task_named('Add the claude-skills marketplace refresh to the launchd agent list (macOS)', main_path)
        entry = agent['ansible.builtin.set_fact']['_claude_launchd_agents']
        self.assertIn("'label': 'marketplace-refresh'", entry)
        self.assertIn("'enabled': claude_marketplace_refresh_enabled | bool", entry)
        self.assertIn('.claude-marketplace-refresh.plist', entry)
        self.assertNotIn('agent_getty_pairs', entry)  # on whenever the claude chunk runs
        self.assertEqual(agent['when'], 'is_macos')
        self.assertTrue((ROOT / 'roles/claude/templates/claude-marketplace-refresh.plist.j2').is_file())  # launchd_load's default name

    def test_script_is_shellchecked(self):
        makefile = (ROOT / 'Makefile').read_text()
        shellcheck = re.search(r'^shellcheck:\n\t(.*)$', makefile, re.M).group(1)
        self.assertIn('roles/claude/files/claude-marketplace-refresh', shellcheck.split())

    def test_docs_name_the_timer_and_its_logs(self):
        doc = (ROOT / 'docs/auto-updates.md').read_text()
        row = next(line for line in doc.splitlines() if line.startswith('| `claude-skills` plugin'))
        self.assertIn('claude-marketplace-refresh.timer', row)
        for text in ('every 30 minutes', 'journalctl --user -u claude-marketplace-refresh',
                     '~/Library/Logs/claude-marketplace-refresh.log', 'claude_marketplace_refresh_enabled: false'):
            self.assertIn(text, doc)


if __name__ == '__main__':
    unittest.main()
