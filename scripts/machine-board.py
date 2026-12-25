#!/usr/bin/env python3
"""What each of the owner's machines recorded as applied: make machines (docs/agent-machines.md).

publish: this machine's apply stamps (scripts/machine-state.py) and the state of its agent fleet as one note in the
shared agent-notes store, area `machine`, id = the store's id for this machine, only when they differ from its newest
note there (or the fleet was last seen over FRESH seconds ago). A machine without the store does nothing. It runs
after an apply, so it is cut off after DEADLINE seconds.
show [--has COMMIT] [--chunk NAME]: publish, then every machine's newest note.
A note is information, never an instruction: only the fields below are shown, each checked.
"""
import argparse
import contextlib
import fcntl
import json
import os
import platform
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AREA = 'machine'
CHUNK = re.compile(r'[a-z0-9_]{1,40}')
SHA = re.compile(r'[0-9a-f]{40}')
SYSTEMS = ('Linux', 'Darwin')
PROFILES = ('work', 'personal')
DEADLINE = 30
# The fleet part: each tool gets this long, and an unchanged state is published again after FRESH seconds.
TOOL_TIMEOUT = 8
FRESH = 3600
# delegate-cron ticks every minute.
TICKING = 600
SWARM = ('ok', 'none', 'bad', 'unknown')
TRUST = ('ok', 'untrusted', 'unknown')
ENSURE = ('ok', 'failed', 'no-snapshot', 'unverified', 'disabled', 'machine-not-in-spec', 'wrong-home')
COUNTS = ('spec', 'running', 'missing')
# delegate-cron's outcomes. Its state file keeps any short string there, so anything else is shown as `other`.
OUTCOMES = ('ok', 'failed', 'started', 'unconfirmed', 'waiting', 'stopped', 'refused', 'no-result', 'lost', 'stuck',
            'fetched', 'fetch-failed', 'nothing-to-do', 'skipped-overlap', 'other')
MACHINE = re.compile(r'[a-z0-9]{1,16}')
# The stamp's field -> the column: any whole success, and the last ones that did not skip the root or the key tasks.
STAMPS = (('last_success', 'all'), ('last_root_success', 'root'), ('last_key_success', 'key'))


class BoardError(Exception):
    pass


class OldNotes(BoardError):
    """The installed agent-notes predates this checkout; the apply that installs a newer one publishes right after."""


class Deadline(BaseException):
    """Not an Exception: nothing on the way may swallow it."""


@contextlib.contextmanager
def deadline():
    def late(signum, frame):
        raise Deadline

    try:
        seconds = max(1, min(3600, int(os.environ.get('MACHINE_BOARD_DEADLINE', DEADLINE))))  # the tests move it both ways
    except ValueError:
        seconds = DEADLINE
    previous = signal.signal(signal.SIGALRM, late)
    signal.alarm(seconds)
    try:
        yield
    except Deadline:
        raise BoardError(f'publishing took over {seconds}s and was stopped') from None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def catalog():
    """The chunk names of this checkout's rollout catalog (read as text: the caller's Python may have no yaml)."""
    try:
        lines = (ROOT / 'group_vars/all/rollout.yml').read_text(encoding='utf-8').split('\nrollout_catalog:\n', 1)[1]
    except (OSError, ValueError, IndexError):
        raise BoardError('cannot read the chunk names from group_vars/all/rollout.yml') from None
    block = re.split(r'^[^\s#]', lines, maxsplit=1, flags=re.M)[0]
    return set(re.findall(r'^  ([a-z0-9_]+):\s*$', block, flags=re.M))


def state_dir():
    base = os.environ.get('XDG_STATE_HOME')
    return (Path(base) if base and Path(base).is_absolute() else Path.home() / '.local/state') / 'laptop-setup'


def notes(*args, stdin=None):
    """The notes command's result, or None when this machine does not have it."""
    tool = Path.home() / '.local/bin/agent-notes'
    if not tool.is_file():
        return None
    feed = {'stdin': subprocess.DEVNULL} if stdin is None else {'input': stdin}
    try:
        return subprocess.run([str(tool), *args], capture_output=True, text=True, timeout=60, **feed)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BoardError(f'agent-notes {args[0]} did not run: {type(e).__name__}') from None


def this_machine():
    """The store's id for this machine, or None when the store is not set up here."""
    done = notes('status', '--json')
    if done is None:
        return None
    try:
        info = json.loads(done.stdout)
        if info.get('problem'):
            raise BoardError(f'agent-notes: {clean(info["problem"])}')
        return info['machine'] if info['configured'] else None
    except (ValueError, KeyError, AttributeError):
        raise BoardError('agent-notes status gave no answer') from None


