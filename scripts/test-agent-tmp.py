#!/usr/bin/env python3
"""Agent temp root on disk (roles/claude/tasks/agent_tmp.yml, docs/agent-config.md § "Agent temp space"): the rendered
Claude settings env, the real agent-tmp-clean against fixture units, its timer and LaunchAgent, the places that name the
same path, and no bare temp files in the scripts that handle secrets."""
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / '.venv/bin/ansible'
DEFAULTS = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())


def render(template, tmp, **variables):
    """Render a claude role template with the role defaults and fixture variables (real Ansible templating)."""
    if not ANSIBLE.exists():
        raise unittest.SkipTest('no .venv ansible')
    vars_file = Path(tmp) / f'vars-{time.monotonic_ns()}.json'
    vars_file.write_text(json.dumps({**DEFAULTS, '_claude_instances': [], **variables}))
    out = Path(tmp) / f'out-{time.monotonic_ns()}'
    result = subprocess.run(
        [str(ANSIBLE), 'localhost', '-m', 'template', '-a', f'src={ROOT}/roles/claude/templates/{template} dest={out}',
         '-e', f'@{vars_file}', '-i', 'localhost,', '-c', 'local'],
        capture_output=True, text=True, timeout=120, cwd=tmp,
        env={**os.environ, 'ANSIBLE_LOCAL_TEMP': tmp, 'ANSIBLE_REMOTE_TEMP': tmp, 'HOME': tmp})
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return out.read_text()


def task_named(path, name):
    def walk(tasks):
        for task in tasks:
            if task.get('name') == name:
                return task
            found = walk(task.get('block', []))
            if found:
                return found
        return None
    return walk(yaml.safe_load((ROOT / path).read_text()))


