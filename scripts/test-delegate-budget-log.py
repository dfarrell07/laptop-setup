#!/usr/bin/env python3
"""Delegate budget log (roles/claude/files/delegate-budget-log.py, roles/claude/tasks/delegate_budget.yml, docs/agent-config.md
§ "Delegate budget log"): the real runner against a fake `delegate` on PATH, its rotation, and the timer, LaunchAgent and
smoke check that wire it."""
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / 'roles/claude/files/delegate-budget-log.py'
TASKS = ROOT / 'roles/claude/tasks/delegate_budget.yml'
ANSIBLE = ROOT / '.venv/bin/ansible'
DEFAULTS = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
BASH = shutil.which('bash')

BUDGET = {
    'now': '2026-12-10T05:38:15+00:00',
    'groups': {
        'personal group': [
            {'target': 'claude:personal', 'verdict': 'ok', 'r': 1.0486, 'why': 'week', 'own': True,
             'pools': [{'name': 'week', 'left': 77.0, 'window': 604800.0, 'reset': 1797325200.0, 'model': None}]},
            {'target': 'codex:personal', 'verdict': 'blocked', 'r': None, 'why': '1d 0% <= 10% floor',
             'pools': [{'name': '1d', 'left': 0.0}, {'name': '7d', 'left': 83.4}]},
        ],
        'work group': [
            {'target': 'claude:work', 'verdict': 'metered', 'r': None, 'why': 'no quota', 'pools': []},
        ],
    },
    'new_models': [],
}
FAKE = """#!/bin/sh
[ -n "$FAKE_CHILD" ] && { sleep 600 & }
printf '%s\\n' "$*" >> "$FAKE_LOG"
printf '%s\\n' "${DELEGATE_SCHEDULED-unset}" >> "$FAKE_LOG.scheduled"
[ -n "$FAKE_STDERR" ] && printf '%s\\n' "$FAKE_STDERR" >&2
[ -n "$FAKE_SLEEP" ] && sleep "$FAKE_SLEEP"
printf '%s' "$FAKE_OUT"
exit "${FAKE_RC:-0}"
"""


