#!/usr/bin/env python3
"""List only what needs the owner: a YubiKey touch, the root password, or a browser/SSO login, each with its exact command.

Everything an agent can do itself (a no-sudo apply, a pull, a gate) stays off the list. The chunk list comes from
`machine-state.py report --owner --json` (fresh no-root smoke checks for the chunks that need root or the key, plus the
capability stamps) and `rollout.py` (real chunk names, whether a chunk needs root or the key); logins come from
`logins --json` (--count and --fast take the hourly logins job's status file instead while it is under 2 h old); steps other agents queued with `todo-here add` come from `todo-here list --json` (this account's `login-NAME`
items for a login already listed are dropped, so each login shows once). Design: docs/owner-todo.md. A chunk is listed when a check fails or when no apply that ran its root or secret
part is current; a chunk whose `owner_checks_full` lists this platform and whose checks all pass is done.
Chunks nothing can tell are named apart.

  make owner-todo [JSON=1] [FAST=1] [COUNT=1]
  make owner-ack ID=x     (--ack x: record your answer to a step that asks one)
  scripts/owner-todo.py [--json] [--fast] [--count [--cached-logins-only]] [--ack ID] [--state FILE] [--logins FILE] [--todo FILE] [--actions FILE]
  (the files stand in for the live probes and the registries, for tests)
"""
import argparse
import datetime
import importlib.util
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
# logins states that need the owner; "unknown" means the probe could not tell, so it is a check, not a task
LOGIN_TODO = ('missing', 'expiring', 'expired', 'failed')


def load_machine_state():
    spec = importlib.util.spec_from_file_location('machine_state', ROOT / 'scripts/machine-state.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def live_state(fast=False, seconds=900, checkout=None):
    mode = '--quick' if fast else '--owner'  # --quick reads the cached smoke run: instant, possibly stale
    try:
        out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/machine-state.py'), 'report', mode, '--json']
                             + (['--no-save'] if fast else []) + (['--checkout', str(checkout)] if checkout else []),
                             capture_output=True, text=True, errors='replace', timeout=seconds)
    except subprocess.TimeoutExpired:
        raise SystemExit(f'owner-todo: machine-state took over {seconds} s')
    if out.returncode or not out.stdout.strip():
        raise SystemExit(f'owner-todo: machine-state failed: {out.stderr.strip()[:200]}')
    return json.loads(out.stdout)


def live_logins(seconds=180):
    """`logins --json`, or {'logins': [], 'failed': why} when it could not answer: no answer is not the same as no logins due."""
    tool = Path.home() / '.local/bin/logins'
    if not tool.exists():
        return {'logins': [], 'failed': 'logins tool not installed (make apply CHUNK=dotfiles)'}
    try:
        out = subprocess.run([str(tool), '--json'], capture_output=True, text=True, errors='replace', timeout=seconds,
                             stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {'logins': [], 'failed': f'timed out after {seconds} s'}
    except (OSError, subprocess.SubprocessError) as error:
        return {'logins': [], 'failed': type(error).__name__}
    try:
        data = json.loads(out.stdout)
    except ValueError:
        return {'logins': [], 'failed': 'no JSON answer'}
    if not isinstance(data, dict) or not isinstance(data.get('logins'), list):
        return {'logins': [], 'failed': 'unexpected answer'}
    return data


# The logins job (logins --status-file, hourly) writes what `logins --json` prints; a quick count trusts it this long
LOGINS_STATUS_MAX_AGE = 2 * 3600


def cached_logins(path=None, max_age=LOGINS_STATUS_MAX_AGE, now=None):
    """The logins job's last answer (logins-status.json) when it is younger than max_age, else None: a quick count (the
    scheduled owner-count refresh, --fast) then checks no login over the network itself."""
    path = Path(path) if path else xdg('XDG_CACHE_HOME', '.cache') / 'laptop-setup/logins-status.json'
    try:
        age = (now if now is not None else time.time()) - path.stat().st_mtime
        if not -300 <= age <= max_age:  # stale, or from a clock far ahead: never trusted for good
            return None
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get('logins'), list) else None


