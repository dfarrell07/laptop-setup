#!/usr/bin/env python3
"""agent-wait: wait for something you did not start, with a deadline, then exit so the harness wakes you.

Run it as its own background job (the Bash tool with run_in_background true, or a Monitor): when it exits, the harness
sends one notice with its last line, and that is what wakes an idle session. It never waits forever: --timeout is
required to stay finite (default 45m, at most 12h), and a wait that can no longer succeed says so and exits.

  agent-wait [--timeout 45m] [--every 5s] pid PID [PID...]
        done when every process is gone
  agent-wait [--timeout 45m] [--every 5s] file PATH REGEX [--pid P]
        done when a line of the last 4 MB of PATH matches REGEX (Python syntax, searched in each line). The file is read
        again on every try, so a rerun that truncates or replaces the log cannot hide a marker; an OLD marker in the
        same file does match at once, so wait on a fresh log. With --pid P, it stops when P is gone and no line
        matched, because a producer that exited without writing its marker will never write it.
  agent-wait [--timeout 45m] [--every 5s] cmd 'SHELL TEST'
        done when the test (sh -c, 60 s at most per try, never past the deadline) exits 0. A test that fails and does not
        parse (sh -n, run once after the first failed try) is a usage error, exit 2; any other non-zero exit, a missing
        command included, is tried again.
  agent-wait [--timeout 45m] [--every 5s] pr N [--repo OWNER/NAME]
        done when the PR is merged or every check has passed; WAIT-DEAD at the FIRST failed check, when the PR conflicts
        with its base (CI never starts), when it is closed, when no check has appeared after 10 minutes (draft, no
        workflow for this change), or when gh fails 5 times in a row. Needs gh logged in; no other tool or sleep loop.

Last line, always one of: WAIT-DONE <why> (exit 0); WAIT-TIMEOUT <how long> (exit 3); WAIT-DEAD <why> (exit 4);
usage errors exit 2. A signal ends it with WAIT-DEAD cancelled (exit 4). Waiting on a job you start yourself needs none of this: run the job with run_in_background and the
harness wakes you when it ends. Never wrap it in & , nohup or setsid, and never wait on a marker in a file another run
may rewrite: wait on the process (pid, or file with --pid).
"""
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time

DEFAULT_TIMEOUT = 45 * 60
MAX_TIMEOUT = 12 * 3600
MIN_EVERY = 1.0
NO_CHECKS_GRACE = 600  # seconds a PR may show no check before we call it dead
GH_FAILURES = 5
GH_TRY_SECONDS = 60
BAD_CONCLUSIONS = {'FAILURE', 'CANCELLED', 'TIMED_OUT', 'ACTION_REQUIRED', 'STARTUP_FAILURE', 'STALE'}
OK_CONCLUSIONS = {'SUCCESS', 'NEUTRAL', 'SKIPPED'}
CMD_TRY_SECONDS = 60
SCAN_BYTES = 4 * 1024 * 1024
RUNNING = []  # process group of the test in flight, for the signal handler
PID_TEXT = re.compile(r'[0-9]{1,9}')
UNITS = {'s': 1, 'm': 60, 'h': 3600}


def usage(message=None):
    if message:
        print(f'agent-wait: {message}', file=sys.stderr)
    print(__doc__.strip(), file=sys.stderr)
    return 2


def seconds(text):
    """'90', '90s', '45m', '2h' -> seconds, or None when it is not a duration."""
    m = re.fullmatch(r'(\d+(?:\.\d+)?)([smh]?)', text)
    return float(m.group(1)) * UNITS[m.group(2) or 's'] if m else None


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return proc_state(pid) != 'Z'  # a zombie is gone for our purposes


def proc_state(pid):
    """The process state letter: /proc on Linux, ps elsewhere (macOS); '' when neither tells."""
    try:
        with open(f'/proc/{pid}/stat', 'rb') as f:
            stat_line = f.read()
        return stat_line[stat_line.rfind(b')') + 2:].split()[0].decode('ascii')
    except (OSError, IndexError):
        pass
    try:
        out = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ''
    return out.strip()[:1]


class Overrun(Exception):
    """The pattern ran past the deadline."""


def overrun(signum, frame):
    raise Overrun


