#!/usr/bin/env python3
"""List only what needs the owner: a YubiKey touch, the root password, or a browser/SSO login, each with its exact command.

Everything an agent can do itself (a no-sudo apply, a pull, a gate) stays off the list. The chunk list comes from
`machine-state.py report --owner --json` (fresh no-root smoke checks for the chunks that need root or the key, plus the
capability stamps) and `rollout.py` (real chunk names, whether a chunk needs root or the key); logins come from
`logins --json`. Design: docs/owner-todo.md. A chunk is listed when a check fails or when no apply that ran its root or secret
part is current; a chunk whose `owner_checks_full` lists this platform and whose checks all pass is done.
Chunks nothing can tell are named apart.

  make owner-todo [JSON=1] [FAST=1]
  scripts/owner-todo.py [--json] [--fast] [--state FILE] [--logins FILE]   (the files stand in for the live probes, for tests)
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


def live_state(fast=False):
    mode = '--quick' if fast else '--owner'  # --quick reads the cached smoke run: instant, possibly stale
    out = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/machine-state.py'), 'report', mode, '--json'],
                         capture_output=True, text=True, timeout=900)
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
            parts.append(f"changed since the apply with {label} on {done['time'][:10]} ({done['sha'][:7]})"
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
        key_capable = bool(entry.get('secrets', False))
        if not (root_capable or key_capable):
            continue  # an agent applies it: make apply CHUNK=x NOKEY=1 NOSUDO=1
        checks = {n: c for n, c in (chunk.get('checks') or {}).items() if n not in covered}  # a listed login covers its check
        bad = [n for n, c in checks.items() if c['status'] in BAD]
        passing = not bad and checks_pass(checks)
        if rollout.checks_are_full(entry) and passing:
            continue  # the checks cover every root and key task, and they pass: done, whatever the stamp says
        root_why, key_why = chunk.get('root_why'), chunk.get('key_why')
        if passing and root_why in (None, 'shared') and key_why in (None, 'shared'):
            root_why = key_why = None  # only a file every chunk shares changed, and the chunk's own checks pass
        # make apply asks for the password on any root chunk, also when only its secret step is left
        root = root_capable and bool(root_why or key_why or bad)
        key = key_capable and bool(key_why or (bad and not root_capable))
        if not (root or key):
            if not (chunk.get('stamp') or {}).get('last_success'):
                unknown.append(name)  # never applied here, and no failing check: passing checks cannot cover the root tasks
            continue
        needs = ' and '.join(n for n, on in (('root password', root), ('YubiKey touch', key_capable and (root or key))) if on)
        note = []
        if entry.get('risk') == 'high':
            note.append('high risk: it asks you to type the chunk name')
        if 'reboot' in entry.get('desc', '').lower():
            note.append('needs a reboot afterwards')
        chunk = dict(chunk, root_why=root_why, key_why=key_why)
        items.append({'kind': 'chunk', 'name': name, 'needs': needs, 'command': f'make apply CHUNK={name}',
                      'why': entry.get('desc', ''), 'evidence': evidence_for(chunk, bad, root, key_capable and (root or key)),
                      'note': '; '.join(note)})
    return items, unknown


def login_items(logins):
    items = []
    for row in logins.get('logins', []):
        if row.get('state') in LOGIN_TODO:
            items.append({'kind': 'login', 'name': row['name'], 'needs': 'browser/SSO login',
                          'command': row.get('fix', ''), 'why': row.get('detail') or f"{row.get('title', row['name'])}: {row['state']}",
                          'note': ''})
    return items


def checks_ran(state):
    """False when chunks have checks but none returned a verdict: the smoke run failed or timed out, so the list rests on
    the apply stamps alone."""
    if state.get('smoke_failed'):
        return False
    statuses = [c['status'] for chunk in state.get('chunks', []) for c in (chunk.get('checks') or {}).values()]
    return not statuses or any(s != 'UNKNOWN' for s in statuses)


# A login and the smoke check that reports the same thing are listed once, as the login.
LOGIN_CHECKS = {'registry-redhat-machine': 'podman-machine-registry-login'}


def build(state, logins, catalog, enabled, rollout, live=True):
    logged = login_items(logins)
    items, unknown = chunk_items(state, catalog, enabled, rollout,
                                 {LOGIN_CHECKS[i['name']] for i in logged if i['name'] in LOGIN_CHECKS})
    return {'items': items + logged, 'unknown_chunks': unknown, 'checks_ran': checks_ran(state) or not live}


def render(result):
    lines = []
    if not result['items']:
        lines.append('Nothing needs you: no pending root, YubiKey or login step.')
    for item in result['items']:
        lines.append(f"- {item['name']} ({item['needs']}): {item['command']}")
        detail = ' | '.join(x for x in (item.get('evidence', ''), item['why'], item['note']) if x)
        if detail:
            lines.append(f'    {detail}')
    if not result.get('checks_ran', True):
        lines.append('WARNING: the live checks did not run (smoke failed or timed out); this list rests on the apply stamps alone.')
    if result['unknown_chunks']:
        lines.append(f"Can't tell (no apply recorded and no check that needs no root): {', '.join(result['unknown_chunks'])}."
                     ' make plan CHUNK=x shows changed=0 when one is applied.')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--fast', action='store_true', help='use the cached checks and the stamps; no live check run')
    parser.add_argument('--state')
    parser.add_argument('--logins')
    args = parser.parse_args(argv)
    rollout = load_rollout()
    catalog, enabled = rollout.resolve()
    state = json.loads(Path(args.state).read_text()) if args.state else live_state(args.fast)
    logins = json.loads(Path(args.logins).read_text()) if args.logins else live_logins()
    result = build(state, logins, catalog, enabled, rollout, live=not args.fast)
    print(json.dumps(result, indent=2) if args.json else render(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