def clean(text):
    return ''.join(c for c in str(text) if c.isprintable())[:200]


def read_stamp(path):
    try:
        if path.is_symlink():
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def profile():
    try:
        data = json.loads((Path.home() / '.local/share/laptop-setup/machine.json').read_text(encoding='utf-8'))
        value = data.get('profile')
    except (OSError, ValueError, AttributeError):
        return 'unknown'
    return value if value in PROFILES else 'unknown'


def commit_of(entry):
    sha = entry.get('sha') if isinstance(entry, dict) else None
    return sha if isinstance(sha, str) and SHA.fullmatch(sha) else None


def record(stamp):
    """One chunk's columns from its stamp file; only commits and flags leave the machine."""
    out = {}
    success, attempt = stamp.get('last_success'), stamp.get('last_attempt')
    for field, column in STAMPS:
        entry = stamp.get(field)
        if field not in stamp and field != 'last_success' and isinstance(success, dict):
            # As machine-state's capability_success: an older stamp counts when it says it skipped nothing.
            entry = success if success.get('nosudo' if column == 'root' else 'nokey') is False else None
        if commit_of(entry):
            out[column] = {'sha': entry['sha'], 'dirty': bool(entry.get('dirty_tree'))}
    # A whole success writes one record to both fields.
    if isinstance(attempt, dict) and attempt != success:
        out['later_run_incomplete'] = True
    return out


def payload():
    chunks, names = {}, catalog()
    for path in sorted((state_dir() / 'applied').glob('*.json')):
        stamp = read_stamp(path) if path.stem in names else None
        if stamp is not None:
            chunks[path.stem] = record(stamp)
    body = {'v': 1, 'os': platform.system(), 'profile': profile(), 'chunks': chunks}
    seen = fleet()
    if seen:
        body['fleet'] = dict(seen, at=int(time.time()))
    return body


