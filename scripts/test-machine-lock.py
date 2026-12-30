#!/usr/bin/env python3
"""scripts/machine-lock.py: one holder at a time per user, with a temporary HOME."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

LOCK = Path(__file__).with_name('machine-lock.py')


class MachineLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = dict(os.environ, HOME=str(self.home))
        for name in ('XDG_CACHE_HOME', 'LAPTOP_SETUP_HEAVY_JOB'):  # set when this suite runs inside a gate
            self.env.pop(name, None)
        # plenty of memory, whatever this machine has right now
        self.meminfo, self.psi = self.home / 'meminfo', self.home / 'pressure'
        # the macOS question (sysctl for the kernel's pressure level), asked of a stand-in on every platform
        self.level, sysctl = self.home / 'level', self.home / 'sysctl'
        sysctl.write_text('#!/bin/sh\n[ "$*" = "-n kern.memorystatus_vm_pressure_level" ] && cat "%s"\n' % self.level)
        sysctl.chmod(0o755)
        self.memory(available_gb=32)
        self.env.update(MACHINE_GUARD_MEMINFO=str(self.meminfo), MACHINE_GUARD_PSI=str(self.psi),
                        MACHINE_GUARD_SYSCTL=str(sysctl), MACHINE_GUARD_POLL='0.05', MACHINE_GUARD_WAIT='30')
        self.dir = self.home / '.cache/laptop-setup/locks'
        self.calls = self.home / 'systemd-run.log'
        self.systemd('exit 1')  # no user manager, whatever this machine has

    def systemd(self, first=''):
        """A systemd-run on PATH that logs its arguments, runs FIRST and then the command after --."""
        tools = self.home / 'bin'
        tools.mkdir(exist_ok=True)
        script = '#!/bin/sh\necho "$*" >> "%s"\n%s\nwhile [ "$1" != -- ]; do shift; done; shift\nexec "$@"\n'
        (tools / 'systemd-run').write_text(script % (self.calls, first))
        (tools / 'systemd-run').chmod(0o755)
        self.env['PATH'] = '%s:%s' % (tools, os.environ['PATH'])

    def memory(self, available_gb, total_gb=64, pressure=0.0, level=1):
        self.level.write_text('%s\n' % level)
        self.meminfo.write_text('MemTotal: %d kB\nMemAvailable: %d kB\n' % (total_gb << 20, available_gb * (1 << 20)))
        self.psi.write_text('some avg10=%.2f avg60=0.00 avg300=0.00 total=0\n'
                            'full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n' % pressure)

    def command(self, *args, name='gate', shared=False):
        return [sys.executable, '-I', str(LOCK), *(['--shared'] if shared else []), name, '--', *args]

    def start(self, *args, **kwargs):
        proc = subprocess.Popen(self.command(*args, **kwargs), env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.communicate()))
        return proc

    def assert_waits_then_runs(self, why, **memory):
        self.memory(**memory)
        proc = self.start('echo', 'ran')
        line = proc.stderr.readline()
        self.assertIn('gate: not started yet: ', line)
        self.assertIn(why, line)
        time.sleep(0.3)
        self.assertIsNone(proc.poll(), 'it must wait while memory is short')
        self.memory(available_gb=32)
        out, _ = proc.communicate(timeout=10)
        self.assertEqual((out, proc.returncode), ('ran\n', 0))

    def test_it_waits_while_memory_is_short(self):
        self.assert_waits_then_runs('3.0 GB of memory available, under the 8.0 GB a heavy job needs', available_gb=3)

    def test_it_waits_under_memory_pressure(self):
        self.assert_waits_then_runs('memory pressure 45%', available_gb=32, pressure=45.0)

    def test_it_waits_under_macos_memory_pressure(self):
        self.assert_waits_then_runs('macOS memory pressure level 2 (1 is normal)', available_gb=32, level=2)

    def test_a_macos_level_that_cannot_be_read_is_no_check(self):
        for level, tool in (('', None), ('unknown', None), (4, str(self.home / 'no-such-tool'))):
            self.memory(available_gb=32, level=level)
            if tool:
                self.env['MACHINE_GUARD_SYSCTL'] = tool
            self.assertEqual(self.run_lock('echo', 'ran').stdout, 'ran\n', (level, tool))
        failing = self.home / 'failing-sysctl'
        failing.write_text('#!/bin/sh\necho 4\nexit 1\n')
        failing.chmod(0o755)
        self.env['MACHINE_GUARD_SYSCTL'] = str(failing)
        self.assertEqual(self.run_lock('echo', 'ran').stdout, 'ran\n')

    def test_a_small_machine_needs_a_quarter_of_its_memory(self):
        self.memory(available_gb=5, total_gb=16)
        self.assertEqual(self.run_lock('echo', 'ran').stdout, 'ran\n')
        self.assert_waits_then_runs('under the 4.0 GB', available_gb=3, total_gb=16)

    def test_the_wait_is_bounded_and_then_nothing_runs(self):
        self.memory(available_gb=1)
        self.env['MACHINE_GUARD_WAIT'] = '0.3'
        for shared in (False, True):
            result = self.run_lock('echo', 'ran', shared=shared)
            self.assertEqual((result.stdout, result.returncode), ('', 75), result.stderr)
            self.assertIn('nothing was started', result.stderr)

    def test_no_memory_figures_means_no_check(self):
        self.meminfo.unlink()  # macOS
        self.psi.unlink()
        self.assertEqual(self.run_lock('echo', 'ran').stdout, 'ran\n')

    def test_shared_jobs_do_not_queue_behind_the_lock(self):
        _, release = self.hold()
        self.addCleanup(release.write_text, 'x')
        self.assertEqual(self.run_lock('echo', 'ran', shared=True).stdout, 'ran\n')

    def test_a_job_started_by_a_heavy_job_neither_queues_nor_waits(self):
        # make gate holds the lock and runs make test-scripts, which asks again
        inner = self.command('echo', 'ran')
        self.env['MACHINE_GUARD_WAIT'] = '0.3'
        code = ('import subprocess,sys; from pathlib import Path\n'
                'Path(%r).write_text("MemTotal: 64 kB\\nMemAvailable: 1 kB\\n")\n'
                'sys.exit(subprocess.call(%r, timeout=5))' % (str(self.meminfo), inner))
        result = self.run_lock(sys.executable, '-c', code)
        self.assertEqual((result.stdout, result.returncode), ('ran\n', 0), result.stderr)

    def run_lock(self, *args, **kwargs):
        return subprocess.run(self.command(*args, **kwargs), env=self.env, capture_output=True, text=True, timeout=10)

    def hold(self):
        """A holder that creates `ready` once it has the lock and exits when `release` appears."""
        ready, release = self.home / 'ready', self.home / 'release'
        code = ('import os,time; from pathlib import Path; Path(%r).write_text(str(os.getpid()))\n'
                'while not os.path.exists(%r): time.sleep(0.02)' % (str(ready), str(release)))
        proc = subprocess.Popen(self.command(sys.executable, '-c', code), env=self.env, cwd=self.home,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.communicate()))
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), 'holder never started')
        return proc, release

    def test_exit_code_passes_through(self):
        self.assertEqual(self.run_lock(sys.executable, '-c', 'raise SystemExit(7)').returncode, 7)
        self.assertEqual(self.run_lock(sys.executable, '-c', 'print("hi")').stdout, 'hi\n')

    def test_modes(self):
        self.run_lock('true')
        self.assertEqual(self.dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.dir / 'gate.lock').stat().st_mode & 0o777, 0o600)

    def test_second_holder_waits_and_names_the_first(self):
        first, release = self.hold()
        second = subprocess.Popen(self.command(sys.executable, '-c', 'print("ran")'), env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (second.poll() is None and second.kill(), second.communicate()))
        time.sleep(0.5)
        self.assertIsNone(second.poll(), 'second holder must wait')
        release.write_text('x')
        out, err = second.communicate(timeout=10)
        self.assertEqual(out, 'ran\n')
        self.assertEqual(second.returncode, 0)
        self.assertIn('gate: waiting for the gate in %s (pid %d, since ' % (self.home.resolve(), first.pid), err)
        self.assertEqual(first.wait(timeout=10), 0)

    def test_a_daemon_left_running_does_not_keep_the_lock(self):
        # The command starts a child that outlives it, keeping every inherited fd open (as a shell's background job does).
        pidfile = self.home / 'daemon.pid'
        daemon = ('import subprocess,sys; p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], '
                  'close_fds=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); '
                  'open(%r, "w").write(str(p.pid))' % str(pidfile))
        self.assertEqual(self.run_lock(sys.executable, '-c', daemon).returncode, 0)
        self.addCleanup(lambda: os.kill(int(pidfile.read_text()), signal.SIGKILL))
        started = time.monotonic()
        self.assertEqual(self.run_lock('true').returncode, 0)
        self.assertLess(time.monotonic() - started, 5)

    def test_a_terminated_holder_stops_its_command(self):
        first, release = self.hold()
        self.addCleanup(release.write_text, 'x')
        command = int((self.home / 'ready').read_text())
        first.terminate()
        self.assertEqual(first.wait(timeout=10), 128 + signal.SIGTERM)
        with self.assertRaises(ProcessLookupError):  # the command was stopped, not left running
            os.kill(command, 0)
        started = time.monotonic()
        self.assertEqual(self.run_lock('true').returncode, 0)
        self.assertLess(time.monotonic() - started, 5)

    def test_termination_stops_descendants_before_releasing_the_lock(self):
        with subprocess.Popen(self.command('sh', '-c', "(trap '' TERM; echo ready; exec sleep 4) & wait"),
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first:
            self.assertEqual(first.stdout.readline(), 'ready\n')
            first.terminate()
            first.communicate(timeout=3)
            self.assertNotEqual(first.returncode, 0)
        self.assertEqual(self.run_lock('true').returncode, 0)

    def test_ctrl_c_reaches_the_job(self):
        first = self.start(sys.executable, '-c', 'import signal, sys, time; signal.signal(signal.SIGINT, lambda *_: sys.exit(130)); '
                           'print("ready", flush=True); time.sleep(10)')
        self.assertEqual(first.stdout.readline(), 'ready\n')
        first.send_signal(signal.SIGINT)
        self.assertEqual(first.wait(timeout=4), 130)

    def test_a_lock_path_that_is_a_directory_is_an_error_not_a_traceback(self):
        (self.dir / 'gate.lock').mkdir(parents=True)
        self.dir.chmod(0o700)
        result = self.run_lock('true')
        self.assertEqual(result.returncode, 2)
        self.assertNotIn('Traceback', result.stderr)

    def test_killed_holder_releases_the_lock(self):
        first, release = self.hold()
        self.addCleanup(release.write_text, 'x')  # SIGKILL leaves the command itself running: let it end
        os.kill(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        self.assertEqual(self.run_lock('true').returncode, 0)

    def test_symlinked_lock_path_is_refused(self):
        self.dir.mkdir(parents=True, mode=0o700)
        target = self.home / 'elsewhere'
        target.write_text('keep')
        (self.dir / 'gate.lock').symlink_to(target)
        result = self.run_lock(sys.executable, '-c', 'print("ran")')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('ran', result.stdout)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(target.read_text(), 'keep')

    def test_symlinked_lock_dir_is_refused(self):
        real = self.home / 'real'
        real.mkdir()
        (self.home / '.cache/laptop-setup').mkdir(parents=True)
        (self.home / '.cache/laptop-setup/locks').symlink_to(real)
        result = self.run_lock('true')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)

    def test_bad_usage(self):
        self.assertNotEqual(subprocess.run([sys.executable, '-I', str(LOCK), 'gate'], env=self.env,
                                           capture_output=True, timeout=10).returncode, 0)
        self.assertNotEqual(self.run_lock('true', name='../x').returncode, 0)

    def test_a_command_of_the_holder_does_not_wait_for_it(self):
        # a gate already queued when its checkout changed: the old script holds the lock and sets no variable
        code = ('import os,subprocess,sys; os.environ.pop("LAPTOP_SETUP_HEAVY_JOB")\n'
                'sys.exit(subprocess.call(%r, timeout=5))' % self.command('echo', 'ran'))
        result = self.run_lock(sys.executable, '-c', code)
        self.assertEqual((result.stdout, result.returncode), ('ran\n', 0), result.stderr)

    def test_a_daemon_a_heavy_job_left_behind_asks_again(self):
        gone = subprocess.Popen(['true'])
        gone.wait()
        self.env['LAPTOP_SETUP_HEAVY_JOB'] = str(gone.pid)  # its environment outlives the job
        self.memory(available_gb=1)
        self.env['MACHINE_GUARD_WAIT'] = '0.3'
        self.assertEqual(self.run_lock('echo', 'ran').returncode, 75)

    def test_under_the_wrapper_a_shared_job_is_not_checked_again(self):
        # no lock on either side, so only the variable the outer one sets can tell
        inner = self.command('echo', 'ran', shared=True)
        self.env['MACHINE_GUARD_WAIT'] = '0.3'
        code = ('import subprocess,sys; from pathlib import Path\n'
                'Path(%r).write_text("MemTotal: 64 kB\\nMemAvailable: 1 kB\\n")\n'
                'sys.exit(subprocess.call(%r, timeout=5))' % (str(self.meminfo), inner))
        result = self.run_lock(sys.executable, '-c', code, shared=True)
        self.assertEqual((result.stdout, result.returncode), ('ran\n', 0), result.stderr)

    def test_the_limits_themselves_are_room_enough(self):
        self.memory(available_gb=8, pressure=20.0)
        self.env['MACHINE_GUARD_WAIT'] = '0'
        self.assertEqual(self.run_lock('echo', 'ran').stdout, 'ran\n')

    def test_a_short_wait_is_reported_in_seconds_and_a_long_poll_does_not_stretch_it(self):
        self.memory(available_gb=1)
        for wait, said in (('0.3', 'gave up after 0.3 s:'), ('-5', 'gave up after 0 s:')):
            self.env.update(MACHINE_GUARD_WAIT=wait, MACHINE_GUARD_POLL='60')
            result = self.run_lock('echo', 'ran')
            self.assertEqual(result.returncode, 75, result.stderr)
            self.assertIn(said, result.stderr)

    def test_a_wait_that_is_not_a_finite_number_is_the_default(self):
        self.memory(available_gb=1)
        for wait in ('soon', 'inf', 'nan'):
            self.env['MACHINE_GUARD_WAIT'] = wait
            proc = self.start('echo', 'ran', shared=True)
            self.assertIn('waiting up to 30 min', proc.stderr.readline(), wait)
            proc.kill()

    def test_unreadable_figures_are_no_check_not_a_traceback(self):
        for text in (b'some avg10=. avg60=0.00\n', b'\xff\xfe\n'):
            self.psi.write_bytes(text)
            result = self.run_lock('echo', 'ran')
            self.assertEqual((result.stdout, result.returncode), ('ran\n', 0), result.stderr)

    def test_a_job_runs_in_its_own_memory_capped_scope(self):
        self.systemd()
        result = self.run_lock('echo', 'ran')
        self.assertEqual((result.stdout, result.returncode), ('ran\n', 0), result.stderr)
        job = self.calls.read_text().splitlines()[-1]
        self.assertTrue(job.startswith('--user --scope --quiet --collect '), job)
        for part in ('--expand-environment=no ', '-p MemoryHigh=35% ', '-p MemoryMax=45% ', '-p MemorySwapMax=2G '):
            self.assertIn(part, job)
        self.assertTrue(job.endswith(' echo ran'), job)

    def test_the_caps_can_be_set(self):
        self.systemd()
        self.env.update(MACHINE_GUARD_MEMORY_HIGH='18G', MACHINE_GUARD_MEMORY_MAX='20G', MACHINE_GUARD_SWAP_MAX='0')
        self.run_lock('true', shared=True)
        self.assertIn('-p MemoryHigh=18G -p MemoryMax=20G -p MemorySwapMax=0 ', self.calls.read_text())

    def test_a_jobs_own_jobs_stay_in_its_scope(self):
        self.systemd()
        self.run_lock(*self.command('echo', 'ran'))
        self.assertEqual(sum(line.endswith(' echo ran') for line in self.calls.read_text().splitlines()), 1)

    def test_an_old_systemd_run_without_expand_environment_still_caps(self):
        self.systemd('case "$*" in *--expand-environment*) exit 1;; esac')
        self.assertEqual(self.run_lock('echo', 'ran').stdout, 'ran\n')
        self.assertTrue(self.calls.read_text().splitlines()[-1].endswith(' echo ran'))

    def test_without_a_user_manager_the_job_runs_uncapped_and_says_so(self):
        result = self.run_lock('echo', 'ran')
        self.assertEqual((result.stdout, result.returncode), ('ran\n', 0))
        said = 'gate: no user scope here, so no memory cap' in result.stderr
        self.assertEqual(said, sys.platform.startswith('linux'), result.stderr)  # macOS has no scopes to miss
        self.assertNotIn(' echo ran', self.calls.read_text())

    def test_a_scope_that_does_not_start_after_all_leaves_the_job_uncapped(self):
        self.systemd('case "$*" in *" -- true") ;; *) exit 1;; esac')  # the probe works, the job's launch fails
        result = self.run_lock('echo', 'ran')
        self.assertEqual((result.stdout, result.returncode), ('ran\n', 0), result.stderr)
        self.assertIn('gate: the memory-capped scope did not start, so no memory cap', result.stderr)

    def test_a_launcher_that_cannot_be_run_after_all_leaves_the_job_uncapped(self):
        self.systemd('case "$*" in *" -- true") chmod 644 "$0";; esac')
        result = self.run_lock('echo', 'ran')
        self.assertEqual((result.stdout, result.returncode), ('ran\n', 0), result.stderr)
        self.assertIn('the memory-capped scope did not start', result.stderr)

    def test_a_job_that_fails_in_its_scope_is_not_run_again(self):
        self.systemd()
        ran = self.home / 'ran'
        result = self.run_lock('sh', '-c', 'echo once >> "$0"; exit 1', str(ran))
        self.assertEqual((result.returncode, ran.read_text()), (1, 'once\n'), result.stderr)

    def test_a_killed_job_says_the_cap_may_be_why(self):
        self.systemd()
        result = self.run_lock('sh', '-c', 'kill -9 $$')
        self.assertEqual(result.returncode, 137)
        self.assertIn('over its memory cap?', result.stderr)

    def test_each_scope_has_a_name_of_its_own(self):
        # systemd-run execs the job in place and names a scope after that process: a job that is itself a
        # systemd-run --scope would ask for its parent's name and fail
        self.systemd()
        self.run_lock('echo', 'one')
        self.run_lock('echo', 'two')
        units = [word for line in self.calls.read_text().splitlines() for word in line.split()
                 if word.startswith('--unit=')]
        self.assertEqual(len(set(units)), 2, units)
        self.assertTrue(all(unit.startswith('--unit=heavy-gate-') for unit in units), units)

    def test_the_heavy_make_targets_come_through_here(self):
        recipes = {}
        for line in LOCK.parent.parent.joinpath('Makefile').read_text().splitlines():
            if line.startswith('\t') and recipes:
                recipes[last] += line
            elif ':' in line and not line.startswith(('#', '\t', ' ')):
                last = line.split(':')[0]
                recipes[last] = recipes.get(last, '')
        for target in ('gate', 'test-scripts', 'test-%', 'test-vm'):
            self.assertIn('$(HEAVY)', recipes[target], target)

    def heavy_wait(self, *args, name='heavy-wait'):
        """The copy the claude role installs for jobs outside this repository."""
        installed = self.home / name
        installed.write_bytes(LOCK.read_bytes())
        installed.chmod(0o755)
        return subprocess.run([str(installed), *args], env=self.env, capture_output=True, text=True, timeout=10)

    def test_the_installed_command_waits_for_memory_and_nothing_else(self):
        self.assertEqual(self.heavy_wait().returncode, 0)
        self.memory(available_gb=1)
        self.env['MACHINE_GUARD_WAIT'] = '0.3'
        result = self.heavy_wait()
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn('heavy-wait: gave up', result.stderr)
        self.assertFalse(self.calls.exists())

    def test_the_installed_command_runs_no_command(self):
        # deny rules and command guards read a command's first word: a wrapper on PATH would hide the rest from them
        marker = self.home / 'ran'
        for args in (['lab', '--', 'touch', str(marker)], ['--shared', 'lab', '--', 'touch', str(marker)]):
            result = self.heavy_wait(*args)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('heavy-wait && ', result.stderr)
        alias = self.home / 'other-name'
        alias.symlink_to(self.home / 'heavy-wait')
        result = subprocess.run([str(alias), 'lab', '--', 'touch', str(marker)], env=self.env, capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(marker.exists())

    def test_another_case_of_the_name_runs_no_command_either(self):  # macOS finds the same file by it
        marker = self.home / 'ran'
        result = self.heavy_wait('lab', '--', 'touch', str(marker), name='HEAVY-WAIT')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(marker.exists())

    def test_the_installed_command_does_not_wait_again_inside_a_job(self):
        self.memory(available_gb=1)
        self.env.update(LAPTOP_SETUP_HEAVY_JOB=str(os.getpid()), MACHINE_GUARD_WAIT='0.3')
        result = self.heavy_wait()
        self.assertEqual((result.returncode, result.stderr), (0, ''))

    def test_the_installed_command_reads_no_modules_from_around_it(self):
        (self.home / 'sitecustomize.py').write_text('open(%r, "w")\n' % str(self.home / 'ran'))
        self.env['PYTHONPATH'] = str(self.home)
        self.assertEqual(self.heavy_wait().returncode, 0)
        self.assertFalse((self.home / 'ran').exists())

    def test_it_is_installed_and_named_in_the_agent_instructions(self):
        root = LOCK.parent.parent
        task = ('src: "{{ role_path }}/../../scripts/machine-lock.py"\n'
                '    dest: "{{ ansible_facts[\'user_dir\'] }}/.local/bin/heavy-wait"')
        self.assertIn(task, root.joinpath('roles/claude/tasks/main.yml').read_text())
        self.assertIn('scripts/machine-lock.py', root.joinpath('group_vars/all/rollout.yml').read_text())  # make state
        self.assertIn('`heavy-wait && CMD`', root.joinpath('roles/common/files/agent-baseline.md').read_text())

if __name__ == '__main__':
    unittest.main()