class Env:
    """A throwaway HOME with a fake delegate first on PATH."""

    def __init__(self, test):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.bin = Path(self.tmp.name) / 'bin'
        self.bin.mkdir()
        self.home.mkdir()
        self.calls = Path(self.tmp.name) / 'calls'
        self.state = self.home / '.local/state/delegate'
        self.log = self.state / 'budget.log'

    def install(self, directory=None):
        fake = (directory or self.bin) / 'delegate'
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text(FAKE)
        fake.chmod(0o755)

    def run(self, out=None, **env):
        values = {'FAKE_OUT': json.dumps(BUDGET) if out is None else out, 'FAKE_LOG': str(self.calls)}
        values.update(env)
        full = {k: v for k, v in os.environ.items() if k not in ('XDG_STATE_HOME', 'DELEGATE_BUDGET_LOG', 'DELEGATE_SCHEDULED')}
        full.update(HOME=str(self.home), PATH=f'{self.bin}:/usr/bin:/bin', **values)
        return subprocess.run([sys.executable, '-I', str(RUNNER)], env=full, capture_output=True, text=True, timeout=60)

    def lines(self):
        return self.log.read_text().splitlines()


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.env = Env(self)
        self.env.install()

    def test_the_call_is_marked_scheduled_so_delegate_leaves_other_peoples_accounts_out(self):
        for inherited in ({}, {'DELEGATE_SCHEDULED': '0'}):
            with self.subTest(inherited=inherited):
                Path(str(self.env.calls) + '.scheduled').unlink(missing_ok=True)
                self.env.run(**inherited)
                self.assertEqual(Path(str(self.env.calls) + '.scheduled').read_text(), '1\n')

    def test_one_line_per_run_of_one_cached_budget_call(self):
        result = self.env.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout + result.stderr, '')
        self.assertEqual(self.env.calls.read_text(), 'budget --json\n')  # one call, no --fresh, no other probe
        (line,) = self.env.lines()
        self.assertRegex(line, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ')
        self.assertEqual(line.split(' ', 1)[1],
                         'claude:personal=ok,p1.05,77% codex:personal=blocked,0% claude:work=metered')
        self.env.run()
        self.assertEqual(len(self.env.lines()), 2)
        self.assertEqual(self.env.calls.read_text(), 'budget --json\n' * 2)

    def test_log_and_directory_are_private(self):
        self.env.run()
        self.assertEqual(self.env.log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.env.state.stat().st_mode & 0o777, 0o700)
        self.env.log.chmod(0o644)
        self.env.run()
        self.assertEqual(self.env.log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(self.env.lines()), 2)

    def test_only_known_fields_are_kept(self):
        secret = 'sk-ant-SECRET-TOKEN-0123456789'
        data = json.loads(json.dumps(BUDGET))
        entry = data['groups']['personal group'][0]
        entry.update(token=secret, access_token=secret, why=secret, owner=secret)
        entry['pools'][0]['token'] = secret
        self.env.run(out=json.dumps(data), FAKE_STDERR=secret)
        self.assertNotIn(secret, self.env.log.read_text())
        self.assertNotIn('SECRET', self.env.log.read_text())

    def test_odd_values_cannot_break_the_one_line_format(self):
        data = {'groups': {'g': [
            {'target': 'x:y\nforged 2026 line', 'verdict': 'ok\r\nbad', 'r': True, 'pools': [{'left': True}]},
            {'target': 't', 'verdict': None, 'r': 'fast', 'pools': 'bad'}, 'junk', {'verdict': 'ok'}]}}
        self.assertEqual(self.env.run(out=json.dumps(data)).returncode, 0)
        (line,) = self.env.lines()
        self.assertEqual(line.split(' ', 1)[1], 'x:y_forged_2026_line=ok__bad t=unknown')

    def test_no_targets_is_logged_as_such(self):
        self.env.run(out='{"groups": {}}')
        self.assertTrue(self.env.lines()[0].endswith(' no targets'))

    def test_failures_log_an_error_line_and_exit_1(self):
        cases = [('exit 3', dict(FAKE_RC='3', out=''), 'error: delegate budget exit 3'),
                 ('not JSON', dict(out='Traceback sk-ant-SECRET'), 'error: delegate budget printed no JSON'),
                 ('a list', dict(out='[1]'), 'error: delegate budget printed unexpected JSON')]
        for name, kwargs, expected in cases:
            with self.subTest(name):
                self.env.log.unlink(missing_ok=True)
                result = self.env.run(**kwargs)
                self.assertEqual(result.returncode, 1)
                (line,) = self.env.lines()
                self.assertEqual(line.split(' ', 1)[1], expected)
                self.assertNotIn('SECRET', line)

    def test_a_call_that_breaks_the_logger_still_leaves_an_error_line(self):
        fake = self.env.bin / 'delegate'
        replies = [('not UTF-8', b'\xff{}', 'UnicodeDecodeError'), ('nested too deeply', b'[' * 200_000, 'RecursionError'),
                   ('groups is a list', b'{"groups": [1]}', 'AttributeError'), ('a group is a number', b'{"groups": {"g": 5}}', 'TypeError'),
                   ('a pool left of NaN', b'{"groups": {"g": [{"target": "t", "pools": [{"left": NaN}]}]}}', 'ValueError')]
        cases = [(name, 0o755, '#!/bin/sh\ncat "$0.reply"\n', reply, error) for name, reply, error in replies]
        cases += [('not executable', 0o644, '#!/bin/sh\n', b'', 'PermissionError'), ('no program', 0o755, '', b'', 'OSError')]
        for name, mode, script, reply, error in cases:
            with self.subTest(name):
                self.env.log.unlink(missing_ok=True)
                fake.write_text(script)
                fake.chmod(mode)
                Path(f'{fake}.reply').write_bytes(reply)
                result = self.env.run()
                self.assertEqual(result.returncode, 1)
                self.assertTrue(self.env.log.exists(), 'no line in the log')
                (line,) = self.env.lines()
                self.assertEqual(line.split(' ', 1)[1], f'error: delegate budget failed ({error})')
                self.assertIn(error, result.stderr)  # the traceback, for the journal

    def test_error_verdict_exit_still_logs_the_summary(self):
        result = self.env.run(FAKE_RC='1')  # delegate exits 1 for an error verdict but prints everything
        self.assertEqual(result.returncode, 1)
        (line,) = self.env.lines()
        self.assertEqual(line.split(' ', 1)[1],
                         'claude:personal=ok,p1.05,77% codex:personal=blocked,0% claude:work=metered rc=1')

    def test_a_hung_delegate_and_its_child_are_killed_at_the_timeout(self):
        started = time.monotonic()
        result = self.env.run(FAKE_SLEEP='600', FAKE_CHILD='1', DELEGATE_BUDGET_TIMEOUT='2')
        self.assertLess(time.monotonic() - started, 30)  # a child holding the pipe must not block the read
        self.assertEqual(result.returncode, 1)
        self.assertTrue(self.env.lines()[0].endswith(' error: delegate budget timed out'))

    def test_concurrent_runs_each_keep_their_line(self):
        env = dict(os.environ, HOME=str(self.env.home), PATH=f'{self.env.bin}:/usr/bin:/bin',
                   FAKE_OUT=json.dumps(BUDGET), FAKE_LOG=str(self.env.calls))
        env.pop('XDG_STATE_HOME', None)
        env.pop('DELEGATE_BUDGET_LOG', None)
        procs = [subprocess.Popen([sys.executable, '-I', str(RUNNER)], env=env) for _ in range(8)]
        self.assertEqual([p.wait(timeout=120) for p in procs], [0] * 8)
        self.assertEqual(len(self.env.lines()), 8)

    def test_missing_delegate_is_an_error_line(self):
        (self.env.bin / 'delegate').unlink()
        result = self.env.run()
        self.assertEqual(result.returncode, 1)
        self.assertTrue(self.env.lines()[0].endswith(' error: delegate not found'))

    def test_finds_delegate_in_home_local_bin_without_it_on_path(self):
        (self.env.bin / 'delegate').unlink()
        self.env.install(self.env.home / '.local/bin')
        result = self.env.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('claude:work=metered', self.env.lines()[0])

    def test_unwritable_log_fails_loudly(self):
        self.env.state.parent.mkdir(parents=True)
        self.env.state.write_text('a file where the directory goes')
        result = self.env.run()
        self.assertEqual(result.returncode, 1)
        self.assertIn('cannot write', result.stderr)

    def test_bad_or_tiny_timeout_values_fall_back(self):
        for value in ['soon', '0', '-5']:
            with self.subTest(value):
                self.env.log.unlink(missing_ok=True)
                self.assertEqual(self.env.run(DELEGATE_BUDGET_TIMEOUT=value).returncode, 0)  # fake answers at once

    def test_bare_name_override_works_and_leaves_its_directory_alone(self):
        full = {k: v for k, v in os.environ.items() if k not in ('XDG_STATE_HOME', 'DELEGATE_BUDGET_LOG', 'DELEGATE_SCHEDULED')}
        full.update(HOME=str(self.env.home), PATH=f'{self.env.bin}:/usr/bin:/bin', FAKE_OUT=json.dumps(BUDGET),
                    FAKE_LOG=str(self.env.calls), DELEGATE_BUDGET_LOG='bare.log')
        cwd = self.env.home / 'work'
        cwd.mkdir()
        cwd.chmod(0o755)
        result = subprocess.run([sys.executable, '-I', str(RUNNER)], env=full, cwd=cwd, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len((cwd / 'bare.log').read_text().splitlines()), 1)
        self.assertEqual(cwd.stat().st_mode & 0o777, 0o755)  # not chmodded
        self.assertFalse(self.env.state.exists())

    def test_log_path_follows_xdg_state_home_and_the_test_override(self):
        other = self.env.home / 'xdg'
        result = self.env.run(XDG_STATE_HOME=str(other))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((other / 'delegate/budget.log').exists())
        self.assertFalse(self.env.log.exists())
        override = self.env.home / 'x/own.log'
        self.env.run(DELEGATE_BUDGET_LOG=str(override))
        self.assertTrue(override.exists())


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.env = Env(self)
        self.env.install()
        self.env.state.mkdir(parents=True)

    def test_log_stays_under_200_kb_keeping_the_newest_whole_lines(self):
        old = ''.join('2026-01-01T00:00:00Z old line %05d %s\n' % (i, 'x' * 90) for i in range(2000))  # ~240 KB
        self.env.log.write_text(old)
        self.assertGreater(self.env.log.stat().st_size, 200_000)
        self.assertEqual(self.env.run().returncode, 0)
        size = self.env.log.stat().st_size
        self.assertLessEqual(size, 100_000)
        lines = self.env.lines()
        self.assertIn('claude:work=metered', lines[-1])
        self.assertIn('old line 01999', lines[-2])  # the newest old line survives, the oldest do not
        self.assertNotIn('old line 00000', self.env.log.read_text())
        self.assertTrue(all(line.startswith('2026-') for line in lines))  # no half line left at the cut
        self.assertEqual(self.env.log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in self.env.state.iterdir()), ['budget.log', 'budget.log.lock'])  # no temp

    def test_a_log_under_the_limit_is_not_touched(self):
        old = ''.join('2026-01-01T00:00:00Z old %05d\n' % i for i in range(100))
        self.env.log.write_text(old)
        self.env.run()
        self.assertTrue(self.env.log.read_text().startswith(old))
        self.assertEqual(len(self.env.lines()), 101)

    def test_many_runs_never_pass_the_limit(self):
        self.env.log.write_text('2026-01-01T00:00:00Z ' + 'y' * 150 + '\n' * 1)
        peak = 0
        for _ in range(30):
            self.env.log.write_text(self.env.log.read_text() + ('2026-01-01T00:00:00Z ' + 'z' * 9000 + '\n') * 3)
            self.env.run()
            peak = max(peak, self.env.log.stat().st_size)
        self.assertLessEqual(peak, 200_000)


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