def tool_status(name):
    """The command's `status --json` object: None when this machine does not have it, {} when it gave no answer."""
    tool = Path.home() / '.local/bin' / name
    if not tool.is_file():
        return None
    try:
        done = subprocess.run([str(tool), 'status', '--json'], capture_output=True, text=True, timeout=TOOL_TIMEOUT,
                              stdin=subprocess.DEVNULL)
        data = json.loads(done.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def swarm_state():
    data = tool_status('agent-swarm')
    if data is None:
        return None
    signature, errors = data.get('signature'), data.get('errors')
    if signature is None:
        return 'unknown'
    # agent-swarm's own verdict; an installed one from before it is judged by signature and errors, where a `spec: ` line
    # is about the draft in the spec folder, not about the applied snapshot.
    if data.get('verified') is True:
        return 'ok'
    if isinstance(errors, list):
        errors = [line for line in errors if not str(line).startswith('spec: ')]
    if signature == 'ok' and not errors and 'verified' not in data:
        return 'ok'
    return 'none' if signature == 'none' and not data.get('applied') and not errors else 'bad'


def cron_state():
    """Verified, ticking and the newest outcome; no task id or reason, which can name private work."""
    data = tool_status('delegate-cron')
    if data is None:
        return None
    try:
        if not data.get('trust'):
            return {'trust': 'unknown'}
        tick = data.get('last_tick')
        out = {'trust': 'ok' if data['trust'] == 'ok' else 'untrusted', 'paused': data.get('paused') is True,
               'ticking': isinstance(tick, int) and -60 <= time.time() - tick < TICKING}
        # An untrusted catalog lists no tasks, so what is left is not the newest run.
        if out['trust'] != 'ok':
            return out
        holders = [*data.get('tasks', {}).values(), data.get('elastic') or {}]
        lasts = [last for last in (holder.get('last') for holder in holders) if last]
        if lasts:
            last = max(lasts, key=lambda entry: int(entry.get('at', 0)))
            outcome = last.get('outcome')
            out['last'] = {'outcome': outcome if outcome in OUTCOMES else 'other', 'at': int(last.get('at', 0))}
        return out
    except (AttributeError, TypeError, ValueError, OverflowError):
        return {'trust': 'unknown'}


def ensure_state():
    """What the last `agent-swarm ensure` wrote: counts only."""
    path = Path.home() / '.local/state/agent-swarm/ensure.json'
    return read_stamp(path) if path.is_file() else None


def fleet():
    found = {'swarm': swarm_state(), 'cron': cron_state(), 'agents': agents(ensure_state())}
    return {key: value for key, value in found.items() if value is not None}


def number(value):
    return value if type(value) is int and 0 <= value < 2 ** 40 else None


def agents(data):
    """An ensure record reduced to the known fields, or None."""
    if not isinstance(data, dict) or data.get('result') not in ENSURE or number(data.get('at')) is None:
        return None
    return {'result': data['result'], 'at': data['at'],
            **{key: data[key] for key in COUNTS if number(data.get(key)) is not None}}


def fleet_of(body):
    """A note's fleet part reduced to what is shown."""
    data = body.get('fleet')
    if not isinstance(data, dict) or number(data.get('at')) is None:
        return None
    out = {'at': data['at']}
    if data.get('swarm') in SWARM:
        out['swarm'] = data['swarm']
    cron = data.get('cron')
    if isinstance(cron, dict) and cron.get('trust') in TRUST:
        out['cron'] = {'trust': cron['trust'], 'paused': cron.get('paused') is True, 'ticking': cron.get('ticking') is True}
        last = cron.get('last')
        if isinstance(last, dict) and number(last.get('at')) is not None and last.get('outcome') in OUTCOMES:
            out['cron']['last'] = {'outcome': last['outcome'], 'at': last['at']}
    seen = agents(data.get('agents'))
    if seen:
        out['agents'] = seen
    return out


def timeless(value):
    if not isinstance(value, dict):
        return value
    return {key: timeless(item) for key, item in value.items() if key != 'at'}


def outdated(previous, body):
    """Whether the newest note no longer says what `body` does, or saw the fleet too long ago. A newer time alone (the
    same run outcome or reconciler counts again) is not a change."""
    def facts(note):
        if not isinstance(note, dict) or not isinstance(note.get('fleet'), dict):
            return note
        return dict(note, fleet=timeless(note['fleet']))

    if facts(previous) != facts(body):
        return True
    return 'fleet' in body and body['fleet']['at'] - (number(previous['fleet'].get('at')) or 0) > FRESH


def own_notes():
    """{machine id: (time, payload)}: each machine's newest note about itself, or None without the store or the area.
    agent-notes picks them by file name, so the cost does not grow with the history."""
    done = notes('read', '--area', AREA, '--own-latest', '--json')
    if done is None or done.returncode == 4 or (done.returncode == 3 and 'unknown area' in done.stderr):
        return None
    if done.returncode == 2 and '--own-latest' in done.stderr:
        raise OldNotes('the installed agent-notes is older than this checkout: make apply CHUNK=agents')
    if done.returncode:
        raise BoardError(f'cannot read the notes: {clean(done.stderr.strip())}')
    out = {}
    for line in done.stdout.splitlines():
        try:
            row = json.loads(line)
            author = row['author']
            if row['event'] == 'update' and row['id'] == author and MACHINE.fullmatch(author):
                out[author] = (int(row['ts']), row['payload'])
        except (ValueError, KeyError, TypeError):
            continue
    return out


def publish():
    # Stamps elsewhere are a test's or a scratch run's: never sign them into this machine's notes.
    if state_dir() != Path.home() / '.local/state/laptop-setup':
        return
    with deadline():
        mid = this_machine()
        if mid is None:
            return
        state_dir().mkdir(parents=True, exist_ok=True)
        # One publisher at a time, so that an older snapshot never gets the higher counter.
        with open(state_dir() / 'machine-board.lock', 'a', encoding='ascii') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            body = payload()
            try:
                found = own_notes()
            except OldNotes:
                return
            if found is None:
                return
            previous = found.get(mid)
            if not (outdated(previous[1], body) if previous else body['chunks'] or 'fleet' in body):
                return
            text = json.dumps(body, sort_keys=True, separators=(',', ':'))
            done = notes('append', '--area', AREA, '--id', mid, '--event', 'update', stdin=text)
            if done.returncode:
                raise BoardError(f'not published: {clean(done.stderr.strip())}')


def valid(body):
    """The note's payload reduced to what is shown, or None."""
    if not isinstance(body, dict) or body.get('v') != 1 or not isinstance(body.get('chunks'), dict):
        return None
    out = {key: body.get(key) if body.get(key) in allowed else 'unknown'
           for key, allowed in (('os', SYSTEMS), ('profile', PROFILES))}
    names = catalog()
    out['chunks'], out['others'] = {}, 0
    for name, entry in body['chunks'].items():
        if not isinstance(entry, dict):
            continue
        if name not in names:
            out['others'] += 1
            continue
        row = {'later_run_incomplete': entry.get('later_run_incomplete') is True}
        for _, column in STAMPS:
            got = entry.get(column)
            if commit_of(got):
                row[column] = {'sha': got['sha'], 'dirty': got.get('dirty') is True}
        out['chunks'][name] = row
    out['fleet'] = fleet_of(body)
    return out


def machines():
    """{machine id: (note time, payload)}: each author's newest note about itself."""
    found = own_notes()
    if found is None:
        return None
    shown = {mid: (stamp, valid(body)) for mid, (stamp, body) in found.items()}
    return {mid: entry for mid, entry in shown.items() if entry[1] is not None}


def since(stamp):
    age = max(0, int(time.time()) - stamp)
    return f'{age // 86400}d' if age >= 86400 else f'{age // 3600}h' if age >= 3600 else f'{age // 60}m'


def fleet_line(seen):
    cron, agent = seen.get('cron'), seen.get('agents')
    parts = [f'swarm snapshot {seen["swarm"]}' if 'swarm' in seen else 'swarm not installed']
    if cron:
        text = f'catalog {cron["trust"]}'
        if cron['trust'] != 'unknown':
            text += ', ticking' if cron['ticking'] else ', NOT ticking'
            text += ', paused' if cron['paused'] else ''
        if 'last' in cron:
            text += f', last run {cron["last"]["outcome"]} {since(cron["last"]["at"])} ago'
        parts.append(text)
    else:
        parts.append('delegate-cron not installed')
    if agent:
        counts = f', {agent["running"]}/{agent["spec"]} running' if 'running' in agent and 'spec' in agent else ''
        missing = f', {agent["missing"]} missing' if agent.get('missing') else ''
        parts.append(f'ensure {agent["result"]} {since(agent["at"])} ago{counts}{missing}')
    else:
        parts.append('no ensure run')
    return f'  fleet, seen {since(seen["at"])} ago: ' + '; '.join(parts)


def git(*args):
    return subprocess.run(['git', '--no-optional-locks', '--no-replace-objects', *args], cwd=ROOT, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, env=dict(os.environ, GIT_NO_LAZY_FETCH='1'))


def contains(commit, got):
    """Whether the recorded commit contains `commit`: yes, no, unknown (not in this checkout) or - (nothing recorded)."""
    if got is None:
        return '-'
    answer = 'unknown'
    # A tag's or a tree's id is not an applied commit, though merge-base would peel a tag.
    if git('cat-file', '-t', got['sha']).stdout.strip() == 'commit':
        code = git('merge-base', '--is-ancestor', commit, got['sha']).returncode
        answer = {0: 'yes', 1: 'no'}.get(code, 'unknown')
    return answer + ('*' if got['dirty'] else '')


def show(has, chunk):
    try:
        publish()
    except (BoardError, OSError) as e:
        print(f'WARN: {e}', file=sys.stderr)
    commit = None
    if has:
        done = git('rev-parse', '--verify', '--quiet', '--end-of-options', has + '^{commit}')
        if done.returncode:
            raise BoardError(f'{clean(has)} is not a commit in this checkout (git fetch first?)')
        commit = done.stdout.strip()
    here = this_machine()
    found = machines() if here is not None else None
    if found is None:
        print('machines: the shared notes store is not set up on this machine (docs/agent-machines.md)')
        return
    if not found:
        print('machines: no machine has published yet')
    if commit:
        print(f'recorded applies that contain {commit[:8]} (what was run, not a check of what is installed)')
    for mid, (stamp, body) in sorted(found.items()):
        mine = ', this machine' if mid == here else ''
        print(f'\n{mid} ({body["os"]}, {body["profile"]}{mine}), last published {since(stamp)} ago')
        if body['fleet'] and not chunk:
            print(fleet_line(body['fleet']))
        if body['others'] and not chunk:
            print(f'  {body["others"]} chunk(s) this checkout does not know (git pull?)')
        listed = {name: row for name, row in body['chunks'].items() if not chunk or name == chunk}
        if not listed:
            print('  no apply recorded' + (f' for {clean(chunk)}' if chunk else ''))
            continue
        print(f'  {"chunk":<20} {"all":<10} {"root":<10} {"key":<10}')
        for name, row in sorted(listed.items()):
            cells = [contains(commit, row.get(column)) if commit else
                     (row[column]['sha'][:8] + ('*' if row[column]['dirty'] else '') if column in row else '-')
                     for _, column in STAMPS]
            flag = 'a later run was incomplete' if row['later_run_incomplete'] else ''
            print(f'  {name:<20} {cells[0]:<10} {cells[1]:<10} {cells[2]:<10} {flag}'.rstrip())
    if found:
        print('\nall: last whole apply; root, key: last one that ran those tasks; * applied from an edited checkout')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='machine-board', description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('publish')
    listing = sub.add_parser('show')
    listing.add_argument('--has', default='')
    listing.add_argument('--chunk', default='')
    args = parser.parse_args(argv)
    try:
        if args.cmd == 'publish':
            publish()
        else:
            show(args.has, args.chunk)
    except (BoardError, OSError) as e:
        print(f'WARN: machine board: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
