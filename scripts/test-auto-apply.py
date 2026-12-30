#!/usr/bin/env python3
"""The opt-in unattended apply (roles/dotfiles/files/laptop-auto-apply.sh) skips an unsafe checkout with a reason,
applies only allowlisted DIRTY or PENDING chunks without sudo or the vault key, and records its status."""
import json
import os
from pathlib import Path
import pty
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
TEST_TIMEOUT = int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '0'))
SCRIPT = ROOT / 'roles/dotfiles/files/laptop-auto-apply.sh'
TASKS = ROOT / 'roles/dotfiles/tasks/auto_apply.yml'
DEFAULTS = ROOT / 'roles/dotfiles/defaults/main.yml'
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t',
               GIT_AUTHOR_EMAIL='t@example.invalid', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid')

# make stand-in. Records each call in FAKE_LOG and the environment it saw in FAKE_ENV_LOG; pull fast-forwards for real,
# state prints FAKE_STATE, apply and verify exit with FAKE_APPLY_RC_<chunk> / FAKE_VERIFY_RC. FAKE_SLEEP_<target> makes
# a step hang; FAKE_ON_APPLY runs a shell command during each apply (the checkout changing under the run).
FAKE_MAKE = r'''#!/bin/bash
printf '%s\n' "$*" >> "$FAKE_LOG"
printf '%s NOKEY=%s NOSUDO=%s CHUNK=%s RUNNING=%s\n' "$*" "${NOKEY-unset}" "${NOSUDO-unset}" "${CHUNK-unset}" \
  "${LAPTOP_AUTO_APPLY_RUNNING-unset}" >> "$FAKE_ENV_LOG"
[ -t 0 ] && echo "$*" >> "$FAKE_TTY_LOG"
target='' chunk=''
for arg in "$@"; do
  case "$arg" in
    CHUNK=*) chunk=${arg#CHUNK=} ;;
    -*|*=*) ;;
    *) target=$arg ;;
  esac
done
sleep_var="FAKE_SLEEP_$target"
if [ -n "${!sleep_var:-}" ]; then echo $$ > "$FAKE_LOG.started"; exec sleep "${!sleep_var}"; fi
case "$target" in
  pull)
    [ -z "${FAKE_PULL_RC:-}" ] || { echo "pull broke"; exit "$FAKE_PULL_RC"; }
    git pull -q --ff-only || exit 1
    [ -z "${FAKE_ON_PULL:-}" ] || eval "$FAKE_ON_PULL" ;;
  state) [ -z "${FAKE_STATE_RC:-}" ] || { echo "state broke" >&2; exit "$FAKE_STATE_RC"; }; cat "$FAKE_STATE" ;;
  apply) [ -z "${FAKE_ON_APPLY:-}" ] || eval "$FAKE_ON_APPLY"; rc_var="FAKE_APPLY_RC_$chunk"; exit "${!rc_var:-0}" ;;
  verify)
    if [ -n "${FAKE_REAL_MAKE:-}" ]; then exec "$FAKE_REAL_MAKE" -f "$FAKE_MAKEFILE" "$@"; fi
    [ -z "${FAKE_VERIFY_OUT:-}" ] || printf '%b' "$FAKE_VERIFY_OUT"
    # make exits 2 when its recipe exits 1
    rc=${FAKE_VERIFY_RC:-0}; [ "$rc" -ne 1 ] || rc=2; exit "$rc" ;;
  *) exit 2 ;;
esac
'''
# ps stand-in: the process list FAKE_PS_OUT for the busy check; the lock's identity check (-p) asks the real ps
FAKE_PS = '#!/bin/sh\ncase " $* " in *" -p "*) exec /bin/ps "$@" ;; esac\ncat "$FAKE_PS_OUT" 2>/dev/null\n'
# parse-config.py --vars-files stand-in (tracked in the checkout): logs each run; refuses while FAKE_REFUSE names a file
FAKE_PARSE_CONFIG = ('import os, sys\nopen(os.environ["FAKE_PARSE_LOG"], "a").write("run\\n")\n'
                     'refuse = os.environ.get("FAKE_REFUSE")\nif refuse:\n    print(refuse)\n    sys.exit(3)\n')


def holder(directory):
    """A live process whose command line names laptop-auto-apply, as a running job's does."""
    script = Path(directory) / 'laptop-auto-apply-holder'
    script.write_text('#!/bin/sh\nsleep 60\n')
    script.chmod(0o755)
    return subprocess.Popen([str(script)], start_new_session=True)


def stop(proc):
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def path_without(name, directory):
    """A PATH of symlinks to every program on PATH except name (the job without GNU timeout: the perl fallback)."""
    directory.mkdir()
    for entry in os.environ['PATH'].split(os.pathsep):
        if not os.path.isdir(entry):
            continue
        for program in os.listdir(entry):
            target = directory / program
            if program != name and not target.exists() and not target.is_symlink():
                target.symlink_to(Path(entry) / program)
    return str(directory)


