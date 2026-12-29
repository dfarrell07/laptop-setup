#!/usr/bin/env python3
"""delegate-budget-log: append one line per run to the delegate budget log (installed by roles/claude; docs/agent-config.md
§ "Delegate budget log").

Every ~3 hours from delegate-budget-log.timer (Linux) or the com.laptop-setup.delegate-budget-log LaunchAgent (macOS).
One `delegate budget --json` call (with DELEGATE_SCHEDULED=1: a scheduled call leaves another person's accounts out, so the
log has no row for them), with no --fresh and no other probe of any account (like any budget call, it may kick
an unstarted agy weekly pool with one short run, 15-minute cooldown). Not free: delegate caches a reading
for 300 s, so each run makes one real read per account that is not shared (a haiku probe for Claude, the codex
app-server, agy's usage call): cheap, but 8 reads a day per account at 3 hours. The reply is reduced to
`<UTC time> <target>=<verdict>[,p<pace>][,<lowest pool left>%] ...`, for example
`2026-12-10T05:38:15Z claude:personal=ok,p1.05,77% agy:personal=blocked,0% claude:work=metered`.
Only those fields are read from the reply: nothing else of it (and so no token, were one ever in it) is kept. A failed
call logs `error: <short reason>` and exits 1 (the timer unit shows failed). delegate itself exits 1 when a target's
verdict is an error yet still prints the full JSON: that is summarised and ends in ` rc=1`, with exit 1. The log is
${XDG_STATE_HOME:-~/.local/state}/delegate/budget.log (directory 0700, file 0600); a flock on budget.log.lock beside it
serialises concurrent runs; past MAX_BYTES the oldest lines are dropped until KEEP_BYTES remain. DELEGATE_BUDGET_LOG
replaces the path and DELEGATE_BUDGET_TIMEOUT the 180 s limit (tests).
"""
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback

MAX_BYTES = 200_000  # rotate above this ...
KEEP_BYTES = 100_000  # ... down to at most this many bytes of the newest lines
MAX_LINE = 2000


def timeout_seconds():
    """DELEGATE_BUDGET_TIMEOUT (tests) or 180; the unit's TimeoutStartSec is 5 minutes."""
    try:
        return max(1, int(os.environ.get('DELEGATE_BUDGET_TIMEOUT') or 180))
    except ValueError:
        return 180


def log_path():
    path = os.environ.get('DELEGATE_BUDGET_LOG')
    if path:
        return os.path.abspath(path)
    state = os.environ.get('XDG_STATE_HOME') or os.path.join(os.path.expanduser('~'), '.local', 'state')
    return os.path.join(state, 'delegate', 'budget.log')


def clean(text, limit=60):
    """A short single-line token: printable ASCII without spaces, so a log line stays one word per field."""
    return re.sub(r'[^A-Za-z0-9._:+-]', '_', str(text))[:limit]


def summarize(data):
    """`target=verdict[,p<pace>][,<lowest pool left>%]` per target, in the order delegate lists them."""
    fields = []
    for group in (data.get('groups') or {}).values():
        for entry in group or []:
            if not isinstance(entry, dict) or not entry.get('target'):
                continue
            parts = [clean(entry.get('verdict') or 'unknown')]
            pace = entry.get('r')
            if isinstance(pace, (int, float)) and not isinstance(pace, bool):
                parts.append('p%.2f' % pace)
            left = [pool['left'] for pool in entry.get('pools') or []
                    if isinstance(pool, dict) and isinstance(pool.get('left'), (int, float))
                    and not isinstance(pool.get('left'), bool)]
            if left:
                parts.append('%d%%' % round(min(left)))
            fields.append('%s=%s' % (clean(entry['target']), ','.join(parts)))
    return ' '.join(fields) or 'no targets'


def run_delegate():
    """(line body, exit status). The JSON is summarised even when delegate exits non-zero (it does so for an error
    verdict but prints everything); a short error text only when there is none."""
    home_bin = os.path.join(os.path.expanduser('~'), '.local', 'bin')
    # DELEGATE_SCHEDULED=1: a timer's call never reads or uses another person's account (delegate's rule), so the log has
    # only the owner's own accounts.
    env = dict(os.environ, PATH=os.pathsep.join([home_bin, os.environ.get('PATH', '')]), DELEGATE_SCHEDULED='1')
    try:
        proc = subprocess.Popen(['delegate', 'budget', '--json'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError:
        return 'error: delegate not found', 1
    try:
        out, _ = proc.communicate(timeout=timeout_seconds())
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # its probes too: a child holding the pipe would block the read
        except OSError:
            pass
        proc.communicate()
        return 'error: delegate budget timed out', 1
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        if proc.returncode:
            return 'error: delegate budget exit %d' % proc.returncode, 1
        return 'error: delegate budget printed %s' % ('no JSON' if data is None else 'unexpected JSON'), 1
    if proc.returncode:
        return '%s rc=%d' % (summarize(data), proc.returncode), 1
    return summarize(data), 0


def rotate(path):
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
    fd, tmp = tempfile.mkstemp(prefix='.budget.', dir=os.path.dirname(path))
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
    directory = os.path.dirname(path)
    if os.environ.get('DELEGATE_BUDGET_LOG'):  # a path someone chose: its directory is theirs, left as it is
        os.makedirs(directory, exist_ok=True)
    else:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
    data = (line[:MAX_LINE] + '\n').encode('ascii', 'replace')
    lock = os.open(path + '.lock', os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)  # appends and the rotation rewrite of concurrent runs take turns
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        rotate(path)
    finally:
        os.close(lock)


def main():
    stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    try:
        body, status = run_delegate()
    except Exception as err:  # delegate cannot be run, or its reply is not one summarize() can read: the log says so too
        traceback.print_exc()
        body, status = 'error: delegate budget failed (%s)' % type(err).__name__, 1
    try:
        append(log_path(), '%s %s' % (stamp, body))
    except OSError as err:
        print('delegate-budget-log: cannot write %s: %s' % (log_path(), err.strerror or err), file=sys.stderr)
        return 1
    return status


if __name__ == '__main__':
    sys.exit(main())
