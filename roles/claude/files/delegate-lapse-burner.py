#!/usr/bin/env python3
"""delegate-lapse-burner: spend a shared account's lapsing quota on one read-only review per run (macOS LaunchAgent
com.laptop-setup.delegate-lapse-burner, installed by roles/claude; docs/agent-config.md § "Delegate lapse burner").

Every run (launchd StartInterval, 15 minutes by default) does at most one `delegate run`:

1. flock (exclusive, non-blocking) on <state>/lapse-burner.lock; held by another burner or a manual loop: exit 0, quiet.
   The lock stays held for the whole run, so it is the one burner lock for this machine.
2. <state>/lapse-burner.next holds an epoch time (a backoff); earlier than that: exit 0, quiet.
3. Take the next prompt file of ~/.local/share/delegate-lapse-prompts/*.txt (rotation index in lapse-burner.index) and run
   `delegate run --group personal --kind audit --target claude:personal2 --lapse-only --prompt-file F` (no --write:
   read-only), then `delegate wait DIR`. (`--group personal`, not auto: launchd starts jobs in /, where auto only guesses
   and delegate refuses a shared account.) `--lapse-only` (delegate 0.38.3 or later) makes delegate start only when a fresh
   reading of the account says `shared lapse`; otherwise it exits 1 with `not started: not in a lapse (...)`. The script
   never runs without the flag: an older delegate answers a usage error, which is logged and backs off an hour. Any
   refusal or failure writes a backoff (15 minutes for busy or a `shared lapse` reason such as a nearly full 5-hour
   window; 60 for any other `not started:` or a usage error, to spare reads of another person's account) and one line
   to lapse-burner.log.
4. A finished review stays in delegate's run dir; one line `DATE | prompt | result path` goes to
   lapse-burner-results.log.

Always exits 0: launchd must not respawn-loop, and outside a lapse the run is a quiet no-op. Python standard library
only, no shell. LAPSE_BURNER_DELEGATE (a fake delegate) and LAPSE_BURNER_STATE (the state directory) exist for the
tests.

Before a run it refreshes origin/main of the two checkouts the prompts read (at most hourly): the run's sandbox cannot
fetch, so a stale checkout would be reviewed as if current. Public HTTPS only, no credentials, global git config off
(an insteadOf rule could turn it into an SSH fetch that waits for a hardware key); failures are ignored.
"""
import fcntl
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

TARGET = 'claude:personal2'
BACKOFF_SECONDS = 15 * 60
LONG_BACKOFF_SECONDS = 60 * 60  # refused outside the lapse window: ask again rarely
USAGE_ERROR = re.compile(r'usage:|unrecognized arguments|unknown (option|argument)|invalid choice', re.I)
RUN_TIMEOUT = 120  # `delegate run` starts in the background and prints the run directory at once
WAIT_SECONDS = 35 * 60  # delegate caps a run at 30 minutes
MAX_BYTES = 100_000  # a log is trimmed once it passes this ...
KEEP_BYTES = 60_000  # ... down to at most this many bytes of its newest lines
MAX_LINE = 400
CHECKOUTS = ('laptop-setup', 'claude-skills')  # ~/src/dfarrell07/<name>, as the prompts name them
REFRESH_SECONDS = 60 * 60
FETCH_TIMEOUT = 120


def state_dir():
    return os.environ.get('LAPSE_BURNER_STATE') or os.path.join(os.path.expanduser('~'), '.local', 'state', 'delegate')


def prompt_dir():
    return os.path.join(os.path.expanduser('~'), '.local', 'share', 'delegate-lapse-prompts')


def find_delegate():
    override = os.environ.get('LAPSE_BURNER_DELEGATE')
    if override:
        return override if os.access(override, os.X_OK) else None
    found = shutil.which('delegate')
    if found:
        return found
    home = os.path.join(os.path.expanduser('~'), '.local', 'bin', 'delegate')
    return home if os.access(home, os.X_OK) else None


