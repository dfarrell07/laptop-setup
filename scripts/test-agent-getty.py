#!/usr/bin/env python3
"""agent-getty (docs/agent-getty.md): pair validation, the rendered unit and plist, and the rendered script run against
fake harnesses on a private tmux socket (real Ansible engine, no host changes)."""
import grp
import json
import os
import pwd
from pathlib import Path
import plistlib
import re
import shutil
import signal
import subprocess
import threading
import sys
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULTS = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))
VARS_FILES = ['default.config.yml', 'group_vars/all/vars.yml', 'roles/dotfiles/defaults/main.yml',
              'roles/claude/defaults/main.yml']
TASKS = ROOT / 'roles/claude/tasks/agent_getty.yml'


def play(out, tasks, extra=None, check=False):
    """Run tasks on localhost with the role's vars; returns the CompletedProcess."""
    book = [{'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['min'],
             'vars_files': [str(ROOT / p) for p in VARS_FILES], 'tasks': tasks}]
    path = Path(out) / f'play-{time.monotonic_ns()}.yml'
    path.write_text(yaml.safe_dump(book))
    extra_file = path.with_suffix('.json')  # extra vars: they outrank vars_files, as config.yml does
    extra_file.write_text(json.dumps(extra or {}))
    return subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', '-e', f'@{extra_file}', str(path),
                           *(['--check'] if check else [])], cwd=ROOT,
                          env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                          capture_output=True, text=True, timeout=180)


def enabled_pairs(result):
    """The ENABLED=... debug line, whichever stdout callback printed it."""
    return re.search(r'ENABLED=([a-z0-9,-]*)', result.stdout).group(1)


def wait_for(check, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.2)
    return False


# Stops every tmux server under the directory $1, on a socket there only. One line on stdin then its end (cleanup): one
# sweep. The end alone (the test run was killed, no cleanup ran): sweeps for 10 minutes, longer than a test lets a getty
# wait before it starts its server, since a getty can outlive the run.
GUARD = r'''sweep() { find "$1" -type s -exec tmux -S {} kill-server \; ; }
if read -r _; then sweep "$1"; exit; fi
i=0; while [ $i -lt 600 ]; do sweep "$1"; sleep 1; i=$((i + 1)); done'''


def running(pid):
    # an exited process nobody has reaped yet counts as gone
    stat = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(stat) and not stat.startswith('Z')


class AgentGettyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = out = Path(cls.tmp.name)
        cls.home = out / 'home'
        cls.home.mkdir()
        renders = [('agent-getty.j2', 'agent-getty', {}), ('agent-getty@.service.j2', 'unit', {}),
                   ('agent-getty.plist.j2', 'plist', {'_launchd_label': 'getty-codex-personal'})]
        tasks = [{'name': f'render {dest}', 'ansible.builtin.template': {
            'src': str(ROOT / 'roles/claude/templates' / src), 'dest': str(out / dest), 'mode': '0700'},
            'vars': extra} for src, dest, extra in renders]
        result = play(out, tasks, {
            'agent_getty_pairs': ['claude/personal', 'codex/personal', 'agy/personal'],
            'agent_getty_dir': str(cls.home), 'agent_getty_host': 'testhost', 'agent_getty_label': 'Lab',
            '_getty_enabled': ['claude-personal', 'codex-personal', 'codex-work'],
            'codex_personal_config_dir': str(out / 'codex personal'), 'dotfiles_github_user': 'someone'})
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    # --- pair validation: the first three tasks of agent_getty.yml (assert, warn, pair lists), run as is ---

    def validate(self, pairs, **extra):
        tasks = yaml.safe_load(TASKS.read_text())[:3]
        tasks.append({'ansible.builtin.debug': {'msg': 'ENABLED={{ _getty_enabled | join(",") }}'}})
        return play(self.out, tasks, dict({'agent_getty_pairs': pairs, 'profile': 'personal'}, **extra))

    def test_disabling_personal2_stops_the_listed_pair_on_both_platforms(self):
        mac = next(t for t in yaml.safe_load((TASKS.parent / 'main.yml').read_text())
                   if t['name'].startswith('Add agent-getty pairs'))
        for enabled in [True, False]:
            with self.subTest(enabled=enabled):
                tasks = yaml.safe_load(TASKS.read_text())[:3] + [
                    {'ansible.builtin.set_fact': {'_claude_launchd_agents': []}}, mac,
                    {'ansible.builtin.assert': {'that': [
                        "'claude-personal2' in _getty_all",
                        "('claude-personal2' in _getty_enabled) == claude_personal2_instance_enabled",
                        "(_claude_launchd_agents | selectattr('label', 'equalto', 'getty-claude-personal2') "
                        "| first).enabled == claude_personal2_instance_enabled"]}}]
                result = play(self.out, tasks, {'profile': 'personal', 'is_macos': True, 'dotfiles_github_user': 'u',
                                                'agent_getty_pairs': ['claude/personal2'],
                                                'claude_personal2_instance_enabled': enabled})
                self.assertEqual(result.returncode, 0, result.stdout[-2000:])

    def test_agy_daemon_tasks_run_agy_only_when_used_and_with_no_display_or_browser(self):
        # A signed-out agy opens a browser sign-in on every call, and macOS's `open` ignores the display variables:
        # agy runs only for a listed agy/personal or a daemon agent-getty started (the marker), never otherwise.
        tasks = yaml.safe_load(TASKS.read_text())
        # the stand-ins come before the block, outside its container condition (agent-start's agy sessions use them too)
        names = ['Create the no-browser directory', 'Install the failing browser launcher stand-ins',
                 'Antigravity remote-control daemon']
        block = [next(t for t in tasks if t.get('name') == n) for n in names]
        self.assertFalse(any('when' in t for t in block[:2]))
        with tempfile.TemporaryDirectory() as name:
            stub = Path(name) / 'agy'
            log = Path(name) / 'env.log'
            marker = Path(name) / 'state' / 'agy-daemon'
            shims = Path(name) / 'no-browser'
            # exits 9 unless the stand-ins come first on PATH and refuse
            stub.write_text('#!/bin/sh\nfor b in open xdg-open sensible-browser; do case $(command -v "$b") in '
                            '*/no-browser/"$b") "$b" https://example.invalid 2>/dev/null && exit 9 ;; '
                            f'*) echo "browser $b" >>{log}; exit 9 ;; esac; done\n'
                            'printf "%s|%s|%s|%s\\n" "$1 $2" "${DISPLAY-unset}" "${WAYLAND_DISPLAY-unset}" '
                            f'"${{BROWSER-unset}}" >>{log}\n'
                            'echo "Daemon status: inactive"; echo "Instance name: testhost-agy-personal"\n')
            stub.chmod(0o755)

            def run(pairs, check=False, container=False):
                log.unlink(missing_ok=True)
                result = play(name, block, {'antigravity_bin_dir': name, 'system_is_container': container,
                                              'agent_getty_pairs': pairs, 'agent_getty_host': 'testhost', 'agent_getty_label': 'Lab',
                                              '_getty_agy_marker': str(marker), '_claude_no_browser_dir': str(shims),
                                              '_claude_no_browser_commands': DEFAULTS['_claude_no_browser_commands']},
                              check=check)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return log.read_text().splitlines() if log.exists() else []

            # make check before the stand-ins exist: it only simulates them, so agy (a real browser on macOS) never runs
            self.assertEqual(run(['agy/personal'], check=True), [])
            self.assertFalse(shims.exists())
            # a container gets the stand-ins (agent-start refuses agy without them) but no daemon
            self.assertEqual(run(['agy/personal'], container=True), [])
            self.assertTrue((shims / 'xdg-open').exists())
            # one stand-in not executable (PATH lookup would skip it): make check still never runs agy
            (shims / 'sensible-browser').chmod(0o644)
            self.assertEqual(run(['agy/personal'], check=True), [])
            shutil.rmtree(shims)
            self.assertEqual(run(['agy/personal']), ['remote-control status|||/bin/false',
                                                     'remote-control start|||/bin/false'])
            self.assertTrue(marker.exists())
            # removed from the list: the daemon agent-getty started is stopped and the marker forgotten
            self.assertEqual(run([]), ['remote-control status|||/bin/false', 'remote-control stop|||/bin/false'])
            self.assertFalse(marker.exists())
            # never used here: agy is not run at all
            self.assertEqual(run([]), [])
            # every stand-in refuses, and the probe saw them first on PATH (the stub exits 9 if a browser opened)
            for command in DEFAULTS['_claude_no_browser_commands']:
                refused = subprocess.run([str(shims / command), 'https://example.invalid'], capture_output=True, text=True)
                self.assertEqual(refused.returncode, 1, command)
                self.assertIn('refused', refused.stderr)

    def test_supported_pairs_pass(self):
        for pairs, profile, enabled in [
                ([], 'work', ''),
                (['claude/personal', 'codex/work', 'codex/personal', 'agy/personal'], 'work',
                 'claude-personal,codex-work,codex-personal'),
                (['claude/personal', 'claude/personal2', 'codex/personal', 'agy/personal'], 'personal',
                 'claude-personal,claude-personal2,codex-personal')]:
            result = self.validate(pairs, profile=profile)
            self.assertEqual(result.returncode, 0, (pairs, result.stdout[-2000:]))
            self.assertEqual(enabled_pairs(result), enabled)
            self.assertNotIn('agent-getty skips', result.stdout)

    def test_pairs_not_possible_yet_are_skipped_with_a_warning(self):
        result = self.validate(['claude/work', 'agy/work', 'codex/work', 'codex/personal2', 'agy/personal2'])
        self.assertEqual(result.returncode, 0, result.stdout[-2000:])
        self.assertIn('agent-getty skips claude/work, agy/work, codex/personal2, agy/personal2:', ' '.join(result.stdout.split()))
        self.assertEqual(enabled_pairs(result), 'codex-work')

    def test_unknown_pairs_and_personal2_on_work_fail_closed(self):
        for pairs, profile in [(['claude/personal2'], 'work'), (['codex/personal2'], 'work'),
                               (['claude-personal'], 'personal'), ('claude/personal', 'personal'),
                               (['claude/personal; rm -rf ~'], 'personal')]:
            result = self.validate(pairs, profile=profile)
            self.assertNotEqual(result.returncode, 0, pairs)
            self.assertIn('agent_getty_pairs must list pairs from', result.stdout, pairs)

    def test_unsafe_dir_and_host_fail(self):
        for extra in [{'agent_getty_dir': '/home/a b'}, {'agent_getty_dir': 'relative'},
                      {'agent_getty_host': 'host;x'}]:
            self.assertNotEqual(self.validate(['claude/personal'], **extra).returncode, 0, extra)
        # The label only reaches a session title for the agentd pair, so only that pair checks it.
        for extra in [{'agent_getty_label': 'bad;label'}, {'agent_getty_label': ' '},
                      {'agent_getty_label': 'x' * 40}]:
            self.assertNotEqual(self.validate(['claude/agentd'], **extra).returncode, 0, extra)
            self.assertEqual(self.validate(['claude/personal'], **extra).returncode, 0, extra)

    def test_a_planted_drop_in_stops_the_run(self):
        linux = next(t for t in yaml.safe_load(TASKS.read_text()) if t.get('name') == 'Agent-getty units (Linux)')
        tasks = [t for t in linux['block'] if 'drop-ins' in t.get('name', '')]
        self.assertEqual(len(tasks), 5)
        home = self.out / 'dropin-home'
        units = home / '.config/systemd/user'
        units.mkdir(parents=True)

        def run(listed=True):
            return play(self.out, tasks, {'ansible_facts': {'user_dir': str(home)},
                                          'agent_getty_pairs': ['agy/personal'] if listed else []})

        def refused(path, listed=True):
            result = run(listed)
            self.assertNotEqual(result.returncode, 0, path)
            self.assertIn(path.name, result.stdout)

        self.assertEqual(run().returncode, 0)
        planted = units / 'agent-getty@claude-personal.service.d'
        planted.mkdir()
        refused(planted)
        planted.rmdir()
        # the role's own file in agy's directory passes; anything beside it, or a link in its place, does not
        own = units / 'antigravity-cli-daemon.service.d/unsigned.conf'
        own.parent.mkdir()
        own.write_text('[Service]\n')
        result = run()
        self.assertEqual(result.returncode, 0, result.stdout)
        other = own.with_name('other.conf')
        other.write_text('[Service]\n')
        refused(other)
        other.unlink()
        own.unlink()
        own.symlink_to('/dev/null')
        refused(own)
        own.unlink()
        # agy/personal not listed: only the role's exact text passes, and then the directory goes
        own.write_text('[Service]\nExecStartPre=/bin/false\n')
        refused(own, listed=False)
        self.assertTrue(own.exists())
        own.write_text(DEFAULTS['_claude_agy_unsigned_dropin'])
        result = run(listed=False)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(own.parent.exists())
        own.parent.symlink_to(self.out)
        refused(own.parent)
        self.assertTrue(self.out.is_dir())

    def test_agy_daemon_gets_the_same_unsigned_setting_as_claude(self):
        linux = next(t for t in yaml.safe_load(TASKS.read_text()) if t.get('name') == 'Agent-getty units (Linux)')
        block = next(t for t in linux['block'] if t.get('name') == "Keep the Antigravity daemon's commits unsigned")
        self.assertIn("'agy/personal' in agent_getty_pairs", block['when'])
        copy = next(t['ansible.builtin.copy'] for t in block['block'] if 'ansible.builtin.copy' in t)
        self.assertEqual(copy['content'], '{{ _claude_agy_unsigned_dropin }}')
        content = DEFAULTS['_claude_agy_unsigned_dropin']
        value = "'commit.gpgsign=false' 'tag.gpgsign=false'"
        self.assertIn(f'[Service]\nEnvironment="GIT_CONFIG_PARAMETERS={value}"\n', content)
        policy = (ROOT / 'roles/claude/templates/settings-policy.json.j2').read_text()
        self.assertIn(f"'GIT_CONFIG_PARAMETERS': \"{value}\"", policy)

    def test_user_manager_reloads_do_not_fail_a_run_without_a_user_manager(self):
        """An apply over ssh without a session has no user manager: a daemon-reload then fails with no bus, and nothing
        is running that would need it. Every user-scope systemd task here is allowed to fail or ignores errors."""
        def walk(tasks):
            for task in tasks:
                yield task
                for key in ('block', 'rescue', 'always'):
                    yield from walk(task.get(key, []))
        found = 0
        for task in walk(yaml.safe_load(TASKS.read_text())):
            module = task.get('ansible.builtin.systemd')
            if isinstance(module, dict) and module.get('scope') == 'user':
                found += 1
                self.assertTrue(task.get('failed_when') is False or task.get('ignore_errors'), task['name'])
        self.assertGreaterEqual(found, 4)

    # --- rendered unit and plist ---

    def test_unit_restarts_forever_and_runs_the_instance(self):
        unit = (self.out / 'unit').read_text()
        for line in ['ExecStart=/bin/bash %h/.local/bin/agent-getty run %i', 'Restart=always',
                     'StartLimitIntervalSec=0', 'WantedBy=default.target',
                     'Environment=TMUX_TMPDIR=%t/tmux']:  # the shells' socket directory, so attach and ls find it
            self.assertIn(line + '\n', unit)
        self.assertNotIn('KillMode', unit.replace('# The default KillMode', ''))
        verify = shutil.which('systemd-analyze')
        if verify:
            path = self.out / 'agent-getty@.service'
            path.write_text(unit)
            result = subprocess.run([verify, '--user', 'verify', f'{path}'], capture_output=True, text=True)
            self.assertNotIn('Unknown key', result.stderr)

    def test_plist_keeps_the_pair_alive(self):
        plist = plistlib.loads((self.out / 'plist').read_bytes())
        self.assertEqual(plist['Label'], 'com.someone.claude-getty-codex-personal')
        self.assertEqual(plist['ProgramArguments'][1:], [f'{Path.home()}/.local/bin/agent-getty', 'run', 'codex-personal'])
        self.assertIs(plist['KeepAlive'], True)
        self.assertIs(plist['RunAtLoad'], True)
        self.assertIn('/opt/homebrew/bin', plist['EnvironmentVariables']['PATH'])

    # --- the script, against fake harnesses on a private tmux socket ---

    @unittest.skipUnless(shutil.which('shellcheck'), 'shellcheck not installed')
    def test_rendered_script_passes_shellcheck(self):
        result = subprocess.run(['shellcheck', '-S', 'warning', str(self.out / 'agent-getty')], capture_output=True,
                                text=True)
        self.assertEqual(result.returncode, 0, result.stdout)

    def script_env(self, fake, claude_prompt=None, codex_body=None):
        """A bin dir whose claude and codex log their arguments and environment, then wait."""
        bindir = self.out / f'bin-{fake}'
        bindir.mkdir(exist_ok=True)
        log = self.out / f'log-{fake}'
        for name in ('claude', 'codex'):
            body = (f'#!/bin/bash\necho "start {name} $* | CLAUDE_CONFIG_DIR=${{CLAUDE_CONFIG_DIR-unset}} '
                    f'ANTHROPIC_API_KEY=${{ANTHROPIC_API_KEY-unset}} CODEX_HOME=${{CODEX_HOME-unset}}" >> {log}\n'
                    f'echo "{name} GIT_CONFIG_PARAMETERS=${{GIT_CONFIG_PARAMETERS-unset}}" >> {log}.git\n'
                    f'umask >> {log}.umask\n')
            if name == 'claude':
                # like Claude: the screen clears once the question is answered
                body += claude_prompt or (f'echo "Trust {self.home}? [y/N]"; read -r a; echo "answer $a" >> {log}; '
                                          "printf '\\033[2J\\033[H'\n")
            if name == 'codex':  # codex login status answers without starting anything
                body = ('#!/bin/bash\nif [ "$1" = login ]; then echo "${FAKE_LOGIN:-Logged in using ChatGPT}"; exit 0; fi\n'
                        + body.split('\n', 1)[1] + (codex_body or ''))
            body += f'echo $$ > {log}.pid; exec sleep 300\n'
            (bindir / name).write_text(body)
            (bindir / name).chmod(0o755)
        # short: a macOS socket path must stay under 104 characters, and $TMPDIR there is long
        tmux_dir = Path(tempfile.mkdtemp(dir='/tmp'))
        self.addCleanup(shutil.rmtree, tmux_dir, True)
        guard = subprocess.Popen(['/bin/sh', '-c', GUARD, 'sh', str(tmux_dir)], stdin=subprocess.PIPE, text=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(self.stop_guard, guard)
        self.guard = guard
        env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}', TMUX_TMPDIR=str(tmux_dir), AGENT_GETTY_POLL='1',
                   AGENT_GETTY_NET_WAIT='0',  # a runner without DNS must not wait 120 s per start (the DNS tests set it)
                   AGENT_GETTY_KEYRING_WAIT='0',  # nor a locked keyring (the keyring tests set it)
                   HOME=str(self.home), XDG_STATE_HOME=str(self.out / f'state-{fake}'),
                   CLAUDE_CONFIG_DIR='/leaked', ANTHROPIC_API_KEY='leaked')
        env.pop('TMUX', None)
        return env, log

    def getty(self, env, *args, **kw):
        return subprocess.Popen(['/bin/bash', str(self.out / 'agent-getty'), *args], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kw)

    def stop_guard(self, guard):
        # the line says the run is alive: the gettys are reaped and one sweep does
        if not guard.stdin.closed:
            guard.stdin.write('done\n')
            guard.stdin.close()
        try:
            guard.wait(timeout=60)
        except subprocess.TimeoutExpired:  # a tmux that never answers is an error here, not a hang
            os.killpg(guard.pid, signal.SIGKILL)
            guard.wait()
            raise

    def reap(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.communicate()

    def stop_server(self, env, pair):
        subprocess.run(['tmux', '-L', f'agent-getty-{pair}', 'kill-server'], env=env, capture_output=True)

    def start_server(self, env):
        tmux = ['tmux', '-L', 'agent-getty-claude-personal', '-f', '/dev/null']
        return int(subprocess.run([*tmux, 'new-session', '-d', '-P', '-F', '#{pid}', 'sleep 300'], env=env, check=True,
                                  capture_output=True, text=True).stdout)

    def assert_gone(self, pid, why):
        gone = wait_for(lambda: not running(pid), timeout=20)
        if not gone:
            os.kill(pid, 9)
        self.assertTrue(gone, why)

    def test_a_tests_cleanup_leaves_no_tmux_server(self):
        # also one that no stop_server saw: getty can start it late
        env, _ = self.script_env('orphan')
        pid = self.start_server(env)
        self.doCleanups()
        self.assert_gone(pid, 'the tmux server outlived the cleanup')

    def test_a_killed_test_run_s_guard_stops_a_server_started_late(self):
        # a killed run leaves the guard the end of its input and no line; a getty that outlives it may still start one
        env, _ = self.script_env('killed')
        self.addCleanup(os.killpg, self.guard.pid, signal.SIGKILL)  # it would sweep on for minutes
        self.guard.stdin.close()
        time.sleep(2)  # past the first sweep
        self.assert_gone(self.start_server(env), 'the tmux server started after the run died outlived the guard')

    def test_run_starts_once_adopts_and_exits_when_the_daemon_ends(self):
        env, log = self.script_env('claude')
        first = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, first)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: log.exists() and 'answer y' in log.read_text()), log.read_text() if log.exists() else '')
        line = log.read_text().splitlines()[0]
        self.assertIn('start claude remote-control --name testhost-claude-personal --permission-mode bypassPermissions', line)
        # cper's home, never the caller's account
        self.assertIn(f'CLAUDE_CONFIG_DIR={Path.home()}/.claude ANTHROPIC_API_KEY=unset', line)
        second = self.getty(env, 'run', 'claude-personal')  # a duplicate start adopts the running daemon
        self.addCleanup(self.reap, second)
        time.sleep(3)
        self.assertEqual(sum(1 for x in log.read_text().splitlines() if x.startswith('start')), 1)
        self.assertIsNone(second.poll())
        listing = subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'ls'], env=env, capture_output=True,
                                 text=True)
        self.assertEqual(listing.stdout, 'claude-personal running\ncodex-personal stopped\ncodex-work stopped\n')
        os.kill(int(Path(f'{log}.pid').read_text()), 15)  # the daemon ends
        for proc in (first, second):
            _, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 1)
            self.assertIn('getty-claude-personal ended', err)

    def test_an_answer_claude_finds_too_quick_is_given_again(self):
        # Claude ignores an answer within its grace window after the question and asks again, redrawing the screen
        # (clear and clear-history, as Ink does), so the question never piles up in history
        question = f'echo "Trust {self.home}? [y/N]"'
        prompt = ('ask() { printf \'\\033[2J\\033[3J\\033[H\'; ' + question + '; t=$(date +%s%N); read -r a; '
                  'if [ $(( ($(date +%s%N) - t) / 1000000 )) -lt 2500 ]; then ask; '
                  'else echo "answer $a" >> LOG; printf \'\\033[2J\\033[H\'; fi; }; ask\n')
        env, log = self.script_env('reask', prompt.replace('LOG', str(self.out / 'log-reask')))
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: log.exists() and 'answer y' in log.read_text(), timeout=30),
                        log.read_text() if log.exists() else 'no log')

    def test_the_trust_dialog_is_answered_yes_never_no(self):
        # Claude 2.1.358: two options, "No, cancel" marked first; Enter there would end the daemon. The answered dialog
        # stays on screen here: the next question under it must still get its own answer, not another Enter.
        prompt = ('s=0; draw() { printf \'\\033[2J\\033[H\'; echo "  | Folder: HOMEDIR"; echo "  Trust this folder?"; '
                  'if [ $s = 0 ]; then echo "  > No, cancel"; echo "    Yes, I trust this folder"; '
                  'else echo "    No, cancel"; echo "  > Yes, I trust this folder"; fi; echo "  enter to confirm"; }; draw; '
                  'while IFS= read -r -s -n1 c; do case $c in B) s=1; draw ;; "") break ;; esac; done; echo "chose $s" >> LOG; '
                  'echo "Enable Remote Control? (y/n)"; read -r a; echo "remote $a" >> LOG\n')
        env, log = self.script_env('dialog', prompt.replace('LOG', str(self.out / 'log-dialog')).replace('HOMEDIR', str(self.home)))
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: log.exists() and 'remote y' in log.read_text(), timeout=30))
        self.assertIn('chose 1\nremote y\n', log.read_text())

    def test_a_first_start_also_enables_remote_control(self):
        # A profile's first remote-control run asks, after the trust question, whether to enable Remote Control
        prompt = (f'echo "Trust {self.home}? [y/N]"; read -r a; echo "trust $a" >> LOG; printf \'\\033[2J\\033[H\'; '
                  'sleep 12; echo "Enable Remote Control? (y/n)"; read -r b; echo "remote $b" >> LOG; '
                  'printf "\\302\\267\\342\\234\\224\\357\\270\\216\\302\\267 Connected \\302\\267 me\\n"\n')
        env, log = self.script_env('remote', prompt.replace('LOG', str(self.out / 'log-remote')))
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        # the second question comes 12 s after the first answer, as on a slow network at boot
        self.assertTrue(wait_for(lambda: log.exists() and 'remote y' in log.read_text(), timeout=45),
                        log.read_text() if log.exists() else 'no log')
        self.assertIn('trust y', log.read_text())

    def test_alternating_questions_get_three_answers_each_at_most(self):
        # a claude that never connects and keeps asking both questions in turn is answered 3 times per question
        prompt = (f'while :; do printf \'\\033[2J\\033[H\'; echo "Trust {self.home}? [y/N]"; read -r a; echo trust >> LOG; '
                  'printf \'\\033[2J\\033[H\'; echo "Enable Remote Control? (y/n)"; read -r b; echo remote >> LOG; done\n')
        env, log = self.script_env('alternate', prompt.replace('LOG', str(self.out / 'log-alternate')))
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: log.exists() and log.read_text().count('remote') >= 3, timeout=60))
        time.sleep(8)  # well past the 3 s spacing: no further answer comes
        answers = log.read_text().splitlines()
        self.assertEqual((answers.count('trust'), answers.count('remote')), (3, 3))

    def test_a_stop_during_start_up_stops_the_daemon(self):
        # a claude whose trust question never appears keeps run() in its start-up wait
        env, log = self.script_env('early', 'echo starting; read -r a\n')
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists() or log.exists()))
        time.sleep(2)
        proc.terminate()
        proc.communicate(timeout=15)
        listing = subprocess.run(['tmux', '-L', 'agent-getty-claude-personal', 'ls'], env=env, capture_output=True)
        self.assertNotEqual(listing.returncode, 0)  # nothing left running

    def test_the_daemons_output_is_kept_in_a_log(self):
        env, _ = self.script_env('logged', 'echo "not logged in"; exec sleep 300\n')
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / 'state-logged/agent-getty'
        daemon_log = logs / 'agent-getty-claude-personal-daemon.log'
        claude = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, claude)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: daemon_log.exists() and 'not logged in' in daemon_log.read_text()),
                        daemon_log.read_text() if daemon_log.exists() else 'no log')

    def test_the_daemon_log_is_capped_by_rotation(self):
        # pipe-pane copies every status redraw: one Mac pair's log reached 48 MB in 26 h. An old oversized log moves to
        # .1 at start, a growing one at each poll, then the pane's pipe is replaced by one on the new file, so nothing
        # is written over: the lines in .1 then the log are whole and in order, with at most a few dropped at a switch.
        # each line carries the Connected status, so the start-up prompt watch ends at once and the poll loop runs
        env, _ = self.script_env('capped', 'i=0; while :; do i=$((i + 1)); printf "\\302\\267\\342\\234\\224\\357\\270\\216'
                                           '\\302\\267 Connected \\302\\267 me %06d %0100d\\n" "$i" 0; sleep 0.05; done\n')
        env['AGENT_GETTY_LOG_MAX'] = '6000'
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / 'state-capped/agent-getty'
        logs.mkdir(parents=True, exist_ok=True)
        daemon_log = logs / 'agent-getty-claude-personal-daemon.log'
        old = Path(f'{daemon_log}.1')
        daemon_log.write_text('OLDHEAD\n' + 'x' * 20000 + '\n')
        claude = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, claude)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: daemon_log.exists() and ' me 000001 ' in daemon_log.read_text()))
        self.assertIn('OLDHEAD', old.read_text())  # moved aside before the pane started
        self.assertNotIn('OLDHEAD', daemon_log.read_text())
        def size():  # the log is briefly absent between a move and the next output
            try:
                return daemon_log.stat().st_size
            except FileNotFoundError:
                return 0
        sizes = []
        for _ in range(16):  # about 2.5 KB/s against a 1 s poll: never far past the cap
            sizes.append(size())
            time.sleep(0.5)
        self.assertLess(max(sizes), 6000 + 6000, sizes)
        self.assertNotIn('OLDHEAD', old.read_text())  # rotated again while running
        before = size()
        self.assertTrue(wait_for(lambda: size() not in (0, before), timeout=5))  # still written after a cut
        claude.terminate()  # no rotation between the two reads below
        claude.communicate(timeout=15)
        text = old.read_text() + daemon_log.read_text()
        lines = [x for x in text.replace('\r', '').split('\n') if x]
        numbers = [int(m.group(1)) for m in (re.fullmatch(r'·✔︎· Connected · me (\d{6}) 0{100}', x)
                                             for x in lines) if m]
        self.assertEqual(len(numbers), len(lines), [x for x in lines if ' me ' not in x or len(x) != 120][:3])
        self.assertEqual(numbers, sorted(set(numbers)))  # nothing written over or repeated
        # tmux drops what it had queued for the old pipe when it switches: rare, a line or two, never a stretch
        self.assertGreaterEqual(len(numbers), 0.9 * (numbers[-1] - numbers[0] + 1), numbers)

    def test_a_log_cap_that_is_not_a_number_is_refused(self):
        env, _ = self.script_env('badcap')
        env['AGENT_GETTY_LOG_MAX'] = '5M'  # [ -gt ] would fail and rotation would silently stop
        result = subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'run', 'claude-personal'], env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 2)
        self.assertIn('AGENT_GETTY_LOG_MAX must be a number of bytes', result.stderr)

    def test_a_reconnected_daemon_counts_as_connected(self):
        # After a network blip Claude erases its Connected block and shows only "Reconnected after 2s": the prompt
        # watch ends there, so a later question is left for the owner, not answered
        prompt = ('echo "[12:59:56] Reconnected after 2s"; sleep 3; '
                  f'echo "Trust {self.home}? [y/N]"; read -r a; echo "answer $a" >> LOG\n')
        env, log = self.script_env('reconnected', prompt.replace('LOG', str(self.out / 'log-reconnected')))
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: log.exists()))
        time.sleep(8)
        self.assertNotIn('answer', log.read_text())

    def test_smoke_test_reads_the_daemon_status_as_agent_getty_does(self):
        getty = (ROOT / 'roles/claude/templates/agent-getty.j2').read_text()
        program = re.search(r"^\tawk '(.*)'$", getty[getty.index('daemon_status() {'):], re.M).group(1)
        self.assertIn(f"awk '{program}'", (ROOT / 'scripts/smoke-test.sh').read_text())

    def test_stopping_the_run_stops_the_daemon(self):
        env, log = self.script_env('stop')
        proc = self.getty(env, 'run', 'codex-work')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'codex-work')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        daemon = int(Path(f'{log}.pid').read_text())
        proc.terminate()  # what systemd and launchd send
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(wait_for(lambda: not Path(f'/proc/{daemon}').exists() if Path('/proc').is_dir()
                                 else subprocess.run(['kill', '-0', str(daemon)]).returncode != 0, timeout=10))
        listing = subprocess.run(['tmux', '-L', 'agent-getty-codex-work', 'ls'], env=env, capture_output=True)
        self.assertNotEqual(listing.returncode, 0)  # the pair's tmux server is gone

    def test_codex_runs_in_the_foreground_with_its_profile_home(self):
        env, log = self.script_env('codex')
        proc = self.getty(env, 'run', 'codex-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'codex-personal')
        self.assertTrue(wait_for(lambda: log.exists() and log.read_text()))
        line = log.read_text().splitlines()[0]
        self.assertTrue(line.startswith('start codex remote-control --no-daemon |'), line)
        self.assertTrue(line.endswith(f'CODEX_HOME={self.out}/codex personal'), line)
        self.assertEqual((self.out / 'codex personal').stat().st_mode & 0o777, 0o700)
        git_log = Path(f'{log}.git')
        self.assertTrue(wait_for(lambda: git_log.exists() and git_log.read_text()))
        self.assertEqual(git_log.read_text().splitlines()[0],
                         "codex GIT_CONFIG_PARAMETERS='commit.gpgsign=false' 'tag.gpgsign=false'")

    @staticmethod
    def home_group(kind):
        """A gid the test user can chgrp to without root: its own private group (named like the user), or another one."""
        user = pwd.getpwuid(os.getuid()).pw_name
        for gid in {os.getgid(), *os.getgroups()}:
            if (grp.getgrgid(gid).gr_name == user) == (kind == 'private'):
                return gid
        return None

    def test_the_daemon_runs_under_022_only_where_no_one_else_can_enter_the_home(self):
        # shared worktrees under ~/src must be readable by peers; the script itself (its logs) keeps 077
        # 0710 with the owner's own private group is the real laptop's mode; a shared group may enter a 0750 home
        skipped = []
        for mode, group, expected in ((0o700, None, '0022'), (0o710, 'private', '0022'), (0o750, 'shared', '0077'),
                                      (0o711, None, '0077'), (0o755, None, '0077')):
            gid = os.getgid()
            if group:
                gid = self.home_group(group)
                if gid is None:  # e.g. a CI runner's primary group is not named after the user
                    skipped.append(f'no {group} group to chgrp the home to without root')
                    continue
            os.chown(self.home, -1, gid)
            self.home.chmod(mode)
            self.addCleanup(self.home.chmod, 0o755)
            env, log = self.script_env(f'umask{mode:o}')
            proc = self.getty(env, 'run', 'codex-personal')
            self.addCleanup(self.reap, proc)
            self.addCleanup(self.stop_server, env, 'codex-personal')
            umask_log = Path(f'{log}.umask')
            self.assertTrue(wait_for(lambda: umask_log.exists() and umask_log.read_text()), mode)
            self.assertEqual(umask_log.read_text().split(), [expected], f'home mode {mode:o}')
            self.reap(proc)
            self.stop_server(env, 'codex-personal')
        if skipped:
            self.skipTest('; '.join(skipped))

    def umask_in(self, fake, home=None, **extra):
        """The umask the daemon runs under, with HOME optionally pointed elsewhere (a symlink to the home)."""
        env, log = self.script_env(fake)
        if home:
            env['HOME'] = str(home)
        env.update(extra)
        proc = self.getty(env, 'run', 'codex-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'codex-personal')
        umask_log = Path(f'{log}.umask')
        self.assertTrue(wait_for(lambda: umask_log.exists() and umask_log.read_text()), fake)
        self.reap(proc)
        self.stop_server(env, 'codex-personal')
        return umask_log.read_text().split()

    def test_an_acl_on_the_home_keeps_077(self):
        # a 0700 home with a named-user ACL entry (mask --x) can look private by its mode bits, but the ACL lets that user in
        if not shutil.which('setfacl'):
            self.skipTest('setfacl is not installed')
        gid = self.home_group('private')  # the one case where only the ACL check keeps 077
        if gid is None:
            self.skipTest('no private group to chgrp the home to without root')
        os.chown(self.home, -1, gid)
        self.home.chmod(0o700)
        self.addCleanup(self.home.chmod, 0o755)
        acl = subprocess.run(['setfacl', '-m', 'u:root:x', str(self.home)], capture_output=True, text=True)
        if acl.returncode:
            self.skipTest(f'no ACL support here: {acl.stderr.strip()}')
        self.addCleanup(subprocess.run, ['setfacl', '-b', str(self.home)])
        self.assertEqual(self.umask_in('acl'), ['0077'])

    def test_the_macos_home_acl_probe_uses_its_own_ls_and_fails_closed(self):
        # Darwin (uname stub) with a stub BSD ls: -ldL lists the home, -ldeL adds its ACL entries; the home is 0700 so only the
        # ACL (or a failed probe) can keep 077
        self.home.chmod(0o700)
        self.addCleanup(self.home.chmod, 0o755)
        who = pwd.getpwuid(os.getuid()).pw_name
        cases = (
            ('deny-only', 'drwx------+', ' 0: group:everyone deny delete', 0, ['0022']),
            ('allow', 'drwx------+', ' 0: user:other allow list,search', 0, ['0077']),
            ('xattr-allow', 'drwx------@', ' 0: user:other allow list,search', 0, ['0077']),
            ('xattr-only', 'drwx------@', '', 0, ['0022']),
            ('probe-fails', 'drwx------+', '', 1, ['0077']),
        )
        for name, perms, entry, rc, expected in cases:
            uname = self.out / f'uname-{name}'
            uname.mkdir(exist_ok=True)
            (uname / 'uname').write_text('#!/bin/sh\necho Darwin\n')
            (uname / 'uname').chmod(0o755)
            stub = self.out / f'bsd-ls-{name}'
            stub.write_text(f'#!/bin/sh\nline="{perms} 5 {who} {who} 160 Dec 13 10:00 $HOME"\n'
                            f'case "$1" in -ldL) echo "$line";; -ldeL) [ {rc} = 0 ] || exit {rc}; echo "$line"; '
                            f'[ -z "{entry}" ] || echo "{entry}";; *) exit 9;; esac\n')
            stub.chmod(0o755)
            env, _ = self.script_env(f'm-{name}')
            script = self.out / 'agent-getty'
            original = script.read_text()
            self.assertIn('ls=/bin/ls', original)
            script.write_text(original.replace('ls=/bin/ls', f'ls={stub}'))  # /bin/ls cannot be stubbed on PATH
            try:
                self.assertEqual(self.umask_in(f'm-{name}', PATH=f'{uname}:{env["PATH"]}'), expected, name)
            finally:
                script.write_text(original)

    def test_a_home_that_is_a_symlink_is_judged_by_its_target(self):
        link = self.out / 'homelink'
        link.symlink_to(self.home)
        self.addCleanup(link.unlink)
        self.addCleanup(self.home.chmod, 0o755)
        for mode, expected in ((0o700, '0022'), (0o755, '0077')):
            self.home.chmod(mode)
            self.assertEqual(self.umask_in(f'link{mode:o}', home=link), [expected], f'target mode {mode:o}')

    def test_the_scripts_own_log_stays_private_under_022(self):
        self.home.chmod(0o700)
        self.addCleanup(self.home.chmod, 0o755)
        env, log = self.script_env('private', 'echo "not logged in"; exec sleep 300\n')
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / 'state-private/agent-getty'
        daemon_log = logs / 'agent-getty-claude-personal-daemon.log'
        claude = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, claude)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: daemon_log.exists() and 'not logged in' in daemon_log.read_text()))
        umask_file = Path(f'{log}.umask')
        self.assertTrue(wait_for(lambda: umask_file.exists() and umask_file.read_text().strip()))  # written by the fake, not before
        self.assertEqual(umask_file.read_text().split(), ['0022'])  # the daemon's umask: the case under test
        self.assertEqual(daemon_log.stat().st_mode & 0o777, 0o600)

    # what codex remote-control 0.173 prints when it cannot connect, an API-key sign-in and a network outage alike
    ERRORED = 'echo "Error: Remote control is enabled on testhost but the connection is errored."; exit 1\n'
    API_KEY = 'WARNING: proceeding, even though we could not create PATH aliases\nAPI key configured - sk-svc***abcde'

    def unavailable_env(self, fake, body='', login=None):
        env, log = self.script_env(fake, codex_body=body)
        env['AGENT_GETTY_RECHECK'] = '2'
        if login:
            env['FAKE_LOGIN'] = login
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / f'state-{fake}/agent-getty'
        mark = logs / 'agent-getty-codex-work.unavailable'
        self.addCleanup(lambda: mark.unlink(missing_ok=True))  # macOS: every test shares HOME's log folder
        return env, log, mark

    def listing(self, env):
        return subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'ls'], env=env, capture_output=True,
                              text=True).stdout

    def run_once(self, env, timeout=30):
        self.addCleanup(self.stop_server, env, 'codex-work')
        return subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'run', 'codex-work'], env=env,
                              capture_output=True, text=True, timeout=timeout)

    def test_codex_signed_in_with_an_api_key_is_unavailable_and_checked_again_later(self):
        # a work service account: Remote Control needs a ChatGPT sign-in. The daemon is never started; the run waits
        # (RECHECK, 1 h by default) and exits for the restart instead of a restart every 30 s
        env, log, mark = self.unavailable_env('apikey', login=self.API_KEY)
        begin = time.monotonic()
        result = self.run_once(env)
        # 0: systemd's Restart=always and launchd's KeepAlive restart it anyway, and the unit does not show failed
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(time.monotonic() - begin, 2)
        self.assertIn('codex-work: Remote Control is not available: Codex is signed in with an API key', result.stderr)
        self.assertNotIn('sk-', result.stderr + mark.read_text())  # the key's shown part goes nowhere
        self.assertFalse(log.exists() and 'start codex' in log.read_text())  # no daemon
        self.assertTrue(mark.read_text().startswith('Codex is signed in with an API key'))
        self.assertIn('codex-work unavailable: Codex is signed in with an API key', self.listing(env))
        old = time.time() - 3 * 3600  # a stale mark (a pair stopped long ago) lists as stopped
        os.utime(mark, (old, old))
        self.assertIn('codex-work stopped', self.listing(env))

    def test_the_wait_keeps_its_mark_fresh(self):
        # sleep counts only time awake: the mark is touched through the wait, so a suspend in it does not make the
        # pair look stopped for the rest of the hour
        env, log, mark = self.unavailable_env('fresh', login=self.API_KEY)
        env.update(AGENT_GETTY_RECHECK='6', AGENT_GETTY_RECHECK_STEP='1')
        proc = self.getty(env, 'run', 'codex-work')
        self.addCleanup(self.reap, proc)
        self.assertTrue(wait_for(mark.exists))
        old = time.time() - 3 * 3600  # as after a night suspended
        os.utime(mark, (old, old))
        self.assertTrue(wait_for(lambda: mark.stat().st_mtime > time.time() - 60, timeout=5))
        self.assertIn('codex-work unavailable', self.listing(env))

    def test_a_log_moved_aside_during_the_start_still_shows_disabled(self):
        # the log was just under its cap: the daemon's first output pushes it over, cap_log moves it to .1, and the
        # daemon's message lands in a new, short log
        # (alive at a poll, so cap_log does move it); and when the message itself crosses the cap, it is read in .1
        for fake, body in (('rotated', 'echo x%s; sleep 2.5; echo "Remote control is disabled on testhost."; exit 1\n'
                                       % ('x' * 40)),
                           ('rotated1', 'echo "Remote control is disabled on testhost."; sleep 2.5; exit 1\n'),
                           # moved aside, and the new log has grown past the old one's start offset by the time it ends
                           ('rotated2', 'echo "Remote control is disabled on testhost."; sleep 2.5; head -c 3995 /dev/zero'
                                        ' | tr "\\0" y; echo; sleep 0.5; exit 1\n')):
            env, log, mark = self.unavailable_env(fake, body)
            env['AGENT_GETTY_LOG_MAX'] = '4000'
            mark.parent.mkdir(parents=True, exist_ok=True)
            daemon_log = mark.parent / 'agent-getty-codex-work-daemon.log'
            daemon_log.write_text('x' * 3990 + '\n')
            result = self.run_once(env)
            self.assertIn('the daemon says Remote Control is disabled', result.stderr, fake)
            self.assertTrue(Path(f'{daemon_log}.1').exists(), fake)  # the log was moved aside during the start

    def test_a_daemon_saying_remote_control_is_disabled_is_unavailable(self):
        env, log, mark = self.unavailable_env('disabled', 'echo "Remote control is disabled on testhost."; exit 1\n')
        result = self.run_once(env)
        self.assertEqual(result.returncode, 0)
        self.assertIn('the daemon says Remote Control is disabled', result.stderr)
        self.assertIn('the daemon says Remote Control is disabled', mark.read_text())

    def test_connection_errors_and_other_failures_restart_as_before_and_clear_the_mark(self):
        # "connection is errored" is also what a network outage prints: never a reason to back off. An older line in
        # the log that said disabled does not count either: only this start's output is read
        env, log, mark = self.unavailable_env('errored', self.ERRORED)
        mark.parent.mkdir(parents=True, exist_ok=True)
        (mark.parent / 'agent-getty-codex-work-daemon.log').write_text('Remote control is disabled on testhost.\n')
        mark.write_text('Codex is signed in with an API key\n')  # from an earlier start
        begin = time.monotonic()
        result = self.run_once(env)
        self.assertEqual(result.returncode, 1)
        self.assertIn('getty-codex-work ended', result.stderr)
        self.assertNotIn('not available', result.stderr)
        self.assertLess(time.monotonic() - begin, 10)
        self.assertFalse(mark.exists())  # a plain failure again: smoke-test warns

    def test_the_mark_goes_once_a_daemon_stays_up(self):
        env, log, mark = self.unavailable_env('rcback')
        env['AGENT_GETTY_QUICK'] = '2'
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text('Codex is signed in with an API key\n')
        proc = self.getty(env, 'run', 'codex-work')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'codex-work')
        self.assertTrue(wait_for(lambda: not mark.exists(), timeout=15))
        self.assertIn('codex-work running', self.listing(env))
        self.assertIsNone(proc.poll())

    def test_a_stop_during_the_wait_ends_it_at_once(self):
        env, log, mark = self.unavailable_env('stopwait', login=self.API_KEY)
        env['AGENT_GETTY_RECHECK'] = '287'
        proc = self.getty(env, 'run', 'codex-work')
        self.addCleanup(self.reap, proc)
        self.assertTrue(wait_for(mark.exists))
        time.sleep(0.5)
        begin = time.monotonic()
        proc.terminate()
        _, err = proc.communicate(timeout=10)  # EOF: no sleep of the wait holds the pipes
        self.assertEqual(proc.returncode, 0, err)
        self.assertLess(time.monotonic() - begin, 5)
        self.assertNotEqual(subprocess.run(['pgrep', '-f', '^sleep 287$'], capture_output=True).returncode, 0)

    def test_the_unit_and_plist_restart_a_run_that_exits_cleanly(self):
        # an unavailable pair exits 0 after its hourly wait: both supervisors must restart it (Restart=always, KeepAlive true)
        self.assertIn('Restart=always\n', (self.out / 'unit').read_text())
        self.assertIs(plistlib.loads((self.out / 'plist').read_bytes())['KeepAlive'], True)

    def test_a_signed_out_claude_is_unavailable_and_checked_again_later(self):
        # a daemon that says it is not logged in and ends at once: no 30 s restart loop, the hourly recheck as for a
        # disabled account, and ls says why
        env, log = self.script_env('loggedout', 'echo "Not logged in \u00b7 Please run /login"; exit 1\n')
        env['AGENT_GETTY_RECHECK'] = '2'
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / 'state-loggedout/agent-getty'
        mark = logs / 'agent-getty-claude-personal.unavailable'
        self.addCleanup(lambda: mark.unlink(missing_ok=True))
        self.addCleanup(self.stop_server, env, 'claude-personal')
        begin = time.monotonic()
        result = subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'run', 'claude-personal'], env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(time.monotonic() - begin, 2)
        self.assertIn('claude-personal: Remote Control is not available: the daemon says it is not logged in', result.stderr)
        self.assertIn('not logged in', mark.read_text())
        self.assertIn('claude-personal unavailable: the daemon says it is not logged in', self.listing(env))

    def test_a_slow_network_does_not_count_as_the_uptime_of_a_daemon_that_ended_at_once(self):
        # the quick-exit window starts when the daemon does, not before the waits for DNS and the keyring
        env, log = self.script_env('slowdns', 'echo "Not logged in \u00b7 Please run /login"; exit 1\n')
        env['AGENT_GETTY_RECHECK'] = '0'
        env['AGENT_GETTY_QUICK'] = '5'  # well over the 2 s poll of the screen, well under the wait for DNS below
        env['AGENT_GETTY_NET_WAIT'] = '30'
        ready = self.out / 'slowdns-ready'
        ready.unlink(missing_ok=True)
        self.fake_getent(env, 'slowdns', ready)
        timer = threading.Timer(8, ready.write_text, [''])
        timer.start()
        self.addCleanup(timer.cancel)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        result = subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'run', 'claude-personal'], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Remote Control is not available: the daemon says it is not logged in', result.stderr)

    # what Claude 2.1.340 shows on a home that was never set up (the first-run theme picker)
    FIRST_RUN = 'echo "Let\'s get started."; echo "Choose the text style that looks best with your terminal"\n'

    def test_ls_and_needs_signin_flag_a_pane_on_the_first_run_or_login_screen(self):
        env, log = self.script_env('signin', self.FIRST_RUN)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        self.assertTrue(wait_for(lambda: 'claude-personal running (needs sign-in)' in self.listing(env)),
                        self.listing(env))
        check = subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'needs-signin', 'claude-personal'], env=env)
        self.assertEqual(check.returncode, 0)
        # a pair that is not Claude has no such screen
        check = subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'needs-signin', 'codex-work'], env=env,
                               capture_output=True)
        self.assertEqual(check.returncode, 2)

    def test_conversation_text_is_not_a_sign_in_screen_but_a_box_border_is(self):
        # a pane that is not Connected, with lines that only mention the phrases: not flagged. The same words at the
        # start of a line, in a box, are Claude's own screen.
        env, log = self.script_env('talk', 'echo "\u25cf The user is not logged in, so let\'s get started"; '
                                           'echo " \u25cf Please run /login to continue"; echo "> Not logged in"; '
                                           'echo "\u25cf Let\'s get started later"\n')
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        time.sleep(1)
        self.assertEqual(self.listing(env).splitlines()[0], 'claude-personal running')
        env, log = self.script_env('boxed', 'printf "\\342\\224\\202 Let\\342\\200\\231s get started\\n"\n')
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: 'claude-personal running (needs sign-in)' in self.listing(env)), self.listing(env))

    def test_a_connected_pane_that_mentions_login_is_not_flagged(self):
        prompt = 'printf "\\302\\267\\342\\234\\224\\357\\270\\216\\302\\267 Connected \\302\\267 me\\n"; echo "Not logged in"\n'
        env, log = self.script_env('mention', prompt)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        time.sleep(1)
        self.assertEqual(self.listing(env), 'claude-personal running\ncodex-personal stopped\ncodex-work stopped\n')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the default socket directory is Linux only')
    def test_ls_finds_the_unit_s_tmux_directory_without_the_variable_set(self):
        # from ssh, cron or another shell TMUX_TMPDIR is unset: the script defaults it like the unit (and zshrc) does
        env, log = self.script_env('tmpdir')
        runtime = Path(env['TMUX_TMPDIR'])
        (runtime / 'tmux').mkdir(mode=0o700)
        env['TMUX_TMPDIR'] = str(runtime / 'tmux')
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        shell = {k: v for k, v in env.items() if k != 'TMUX_TMPDIR'}
        shell['XDG_RUNTIME_DIR'] = str(runtime)
        self.assertIn('claude-personal running', self.listing(shell))
        # attach too (it needs a terminal: only the lookup is checked, so it fails on that, not on a missing session)
        attach = subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'attach', 'claude-personal'], env=shell,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertNotIn("can't find session", attach.stderr)
        self.assertNotIn('no server running', attach.stderr)
        # without the directory it stays on tmux's own default, as before
        shell['XDG_RUNTIME_DIR'] = str(runtime / 'nowhere')
        self.assertIn('claude-personal stopped', self.listing(shell))

    def test_the_prompt_watch_keeps_the_log_capped(self):
        # a daemon that never connects keeps answer_prompts in charge for up to 10 minutes: the cap must hold meanwhile
        env, _ = self.script_env('watchcap', 'i=0; while :; do i=$((i + 1)); printf "line %06d %0100d\\n" "$i" 0; sleep 0.05; done\n')
        env['AGENT_GETTY_LOG_MAX'] = '6000'
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / 'state-watchcap/agent-getty'
        old = logs / 'agent-getty-claude-personal-daemon.log.1'
        self.addCleanup(lambda: old.unlink(missing_ok=True))
        claude = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, claude)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(old.exists, timeout=20))

    def test_an_idle_prompt_watch_does_not_poll_every_second(self):
        # nothing to answer: one capture-pane every 2 s, not every second
        env, log = self.script_env('idlewatch', 'true\n')
        bindir = self.out / 'bin-idlewatch'
        count = self.out / 'captures'
        count.write_text('')
        real = shutil.which('tmux')
        (bindir / 'tmux').write_text(f'#!/bin/bash\n[[ " $* " == *" capture-pane "* ]] && echo x >> {count}\nexec {real} "$@"\n')
        (bindir / 'tmux').chmod(0o755)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        time.sleep(1)
        before = len(count.read_text().split())
        time.sleep(10)
        self.assertLessEqual(len(count.read_text().split()) - before, 6)

    # --- finding: a wedged daemon pair, the network wait, a stale binary ---

    CONNECTED = 'echo "✔ Connected · me"; '
    # Connected, then (a dropped link, redrawn in place) Reconnecting for good
    WEDGED = CONNECTED + 'sleep 5; printf "\\033[2J\\033[H"; echo "·|· Reconnecting · retrying in 1.7s"\n'

    def health_env(self, fake, prompt, **extra):
        env, log = self.script_env(fake, prompt)
        env.update(AGENT_GETTY_HEALTH_AFTER='0', AGENT_GETTY_HEALTH_STEP='1', AGENT_GETTY_HEALTH_LIMIT='3',
                   AGENT_GETTY_HEALTH_HOLD='21600', **extra)
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / f'state-{fake}/agent-getty'
        # macOS shares one logs dir across the tests: a health-restart stamp or a not-connected mark left by an earlier
        # test would hold off this one's restart
        for note in ('health-restart', 'notconnected'):
            (logs / f'agent-getty-claude-personal.{note}').unlink(missing_ok=True)
        return env, log, logs

    def test_a_daemon_that_stays_not_connected_without_a_session_is_restarted(self):
        env, log, logs = self.health_env('wedged', self.WEDGED)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        _, err = proc.communicate(timeout=60)  # the run ends, so the service manager restarts the pair
        self.assertEqual(proc.returncode, 1, err)
        self.assertIn('claude-personal: no Connected line for', err)
        self.assertIn('no session runs: restarting it', err)
        self.assertIn('getty-claude-personal ended', err)
        self.assertEqual(sum(1 for x in log.read_text().splitlines() if x.startswith('start')), 1)
        self.assertTrue((logs / 'agent-getty-claude-personal.health-restart').exists())
        daemon = int(Path(f'{log}.pid').read_text())
        # the signal is sent before the run ends, but the daemon needs a moment to go
        self.assertTrue(wait_for(lambda: subprocess.run(['kill', '-0', str(daemon)], capture_output=True).returncode != 0,
                                 timeout=10))

    def counting_tmux(self, fake):
        """A tmux in front of the real one that appends a line to a file for each capture-pane."""
        bindir = self.out / f'bin-{fake}'
        count = self.out / f'captures-{fake}'
        count.write_text('')
        (bindir / 'tmux').write_text(f'#!/bin/bash\n[[ " $* " == *" capture-pane "* ]] && echo x >> {count}\n'
                                     f'exec {shutil.which("tmux")} "$@"\n')
        (bindir / 'tmux').chmod(0o755)
        return lambda: len(count.read_text().split())

    def test_a_daemon_that_stays_connected_is_left_alone(self):
        env, log, logs = self.health_env('connected', self.CONNECTED + '\n')
        captures = self.counting_tmux('connected')
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        time.sleep(2)  # the prompt watch has seen Connected and ended: only the health check captures from here
        before = captures()
        self.assertTrue(wait_for(lambda: captures() - before >= 3, timeout=20), 'the health check never looked at the pane')
        self.assertIsNone(proc.poll())
        self.assertEqual(self.listing(env).splitlines()[0], 'claude-personal running')
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        self.assertNotIn('restarting it', err)
        self.assertNotIn('no Connected line', err)

    def test_a_daemon_that_is_not_connected_but_runs_a_session_is_only_marked(self):
        # a session is the daemon's child: restarting would end it
        env, log, logs = self.health_env('session', 'sleep 300 &\n' + self.WEDGED)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: 'claude-personal running (not connected)' in self.listing(env), timeout=40),
                        self.listing(env))
        self.assertIsNone(proc.poll())
        self.assertFalse((logs / 'agent-getty-claude-personal.health-restart').exists())
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        self.assertIn('a session it started runs: not restarted', err)
        self.assertFalse((logs / 'agent-getty-claude-personal.notconnected').exists())

    def test_a_recent_health_restart_is_not_repeated(self):
        # a Claude whose screen the status reader no longer understands would restart every 15 minutes
        env, log, logs = self.health_env('hold', self.WEDGED)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / 'agent-getty-claude-personal.health-restart').write_text('')
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: 'claude-personal running (not connected)' in self.listing(env), timeout=40),
                        self.listing(env))
        self.assertIsNone(proc.poll())

    def test_a_not_connected_daemon_on_a_sign_in_screen_is_left_to_its_owner(self):
        env, log, logs = self.health_env('signinwedge', self.FIRST_RUN)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        time.sleep(8)
        self.assertIsNone(proc.poll())
        self.assertIn('claude-personal running (needs sign-in)', self.listing(env))

    def test_a_codex_pair_has_no_health_check(self):
        # a screen that would restart a Claude pair, a limit of 1 s and no waiting: a Codex pair is not read at all
        env, log = self.script_env('codexwedge', codex_body='echo "\u00b7|\u00b7 Reconnecting \u00b7 retrying in 1.7s"\n')
        env.update(AGENT_GETTY_HEALTH_AFTER='0', AGENT_GETTY_HEALTH_STEP='1', AGENT_GETTY_HEALTH_LIMIT='1')
        captures = self.counting_tmux('codexwedge')
        proc = self.getty(env, 'run', 'codex-work')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'codex-work')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        time.sleep(6)
        self.assertIsNone(proc.poll())
        self.assertEqual(captures(), 0)
        self.assertIn('codex-work running', self.listing(env))
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        self.assertNotIn('no Connected line', err)

    def test_a_suspend_does_not_count_as_time_not_connected(self):
        # SECONDS keeps counting while the machine sleeps (here: the run is stopped for longer than the limit): the
        # first look after it starts the clock again instead of finding 15 minutes gone
        env, log, logs = self.health_env('suspend', self.WEDGED.replace('sleep 5', 'sleep 4'))
        env['AGENT_GETTY_HEALTH_LIMIT'] = '6'
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')

        def reconnecting():
            pane = subprocess.run(['tmux', '-L', 'agent-getty-claude-personal', 'capture-pane', '-p', '-t',
                                   '=getty-claude-personal:'], env=env, capture_output=True, text=True)
            return 'Reconnecting' in pane.stdout
        self.assertTrue(wait_for(reconnecting, timeout=30))
        time.sleep(1.5)  # a look or two has seen it: the clock runs
        os.kill(proc.pid, signal.SIGSTOP)
        time.sleep(16)  # over the 2 * 1 + 1 + 5 s that a gap between looks may be
        os.kill(proc.pid, signal.SIGCONT)
        try:
            _, err = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, err = proc.communicate()
            self.fail(f'the run did not end after the wake: {err}')
        self.assertIn('no session runs: restarting it', err)
        # the clock ran its 6 s again after the wake, not the 13 s or more of the sleep and the looking before it
        away = int(re.search(r'no Connected line for (\d+)s', err).group(1))
        self.assertLessEqual(away, 10, err)

    def fake_getent(self, env, fake, ready, hang=False):
        bindir = self.out / f'bin-{fake}'
        calls = self.out / f'getent-{fake}'
        calls.write_text('')
        # hang: a resolver that does not answer for 30 s (exec: the process the script started is the one that sleeps)
        (bindir / 'getent').write_text(f'#!/bin/sh\necho "$*" >> {calls}\n' + ('exec sleep 30\n' if hang else f'[ -e {ready} ]\n'))
        (bindir / 'getent').chmod(0o755)
        return calls

    def test_the_pair_waits_for_dns_before_it_starts(self):
        env, log = self.script_env('dns', 'true\n')
        env['AGENT_GETTY_NET_WAIT'] = '120'
        ready = self.out / 'dns-ready'
        ready.unlink(missing_ok=True)
        calls = self.fake_getent(env, 'dns', ready)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: calls.read_text() != ''))
        time.sleep(3)
        self.assertFalse(log.exists(), 'started before DNS answered')
        ready.write_text('')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists(), timeout=20))
        self.assertIn('hosts api.anthropic.com', calls.read_text())
        # the daemon is not a reason to ask again: an adopting run never waits
        before = calls.read_text()
        second = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, second)
        time.sleep(2)
        self.assertEqual(calls.read_text(), before)

    def test_the_wait_for_dns_is_bounded(self):
        env, log = self.script_env('dnsdown', 'true\n')
        env['AGENT_GETTY_NET_WAIT'] = '3'
        self.fake_getent(env, 'dnsdown', self.out / 'never-ready')
        proc = self.getty(env, 'run', 'codex-work')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'codex-work')
        begin = time.monotonic()
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists(), timeout=20))
        self.assertLess(time.monotonic() - begin, 15)
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        self.assertIn('DNS still does not answer after 3s; starting anyway', err)
        self.assertIn('hosts chatgpt.com', (self.out / 'getent-dnsdown').read_text())

    def test_a_resolver_that_hangs_does_not_outlast_the_bound(self):
        env, log = self.script_env('dnshang', 'true\n')
        env['AGENT_GETTY_NET_WAIT'] = '3'
        self.fake_getent(env, 'dnshang', None, hang=True)
        begin = time.monotonic()
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists(), timeout=20))
        self.assertLess(time.monotonic() - begin, 15)  # not the stub's 30 s
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        self.assertIn('DNS still does not answer after 3s; starting anyway', err)
        self.assertNotIn('Terminated', err)

    def test_a_stop_while_the_resolver_hangs_ends_the_wait_at_once(self):
        env, log = self.script_env('dnshangstop', 'true\n')
        env['AGENT_GETTY_NET_WAIT'] = '287'
        calls = self.fake_getent(env, 'dnshangstop', None, hang=True)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.assertTrue(wait_for(lambda: calls.read_text() != ''))
        begin = time.monotonic()
        proc.terminate()
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertLess(time.monotonic() - begin, 5)
        self.assertFalse(log.exists())

    def test_a_stop_during_the_dns_wait_ends_it_at_once(self):
        env, log = self.script_env('dnsstop', 'true\n')
        env['AGENT_GETTY_NET_WAIT'] = '287'
        self.fake_getent(env, 'dnsstop', self.out / 'never-ready')
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        time.sleep(1.5)
        begin = time.monotonic()
        proc.terminate()
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertLess(time.monotonic() - begin, 5)

    def fake_busctl(self, env, fake, locked):
        """A Secret Service that answers locked while the file `locked` exists, and unlocked otherwise (None: no answer)."""
        bindir = self.out / f'bin-{fake}'
        calls = self.out / f'busctl-{fake}'
        calls.write_text('')
        flag = self.out / f'keyring-locked-{fake}'
        flag.unlink(missing_ok=True)
        if locked:
            flag.write_text('')
        body = '#!/bin/sh\necho "$*" >> %s\n' % calls
        if locked is None:
            body += 'exit 1\n'
        else:
            body += ('if [ -e %s ]; then echo \'a{sv} 1 "Locked" b true\'; else echo \'a{sv} 1 "Locked" b false\'; fi\n' % flag)
        (bindir / 'busctl').write_text(body)
        (bindir / 'busctl').chmod(0o755)
        return calls, flag

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the keyring gate is Linux only')
    def test_the_pair_waits_for_a_locked_keyring_and_starts_once_it_is_unlocked(self):
        env, log = self.script_env('kr', 'true\n')
        env['AGENT_GETTY_KEYRING_WAIT'] = '120'
        calls, flag = self.fake_busctl(env, 'kr', True)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: calls.read_text() != ''))
        time.sleep(3)
        self.assertFalse(log.exists(), 'started while the keyring was locked')
        flag.unlink()
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists(), timeout=20))
        self.assertIn('org.freedesktop.secrets /org/freedesktop/secrets/collection/login', calls.read_text())
        # the daemon is not a reason to look again: an adopting run never probes
        before = calls.read_text()
        flag.write_text('')
        second = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, second)
        time.sleep(2)
        self.assertEqual(calls.read_text(), before)
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        self.assertIn('the login keyring is locked; waiting up to 120s', err)
        self.assertIn('keyring is unlocked after', err)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the keyring gate is Linux only')
    def test_the_wait_for_the_keyring_is_bounded_and_names_the_owner_step(self):
        env, log = self.script_env('krdown', 'true\n')
        env['AGENT_GETTY_KEYRING_WAIT'] = '3'
        self.fake_busctl(env, 'krdown', True)
        proc = self.getty(env, 'run', 'codex-work')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'codex-work')
        begin = time.monotonic()
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists(), timeout=20))
        self.assertLess(time.monotonic() - begin, 15)
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        self.assertIn('still locked after 3s; starting anyway', err)
        self.assertIn('keyring-ctl arm', err)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the keyring gate is Linux only')
    def test_a_keyring_that_does_not_answer_is_not_waited_for(self):
        # no Secret Service, or no answer: a guess is not a reason to hold a pair back
        env, log = self.script_env('krnone', 'true\n')
        env['AGENT_GETTY_KEYRING_WAIT'] = '120'
        calls, _ = self.fake_busctl(env, 'krnone', None)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists(), timeout=10))
        self.assertNotEqual(calls.read_text(), '')
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        self.assertNotIn('keyring', err)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the keyring gate is Linux only')
    def test_a_stop_during_the_keyring_wait_ends_it_at_once(self):
        env, log = self.script_env('krstop', 'true\n')
        env['AGENT_GETTY_KEYRING_WAIT'] = '287'
        calls, _ = self.fake_busctl(env, 'krstop', True)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.assertTrue(wait_for(lambda: calls.read_text() != ''))
        time.sleep(1)
        begin = time.monotonic()
        proc.terminate()
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertLess(time.monotonic() - begin, 5)
        self.assertFalse(log.exists())

    def test_the_log_filter_drops_a_repeated_status_frame_and_keeps_what_changes(self):
        frame = lambda n: ('\033[3A\033[J\u2714 Connected \u00b7 acct\r\nCapacity: %s/32\r\nspace to show QR code\r\n' % n)  # noqa: E731
        text = ('Starting\r\n' + frame(1) * 500 + frame(2) * 300 + frame(1) + 'Remote control is disabled\r\n')
        out = self.out / 'filtered.log'
        out.write_text('before\n')
        subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'log-filter', str(out)], input=text, text=True,
                       check=True, env=dict(os.environ, HOME=str(self.home)))
        got = out.read_text()
        self.assertTrue(got.startswith('before\nStarting'))  # appended
        self.assertLess(len(got), len(text) // 50)
        # every distinct state, in order, and the lines after them
        self.assertEqual(got.count('Capacity: 1/32'), 2)
        self.assertEqual(got.count('Capacity: 2/32'), 1)
        self.assertLess(got.index('Capacity: 1/32'), got.index('Capacity: 2/32'))
        self.assertTrue(got.rstrip().endswith('Remote control is disabled'))

    def filtered(self, text, name):
        out = self.out / name
        out.unlink(missing_ok=True)
        subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'log-filter', str(out)], input=text, text=True,
                       check=True, env=dict(os.environ, HOME=str(self.home)))
        return out.read_text()

    def test_the_log_filter_keeps_every_repeat_of_a_line_between_unchanged_frames(self):
        frame = '\033[3A\033[J\u2714 Connected\r\nCapacity: 1/32\r\nspace to show QR code\r\n'
        got = self.filtered(frame + frame + 'Reconnected after 3s\r\n' + frame + 'Reconnected after 3s\r\n' + frame,
                            'filtered-repeat.log')
        self.assertEqual(got.count('Reconnected after 3s'), 2, got)

    def test_the_log_filter_writes_a_frame_that_lost_its_last_line(self):
        full = '\033[3A\033[J\u2714 Connected\r\nCapacity: 1/32\r\nSession foo running\r\n'
        short = '\033[2A\033[J\u2714 Connected\r\nCapacity: 1/32\r\n'
        got = self.filtered(full + full + short + 'end\r\n', 'filtered-short.log')
        self.assertEqual(got.count('Capacity: 1/32'), 2, got)
        self.assertTrue(got.rstrip().endswith('end'), got)

    def test_the_log_filter_ignores_extra_carriage_returns_when_it_compares_frames(self):
        # a macOS pty was seen to give one line of one redraw a CR more than the others
        frame = '\033[3A\033[J✔ Connected\r\nCapacity: 1/32\r\nspace to show QR code\r\n'
        odd = frame.replace('1/32\r\n', '1/32\r\r\n')
        got = self.filtered(frame * 3 + odd + frame * 3 + 'end\r\n', 'filtered-cr.log')
        self.assertEqual(got.count('Capacity: 1/32'), 2, repr(got))

    def test_the_log_filter_compares_lines_as_text_not_numbers(self):
        frame = lambda x: '\033[2A\033[J%s\r\nlabel\r\n' % x  # noqa: E731
        got = self.filtered(frame('1') + frame('1.0') + frame('+1') + frame(' 1') + 'end\r\n', 'filtered-numbers.log')
        for shown in ('[J1\n', '[J1.0\n', '[J+1\n', '[J 1\n'):
            self.assertIn(shown, got)

    def test_the_log_filter_passes_everything_that_is_not_a_repeated_frame(self):
        text = b'a\r\nb\r\na\r\nb\r\n\033[2Jx\r\n\033[2Jx\r\nlast, no newline'
        out = self.out / 'filtered-plain.log'
        out.unlink(missing_ok=True)
        subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'log-filter', str(out)], input=text,
                       check=True, env=dict(os.environ, HOME=str(self.home)))
        self.assertEqual(out.read_bytes(), text + b'\n')

    def test_a_daemons_repeated_redraws_do_not_fill_its_log(self):
        # a Remote Control daemon redraws its status block in place every second or so: the log keeps one copy
        done = self.out / 'redraw-done'
        done.unlink(missing_ok=True)
        draw = ('for i in $(seq 1 400); do printf "\\033[3A\\033[J\\342\\234\\224 Connected \\302\\267 acct\\r\\n'
                'Capacity: 1/32\\r\\nspace to show QR code\\r\\n"; done; echo end-of-redraws; echo x > %s\n' % done)
        env, log = self.script_env('redraw', draw)
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / 'state-redraw/agent-getty'
        daemon_log = logs / 'agent-getty-claude-personal-daemon.log'
        self.assertTrue(wait_for(done.exists, timeout=20))
        # the filter reads a pipe: under load it can lag the writer, so wait for the last line, not a fixed second
        self.assertTrue(wait_for(lambda: daemon_log.exists() and 'end-of-redraws' in daemon_log.read_text(errors='replace'),
                                 timeout=30), 'the log never got the last line')
        text = daemon_log.read_text(errors='replace')
        # 400 redraws leave the first frame and the last one, which the filter writes once a different line follows
        self.assertEqual(text.count('Capacity: 1/32'), 2, text[:500])
        self.assertLess(daemon_log.stat().st_size, 2000)

    def stale_env(self, fake, prompt='true\n'):
        env, log = self.script_env(fake, prompt)
        bindir = self.out / f'bin-{fake}'
        proc = self.getty(env, 'run', 'claude-personal')
        self.addCleanup(self.reap, proc)
        self.addCleanup(self.stop_server, env, 'claude-personal')
        self.assertTrue(wait_for(lambda: Path(f'{log}.pid').exists()))
        logs = self.home / 'Library/Logs' if sys.platform == 'darwin' else self.out / f'state-{fake}/agent-getty'
        note = logs / 'agent-getty-claude-personal.claude'
        self.assertTrue(wait_for(note.exists), 'the start did not note the claude it used')
        return env, bindir, logs

    def stale(self, env, pair='claude-personal', **extra):
        return subprocess.run(['/bin/bash', str(self.out / 'agent-getty'), 'stale', pair], env=dict(env, **extra),
                              capture_output=True, text=True).returncode

    def relink(self, bindir, target):
        link = bindir / 'claude'
        link.unlink()
        link.symlink_to(target)

    def test_stale_means_idle_and_a_claude_that_is_another_file_than_the_daemons(self):
        env, bindir, logs = self.stale_env('stale')
        self.assertEqual(self.stale(env), 1)  # the same claude as at the start
        # an update points the link at a new version's file, however old that file is
        new = bindir / 'claude-2'
        new.write_text('#!/bin/sh\n')
        new.chmod(0o755)
        old = time.time() - 86400
        os.utime(new, (old, old))
        self.relink(bindir, new)
        self.assertEqual(self.stale(env), 0)
        # named once: the next look finds the hold, so a link that keeps flipping restarts nothing every hour
        self.assertEqual(self.stale(env), 1)
        (logs / 'agent-getty-claude-personal.stale').unlink()
        self.assertEqual(self.stale(env), 0)
        # no daemon: nothing to restart; the manager and other harnesses are not for this
        (logs / 'agent-getty-claude-personal.stale').unlink()
        self.stop_server(env, 'claude-personal')
        self.assertEqual(self.stale(env), 1)
        self.assertEqual(self.stale(env, 'claude-agentd'), 2)
        self.assertEqual(self.stale(env, 'codex-work'), 2)

    def test_a_relinked_or_touched_claude_with_the_same_target_is_not_stale(self):
        # an updater or launcher that rewrites the link (or touches it) every run must not restart the pair
        env, bindir, logs = self.stale_env('stalesame')
        real = bindir / 'claude-real'
        real.write_text((bindir / 'claude').read_text())
        real.chmod(0o755)
        # a link chain through a relative link: the resolved file is what is compared
        (bindir / 'hop').symlink_to('claude-real')
        (logs / 'agent-getty-claude-personal.claude').write_text(f'{os.path.realpath(real)}\n')
        self.relink(bindir, bindir / 'hop')
        self.assertEqual(self.stale(env), 1)
        self.relink(bindir, 'claude-real')
        self.assertEqual(self.stale(env), 1)
        os.utime(bindir / 'claude', None, follow_symlinks=False)
        self.assertEqual(self.stale(env), 1)

    def test_a_daemon_with_no_note_of_its_claude_is_not_stale(self):
        # started by an older script: nothing says which file it runs
        env, bindir, logs = self.stale_env('stalenote')
        (logs / 'agent-getty-claude-personal.claude').unlink()
        self.relink(bindir, bindir / 'claude-missing')
        self.assertEqual(self.stale(env), 1)

    def test_a_daemon_with_a_session_is_never_stale(self):
        env, bindir, logs = self.stale_env('stalebusy', 'sleep 300 &\n')
        new = bindir / 'claude-2'
        new.write_text('#!/bin/sh\n')
        self.relink(bindir, new)
        self.assertEqual(self.stale(env), 1)

    def test_the_unit_stops_the_pairs_tmux_server_after_any_stop(self):
        # a timed-out or SIGKILLed stop leaves the server and daemon (a scope outside the cgroup) for the next start to adopt
        unit = (self.out / 'unit').read_text()
        self.assertIn('ExecStopPost=-/usr/bin/tmux -L agent-getty-%i kill-server\n', unit)

    def test_unknown_pair_is_refused(self):
        env, _ = self.script_env('none')
        for pair in ('claude-work', 'agy-personal', '../x'):
            proc = self.getty(env, 'run', pair)
            _, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 2, pair)
            self.assertIn('unknown pair', err)


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