class FileWatch:
    """Searches the last 4 MB of a regular file on every poll: nothing to lose when the file shrinks or is replaced."""

    def __init__(self, path, pattern):
        self.path, self.pattern = path, re.compile(pattern)
        self.cut = False  # the last poll's search was cut off at its time limit, so the file was not fully searched

    def poll(self, left):
        """True when a line matches. A search still running after `left` seconds (at least a second, so a poll at the
        deadline can still finish a normal pattern) is cut off, because a pattern that backtracks for ever must not hold
        the wait past its deadline; that counts as no match and sets self.cut."""
        self.cut = False
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)  # a FIFO with no writer must not block the open
        except OSError:
            return False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return False
            start = max(0, st.st_size - SCAN_BYTES)
            os.lseek(fd, max(0, start - 1), os.SEEK_SET)  # one byte before the window says whether it begins at a line
            data = os.read(fd, SCAN_BYTES + 65536 + 1)
        except OSError:
            return False
        finally:
            os.close(fd)
        if start:
            before, data = data[:1], data[1:]
        lines = data.decode(errors='replace').split('\n')
        if start and before != b'\n':
            lines = lines[1:]  # the window began inside a line: its tail is not a line of its own
        if lines and not lines[-1]:
            lines.pop()  # the text after the last newline (or all of an empty file) is not a line
        found = False
        before_handler = signal.signal(signal.SIGALRM, overrun)
        try:
            try:
                signal.setitimer(signal.ITIMER_REAL, max(1.0, left))
                found = any(self.pattern.search(line) for line in lines)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
        except Overrun:  # also when the alarm lands as the search ends: a match already found stays found
            self.cut = not found
        finally:
            signal.signal(signal.SIGALRM, before_handler)
        return found


def pr_status(number, repo, waited, state, budget=GH_TRY_SECONDS):
    """(done, dead) for a PR from one `gh pr view`; state counts consecutive gh failures.

    Done means the PR is merged, or every check the PR head reports has passed and the merge state is known:
    a check that has not been created yet (a late job, a merge queue) is not seen, so use `pr` for a PR with
    its CI already started, and a draft with passing checks counts as done. budget caps the one gh call.
    """
    cmd = ['gh', 'pr', 'view', number, '--json', 'state,mergeable,statusCheckRollup']
    if repo:
        cmd += ['--repo', repo]
    try:
        out = run_group(cmd, min(GH_TRY_SECONDS, budget), subprocess.PIPE)
        if out.returncode != 0:
            raise ValueError((out.stderr.strip().splitlines() or ['gh failed'])[0])
        data = json.loads(out.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        if isinstance(e, subprocess.TimeoutExpired) and budget < GH_TRY_SECONDS:
            return False, None  # the watch's own deadline cut the call short: that is a timeout, not a gh failure
        state['failures'] = state.get('failures', 0) + 1
        if state['failures'] >= GH_FAILURES:
            return False, ' '.join(f'gh failed {GH_FAILURES} times in a row: {e}'.split())
        return False, None
    state['failures'] = 0
    if data.get('state') == 'MERGED':
        return True, None
    if data.get('state') == 'CLOSED':
        return False, f'PR {number} is closed'
    if data.get('mergeable') == 'CONFLICTING':
        return False, f'PR {number} conflicts with its base, so CI will not run: rebase it'
    checks = [c for c in data.get('statusCheckRollup') or [] if isinstance(c, dict)]
    pending = 0
    for c in checks:
        name = c.get('name') or c.get('context') or 'a check'
        if c.get('__typename') == 'StatusContext' or ('context' in c and 'status' not in c):
            result = {'SUCCESS': 'ok', 'FAILURE': 'bad', 'ERROR': 'bad'}.get(c.get('state'), 'pending')
        elif c.get('status') != 'COMPLETED':
            result = 'pending'
        else:
            conclusion = c.get('conclusion') or ''
            result = 'bad' if conclusion in BAD_CONCLUSIONS else 'ok' if conclusion in OK_CONCLUSIONS else 'pending'
        if result == 'bad':
            return False, f'check {name} failed on PR {number}'
        pending += result == 'pending'
    if not checks:
        if waited >= NO_CHECKS_GRACE:
            return False, f'PR {number} has no check after {int(waited)}s (draft, or no workflow runs for this change)'
        return False, None
    return pending == 0 and data.get('mergeable') not in (None, '', 'UNKNOWN'), None


def run_test(command, limit):
    """True when the test exits 0 within limit seconds; a test that overruns is killed with its children."""
    if limit <= 0:
        return False
    try:
        return run_group(['sh', '-c', command], min(CMD_TRY_SECONDS, limit), subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run_group(argv, limit, output):
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    try:  # no signal between the spawn and the record of its group: cancelled() must find it
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=output, text=True,
                                start_new_session=True, preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_SETMASK, blocked))
        RUNNING.append(proc.pid)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
    try:
        with proc:  # closes both pipes, also after a timeout
            try:
                stdout, stderr = proc.communicate(timeout=max(0.05, limit))
            except subprocess.TimeoutExpired:
                kill_group(proc.pid)
                raise
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    finally:
        RUNNING.clear()


