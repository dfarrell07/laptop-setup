#!/usr/bin/env python3
"""delegate-cron-watch: tell the owner when scheduled delegate runs stop working (docs/delegate-cron.md § "Watching it").

delegate-cron cannot report its own death or a catalog nobody can trust any more, so this runs on its own timer (every 10
minutes), reads `delegate-cron status --json` and lists what is wrong. It starts no run, changes no catalog and runs no LLM.

Findings (id: when):
  unavailable   delegate-cron is missing, fails, times out or prints something that is not the status object (two looks in a row)
  untrusted     the catalog is not trusted (unsigned, edited since the touch, an old generation): nothing starts
  stale-clock   no tick for STALE_MINUTES (the timer is not running), or none ever (two looks in a row: a machine that has just
                woken runs its timers in any order)
  stopped:<id>  the task was stopped by a config or catalog bug and stays stopped until an agent stages a fix and it is signed
  failed:<id>   the task's last outcome is failed, no-result, stuck, lost, expired or fetch-failed
  failing:<id>  `delegate run` (or a prefetch) has failed to start the task FAIL_STREAK times in a row (status --json `fails`)
  starved:<id>  the task has been due, or has had fetched work queued, and not started for STARVED_HOURS of watched time while
                ticks are fresh. A task that fell due while the machine was off runs once when it is back, so only time this
                watcher saw with the machine awake counts; a wait that long means no account had room or every start failed
  paused        delegate-cron is paused (nothing new starts)
  elastic-off   the elastic filler stopped itself
  elastic-failing  the elastic filler's last FAIL_STREAK or more runs in a row were failed, no-result, stuck or lost
                (status --json `elastic.bad`: its runs have no task entry, so this is the only sign), or `pick` or the
                start failed that many times in a row (`elastic.fails`: a signed-out or broken delegate); not while the
                filler is off, paused or not in the catalog (`elastic_enabled` false)

An untrusted catalog needs the owner's touch and is added to `todo-here` at once. An agent can repair the others that stop runs
(stopped, stale-clock, unavailable), so those are added only after OWNER_AFTER_HOURS of watched time: by then no agent works
here. Each is removed when it clears; an add or a removal that fails is tried again on the next run. Every finding appearing or clearing is
one line in the alerts log. The summary goes to stdout. Exit 0 when nothing is wrong, 1 when something is, 2 on bad usage, 3
when the watcher itself broke (a traceback on stderr; the systemd unit counts only 0 and 1 as success).

Python 3.9 standard library only. For the tests: DCW_CRON (the delegate-cron command), DCW_TODO (the todo-here command),
DCW_STATE (the state folder), DCW_NOW (a fixed epoch time).
"""
import argparse
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback

STALE_MINUTES = 10
STARVED_HOURS = 24
OWNER_AFTER_HOURS = 6  # what an agent can repair becomes the owner's after this much watched time
GAP_SECONDS = 25 * 60  # looks further apart than this (a sleeping machine, a stopped timer) add nothing to a wait
FAIL_STREAK = 3
CALL_TIMEOUT = 60
MAX_TASKS = 60
MAX_STATUS_BYTES = 2000000
MAX_STATE_BYTES = 1000000
MAX_TODO_CALLS = 12
CLOSE_LOCK_WAIT = 250  # seconds --close-todos waits for a run already going (60 status, TODO_BUDGET and one more call)
RUN_LOCK_WAIT = 5
TODO_BUDGET = 150  # seconds for all todo-here calls of one run: the unit's TimeoutStartSec must stay above this plus CALL_TIMEOUT
GIVE_UP = 5
BAD_OUTCOMES = ('failed', 'no-result', 'stuck', 'lost', 'expired', 'fetch-failed')
TASK_KINDS = ('stopped', 'failed', 'failing', 'starved')
CONFIRM_KINDS = ('stale-clock', 'unavailable')  # shown only when seen on two runs in a row
ID_RE = re.compile(r'\A[a-z0-9-]{1,40}\Z')
FINDING_RE = re.compile(r'\A(?:untrusted|unavailable|stale-clock|paused|elastic-off|elastic-failing|(?:stopped|failed|failing|starved):[a-z0-9-]{1,40})\Z')
LOG_LIMIT = 200000