def task_named(name):
    def walk(tasks):
        for task in tasks:
            if task.get('name') == name:
                return task
            found = walk(task.get('block', []))
            if found:
                return found
        return None
    return walk(yaml.safe_load(TASKS.read_text()))


class WiringTests(unittest.TestCase):
    def test_role_includes_the_tasks_and_deploys_the_runner_on_path(self):
        main = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        self.assertTrue(any(t.get('ansible.builtin.include_tasks') == 'delegate_budget.yml' for t in main))
        self.assertEqual(task_named('Deploy delegate-budget-log')['ansible.builtin.copy'],
                         {'src': 'delegate-budget-log.py', 'mode': '0755',
                          'dest': "{{ ansible_facts['user_dir'] }}/.local/bin/delegate-budget-log"})
        self.assertEqual(DEFAULTS['_claude_delegate_budget_hours'], 3)
        guard = task_named('Assert the delegate budget log interval is whole hours')['ansible.builtin.assert']['that'][0]
        pattern = re.search(r"match\('([^']+)'\)", guard).group(1).replace('\\Z', '$')
        for hours, ok in [(1, True), (3, True), (9, True), (24, True), (0, False), (25, False), ('3h', False)]:
            self.assertEqual(bool(re.match(pattern, str(hours))), ok, hours)

    def test_the_enable_task_and_its_warning_ignore_a_unit_that_check_mode_only_reports(self):
        # In `make plan` the unit files are only "would create": the enable task would target a unit that does not exist
        enable = task_named('Enable the delegate budget log timer (Linux)')
        self.assertIn('ansible_check_mode', str(enable.get('when')))
        self.assertIn('_claude_delegate_budget_units is changed', str(enable.get('when')))
        warn = task_named('Warn if the delegate budget log timer could not be enabled (Linux)')
        self.assertIn('ansible_check_mode', str(warn.get('when')))

    def test_timer_service_and_launch_agent_run_the_runner_every_three_hours(self):
        self.assertEqual(task_named('Enable the delegate budget log timer (Linux)')['ansible.builtin.systemd']['name'],
                         'delegate-budget-log.timer')
        with tempfile.TemporaryDirectory() as tmp:
            facts = {'user_dir': '/home/u', 'user_uid': 1000}
            service = render('delegate-budget-log.service.j2', tmp, ansible_managed='managed', ansible_facts=facts)
            timer = render('delegate-budget-log.timer.j2', tmp, ansible_managed='managed', ansible_facts=facts)
            plist = plistlib.loads(render('delegate-budget-log.plist.j2', tmp, ansible_managed='managed',
                                          ansible_facts=facts).encode())
            hourly = render('delegate-budget-log.timer.j2', tmp, ansible_managed='m', _claude_delegate_budget_hours=6)
        self.assertIn('ExecStart=/usr/bin/env python3 -I %h/.local/bin/delegate-budget-log\n', service)
        self.assertIn('Type=oneshot\n', service)
        self.assertIn('TimeoutStartSec=5min\n', service)
        self.assertIn('Environment=PATH=%h/.local/bin:%h/.npm-global/bin:/usr/local/bin:/usr/bin:/bin\n', service)
        for line in ['OnBootSec=5min', 'OnUnitActiveSec=3h', 'WantedBy=timers.target']:
            self.assertIn(line + '\n', timer)
        self.assertIn('OnUnitActiveSec=6h\n', hourly)
        self.assertEqual(plist['Label'], 'com.laptop-setup.delegate-budget-log')
        self.assertEqual(plist['ProgramArguments'],
                         ['/usr/bin/env', 'python3', '-I', '/home/u/.local/bin/delegate-budget-log'])
        self.assertEqual(plist['StartInterval'], 3 * 3600)
        self.assertTrue(plist['EnvironmentVariables']['PATH'].startswith('/home/u/.local/bin:'))
        loader = task_named('Load the delegate budget log LaunchAgent (macOS)')
        self.assertEqual(loader['vars']['_launchd_agent_label'], 'com.laptop-setup.delegate-budget-log')

    def test_timer_is_started_after_the_delegate_command_is_deployed(self):
        names = [t.get('name') for t in yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())]
        self.assertLess(names.index('Deploy the delegate command'), names.index('Delegate budget log every few hours'))

    def test_runner_is_executable_python_that_never_probes_fresh(self):
        text = RUNNER.read_text()
        self.assertTrue(text.startswith('#!/usr/bin/env python3\n'))
        self.assertNotIn('--fresh', text.split('"""', 2)[2])  # the docstring may say so; the code must not use it
        self.assertEqual(len(re.findall(r"\['delegate'", text)), 1)

    def test_rollout_verifies_it_and_smoke_test_reports_it(self):
        rollout = yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())
        self.assertIn('delegate-budget-log', rollout['rollout_catalog']['agents']['verify'])
        smoke = (ROOT / 'scripts/smoke-test.sh').read_text()
        for name in ['com.laptop-setup.delegate-budget-log', 'delegate-budget-log.timer', 'record "delegate-budget-log"']:
            self.assertIn(name, smoke)