def live_todo(seconds=30):
    """`todo-here list --json`, or {'items': [], 'failed': why}: an unreadable queue is not an empty one. No todo-here on this
    machine is no queue, not a failure."""
    tool = Path.home() / '.local/bin/todo-here'
    if not tool.exists():
        return {'items': []}
    try:
        out = subprocess.run([str(tool), 'list', '--json'], capture_output=True, text=True, errors='replace', timeout=seconds,
                             stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {'items': [], 'failed': f'timed out after {seconds} s'}
    except (OSError, subprocess.SubprocessError) as error:
        return {'items': [], 'failed': type(error).__name__}
    try:
        data = json.loads(out.stdout)
    except ValueError:
        return {'items': [], 'failed': 'no JSON answer'}
    if out.returncode:
        return {'items': [], 'failed': f'exited {out.returncode}'}
    if isinstance(data, dict):  # a warning only on stderr (e.g. a spool owned by someone unexpected), not one the JSON already carries
        notes = data['notes'] if isinstance(data.get('notes'), list) else []
        known = [n for n in notes if isinstance(n, str)]
        warnings = [line.strip().removeprefix('todo-here: ') for line in out.stderr.splitlines() if line.strip()]
        if isinstance(data.get('ignored'), int):  # the JSON has the count (and the reasons); stderr only repeats it
            warnings = [w for w in warnings if not w.startswith('ignored ')]
        extra = list(dict.fromkeys(w for w in warnings if not any(w in n or n in w for n in known)))[:3]
        if extra:
            data['notes'] = notes + extra
    return data


BAD = ('FAIL', 'WARN')


def checks_pass(checks):
    """Every check passed (N/A ones do not count either way) and at least one did."""
    statuses = {c['status'] for c in checks.values()}
    return 'PASS' in statuses and statuses <= {'PASS', 'N/A'}


def evidence_for(chunk, bad, root, key):
    """One line on why a step is listed, from the live checks first and the apply stamps second."""
    parts = []
    if bad:
        parts.append('failing: ' + ', '.join(bad))
    stamp = chunk.get('stamp') or {}
    for wanted, field, label, why in ((root, 'last_root_success', 'root', chunk.get('root_why')),
                                      (key, 'last_key_success', 'key', chunk.get('key_why'))):
        if not wanted or not why:
            continue  # nothing recorded against this part: the failing checks above are the whole story
        done = stamp.get(field)
        if done is None and field not in stamp and stamp.get('last_success'):
            skipped = stamp['last_success'].get('nosudo' if label == 'root' else 'nokey', True)
            done = None if skipped else stamp['last_success']
        if done is None or why == 'never':
            parts.append(f'no complete apply with {label} here yet' if done is None
                         else f"the last apply with {label} did not finish or the commit is unknown (since {done['time'][:10]})")
        else:
            names = (chunk.get('shared_files') or {}).get(label) or []
            shown = ', '.join(names[:3]) + (f' and {len(names) - 3} more' if len(names) > 3 else '')
            parts.append(f"{'only shared files changed' + (f' ({shown})' if shown else '') if why == 'shared' else 'changed'}"
                         f" since the apply with {label} on {done['time'][:10]} ({done['sha'][:7]})"
                         + (' (config.yml)' if why == 'config' else ''))
    return '; '.join(parts)


def chunk_items(state, catalog, enabled, rollout, covered=()):
    items, unknown = [], []
    for chunk in state.get('chunks', []):
        name = chunk['name']
        entry = catalog.get(name)
        if entry is None or name not in enabled or chunk['state'] in ('N/A', 'OFF'):
            continue
        root_capable = rollout.needs_sudo(entry)
        # whether its apply reads the vault with this machine's settings (agents on a personal profile does not)
        key_capable = bool(chunk.get('key_needed', entry.get('secrets', False)))
        if not (root_capable or key_capable):
            continue  # an agent applies it: make apply CHUNK=x NOKEY=1 NOSUDO=1
        checks = {n: c for n, c in (chunk.get('checks') or {}).items() if n not in covered}  # a listed login covers its check
        bad = [n for n, c in checks.items() if c['status'] in BAD]
        # a check a listed login covers may be one a secret task feeds (registry, Jira): NOKEY=1 waits for it too
        any_bad = any(c['status'] in BAD for c in (chunk.get('checks') or {}).values())
        passing = not bad and checks_pass(checks)
        if rollout.checks_are_full(entry) and passing:
            continue  # the checks cover every root and key task, and they pass: done, whatever the stamp says
        root_why, key_why = chunk.get('root_why'), chunk.get('key_why')
        if passing and root_why in (None, 'shared') and key_why in (None, 'shared'):
            root_why = key_why = None  # only a file every chunk shares changed, and the chunk's own checks pass
            # a 'config' reason is cleared only by full checks (above): partial ones cannot see what a new setting would change
        # only the key part is left and no check fails: NOSUDO=1 runs every secret task without the password (secret
        # tasks are never root-only: test-keyless.py), except in sys_* and nosudo: false chunks, which cannot run without it
        nosudo = (root_capable and key_capable and bool(key_why) and not root_why and not any_bad
                  and not name.startswith('sys_') and entry.get('nosudo', True))
        # otherwise make apply asks for the password on any root chunk, also when only its secret step is left
        root = root_capable and not nosudo and bool(root_why or key_why or bad)
        key = key_capable and bool(key_why or (bad and not root_capable))
        if not (root or key):
            if not (chunk.get('stamp') or {}).get('last_success'):
                unknown.append(name)  # never applied here, and no failing check: passing checks cannot cover the root tasks
            continue
        # the key part is done and no check fails: NOKEY=1 spares the touch a root-only rerun would otherwise ask for
        # not in sys_* chunks: their secret tasks (GRUB) also run as root, so NOKEY=1 would skip part of the root work
        nokey = root and key_capable and not key_why and not any_bad and not name.startswith('sys_')
        touch = key_capable and (root or key) and not nokey
        needs = ' and '.join(n for n, on in (('root password', root), ('YubiKey touch', touch)) if on)
        note = []
        if entry.get('risk') == 'high':
            note.append('high risk: it asks you to type the chunk name')
        if 'reboot' in entry.get('desc', '').lower():
            note.append('needs a reboot afterwards')
        chunk = dict(chunk, root_why=root_why, key_why=key_why)
        items.append({'kind': 'chunk', 'name': name, 'needs': needs,
                      'command': f"make apply CHUNK={name}{' NOKEY=1' if nokey else ' NOSUDO=1' if nosudo else ''}",
                      'why': entry.get('desc', ''), 'evidence': evidence_for(chunk, bad, root, touch),
                      'note': '; '.join(note)})
    return items, unknown


def login_items(logins):
    items = []
    for row in logins.get('logins', []):
        if row.get('state') in LOGIN_TODO:
            needs = row.get('needs') if isinstance(row.get('needs'), str) and row.get('needs').strip() else 'browser/SSO login'
            items.append({'kind': 'login', 'name': row['name'], 'needs': needs, 'state': row['state'],
                          'command': 'relogin ' + shlex.quote(row['name']), 'fix': row.get('fix'),
                          'why': row.get('detail') or f"{row.get('title', row['name'])}: {row['state']}", 'note': ''})
    return items


STALE_CLONE = re.compile(r'(?:~|\$HOME|/home/[^/\s]+)/src/dfarrell07/laptop-setup(?![\w-])')
OTHER_MACHINE = re.compile(r'\b(?:mac(?:os|book)?|mini|old laptop|other machine)\b', re.I)
# `open` and `go` are commands too: they are prose only before an article or a preposition ("open the page", "go to ...")
PROSE = re.compile(r'\((?:only|if|optional|see|then)\b|^\s*(?:(?:see|edit|run)\s|(?:open|go)\s+(?:the|a|an|to|into|your)\s)', re.I)


def command_problem(command, needs=''):
    """Why a queued command cannot be pasted and run as it stands, or ''. The owner pastes it into a terminal in his home directory."""
    text = command.strip()
    if not text:
        return 'it has no command, so the owner cannot do it in one go (put what to run, or the page to open, in the command)'
    if STALE_CLONE.search(text):
        return 'it names the stale clone ~/src/dfarrell07/laptop-setup; use the live checkout ~/laptop-setup'
    if PROSE.search(text) and 'browser' not in needs:  # a browser step may hold a page and a short instruction: nothing to paste
        return 'the command holds prose, not shell (an "(only if ...)" aside, "see ...", "edit ..."); put the condition in the why'
    if re.match(r'make(?!\S)(?!\s+-C)', text):
        return 'make runs in the current directory, which is not a checkout; start with cd ~/laptop-setup &&'
    return ''


def todo_items(todo, commands):
    """Steps from `todo-here list --json`, as (items, notes). `login-NAME` from this account, with the command of the listed
    login row NAME, is that task (`logins --todo` queued it), so it shows once; another account's item, or one with another
    command, is still shown. Notes say what could not be read: an unreadable queue is not an empty one."""
    items, notes = [], []
    rows = todo.get('items') if isinstance(todo, dict) else None
    if not isinstance(rows, list):
        return items, ['queue unreadable: unexpected JSON']
    if todo.get('failed'):
        notes.append(f"queue unreadable: {clean(todo['failed'])[:120]}")
    if isinstance(todo.get('notes'), list):  # an unreadable account folder or a refused spool entry: items may be missing
        notes.extend(clean(n)[:120] for n in todo['notes'][:5])
        if len(todo['notes']) > 5:
            notes.append(f"{len(todo['notes']) - 5} more notes not shown: todo-here list")
    if isinstance(todo.get('ignored'), int) and todo['ignored'] > 0:
        notes.append(f"ignored {todo['ignored']} spool entries")
    skipped = 0
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ('id', 'command', 'what')):
            skipped += 1
            continue
        ident = clean(row['id'])[:60]
        name = ident[len('login-'):] if ident.startswith('login-') else None
        if name in commands and commands[name] == row['command'] and row.get('by') == 'logins' and row.get('uid') == os.geteuid():
            continue
        needs = row.get('needs')
        needs = ', '.join(clean(n)[:40] for n in needs if isinstance(n, str)) if isinstance(needs, list) else clean(needs or '')[:40]
        # the label says who wrote it: the account only when it is not the one running this (the same rule as `here`), `by` up to todo-here's limit of 60
        account = clean(row.get('account') or '')[:40] if row.get('uid') != os.geteuid() else ''
        who = ', '.join(x for x in (account, clean(row.get('by') or '')[:60]) if x)
        who = f' [{who}]' if who else ''
        problem = command_problem(row['command'], needs)
        note = clean(row.get('why') or '')[:1600]  # todo-here's own cap on why; a held step carries its options and recommendation
        items.append({'kind': 'todo', 'name': ident + who, 'needs': needs or 'you', 'command': clean(row['command'])[:500],
                      'why': clean(row['what'])[:500], 'note': f'WARNING, fix the step: {problem}. {note}'.strip() if problem else note,
                      # may stand for a listed step: from this account, and not for another machine (a Mac mirror runs the same words)
                      'here': (row.get('uid') == os.geteuid() and not problem
                               and not OTHER_MACHINE.search(f"{ident} {row['what']} {row['command']} {note}")),
                      'problem': bool(problem)})
    if skipped:
        notes.append(f'{skipped} items skipped: malformed')
    return items, notes