# Seconds a test takes alone, for the long ones: the shards are filled longest first, each with the least loaded so far
WEIGHTS = {'test_agy_daemon_tasks_run_agy_only_when_used_and_with_no_display_or_browser': 68,
           'test_a_suspend_does_not_count_as_time_not_connected': 31,
           'test_alternating_questions_get_three_answers_each_at_most': 19,
           'test_a_first_start_also_enables_remote_control': 17,
           'test_a_log_moved_aside_during_the_start_still_shows_disabled': 16,
           'test_an_idle_prompt_watch_does_not_poll_every_second': 12,
           'test_a_daemon_that_stays_not_connected_without_a_session_is_restarted': 12,
           'test_unknown_pairs_and_personal2_on_work_fail_closed': 11}


def main():
    """Most of the time is fixed waits, not work, and the tests share nothing (each has its own tmux socket directory,
    state and bin dir; each shard renders its own copy of the scripts), so a run with no arguments is spread over
    AGENT_GETTY_TEST_JOBS processes (default 4; 1 runs it all here). With arguments (-k, -v, a test name) it runs as
    unittest does."""
    jobs = int(os.environ.get('AGENT_GETTY_TEST_JOBS', '4'))
    shard = os.environ.get('AGENT_GETTY_TEST_SHARD')
    if shard:
        index, count = (int(x) for x in shard.split('/'))
        tests = flatten(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__]))
        tests = sorted(tests, key=lambda t: (-WEIGHTS.get(t._testMethodName, 5), t.id()))
        load, mine = [0] * count, []
        for t in tests:
            lightest = load.index(min(load))
            load[lightest] += WEIGHTS.get(t._testMethodName, 5)
            if lightest == index:
                mine.append(t)
        suite = unittest.TestSuite(mine)
        sys.exit(not unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful())
    # make test-scripts names the class (its setUpClass keeps the suite in one command): that is the whole suite too
    if jobs <= 1 or [a for a in sys.argv[1:] if a != 'AgentGettyTests']:
        unittest.main()
    procs = []
    for i in range(jobs):
        log = tempfile.TemporaryFile()
        procs.append((subprocess.Popen([sys.executable, '-I', os.path.abspath(__file__)], stdout=log, stderr=log,
                                       env=dict(os.environ, AGENT_GETTY_TEST_SHARD=f'{i}/{jobs}')), log))
    failed = 0
    for i, (proc, log) in enumerate(procs):
        proc.wait()
        log.seek(0)
        text = log.read().decode(errors='replace')
        ran = re.findall(r'^Ran .*$|^(?:OK|FAILED).*$', text, re.M)
        print(f'--- shard {i + 1}/{jobs}: {" ".join(ran) or "no output"}')
        if proc.returncode:
            failed = 1
            print(text)
    sys.exit(failed)


if __name__ == '__main__':
    main()