def git(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def chunk(name, state, checks=1, root_pending=False, root_why=None, root_unapplied=False, verify_checks=None):
    if root_pending and root_why is None:
        root_why = 'never'
    return dict(name=name, state=state, root_pending=root_pending, root_why=root_why, root_unapplied=root_unapplied,
                verify_checks=checks if verify_checks is None else verify_checks,
                checks={f'{name}-check-{i}': {'status': 'FAIL'} for i in range(checks)})


class AutoApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.home = self.dir / 'home'
        self.home.mkdir()
        self.base = self.home / '.config/laptop-setup/auto-apply'
        self.base.mkdir(parents=True)
        self.out = self.dir / 'state/laptop-setup/auto-apply'
        # The checkout: the files the script runs from it, a .venv python, and origin as a file:// remote
        self.src = self.dir / 'src'
        (self.src / 'scripts').mkdir(parents=True)
        (self.src / 'scripts/parse-config.py').write_text(FAKE_PARSE_CONFIG)
        (self.src / '.gitignore').write_text('.venv/\nconfig.yml\n')
        (self.src / 'secrets').mkdir()
        (self.src / 'secrets/vault.yml').write_text('stub: true\n')
        git('init', '-q', '-b', 'main', cwd=self.src)
        git('add', '-A', cwd=self.src)
        git('commit', '-q', '-m', 'first', cwd=self.src)
        self.origin = self.dir / 'origin.git'
        git('clone', '-q', '--bare', str(self.src), str(self.origin))
        self.origin_url = f'file://{self.origin}'
        self.checkout = self.dir / 'checkout'
        git('clone', '-q', self.origin_url, str(self.checkout), cwd=self.dir)
        (self.checkout / '.venv/bin').mkdir(parents=True)
        (self.checkout / '.venv/bin/python3').symlink_to(sys.executable)
        (self.checkout / 'config.yml').write_text('profile: work\n')
        self.bin = self.dir / 'bin'
        self.bin.mkdir()
        for name, body in (('make', FAKE_MAKE), ('ps', FAKE_PS)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.log = self.dir / 'make.log'
        self.env_log = self.dir / 'env.log'
        self.tty_log = self.dir / 'tty.log'
        self.parse_log = self.dir / 'parse.log'
        self.state = self.dir / 'state.json'
        self.ps_out = self.dir / 'ps.txt'
        self.write_state([chunk('dotfiles', 'DIRTY'), chunk('agents', 'APPLIED'), chunk('desktop', 'PENDING', 0),
                          chunk('packages', 'DIRTY'), chunk('sys_mounts', 'DIRTY'),
                          chunk('ssh_authorized_keys', 'DIRTY')])
        self.configure()

    def tearDown(self):
        self.tmp.cleanup()

    def configure(self, chunks='dotfiles agents desktop', checkout=None, origin=None):
        (self.base / 'auto-apply.conf').write_text(
            f'# managed\ncheckout={checkout or self.checkout}\norigin={origin or self.origin_url}\nchunks={chunks}\n')

    def write_state(self, rows):
        self.state.write_text(json.dumps(dict(schema=1, chunks=rows)))

    def job_env(self, env):
        return dict(GIT_ENV, HOME=str(self.home), PATH=f'{self.bin}:{os.environ["PATH"]}',
                    LAPTOP_AUTO_APPLY_DIR=str(self.base), XDG_STATE_HOME=str(self.dir / 'state'),
                    FAKE_LOG=str(self.log), FAKE_ENV_LOG=str(self.env_log), FAKE_TTY_LOG=str(self.tty_log),
                    FAKE_PARSE_LOG=str(self.parse_log), FAKE_STATE=str(self.state), FAKE_PS_OUT=str(self.ps_out),
                    NOKEY='0', NOSUDO='0', CHUNK='sys_mounts', **env)

    def run_job(self, **env):
        # Under a terminal, as a person would start it: the job itself must leave it behind. /bin/bash as the deployed
        # shebang runs it: bash 3.2 on macOS.
        primary, secondary = pty.openpty()
        try:
            return subprocess.run(['/bin/bash', str(SCRIPT)], env=self.job_env(env), stdin=secondary,
                                  capture_output=True, text=True, timeout=60)
        finally:
            os.close(primary)
            os.close(secondary)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def applies(self, since=0):
        return [c.split()[2].removeprefix('CHUNK=') for c in self.calls()[since:] if c.split()[1] == 'apply']

    def status(self):
        return (self.base / 'status').read_text()

    def assert_skipped(self, result, reason):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(self.status(), r'^skipped \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \S+ ')
        self.assertIn(reason, self.status())
        self.assertIn(reason, result.stdout)

    def push_upstream(self, name='new'):
        upstream = self.dir / 'upstream'
        if not upstream.exists():
            git('clone', '-q', str(self.origin), str(upstream), cwd=self.dir)
        (upstream / name).write_text('x\n')
        git('add', name, cwd=upstream)
        git('commit', '-q', '-m', name, cwd=upstream)
        git('push', '-q', 'origin', 'main', cwd=upstream)
        return git('rev-parse', 'HEAD', cwd=upstream)

    def test_applies_only_due_allowlisted_chunks_without_sudo_or_key(self):
        result = self.run_job()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls()
        self.assertEqual(calls[:2], ['--no-print-directory pull', '--no-print-directory state JSON=1'])
        self.assertEqual([c for c in calls if ' apply ' in f' {c} '],
                         ['--no-print-directory apply CHUNK=dotfiles NOKEY=1 NOSUDO=1 QUIET=1',
                          '--no-print-directory apply CHUNK=desktop NOKEY=1 NOSUDO=1 QUIET=1'])
        # desktop has no check on this host: only dotfiles is verified
        self.assertEqual([c for c in calls if 'verify' in c], ['--no-print-directory verify CHUNK=dotfiles'])
        head = git('rev-parse', 'HEAD', cwd=self.checkout)
        self.assertRegex(self.status(), rf'^ok \S+ {head[:8]} applied: dotfiles desktop\n$')
        self.assertTrue((self.out / 'dotfiles.log').exists())
        self.assertTrue((self.base / 'last-ok').exists())

    def test_never_with_a_terminal_or_inherited_settings(self):
        self.run_job()
        self.assertFalse(self.tty_log.exists(), self.tty_log.read_text() if self.tty_log.exists() else '')
        for line in self.env_log.read_text().splitlines():
            self.assertTrue(line.endswith('NOKEY=unset NOSUDO=unset CHUNK=unset RUNNING=1'), line)

    def test_pulls_main_before_reading_state(self):
        upstream = self.push_upstream()
        result = self.run_job()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(git('rev-parse', 'HEAD', cwd=self.checkout), upstream)
        self.assertIn(upstream[:8], self.status())

    def test_a_chunk_is_applied_once_per_commit_and_config(self):
        self.run_job()
        first = len(self.calls())
        (self.base / 'last-ok').unlink()
        result = self.run_job()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.applies(first), [])
        self.assertRegex(self.status(), '^failed .*still due after a verified apply at this commit: dotfiles desktop')
        self.assertFalse((self.base / 'last-ok').exists())
        # A config.yml change is a new input: applied again
        (self.checkout / 'config.yml').write_text('profile: personal\n')
        second = len(self.calls())
        self.run_job()
        self.assertEqual(self.applies(second), ['dotfiles', 'desktop'])
        # So is a new commit on main
        self.push_upstream()
        third = len(self.calls())
        self.run_job()
        self.assertEqual(self.applies(third), ['dotfiles', 'desktop'])

    def test_apply_failure_is_recorded_and_not_verified(self):
        result = self.run_job(FAKE_APPLY_RC_dotfiles='2')
        self.assertEqual(result.returncode, 1)
        self.assertFalse([c for c in self.calls() if 'verify' in c])
        self.assertRegex(self.status(), r'^failed .* applied: desktop; apply failed: dotfiles\n$')

    def test_a_failure_stays_reported_until_main_moves_or_a_day_passes(self):
        self.run_job(FAKE_APPLY_RC_dotfiles='2')
        first = len(self.calls())
        result = self.run_job()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.applies(first), [])
        self.assertRegex(self.status(), r'^failed .*failed earlier at this commit: dotfiles')
        # After the retry interval the chunk is tried again
        second = len(self.calls())
        result = self.run_job(LAPTOP_AUTO_APPLY_RETRY_AFTER='0')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.applies(second), ['dotfiles'])
        self.assertRegex(self.status(),
                         r'^failed .*applied: dotfiles; still due after a verified apply at this commit: desktop')

    def test_a_verify_failure_stays_reported(self):
        self.run_job(FAKE_VERIFY_RC='1')
        self.assertIn('verify failed: dotfiles', self.status())
        result = self.run_job()
        self.assertEqual(result.returncode, 1)
        self.assertIn('failed earlier at this commit: dotfiles', self.status())

    ROOT_LINE = 'FAIL  macos-firewall — firewall off, run: make apply CHUNK=desktop (needs sudo)\\n'
    SUMMARY = '\\n--- {p} PASS / {w} WARN / {f} FAIL / {s} SKIP (total {t}) ---\\n'
    ROOT_ONLY = 'PASS  a\\n' + ROOT_LINE + SUMMARY.format(p=1, w=0, f=1, s=0, t=2)

    def desktop(self, **kw):
        self.write_state([chunk('desktop', 'PENDING', kw.pop('checks', 2), **kw)])
        self.configure(chunks='desktop')

    def assert_verify_failed(self, out, rc='1', **kw):
        self.desktop(**kw)
        (self.base / 'attempted').unlink(missing_ok=True)
        result = self.run_job(FAKE_VERIFY_RC=rc, FAKE_VERIFY_OUT=out)
        self.assertEqual(result.returncode, 1, result.stdout + self.status())
        self.assertIn('verify failed: desktop', self.status())

    def test_root_pending_is_ok_and_not_retried_until_main_moves(self):
        self.desktop(root_pending=True)
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.ROOT_ONLY)
        self.assertEqual(result.returncode, 0, result.stdout + self.status())
        self.assertRegex(self.status(), r"^ok .*waiting for the owner's root apply: desktop")
        self.assertIn('desktop', (self.base / 'attempted').read_text())
        self.assertIn('root-pending', (self.base / 'attempted').read_text())
        first = len(self.calls())
        row = chunk('desktop', 'PENDING', 2, root_pending=True)
        row['checks'] = {'macos-firewall': {'status': 'FAIL', 'detail': 'off (needs sudo)'}, 'a': {'status': 'PASS'}}
        self.write_state([row])
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(self.applies(first), [])
        self.assertRegex(self.status(), r"^ok .*waiting for the owner's root apply: desktop")

    def test_root_pending_does_not_hide_a_new_failure(self):
        self.desktop(root_pending=True)
        self.assertEqual(self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.ROOT_ONLY).returncode, 0)
        row = chunk('desktop', 'PENDING', 2, root_pending=True)
        row['checks'] = {'macos-firewall': {'status': 'PASS'}, 'a': {'status': 'FAIL', 'detail': 'missing'}}
        self.write_state([row])
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT='PASS  macos-firewall\\nFAIL  a — missing\\n'
                              + self.SUMMARY.format(p=1, w=0, f=1, s=0, t=2))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('verify failed: desktop', self.status())

    def test_root_pending_for_owned_and_config_changes_too(self):
        for why in ('owned', 'config'):
            with self.subTest(why=why):
                self.desktop(root_pending=True, root_why=why)
                result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.ROOT_ONLY)
                self.assertEqual(result.returncode, 0, result.stdout + self.status())
                self.assertRegex(self.status(), r"waiting for the owner's root apply: desktop")
                (self.base / 'attempted').unlink()

    def test_a_first_apply_with_no_stamp_is_root_pending(self):
        self.desktop(root_unapplied=True)
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.ROOT_ONLY)
        self.assertEqual(result.returncode, 0, result.stdout + self.status())
        self.assertRegex(self.status(), r"waiting for the owner's root apply: desktop")

    def test_a_non_root_check_failing_beside_root_ones_is_still_a_failure(self):
        out = ('PASS  a\\n' + self.ROOT_LINE + 'FAIL  aerospace-config — missing\\n'
               + self.SUMMARY.format(p=1, w=0, f=2, s=0, t=3))
        self.assert_verify_failed(out, checks=3, root_pending=True)

    def test_root_checks_failing_with_no_root_work_pending_is_still_a_failure(self):
        self.assert_verify_failed(self.ROOT_ONLY, root_pending=False)

    def test_root_checks_failing_when_only_shared_files_changed_is_a_failure(self):
        self.assert_verify_failed(self.ROOT_ONLY, root_pending=True, root_why='shared')

    def test_the_generic_only_skip_is_a_failure_alone_and_beside_a_root_failure(self):
        skip = 'SKIP  x — check did not run on this box (not applicable, or needs root)\\n'
        self.assert_verify_failed('PASS  a\\n' + skip + self.SUMMARY.format(p=1, w=0, f=0, s=1, t=2), root_pending=True)
        out = skip + self.ROOT_LINE + self.SUMMARY.format(p=0, w=0, f=1, s=1, t=2)
        self.assert_verify_failed(out, root_pending=True)

    def test_a_needs_root_read_failure_warning_is_not_applied(self):
        warn = 'WARN  x — could not read it (needs root (re-run: sudo make verify))\\n'
        self.desktop(root_pending=True)
        result = self.run_job(FAKE_VERIFY_RC='1',
                              FAKE_VERIFY_OUT='PASS  a\\n' + warn + self.SUMMARY.format(p=1, w=1, f=0, s=0, t=2))
        self.assertRegex(self.status(), r'^warned .*verify warned: desktop\(x\)', result.stdout)

    def test_needs_sudo_inside_a_non_root_detail_is_a_failure(self):
        out = ('PASS  a\\nFAIL  x — needs sudo (tailscale up) to fix it, not a root check\\n'
               + self.SUMMARY.format(p=1, w=0, f=1, s=0, t=2))
        self.assert_verify_failed(out, root_pending=True)

    def test_a_root_failure_then_a_cut_short_verify_is_a_failure(self):
        # No summary line: the run crashed or was killed after the root failure
        self.assert_verify_failed('PASS  a\\n' + self.ROOT_LINE, rc='1', root_pending=True)
        # A summary but fewer checks than the chunk has
        self.assert_verify_failed(self.ROOT_ONLY, checks=3, root_pending=True)

    def test_a_summary_total_that_disagrees_with_the_check_count_is_a_failure(self):
        # Right number of status lines, but the summary counts a different total
        out = 'PASS  a\\n' + self.ROOT_LINE + self.SUMMARY.format(p=1, w=0, f=1, s=0, t=3)
        self.assert_verify_failed(out, root_pending=True)

    def test_root_pending_through_a_real_make_that_exits_2(self):
        # GNU make exits 2 when its recipe exits 1: the exit code that reaches the job
        real = shutil.which('make')
        if not real:
            self.skipTest('no make')
        makefile = self.dir / 'Makefile.verify'
        makefile.write_text('verify:\n\t@printf \'%b\' "$$FAKE_VERIFY_OUT"; exit 1\n')
        self.desktop(root_pending=True)
        result = self.run_job(FAKE_REAL_MAKE=real, FAKE_MAKEFILE=str(makefile), FAKE_VERIFY_OUT=self.ROOT_ONLY)
        self.assertEqual(result.returncode, 0, result.stdout + self.status())
        self.assertRegex(self.status(), r"waiting for the owner's root apply: desktop")
        (self.base / 'attempted').unlink()
        result = self.run_job(FAKE_REAL_MAKE=real, FAKE_MAKEFILE=str(makefile), FAKE_VERIFY_OUT=self.ROOT_LINE)
        self.assertEqual(result.returncode, 1, result.stdout + self.status())

    def test_the_check_count_comes_from_verify_checks_not_the_cached_results(self):
        # quick mode with no cache: no per-check results, yet verify runs two checks
        self.write_state([dict(chunk('desktop', 'PENDING', 0, root_pending=True), verify_checks=2)])
        self.configure(chunks='desktop')
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.ROOT_ONLY)
        self.assertEqual(result.returncode, 0, result.stdout + self.status())
        self.assertRegex(self.status(), r"waiting for the owner's root apply: desktop")
        (self.base / 'attempted').unlink()
        self.write_state([dict(chunk('desktop', 'PENDING', 2, root_pending=True), verify_checks=3)])
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.ROOT_ONLY)
        self.assertEqual(result.returncode, 1, result.stdout + self.status())

    def test_a_stale_root_pending_record_is_retried_when_nothing_is_root_pending_now(self):
        self.desktop(root_pending=True)
        self.assertEqual(self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.ROOT_ONLY).returncode, 0)
        first = len(self.calls())
        self.desktop(root_pending=False)
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.ROOT_ONLY)
        self.assertEqual(self.applies(first), ['desktop'])
        self.assertEqual(result.returncode, 1, result.stdout + self.status())
        self.assertIn('verify failed: desktop', self.status())

    WARN_ONLY = ('PASS  a\\n' + 'WARN  agent-tmp — large (owner step)\\n'
                 + 'WARN  agent-getty — not connected (owner step)\\n'
                 + 'N/A   x (Linux-only check; nothing to verify on macOS)\\n'
                 + '\\n--- 1 PASS / 2 WARN / 0 SKIP (total 3) ---\\n')

    def warned_state(self, evidence):
        row = chunk('desktop', 'DIRTY', 0, verify_checks=4)
        row.update(evidence=evidence, checks={name: {'status': 'WARN', 'detail': 'd (owner step)'}
                                              for name in ('agent-tmp', 'agent-getty')})
        self.write_state([row])
        self.configure(chunks='desktop')

    def test_a_verify_with_warnings_only_is_ok_and_names_them(self):
        self.warned_state('changed since apply: f')
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.WARN_ONLY)
        self.assertEqual(result.returncode, 0, result.stdout + self.status())
        self.assertRegex(self.status(), r'^ok \S+ \S+ applied: desktop; verify warnings: desktop\(agent-tmp,agent-getty\)\n$')
        self.assertTrue((self.base / 'last-ok').exists())
        # The warnings keep the chunk due: not applied again, not a failure, still named
        self.warned_state('warning checks: agent-tmp, agent-getty')
        first = len(self.calls())
        result = self.run_job()
        self.assertEqual(result.returncode, 0, result.stdout + self.status())
        self.assertEqual(self.applies(first), [])
        self.assertRegex(self.status(), r'^ok .*verify warnings: desktop\(agent-tmp,agent-getty\)')
        # Anything besides warnings making it due is still a failure
        for evidence in ('failed checks: b. warning checks: agent-tmp', 'changed since apply: f. warning checks: agent-tmp'):
            with self.subTest(evidence=evidence):
                self.warned_state(evidence)
                result = self.run_job()
                self.assertEqual(result.returncode, 1, result.stdout + self.status())
                self.assertIn('still due after a verified apply at this commit: desktop', self.status())

    def test_a_fail_or_skip_beside_warnings_is_still_a_failure(self):
        for status in ('FAIL', 'SKIP'):
            with self.subTest(status=status):
                out = ('PASS  a\\n' + 'WARN  w — d\\n' + status + '  b — d\\n'
                       + self.SUMMARY.format(p=1, w=1, f=int(status == 'FAIL'), s=int(status == 'SKIP'), t=3))
                self.assert_verify_failed(out, checks=3)
                self.assertNotIn('verify warnings', self.status())

    def test_a_warning_not_marked_as_the_owner_step_is_not_applied(self):
        owner = 'WARN  agent-tmp — large (owner step)\\n'
        for wording in ('some wording nobody has seen', 'could not be checked', '(owner step) and more'):
            with self.subTest(wording=wording):
                (self.base / 'attempted').unlink(missing_ok=True)
                (self.base / 'last-ok').unlink(missing_ok=True)
                self.desktop(checks=3)
                out = 'PASS  a\\n' + owner + 'WARN  w — ' + wording + '\\n' + self.SUMMARY.format(p=1, w=2, f=0, s=0, t=3)
                result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=out)
                self.assertEqual(result.returncode, 0, result.stdout + self.status())
                self.assertRegex(self.status(), r'^warned \S+ \S+ applied: none; verify warned: desktop\(agent-tmp,w\)\n$')
                self.assertFalse((self.base / 'last-ok').exists())
        self.warned_checks_state('WARN')
        first = len(self.calls())
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(self.applies(first), [])
        self.assertRegex(self.status(), r'^warned .*verify warned earlier at this commit: desktop')
        # a day later it is tried again
        first = len(self.calls())
        self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=out, LAPTOP_AUTO_APPLY_RETRY_AFTER='0')
        self.assertEqual(self.applies(first), ['desktop'])

    def test_a_warned_record_of_an_older_runner_is_verified_again(self):
        self.warned_state('changed since apply: f')
        self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.WARN_ONLY)
        attempted = self.base / 'attempted'
        self.assertIn(' owner-warned ', attempted.read_text())
        attempted.write_text(attempted.read_text().replace(' owner-warned ', ' warned '))
        first = len(self.calls())
        self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.WARN_ONLY)
        self.assertEqual(self.applies(first), ['desktop'])

    def warned_checks_state(self, status):
        row = chunk('desktop', 'DIRTY', 0, verify_checks=2)
        row.update(evidence=status + ' checks', checks={'w': {'status': status, 'detail': 'd'}})
        self.write_state([row])

    def test_a_check_failing_after_a_verify_warning_is_a_failure(self):
        out = 'PASS  a\\nWARN  w — d\\n' + self.SUMMARY.format(p=1, w=1, f=0, s=0, t=2)
        self.desktop()
        self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=out)
        self.warned_checks_state('FAIL')
        first = len(self.calls())
        result = self.run_job()
        self.assertEqual(self.applies(first), [])
        self.assertEqual(result.returncode, 1, result.stdout + self.status())
        self.assertIn('verify failed: desktop', self.status())

    def test_make_state_counts_only_marked_warnings_as_applied(self):
        self.warned_state('changed since apply: f')
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.WARN_ONLY)
        self.assertEqual(result.returncode, 0, result.stdout + self.status())
        row = chunk('desktop', 'DIRTY', 0, verify_checks=4)
        row.update(evidence='warning checks: w', checks={'w': {'status': 'WARN', 'detail': 'anything else'}})
        self.write_state([row])
        result = self.run_job()
        self.assertEqual(result.returncode, 1, result.stdout + self.status())
        self.assertIn('still due after a verified apply at this commit: desktop', self.status())

    def test_each_count_is_checked_on_its_own(self):
        line = 'WARN  w — d (owner step)\\n'
        # one line per check, but the total disagrees
        self.assert_verify_failed('PASS  a\\n' + line + self.SUMMARY.format(p=2, w=1, f=0, s=0, t=3))
        # the total agrees, but a line is missing
        self.assert_verify_failed(line + self.SUMMARY.format(p=1, w=1, f=0, s=0, t=2))
        # a failure or skip counted with no line for it
        for f, k in ((1, 0), (0, 1)):
            self.assert_verify_failed('PASS  a\\n' + line + self.SUMMARY.format(p=0, w=1, f=f, s=k, t=2))

    def test_a_signal_or_a_timeout_after_the_summary_is_a_failure(self):
        self.assert_verify_failed(self.WARN_ONLY, rc='139', checks=4)
        real = shutil.which('make')
        if not real:
            self.skipTest('no make')
        makefile = self.dir / 'Makefile.verify'
        makefile.write_text('verify:\n\t@printf \'%b\' "$$FAKE_VERIFY_OUT"; sleep 30\n')
        self.desktop(checks=4)
        (self.base / 'attempted').unlink(missing_ok=True)
        result = self.run_job(FAKE_REAL_MAKE=real, FAKE_MAKEFILE=str(makefile), FAKE_VERIFY_OUT=self.WARN_ONLY,
                              LAPTOP_AUTO_APPLY_STEP_TIMEOUT='3')
        self.assertIn('verify failed: desktop(timed-out)', self.status(), result.stdout)

    def test_an_unchecked_check_beside_a_warning_keeps_a_later_run_failing(self):
        self.warned_state('changed since apply: f')
        result = self.run_job(FAKE_VERIFY_RC='1', FAKE_VERIFY_OUT=self.WARN_ONLY)
        self.assertEqual(result.returncode, 0, result.stdout + self.status())
        for status in ('UNKNOWN', 'ROOT-UNKNOWN'):
            with self.subTest(status=status):
                row = chunk('desktop', 'DIRTY', 0, verify_checks=4)
                row.update(evidence='warning checks: agent-tmp',
                           checks={'agent-tmp': {'status': 'WARN', 'detail': 'd (owner step)'}, 'b': {'status': status}})
                self.write_state([row])
                result = self.run_job()
                self.assertEqual(result.returncode, 1, result.stdout + self.status())
                self.assertIn('still due after a verified apply at this commit: desktop', self.status())

    def test_warnings_in_a_cut_short_verify_are_a_failure(self):
        self.assert_verify_failed('PASS  a\\nWARN  w — d\\n')
        self.assert_verify_failed(self.WARN_ONLY, checks=5)

    def test_a_timed_out_verify_stays_reported(self):
        result = self.run_job(FAKE_SLEEP_verify='30', LAPTOP_AUTO_APPLY_STEP_TIMEOUT='2')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(self.status(), r'^failed .*verify failed: dotfiles\(timed-out\)')
        first = len(self.calls())
        self.assertEqual(self.run_job().returncode, 1)
        self.assertEqual(self.applies(first), [])
        self.assertIn('failed earlier at this commit: dotfiles', self.status())

    def test_a_timed_out_apply_is_tried_again_at_the_next_run(self):
        result = self.run_job(FAKE_SLEEP_apply='30', LAPTOP_AUTO_APPLY_TIMEOUT='1')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(self.status(), r'^failed .*apply failed: dotfiles\(timed-out\) desktop\(timed-out\)')
        first = len(self.calls())
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(self.applies(first), ['dotfiles', 'desktop'])

    def test_a_hung_pull_and_a_failing_state_are_errors(self):
        result = self.run_job(FAKE_SLEEP_pull='30', LAPTOP_AUTO_APPLY_STEP_TIMEOUT='1')
        self.assertEqual(result.returncode, 1)
        self.assertRegex(self.status(), r'^error .*make pull timed out')
        result = self.run_job(FAKE_STATE_RC='2')
        self.assertEqual(result.returncode, 1)
        self.assertRegex(self.status(), r'^error .*make state failed: state broke')
        self.assertEqual(self.applies(), [])

    def test_stops_when_the_checkout_changes_under_the_run(self):
        # dotfiles' apply leaves a tracked change: nothing else is verified or applied
        result = self.run_job(FAKE_ON_APPLY=f'echo changed >> {self.checkout}/.gitignore')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.applies(), ['dotfiles'])
        self.assertFalse([c for c in self.calls() if 'verify' in c])
        self.assertRegex(self.status(), r'^skipped .*applied: dotfiles; stopped before verifying dotfiles: tracked changes')
        # Never verified, so not done: once the checkout is clean again it is applied and verified
        git('checkout', '.gitignore', cwd=self.checkout)
        first = len(self.calls())
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(self.applies(first), ['dotfiles', 'desktop'])
        self.assertIn('--no-print-directory verify CHUNK=dotfiles', self.calls()[first:])

    def test_stops_when_another_run_starts_under_it(self):
        result = self.run_job(FAKE_ON_APPLY=f'echo "1 ansible-playbook {self.checkout}/site.yml" > {self.ps_out}')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.applies(), ['dotfiles'])
        self.assertIn('stopped before verifying dotfiles: another run is active: ansible-playbook', self.status())

    def test_stops_when_head_moves_under_it(self):
        result = self.run_job(FAKE_ON_APPLY='git commit -q --allow-empty -m moved')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('stopped before verifying dotfiles: HEAD moved', self.status())

    def test_rechecks_the_checkout_after_the_pull(self):
        result = self.run_job(FAKE_ON_PULL=f'echo x > {self.checkout}/stray.yml')
        self.assert_skipped(result, 'after the pull: untracked files: stray.yml')
        self.assertEqual(self.calls(), ['--no-print-directory pull'])

    def test_nothing_due(self):
        self.write_state([chunk('dotfiles', 'APPLIED'), chunk('agents', 'UNKNOWN'), chunk('desktop', 'OFF')])
        result = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.applies(), [])
        self.assertIn('nothing due on the allowlist', self.status())

    def test_refuses_chunks_outside_the_permitted_set(self):
        for bad in ['sys_mounts', 'ssh_authorized_keys', 'repos', 'ssh_client', 'containers', 'dotfiles;id']:
            with self.subTest(bad=bad):
                self.configure(chunks=f'dotfiles {bad}')
                result = self.run_job()
                self.assertEqual(result.returncode, 1)
                self.assertRegex(self.status(), r'^error .*refusing chunk')
                self.assertEqual(self.calls(), [])

    def test_skips_a_branch_other_than_main(self):
        git('checkout', '-q', '-b', 'feature', cwd=self.checkout)
        self.assert_skipped(self.run_job(), 'checkout is on feature, not main')
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.base / 'last-ok').exists())

    def test_failed_git_inspection_skips_before_running_checkout_code(self):
        wrapper = self.bin / 'git'
        for query in ('ls-files -v', 'ls-files --others', 'status --porcelain'):
            with self.subTest(query=query):
                wrapper.write_text(f'#!/bin/sh\ncase "$*" in *"{query}"*) exit 128;; esac\nexec "{shutil.which("git")}" "$@"\n')
                wrapper.chmod(0o755)
                if query.startswith('status'):
                    (self.checkout / 'scripts/parse-config.py').write_text(FAKE_PARSE_CONFIG + '\n# changed\n')
                self.assert_skipped(self.run_job(), 'git inspection failed')
                self.assertFalse(self.parse_log.exists())
                self.assertEqual(self.calls(), [])

    def test_skips_tracked_changes(self):
        (self.checkout / '.gitignore').write_text('changed\n')
        self.assert_skipped(self.run_job(), 'tracked changes: .gitignore')
        self.assertEqual(self.calls(), [])

    def test_skips_files_git_is_told_not_to_check(self):
        git('update-index', '--skip-worktree', 'secrets/vault.yml', cwd=self.checkout)
        (self.checkout / 'secrets/vault.yml').write_text('$ANSIBLE_VAULT;1.1;AES256\n')
        self.assertEqual(self.run_job().returncode, 0)
        self.assertRegex(self.status(), '^ok ')
        for flag in ('--skip-worktree', '--assume-unchanged'):
            with self.subTest(flag=flag):
                git('update-index', flag, '.gitignore', cwd=self.checkout)
                (self.checkout / '.gitignore').write_text('hidden\n')
                self.assert_skipped(self.run_job(), 'files git does not check for changes: .gitignore')
                git('update-index', flag.replace('--', '--no-'), '.gitignore', cwd=self.checkout)
                git('checkout', '.gitignore', cwd=self.checkout)

    def test_skips_untracked_files(self):
        (self.checkout / 'stray.yml').write_text('x: 1\n')
        self.assert_skipped(self.run_job(), 'untracked files: stray.yml')
        self.assertEqual(self.calls(), [])

    def test_runs_with_only_the_toolbox_lock_untracked(self):
        # Fedora's toolbox leaves this empty file in the working directory; the Ansible wrapper allows it too
        (self.checkout / 'toolbox').mkdir()
        lock = self.checkout / 'toolbox/migrate.lock'
        lock.touch()
        self.assertEqual(self.run_job().returncode, 0)
        self.assertRegex(self.status(), '^ok ')
        lock.write_text('x\n')
        self.assert_skipped(self.run_job(), 'untracked files: toolbox/migrate.lock')
        lock.write_text('')
        (self.checkout / 'toolbox/stray').touch()
        self.assert_skipped(self.run_job(), 'untracked files: toolbox/stray')
        (self.checkout / 'toolbox/stray').unlink()
        lock.unlink()
        empty = self.checkout.parent / 'empty'
        empty.touch()
        lock.symlink_to(empty)
        self.assert_skipped(self.run_job(), 'untracked files: toolbox/migrate.lock')

    def test_skips_files_the_wrapper_refuses(self):
        self.assert_skipped(self.run_job(FAKE_REFUSE='group_vars/all/extra.yml: ignored'),
                            'files the Ansible wrapper refuses: group_vars/all/extra.yml')
        self.assertEqual(self.calls(), [])

    def process_in(self, directory):
        proc = subprocess.Popen(['sleep', '60'], cwd=directory)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc.pid

    def test_skips_while_another_run_is_active_in_the_checkout(self):
        # A playbook started from the checkout (its working directory there)
        inside = self.process_in(self.checkout)
        self.ps_out.write_text(f'1 /bin/zsh\n{inside} python3 .venv/bin/ansible-playbook site.yml --tags dotfiles\n')
        self.assert_skipped(self.run_job(), 'another run is active: python3 .venv/bin/ansible-playbook')
        self.assertEqual(self.calls(), [])
        # One naming a path in it
        self.ps_out.write_text(f'1 bash {self.checkout}/scripts/pull.sh\n')
        self.assert_skipped(self.run_job(), f'another run is active: bash {self.checkout}/scripts/pull.sh')
        self.assertEqual(self.calls(), [])

    def test_runs_elsewhere_do_not_block(self):
        # Ansible tests in another checkout or a temporary directory, and a syntax check here
        elsewhere = self.process_in(self.dir)
        sibling = self.dir / 'checkout-other'
        sibling.mkdir()
        self.ps_out.write_text(f'{elsewhere} python3 .venv/bin/ansible-playbook play.yml\n'
                               f'1 ansible-playbook {sibling}/site.yml\n'
                               f'1 ansible-playbook {self.checkout}/site.yml --syntax-check\n')
        self.assertEqual(self.run_job().returncode, 0)
        self.assertRegex(self.status(), '^ok ')

    def test_skips_a_held_lock_and_leaves_it(self):
        proc = holder(self.dir)
        self.addCleanup(stop, proc)
        time.sleep(0.3)
        owner = f'{proc.pid} 2026-12-10T00:00:00Z\n'
        (self.base / 'lock').mkdir()
        (self.base / 'lock/owner').write_text(owner)
        result = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertIn('another run holds', result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual((self.base / 'lock/owner').read_text(), owner)
        self.assertFalse((self.base / 'status').exists())

    def test_takes_over_the_lock_of_a_dead_run_or_a_reused_pid(self):
        dead = subprocess.Popen(['true'])
        dead.wait()
        # A pid now running something else (this test) is not a holder either, however recent the lock
        for owner in (f'{dead.pid} dead', f'{os.getpid()} reused', 'garbage'):
            with self.subTest(owner=owner):
                (self.base / 'attempted').unlink(missing_ok=True)
                (self.base / 'lock').mkdir()
                (self.base / 'lock/owner').write_text(owner + '\n')
                since = len(self.calls())
                result = self.run_job()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f'taking over the lock of a run that is gone: {owner}', result.stdout)
                self.assertTrue(self.calls()[since:])
                self.assertFalse((self.base / 'lock').exists())
                self.assertEqual(list(self.base.glob('lock.stale.*')), [])
        # An owner file not written yet: a run between its mkdir and the write
        (self.base / 'lock').mkdir()
        result = self.run_job()
        self.assertIn('another run is taking', result.stdout)
        self.assertTrue((self.base / 'lock').exists())

    def test_a_lock_taken_over_by_another_run_is_not_removed(self):
        # The run's own apply finds its lock replaced (it was declared stale): the new holder keeps it
        result = self.run_job(FAKE_ON_APPLY=f'echo "999 newer" > {self.base}/lock/owner')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.base / 'lock/owner').read_text(), '999 newer\n')

    def test_perl_limiter_stops_at_once_when_its_child_was_already_reaped(self):
        # Linux can reap an exited command in the limiter's blocking waitpid before perl runs its TERM handler; the
        # handler must not then wait out the grace for a child that is gone. A module forces that order.
        mod = self.dir / 'perl5'
        mod.mkdir()
        (mod / 'ReapFirst.pm').write_text(
            'package ReapFirst;\nBEGIN { *CORE::GLOBAL::waitpid = sub { my $r = CORE::waitpid($_[0], $_[1]);\n'
            '  kill "TERM", $$ if $_[1] == 0; $r } }\n1;\n')
        text = SCRIPT.read_text()
        func = text[text.index('limited() {'):text.index('\n}\n', text.index('limited() {')) + 3]
        env = dict(os.environ, PATH=path_without('timeout', self.dir / 'no-timeout'), PERL5LIB=str(mod),
                   PERL5OPT='-MReapFirst')
        started = time.monotonic()
        run = subprocess.run(['/bin/bash', '-c', func + "limited 60 /bin/sh -c 'sleep 0.2'"], env=env,
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 143, run.stderr)
        self.assertLess(time.monotonic() - started, 5, run.stderr)

    def test_a_signal_ends_the_apply_and_is_recorded(self):
        no_timeout = path_without('timeout', self.dir / 'no-timeout')
        for label, path in (('timeout', None), ('perl', f'{self.bin}:{no_timeout}')):
            with self.subTest(limit=label):
                started = Path(f'{self.log}.started')
                started.unlink(missing_ok=True)
                env = self.job_env({'FAKE_SLEEP_apply': '120'})
                if path:
                    env['PATH'] = path
                proc = subprocess.Popen(['/bin/bash', str(SCRIPT)], env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                deadline = time.monotonic() + 30
                while not (started.exists() and started.read_text().strip()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                apply_pid = int(started.read_text())
                sent = time.monotonic()
                proc.send_signal(signal.SIGTERM)
                output = proc.communicate(timeout=60)[0]
                # At once, not when the hour-long apply would end; and the apply is gone with the job
                self.assertLess(time.monotonic() - sent, 20, output)
                self.assertEqual(proc.returncode, 1, output)
                self.assertRegex(self.status(), r'^error .*stopped by a signal')
                self.assertFalse((self.base / 'lock').exists())
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        os.kill(apply_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.1)
                else:
                    os.kill(apply_pid, signal.SIGKILL)
                    self.fail(f'the apply outlived the stopped job ({label})')

    def test_no_apply_starts_that_the_run_budget_would_not_cover(self):
        result = self.run_job(LAPTOP_AUTO_APPLY_BUDGET='100', LAPTOP_AUTO_APPLY_TIMEOUT='60',
                              LAPTOP_AUTO_APPLY_STEP_TIMEOUT='60')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.applies(), [])
        self.assertIn("stopped before applying dotfiles: the run's time budget (100s) would not cover it", self.status())

    def test_skips_an_origin_other_than_the_expected_url(self):
        for url in ['git@github.com:example/laptop-setup.git', 'https://github.com/someone-else/laptop-setup']:
            with self.subTest(url=url):
                git('remote', 'set-url', 'origin', url, cwd=self.checkout)
                self.assert_skipped(self.run_job(), f'origin is {url}, not {self.origin_url}')
                self.assertEqual(self.calls(), [])

    def test_origin_matches_without_a_git_suffix_or_slash(self):
        git('remote', 'set-url', 'origin', f'{self.origin_url}/', cwd=self.checkout)
        self.configure(origin=self.origin_url.removesuffix('.git'))
        self.assertEqual(self.run_job().returncode, 0)
        self.assertRegex(self.status(), '^ok ')

    def test_refuses_an_ssh_origin_setting(self):
        self.configure(origin='git@github.com:example/laptop-setup.git')
        self.assertEqual(self.run_job().returncode, 1)
        self.assertRegex(self.status(), r'^error .*origin must be an https://')
        self.assertEqual(self.calls(), [])

    def test_skips_a_linked_worktree(self):
        linked = self.dir / 'linked'
        git('worktree', 'add', '-q', '-b', 'other', str(linked), cwd=self.checkout)
        self.configure(checkout=linked)
        self.assert_skipped(self.run_job(), 'is a linked worktree')
        self.assertEqual(self.calls(), [])

    def test_runs_no_checkout_code_on_local_commits(self):
        (self.checkout / 'local').write_text('x\n')
        git('add', 'local', cwd=self.checkout)
        git('commit', '-q', '-m', 'local', cwd=self.checkout)
        self.push_upstream()  # diverged, not only ahead
        self.assert_skipped(self.run_job(), 'main has local commits not on origin/main')
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.parse_log.exists())

    def test_fetches_origin_before_judging_local_commits(self):
        # main already holds origin's new commit, but refs/remotes/origin/main has not seen it yet
        upstream = self.push_upstream()
        git('pull', '-q', '--ff-only', str(self.origin), 'main', cwd=self.checkout)
        self.assertNotEqual(git('rev-parse', 'refs/remotes/origin/main', cwd=self.checkout), upstream)
        result = self.run_job()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(self.status(), rf'^ok \S+ {upstream[:8]} ')

    def test_pull_failure_is_an_error(self):
        result = self.run_job(FAKE_PULL_RC='1')
        self.assertEqual(result.returncode, 1)
        self.assertRegex(self.status(), r'^error .*make pull failed: pull broke')
        self.assertEqual(self.calls(), ['--no-print-directory pull'])

    def test_missing_settings_is_an_error(self):
        (self.base / 'auto-apply.conf').unlink()
        result = self.run_job()
        self.assertEqual(result.returncode, 1)
        self.assertIn(f'no {self.base}/auto-apply.conf', self.status())
        self.assertEqual(self.calls(), [])