def xdg(variable, fallback):
    """An absolute XDG directory from the environment, else the default: the same rule machine-state.py applies."""
    value = os.environ.get(variable)
    return Path(value) if value and Path(value).is_absolute() else Path.home() / fallback


def state_dir():
    return xdg('XDG_STATE_HOME', '.local/state') / 'laptop-setup'


ACTIONS = ROOT / 'scripts/owner-actions.yml'
LOCAL_ACTIONS = state_dir() / 'owner-actions.yml'
ACK_FILE = state_dir() / 'owner-ack.json'
CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff\ud800-\udfff]')  # text fields: a newline or tab is allowed (folded YAML)
LINE_BREAK = re.compile(r'[\t\n\r]')
ID_RE = re.compile(r'^[a-z][a-z0-9-]{0,40}$')
PROBE_SECONDS = 5
BRIEF_TODO_SECONDS = 2  # todo-here list reads local files: if it stalls, say so rather than hold the apply epilogue
BRIEF_LOGINS_SECONDS = 4  # the apply epilogue must not stall the end of an apply on a locked keyring
DEFAULT_ACK_DAYS = 90
ACTION_KEYS = {'needs', 'command', 'why', 'platform', 'before', 'until', 'for', 'keep_na', 'covers', 'probe', 'ask', 'expires_days'}


class RegistryError(Exception):
    pass


