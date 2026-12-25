#!/usr/bin/env python3
"""agent-orphan-reap (roles/claude/files/agent-orphan-reap.py, docs/agent-config.md § "Orphaned agent processes"): the real
script against a fake /proc, with the kill and the sleep replaced, and the units and tasks that run it."""
import contextlib
import io
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-orphan-reap.py'
sys.path.insert(0, str(SCRIPT.parent))
import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location('agent_orphan_reap', SCRIPT)
reap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reap)

UID = 1000
DAY = 86400


class FakeProc:
    """A /proc with an uptime of 10 days; start is in seconds since boot (the script divides ticks by 100)."""

    def __init__(self, base):
        self.base = Path(base) / 'proc'
        self.base.mkdir()
        (self.base / 'uptime').write_text(f'{10 * DAY}.00 0.00\n')
        self.work = Path(base) / 'tmp-t'
        (self.work / 's/abc').mkdir(parents=True)

    def add(self, pid, comm='python3', ppid=1, uid=UID, start_day=0.0, rss_mb=5000, cwd=None, cmd='python3 x.py'):
        entry = self.base / str(pid)
        entry.mkdir()
        fields = ['S', str(ppid)] + ['0'] * 17 + [str(int(start_day * DAY * 100))] + ['0'] * 5
        (entry / 'stat').write_text(f'{pid} ({comm}) ' + ' '.join(fields) + '\n')
        (entry / 'status').write_text(f'Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nVmRSS:\t{rss_mb * 1024} kB\n')
        (entry / 'cmdline').write_text(cmd.replace(' ', '\0') + '\0')
        os.symlink(cwd or str(self.work / 's/abc'), entry / 'cwd')


def run(proc, *args):
    killed = []
    env = {'AGENT_ORPHAN_REAP_PROC': str(proc.base), 'AGENT_ORPHAN_REAP_UID': str(UID), 'XDG_STATE_HOME': str(proc.base.parent / 'state')}
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            rc = reap.main(['--root', str(proc.work), *args], kill=lambda pid, sig: killed.append((pid, sig)), sleep=lambda s: None)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    return rc, killed, err.getvalue()


class ReapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='orphan-reap-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proc = FakeProc(self.tmp)

    def test_old_big_orphan_in_the_agent_temp_root_is_ended_with_its_children(self):
        self.proc.add(100, start_day=0.5)  # 9.5 days old, 5000 MB, parent init
        self.proc.add(101, comm='ping', ppid=100, rss_mb=1)
        rc, killed, err = run(self.proc)
        self.assertEqual(rc, 0)
        self.assertEqual(killed, [(100, signal.SIGTERM), (101, signal.SIGTERM), (100, signal.SIGKILL), (101, signal.SIGKILL)])
        self.assertIn('ending orphan 100 (python3, 5000 MB, 9 days', err)
        self.assertIn('python3 x.py', (Path(self.tmp) / 'state/laptop-setup/orphan-reap.log').read_text())

    def test_a_process_that_exits_on_term_is_not_killed_again_and_a_reused_pid_is_spared(self):
        self.proc.add(100, start_day=0.5)
        calls = []

        def kill(pid, sig):
            calls.append((pid, sig))
            if sig == signal.SIGTERM:  # the process ends and the pid goes to a new one
                shutil.rmtree(self.proc.base / str(pid))
                self.proc.add(pid, start_day=9.99, rss_mb=10)

        os.environ.update({'AGENT_ORPHAN_REAP_PROC': str(self.proc.base), 'AGENT_ORPHAN_REAP_UID': str(UID),
                           'XDG_STATE_HOME': str(Path(self.tmp) / 'state')})
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                reap.main(['--root', str(self.proc.work)], kill=kill, sleep=lambda s: None)
        finally:
            for k in ('AGENT_ORPHAN_REAP_PROC', 'AGENT_ORPHAN_REAP_UID', 'XDG_STATE_HOME'):
                os.environ.pop(k, None)
        self.assertEqual(calls, [(100, signal.SIGTERM)])

    def test_a_parent_that_is_the_user_manager_counts_as_gone(self):
        self.proc.add(50, comm='systemd', ppid=1, rss_mb=20, cwd='/')
        self.proc.add(100, ppid=50, start_day=0.5)
        self.assertEqual([p for p, _ in run(self.proc)[1]][0], 100)

    def test_nothing_is_ended_when_one_condition_fails(self):
        self.proc.add(100, start_day=8.0)  # 2 days: too young
        self.proc.add(101, start_day=0.5, rss_mb=500)  # small
        self.proc.add(102, start_day=0.5, ppid=77)  # its parent runs
        self.proc.add(77, comm='bash', ppid=5, rss_mb=1)
        self.proc.add(103, start_day=0.5, uid=0)  # not this user's
        self.proc.add(104, start_day=0.5, cwd='/home/x/src/lab')  # outside the agent temp root
        self.proc.add(105, start_day=0.5, cwd=str(self.proc.work) + '-other')  # a sibling folder, not inside it
        for number, comm in enumerate(('qemu-system-x86', 'podman', 'chrome', 'conmon')):
            self.proc.add(200 + number, comm=comm, start_day=0.5)
        rc, killed, err = run(self.proc)
        self.assertEqual((rc, killed, err), (0, [], ''))
        self.assertFalse((Path(self.tmp) / 'state').exists())

    def test_a_family_with_a_vm_or_browser_below_it_is_left_alone(self):
        self.proc.add(100, start_day=0.5)
        self.proc.add(101, comm='qemu-system-x86', ppid=100, rss_mb=100)
        self.proc.add(110, start_day=0.5)
        self.proc.add(111, comm='chromium', ppid=110, rss_mb=100)
        self.assertEqual(run(self.proc)[1], [])

    def test_a_keep_running_file_and_a_deleted_cwd_are_handled(self):
        kept = self.proc.work / 's/kept'
        kept.mkdir()
        (kept / '.keep-running').write_text('')
        self.proc.add(100, start_day=0.5, cwd=str(kept))
        self.proc.add(101, start_day=0.5, cwd=str(self.proc.work / 's/abc') + ' (deleted)')
        self.assertEqual({p for p, _ in run(self.proc)[1]}, {101})

    def test_a_comm_with_spaces_and_parentheses_is_read_whole(self):
        self.proc.add(100, comm='tmux: server (x)', start_day=0.5)
        self.assertEqual(reap.processes(str(self.proc.base))[100]['comm'], 'tmux: server (x)')
        self.assertIn('ending orphan 100 (tmux: server (x)', run(self.proc)[2])

    def test_an_unreadable_cwd_is_skipped(self):
        self.proc.add(100, start_day=0.5)
        (self.proc.base / '100/cwd').unlink()
        self.assertEqual(run(self.proc)[1], [])

    def test_a_root_that_is_too_wide_is_refused(self):
        for root in ('/', str(Path.home()), str(Path.home().parent)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(reap.main(['--root', root, '--dry-run']), 2)
            self.assertIn('refusing --root', err.getvalue())

    def test_dry_run_only_prints(self):
        self.proc.add(100, start_day=0.5)
        rc, killed, err = run(self.proc, '--dry-run')
        self.assertEqual((rc, killed), (0, []))
        self.assertIn('would end orphan 100', err)
        self.assertFalse((Path(self.tmp) / 'state').exists())

    def test_thresholds_are_options(self):
        self.proc.add(100, start_day=8.0, rss_mb=500)
        self.assertEqual(run(self.proc)[1], [])
        self.assertEqual([p for p, _ in run(self.proc, '--min-age-days', '1', '--min-rss-mb', '100')[1]], [100, 100])


class UnitTests(unittest.TestCase):
    def test_the_role_deploys_the_script_and_a_timer_on_linux_only(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/agent_tmp.yml').read_text())
        text = (ROOT / 'roles/claude/tasks/agent_tmp.yml').read_text()
        self.assertIn('agent-orphan-reap.py', text)
        self.assertIn('agent-orphan-reap.timer', text)
        linux = next(t for t in tasks if t.get('name') == 'Age the agent temp root (Linux)')
        self.assertIn('Deploy agent-orphan-reap (Linux)', [t['name'] for t in linux['block']])
        self.assertIn('agent-orphan-reap.timer', yaml.safe_dump(linux['block']))
        self.assertNotIn('agent-orphan-reap', yaml.safe_dump([t for t in tasks if t.get('name') != linux['name']]))

    def test_the_service_and_timer_templates_run_every_half_hour_at_low_priority(self):
        service = (ROOT / 'roles/claude/templates/agent-orphan-reap.service.j2').read_text()
        timer = (ROOT / 'roles/claude/templates/agent-orphan-reap.timer.j2').read_text()
        self.assertIn('ExecStart=/usr/bin/python3 -I %h/.local/bin/agent-orphan-reap --root {{ _claude_agent_tmpdir }}', service)
        self.assertIn('Nice=19', service)
        self.assertIn('OnUnitActiveSec=30min', timer)
        self.assertIn('WantedBy=timers.target', timer)


if __name__ == '__main__':
    unittest.main()
