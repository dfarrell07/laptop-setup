#!/usr/bin/env python3
"""agent-notes: the writer and reader of the shared, signed and encrypted agent notes store (docs/agent-notes.md).

  agent-notes append --area A --id ID --event E [--ref EVENT_ID]   one JSON object on stdin; writes one note into the spool
  agent-notes read --area A [--id ID] [--since TS] [--latest] [--include-bad]   one JSON object per line on stdout
  agent-notes check                                                exit 0 ok, 1 not configured, 2 broken
  agent-notes status [--json]                                      what is configured and how much is waiting

A note is one file: a text line `agent-notes 1`, the cleartext header (JSON: version, author machine id, counter, time, area),
an ssh signature (base64, one line) and the age ciphertext of {id, event, ref, payload}. The signature (`ssh-keygen -Y sign`,
namespace `agent-notes`) covers `repo_id NUL relpath NUL header NUL ciphertext`, so a note copied to another path or area, or with
another header, is refused, and it is checked before anything is decrypted. `append` never touches the network or git: it writes
into ~/.local/state/agent-notes/spool/ and a later `sync` moves spool files into the checkout.

Files (all under HOME, nothing else is read):
  ~/.config/agent-notes/machine           this machine's opaque id (`m1`)
  ~/.config/agent-notes/identity.age      the age identity (secret key file) that decrypts notes
  ~/.config/agent-notes/signer_ed25519    the ssh key (no passphrase) that signs this machine's notes
  ~/.config/agent-notes/allowed_signers   `ID namespaces="agent-notes" ssh-ed25519 KEY` per machine
  ~/.local/share/agent-notes/repo/        the checkout; store.yml at its root (version, repo_id, age_recipient, areas, max_entry_bytes)
  ~/.local/state/agent-notes/             the spool/, the counter and its lock

Exit codes: 0 done, 2 usage or a broken setup, 3 refused by policy (nothing written), 4 not configured or spool full (nothing written).
"""
import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

NAMESPACE = 'agent-notes'
MAGIC = b'agent-notes 1\n'
VERSION = 1
CLI_CAP = 64 * 1024              # one payload on stdin
STORE_CAP = 256 * 1024           # an entry file, whatever store.yml says
SPOOL_CAP = 500 * 1024 * 1024
SKEW = 300                       # seconds `--since` looks further back
TOOL_SECONDS = 20

EVENTS = {'review': {'item', 'update', 'verify', 'answer', 'intent', 'resolve', 'drop'}, 'handoff': {'item', 'update'}}
DEFAULT_EVENTS = {'item', 'update'}
AREA = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
ITEM = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:+ -]{0,127}$')
MACHINE = re.compile(r'^[a-z0-9]{1,16}$')
EVENT_ID = re.compile(r'^[0-9a-f]{32}$')
NAME = re.compile(r'^([a-z0-9]{1,16})-(\d{8})-([0-9a-f]{12})\.note$')
SECRET = re.compile(r'(-----BEGIN [A-Z ]*PRIVATE KEY-----|AGE-SECRET-KEY-|\bgh[pousr]_[A-Za-z0-9]{20,}|\bAKIA[0-9A-Z]{16}\b'
                    r'|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bsk-[A-Za-z0-9]{20,}|\bglpat-[A-Za-z0-9_-]{20,}'
                    r'|(?i:password|token|secret)\s*[:=]\s*\S{8,})')


class Refused(Exception):
    """Policy refusal: nothing is written (exit 3)."""


class NotConfigured(Exception):
    """The store is not set up here, or the spool is full: nothing is written (exit 4)."""


class Broken(Exception):
    """A setup that is there but does not work (exit 2)."""


def home():
    return Path(os.environ.get('HOME') or str(Path.home()))


def paths():
    h = home()
    return {'config': h / '.config/agent-notes', 'repo': h / '.local/share/agent-notes/repo',
            'state': h / '.local/state/agent-notes', 'spool': h / '.local/state/agent-notes/spool'}


def run(cmd, data=b'', env=None):
    try:
        done = subprocess.run(cmd, input=data, capture_output=True, timeout=TOOL_SECONDS, env=env)
    except FileNotFoundError:
        raise Broken(f'{cmd[0]} is not installed')
    except subprocess.TimeoutExpired:
        raise Broken(f'{cmd[0]} did not finish in {TOOL_SECONDS} s')
    return done