def kill_group(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def cancelled(signum, frame):
    for pgid in RUNNING:  # a test in flight must not outlive us
        kill_group(pgid)
    print('WAIT-DEAD cancelled by a signal')
    sys.stdout.flush()
    os._exit(4)


def main(argv):
    if argv[:1] in (['--help'], ['-h']):
        print(__doc__.strip())
        return 0
    timeout, every, rest = DEFAULT_TIMEOUT, 5.0, list(argv)
    pid_guard = None
    while rest and rest[0].startswith('--'):
        flag = rest.pop(0)
        if flag in ('--timeout', '--every') and rest:
            value = seconds(rest.pop(0))
            if value is None or value <= 0:
                return usage(f'{flag} takes a duration such as 90s, 45m or 2h')
            if flag == '--timeout':
                timeout = value
            else:
                every = max(value, MIN_EVERY)
        else:
            return usage(f'unknown or incomplete option {flag}')
    if timeout > MAX_TIMEOUT:
        return usage('--timeout is at most 12h: a longer wait needs a CronCreate or a human')
    if not rest:
        return usage()
    kind, args = rest[0], rest[1:]
    check = None
    parse = {}  # cmd: the one sh -n check after the first failed try, and its error
    start = time.monotonic()
    signal.signal(signal.SIGTERM, cancelled)
    signal.signal(signal.SIGINT, cancelled)
    if kind == 'pid':
        if not args or not all(PID_TEXT.fullmatch(a) and int(a) > 1 for a in args):
            return usage('pid takes process numbers')
        pids = [int(a) for a in args]
        label = 'process ' + ' '.join(args)

        def check():
            return not any(pid_alive(p) for p in pids), None
    elif kind == 'file':
        if len(args) == 4 and args[2] == '--pid' and PID_TEXT.fullmatch(args[3]) and int(args[3]) > 1:
            pid_guard = int(args[3])
            args = args[:2]
        if len(args) != 2:
            return usage('file takes PATH REGEX [--pid P]')
        try:
            watch = FileWatch(args[0], args[1])
        except (re.error, OverflowError, ValueError, RecursionError) as e:  # a repeat count too big for the engine or int(), a nest too deep
            return usage(f'bad regex: {e}')
        label = 'a line of ' + ' '.join(args[0].split())

        def check():
            if watch.poll(timeout - (time.monotonic() - start)):
                return True, None
            if pid_guard is not None and not pid_alive(pid_guard) and not watch.cut:  # a cut search has not seen the whole file
                if watch.poll(timeout - (time.monotonic() - start)):  # one last read: it may have written the line as it exited
                    return True, None
                if watch.cut:  # that read was cut too: the line it wrote as it exited may be in the part not searched
                    return False, None
                return False, ' '.join(f'process {pid_guard} exited and {args[0]} has no line matching {args[1]}'.split())
            return False, None
    elif kind == 'cmd':
        if len(args) != 1:
            return usage("cmd takes one quoted test: cmd 'gh pr view 5 --json state -q .state | grep -q MERGED'")
        label = 'the test'

        def check():
            if run_test(args[0], timeout - (time.monotonic() - start)):
                return True, None
            if not parse:  # a test that cannot parse fails every try: ask sh -n once, after the first failure, never before
                parse['checked'] = True  # (sh -n does not run the test's own shopt lines, so a valid test must try first)
                try:
                    parsed = subprocess.run(['sh', '-n', '-c', args[0]], stdin=subprocess.DEVNULL, capture_output=True,
                                            text=True, timeout=10)
                except (OSError, subprocess.TimeoutExpired):
                    parsed = None  # cannot check: the tries decide
                if parsed is not None and parsed.returncode != 0:
                    parse['error'] = ' '.join(parsed.stderr.split())[:200]
            return False, None
    elif kind == 'pr':
        repo = None
        if len(args) == 3 and args[1] == '--repo' and re.fullmatch(r'[\w.-]+/[\w.-]+', args[2]):
            repo = args[2]
            args = args[:1]
        if len(args) != 1 or not re.fullmatch(r'[0-9]{1,7}', args[0]):
            return usage('pr takes a number: pr N [--repo OWNER/NAME]')
        label = f'PR {args[0]}'
        gh_state = {}

        def check():
            waited = time.monotonic() - start
            if waited >= timeout:
                return False, None  # out of time: no new gh call, the loop reports the timeout
            return pr_status(args[0], repo, waited, gh_state, timeout - waited)
    else:
        return usage(f'unknown condition {kind}')
    while True:
        done, dead = check()
        if parse.get('error'):
            return usage(f'the cmd test fails and has a shell syntax error (sh -n): {parse["error"]}')
        if done:
            print(f'WAIT-DONE {label} after {int(time.monotonic() - start)}s')
            return 0
        if dead:
            print(f'WAIT-DEAD {dead}')
            return 4
        if time.monotonic() - start >= timeout:
            print(f'WAIT-TIMEOUT {label} not seen in {int(timeout)}s')
            return 3
        time.sleep(min(every, max(0.05, timeout - (time.monotonic() - start))))


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