class LimitedTests(unittest.TestCase):
    @unittest.skipUnless(Path('/usr/bin/perl').exists(), 'no /usr/bin/perl')
    def test_perl_fallback_ends_the_whole_process_group(self):
        source = SCRIPT.read_text()
        limited = source[source.index('limited() {'):source.index('timed_out() {')]
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            tools = d / 'bin'
            tools.mkdir()
            for name in ('sh', 'sleep'):
                (tools / name).symlink_to(shutil.which(name))
            pid_file = d / 'pid'
            started = time.monotonic()
            # No timeout on PATH: the perl fallback runs; sh starts a child that would outlive a kill of sh alone
            command = f'limited 1 sh -c "sleep 30 & echo \\$! > {pid_file}; wait"'
            result = subprocess.run(['/bin/bash', '-c', limited + command],
                                    env={'PATH': str(tools)}, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 124, result.stderr)
            self.assertLess(time.monotonic() - started, 20)
            child = int(pid_file.read_text())
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                os.kill(child, signal.SIGKILL)
                self.fail('the command\'s child outlived the time limit')
            ok = subprocess.run(['/bin/bash', '-c', limited + 'limited 5 sh -c "exit 3"'], env={'PATH': str(tools)})
            self.assertEqual(ok.returncode, 3)


class WrapperLockTests(unittest.TestCase):
    """scripts/verify-ansible-args.sh refuses a playbook run while the job holds its lock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.stub = self.dir / 'ansible-playbook'
        self.stub.write_text('#!/bin/sh\nexit 0\n')
        self.stub.chmod(0o755)
        (self.dir / 'lock').mkdir()
        self.owner = self.dir / 'lock/owner'

    def tearDown(self):
        self.tmp.cleanup()

    def wrapper(self, *args, **env):
        full = {k: v for k, v in os.environ.items() if k != 'LAPTOP_AUTO_APPLY_RUNNING'}
        full.update(LAPTOP_AUTO_APPLY_DIR=str(self.dir), **env)
        wrapper = str(ROOT / 'scripts/verify-ansible-args.sh')
        return subprocess.run([shutil.which('bash'), wrapper, str(self.stub), *args],
                              env=full, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=max(120, TEST_TIMEOUT))

    def test_refuses_while_a_live_job_holds_the_lock(self):
        proc = holder(self.dir)
        self.addCleanup(stop, proc)
        time.sleep(0.3)
        self.owner.write_text(f'{proc.pid} 2026-12-10T00:00:00Z\n')
        result = self.wrapper('site.yml')
        self.assertEqual(result.returncode, 125)  # the wrapper's refusal status: no Ansible attempt
        self.assertIn(f'the unattended apply (laptop-auto-apply, pid {proc.pid}) is running', result.stderr)
        self.assertIn(f'remove the lock: rm -r {self.dir}/lock', result.stderr)
        self.assertIn('unattended apply', self.wrapper('site.yml', '-e', 'x=C').stderr)
        for args, env in ((('site.yml', '--check'), {}), (('site.yml', '-CD'), {}), (('site.yml', '-vC'), {}),
                          (('site.yml', '--syntax-check'), {}), (('site.yml',), {'LAPTOP_AUTO_APPLY_RUNNING': '1'})):
            with self.subTest(args=args, env=env):
                self.assertNotIn('unattended apply', self.wrapper(*args, **env).stderr)

    def test_a_dead_holder_or_a_reused_pid_does_not_block(self):
        dead = subprocess.Popen(['true'])
        dead.wait()
        # A live pid that is not the job (this test, as after pid reuse) does not count either
        for pid in (dead.pid, os.getpid()):
            with self.subTest(pid=pid):
                self.owner.write_text(f'{pid} 2026-12-10T00:00:00Z\n')
                self.assertNotIn('unattended apply', self.wrapper('site.yml').stderr)

    def test_the_test_runner_hides_the_real_lock(self):
        # make test-scripts runs suites that call the wrapper with the real HOME: they must not see a live job's lock
        check = ('test -d "$LAPTOP_AUTO_APPLY_DIR" && test -z "$(ls -A "$LAPTOP_AUTO_APPLY_DIR")" '
                 '&& test "$LAPTOP_AUTO_APPLY_DIR" != "$HOME/.config/laptop-setup/auto-apply"')
        env = dict(os.environ, LAPTOP_AUTO_APPLY_DIR=str(Path.home() / '.config/laptop-setup/auto-apply'))
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/run-tests.py'), '--jobs', '1', '--', check],
                                env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class AutoApplyRoleTests(unittest.TestCase):
    """roles/dotfiles/tasks/auto_apply.yml with neither systemd nor a real launchctl (a stub logs its calls)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.home = self.dir / 'home'
        self.home.mkdir()
        self.main = self.dir / 'main'
        self.main.mkdir()
        (self.main / 'README').write_text('x\n')
        git('init', '-q', '-b', 'main', cwd=self.main)
        git('add', '-A', cwd=self.main)
        git('commit', '-q', '-m', 'first', cwd=self.main)
        # The apply runs from a linked worktree; the job must still follow the main checkout
        self.linked = self.dir / 'linked'
        git('worktree', 'add', '-q', '-b', 'feature', str(self.linked), cwd=self.main)
        self.launchctl_log = self.dir / 'launchctl.log'
        self.launchctl = self.dir / 'launchctl'
        self.launchctl.write_text(f'#!/bin/sh\necho "$*" >> {self.launchctl_log}\n'
                                  'case "$1" in print) exit 1 ;; esac\nexit 0\n')
        self.launchctl.chmod(0o755)
        # A temporary HOME does not keep `systemctl --user` off the real user manager: stub it, and
        # point the session at a runtime directory with no manager in case the stub is ever bypassed
        self.systemctl_log = self.dir / 'systemctl.log'
        self.stubs = self.dir / 'stubs'
        self.stubs.mkdir()
        (self.stubs / 'systemctl').write_text(f'#!/bin/sh\necho "$*" >> {self.systemctl_log}\n')
        (self.stubs / 'systemctl').chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def play(self, env=None, **settings):
        play = [{'hosts': 'localhost', 'gather_facts': False,
                 'vars': dict({'ansible_facts': {'user_dir': str(self.home), 'user_uid': 'none'}, 'is_linux': False,
                               'is_macos': False, 'ansible_managed': 'Ansible managed',
                               'dotfiles_github_user': 'fixture-owner', 'dotfiles_homebrew_prefix': '/opt/homebrew',
                               '_launchd_agent_launchctl': str(self.launchctl),
                               '_launchd_agent_domain': 'gui/test',
                               'auto_apply_enabled': False, 'auto_apply_chunks': ['dotfiles', 'agents', 'desktop'],
                               'auto_apply_checkout': ''}, **settings),
                 'tasks': [{'ansible.builtin.include_role': {'name': 'dotfiles', 'tasks_from': 'auto_apply'}}]}]
        path = self.linked / 'play.yml'
        path.write_text(yaml.safe_dump(play))
        ansible = ROOT / '.venv/bin/ansible-playbook'
        full = {k: v for k, v in GIT_ENV.items() if k not in ('LAPTOP_AUTO_APPLY_RUNNING', 'DBUS_SESSION_BUS_ADDRESS')}
        full.update(PATH=f'{self.stubs}{os.pathsep}{full["PATH"]}', XDG_RUNTIME_DIR=str(self.dir / 'run'))
        full.update(ANSIBLE_NOCOLOR='1', ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'),
                    ANSIBLE_COLLECTIONS_PATH=str(ROOT / 'collections'), ANSIBLE_ROLES_PATH=str(ROOT / 'roles'),
                    ANSIBLE_PYTHON_INTERPRETER=sys.executable, **(env or {}))
        return subprocess.run([str(ansible if ansible.exists() else shutil.which('ansible-playbook')),
                               '-i', 'localhost,', '-c', 'local', str(path)], cwd=self.linked, env=full,
                              capture_output=True, text=True, timeout=max(180, TEST_TIMEOUT))

    def launchctl_calls(self):
        return self.launchctl_log.read_text().splitlines() if self.launchctl_log.exists() else []

    def test_enable_then_disable(self):
        result = self.play(auto_apply_enabled=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        conf = (self.home / '.config/laptop-setup/auto-apply/auto-apply.conf').read_text()
        self.assertIn(f'\ncheckout={self.main}\n', conf)
        self.assertIn('\norigin=https://github.com/fixture-owner/laptop-setup\n', conf)
        self.assertIn('\nchunks=dotfiles agents desktop\n', conf)
        script = self.home / '.local/bin/laptop-auto-apply'
        self.assertEqual(script.read_bytes(), SCRIPT.read_bytes())
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.home / '.config/laptop-setup').stat().st_mode & 0o777, 0o700)
        result = self.play()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(script.exists())
        self.assertFalse((self.home / '.config/laptop-setup/auto-apply/auto-apply.conf').exists())

    def test_linux_without_a_user_manager_links_the_timer(self):
        # user_uid 'none': no /run/user/none/systemd/private, as in a container or before the first login
        units = self.home / '.config/systemd/user'
        link = units / 'timers.target.wants/laptop-auto-apply.timer'
        result = self.play(auto_apply_enabled=True, is_linux=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), '../laptop-auto-apply.timer')
        self.assertTrue(link.resolve().is_file())
        self.assertIn('ExecStart=', (units / 'laptop-auto-apply.service').read_text())
        result = self.play(is_linux=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(link.is_symlink())
        self.assertFalse((units / 'laptop-auto-apply.timer').exists())
        self.assertFalse((units / 'laptop-auto-apply.service').exists())
        self.assertEqual(self.launchctl_calls(), [])
        # Without a user manager, neither turning it on nor off may call one
        self.assertFalse(self.systemctl_log.exists(),
                         self.systemctl_log.exists() and self.systemctl_log.read_text())

    def test_macos_job_is_not_reloaded_from_its_own_run(self):
        result = self.play(env={'LAPTOP_AUTO_APPLY_RUNNING': '1'}, auto_apply_enabled=True, is_macos=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.home / '.local/share/laptop-setup/launchd/com.laptop-setup.auto-apply.plist').exists())
        self.assertEqual(self.launchctl_calls(), [])
        self.assertIn('changed during its own run', result.stdout)
        result = self.play(env={'LAPTOP_AUTO_APPLY_RUNNING': '1'}, is_macos=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.launchctl_calls(), [])
        self.assertFalse((self.home / '.local/share/laptop-setup/launchd/com.laptop-setup.auto-apply.plist').exists())
        # From an apply outside the job it is loaded, and unloaded when turned off
        self.play(auto_apply_enabled=True, is_macos=True)
        self.assertIn('bootstrap gui/test', ' '.join(self.launchctl_calls()))
        self.play(is_macos=True)
        self.assertIn('bootout gui/none/com.laptop-setup.auto-apply', self.launchctl_calls()[-1])

    def test_refuses_unsafe_settings(self):
        for settings in ({'auto_apply_chunks': ['dotfiles', 'sys_mounts']}, {'auto_apply_chunks': ['repos']},
                         {'auto_apply_chunks': []}, {'auto_apply_chunks': 'dotfiles'},
                         {'auto_apply_checkout': 'relative/path'}, {'auto_apply_enabled': 'yes please'},
                         {'auto_apply_chunks': ['distrobox'], 'is_macos': True}):
            with self.subTest(settings=settings):
                result = self.play(**dict({'auto_apply_enabled': True}, **settings))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('auto_apply_chunks a non-empty list', result.stdout)
                self.assertFalse((self.home / '.local/bin/laptop-auto-apply').exists())
        for settings in ({'dotfiles_github_user': 'CHANGE_ME'},
                         {'agent_config_sync_url': 'git@github.com:fixture-owner/laptop-setup.git'}):
            with self.subTest(settings=settings):
                result = self.play(**dict({'auto_apply_enabled': True}, **settings))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('the job applies only a checkout whose origin is that URL', result.stdout)
                self.assertFalse((self.home / '.local/bin/laptop-auto-apply').exists())