def parse_store(text):
    """The few flat keys of store.yml: `key: value` lines, and `areas` as `[a, b]` or `- a` lines."""
    out, key = {}, None
    for raw in text.splitlines():
        line = raw.split(' #')[0].rstrip()
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        item = re.match(r'^\s+-\s+(.*)$', line)
        if item and key:
            out.setdefault(key, []).append(item.group(1).strip().strip('"\''))
            continue
        pair = re.match(r'^([A-Za-z_][A-Za-z0-9_]*):\s*(.*)$', line)
        if not pair:
            raise Broken(f'store.yml: cannot read the line {raw[:60]!r}')
        key, value = pair.group(1), pair.group(2).strip()
        if value.startswith('[') and value.endswith(']'):
            out[key] = [v.strip().strip('"\'') for v in value[1:-1].split(',') if v.strip()]
        elif value:
            out[key] = value.strip('"\'')
        else:
            out[key] = []
    return out


def load_store(p):
    """store.yml from the checkout, else the copy in the config directory; None when neither exists."""
    for where in (p['repo'] / 'store.yml', p['config'] / 'store.yml'):
        if where.is_file():
            store = parse_store(where.read_text(encoding='utf-8', errors='replace'))
            break
    else:
        return None
    if str(store.get('version')) != str(VERSION):
        raise Broken(f"store.yml: version {store.get('version')!r} is not supported (this tool reads version {VERSION})")
    for need in ('repo_id', 'age_recipient'):
        if not isinstance(store.get(need), str) or not store[need] or '\n' in store[need] or '\0' in store[need]:
            raise Broken(f'store.yml: {need} is missing')
    if not isinstance(store.get('areas'), list) or not store['areas']:
        raise Broken('store.yml: areas is missing')
    try:
        store['max_entry_bytes'] = min(int(store.get('max_entry_bytes', STORE_CAP)), STORE_CAP)
    except ValueError:
        raise Broken('store.yml: max_entry_bytes is not a number')
    return store


def machine_id(p):
    f = p['config'] / 'machine'
    if not f.is_file():
        return None
    mid = f.read_text().strip()
    if not MACHINE.match(mid):
        raise Broken('machine: the id must be 1-16 characters of a-z and 0-9')
    return mid


def need_setup(p, signing=True):
    """(store, machine id), or NotConfigured when this machine has no store; Broken for a half-made one."""
    mid = machine_id(p)
    store = load_store(p)
    if mid is None or store is None:
        raise NotConfigured('agent-notes is not set up here (needs ~/.config/agent-notes/machine and a store.yml)')
    for name in (('signer_ed25519', 'allowed_signers') if signing else ('allowed_signers', 'identity.age')):
        if not (p['config'] / name).is_file():
            raise Broken(f'{name} is missing in {p["config"]}')
    return store, mid


def month(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m')


def signed_bytes(repo_id, relpath, header, ciphertext):
    return b'\0'.join([repo_id.encode(), relpath.encode(), header, ciphertext])


def sign(p, data):
    key = p['config'] / 'signer_ed25519'
    done = run(['ssh-keygen', '-q', '-Y', 'sign', '-f', str(key), '-n', NAMESPACE], data)
    if done.returncode != 0 or b'BEGIN SSH SIGNATURE' not in done.stdout:
        raise Broken('ssh-keygen could not sign: ' + done.stderr.decode(errors='replace').strip()[:200])
    return base64.b64encode(done.stdout).decode()


def verify(p, author, sig_b64, data):
    try:
        sig = base64.b64decode(sig_b64, validate=True)
    except ValueError:
        return False
    with tempfile.TemporaryDirectory(prefix='agent-notes-') as tmp:
        sigfile = Path(tmp) / 'sig'
        sigfile.write_bytes(sig)
        done = run(['ssh-keygen', '-Y', 'verify', '-f', str(p['config'] / 'allowed_signers'), '-I', author,
                    '-n', NAMESPACE, '-s', str(sigfile)], data)
    return done.returncode == 0


def encrypt(recipient, data):
    done = run(['age', '-r', recipient], data)
    if done.returncode != 0:
        raise Broken('age could not encrypt: ' + done.stderr.decode(errors='replace').strip()[:200])
    return done.stdout


def decrypt(p, data):
    done = run(['age', '-d', '-i', str(p['config'] / 'identity.age')], data)
    return done.stdout if done.returncode == 0 else None


def entry_files(root, area):
    """Regular `.note` files under root/area, never following links."""
    top = root / area
    if not top.is_dir() or top.is_symlink():
        return
    for dirpath, dirs, files in os.walk(top, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not (Path(dirpath) / d).is_symlink())
        for name in sorted(files):
            f = Path(dirpath) / name
            if name.endswith('.note') and f.is_file() and not f.is_symlink():
                yield f


def last_counter(p, mid):
    best = 0
    for root in (p['repo'], p['spool']):
        if not root.is_dir():
            continue
        for dirpath, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if d != '.git' and not (Path(dirpath) / d).is_symlink()]
            for name in files:
                m = NAME.match(name)
                if m and m.group(1) == mid:
                    best = max(best, int(m.group(2)))
    return best