# The owner step delegate-cron-sign of scripts/owner-actions.yml, runnable from any folder, so owner-todo shows the two as one. It shows
# what is signed and waits for a yes. Never `delegate-cron sign --bump` here: that signs whatever the installed catalog now holds, unseen.
SIGN_COMMAND = 'cd ~/laptop-setup && make fleet-sign'

# When an agent has not repaired a finding in OWNER_AFTER_HOURS, what the owner can do is get the agents going again
AGENTS_COMMAND = 'agent-swarm status; logins'

# finding kind -> what the owner has to do at the machine; for any other kind a log line is enough
OWNER_NEEDS = {
    'untrusted': ('YubiKey touch', 'Sign the delegate-cron catalog again',
                  SIGN_COMMAND,
                  'scheduled runs are off until the catalog is signed and trusted'),
    'stopped': ('in person', 'Get an agent going here: none has repaired a stopped delegate-cron task', AGENTS_COMMAND,
                'a stopped task is never retried; an agent finds the cause and, where the catalog is at fault, stages the fix and '
                'then lists the signing. Signing it unchanged does not help'),
    'stale-clock': ('in person', 'Get an agent going here: none has repaired the delegate-cron timer', AGENTS_COMMAND,
                    'no tick ran, so no scheduled run starts; an agent repairs the timer with no touch and no password'),
    'unavailable': ('in person', 'Get an agent going here: none has repaired delegate-cron, which does not answer', AGENTS_COMMAND,
                    'its status fails, so nobody can see any scheduled run and none may be starting; an agent repairs it with no '
                    'touch and no password'),
}


def owner_step(kind, text):
    """(needs, what, command, why) for a finding of an owner kind, or None when no todo is wanted. A catalog that was never
    installed (the catalog file's own missing-file error) is None: the first signing is the owner-todo step
    `delegate-cron-sign`, so a second todo would only repeat it."""
    if kind == 'untrusted' and 'trusted: catalog.yml: No such file' in text:
        return None
    return OWNER_NEEDS[kind]


def now():
    fixed = os.environ.get('DCW_NOW')
    return int(fixed) if fixed else int(time.time())


def state_dir():
    return os.environ.get('DCW_STATE') or os.path.join(os.path.expanduser('~'), '.local', 'state', 'delegate-cron-watch')


def clean(text, limit=120):
    """One printable line: a value from the status object is data, never layout."""
    text = ''.join(ch if ch.isprintable() else ' ' for ch in str(text)[:limit * 4])
    return ' '.join(text.split())[:limit]