class AutoApplySettingsTests(unittest.TestCase):
    def test_role_assert_script_and_defaults_agree_on_the_permitted_chunks(self):
        script = set(re.search(r'^permitted=" ([a-z_ ]+) "$', SCRIPT.read_text(), re.M)[1].split())
        tasks = yaml.safe_load(TASKS.read_text())
        that = ' '.join(tasks[0]['ansible.builtin.assert']['that'])
        role = set(re.search(r"reject\('in', \[([^\]]+)\]\)", that)[1].replace("'", '').replace(',', ' ').split())
        self.assertEqual(script, role)
        catalog = yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())['rollout_catalog']
        for name in script:
            self.assertEqual(catalog[name]['risk'], 'low', name)
            self.assertFalse(name.startswith(('sys_', 'ssh_')), name)
        # Its failures are the job's, which a dotfiles apply cannot clear: make smoke-test-user reports them
        self.assertNotIn('auto-apply', catalog['dotfiles']['verify'] + catalog['dotfiles'].get('verify_macos', []))
        defaults = yaml.safe_load(DEFAULTS.read_text())
        self.assertIs(defaults['auto_apply_enabled'], False)
        self.assertLessEqual(set(defaults['auto_apply_chunks']), script)


if __name__ == '__main__':
    if shutil.which('git') is None:
        sys.exit('git is required')
    unittest.main()