def spool_bytes(spool):
    total = 0
    for dirpath, _dirs, files in os.walk(spool):
        for name in files:
            try:
                total += (Path(dirpath) / name).lstat().st_size
            except OSError:
                pass
    return total


def check_payload(area, item_id, event, ref, raw, store):
    if area not in store['areas'] or not AREA.match(area):
        raise Refused(f'unknown area {area!r}')
    if event not in EVENTS.get(area, DEFAULT_EVENTS):
        raise Refused(f'event {event!r} is not allowed in area {area!r}')
    if not ITEM.match(item_id):
        raise Refused('the id must be 1-128 characters of letters, digits and . _ : + space -')
    if ref is not None and not EVENT_ID.match(ref):
        raise Refused('--ref must be an event id (32 hex characters)')
    if len(raw) > CLI_CAP:
        raise Refused(f'the payload is over {CLI_CAP} bytes')
    try:
        text = raw.decode('utf-8')
        payload = json.loads(text)
    except ValueError:
        raise Refused('the payload is not UTF-8 JSON')
    if not isinstance(payload, dict):
        raise Refused('the payload must be one JSON object')
    if '\0' in text or '\\u0000' in text.lower():
        raise Refused('the payload holds a NUL character')
    if SECRET.search(text) or SECRET.search(item_id):
        raise Refused('the payload looks like it holds a secret')
    return payload