def load_actions(paths=(ACTIONS, LOCAL_ACTIONS)):
    """The owner steps that are not chunks: the tracked registry plus the optional per-machine one."""
    actions = {}
    for path in paths:
        if not Path(path).exists():
            continue
        try:
            data = yaml.safe_load(Path(path).read_text())
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
            raise RegistryError(f'{path}: {error}')
        if data is None:  # empty or all comments: no steps here
            continue
        entries = data.get('owner_actions') if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            raise RegistryError(f'{path}: owner_actions must be a mapping')
        for name, entry in entries.items():
            where = f'{path}: {name}'
            if not isinstance(name, str) or not ID_RE.match(name) or not isinstance(entry, dict):
                raise RegistryError(f'{where}: bad id or entry')
            if name in actions:
                raise RegistryError(f'{where}: defined twice')
            if set(entry) - ACTION_KEYS:
                raise RegistryError(f"{where}: unknown keys {sorted(set(entry) - ACTION_KEYS)}")
            for key in ('needs', 'command', 'why'):
                if not isinstance(entry.get(key), str) or not entry[key].strip():
                    raise RegistryError(f'{where}: {key} must be a text')
                if CONTROL.search(entry[key]) or (key == 'command' and LINE_BREAK.search(entry[key])):
                    raise RegistryError(f'{where}: {key} has a control character (a command is one line: the owner copies it)')
            for key in ('before', 'until', 'for'):
                if not isinstance(entry.get(key, ''), str):
                    raise RegistryError(f'{where}: {key} must be one name')
            if 'keep_na' in entry and (entry['keep_na'] is not True or not entry.get('for')):
                raise RegistryError(f'{where}: keep_na is true and goes with `for`')
            if not isinstance(entry.get('covers', []), list) or not all(isinstance(x, str) for x in entry.get('covers', [])):
                raise RegistryError(f'{where}: covers must be a list of names')
            if entry.get('platform', 'linux') not in ('linux', 'macos'):
                raise RegistryError(f'{where}: platform must be linux or macos')
            if bool(entry.get('ask')) == bool(entry.get('probe')):
                raise RegistryError(f'{where}: give exactly one of probe and ask')
            probe = entry.get('probe')
            if probe is not None:
                kinds = [k for k in ('argv', 'host', 'check') if k in probe] if isinstance(probe, dict) else []
                extra = set(probe) - {'argv', 'host', 'check', 'python', 'match'} if isinstance(probe, dict) else {1}
                if len(kinds) != 1 or extra or ('python' in probe and (kinds != ['argv'] or not isinstance(probe['python'], bool))) \
                        or ('match' in probe and (kinds != ['check'] or not isinstance(probe['match'], str))):
                    raise RegistryError(f'{where}: probe needs exactly one of argv, host or check (python only with argv, match only with check)')
                if kinds == ['argv'] and (not isinstance(probe['argv'], list) or not probe['argv']
                                          or not all(isinstance(x, str) for x in probe['argv'])):
                    raise RegistryError(f'{where}: probe.argv must be a list of text')
                if kinds != ['argv'] and not isinstance(probe[kinds[0]], str):
                    raise RegistryError(f'{where}: probe.{kinds[0]} must be a name')
                if probe.get('python'):
                    script = (ROOT / probe['argv'][0]).resolve()
                    if script.parent != (ROOT / 'scripts').resolve() or script.suffix != '.py':
                        raise RegistryError(f'{where}: a python probe runs a scripts/*.py file of this checkout')
            if type(entry.get('expires_days', DEFAULT_ACK_DAYS)) is not int or entry.get('expires_days', 1) < 1:
                raise RegistryError(f'{where}: expires_days must be a whole number of days')
            actions[name] = entry
    return actions


def check_names(actions, catalog):
    """Every before, until and for must name a chunk or a step, so a typo cannot silently never block anything."""
    known = set(catalog) | set(actions)
    for name, entry in actions.items():
        for ref in (entry.get('before'), entry.get('until'), entry.get('for')):
            if ref and ref not in known:
                raise RegistryError(f'{name}: {ref} is neither a chunk nor a step')


def load_acks(path=None, strict=False):
    path = Path(path or ACK_FILE)
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError('not a mapping')
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        if strict:
            raise RegistryError(f'{path} is unreadable ({error}); fix or delete it, then answer again')
        return {}