def one_line(text, limit=MAX_LINE):
    """Printable ASCII on one line, so a log line stays one line whatever delegate printed."""
    return re.sub(r'[^\x20-\x7e]+', ' ', str(text)).strip()[:limit]


def stamp():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def trim(path):
    """Keep the newest whole lines, KEEP_BYTES at most, once the file passes MAX_BYTES."""
    if os.path.getsize(path) <= MAX_BYTES:
        return
    with open(path, 'rb') as handle:
        lines = handle.read().splitlines(keepends=True)
    kept, size = [], 0
    for line in reversed(lines):
        if size + len(line) > KEEP_BYTES:
            break
        kept.append(line)
        size += len(line)
    fd, tmp = tempfile.mkstemp(prefix='.trim.', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(b''.join(reversed(kept)))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def append(path, line):
    """Add one line and trim; the burner lock is held by the caller, so no second writer."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, 'ab') as handle:
        handle.write((one_line(line) + '\n').encode('ascii'))
    trim(path)


def note(state, text):
    append(os.path.join(state, 'lapse-burner.log'), '%s %s' % (stamp(), text))


def backoff_for(text, rc=None):
    """Seconds to wait after a failure with this text: busy and a `shared lapse` reason (even one that holds the run back,
    such as a nearly full 5-hour window) ask again in 15 minutes. Any other `not started:` (such as `not in a lapse`) and a
    usage error (a delegate too old to know --lapse-only) ask again in an hour."""
    if 'busy with another' in text or 'shared lapse' in text:
        return BACKOFF_SECONDS
    if 'not started' in text or rc == 2 or USAGE_ERROR.search(text):
        return LONG_BACKOFF_SECONDS
    return BACKOFF_SECONDS


def back_off(state, text='', rc=None):
    path = os.path.join(state, 'lapse-burner.next')
    with open(path, 'w') as handle:
        handle.write('%d\n' % (time.time() + backoff_for(text, rc)))
    os.chmod(path, 0o600)


def read_number(path, default=0.0):
    try:
        with open(path) as handle:
            return float(handle.read().strip())
    except (OSError, ValueError):
        return default


def prompts():
    directory = prompt_dir()
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith('.txt'))
    except OSError:
        return []
    return [os.path.join(directory, n) for n in names if os.path.isfile(os.path.join(directory, n))]


def child_env():
    home_bin = os.path.join(os.path.expanduser('~'), '.local', 'bin')
    return dict(os.environ, PATH=os.pathsep.join([home_bin, os.environ.get('PATH', '')]))


def delegate(binary, args, timeout):
    """(returncode, stdout, stderr); returncode None when it timed out or could not start."""
    try:
        proc = subprocess.run([binary] + args, capture_output=True, text=True, errors='replace', timeout=timeout,
                              stdin=subprocess.DEVNULL, env=child_env())
    except subprocess.TimeoutExpired:
        return None, '', 'timed out after %d s' % timeout
    except OSError as err:
        return None, '', err.strerror or str(err)
    return proc.returncode, proc.stdout, proc.stderr


def refresh_checkouts(state):
    stamp_path = os.path.join(state, 'lapse-burner.fetched')
    if 0 <= time.time() - read_number(stamp_path) < REFRESH_SECONDS:  # a stamp in the future (clock jump) does not block
        return
    with open(stamp_path, 'w') as handle:  # also after a failure: do not hammer an unreachable remote
        handle.write('%d\n' % time.time())
    base = os.environ.get('LAPSE_BURNER_GIT_BASE', 'https://github.com/dfarrell07')  # the tests point it at local repos
    env = {k: v for k, v in os.environ.items() if k not in ('GIT_ASKPASS', 'SSH_ASKPASS', 'GCM_INTERACTIVE')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    # the global config is off, so the settings that matter are passed: check objects, give up on a stalled link before
    # the kill, never touch submodules, FETCH_HEAD or auto maintenance in the owner's repository
    options = ['-c', 'fetch.fsckObjects=true', '-c', 'core.askPass=', '-c', 'http.lowSpeedLimit=1000',
               '-c', 'http.lowSpeedTime=30', '-c', 'gc.auto=0', '-c', 'maintenance.auto=false']
    for name in CHECKOUTS:
        path = os.path.join(os.path.expanduser('~'), 'src', 'dfarrell07', name)
        if not os.path.exists(os.path.join(path, '.git')):
            continue
        try:
            subprocess.run(['git'] + options + ['-C', path, 'fetch', '--quiet', '--no-tags', '--no-recurse-submodules',
                            '--no-write-fetch-head', '%s/%s.git' % (base, name),
                            '+refs/heads/main:refs/remotes/origin/main'], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=FETCH_TIMEOUT, env=env)
        except (OSError, subprocess.TimeoutExpired):
            pass


def burn(state, binary, files):
    index_path = os.path.join(state, 'lapse-burner.index')
    index = int(read_number(index_path)) % len(files)
    prompt = files[index]
    refresh_checkouts(state)
    name = os.path.splitext(os.path.basename(prompt))[0]
    rc, out, err = delegate(binary, ['run', '--group', 'personal', '--kind', 'audit', '--target', TARGET,
                                     '--lapse-only', '--prompt-file', prompt], RUN_TIMEOUT)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if rc != 0 or not lines:
        why = one_line(err or out) or ('exit %s' % rc)
        note(state, 'run %s refused or failed (%s): %s' % (name, 'timeout' if rc is None else 'rc=%s' % rc, why))
        back_off(state, '%s %s' % (err, out), rc)  # a refusal leaves the index alone: the same prompt is next
        return
    rundir = lines[0]  # followed by `  started parallel: ...`, `  note: ...` and `  next: ...` lines
    with open(index_path, 'w') as handle:
        handle.write('%d\n' % ((index + 1) % len(files)))
    if not os.path.isdir(rundir):
        note(state, 'run %s printed no run directory: %s' % (name, one_line(out)))
        back_off(state)
        return
    rc, out, err = delegate(binary, ['wait', rundir, '--timeout', str(WAIT_SECONDS)], WAIT_SECONDS + 120)
    if rc == 124:
        note(state, 'run %s still running after %d minutes: %s' % (name, WAIT_SECONDS // 60, rundir))
        back_off(state)
        return
    result = None
    failure = None
    for line in out.splitlines():
        # delegate wait prints `<i> <target> ok  <path>.md <N>B <verdict>` or `<i> <target> FAIL ...` per target
        match = re.match(r'\d+\s+\S+\s+(ok\s+)?(.*)$', line.strip())
        if not match:
            continue
        found = re.search(r'(/\S+\.md)\s+\d+B\b', match.group(2))
        if match.group(1) and found and result is None:
            result = found.group(1)
        elif match.group(2).startswith('FAIL') and failure is None:
            failure = line.strip()
    if failure or not result or rc != 0:
        reason = failure or err or out or 'rc=%s' % rc
        note(state, 'run %s %s' % (name, one_line(reason)))
        back_off(state, reason)
        return
    append(os.path.join(state, 'lapse-burner-results.log'), '%s | %s | %s' % (stamp(), name, result))


def run():
    state = state_dir()
    os.makedirs(state, mode=0o700, exist_ok=True)
    lock = os.open(os.path.join(state, 'lapse-burner.lock'), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another burner (or Mac Setup's manual loop) holds it
    try:
        if time.time() < read_number(os.path.join(state, 'lapse-burner.next')):
            return
        binary = find_delegate()
        files = prompts()
        if not binary or not files:
            return
        burn(state, binary, files)
    finally:
        os.close(lock)


def main():
    try:
        run()
    except Exception as err:  # noqa: BLE001 - launchd must not respawn-loop on any error
        try:
            note(state_dir(), 'error: %s: %s' % (type(err).__name__, one_line(err)))
        except Exception:  # noqa: BLE001
            print('delegate-lapse-burner: %s' % one_line(err), file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