def append(area, item_id, event, ref, raw):
    p = paths()
    store, mid = need_setup(p)
    payload = check_payload(area, item_id, event, ref, raw, store)
    inner = json.dumps({'id': item_id, 'event': event, 'ref': ref, 'payload': payload}, sort_keys=True,
                       separators=(',', ':'), ensure_ascii=False).encode()
    p['state'].mkdir(mode=0o700, parents=True, exist_ok=True)
    p['spool'].mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(p['state'] / 'lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        counter_file = p['state'] / 'counter'
        try:
            seen = int(counter_file.read_text().strip() or 0)
        except (OSError, ValueError):
            seen = 0
        counter = max(seen, last_counter(p, mid)) + 1
        ts = int(time.time())
        header = json.dumps({'v': VERSION, 'author': mid, 'counter': counter, 'ts': ts, 'area': area}, sort_keys=True,
                            separators=(',', ':')).encode()
        ciphertext = encrypt(store['age_recipient'], inner)
        event_id = hashlib.sha256(header + b'\0' + ciphertext).hexdigest()[:32]
        relpath = f'{area}/{month(ts)}/{mid}-{counter:08d}-{event_id[:12]}.note'
        sig = sign(p, signed_bytes(store['repo_id'], relpath, header, ciphertext))
        blob = MAGIC + header + b'\n' + sig.encode() + b'\n' + ciphertext
        if len(blob) > store['max_entry_bytes']:
            raise Refused(f'the note would be over {store["max_entry_bytes"]} bytes')
        if spool_bytes(p['spool']) + len(blob) > SPOOL_CAP:
            raise NotConfigured(f'the spool is over {SPOOL_CAP // (1024 * 1024)} MB: run sync or free it')
        dest = p['spool'] / relpath
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = dest.with_name('.' + dest.name + '.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(blob)
                out.flush()
                os.fsync(out.fileno())
            os.rename(tmp, dest)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        tmp_counter = counter_file.with_name('counter.tmp')
        tmp_counter.write_text(f'{counter}\n')
        os.rename(tmp_counter, counter_file)
    return event_id


def parse_note(blob):
    """(header dict, header bytes, signature text, ciphertext) or None for a file that is not a note."""
    if not blob.startswith(MAGIC):
        return None
    rest = blob[len(MAGIC):]
    parts = rest.split(b'\n', 2)
    if len(parts) != 3:
        return None
    header_bytes, sig, ciphertext = parts
    try:
        header = json.loads(header_bytes)
        sig_text = sig.decode('ascii')
    except ValueError:
        return None
    ok = (isinstance(header, dict) and header.get('v') == VERSION and isinstance(header.get('author'), str)
          and MACHINE.match(header['author']) and isinstance(header.get('counter'), int) and isinstance(header.get('ts'), int)
          and isinstance(header.get('area'), str) and AREA.match(header['area']))
    return (header, header_bytes, sig_text, ciphertext) if ok else None


def read_notes(area, item_id=None, since=None, latest=False, include_bad=False, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    p = paths()
    store, _mid = need_setup(p, signing=False)
    if area not in store['areas']:
        raise Refused(f'unknown area {area!r}')
    cap = store['max_entry_bytes'] + 4096
    seen, records, bad, unreadable = set(), [], 0, 0
    for root in (p['repo'], p['spool']):
        for f in entry_files(root, area):
            relpath = f.relative_to(root).as_posix()
            try:
                with open(f, 'rb') as fh:
                    blob = fh.read(cap + 1)
            except OSError:
                unreadable += 1
                continue
            parsed = parse_note(blob) if len(blob) <= cap else None
            if parsed is None:
                unreadable += 1
                continue
            header, header_bytes, sig, ciphertext = parsed
            event_id = hashlib.sha256(header_bytes + b'\0' + ciphertext).hexdigest()[:32]
            if event_id in seen:
                continue
            name = NAME.match(f.name)
            placed = (name and header['area'] == area and relpath.split('/')[0] == area and name.group(1) == header['author']
                      and int(name.group(2)) == header['counter'] and name.group(3) == event_id[:12]
                      and relpath.split('/')[1] == month(header['ts']))
            good = bool(placed) and verify(p, header['author'], sig, signed_bytes(store['repo_id'], relpath, header_bytes, ciphertext))
            base = {'event_id': event_id, 'author': header['author'], 'counter': header['counter'], 'ts': header['ts'], 'area': area}
            if not good:
                bad += 1
                if include_bad:
                    records.append(dict(base, sig='bad'))
                continue
            plain = decrypt(p, ciphertext)
            try:
                inner = json.loads(plain) if plain is not None else None
            except ValueError:
                inner = None
            if not isinstance(inner, dict) or not isinstance(inner.get('id'), str):
                unreadable += 1
                continue
            seen.add(event_id)
            records.append(dict(base, id=inner['id'], event=inner.get('event'), ref=inner.get('ref'),
                                payload=inner.get('payload'), sig='ok'))
    records.sort(key=lambda r: (r['ts'], r['author'], r['counter']))
    flag_gaps([r for r in records if r['sig'] == 'ok'], err)
    if item_id is not None:
        records = [r for r in records if r.get('id') == item_id]
    if since is not None:
        records = [r for r in records if r['ts'] >= since - SKEW]
    if latest:
        newest = {}
        for r in records:
            if r['sig'] == 'ok':
                newest[r['id']] = r
        records = list(newest.values())
    for r in records:
        out.write(json.dumps(r, sort_keys=True, ensure_ascii=False) + '\n')
    if bad:
        err.write(f'agent-notes: {bad} note(s) in {area} failed verification and were {"shown" if include_bad else "left out"}\n')
    if unreadable:
        err.write(f'agent-notes: {unreadable} file(s) in {area} were not readable notes and were skipped\n')


def flag_gaps(records, err):
    by_author = {}
    for r in records:
        by_author.setdefault(r['author'], []).append(r['counter'])
    for author, counters in sorted(by_author.items()):
        ordered = sorted(counters)
        dup = len(ordered) != len(set(ordered))
        missing = [n for n in range(ordered[0], ordered[-1] + 1) if n not in set(ordered)] if len(ordered) > 1 else []
        if missing or dup:
            err.write(f'agent-notes: author {author}: {"duplicate counters, " if dup else ""}'
                      f'{len(missing)} counter(s) missing between {ordered[0]} and {ordered[-1]}\n')


def check():
    """(exit code, lines): 0 works, 1 not set up, 2 set up but broken; proves the keys with a signed and encrypted probe."""
    p = paths()
    try:
        mid = machine_id(p)
        store = load_store(p)
        if mid is None and store is None and not p['config'].exists():
            return 1, ['not configured: no ~/.config/agent-notes']
        if mid is None or store is None:
            return 1, ['not configured: needs ~/.config/agent-notes/machine and a store.yml']
        for name in ('signer_ed25519', 'allowed_signers', 'identity.age'):
            if not (p['config'] / name).is_file():
                return 2, [f'broken: {name} is missing in {p["config"]}']
        if (p['config'] / 'signer_ed25519').stat().st_mode & 0o077:
            return 2, ['broken: signer_ed25519 must not be readable by others (chmod 600)']
        probe = b'agent-notes check probe'
        sig = sign(p, signed_bytes(store['repo_id'], 'check/probe', b'{}', probe))
        if not verify(p, mid, sig, signed_bytes(store['repo_id'], 'check/probe', b'{}', probe)):
            return 2, [f'broken: allowed_signers does not hold a key for {mid} that verifies this machine\'s signatures']
        if verify(p, mid, sig, signed_bytes(store['repo_id'], 'check/other', b'{}', probe)):
            return 2, ['broken: a signature still verified for another path']
        if decrypt(p, encrypt(store['age_recipient'], probe)) != probe:
            return 2, ['broken: identity.age does not decrypt what store.yml age_recipient encrypts']
        if not p['repo'].is_dir():
            return 0, [f'ok (machine {mid}; no checkout yet, notes wait in the spool)']
        return 0, [f'ok (machine {mid})']
    except Broken as e:
        return 2, [f'broken: {e}']


def status():
    p = paths()
    info = {'configured': False, 'machine': None, 'checkout': p['repo'].is_dir(), 'spooled': 0, 'spool_bytes': 0, 'notes': 0}
    try:
        info['machine'] = machine_id(p)
        info['configured'] = info['machine'] is not None and load_store(p) is not None
    except Broken as e:
        info['problem'] = str(e)
    if p['spool'].is_dir():
        files = [f for f in p['spool'].rglob('*.note') if f.is_file() and not f.is_symlink()]
        info['spooled'] = len(files)
        info['spool_bytes'] = sum(f.lstat().st_size for f in files)
    if p['repo'].is_dir():
        info['notes'] = sum(1 for d in p['repo'].iterdir() if d.is_dir() and d.name != '.git'
                            for _ in entry_files(p['repo'], d.name))
    return info


def main(argv=None):
    ap = argparse.ArgumentParser(prog='agent-notes', description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('append')
    a.add_argument('--area', required=True)
    a.add_argument('--id', required=True)
    a.add_argument('--event', required=True)
    a.add_argument('--ref')
    r = sub.add_parser('read')
    r.add_argument('--area', required=True)
    r.add_argument('--id')
    r.add_argument('--since', type=int)
    r.add_argument('--latest', action='store_true')
    r.add_argument('--include-bad', action='store_true')
    r.add_argument('--json', action='store_true')
    sub.add_parser('check')
    s = sub.add_parser('status')
    s.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)
    try:
        if args.cmd == 'append':
            print(append(args.area, args.id, args.event, args.ref, sys.stdin.buffer.read(CLI_CAP + 1)))
        elif args.cmd == 'read':
            read_notes(args.area, args.id, args.since, args.latest, args.include_bad)
        elif args.cmd == 'check':
            code, lines = check()
            print('\n'.join(lines))
            return code
        else:
            info = status()
            if args.json:
                print(json.dumps(info, sort_keys=True))
            else:
                print(f'configured: {"yes" if info["configured"] else "no"}, machine {info["machine"] or "-"}, '
                      f'{info["notes"]} note(s) in the checkout, {info["spooled"]} waiting in the spool ({info["spool_bytes"]} bytes)')
                if info.get('problem'):
                    print('problem: ' + info['problem'])
    except Refused as e:
        print(f'agent-notes: refused: {e}', file=sys.stderr)
        return 3
    except NotConfigured as e:
        print(f'agent-notes: {e}', file=sys.stderr)
        return 4
    except Broken as e:
        print(f'agent-notes: broken: {e}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
