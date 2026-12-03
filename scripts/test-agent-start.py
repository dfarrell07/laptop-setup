#!/usr/bin/env python3
"""agent-start (docs/agent-start.md): the rendered script against stub harnesses on a private tmux socket (refusals,
the session's environment, prompt delivery, naming, worktrees, list/status/stop/reap, the Linux and macOS start paths),
its smoke check, and the machine facts the common role writes. Real Ansible engine and tmux, no host changes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))
VARS_FILES = ['default.config.yml', 'group_vars/all/vars.yml', 'roles/dotfiles/defaults/main.yml',
              'roles/claude/defaults/main.yml']
TMUX = shutil.which('tmux')
MARKER = 'SECRET-PROMPT-TEXT-7f3a'


def play(out, tasks, extra=None):
    book = [{'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['min'],
             'vars_files': [str(ROOT / p) for p in VARS_FILES], 'tasks': tasks}]
    path = Path(out) / f'play-{time.monotonic_ns()}.yml'
    path.write_text(yaml.safe_dump(book))
    extra_file = path.with_suffix('.json')
    extra_file.write_text(json.dumps(extra or {}))
    return subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', '-e', f'@{extra_file}', str(path)], cwd=ROOT,
                          env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                          capture_output=True, text=True, timeout=180)


def wait_for(check, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


def git(*args, cwd):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args], cwd=cwd, check=True,
                   capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1'))


STUB = '''#!/bin/bash
# a harness: records its arguments (NUL-separated) and environment, then waits
d=$HOME/calls/{name}-$$
mkdir -p "$d"
printf '%s\\0' "$@" > "$d/argv"
env > "$d/env"
pwd -P > "$d/cwd"
exec sleep 300
'''


@unittest.skipUnless(TMUX, 'tmux not installed')
class AgentStartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name)
        homes = cls.out / 'homes'
        tasks = [{'name': f'render {dest}', 'ansible.builtin.template': {
            'src': str(ROOT / 'roles/claude/templates/agent-start.j2'), 'dest': str(cls.out / dest), 'mode': '0755'},
            'vars': extra} for dest, extra in [('agent-start', {}), ('agent-start-cap2', {'agent_start_max_sessions': 2})]]
        result = play(cls.out, tasks, {
            'claude_default_config_dir': str(homes / 'claude'), 'claude_work_config_dir': str(homes / 'claude-work'),
            'claude_runtime_config_dir': str(homes / 'runtime'), 'codex_work_config_dir': str(homes / 'codex'),
            'codex_personal_config_dir': str(homes / 'codex personal')})
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(dir=self.out))
        self.home = self.work / 'home'
        homes = self.out / 'homes'
        shutil.rmtree(homes, ignore_errors=True)
        for d in ('claude', 'claude-work', 'runtime', 'codex', 'codex personal'):
            (homes / d).mkdir(parents=True)
        (homes / 'claude/settings.json').write_text('{"remoteControlAtStartup": true}\n')
        (homes / 'runtime/work-env').write_text(
            f'export CLAUDE_CONFIG_DIR={homes}/claude-work\nexport CLAUDE_CODE_USE_VERTEX=1\n'
            'export ANTHROPIC_VERTEX_PROJECT_ID=work-project\n')
        (self.home / '.gemini').mkdir(parents=True)
        self.machine('work')
        self.bin = self.work / 'bin'
        self.bin.mkdir()
        for name in ('claude', 'codex', 'agy'):
            (self.bin / name).write_text(STUB.format(name=name))
        # tmux and systemd-run record how they are called; the real tmux does the work
        (self.bin / 'tmux').write_text(f'#!/bin/bash\nprintf "%s\\0" "$@" >> "$HOME/tmux-argv"\nexec {TMUX} "$@"\n')
        (self.bin / 'systemd-run').write_text(
            '#!/bin/bash\necho "$*" >> "$HOME/systemd-run.log"\n'
            'while [ "$1" != -- ] && [ "$1" != true ]; do shift; done\n[ "$1" = true ] && exit 0\nshift\nexec "$@"\n')
        (self.bin / 'uname').write_text('#!/bin/sh\necho Linux\n')
        for f in self.bin.iterdir():
            f.chmod(0o755)
        self.tmux_dir = Path(tempfile.mkdtemp(dir='/tmp'))  # short: macOS caps socket paths at 104 characters
        self.addCleanup(shutil.rmtree, self.tmux_dir, True)
        self.addCleanup(subprocess.run, [TMUX, '-L', 'agent-start', 'kill-server'], env=self.env(), capture_output=True)
        self.dir = self.work / 'my.proj'
        self.dir.mkdir()
        self.prompt = self.work / 'task.md'
        self.prompt.write_text(f'-Do the thing. {MARKER}\n')

    def machine(self, profile):
        facts = self.home / '.local/share/laptop-setup'
        facts.mkdir(parents=True, exist_ok=True)
        (facts / 'machine.json').write_text(json.dumps({'profile': profile, 'work_orgs': []}, indent=2) + '\n')

    def env(self, **extra):
        env = {'HOME': str(self.home), 'PATH': f'{self.bin}:/usr/local/bin:/usr/bin:/bin', 'TMUX_TMPDIR': str(self.tmux_dir),
               'LANG': 'C.UTF-8', 'USER': 'someone', 'TERM': 'xterm',
               # the caller's own account, session and messaging variables, which a started session must not get
               'CLAUDE_CODE_USE_VERTEX': '1', 'ANTHROPIC_VERTEX_PROJECT_ID': 'caller-project',
               'GOOGLE_APPLICATION_CREDENTIALS': '/caller/creds.json', 'OPENAI_API_KEY': 'caller-key',
               'CLAUDE_CONFIG_DIR': '/caller/claude', 'CLAUDE_CODE_SESSION_ID': 'caller-session-1',
               'AGENT_DATA_GROUP': 'personal', 'CLAUDECODE': '1'}
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def start(self, *args, script='agent-start', cwd=None, **env):
        return subprocess.run(['/bin/bash', str(self.out / script), *args], env=self.env(**env), capture_output=True,
                              text=True, cwd=cwd or self.work, timeout=60)

    def run_args(self, pair='claude/personal', group='work', name='t1', extra=(), dir=None):
        return ['run', '--pair', pair, '--group', group, '--dir', str(dir or self.dir), '--name', name,
                '--prompt-file', str(self.prompt), *extra]

    def started(self, *args, **kw):
        result = self.start(*self.run_args(*args, **kw))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def call(self, harness):
        """The one recorded start of a stub harness: argv, environment and working directory."""
        calls = self.home / 'calls'
        self.assertTrue(wait_for(lambda: calls.exists() and any(
            (c / 'cwd').exists() for c in calls.glob(f'{harness}-*'))), 'harness never started')
        (call,) = [c for c in calls.glob(f'{harness}-*') if (c / 'cwd').exists()]
        env = dict(line.split('=', 1) for line in (call / 'env').read_text().splitlines() if '=' in line)
        return (call / 'argv').read_text().split('\0')[:-1], env, (call / 'cwd').read_text().strip()

    def sessions(self):
        r = subprocess.run([TMUX, '-L', 'agent-start', 'list-sessions', '-F', '#{session_name}'], env=self.env(),
                           capture_output=True, text=True)
        return r.stdout.split()

    def state(self):
        return self.home / '.local/state/agent-start'

    # --- refusals: each one starts nothing ---

    def refused(self, result, text):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(text, result.stderr)
        self.assertEqual(self.sessions(), [])
        self.assertFalse((self.home / 'calls').exists())

    def test_nested_callers_are_refused(self):
        self.refused(self.start(*self.run_args(), DELEGATE_DEPTH='1'), 'DELEGATE_DEPTH is set')
        self.refused(self.start(*self.run_args(), AGENT_START_DEPTH='1'), 'AGENT_START_DEPTH is set')
        self.refused(self.start('stop', 'x', DELEGATE_DEPTH='1'), 'DELEGATE_DEPTH is set')
        self.refused(self.start('reap', AGENT_START_DEPTH='1'), 'AGENT_START_DEPTH is set')
        runs = self.home / '.cache/delegate/runs/r1'
        runs.mkdir(parents=True)
        self.refused(self.start(*self.run_args(), cwd=runs), "inside delegate's runs")
        self.refused(self.start(*self.run_args(dir=runs)), "--dir is inside delegate's runs")

    def test_pairs_not_possible_here_are_refused(self):
        for pair in ('claude/personal2', 'codex/personal2'):
            self.refused(self.start(*self.run_args(pair)), "another person's account")
        self.refused(self.start(*self.run_args('claude/team')), "unknown pair 'claude/team'")
        self.refused(self.start(*self.run_args('claude/work', 'personal')), 'does not take --group personal')
        (self.out / 'homes/runtime/work-env').unlink()
        self.refused(self.start(*self.run_args('claude/work')), 'claude/work is not set up here')
        self.machine('personal')
        self.refused(self.start(*self.run_args('codex/work')), 'codex/work runs only on a profile: work machine')
        shutil.rmtree(self.out / 'homes/codex personal')
        self.refused(self.start(*self.run_args('codex/personal')), 'codex/personal is not configured here')
        (self.bin / 'agy').unlink()
        self.refused(self.start(*self.run_args('agy/personal')), 'agy not on PATH')

    def test_claude_work_needs_a_work_machine_and_missing_facts_mean_work(self):
        self.machine('personal')
        self.refused(self.start(*self.run_args('claude/work')), 'claude/work runs only on a profile: work machine')
        (self.home / '.local/share/laptop-setup/machine.json').unlink()
        self.started('claude/work')

    def test_bad_requests_are_refused(self):
        self.refused(self.start(*self.run_args(dir=self.work / 'missing')), 'does not exist')
        self.refused(self.start(*self.run_args(group='team')), '--group must be work or personal')
        self.refused(self.start(*self.run_args(name='a b')), '--name may hold only')
        self.refused(self.start(*self.run_args(extra=['--mode', 'bypassPermissions'])), 'bypasses every permission')
        self.refused(self.start(*self.run_args('codex/personal', extra=['--mode', 'danger-full-access'])),
                     'bypasses every permission')
        self.refused(self.start(*self.run_args('agy/personal', extra=['--mode', 'dangerously-skip-permissions'])),
                     'bypasses every permission')
        self.refused(self.start(*self.run_args(extra=['--mode', 'yolo'])), "unknown --mode 'yolo'")
        self.prompt.write_text('x' * 100001)
        self.refused(self.start(*self.run_args()), 'pass paths to read, not content')
        self.prompt.unlink()
        self.refused(self.start(*self.run_args()), 'is not a readable file')

    def test_a_name_in_use_is_refused(self):
        self.started()
        result = self.start(*self.run_args())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('session claude-personal-my_proj-t1 is running', result.stderr)
        # ended but not stopped: its state (and result) stays until stop
        subprocess.run([TMUX, '-L', 'agent-start', 'kill-server'], env=self.env())
        result = self.start(*self.run_args())
        self.assertIn('was started before and not stopped', result.stderr)

    def test_the_session_cap_is_enforced(self):
        for n in ('a', 'b'):
            self.assertEqual(self.start(*self.run_args(name=n), script='agent-start-cap2').returncode, 0)
        result = self.start(*self.run_args(name='c'), script='agent-start-cap2')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('2 sessions run already', result.stderr)

    # --- what a started session gets ---

    def test_claude_personal_gets_a_clean_environment_and_the_prompt(self):
        # a tmux server started by a delegated child: its environment must not reach the session
        subprocess.run([TMUX, '-L', 'agent-start', 'new-session', '-d', '-s', 'other', 'sleep 300'],
                       env=self.env(DELEGATE_DEPTH='1'), check=True)
        out = self.started(extra=['--report-to', 'coordinator-9']).stdout
        self.assertIn('session: claude-personal-my_proj-t1\n', out)
        self.assertIn('remote control: on', out)
        argv, env, cwd = self.call('claude')
        self.assertEqual(argv[:4], ['--permission-mode', 'auto', '--name', 'claude-personal-my_proj-t1'])
        self.assertEqual(len(argv), 5)
        prompt = argv[4]
        self.assertTrue(prompt.startswith(f'Task from agent-start (prompt file: {self.prompt}):\n\n-Do the thing.'))
        self.assertIn(MARKER, prompt)
        result_file = f'{self.state()}/claude-personal-my_proj-t1/result.md'
        self.assertIn(f'write a short summary of the outcome to {result_file}, then send one message with that '
                      "file's path to session coordinator-9.", prompt)
        self.assertEqual(cwd, str(self.dir))
        self.assertEqual(env['AGENT_DATA_GROUP'], 'work')
        self.assertEqual(env['AGENT_START_DEPTH'], '1')
        self.assertEqual(env['AGENT_RESULT_FILE'], result_file)
        self.assertEqual(env['AGENT_REPORT_TO'], 'coordinator-9')
        self.assertEqual(env['CLAUDE_CONFIG_DIR'], str(self.out / 'homes/claude'))
        self.assertEqual(env['CLAUDE_CODE_USE_VERTEX'], '0')
        for gone in ('DELEGATE_DEPTH', 'ANTHROPIC_VERTEX_PROJECT_ID', 'GOOGLE_APPLICATION_CREDENTIALS', 'OPENAI_API_KEY',
                     'CLAUDE_CODE_SESSION_ID', 'CLAUDECODE', 'TMUX'):
            self.assertNotIn(gone, env)
        self.assertEqual(env['HOME'], str(self.home))

    def test_report_to_defaults_to_the_callers_session(self):
        self.started()
        _, env, _ = self.call('claude')
        self.assertEqual(env['AGENT_REPORT_TO'], 'caller-session-1')

    def test_the_prompt_text_stays_out_of_tmux_argv_and_the_log(self):
        self.started()
        self.call('claude')
        self.assertNotIn(MARKER, (self.home / 'tmux-argv').read_text())
        log = (self.state() / 'agent-start.log').read_text()
        self.assertNotIn(MARKER, log)
        self.assertIn(f'prompt={self.prompt}', log)
        for f in (self.state() / 'claude-personal-my_proj-t1').iterdir():
            self.assertNotIn(MARKER, f.read_text(errors='replace'), f)
        # the caller may delete the prompt file once run returns
        self.prompt.unlink()
        self.assertIn(MARKER, self.call('claude')[0][4])

    def test_claude_work_sources_work_env_without_remote_control(self):
        out = self.started('claude/work').stdout
        self.assertIn('claude/work runs on Vertex without Remote Control', out)
        _, env, _ = self.call('claude')
        self.assertEqual(env['CLAUDE_CODE_USE_VERTEX'], '1')
        self.assertEqual(env['ANTHROPIC_VERTEX_PROJECT_ID'], 'work-project')
        self.assertEqual(env['CLAUDE_CONFIG_DIR'], str(self.out / 'homes/claude-work'))

    def test_codex_and_agy_get_their_mode_flags_and_initial_prompt(self):
        self.started('codex/personal', 'personal')
        argv, env, _ = self.call('codex')
        self.assertEqual(argv[:4], ['--sandbox', 'workspace-write', '--ask-for-approval', 'on-request'])
        self.assertIn(MARKER, argv[4])
        self.assertEqual(env['CODEX_HOME'], str(self.out / 'homes/codex personal'))
        self.assertEqual(env['AGENT_DATA_GROUP'], 'personal')
        self.assertNotIn('OPENAI_API_KEY', env)
        self.started('agy/personal', 'personal', name='t2', extra=['--mode', 'plan'])
        argv, env, _ = self.call('agy')
        self.assertEqual(argv[:2], ['--mode=plan', '-i'])
        self.assertIn(MARKER, argv[2])
        self.assertNotIn('CLAUDE_CONFIG_DIR', env)

    def test_bypass_needs_allow_bypass(self):
        self.started(extra=['--mode', 'bypassPermissions', '--allow-bypass'])
        self.assertEqual(self.call('claude')[0][:2], ['--permission-mode', 'bypassPermissions'])

    # --- start paths: Linux puts the tmux server in its own scope, macOS has no systemd ---

    def test_linux_starts_the_server_in_its_own_scope(self):
        self.started()
        self.started(name='t2')
        calls = (self.home / 'systemd-run.log').read_text().splitlines()
        self.assertEqual(calls[0], '--user --scope --quiet --collect true')
        self.assertTrue(calls[1].startswith('--user --scope --quiet --collect -- env -u TMUX tmux -L agent-start'))
        self.assertEqual(len(calls), 2)  # the second session joins the running server
        (self.bin / 'systemd-run').write_text('#!/bin/sh\nexit 1\n')  # no user manager: plain tmux
        subprocess.run([TMUX, '-L', 'agent-start', 'kill-server'], env=self.env())
        self.assertEqual(self.start('reap').returncode, 0)
        self.started(name='t3')

    def test_macos_starts_tmux_directly(self):
        (self.bin / 'uname').write_text('#!/bin/sh\necho Darwin\n')
        self.started()
        self.call('claude')
        self.assertFalse((self.home / 'systemd-run.log').exists())
        self.assertIn(b'new-session', (self.home / 'tmux-argv').read_bytes())

    # --- worktrees ---

    def repo(self):
        origin = self.work / 'origin.git'
        git('init', '-q', '--bare', '-b', 'main', str(origin), cwd=self.work)
        src = self.work / 'src'
        git('clone', '-q', str(origin), str(src), cwd=self.work)
        (src / 'sub').mkdir()
        (src / 'sub/f').write_text('1\n')
        git('add', '.', cwd=src)
        git('commit', '-qm', 'one', cwd=src)
        git('push', '-q', 'origin', 'HEAD:main', cwd=src)
        git('remote', 'set-head', 'origin', 'main', cwd=src)
        git('commit', '-qm', 'local', '--allow-empty', cwd=src)
        return src

    def head(self, path, ref='HEAD'):
        return subprocess.run(['git', 'rev-parse', ref], cwd=path, capture_output=True, text=True).stdout.strip()

    def test_a_repo_gets_a_worktree_at_origin_head_and_stop_removes_it_when_clean(self):
        src = self.repo()
        self.started(dir=src / 'sub')
        wt = self.state() / 'worktrees/claude-personal-sub-t1'
        _, _, cwd = self.call('claude')
        self.assertEqual(cwd, str(wt / 'sub'))
        self.assertEqual(self.head(wt), self.head(src, 'origin/main'))
        self.assertNotEqual(self.head(wt), self.head(src))  # not the local commit
        out = self.start('stop', 'claude-personal-sub-t1').stdout
        self.assertIn(f'removed worktree {wt}', out)
        self.assertFalse(wt.exists())
        self.assertEqual(self.sessions(), [])

    def test_here_uses_head_and_no_worktree_uses_the_dir(self):
        src = self.repo()
        self.started(dir=src, extra=['--here'])
        self.assertEqual(self.head(self.state() / 'worktrees/claude-personal-src-t1'), self.head(src))
        self.started(dir=src, name='t2', extra=['--no-worktree'])
        self.assertFalse((self.state() / 'worktrees/claude-personal-src-t2').exists())
        git('remote', 'set-head', 'origin', '-d', cwd=src)
        result = self.start(*self.run_args(dir=src, name='t3'))
        self.assertIn('has no origin/HEAD', result.stderr)

    def test_stop_keeps_a_worktree_with_work_in_it(self):
        src = self.repo()
        self.started(dir=src)
        self.started(dir=src, name='t2')
        wt1 = self.state() / 'worktrees/claude-personal-src-t1'
        wt2 = self.state() / 'worktrees/claude-personal-src-t2'
        (wt1 / 'new').write_text('x\n')  # uncommitted
        git('commit', '-qm', 'detached work', '--allow-empty', cwd=wt2)  # on no branch
        for name, wt in (('t1', wt1), ('t2', wt2)):
            out = self.start('stop', f'claude-personal-src-{name}').stdout
            self.assertIn(f'kept worktree {wt}', out)
            self.assertTrue(wt.exists())

    def test_trust_is_seeded_only_for_a_worktree_of_a_trusted_repo(self):
        helper = self.home / '.local/libexec/agent-start/agent-trust.py'
        helper.parent.mkdir(parents=True)
        shutil.copy(ROOT / 'roles/common/files/agent-trust.py', helper)
        state = self.out / 'homes/claude/.claude.json'
        state.write_text('{"projects": {}}\n')
        src = self.repo()
        result = self.started(dir=src)
        self.assertIn(f'note: {src} is not trusted', result.stderr)
        self.assertEqual(json.loads(state.read_text())['projects'], {})
        state.write_text(json.dumps({'projects': {str(src): {'hasTrustDialogAccepted': True}}}))
        result = self.started(dir=src, name='t2')
        self.assertNotIn('not trusted', result.stderr)
        projects = json.loads(state.read_text())['projects']
        self.assertTrue(projects[str(self.state() / 'worktrees/claude-personal-src-t2')]['hasTrustDialogAccepted'])

    # --- list, status, stop, reap ---

    def test_list_status_and_stop(self):
        self.started()
        s = 'claude-personal-my_proj-t1'
        self.assertEqual(self.start('list').stdout, f'{s} running result=no claude/personal {self.dir}\n')
        (self.state() / s / 'result.md').write_text('done\n')
        status = self.start('status', s).stdout
        self.assertIn('state: running\n', status)
        self.assertIn(f'result: yes ({self.state()}/{s}/result.md)', status)
        self.assertIn(f'prompt={self.prompt}\n', status)
        out = self.start('stop', s).stdout
        self.assertIn(f'result: {self.state()}/results/{s}.md', out)
        self.assertEqual((self.state() / f'results/{s}.md').read_text(), 'done\n')
        self.assertEqual(self.sessions(), [])
        self.assertEqual(self.start('list').stdout, '')
        self.assertIn("no session 'nope'", self.start('stop', 'nope').stderr)
        (self.state().parent / 'x').mkdir()
        (self.state().parent / 'x/meta').write_text('pair=claude/personal\n')  # outside agent-start's own state
        self.assertIn("no session '../x'", self.start('status', '../x').stderr)
        self.assertIn("no session 'results/../../x'", self.start('status', 'results/../../x').stderr)
        self.started()  # the name is free again

    def test_reap_stops_finished_ended_and_idle_sessions(self):
        for n in ('done', 'gone', 'busy'):
            self.started(name=n)
        (self.state() / 'claude-personal-my_proj-done/result.md').write_text('ok\n')
        subprocess.run([TMUX, '-L', 'agent-start', 'kill-session', '-t', '=claude-personal-my_proj-gone'], env=self.env())
        out = self.start('reap').stdout
        self.assertIn('reaping claude-personal-my_proj-done (wrote its result)', out)
        self.assertIn('reaping claude-personal-my_proj-gone (ended)', out)
        self.assertNotIn('busy', out)
        self.assertEqual(self.sessions(), ['claude-personal-my_proj-busy'])
        time.sleep(2)
        self.assertIn('--older-than takes', self.start('reap', '--older-than', '1h2').stderr)
        self.assertNotIn('busy', self.start('reap', '--older-than', '1h').stdout)
        self.assertIn('reaping claude-personal-my_proj-busy (idle', self.start('reap', '--older-than', '1s').stdout)
        self.assertEqual(self.sessions(), [])

    def test_a_harness_that_cannot_start_is_reported_and_cleaned_up(self):
        (self.out / 'homes/runtime/work-env').write_text('return 1\n')
        result = self.start(*self.run_args('claude/work'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('work-env failed', result.stderr)
        self.assertEqual(self.sessions(), [])
        self.assertFalse((self.state() / 'claude-work-my_proj-t1').exists())

    def test_help(self):
        result = self.start('--help')
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.startswith('usage: agent-start run --pair'))
        self.assertEqual(self.start('bogus').returncode, 2)

    @unittest.skipUnless(shutil.which('shellcheck'), 'shellcheck not installed')
    def test_rendered_script_passes_shellcheck(self):
        result = subprocess.run(['shellcheck', '-S', 'warning', str(self.out / 'agent-start')], capture_output=True,
                                text=True)
        self.assertEqual(result.returncode, 0, result.stdout)


class SmokeAndFactsTests(unittest.TestCase):
    def test_smoke_check_warns_until_agent_start_runs(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# agent-start (docs/agent-start.md')
        end = source.index('\nfi\n', start) + 4
        with tempfile.TemporaryDirectory() as directory:
            def run(**env):
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\nSYSTEM_ONLY=false CONTAINER=\n'
                          + source[start:end])
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, HOME=directory, **env)).stdout.strip()
            self.assertTrue(run().startswith(f'agent-start WARN {directory}/.local/bin/agent-start missing'), run())
            tool = Path(directory) / '.local/bin/agent-start'
            tool.parent.mkdir(parents=True)
            tool.write_text('#!/bin/sh\nexit 3\n')
            tool.chmod(0o755)
            self.assertTrue(run().startswith('agent-start WARN agent-start --help failed'), run())
            tool.write_text('#!/bin/sh\n[ "$1" = --help ] && echo usage\n')
            self.assertEqual(run(), 'agent-start PASS')
            # never FAIL: in a container or with sudo it is not checked at all
            script = 'record() { echo "$@"; }\nSYSTEM_ONLY=false CONTAINER=fedora\n' + source[start:end]
            self.assertEqual(subprocess.run(['bash', '-eu', '-c', script], capture_output=True, text=True,
                                            env=dict(os.environ, HOME=directory)).stdout, '')
        self.assertNotIn('FAIL', source[start:end])

    def test_machine_facts_carry_the_owner_lists(self):
        tasks = yaml.safe_load((ROOT / 'roles/common/tasks/main.yml').read_text())
        wanted = [t for t in tasks if t['name'] in ('Assert the data-class owner lists are lists of names',
                                                    'Record the machine profile for runtime tools')]
        self.assertEqual(len(wanted), 2)
        with tempfile.TemporaryDirectory() as directory:
            facts = Path(directory) / '.local/share/laptop-setup'
            facts.mkdir(parents=True)

            def run(**extra):
                return play(directory, wanted, dict({'ansible_facts': {'user_dir': directory}}, **extra))
            result = run(profile='personal', dotfiles_github_user='someone', dotfiles_work_src_dirs=['work-org'])
            self.assertEqual(result.returncode, 0, result.stdout[-2000:])
            self.assertEqual(json.loads((facts / 'machine.json').read_text()),
                             {'profile': 'personal', 'work_orgs': ['work-org'], 'personal_owners': ['someone']})
            self.assertTrue((facts / 'machine.json').read_text().endswith('}\n'))
            orgs = ['Org', 'git.example.com/team', 'gitlab.example.com']  # org, host/org, bare host
            result = run(agent_work_orgs=orgs, agent_personal_owners=[], dotfiles_github_user='CHANGE_ME')
            self.assertEqual(json.loads((facts / 'machine.json').read_text()),
                             {'profile': 'work', 'work_orgs': orgs, 'personal_owners': []})
            # an unset login is not an owner
            run(dotfiles_github_user='CHANGE_ME')
            self.assertEqual(json.loads((facts / 'machine.json').read_text())['personal_owners'], [])
            for bad in ({'agent_work_orgs': 'org'}, {'agent_work_orgs': ['ok', 'bad owner']},
                        {'agent_work_orgs': ['']}, {'agent_work_orgs': [1]}, {'agent_personal_owners': {'a': 1}},
                        {'agent_personal_owners': ['me\t']}):
                result = run(**bad)
                self.assertNotEqual(result.returncode, 0, bad)
                self.assertIn('must be lists of non-empty names', result.stdout, bad)


if __name__ == '__main__':
    unittest.main()