class SmokeCheckTests(unittest.TestCase):
    def test_check_needs_the_runner_and_the_timer_or_launch_agent(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Delegate budget log (agents chunk')
        end = source.index('  unset _db_msg\nfi\n', start) + len('  unset _db_msg\nfi\n')
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tools = home / 'bin'
            tools.mkdir()
            for name in ['sed', 'id']:
                (tools / name).symlink_to(shutil.which(name))
            for name, body in {'systemctl': 'exit "$TIMER_RC"', 'launchctl': 'exit "$LAUNCH_RC"'}.items():
                (tools / name).write_text('#!/bin/sh\n' + body + '\n')
                (tools / name).chmod(0o755)

            def run(linux=True, uid0=False, container='', system_only='false', **env):
                values = {'TIMER_RC': '0', 'LAUNCH_RC': '0', **env}
                prelude = (f'record() {{ printf "%s %s %s\\n" "$1" "$2" "${{3:-}}"; }}; IS_LINUX={str(linux).lower()}; '
                           f'CONTAINER={container}; SYSTEM_ONLY={system_only}; ' + ('FAKE_EUID=0; ' if uid0 else ''))
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', prelude + '\n' + source[start:end].replace(
                                            '"$EUID"', '"${FAKE_EUID:-$EUID}"')],  # EUID is read-only
                                        env=dict(os.environ, HOME=directory, PATH=str(tools), **values),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            self.assertIn(f'delegate-budget-log WARN {directory}/.local/bin/delegate-budget-log is missing', run())
            (home / '.local/bin').mkdir(parents=True)
            runner = home / '.local/bin/delegate-budget-log'
            runner.write_text('#!/bin/sh\n')
            runner.chmod(0o755)
            self.assertEqual(run(), 'delegate-budget-log PASS')
            self.assertIn('delegate-budget-log.timer is not active', run(TIMER_RC='3'))
            self.assertEqual(run(linux=False, TIMER_RC='3'), 'delegate-budget-log PASS')  # macOS: no systemd timer
            self.assertIn('com.laptop-setup.delegate-budget-log not loaded', run(linux=False, LAUNCH_RC='113'))
            self.assertEqual(run(uid0=True).split()[1], 'SKIP')
            self.assertEqual(run(container='dev'), '')
            self.assertEqual(run(system_only='true'), '')


if __name__ == '__main__':
    unittest.main()