def num(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float: not a time
        return False


def no_constant(name):
    raise ValueError('not JSON: ' + name)  # NaN, Infinity


def read_status():
    cmd = os.environ.get('DCW_CRON') or os.path.join(os.path.expanduser('~'), '.local', 'bin', 'delegate-cron')
    try:
        done = subprocess.run([cmd, 'status', '--json'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=CALL_TIMEOUT, stdin=subprocess.DEVNULL, check=False)
    except FileNotFoundError:
        return None, 'delegate-cron is not installed at %s' % clean(cmd)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, 'delegate-cron status did not finish (%s)' % clean(type(exc).__name__)
    if done.returncode != 0:
        return None, 'delegate-cron status exited %d' % done.returncode
    if len(done.stdout) > MAX_STATUS_BYTES:
        return None, 'delegate-cron status printed more than %d bytes' % MAX_STATUS_BYTES
    try:
        data = json.loads(done.stdout.decode('utf-8', 'replace'), parse_constant=no_constant)
    except (ValueError, RecursionError):
        return None, 'delegate-cron status printed no JSON'
    if not isinstance(data, dict) or not isinstance(data.get('tasks'), dict):
        return None, 'delegate-cron status printed an unexpected shape'
    return data, None


def find_problems(data, why, before, tracked):
    """(findings, waits): findings is {finding id: text}; waits maps each waiting task to {'awake': seconds, 'seen': epoch}."""
    found, still = {}, {}
    if data is None:  # no reading: what was found before and the waiting times carry over untouched
        found.update(before)
        found['unavailable'] = why
        return found, tracked
    now_ts = now()
    if data.get('trust') != 'ok':
        found['untrusted'] = 'catalog is not trusted: %s' % clean(data.get('trust'))
        if not data['tasks']:  # an untrusted catalog lists no tasks: that is not "every task is fine"
            for finding, text in before.items():
                if finding.split(':')[0] in TASK_KINDS:
                    found[finding] = text
            still = dict(tracked)
    last_tick = data.get('last_tick')
    if not num(last_tick):
        found['stale-clock'] = 'no tick has ever run'
    elif now_ts - last_tick > STALE_MINUTES * 60:
        found['stale-clock'] = 'the last tick was %d min ago' % ((now_ts - last_tick) // 60)
    elif last_tick - now_ts > 120:
        found['stale-clock'] = 'the last tick is %d min in the future' % ((last_tick - now_ts) // 60)
    if data.get('paused'):
        found['paused'] = 'delegate-cron is paused%s' % (' (elastic too)' if data.get('paused_elastic') else '')
    elastic = data.get('elastic')
    if isinstance(elastic, dict) and elastic.get('off'):
        found['elastic-off'] = 'the elastic filler turned itself off'
    bad = elastic.get('bad') if isinstance(elastic, dict) else None
    # a filler that is off, paused or no longer in the catalog starts nothing, so its old streak would never clear
    resting = data.get('elastic_enabled') is False or data.get('paused') or data.get('paused_elastic') or 'elastic-off' in found
    if isinstance(bad, int) and not isinstance(bad, bool) and bad >= FAIL_STREAK and not resting:
        found['elastic-failing'] = 'the last %d elastic runs in a row failed or brought no result' % bad
    # `pick` or `delegate run` failing before any run exists (a signed-out or broken delegate): no run outcome shows it
    fails = elastic.get('fails') if isinstance(elastic, dict) else None
    if isinstance(fails, int) and not isinstance(fails, bool) and fails >= FAIL_STREAK and not resting \
            and 'elastic-failing' not in found:
        found['elastic-failing'] = 'the elastic filler failed to ask or start %d times in a row' % fails
    valid = sorted((str(k), v) for k, v in data['tasks'].items() if ID_RE.match(str(k)) and isinstance(v, dict))
    for task_id, view in valid[:MAX_TASKS]:
        if view.get('stopped'):
            found['stopped:' + task_id] = 'task %s is stopped: %s' % (task_id, clean(view['stopped']))
        last = view.get('last') if isinstance(view.get('last'), dict) else {}
        outcome = last.get('outcome')
        if outcome in BAD_OUTCOMES:
            found['failed:' + task_id] = 'task %s last outcome %s' % (task_id, outcome)
        fails = view.get('fails')
        if isinstance(fails, int) and not isinstance(fails, bool) and fails >= FAIL_STREAK:
            found['failing:' + task_id] = 'task %s failed to start %d times in a row' % (task_id, fails)
        if view.get('pending') or view.get('queued'):
            # The status field `pending_since` moves forward each time a newer fire replaces the pending one, so the watcher
            # keeps its own clock: the time it looked at this task waiting, with a fresh tick and no long gap before the look.
            prev = tracked.get(task_id)
            awake = prev['awake'] if prev else 0
            # `last_started_at` (the scheduler's own record of the latest start, when its status has one) survives the harvest that
            # replaces last=started with the run's result; without it, a `started` outcome seen at a look is the only sign.
            if num(view.get('last_started_at')):
                started = view['last_started_at']
            else:
                started = last.get('at') if last.get('outcome') == 'started' and num(last.get('at')) else None
            if prev and started is not None and prev.get('at') != started:
                awake = 0  # a fetched queue that keeps starting items is making progress, not starving
            elif prev and 0 < now_ts - prev['seen'] <= GAP_SECONDS and 'stale-clock' not in found:
                awake += now_ts - prev['seen']
            still[task_id] = {'awake': awake, 'seen': now_ts}
            if started is not None or (prev and 'at' in prev):
                still[task_id]['at'] = started if started is not None else prev['at']
            if awake >= STARVED_HOURS * 3600 and 'stale-clock' not in found:  # no ticks explains the wait itself
                found['starved:' + task_id] = 'task %s has been due for %d h of watched time and has not started' % (
                    task_id, awake // 3600)
    return found, still


def confirm(found, before, suspects):
    """Hold back a finding that needs two looks until the second one."""
    suspects = dict(suspects)
    for kind in CONFIRM_KINDS:
        if kind in found and kind not in before:
            suspects[kind] = suspects.get(kind, 0) + 1
            if suspects[kind] < 2:
                del found[kind]
                if kind == 'stale-clock':  # its look held back the starved check: what was said before stays said
                    for finding, text in before.items():
                        if finding.startswith('starved:'):
                            found.setdefault(finding, text)
                continue
        suspects.pop(kind, None)
    return found, suspects


def stand(found, before, data):
    """{finding: {'awake': seconds, 'seen': epoch}}: how long each finding has stood, in watched time as for a waiting task."""
    now_ts, stood = now(), {}
    for finding in found:
        prev = before.get(finding)
        gap = now_ts - prev['seen'] if prev else 0
        stood[finding] = {'awake': (prev['awake'] if prev else 0) + (gap if 0 < gap <= GAP_SECONDS else 0), 'seen': now_ts}
    tasks = data['tasks'] if data else {}
    for finding, prev in before.items():  # a run in progress is no repair: its failure keeps the time it has stood
        view = tasks.get(finding[len('failed:'):]) if finding.startswith('failed:') and finding not in found else None
        last = view.get('last') if isinstance(view, dict) else None
        if isinstance(last, dict) and last.get('outcome') == 'started':
            stood[finding] = {'awake': prev['awake'], 'seen': now_ts}
    return stood


def owner_due(finding, stood):
    """Has an agent had its time to repair this finding? Only an untrusted catalog is the owner's at once."""
    return finding == 'untrusted' or stood.get(finding, {}).get('awake', 0) >= OWNER_AFTER_HOURS * 3600


def regular_fd(path, flags):
    fd = os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('%s is not a regular file' % path)
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_state(folder, strict=False):
    try:
        fd = regular_fd(os.path.join(folder, 'state.json'), os.O_RDONLY)
        with os.fdopen(fd, 'rb') as handle:
            body = handle.read(MAX_STATE_BYTES + 1)
        if len(body) > MAX_STATE_BYTES:
            raise ValueError('oversized state')
        raw = json.loads(body.decode('utf-8'), parse_constant=no_constant)
        if not isinstance(raw, dict):
            raise ValueError('expected a mapping')
        return raw
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        if strict:
            raise RuntimeError('cannot recover reminders from state.json') from exc
        return {}


def load_stood(folder):
    """What `stand` recorded, or None when the state file is from a watcher that did not record it."""
    raw = read_state(folder).get('stood')
    if not isinstance(raw, dict):
        return None
    return {k: {'awake': max(0, int(v['awake'])), 'seen': int(v['seen'])} for k, v in raw.items()
            if FINDING_RE.match(k) and isinstance(v, dict) and num(v.get('awake')) and num(v.get('seen'))}


def load_state(folder, strict=False):
    raw = read_state(folder, strict)

    def section(name):
        return raw.get(name) if isinstance(raw.get(name), dict) else {}

    findings = {k: clean(v) for k, v in section('findings').items() if isinstance(k, str) and FINDING_RE.match(k)
                and isinstance(v, str)}
    tracked = {}
    for k, v in section('pending').items():
        if isinstance(k, str) and ID_RE.match(k) and isinstance(v, dict) and num(v.get('awake')) and num(v.get('seen')):
            tracked[k] = {'awake': max(0, int(v['awake'])), 'seen': int(v['seen'])}
            if num(v.get('at')):
                tracked[k]['at'] = v['at']
    if 'todos' in raw:
        todos = {k: int(v) for k, v in section('todos').items() if isinstance(k, str) and FINDING_RE.match(k)
                 and type(v) is int and v >= -1}
        if strict and todos != raw['todos']:
            raise RuntimeError('invalid todos in state.json')
    else:  # an older state file: every owner finding on record but `unavailable` (never a todo then) had its todo added
        if strict and raw and findings != raw.get('findings'):
            raise RuntimeError('invalid legacy findings in state.json')
        todos = {k: 0 for k in findings if k.split(':')[0] in OWNER_NEEDS and k != 'unavailable'}
    suspects = {k: int(v) for k, v in section('suspects').items() if k in CONFIRM_KINDS and num(v) and v >= 0}
    return findings, tracked, todos, suspects


def save_state(folder, findings, tracked, todos, suspects, stood):
    atomic_write(folder, 'state.json', json.dumps({'findings': findings, 'pending': tracked, 'todos': todos,
                                                   'suspects': suspects, 'stood': stood}, sort_keys=True))


def atomic_write(folder, name, text):
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.state.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
        os.replace(tmp, os.path.join(folder, name))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def trim_in_place(path):
    """Cut a file to its newest half keeping the same file: a process that already holds it open (launchd's stderr, opened
    before this run) goes on writing to the file at the path, not to an unlinked one. That writer must append (launchd opens
    StandardErrorPath with O_APPEND); one with its own offset would leave a hole."""
    fd = regular_fd(path, os.O_RDWR)
    with os.fdopen(fd, 'r+b') as handle:
        handle.seek(-(LOG_LIMIT // 2), os.SEEK_END)
        tail = handle.read()
        tail = tail[tail.find(b'\n') + 1:]
        handle.truncate(0)
        handle.seek(0)
        handle.write(tail)


def trim_log(path):
    fd = regular_fd(path, os.O_RDONLY)
    with os.fdopen(fd, 'rb') as handle:
        handle.seek(-(LOG_LIMIT // 2), os.SEEK_END)
        tail = handle.read()
    tail = tail[tail.find(b'\n') + 1:]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.log.')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(tail)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def log_line(folder, text):
    """Append one line; the log is a courtesy, so a failure here is a note on stderr and never ends the run."""
    path = os.path.join(folder, 'alerts.log')
    line = '%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now())), text)
    try:
        if os.lstat(path).st_size > LOG_LIMIT:
            trim_log(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        print('delegate-cron-watch: cannot trim %s: %s' % (path, exc), file=sys.stderr)
    try:
        fd = regular_fd(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        with os.fdopen(fd, 'ab') as handle:
            handle.write(line.encode('utf-8'))
    except OSError as exc:
        print('delegate-cron-watch: cannot write %s: %s' % (path, exc), file=sys.stderr)


TODO_ID_MAX = 48  # todo-here's slug: [a-z0-9][a-z0-9-]{0,47}


def todo_id(finding):
    """A todo-here id for a finding: 'delegate-cron-' + finding when that is at most 47 characters; otherwise exactly 48, the
    first 37 characters, '-' and 10 hex digits of the finding's hash (a 40-character task id gives 62 characters unshortened).
    The two forms differ in length, so a shortened id can never equal an unshortened one."""
    full = 'delegate-cron-' + finding.replace(':', '-')
    if len(full) < TODO_ID_MAX:
        return full
    digest = hashlib.sha256(finding.encode('utf-8')).hexdigest()[:10]
    return full[:TODO_ID_MAX - 11] + '-' + digest


def todo(*args):
    cmd = os.environ.get('DCW_TODO') or os.path.join(os.path.expanduser('~'), '.local', 'bin', 'todo-here')
    try:
        return subprocess.run([cmd] + list(args), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, timeout=30, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 2  # no todo-here here: the alerts log still has it, and the next run tries again


STOPPING = []  # filled by a SIGTERM, SIGINT or SIGHUP: the run finishes the todo call it is in, records it and stops


def note_stop(signum, frame):
    STOPPING.append(signum)


def hold_signals():
    """Signals end a run only between two todo-here calls: killed after `todo-here add` succeeded and before the id was
    written down, the todo would stay open with nobody knowing. (The unit's KillMode=mixed signals only the watcher, not the call.)"""
    for name in ('SIGTERM', 'SIGINT', 'SIGHUP'):
        signal.signal(getattr(signal, name), note_stop)


def take_lock(folder, seconds):
    """One run of the watcher, or --close-todos, at a time (it is a file lock: gone with the process). None if it stayed taken."""
    fd = os.open(os.path.join(folder, 'lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                raise  # a lock that cannot work is a crash (exit 3), not "somebody else is running"
            if STOPPING or time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.2)


CLOSED_FRESH = 120  # seconds a run keeps out of the way after --close-todos


def closed_lately(folder):
    try:
        return -5 <= time.time() - os.lstat(os.path.join(folder, 'closed')).st_mtime < CLOSED_FRESH  # a stamp far in the future is stale; a few seconds of skew (a network home) is not
    except OSError:
        return False


def sync_todos(found, todos, stood, persist=None):
    """The ids whose todo is open after this run: a call that fails leaves the id as it was, to be tried on the next run.
    `persist(todos)` writes the record down after each call that changed it."""
    todos = dict(todos)
    calls = 0
    deadline = time.monotonic() + TODO_BUDGET
    # Removals first: an account full of old todos refuses every add, so the adds of a run must never use up the calls that
    # would free room.
    for finding in sorted(todos):
        if finding in found:
            continue
        if calls >= MAX_TODO_CALLS or time.monotonic() > deadline or STOPPING:
            break
        calls += 1
        failures = todos[finding] + 1
        if todo('done', todo_id(finding)) == 0 or failures >= GIVE_UP:  # a todo that cannot be closed is let go after 5 failed tries
            del todos[finding]
        else:
            todos[finding] = failures
        if persist:
            persist(todos)
    for finding, text in sorted(found.items()):
        kind = finding.split(':')[0]
        if kind not in OWNER_NEEDS:
            continue
        if finding in todos and (todos[finding] != -1 or not owner_due(finding, stood)):
            todos[finding] = 0  # open again after a failed removal
            if not owner_due(finding, stood) and calls < MAX_TODO_CALLS and time.monotonic() < deadline and not STOPPING:
                calls += 1  # written by an older watcher, whose text asks for what an agent does; it comes back if none has
                if todo('done', todo_id(finding)) == 0:
                    del todos[finding]
                    if persist:
                        persist(todos)
            continue
        step = owner_step(kind, text)
        if step is None or not owner_due(finding, stood):
            continue
        if calls >= MAX_TODO_CALLS or time.monotonic() > deadline or STOPPING:
            break
        calls += 1
        needs, what, command, why = step
        todos[finding] = -1  # pending: a kill during add leaves a stable ID to retry or close
        if persist:
            persist(todos)
        if todo('add', todo_id(finding), '--needs', needs, '--what', what + ' (' + text + ')', '--command', command,
                '--why', why, '--by', 'delegate-cron-watch') == 0:
            todos[finding] = 0
            if persist:
                persist(todos)
    return todos


def close_todos(folder):
    """--close-todos: close every todo this watcher has open (what the role runs before it removes the watcher), and forget
    them. A todo that todo-here refuses to close stays recorded and the exit status is 1."""
    # No folder yet still takes the lock and leaves the marker: a first run in flight must not add a todo while the watcher goes
    private_folder(folder)  # the same checks as a run: never follow a symlink to somebody else's folder
    hold_signals()
    lock = take_lock(folder, CLOSE_LOCK_WAIT)  # a run going now (its timer is stopped, it may not have ended) finishes first
    if lock is None:
        print('delegate-cron-watch: no lock (another run holds it, or a stop was asked for); try again', file=sys.stderr)
        return 1
    before, tracked, todos, suspects = load_state(folder, strict=True)
    left = {}
    closed = []
    for finding, failures in sorted(todos.items()):
        if STOPPING:
            left[finding] = failures  # told to stop: the rest stays recorded for the next apply
            continue
        # as in a run, a todo that cannot be closed (todo-here gone, its spool unusable) is let go after 5 tries, so a
        # watcher that has nothing it can close is not kept for ever
        if todo('done', todo_id(finding)) == 0:
            closed.append(finding)
        elif failures + 1 < GIVE_UP:
            left[finding] = failures + 1
        else:
            log_line(folder, 'GIVE-UP %s (todo-here would not close it; the watcher is being removed)' % finding)
    if todos:
        save_state(folder, before, tracked, left, suspects, load_stood(folder) or {})
    for finding in closed:
        log_line(folder, 'CLOSE %s (the watcher is being removed)' % finding)
    if not left and not STOPPING:
        try:  # the lock is still ours
            atomic_write(folder, 'closed', 'closed\n')
        except OSError as exc:
            print('delegate-cron-watch: cannot write the closed marker: %s' % exc, file=sys.stderr)
            return 1  # without it a run still waiting for the lock could add a todo: keep the watcher for the next apply
    return 1 if left or STOPPING else 0  # told to stop in the middle: not finished, so the watcher stays for the next apply


def private_folder(folder, create=True):
    if create:
        os.makedirs(folder, mode=0o700, exist_ok=True)
    info = os.lstat(folder)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise RuntimeError('%s is not a folder of this user (a symlink, a file or another owner)' % folder)
    if info.st_mode & 0o077:
        os.chmod(folder, 0o700)


def run(argv):
    parser = argparse.ArgumentParser(prog='delegate-cron-watch', description=__doc__.split('\n')[0])
    parser.add_argument('--quiet', action='store_true', help='print nothing when all is well')
    parser.add_argument('--close-todos', action='store_true',
                        help='close the todo-here steps this watcher has open and exit (run before the watcher is removed)')
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print('delegate-cron-watch: run it as the user whose delegate-cron it watches, not as root', file=sys.stderr)
        return 2
    os.umask(0o077)
    trim_stderr_log()
    folder = state_dir()
    if args.close_todos:
        return close_todos(folder)
    private_folder(folder)
    hold_signals()
    lock = take_lock(folder, RUN_LOCK_WAIT)
    if lock is None:  # a run by hand while the timer's is going, or --close-todos: the one going is the look
        if not args.quiet:
            print('delegate-cron-watch: another run is in progress; nothing done', file=sys.stderr)
        return 0
    if STOPPING or closed_lately(folder):
        return 0  # told to stop, or --close-todos has just finished: a run that waited behind it must not add what it closed
    before, tracked, todos, suspects = load_state(folder)
    data, why = read_status()
    found, waits = find_problems(data, why, before, tracked)
    found, suspects = confirm(found, before, suspects)
    stood = stand(found, load_stood(folder) or {}, data)
    for finding in sorted(set(found) - set(before)):
        log_line(folder, 'NEW   %s: %s' % (finding, found[finding]))
    for finding in sorted(set(before) - set(found)):
        log_line(folder, 'CLEAR %s' % finding)
    save_state(folder, found, waits, todos, suspects, stood)  # before the todo calls: a kill in the middle repeats no log line
    todos = sync_todos(found, todos, stood, lambda current: save_state(folder, found, waits, current, suspects, stood))
    save_state(folder, found, waits, todos, suspects, stood)
    if not found:
        if not args.quiet:
            print('delegate-cron: all well')
        return 0
    for finding, text in sorted(found.items()):
        print('%s: %s' % (finding, text))
    return 1


def trim_stderr_log():
    """The macOS LaunchAgent writes the watcher's stderr to one file; a crash every ten minutes would grow it for ever, so each
    start cuts it to its newest half once it passes the limit. DCW_STDERR_LOG names the file (tests; it is the LaunchAgent's
    StandardErrorPath on macOS, and nothing elsewhere: systemd's journal is bounded by itself)."""
    path = os.environ.get('DCW_STDERR_LOG')
    if not path and sys.platform == 'darwin':
        path = os.path.join(os.path.expanduser('~'), 'Library', 'Logs', 'delegate-cron-watch.log')
    if not path:
        return
    try:
        if os.lstat(path).st_size > LOG_LIMIT:
            trim_in_place(path)
    except OSError:
        pass  # no file yet, or one that cannot be cut: the run itself goes on


def main(argv):
    try:
        return run(argv)
    except Exception:  # a crash must not look like "found something" (exit 1)
        traceback.print_exc()
        return 3


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