def record_ack(name, actions, path=None, now=None):
    entry = actions.get(name)
    if entry is None or not entry.get('ask'):
        raise RegistryError(f'{name} is not a step that takes an answer; steps with one: '
                            + (', '.join(sorted(n for n, e in actions.items() if e.get('ask'))) or 'none'))
    path = Path(path or ACK_FILE)
    acks = load_acks(path, strict=True)
    acks[name] = {'time': (now or datetime.datetime.now(datetime.timezone.utc)).strftime('%Y-%m-%dT%H:%M:%SZ')}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix='.owner-ack-')
    try:
        with os.fdopen(handle, 'w') as stream:
            stream.write(json.dumps(acks, indent=2) + '\n')
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def run_probe(probe, state):
    """('done' | 'todo' | 'unknown', evidence) for one registry probe."""
    if 'host' in probe:
        row = next((h for h in state.get('host', []) if h.get('name') == probe['host']), None)
        if row is None:
            return 'unknown', f"no host row {probe['host']}"
        return {'OK': 'done', 'ACTION': 'todo'}.get(row.get('state'), 'unknown'), row.get('evidence', '')
    if 'check' in probe:
        statuses = [c for chunk in state.get('chunks', []) for n, c in (chunk.get('checks') or {}).items() if n == probe['check']]
        if not statuses:
            return 'unknown', f"no result for check {probe['check']}"
        bad = [c for c in statuses if c['status'] in BAD]
        if bad and probe.get('match') and not any(probe['match'] in (c.get('detail') or '') for c in bad):
            return 'done', ''  # it warns for another reason: the chunk lists that
        if bad:
            return 'todo', f"{probe['check']}: {bad[0].get('detail') or bad[0]['status']}"
        done = all(c['status'] in ('PASS', 'N/A') for c in statuses)
        return ('done' if done else 'unknown'), ''
    argv = list(probe['argv'])
    if probe.get('python'):
        argv = [sys.executable, '-I', str(ROOT / argv[0]), *argv[1:]]
    try:
        out = subprocess.run(argv, capture_output=True, text=True, errors='replace', timeout=PROBE_SECONDS, cwd=ROOT,
                             stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return 'unknown', f'probe did not run: {type(error).__name__}'
    note = (out.stdout.strip().splitlines() or [''])[-1][:160]
    if out.returncode == 1 and 'Traceback (most recent call last)' in out.stderr:
        return 'unknown', 'the probe crashed'  # Python exits 1 on an uncaught exception, which is not its "todo"
    return {0: 'done', 1: 'todo'}.get(out.returncode, 'unknown'), note


def action_items(state, actions, chunk_done, acks, linux, now=None, probe=run_probe, chunk_off=lambda name, keep_na=False: False):
    """(items, unknown) for the registry steps on this platform; chunk_done(name) says a chunk's root part is applied here and
    chunk_off(name) that a chunk is disabled, OFF or N/A here, so a step tied to it by `until` or `for` has nothing to do;
    chunk_off(name, keep_na=True) leaves N/A out (an entry with `keep_na`: the chunk reads N/A because this step is undone)."""
    items, unknown = [], []
    now = now or datetime.datetime.now(datetime.timezone.utc)
    for name, entry in actions.items():
        if entry.get('platform') and entry['platform'] != ('linux' if linux else 'macos'):
            continue
        if entry.get('until') and chunk_done(entry['until']):
            continue
        # `before` only orders: it never hides a step
        if chunk_off(entry.get('until')) or chunk_off(entry.get('for'), keep_na=bool(entry.get('keep_na'))):
            continue
        if entry.get('ask'):
            answer = acks.get(name)
            given = answer.get('time') if isinstance(answer, dict) else None
            try:
                age = (now - datetime.datetime.strptime(given, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)).days
            except (TypeError, ValueError):
                age = None
            if age is not None and 0 <= age < entry.get('expires_days', DEFAULT_ACK_DAYS):  # an answer from the future is no answer
                continue
            verdict, evidence = 'todo', 'no answer recorded' if age is None or age < 0 else f'answered {given[:10]}, now older than the expiry'
        else:
            verdict, evidence = probe(entry['probe'], state)
        if verdict == 'done':
            continue
        if verdict == 'unknown':
            unknown.append({'name': name, 'evidence': evidence, 'command': entry['command'], 'before': entry.get('before', '')})
            continue
        items.append({'kind': 'action', 'name': name, 'needs': entry['needs'], 'command': entry['command'], 'why': entry['why'],
                      'evidence': evidence, 'note': '', 'before': entry.get('before', ''), 'covers': entry.get('covers', [])})
    return items, unknown


def order_items(items, catalog, unknown=()):
    """Order by the catalog, actions just before the chunk they name, logins last (one that is about to expire first, with a keyring step before it); mark what waits on another listed step.
    Returns the items with `blocked_by`; the first without it is what to run next."""
    names = list(catalog)
    deadline = any(i['kind'] == 'login' and i.get('state') == 'expiring' for i in items)
    def rank(item):
        if item['kind'] == 'chunk':
            return (names.index(item['name']) if item['name'] in names else len(names), 1)
        if item['kind'] == 'action':
            before = item.get('before')
            return (names.index(before) if before in names else len(names), 0)
        if item.get('name') == 'keyring' and deadline:
            return (-2, 0)  # the logins are kept in it: one with a deadline cannot be renewed while it is locked
        return (-1 if item.get('state') == 'expiring' else len(names) + 1, 0)  # a login with a deadline comes before the rest
    ordered = sorted(items, key=rank)
    # A prerequisite prints above what waits on it: a stable topological order, the rank order breaking ties. A cycle keeps the rank order.
    before_of = {}  # item name -> the actions that name it in `before`
    for o in ordered:
        if o['kind'] == 'action' and o.get('before'):
            before_of.setdefault(o['before'], set()).add(o['name'])
    needs = [before_of.get(item['name'], set()) - {item['name']} for item in ordered]
    placed, in_order, done = [], set(), set()  # indices in order, the same as a set, and the names placed
    while len(placed) < len(ordered):
        ready = next((n for n in range(len(ordered)) if n not in in_order and needs[n] <= done), None)
        if ready is None:  # a cycle: what is left keeps its rank order
            placed += [n for n in range(len(ordered)) if n not in in_order]
            break
        placed.append(ready)
        in_order.add(ready)
        done.add(ordered[ready]['name'])
    ordered = [ordered[n] for n in placed]
    for item in ordered:
        blockers = [i['name'] for i in ordered if i['kind'] == 'action' and i.get('before') == item['name']]
        blockers += [f"{u['name']} (can't tell)" for u in unknown if u.get('before') == item['name']]  # unchecked is not done
        item['blocked_by'] = [n for n in dict.fromkeys(blockers) if n != item['name']]
    return ordered


def checks_ran(state):
    """False when chunks have checks but none returned a verdict: the smoke run failed or timed out, so the list rests on
    the apply stamps alone."""
    if state.get('smoke_failed'):
        return False
    statuses = [c['status'] for chunk in state.get('chunks', []) for c in (chunk.get('checks') or {}).values()]
    return not statuses or any(s != 'UNKNOWN' for s in statuses)


# A login and the smoke check that reports the same thing are listed once, as the login.
LOGIN_CHECKS = {'registry-redhat-machine': 'podman-machine-registry-login'}


NO_QUEUE = {'items': []}  # no todo-here here; an explicit None is a queue that read as JSON null


def is_step(row, item):
    """Whether queued `row` asks for the generated step `item`: the same command, or the login's own fix, run where that one runs,
    in ~/laptop-setup. Anything more or less (another folder, a variable in front, an extra argument) is another step."""
    command = re.sub(rf'^\s*cd\s+(?:~|\$HOME|{re.escape(str(Path.home()))})/laptop-setup/?\s*&&\s*', '', row['command']).strip()
    return item['kind'] != 'todo' and command in (item['command'], item.get('fix'))


def build(state, logins, catalog, enabled, rollout, live=True, actions=None, acks=None, probe=run_probe, queue=NO_QUEUE, logins_live=False):
    logged = login_items(logins)
    commands = {row['name']: row['command'] for row in logged}
    if (live or logins_live) and not logins.get('failed'):
        # A named renewal can succeed before the next scheduled queue synchronization.
        commands.update({row['name']: 'relogin ' + shlex.quote(row['name']) for row in logins.get('logins', [])
                         if row.get('state') in ('ok', 'n/a') and row.get('name')})
    queued, queue_notes = todo_items(queue, commands)
    covered = {LOGIN_CHECKS[i['name']] for i in logged if i['name'] in LOGIN_CHECKS}
    rows = {c['name']: c for c in state.get('chunks', [])}
    def chunk_done(name):
        row = rows.get(name) or {}
        stamp = row.get('stamp') or {}
        success = stamp['last_root_success'] if 'last_root_success' in stamp else (
            stamp.get('last_success') if (stamp.get('last_success') or {}).get('nosudo') is False else None)
        return bool(success) and row.get('root_why') != 'never'  # changed files since then do not undo that it was applied
    def chunk_off(name, keep_na=False):
        if name not in catalog:
            return False  # empty, or a step name: only a chunk can be off
        return name not in enabled or (rows.get(name) or {}).get('state') in (('OFF',) if keep_na else ('N/A', 'OFF'))
    steps, unknown_actions = action_items(state, actions or {}, chunk_done, acks or {}, rollout.host_is_linux(), probe=probe,
                                          chunk_off=chunk_off)
    covered |= {c for step in steps for c in step['covers']}
    items, unknown = chunk_items(state, catalog, enabled, rollout, covered)
    ordered = order_items(items + steps + logged, catalog, unknown_actions)
    folded = set()
    for row in queued:
        # A queued step that asks for a listed one is shown once, as that one, with its words as a note. Two queued steps are never
        # one: the same command may be meant for two accounts, and both have to be marked done, so only the first folds.
        twin = next((i for i in ordered if row['here'] and id(i) not in folded and is_step(row, i)), None)
        if twin:
            folded.add(id(twin))
            text = f"todo-here {row['name']}: {row['why']} | {row['command']} | {row['note']}"
            twin['note'] = f"{twin['note']} | {text}" if twin.get('note') else text
        else:
            ordered.append(dict(row, blocked_by=[]))  # free text names: no step waits on one, and one waits on nothing
    return {'items': ordered, 'unknown_chunks': unknown, 'unknown_actions': unknown_actions,
            'logins_failed': logins.get('failed', ''), 'todo_notes': queue_notes, 'live': live,
            'unknown_logins': [r['name'] + (f" ({r['detail']})" if r.get('detail') else '') for r in logins.get('logins', [])
                               if r.get('state') == 'unknown' and 'name' in r],
            'checks_ran': checks_ran(state) if live else bool(state.get('checks_cached', True))}


def clean(text):
    """Printable text only: the owner copies these lines into a root shell, so no escape or control character may hide in them."""
    return CONTROL.sub('?', LINE_BREAK.sub(' ', str(text)))


def unknown_total(result):
    """How many things could not be checked: chunks, registry steps, the logins tool, and the whole live smoke run."""
    return (len(result.get('unknown_chunks', [])) + len(result.get('unknown_actions', [])) + bool(result.get('logins_failed'))
            + len(result.get('unknown_logins', [])) + len(result.get('todo_notes', [])) + (not result.get('checks_ran', True)))


def smoke_max_age_minutes():
    """The age limit machine-state.py puts on reused live check results: MACHINE_STATE_SMOKE_MAX_AGE minutes, default 30."""
    try:
        minutes = float(os.environ.get('MACHINE_STATE_SMOKE_MAX_AGE', '30'))
    except ValueError:
        return 30.0
    return minutes if minutes == minutes and minutes != float('inf') else 30.0  # nan and inf say nothing


def next_text(item):
    """What follows `Next` on a line that shows only that: a todo-here step carries its name, and the account when another account wrote
    it, before the command, and shows what it is when it has no command."""
    if item.get('kind') == 'todo':  # the label first: the command stays the end of the line, whole and copyable
        flag = ' WARNING, the step is wrong, make owner-todo says why:' if item.get('problem') else ''
        return f"(todo-here item {clean(item['name'])}){flag}: {clean(item['command'] or item['why'])}"
    return clean(item['command'])


def wrap_detail(detail, width=110):
    """The detail line cut at 110 columns. A part between ' | ' that fits on a line stays whole (it may be a command to
    paste); only a longer part, such as a long reason, breaks at its spaces."""
    glue = '\x01'  # clean() has removed every control character, so this one is free
    parts = [p.replace(' ', glue) if len(p) <= width - 4 else p for p in detail.split(' | ')]
    wrapped = textwrap.wrap(' | '.join(parts), width=width, initial_indent='    ', subsequent_indent='    ',
                            break_long_words=False, break_on_hyphens=False)
    return [line.replace(glue, ' ') for line in wrapped]


def render(result):
    lines = []
    items = result['items']
    unknown_steps = result.get('unknown_actions', [])
    if not items:
        lines.append('Nothing needs you: no pending root, YubiKey, login or other step.' if not unknown_total(result) else
                     'Nothing is confirmed left for you, but some things could not be checked (below).')
    else:
        first = next((i for i in items if not i.get('blocked_by')), None)
        waiting_on_unknown = any("(can't tell)" in b for i in items for b in i.get('blocked_by', []))
        if first:
            lines.append(f"Next {next_text(first)}" if first.get('kind') == 'todo' else f"Next: {next_text(first)}")
        elif waiting_on_unknown and unknown_steps:
            blocker = next((u for u in unknown_steps if any(f"{u['name']} (can't tell)" in i.get('blocked_by', []) for i in items)),
                           unknown_steps[0])
            lines.append(f"Next: {clean(blocker['command'])}  ({blocker['name']} could not be checked, and the steps below wait on it)")
        else:
            lines.append('Next: nothing can start: these steps wait on each other (' + ', '.join(i['name'] for i in items) + ')')
    if not result.get('checks_ran', True):  # right under Next: the owner reads the top, and a stale list must not look fresh
        lines.append('WARNING: the live checks did not run (smoke failed or timed out); this list rests on the apply stamps alone.'
                     if result.get('live', True) else
                     f'WARNING: no recent live check result (older than {smoke_max_age_minutes():g} min, or an apply since); this list rests on'
                     ' the apply stamps alone. make owner-todo runs the checks.')
    details = unknown_total(result) - (not result.get('checks_ran', True))  # the stale run has its WARNING and no line at the end
    if items and details:
        lines.append(f"{details} could not be checked; details at the end.")
    for item in items:
        wait = f" [after: {', '.join(item['blocked_by'])}]" if item.get('blocked_by') else ''
        lines.append(clean(f"- {item['name']} ({item['needs']}): {item['command']}{wait}"))
        detail = ' | '.join(x for x in (item.get('evidence', ''), item['why'], item['note']) if x)
        if detail:
            lines.extend(wrap_detail(clean(detail)))
    if result.get('unknown_logins'):
        lines.append(f"Can't tell: {', '.join(clean(n) for n in result['unknown_logins'])} (login status unknown); make logins checks them.")
    for note in result.get('todo_notes', []):
        lines.append(clean(f"Can't tell: todo-here ({note}); todo-here list shows what it can."))
    if result.get('logins_failed'):
        lines.append(f"Can't tell: logins ({clean(result['logins_failed'])}); make logins checks them.")
    if result['unknown_chunks']:
        lines.append("Can't tell (no apply recorded here, and any checks that pass cannot prove its root or key tasks): "
                     f"{', '.join(clean(n) for n in result['unknown_chunks'])}."
                     ' make plan CHUNK=x shows changed=0 when one is applied.')
    for step in unknown_steps:
        lines.append(clean(f"Can't tell: {step['name']} ({step['evidence'] or 'its probe gave no answer'}); to do it: {step['command']}"))
    return '\n'.join(lines)


def count_path():
    return xdg('XDG_CACHE_HOME', '.cache') / 'laptop-setup/owner-count'


def steps_text(result):
    """One line per step for a status bar's hover list: name, needs, command and what it is, tab-separated and cleaned (no
    tab, line break or control character inside a field), in the order make owner-todo prints them."""
    rows = []
    for item in result['items']:
        if isinstance(item, dict):
            rows.append('\t'.join(clean(item.get(key) or '') for key in ('name', 'needs', 'command', 'why')))
    return ''.join(f'{row}\n' for row in rows)


def write_count(result, path=None):
    """Leave 'N <epoch> U' (steps left, when counted, how many things could not be checked) for a status bar to read, so it
    never has to run a probe itself, and the steps themselves next to it in owner-steps (steps_text), written first so the
    list is never older than the count. Best effort: never fails the caller."""
    path = Path(path) if path else count_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    steps = path.with_name('owner-steps')
    if not replace_file(steps, steps_text(result)):
        try:
            steps.unlink()  # never leave a list older than the count beside it
        except OSError:
            pass
    replace_file(path, f"{len(result['items'])} {int(time.time())} {unknown_total(result)}\n")


def replace_file(target, text):
    """Write the file through a temporary one beside it; False (and no temporary left) when that fails."""
    tmp = target.with_name(f'.{target.name}.{os.getpid()}')
    try:
        tmp.write_text(text, encoding='utf-8', errors='replace')
        os.replace(tmp, target)
        return True
    except (OSError, ValueError):
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def brief(result):
    items = result['items']
    unknown = unknown_total(result)
    tail = f", and {unknown} could not be checked" if unknown else ''
    if not items:
        return ('Nothing left for you: make owner-todo checks it again.' if not unknown else
                f'Nothing confirmed left for you{tail}: make owner-todo shows what.')
    first = next((i for i in items if not i.get('blocked_by')), None)
    count = f"Left for you: {len(items)} step{'' if len(items) == 1 else 's'}{tail}"
    if first and first.get('kind') == 'todo':  # the hint first, then the label, then the command last: it stays whole and copyable
        return f'{count} (make owner-todo lists them). Next {next_text(first)}'
    return f"{count}. Next: {next_text(first) if first else 'see make owner-todo'}   (make owner-todo lists them)"


def signature_paths(ack_path, registries=(ACTIONS, LOCAL_ACTIONS)):
    state = state_dir()
    return [state / 'applied', state / 'smoke.json', state / 'owner-smoke.json', ROOT / 'config.yml', Path(ack_path),
            *map(Path, registries)]


def queue_paths(todo_file=None, canned=False):
    """(files, spool directories) a change to the todo-here queue touches: the --todo file, else the spool `todo-here path` names."""
    if todo_file:
        return [Path(todo_file)], []
    tool = Path.home() / '.local/bin/todo-here'
    if canned or not tool.exists():
        return [], []
    try:
        out = subprocess.run([str(tool), 'path'], capture_output=True, text=True, errors='replace', timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return [], []
    where = Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    return [], [where] if where and where.is_absolute() else []


def signature(paths, spool=()):
    """What changes when an apply, an answer or a queued step changes the list: every file's name, size and mtime under the paths
    (links followed, as the readers follow them). A spool directory is walked without following links, as todo-here reads it, and
    adds mode and owner: a mode or owner change alters what it will read. The spool keeps its items one directory down per account."""
    seen = []
    for path in paths:
        for file in ([path] if path.is_file() else sorted(path.glob('*')) if path.is_dir() else []):
            try:
                info = file.stat()
            except OSError:
                continue
            seen.append((str(file), info.st_size, info.st_mtime_ns))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(fd, name, depth):
        try:
            seen.append((name, *(lambda i: (i.st_size, i.st_mtime_ns, i.st_mode, i.st_uid))(os.fstat(fd))))
            entries = sorted(os.scandir(fd), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.name in ('.done-log', '.done-log.1'):
                continue  # todo-here's record of clears: the removal it records already changed the list
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            seen.append((f'{name}/{entry.name}', info.st_size, info.st_mtime_ns, info.st_mode, info.st_uid))
            if depth and stat.S_ISDIR(info.st_mode):
                try:
                    child = os.open(entry.name, flags, dir_fd=fd)  # refuses a link swapped in since the stat
                except OSError:
                    continue
                try:
                    walk(child, f'{name}/{entry.name}', depth - 1)
                finally:
                    os.close(child)

    for directory in spool:
        try:
            fd = os.open(directory, flags)
        except OSError:
            continue
        try:
            walk(fd, str(directory), 1)
        finally:
            os.close(fd)
    return seen


def watch(render_once, paths, interval=5.0, rounds=None, clear=None, sleep=None, spool=()):
    """Print the list now and again whenever a stamp or answer changes. `rounds` bounds the loop for tests."""
    import time
    sleep = sleep or time.sleep
    clear = clear if clear is not None else (lambda: print('\033[2J\033[H', end='') if sys.stdout.isatty() else print('---'))
    last, count = None, 0
    try:
        while rounds is None or count < rounds:
            now = signature(paths, spool)
            if now != last:
                last = now
                try:
                    text = render_once()
                except (Exception, SystemExit) as error:
                    text = f'owner-todo: could not read the state: {error}'
                clear()
                print(text, flush=True)
            count += 1
            if rounds is None or count < rounds:
                sleep(interval)
    except KeyboardInterrupt:
        pass
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--fast', action='store_true', help='use the cached checks and the stamps; no live check run')
    parser.add_argument('--count', action='store_true', help='print how many steps are left (cached smoke results and stamps, plus the step probes and the logins tool; a few seconds)')
    parser.add_argument('--ack', metavar='ID', help='record your answer to a step that asks a question')
    parser.add_argument('--brief', action='store_true', help='one or two lines for the end of an apply; prints nothing when it cannot tell')
    parser.add_argument('--watch', action='store_true', help='show the list again whenever an apply or an answer changes it (Ctrl-C ends)')
    parser.add_argument('--cached-logins-only', action='store_true',
                        help='with --count: never run the logins tool; no fresh status file counts as could not check (the scheduled job)')
    parser.add_argument('--checkout', type=Path, help='with --count: read Git state and configuration from this checkout')
    parser.add_argument('--interval', type=float, default=5.0, help=argparse.SUPPRESS)
    parser.add_argument('--rounds', type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument('--state')
    parser.add_argument('--logins')
    parser.add_argument('--todo', help='read the todo-here queue from this JSON file instead of running todo-here (tests)')
    parser.add_argument('--actions', help='read the steps from this file instead of the registries (tests)')
    args = parser.parse_args(argv)
    registries = (args.actions,) if args.actions else (ACTIONS, LOCAL_ACTIONS)
    try:
        actions = load_actions(registries)
        ack_path = Path(args.actions).with_suffix('.ack.json') if args.actions else ACK_FILE
        if args.ack:
            record_ack(args.ack, actions, path=ack_path)
            print(f'recorded: {args.ack}')
            return 0
    except RegistryError as error:
        print(f'owner-todo: {error}', file=sys.stderr)
        return 2
    if args.checkout and not args.count:
        parser.error('--checkout requires --count')
    machine_state = load_machine_state()
    rollout = machine_state.rollout
    catalog, enabled = machine_state.selection(args.checkout) if args.checkout else rollout.resolve()
    try:
        check_names(actions, catalog)
    except RegistryError as error:
        print(f'owner-todo: {error}', file=sys.stderr)
        return 2
    fast = args.fast or args.count or args.brief or args.watch
    seconds = BRIEF_LOGINS_SECONDS if args.brief else 20 if args.watch else 180

    def compute():
        nonlocal actions
        if args.watch:  # an edit to a registry shows up on the next redraw; a bad one is an error line, not a dead watcher
            actions = load_actions(registries)
            check_names(actions, catalog)
        state = json.loads(Path(args.state).read_text()) if args.state else live_state(fast, 30 if fast else 900, args.checkout)
        logins_live = False
        if args.logins:
            logins = json.loads(Path(args.logins).read_text())
        else:
            logins = (args.count or args.fast) and not args.state and cached_logins() or None
            if logins is None:
                logins_live = not args.cached_logins_only
                logins = ({'logins': [], 'failed': 'no logins status file under 2 h old (the logins job writes it hourly)'}
                          if args.cached_logins_only else live_logins(seconds))
        queue = (json.loads(Path(args.todo).read_text()) if args.todo else
                 {'items': []} if args.state else live_todo(BRIEF_TODO_SECONDS if args.brief else 10 if args.watch else 30))  # a canned state (tests) has no live queue
        result = build(state, logins, catalog, enabled, rollout, live=not fast, actions=actions, acks=load_acks(ack_path),
                       queue=queue, logins_live=logins_live)
        if not args.state:  # a canned state (tests, replays) is not this machine's count
            write_count(result)
        return result

    if args.watch:
        queue_files, spool = queue_paths(args.todo, bool(args.state))
        return watch(lambda: render(compute()), signature_paths(ack_path, registries) + queue_files, interval=args.interval,
                     rounds=args.rounds, spool=spool)
    if args.brief:
        try:
            print(brief(compute()))
        except (Exception, SystemExit):
            pass  # an epilogue never fails the apply it follows
        return 0
    result = compute()
    if args.count:
        print(len(result['items']))
        if unknown_total(result):
            print(f'{unknown_total(result)} could not be checked: make owner-todo shows what', file=sys.stderr)
    else:
        print(json.dumps(result, indent=2) if args.json else render(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