class SettingsPolicyTests(unittest.TestCase):
    def test_every_instance_gets_the_agent_temp_env_and_no_rm_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = tmp + '/home'
            instances = [home + '/.claude', home + '/.claude-per2', home + '/.claude-work']
            for system, mode in [('Linux', 'bypassPermissions'), ('Darwin', 'bypassPermissions'), ('Linux', 'default')]:
                linux = system == 'Linux'
                for item in instances:
                    with self.subTest(system=system, mode=mode, item=item):
                        data = json.loads(render(
                            'settings-policy.json.j2', tmp, item=item, _claude_instances=instances,
                            claude_default_mode=mode, is_linux=linux, is_macos=not linux,
                            ansible_facts={'user_dir': home, 'user_uid': 1000, 'system': system}))
                        env = data['env']
                        self.assertEqual(env['CLAUDE_CODE_TMPDIR'], home + '/tmp/t')
                        self.assertEqual(env['NODE_COMPILE_CACHE'], home + '/.cache/node-compile-cache')
                        self.assertEqual(env.get('TMPDIR'), home + '/tmp/t' if linux else None)
                        self.assertEqual(env['DISABLE_ERROR_REPORTING'], '1')  # the telemetry env stays
                        # settings rules apply in every mode, and a trailing * matches further arguments: none managed
                        self.assertNotIn('allow', data['permissions'])

    def test_root_is_short_enough_for_claude_and_guarded(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/agent_tmp.yml').read_text())
        guard = tasks[0]['ansible.builtin.assert']['that']
        self.assertIn("(_claude_agent_tmpdir ~ '/claude-' ~ ansible_facts['user_uid']) | length <= 44", guard)
        self.assertNotIn('tags', tasks[0])  # survives --skip-tags always
        self.assertLessEqual(len('/home/abcdefghijklmnop/tmp/t/claude-22753'), 44)
        main = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        names = [t.get('name') for t in main]
        self.assertLess(names.index('Agent temp root on disk, aged after a week'),
                        names.index('Merge security policy into instance settings.json'))
        self.assertNotIn('retire-allow', (ROOT / 'roles/claude/tasks/main.yml').read_text())


CLEAN = ROOT / 'roles/claude/files/agent-tmp-clean.sh'


UID = os.getuid()


class CleanupScriptTests(unittest.TestCase):
    """The real script against a fixture root and home: whole units, kept while anything in them changed, a process or
    a live Claude session uses them, or they are another file system."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=Path.home())  # disk, like the real root
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home = self.base / 'home'
        self.home.mkdir()
        self.root = self.base / 'tmp/t'
        self.root.mkdir(parents=True)

    def make_unit(self, relative, files=('a.txt', '.git/objects/ab/cdef', '.venv/lib/site.py')):
        unit = self.root / relative
        for name in files:
            (unit / name).parent.mkdir(parents=True, exist_ok=True)
            (unit / name).write_text('x')
        old = time.time() - 10 * 86400  # 10 days old by mtime; ctime is now, so the cutoff is set after it
        for path in [unit, *unit.rglob('*')]:
            os.utime(path, (old, old), follow_symlinks=False)
        return unit

    def set_cutoff(self):
        """Everything made so far is older than the returned cutoff; whatever changes after it counts as recent."""
        time.sleep(1.1)
        cutoff = time.time()
        time.sleep(1.1)
        return cutoff

    def live(self, cwd):
        process = subprocess.Popen(['sleep', '120'], cwd=cwd)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def clean(self, cutoff, root=None, expect=0, prefix=(), path=None, args=None, extra_env=None):
        env = dict(os.environ, AGENT_TMP_CLEAN_CUTOFF=str(int(cutoff)), HOME=str(self.home), **(extra_env or {}))
        if path:
            env['PATH'] = path
        result = subprocess.run([*prefix, 'bash', str(CLEAN), *(args or [str(root or self.root), '7'])],
                                capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return result.stdout

    def test_units_go_whole_and_only_when_nothing_in_them_changed_and_no_process_works_there(self):
        old_unit = self.make_unit('old-worktree')
        touched = self.make_unit('worktree-in-use')
        busy = self.make_unit('venv-cwd')
        mine = f'claude-{UID}'
        session_old = self.make_unit(f'{mine}/-home-u-src/session-old/scratchpad/wt')
        session_new = self.make_unit(f'{mine}/-home-u-src/session-new/scratchpad/wt')
        stray = self.make_unit(f'{mine}/bash-edit-diff')
        outside = self.base / 'outside'
        self.make_unit('../../outside')
        (self.root / 'link').symlink_to(outside)
        cutoff = self.set_cutoff()
        (touched / '.venv/lib/site.py').write_text('today')  # one file changed after the cutoff
        (session_new / 'a.txt').write_text('today')
        sleeper = self.live(busy / '.git')
        out = self.clean(cutoff)
        self.assertFalse(old_unit.exists(), out)  # all old: the whole unit goes
        self.assertTrue((touched / '.git/objects/ab/cdef').exists())  # kept whole, its old files included
        self.assertTrue((busy / 'a.txt').exists())  # a live process's cwd
        self.assertFalse((self.root / mine / '-home-u-src/session-old').exists())
        self.assertTrue((session_new / '.git/objects/ab/cdef').exists())
        self.assertFalse(stray.exists())
        self.assertTrue((self.root / mine).is_dir())  # Claude's per-uid dir is never a unit
        self.assertFalse((self.root / 'link').is_symlink())  # the link goes, as a link
        self.assertTrue((outside / 'a.txt').exists())  # its target stays
        sleeper.kill()
        sleeper.wait()
        self.clean(cutoff)
        self.assertFalse(busy.exists())  # no longer in use
        self.clean(time.time() + 5)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [mine])

    def test_only_this_users_claude_dir_is_split_into_sessions(self):
        clone = self.make_unit('claude-skills')  # a clone, not Claude's tree: one unit
        other = self.make_unit(f'claude-{UID + 1}/-p/s')
        cutoff = self.set_cutoff()
        (clone / 'a.txt').write_text('today')
        (other / 'a.txt').write_text('today')
        self.clean(cutoff)
        for path in [clone / '.git/objects/ab/cdef', clone / '.venv/lib/site.py', other / '.git/objects/ab/cdef']:
            self.assertTrue(path.exists(), path)  # nothing emptied file by file

    def test_a_process_in_a_directory_between_root_and_the_unit_keeps_it(self):
        session = self.make_unit(f'claude-{UID}/-home-u-src/session-a')
        cutoff = self.set_cutoff()
        self.live(session.parent)  # Claude works in its project directory, not its session's
        self.clean(cutoff)
        self.assertTrue((session / 'a.txt').exists())

    def test_a_cwd_with_a_newline_in_its_name_still_counts(self):
        unit = self.make_unit('a\nb')
        cutoff = self.set_cutoff()
        self.live(unit / '.git')
        self.clean(cutoff)
        self.assertTrue((unit / 'a.txt').exists())

    def test_a_ctime_only_change_counts_as_recent(self):
        unit = self.make_unit('unpacked')
        cutoff = self.set_cutoff()
        old = time.time() - 10 * 86400
        os.utime(unit / 'a.txt', (old, old))  # mtime stays old, ctime is now: an archive unpacked today
        self.clean(cutoff)
        self.assertTrue((unit / '.git/objects/ab/cdef').exists())
        # BSD find's -cnewer compares with the reference's ctime (now), so only -newercm is portable; GNU passes either
        text = CLEAN.read_text()
        self.assertIn('\\( -newermm "$ref" -o -newercm "$ref" \\)', text)
        self.assertNotIn('-cnewer', text)

    def test_a_failed_removal_exits_1_and_the_other_units_still_go(self):
        stuck = self.make_unit('stuck')
        gone = self.make_unit('gone')
        if sys.platform == 'darwin':  # remove() runs /usr/bin/find -x -delete there (PATH is pinned): a locked file
            subprocess.run(['chflags', 'uchg', str(stuck / 'a.txt')], check=True)
            self.addCleanup(subprocess.run, ['chflags', 'nouchg', str(stuck / 'a.txt')])
            path = None
        else:  # a fake rm that fails for this unit
            bin_dir = self.base / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'rm').write_text('#!/bin/sh\ncase "$*" in *stuck*) exit 1;; esac\nexec ' + shutil.which('rm')
                                        + ' "$@"\n')
            (bin_dir / 'rm').chmod(0o755)
            path = f'{bin_dir}:{os.environ["PATH"]}'
        cutoff = self.set_cutoff()
        self.clean(cutoff, expect=1, path=path)
        self.assertTrue(stuck.exists())
        self.assertFalse(gone.exists())

    @unittest.skipIf(sys.platform == 'darwin', 'PATH is pinned to the system tools there')
    def test_a_process_that_enters_a_unit_during_the_scan_keeps_it(self):
        late = self.make_unit('late')
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        pid_file = self.base / 'late.pid'
        # a fake find: while the unit's age is checked, a process starts working in it
        (bin_dir / 'find').write_text(
            f'#!/bin/bash\nif [ "$1" = {late} ] && [ ! -e {pid_file} ]; then\n'
            f'  (cd "$1" && exec sleep 120) </dev/null >/dev/null 2>&1 & echo $! > {pid_file}\nfi\n'
            f'exec {shutil.which("find")} "$@"\n')
        (bin_dir / 'find').chmod(0o755)
        cutoff = self.set_cutoff()
        try:
            self.clean(cutoff, path=f'{bin_dir}:{os.environ["PATH"]}')
            self.assertTrue((late / 'a.txt').exists())
        finally:
            if pid_file.exists():
                os.kill(int(pid_file.read_text()), 9)

    def test_a_session_resumed_during_the_scan_keeps_its_directory(self):
        late = self.make_unit(f'claude-{UID}/-home-u-src/resumed')
        sleeper = self.live(self.base)
        sessions = self.home / '.claude/sessions'
        sessions.mkdir(parents=True)
        # a find wrapper: while the session's age is checked, Claude resumes it (its process works elsewhere). An
        # exported bash function, since the script pins PATH on darwin and a fake find on PATH would never run.
        record = json.dumps({'pid': sleeper.pid, 'sessionId': 'resumed'})
        wrapper = (f'() {{ if [ "$1" = {shlex.quote(str(late))} ]; then printf %s {shlex.quote(record)} '
                   f'> {shlex.quote(str(sessions))}/1.json; fi; command find "$@"; }}')
        cutoff = self.set_cutoff()
        self.clean(cutoff, extra_env={'BASH_FUNC_find%%': wrapper})
        self.assertTrue((late / 'a.txt').exists())

    def test_escaped_lsof_cwds_keep_every_unit_they_could_name(self):
        """macOS lsof prints a newline in a cwd as the two characters \\n (also \\t, \\\\, \\xNN): kept on the safe side."""
        text = CLEAN.read_text()
        self.assertIn('$darwin && PATH=/usr/bin:/bin:/usr/sbin:/sbin', text)  # never Homebrew's GNU stat, date, find
        start = text.index('in_use() {')
        function = text[start:text.index('\n}\n', start) + 3]
        root = '/r/tmp/t'
        cases = [(r'/r/tmp/t/a\nb/.git', '/r/tmp/t/a\nb', 0), (r'/r/tmp/t/a\nb', '/r/tmp/t/a', 0),  # same prefix: kept
                 (r'/r/tmp/t/x\tb', '/r/tmp/t/other', 1), (r'/r/tmp/t/claude-1/-p\\q', '/r/tmp/t/claude-1/-p/s', 0),
                 (r'/elsewhere/a\nb', '/r/tmp/t/a', 1), ('/r/tmp/t/plain', '/r/tmp/t/plainer', 1)]
        for cwd, unit, expected in cases:
            with self.subTest(cwd=cwd, unit=unit):
                script = f'root={shlex.quote(root)}; cwds=({shlex.quote(cwd)}); {function}\nin_use "$1"'
                result = subprocess.run(['bash', '-c', script, 'x', unit], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_a_live_but_idle_claude_session_keeps_its_directory(self):
        project = f'claude-{UID}/-home-u-src'
        live = self.make_unit(f'{project}/11111111-2222-3333-4444-555555555555')
        dead = self.make_unit(f'{project}/66666666-7777-8888-9999-000000000000')
        reused = self.make_unit(f'{project}/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')
        cutoff = self.set_cutoff()
        process = self.live(self.base)
        start = Path(f'/proc/{process.pid}/stat').read_text().rsplit(') ', 1)[1].split()[19] \
            if Path(f'/proc/{process.pid}/stat').exists() else ''
        for home, sid, pid, proc_start in [('.claude-per2', live.name, process.pid, start),
                                           ('.claude', dead.name, 2 ** 22 + 7, ''),  # no such process
                                           ('.claude', reused.name, process.pid, '1')]:  # pid reused: start differs
            sessions = self.home / home / 'sessions'
            sessions.mkdir(parents=True, exist_ok=True)
            (sessions / f'{pid}.json').write_text(json.dumps(
                {'pid': pid, 'sessionId': sid, 'cwd': '/home/u/src', 'procStart': proc_start, 'kind': 'interactive'}))
        key = self.home / '.claude/sessions' / f'{process.pid}.0123abcd.key'
        key.write_text('secret')
        key.chmod(0)  # never opened: only *.json files are read
        self.clean(cutoff)
        self.assertTrue((live / 'a.txt').exists())
        self.assertFalse(dead.exists())
        if start:  # Linux: procStart is checked
            self.assertFalse(reused.exists())

    @unittest.skipUnless(shutil.which('unshare') and Path('/proc/self/stat').exists(), 'Linux user namespaces')
    def test_mount_points_and_other_file_systems_are_never_entered(self):
        mounted = self.make_unit('mounted')
        nested = self.make_unit('nested')
        (nested / 'mnt').mkdir()
        cutoff = int(time.time()) + 60  # mounting makes new ctimes: a cutoff ahead makes everything count as old
        probe = subprocess.run(['unshare', '--user', '--map-root-user', '--mount', 'true'], capture_output=True)
        if probe.returncode:
            self.skipTest('no unprivileged user namespaces')
        script = (f'mount -t tmpfs none {shlex.quote(str(mounted))} && echo keep > {shlex.quote(str(mounted))}/data && '
                  f'mount -t tmpfs none {shlex.quote(str(nested / "mnt"))} && echo keep > {shlex.quote(str(nested))}/mnt/data; '
                  f'AGENT_TMP_CLEAN_CUTOFF={int(cutoff)} HOME={shlex.quote(str(self.home))} bash {shlex.quote(str(CLEAN))} '
                  f'{shlex.quote(str(self.root))} 7; echo "rc=$?"; cat {shlex.quote(str(mounted))}/data '
                  f'{shlex.quote(str(nested))}/mnt/data')
        result = subprocess.run(['unshare', '--user', '--map-root-user', '--mount', 'sh', '-c', script],
                                capture_output=True, text=True, timeout=60)
        self.assertIn('rc=1', result.stdout, result.stderr)  # the nested mount stops that unit's removal
        self.assertEqual(result.stdout.split('rc=1', 1)[1].split(), ['keep', 'keep'], result.stderr)

    def test_claude_only_ages_just_this_users_claude_tree_in_a_shared_root(self):
        # the shared /tmp: Claude Code's scratch of sessions started without CLAUDE_CODE_TMPDIR is aged there, nothing
        # else in it (the owner's files, other users', the system's)
        shared = self.base / 'shared'
        mine = f'claude-{UID}'
        other_files = self.make_unit('../../shared/tmp.owner')
        dead = self.make_unit(f'../../shared/{mine}/-home-u-src/dead-session/scratchpad/wt')
        stray = self.make_unit(f'../../shared/{mine}/fswatch-probe-x')
        idle = self.make_unit(f'../../shared/{mine}/-home-u-src/live-session/scratchpad')
        (self.home / '.claude/sessions').mkdir(parents=True)
        sleeper = self.live(self.base)
        (self.home / '.claude/sessions/1.json').write_text(
            json.dumps({'pid': sleeper.pid, 'sessionId': 'live-session'}))
        cutoff = self.set_cutoff()
        self.clean(cutoff, args=['--claude-only', str(shared), '2'])
        self.assertTrue((other_files / 'a.txt').exists())  # not Claude's: never touched
        self.assertFalse((shared / mine / '-home-u-src/dead-session').exists())
        self.assertFalse(stray.exists())
        self.assertTrue((idle / 'a.txt').exists())  # a live session, however idle
        self.assertTrue((shared / mine).is_dir())

    def test_claude_only_follows_a_root_that_is_a_link(self):
        # macOS: /tmp is a link to private/tmp, where Claude Code's tree really is
        dead = self.make_unit(f'../../private/tmp/claude-{UID}/-p/dead')
        owner = self.make_unit('../../private/tmp/owner-files')
        (self.base / 'tmp-link').symlink_to(self.base / 'private/tmp')
        cutoff = self.set_cutoff()
        self.clean(cutoff, args=['--claude-only', str(self.base / 'tmp-link'), '2'])
        self.assertFalse(dead.exists())
        self.assertTrue((owner / 'a.txt').exists())  # not Claude's
        self.clean(cutoff, args=[str(self.base / 'tmp-link'), '7'])  # any other root: a link is not followed
        self.assertTrue((owner / 'a.txt').exists())

    def test_claude_only_skips_a_claude_dir_that_is_a_link(self):
        shared = self.base / 'shared'
        shared.mkdir()
        target = self.make_unit('../../target/-p/s')
        (shared / f'claude-{UID}').symlink_to(self.base / 'target')
        cutoff = self.set_cutoff()
        self.clean(cutoff, args=['--claude-only', str(shared), '2'])
        self.assertTrue((target / 'a.txt').exists())
        self.assertTrue((shared / f'claude-{UID}').is_symlink())

    def test_every_group_runs_and_the_worst_status_wins(self):
        shared = self.base / 'shared'
        dead = self.make_unit(f'../../shared/claude-{UID}/-p/dead')
        stuck = self.make_unit('stuck')
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'rm').write_text('#!/bin/sh\ncase "$*" in *stuck*) exit 1;; esac\nexec ' + shutil.which('rm')
                                    + ' "$@"\n')
        (bin_dir / 'rm').chmod(0o755)
        path = None if sys.platform == 'darwin' else f'{bin_dir}:{os.environ["PATH"]}'
        if sys.platform == 'darwin':
            subprocess.run(['chflags', 'uchg', str(stuck / 'a.txt')], check=True)
            self.addCleanup(subprocess.run, ['chflags', 'nouchg', str(stuck / 'a.txt')])
        cutoff = self.set_cutoff()
        self.clean(cutoff, expect=1, path=path, args=[str(self.root), '7', '--claude-only', str(shared), '2'])
        self.assertTrue(stuck.exists())
        self.assertFalse(dead.exists())  # the second group ran although the first failed
        # a bad later group is a usage error, found before any group is cleaned
        left = self.make_unit('left')
        for bad in ([str(shared), 'x'], ['--claude-only'], ['--dry-run'], [str(shared)]):
            result = subprocess.run(['bash', str(CLEAN), str(self.root), '7', *bad], capture_output=True, text=True,
                                    timeout=60, env=dict(os.environ, HOME=str(self.home),
                                                         AGENT_TMP_CLEAN_CUTOFF=str(int(time.time() + 5))))
            self.assertEqual(result.returncode, 2, bad)
            self.assertTrue(left.exists(), bad)

    def test_refuses_home_and_relative_roots_and_ignores_a_missing_root(self):
        # the home is the one the script sees (HOME below); /tmp and /var/tmp are links on macOS, refused by name too
        for args in [[str(self.home), '7'], ['tmp/t', '7'], [str(self.root), '0'], [str(self.root), 'x'], ['/', '7'],
                     ['/tmp', '7'], ['/var/tmp', '7'], ['/private/tmp', '7'], ['--claude-only', '/', '7'],
                     ['--claude-only', str(self.home), '7'], [str(self.root), '213503982334601'],
                     [str(self.root), '7', str(self.root), '100000']]:
            # a cutoff at the epoch: should a guard ever break, nothing in a real root is old enough to go
            result = subprocess.run(['bash', str(CLEAN), *args], capture_output=True, text=True, timeout=60,
                                    env=dict(os.environ, AGENT_TMP_CLEAN_CUTOFF='0', HOME=str(self.home)))
            self.assertEqual(result.returncode, 2, args)
        self.assertEqual(self.clean(time.time(), root=self.root / 'missing'), '')


class CleanupWiringTests(unittest.TestCase):
    def test_fresh_chrome_clone_check_does_not_rescue_missing_plist(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks = [task_named('roles/claude/tasks/agent_tmp.yml', name) for name in (
                'Deploy the Chrome clone cleanup LaunchAgent (macOS)', 'Load the Chrome clone cleanup LaunchAgent (macOS)')]
            role = ROOT / 'roles/claude'
            tasks[0]['ansible.builtin.template']['src'] = str(role / 'templates/chrome-clone-clean.plist.j2')
            play = Path(tmp) / 'play.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'tasks': tasks, 'vars': {
                **DEFAULTS, 'role_path': str(role), 'ansible_facts': {'user_dir': tmp, 'user_uid': 4242},
                '_launchd_agent_launchctl': '/usr/bin/true'}}]))
            result = subprocess.run([ANSIBLE.with_name('ansible-playbook'), '-i', 'localhost,', '-c', 'local',
                                     '--check', play], cwd=tmp, capture_output=True, text=True, timeout=120,
                                    env={**os.environ, 'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('rescued=0', result.stdout)
            self.assertIn('would be bootstrapped', result.stdout)

    def test_tmpfiles_rule_only_creates_the_root(self):
        task = task_named('roles/claude/tasks/agent_tmp.yml', 'Deploy the agent temp tmpfiles config (Linux)')
        self.assertEqual(task['ansible.builtin.copy']['dest'],
                         "{{ ansible_facts['user_dir'] }}/.config/user-tmpfiles.d/agent-tmp.conf")
        from jinja2 import Environment, StrictUndefined
        text = Environment(undefined=StrictUndefined).from_string(task['ansible.builtin.copy']['content']).render(
            ansible_managed='managed', _claude_agent_tmpdir='/home/u/tmp/t')
        self.assertEqual(text.splitlines()[-1], 'd /home/u/tmp/t 0700 - - -')  # no age: tmpfiles ages file by file

    def test_timer_service_and_launch_agent_run_the_script_on_the_same_root(self):
        install = task_named('roles/claude/tasks/agent_tmp.yml', 'Deploy agent-tmp-clean')
        self.assertEqual(install['ansible.builtin.copy'], {'src': 'agent-tmp-clean.sh', 'mode': '0755',
                         'dest': "{{ ansible_facts['user_dir'] }}/.local/bin/agent-tmp-clean"})
        timer = task_named('roles/claude/tasks/agent_tmp.yml', 'Enable the agent temp cleanup timer (Linux)')
        self.assertEqual(timer['ansible.builtin.systemd']['name'], 'agent-tmp-clean.timer')
        with tempfile.TemporaryDirectory() as tmp:
            facts = {'user_dir': '/home/u', 'user_uid': 1000}
            service = render('agent-tmp-clean.service.j2', tmp, ansible_managed='managed', ansible_facts=facts)
            timer_unit = render('agent-tmp-clean.timer.j2', tmp, ansible_managed='managed', ansible_facts=facts)
            plist = plistlib.loads(render('agent-tmp-clean.plist.j2', tmp, ansible_managed='managed',
                                          ansible_facts=facts).encode())
        self.assertIn('ExecStart=/bin/bash %h/.local/bin/agent-tmp-clean /home/u/tmp/t 7 --claude-only /tmp 2\n', service)
        self.assertIn('Type=oneshot\n', service)
        for line in ['OnCalendar=daily', 'Persistent=true', 'WantedBy=timers.target']:
            self.assertIn(line + '\n', timer_unit)
        self.assertEqual(plist['Label'], 'com.laptop-setup.agent-tmp-clean')
        self.assertEqual(plist['ProgramArguments'], ['/bin/bash', '/home/u/.local/bin/agent-tmp-clean', '/home/u/tmp/t', '7',
                                                     '--claude-only', '/tmp', '2'])
        self.assertEqual(plist['StartCalendarInterval'], {'Hour': 12, 'Minute': 30})
        loader = task_named('roles/claude/tasks/agent_tmp.yml', 'Load the agent temp cleanup LaunchAgent (macOS)')
        self.assertEqual(loader['vars']['_launchd_agent_label'], 'com.laptop-setup.agent-tmp-clean')
        smoke = (ROOT / 'scripts/smoke-test.sh').read_text()
        for name in ['com.laptop-setup.agent-tmp-clean', 'user-tmpfiles.d/agent-tmp.conf', 'agent-tmp-clean.timer',
                     '_at="$HOME/tmp/t"']:
            self.assertIn(name, smoke)
        self.assertIn('agent-tmp', yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())
                      ['rollout_catalog']['agents']['verify'])


class SamePathTests(unittest.TestCase):
    def test_every_consumer_names_the_same_root(self):
        self.assertEqual(DEFAULTS['_claude_agent_tmpdir'], "{{ ansible_facts['user_dir'] }}/tmp/t")
        zshrc = (ROOT / 'roles/dotfiles/templates/zshrc.j2').read_text()
        self.assertIn('agent_tmpdir() { mkdir -p -m 700 "$HOME/tmp/t" && export TMPDIR="$HOME/tmp/t"; }', zshrc)
        for launcher in ['owork', 'oper', 'gper', 'gper2']:  # subshells, so TMPDIR stays with the agent they start
            body = zshrc[zshrc.index(launcher + '() ('):]
            body = body[:body.index('command ')]
            self.assertIn('agent_tmpdir || return 1', body, launcher)
        hook = (ROOT / 'roles/dotfiles/files/git-template-commit-msg').read_text()
        self.assertIn('"$HOME"/tmp/t/*)', hook)
        self.assertNotRegex(hook, r'"\$HOME"/tmp/\*')  # not all of ~/tmp: real clones live there
        self.assertIn('~/tmp/t', (ROOT / 'roles/common/files/agent-baseline.md').read_text())
        with tempfile.TemporaryDirectory() as tmp:
            unit = render('agent-getty@.service.j2', tmp, ansible_managed='managed',
                          ansible_facts={'user_dir': '/home/u', 'user_uid': 1000})
        for line in ['Environment=TMPDIR=/home/u/tmp/t', 'Environment=NODE_COMPILE_CACHE=%h/.cache/node-compile-cache',
                     'ExecStartPre=/usr/bin/mkdir -p -m 0700 /home/u/tmp/t']:
            self.assertIn(line + '\n', unit)

    def test_no_session_wide_tmpdir(self):
        """Only agents move: no environment.d TMPDIR, and the shells export none."""
        tasks = (ROOT / 'roles/dotfiles/tasks/main.yml').read_text()
        self.assertNotRegex(tasks, r'(?m)^\s*content: "TMPDIR=')
        for rc in ['zshrc.j2', 'bashrc.j2']:
            text = (ROOT / 'roles/dotfiles/templates' / rc).read_text()
            self.assertNotRegex(text, r'(?m)^export TMPDIR=')
            self.assertIn('export NODE_COMPILE_CACHE="$HOME/.cache/node-compile-cache"', text)
        wrapper = (ROOT / 'scripts/verify-ansible-args.sh').read_text()
        self.assertRegex(wrapper, r'(?m)^unset TMPDIR TEMP TMP ')


# Scripts that put secret or vault-derived data in temp files: the private runtime dir, never $TMPDIR (agents set it).
SECRET_SCRIPTS = ['scripts/setup-yubikeys.sh', 'scripts/vault-import.sh', 'scripts/vault-init.sh',
                  'scripts/vault-shared.sh', 'scripts/yubikey-lib.sh', 'scripts/write-vault-pass.sh',
                  'scripts/ssh-keys.sh',
                  'scripts/github-ssh-keys.sh', 'scripts/vault-merge.py', 'scripts/vault-set-acli-token.py',
                  'scripts/vault-set-gh-review-token.py', 'scripts/vault-set-signing-key.py', 'scripts/chrome-bookmarks-install.py',
                  'scripts/chrome-bookmarks-backup.py', 'scripts/chrome-bookmarks-curated.py']
BARE_SHELL = re.compile(r'mktemp(\s+-[dtu]+)*\s*(\)|$|;|\|)|mktemp[^)\n]*\$\{?TMPDIR')
BARE_PYTHON = re.compile(r'tempfile\.(mkstemp|mkdtemp|NamedTemporaryFile|TemporaryDirectory|TemporaryFile|'
                         r'SpooledTemporaryFile)\((?![^)]*\bdir=)')


def bare_temp_files(path, text):
    pattern = BARE_PYTHON if path.endswith('.py') else BARE_SHELL
    return [f'{path}:{n}: {line.strip()}' for n, line in enumerate(text.splitlines(), 1)
            if pattern.search(line) and not line.lstrip().startswith('#')]


class SecretTempTests(unittest.TestCase):
    def test_secret_scripts_create_no_temp_file_in_tmpdir(self):
        for path in SECRET_SCRIPTS:
            self.assertTrue((ROOT / path).exists(), path)
            self.assertEqual(bare_temp_files(path, (ROOT / path).read_text()), [])

    def test_the_guard_catches_bare_temp_files(self):
        for line in ['x=$(mktemp)', 'd=$(mktemp -d)', 'f=$(mktemp "${TMPDIR:-/tmp}/x.XXXXXX")', 'f=$(mktemp -t)']:
            self.assertTrue(bare_temp_files('a.sh', line), line)
        for line in ['x=$(mktemp "$S/.vault.XXXXXX")', 'p=$(mktemp "${secret_tmp%/}/v.XXXXXX")']:
            self.assertFalse(bare_temp_files('a.sh', line), line)
        for line in ['with tempfile.TemporaryDirectory() as d:', 'fd, t = tempfile.mkstemp(prefix="x")']:
            self.assertTrue(bare_temp_files('a.py', line), line)
        self.assertFalse(bare_temp_files('a.py', 'fd, t = tempfile.mkstemp(dir=parent, prefix="x")'))

    def test_secret_temp_dir_is_private_runtime_dir_on_linux(self):
        for path in ['scripts/vault-import.sh', 'scripts/setup-yubikeys.sh']:
            text = (ROOT / path).read_text()
            self.assertRegex(text, r'secret_tmp=/run/user/\$\(id -u\)\n\s*\[\[ -d \$_?secret_tmp && -O \$_?secret_tmp \]\] '
                                   r'\|\| _?secret_tmp=\$\(getconf DARWIN_USER_TEMP_DIR', path)
        if not Path(f'/run/user/{os.getuid()}').is_dir():
            return
        probe = ('secret_tmp=/run/user/$(id -u)\n[[ -d $secret_tmp && -O $secret_tmp ]] || '
                 'secret_tmp=$(getconf DARWIN_USER_TEMP_DIR 2>/dev/null) || secret_tmp=/tmp\necho "$secret_tmp"')
        out = subprocess.run(['bash', '-c', probe], env=dict(os.environ, TMPDIR=str(Path.home() / 'tmp/t')),
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, f'/run/user/{os.getuid()}')


if __name__ == '__main__':
    unittest.main()
