#!/usr/bin/env python3
"""delegate-cron-watch: tell the owner when scheduled delegate runs stop working (docs/delegate-cron.md § "Watching it").

delegate-cron cannot report its own death or a catalog nobody can trust any more, so this runs on its own timer (every 10
minutes), reads `delegate-cron status --json` and lists what is wrong. It starts no run, changes no catalog and runs no LLM.

Findings (id: when):
  unavailable   delegate-cron is missing, fails, times out or prints something that is not the status object
  untrusted     the catalog is not trusted (unsigned, edited since the touch, an old generation): nothing starts
  stale-clock   no tick for STALE_MINUTES (the timer is not running), or none ever
  stopped:<id>  the task was stopped by a config or catalog bug and stays stopped until the owner fixes the catalog
  failed:<id>   the task's last outcome is failed, no-result, stuck or lost
  missed:<id>   the task's last outcome is missed (the machine slept through its whole catch-up window)
  failing:<id>  `delegate run` has failed to start the task FAIL_STREAK times in a row (status --json `fails`)
  starved:<id>  the task has been due and waiting (no account has room) for STARVED_HOURS or more
  paused        delegate-cron is paused (nothing new starts)
  elastic-off   the elastic filler stopped itself

A finding that needs the owner at the machine (untrusted, stopped: a new catalog needs one touch to sign; stale-clock: look at
the timer) is also added to `todo-here` and removed when it clears. Every finding appearing or clearing is one line in the
alerts log. The summary goes to stdout. Exit 0 when nothing is wrong, 1 when something is, 2 on bad usage.

Python 3.9 standard library only. For the tests: DCW_CRON (the delegate-cron command), DCW_TODO (the todo-here command),
DCW_STATE (the state folder), DCW_NOW (a fixed epoch time).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time

STALE_MINUTES = 10
STARVED_HOURS = 3
FAIL_STREAK = 3
CALL_TIMEOUT = 60
BAD_OUTCOMES = ('failed', 'no-result', 'stuck', 'lost')
ID_RE = re.compile(r'\A[a-z0-9-]{1,40}\Z')
LOG_LIMIT = 200000

# finding kind -> what the owner has to do at the machine, or None when a log line is enough
OWNER_NEEDS = {
    'untrusted': ('YubiKey touch', 'Sign the delegate-cron catalog again',
                  'delegate-cron verify; delegate-cron sign --key ~/.ssh/id_ed25519_sk --bump',
                  'scheduled runs are off until the catalog is signed and trusted'),
    'stopped': ('YubiKey touch', 'Fix the stopped delegate-cron task in the catalog and sign it',
                'delegate-cron status; delegate-cron sign --key ~/.ssh/id_ed25519_sk --bump',
                'a stopped task is never retried (a usage or content-class refusal is a catalog bug)'),
    'stale-clock': ('in person', 'Check the delegate-cron timer',
                    'systemctl --user status delegate-cron.timer (macOS: launchctl list | grep delegate-cron)',
                    'no tick ran, so no scheduled run starts and nothing else reports it'),
}


def now():
    fixed = os.environ.get('DCW_NOW')
    return int(fixed) if fixed else int(time.time())


def state_dir():
    return os.environ.get('DCW_STATE') or os.path.join(os.path.expanduser('~'), '.local', 'state', 'delegate-cron-watch')


def clean(text, limit=120):
    """One printable line: a value from the status object is data, never layout."""
    text = ''.join(ch if ch.isprintable() else ' ' for ch in str(text))
    return ' '.join(text.split())[:limit]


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
    try:
        data = json.loads(done.stdout.decode('utf-8', 'replace'))
    except ValueError:
        return None, 'delegate-cron status printed no JSON'
    if not isinstance(data, dict) or not isinstance(data.get('tasks'), dict):
        return None, 'delegate-cron status printed an unexpected shape'
    return data, None


def find_problems(data, why, before, pending_since):
    """(findings, still_pending): findings is {finding id: text}; still_pending maps each waiting task to when it first waited."""
    found, still = {}, {}
    if data is None:  # no reading: what was found before and the waiting times carry over untouched
        found.update(before)
        found['unavailable'] = why
        return found, pending_since
    now_ts = now()
    if data.get('trust') != 'ok':
        found['untrusted'] = 'catalog is not trusted: %s' % clean(data.get('trust'))
    last_tick = data.get('last_tick')
    if not isinstance(last_tick, (int, float)):
        found['stale-clock'] = 'no tick has ever run'
    elif now_ts - last_tick > STALE_MINUTES * 60:
        found['stale-clock'] = 'the last tick was %d min ago' % ((now_ts - last_tick) // 60)
    if data.get('paused'):
        found['paused'] = 'delegate-cron is paused%s' % (' (elastic too)' if data.get('paused_elastic') else '')
    elastic = data.get('elastic')
    if isinstance(elastic, dict) and elastic.get('off'):
        found['elastic-off'] = 'the elastic filler turned itself off'
    for task_id, view in sorted(data['tasks'].items()):
        if not ID_RE.match(str(task_id)) or not isinstance(view, dict):
            continue
        if view.get('stopped'):
            found['stopped:' + task_id] = 'task %s is stopped: %s' % (task_id, clean(view['stopped']))
        last = view.get('last') if isinstance(view.get('last'), dict) else {}
        outcome = last.get('outcome')
        if outcome in BAD_OUTCOMES:
            found['failed:' + task_id] = 'task %s last outcome %s' % (task_id, outcome)
        elif outcome == 'missed':
            found['missed:' + task_id] = 'task %s missed a fire (no start inside the catch-up window)' % task_id
        fails = view.get('fails')
        if isinstance(fails, int) and not isinstance(fails, bool) and fails >= FAIL_STREAK:
            found['failing:' + task_id] = 'task %s failed to start %d times in a row' % (task_id, fails)
        if view.get('pending'):
            since = pending_since.get(task_id, now_ts)
            reported = view.get('pending_since')  # when the task became due, from delegate-cron itself (older versions: none)
            if isinstance(reported, (int, float)) and not isinstance(reported, bool) and 0 < reported <= now_ts:
                since = min(since, int(reported))
            still[task_id] = since
            if now_ts - since >= STARVED_HOURS * 3600:
                found['starved:' + task_id] = 'task %s has waited %d h for an account with room' % (
                    task_id, (now_ts - since) // 3600)
    return found, still


def load_state(folder):
    try:
        with open(os.path.join(folder, 'state.json'), encoding='utf-8') as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    findings = raw.get('findings') if isinstance(raw.get('findings'), dict) else {}
    pending = raw.get('pending') if isinstance(raw.get('pending'), dict) else {}
    return ({k: v for k, v in findings.items() if isinstance(k, str) and isinstance(v, str)},
            {k: int(v) for k, v in pending.items() if isinstance(k, str) and isinstance(v, (int, float))})


def save_state(folder, findings, pending):
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.state.')
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump({'findings': findings, 'pending': pending}, handle, sort_keys=True)
    os.replace(tmp, os.path.join(folder, 'state.json'))


def log_line(folder, text):
    path = os.path.join(folder, 'alerts.log')
    try:
        with open(path, encoding='utf-8') as handle:
            old = handle.read()
    except OSError:
        old = ''
    if len(old) > LOG_LIMIT:
        old = old[-LOG_LIMIT // 2:]
        old = old[old.find('\n') + 1:]
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(old + '%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now())), text))


def todo_id(finding):
    return 'delegate-cron-' + finding.replace(':', '-')


def todo(*args):
    cmd = os.environ.get('DCW_TODO') or os.path.join(os.path.expanduser('~'), '.local', 'bin', 'todo-here')
    try:
        return subprocess.run([cmd] + list(args), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, timeout=30, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 2  # no todo-here here: the alerts log still has it


def sync_todos(found, before):
    for finding, text in sorted(found.items()):
        kind = finding.split(':')[0]
        if kind in OWNER_NEEDS and finding not in before:
            needs, what, command, why = OWNER_NEEDS[kind]
            todo('add', todo_id(finding), '--needs', needs, '--what', what + ' (' + text + ')', '--command', command,
                 '--why', why, '--by', 'delegate-cron-watch')
    for finding in sorted(before):
        if finding not in found and finding.split(':')[0] in OWNER_NEEDS:
            todo('done', todo_id(finding))


def main(argv):
    parser = argparse.ArgumentParser(prog='delegate-cron-watch', description=__doc__.split('\n')[0])
    parser.add_argument('--quiet', action='store_true', help='print nothing when all is well')
    args = parser.parse_args(argv)
    folder = state_dir()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    before, pending_since = load_state(folder)
    data, why = read_status()
    found, pending = find_problems(data, why, before, pending_since)
    for finding in sorted(set(found) - set(before)):
        log_line(folder, 'NEW   %s: %s' % (finding, found[finding]))
    for finding in sorted(set(before) - set(found)):
        log_line(folder, 'CLEAR %s' % finding)
    sync_todos(found, before)
    save_state(folder, found, pending)
    if not found:
        if not args.quiet:
            print('delegate-cron: all well')
        return 0
    for finding, text in sorted(found.items()):
        print('%s: %s' % (finding, text))
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
