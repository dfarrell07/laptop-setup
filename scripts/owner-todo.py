#!/usr/bin/env python3
"""List only what needs the owner: a YubiKey touch, the root password, or a browser/SSO login, each with its exact command.

Everything an agent can do itself (a no-sudo apply, a pull, a gate) stays off the list. The chunk list comes from
`machine-state.py report --quick --json` and `rollout.py` (real chunk names, whether a chunk needs root or the key); logins
come from `logins --json`. Chunks whose state cannot be told (UNKNOWN) are counted, not listed, unless an apply recorded
a root or key step still pending.

  make owner-todo [JSON=1]
  scripts/owner-todo.py [--json] [--state FILE] [--logins FILE]   (the files stand in for the live probes, for tests)
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PENDING = ('PENDING', 'DIRTY')
# logins states that need the owner; "unknown" means the probe could not tell, so it is a check, not a task
LOGIN_TODO = ('missing', 'expiring', 'expired', 'failed')


def load_rollout():
    spec = importlib.util.spec_from_file_location('rollout', ROOT / 'scripts/rollout.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def live_state():
    out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/machine-state.py'), 'report', '--quick', '--json'],
                         capture_output=True, text=True, timeout=300)
    if out.returncode or not out.stdout.strip():
        raise SystemExit(f'owner-todo: machine-state failed: {out.stderr.strip()[:200]}')
    return json.loads(out.stdout)


def live_logins():
    tool = Path.home() / '.local/bin/logins'
    if not tool.exists():
        return {'logins': []}
    out = subprocess.run([str(tool), '--json'], capture_output=True, text=True, timeout=180)
    try:
        return json.loads(out.stdout)
    except ValueError:
        return {'logins': []}


def chunk_items(state, catalog, enabled, rollout):
    items, unknown = [], []
    for chunk in state.get('chunks', []):
        name = chunk['name']
        entry = catalog.get(name)
        if entry is None or name not in enabled:
            continue
        if chunk['state'] == 'UNKNOWN' and not (chunk.get('root_pending') or chunk.get('secret_pending')):
            unknown.append(name)
            continue
        pending = chunk['state'] in PENDING or chunk.get('root_pending') or chunk.get('secret_pending')
        if not pending:
            continue
        # make apply asks for the password on any root chunk, also when only its secret step is left
        asks_sudo = chunk['state'] in PENDING or chunk.get('secret_pending')
        root = bool(chunk.get('root_pending')) or bool(asks_sudo and rollout.needs_sudo(entry))
        key = bool(chunk.get('secret_pending')) or (chunk['state'] in PENDING and entry.get('secrets', False))
        if not (root or key):
            continue  # an agent applies it: make apply CHUNK=x NOKEY=1 NOSUDO=1
        needs = ' and '.join(n for n, on in (('root password', root), ('YubiKey touch', key)) if on)
        note = []
        if entry.get('risk') == 'high':
            note.append('high risk: it asks you to type the chunk name')
        if 'reboot' in entry.get('desc', '').lower():
            note.append('needs a reboot afterwards')
        items.append({'kind': 'chunk', 'name': name, 'needs': needs, 'command': f'make apply CHUNK={name}',
                      'why': entry.get('desc', ''), 'note': '; '.join(note)})
    return items, unknown


def login_items(logins):
    items = []
    for row in logins.get('logins', []):
        if row.get('state') in LOGIN_TODO:
            items.append({'kind': 'login', 'name': row['name'], 'needs': 'browser/SSO login',
                          'command': row.get('fix', ''), 'why': row.get('detail') or f"{row.get('title', row['name'])}: {row['state']}",
                          'note': ''})
    return items


def build(state, logins, catalog, enabled, rollout):
    items, unknown = chunk_items(state, catalog, enabled, rollout)
    return {'items': items + login_items(logins), 'unknown_chunks': unknown}


def render(result):
    lines = []
    if not result['items']:
        lines.append('Nothing needs you: no pending root, YubiKey or login step.')
    for item in result['items']:
        lines.append(f"- {item['name']} ({item['needs']}): {item['command']}")
        detail = ' | '.join(x for x in (item['why'], item['note']) if x)
        if detail:
            lines.append(f'    {detail}')
    if result['unknown_chunks']:
        lines.append(f"({len(result['unknown_chunks'])} chunks have no recorded state, not listed: make state)")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--state')
    parser.add_argument('--logins')
    args = parser.parse_args(argv)
    rollout = load_rollout()
    catalog, enabled = rollout.resolve()
    state = json.loads(Path(args.state).read_text()) if args.state else live_state()
    logins = json.loads(Path(args.logins).read_text()) if args.logins else live_logins()
    result = build(state, logins, catalog, enabled, rollout)
    print(json.dumps(result, indent=2) if args.json else render(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
