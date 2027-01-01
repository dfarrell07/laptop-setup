#!/usr/bin/env python3
"""agent-notes: the writer and reader of the shared, signed and encrypted agent notes store (docs/agent-notes.md).

  agent-notes append --area A --id ID --event E   one JSON object on stdin; writes one note into the spool
  agent-notes read --area A [--id ID] [--since TS] [--latest]   one JSON object per line on stdout
  agent-notes restore --area memory                               stage the latest files in a private directory
  agent-notes check                                                exit 0 ok, 1 not configured, 2 broken
  agent-notes status [--json]                                      what is configured and how much is waiting
  agent-notes sync [--quick]                                       spool -> checkout -> remote; exit 0, 5 remote unreachable

A note is one file: a text line `agent-notes 1`, the cleartext header (JSON: version, author machine id, counter, time, area),
an ssh signature (base64, one line) and the age ciphertext of {id, event, payload}. The signature (`ssh-keygen -Y sign`,
namespace `agent-notes`) covers `repo_id NUL relpath NUL header NUL ciphertext`, so a note copied to another path or area, or with
another header, is refused, and it is checked before anything is decrypted. `append` never touches the network or git: it writes
into ~/.local/state/agent-notes/spool/ and a later `sync` moves spool files into the checkout.

Files (all under HOME, nothing else is read):
  ~/.config/agent-notes/machine           this machine's opaque id (`m1`)
  ~/.config/agent-notes/identity.age      the age identity (secret key file) that decrypts notes
  ~/.config/agent-notes/signer_ed25519    the store's ssh signing key (no passphrase), the same on every machine
  ~/.config/agent-notes/allowed_signers   one line: `store namespaces="agent-notes" ssh-ed25519 KEY`, its public half
  ~/.local/share/agent-notes/repo/        the checkout; store.yml at its root (version, repo_id, age_recipient, areas, max_entry_bytes)
  ~/.local/state/agent-notes/             the spool/, the counter and its lock

Exit codes: 0 done, 5 (sync) the remote was not reached and the notes wait in the checkout, 2 usage or a broken setup, 3 refused by policy (nothing written), 4 not configured or spool full (nothing written). `check` alone answers 0 ok, 1 not configured, 2 broken.
"""
import argparse
import atexit
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import itertools
import json
import os
import random
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

NAMESPACE = 'agent-notes'
PRINCIPAL = 'store'
SIGNER_LINE = re.compile(PRINCIPAL + r' namespaces="agent-notes" ssh-ed25519 [A-Za-z0-9+/=]+(?: \S.*)?')
MAGIC = b'agent-notes 1\n'
VERSION = 1
CLI_CAP = 64 * 1024              # one payload on stdin
STORE_CAP = 256 * 1024           # an entry file, whatever store.yml says
SPOOL_CAP = 500 * 1024 * 1024
MAX_COUNTER = 99999999
MAX_TS = 4102444800            # 2100-01-01
SKEW = 300                       # seconds `--since` looks further back
TOOL_SECONDS = 20

EVENTS = {'review': {'item', 'update', 'verify', 'answer', 'intent', 'resolve', 'drop'}, 'handoff': {'item', 'update'}}
DEFAULT_EVENTS = {'item', 'update'}
AREA = re.compile(r'[a-z][a-z0-9_-]{0,31}')
ITEM = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:+ -]{0,127}')
MACHINE = re.compile(r'[a-z0-9]{1,16}')
RECIPIENT = re.compile(r'age1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}')
MONTH = re.compile(r'\d{4}-(0[1-9]|1[0-2])')
SENSITIVE_KEY = re.compile(
    r'(?i)(^|[_-])(pass(word|wd)?|token|secret|api[_-]?key|private[_-]?key|credentials?)($|[_-])')
CAMEL = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')  # accessToken -> access_Token, AWSSecretKey -> AWS_Secret_Key
NAME = re.compile(r'([a-z0-9]{1,16})-(\d{8})-([0-9a-f]{12})\.note')
SECRET = re.compile(r'(-----BEGIN [A-Z ]*PRIVATE KEY-----|AGE-SECRET-KEY-|\bgh[pousr]_[A-Za-z0-9]{20,}|\bAKIA[0-9A-Z]{16}\b'
                    r'|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bxapp-\d-[A-Za-z0-9-]{10,}|\bsk-(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{20,}|\bsk-[A-Za-z0-9]{20,}|\bglpat-[A-Za-z0-9_-]{20,}'
                    r'|\bgithub_pat_[A-Za-z0-9_]{20,}|\b(?i:bearer)\s+(?:(?=[A-Za-z0-9._~+=-]*\d)[A-Za-z0-9._~+=-]{20,}|(?=[A-Za-z0-9+/=_-]*\d)[A-Za-z0-9+/=_-]{20,}(?!\.?[A-Za-z0-9_~+/=-]))'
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


def tidy(raw, limit=200):
    """Tool output for a message: printable characters only, so a hostile file cannot inject terminal codes."""
    text = raw.decode(errors='replace') if isinstance(raw, bytes) else str(raw)
    return ''.join(c if c.isprintable() else '?' for c in text.strip())[:limit]


def run(cmd, data=b''):
    """A tool with its own session (no controlling terminal to prompt on) and no askpass."""
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(home()), 'SSH_ASKPASS_REQUIRE': 'never', 'LC_ALL': 'C'}
    try:
        done = subprocess.run(cmd, input=data, capture_output=True, timeout=TOOL_SECONDS, env=env, start_new_session=True)
    except FileNotFoundError:
        raise Broken(f'{cmd[0]} is not installed')
    except subprocess.TimeoutExpired:
        raise Broken(f'{cmd[0]} did not finish in {TOOL_SECONDS} s')
    return done


def parse_store(text):
    """The few flat keys of store.yml: `key: value` lines, and `areas` as `[a, b]` or `- a` lines."""
    out, key = {}, None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split(' #')[0].rstrip()
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        item = re.match(r'^\s+-\s+(.*)$', line)
        if item and key:
            if not isinstance(out.setdefault(key, []), list):
                raise Broken(f'store.yml: line {number} continues a list after a single value')
            out[key].append(item.group(1).strip().strip('"\''))
            continue
        pair = re.match(r'^([A-Za-z_][A-Za-z0-9_]*):\s*(.*)$', line)
        if not pair:
            raise Broken(f'store.yml: cannot read line {number}')
        key, value = pair.group(1), pair.group(2).strip()
        if value.startswith('[') and value.endswith(']'):
            out[key] = [v.strip().strip('"\'') for v in value[1:-1].split(',') if v.strip()]
        elif value:
            out[key] = value.strip('"\'')
        else:
            out[key] = []
    return out


def plain_file(path):
    """True for a regular file that is not a link (a link in the checkout could point at any file this user can read)."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def read_small(path, limit=65536):
    """A small config file's text, never more than `limit` bytes; links and special files are refused."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Broken(f'{path.name} cannot be opened as a plain file')
    with os.fdopen(fd, 'rb') as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise Broken(f'{path.name} is not a plain file')
        raw = fh.read(limit + 1)
    if len(raw) > limit:
        raise Broken(f'{path.name} is over {limit} bytes')
    return raw.decode('utf-8', errors='replace')


def load_store(p):
    """store.yml, checked: from the checkout (then ~/.config/agent-notes/pins.yml must hold the same repo_id and
    age_recipient, since the checkout is what a repository writer controls) or else the copy in the config directory;
    None when neither exists."""
    pins = None
    if plain_file(p['config'] / 'pins.yml'):
        pins = parse_store(read_small(p['config'] / 'pins.yml'))
    from_checkout = os.path.lexists(p['repo'] / 'store.yml')
    where = p['repo'] / 'store.yml' if from_checkout else p['config'] / 'store.yml'
    if not os.path.lexists(where):
        return None
    store = parse_store(read_small(where))
    if str(store.get('version')) != str(VERSION):
        raise Broken(f'store.yml: version is not supported (this tool reads version {VERSION})')
    for need in ('repo_id', 'age_recipient'):
        if not isinstance(store.get(need), str) or not store[need] or len(store[need]) > 200 or not store[need].isprintable():
            raise Broken(f'store.yml: {need} is missing or malformed')
    if not RECIPIENT.fullmatch(store['age_recipient']):
        raise Broken('store.yml: age_recipient must be a native age1... public key')
    if from_checkout and pins is None:
        raise Broken('pins.yml is missing in ~/.config/agent-notes: it must hold the repo_id and age_recipient this machine trusts')
    for need in ('repo_id', 'age_recipient'):
        if pins is not None and pins.get(need) != store[need]:
            raise Broken(f'store.yml: {need} differs from the one pinned in pins.yml (the checkout was changed?)')
    areas = store.get('areas')
    if not isinstance(areas, list) or not areas or not all(isinstance(a, str) and AREA.fullmatch(a) for a in areas):
        raise Broken('store.yml: areas must be a list of lowercase names')
    cap = store.get('max_entry_bytes', str(STORE_CAP))
    if not isinstance(cap, str) or not re.fullmatch(r'[0-9]{1,9}', cap) or not 1 <= int(cap) <= STORE_CAP:
        raise Broken(f'store.yml: max_entry_bytes must be a whole number from 1 to {STORE_CAP}')
    store['max_entry_bytes'] = int(cap)
    return store


def check_signers(p):
    """allowed_signers holds the store's one signing key, the same on every machine: a note's author is a label (which machine
    wrote it), and the signature says that someone holding the store's key did."""
    lines = [x for x in (raw.strip() for raw in read_small(p['config'] / 'allowed_signers').splitlines()) if x and x[0] != '#']
    if len(lines) != 1 or not SIGNER_LINE.fullmatch(lines[0]):
        raise Broken(f'allowed_signers: must be exactly one line, `{PRINCIPAL} namespaces="agent-notes" ssh-ed25519 KEY`')


def machine_id(p):
    f = p['config'] / 'machine'
    if not f.is_file():
        return None
    mid = read_small(f).strip()
    if not MACHINE.fullmatch(mid):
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
        raise Broken('ssh-keygen could not sign: ' + tidy(done.stderr))
    return base64.b64encode(done.stdout).decode()


VERIFIED_CAP = 50000
_verified = {}      # state dir -> {key: bool}, loaded once per process
_verified_dirty = set()


def load_verified(path):
    """The saved results, or {} when the file is missing, not JSON, or not ours alone: the cache decides what `read` calls
    verified, so only a regular file the user owns, in a folder the user owns, that nobody else can write, is believed."""
    try:
        for check in (path.parent, path):
            st = os.lstat(check)
            if st.st_uid != os.geteuid() or st.st_mode & 0o022:
                return {}
        data = json.loads(read_small(path, 8 << 20))
    except (Broken, ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def verify_cache(p):
    path = p['state'] / 'verified.json'
    if path not in _verified:
        _verified[path] = load_verified(path)
    return path, _verified[path]


def flush_verified():
    for path in list(_verified_dirty):
        cache = _verified[path]
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            merged = load_verified(path)       # another process may have saved results since this one started
            merged.update(cache)
            if len(merged) > VERIFIED_CAP:      # keep the newest half (insertion order), never everything
                merged = dict(list(merged.items())[-(VERIFIED_CAP // 2):])
            fd, tmp = tempfile.mkstemp(prefix='verified.json.', suffix='.tmp', dir=str(path.parent))
            try:
                with os.fdopen(fd, 'w') as out:
                    out.write(json.dumps(merged))
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            pass
    _verified_dirty.clear()


atexit.register(flush_verified)


VERIFY_RUNS = 0     # ssh-keygen verify runs in this process (cache hits do not count)
# ssh-keygen's own verdict on a signature (a wrong key, namespace, hash name, text or data): exit 255 (or 1) and this line. What else
# it prints can be chosen by whoever forged the signature, so a "no" is believed only when a known-good signature still
# verifies right after it (the tool is healthy), never from words in its output.
DEFINITE_NO = re.compile(rb'Could not verify signature')
CONTROL_KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIM73Bt8dhk0485gXt7J4S9R+/VZxe7gbC6Urer7uIEXM'
CONTROL_DATA = b'agent-notes tool check'
CONTROL_SIG = 'LS0tLS1CRUdJTiBTU0ggU0lHTkFUVVJFLS0tLS0KVTFOSVUwbEhBQUFBQVFBQUFETUFBQUFMYzNOb0xXVmtNalUxTVRrQUFBQWd6dmNHM3gyR1RUanptQmUzc25oTDFINzlWbgpGN3VCc0xwU3Q2dnU0Z1Jjd0FBQUFMWVdkbGJuUXRibTkwWlhNQUFBQUFBQUFBQm5Ob1lUVXhNZ0FBQUZNQUFBQUxjM05vCkxXVmtNalUxTVRrQUFBQkEvV3dIUi9YTjdGUGtBcnBkN0xXam5MSk4xZU1TVEFZelZHdUoyUE9YNUk1VVB2UHpvbTVIVVAKa2UrcEhjeCtBeTlZTklrRWpRbjNEYXhWV29SN0hwQ0E9PQotLS0tLUVORCBTU0ggU0lHTkFUVVJFLS0tLS0K'


def tool_is_healthy():
    """True when ssh-keygen verifies a fixed, known-good signature just now (a throwaway key made only for this check)."""
    with tempfile.TemporaryDirectory(prefix='agent-notes-') as tmp:
        sigfile = Path(tmp) / 'sig'
        sigfile.write_bytes(base64.b64decode(CONTROL_SIG))
        signfile = Path(tmp) / 'allowed_signers'
        signfile.write_text('%s %s\n' % (PRINCIPAL, CONTROL_KEY))
        done = run(['ssh-keygen', '-Y', 'verify', '-f', str(signfile), '-I', PRINCIPAL, '-n', NAMESPACE, '-s', str(sigfile)],
                   CONTROL_DATA)
    return done.returncode == 0


def verify(p, sig_b64, data, cached=True, strict=False):
    """One `ssh-keygen -Y verify` run. Results are remembered by a hash of the signer file, signature and data, so a pile of
    planted notes with well-formed names costs one run each, ever, not one per read. The run uses a copy of the exact signer
    bytes the hash covers. A "no" is remembered only when ssh-keygen says the signature is wrong and a known-good signature still
    verifies right after (so no tool failure, and no forged wording, is taken for a verdict);
    with `strict` a tool failure raises Broken instead of answering no."""
    global VERIFY_RUNS
    try:
        sig = base64.b64decode(sig_b64, validate=True)
    except ValueError:
        return False
    try:
        signers = (p['config'] / 'allowed_signers').read_bytes()
    except OSError:
        signers = b''
    key = None
    if cached:
        key = hashlib.sha256(b'%d:%d:%d:' % (len(signers), len(sig), len(data)) + signers + sig + data).hexdigest()
        path, cache = verify_cache(p)
        if key in cache:
            return cache[key] is True
    with tempfile.TemporaryDirectory(prefix='agent-notes-') as tmp:
        sigfile = Path(tmp) / 'sig'
        sigfile.write_bytes(sig)
        signfile = Path(tmp) / 'allowed_signers'
        signfile.write_bytes(signers)
        VERIFY_RUNS += 1
        done = run(['ssh-keygen', '-Y', 'verify', '-f', str(signfile), '-I', PRINCIPAL,
                    '-n', NAMESPACE, '-s', str(sigfile)], data)
    good = done.returncode == 0
    said = done.stdout + b'\n' + done.stderr     # ssh-keygen puts its verdict line on stdout and the reason on stderr
    definite = good or (done.returncode in (1, 255) and DEFINITE_NO.search(said) is not None and tool_is_healthy())
    if strict and not definite:
        raise Broken('ssh-keygen gave no clear answer on a signature: ' + tidy(said))
    if key is not None and definite:
        cache[key] = good
        _verified_dirty.add(path)
    return good


def encrypt(recipient, data):
    done = run(['age', '-r', recipient], data)
    if done.returncode != 0:
        raise Broken('age could not encrypt: ' + tidy(done.stderr))
    return done.stdout


def decrypt(p, data):
    done = run(['age', '-d', '-i', str(p['config'] / 'identity.age')], data)
    return done.stdout if done.returncode == 0 else None


def month_dirs(top, strict=False, on_error=None):
    """The `YYYY-MM` directories of an area directory, never following links."""
    try:
        try:
            listing = os.scandir(top)
        except FileNotFoundError:
            return []
        with listing as it:
            return sorted(e.name for e in it if MONTH.fullmatch(e.name) and e.is_dir(follow_symlinks=False))
    except OSError as e:
        if strict:
            raise
        if on_error is not None:
            on_error(e)
        return []


def entry_files(root, area, newest=None, strict=False, on_error=None):
    """`.note` files at exactly root/area/YYYY-MM/NAME.note, never following links (`newest`: only that many latest months)."""
    top = root / area
    if top.is_symlink():
        return
    months = month_dirs(top, strict=strict, on_error=on_error)
    for m in (months if newest is None else months[-newest:]):
        try:
            with os.scandir(top / m) as it:
                names = sorted(e.name for e in it if NAME.fullmatch(e.name) and e.is_file(follow_symlinks=False))
        except OSError as e:
            if strict:
                raise
            if on_error is not None:
                on_error(e)
            continue
        for name in names:
            yield top / m / name


RECOVERY_VERIFIES = 500     # ssh-keygen runs one counter recovery may spend; past it the answer is unknown, not low


def last_counter(p, mid, area, store):
    try:
        return recover_counter(p, mid, area, store)
    except OSError as e:
        raise Broken(f'counter recovery for {area}: {tidy(str(e))}') from None


def recover_counter(p, mid, area, store):
    """The highest counter this machine used in `area`. The counter file counts when it holds a plain number and no note of
    ours in the spool or checkout is numbered above it. Otherwise use the highest counter in this machine's notes
    whose signature verifies, so a planted filename cannot set the counter."""
    value = None
    try:
        text = (p['state'] / f'counter-{area}').read_text().strip()
        if re.fullmatch(r'[0-9]{1,8}', text):
            value = int(text)
    except (FileNotFoundError, ValueError):
        pass
    # names only, every month folder: a planted far-future folder must not hide a newer note of ours in an older month
    if value is not None and not any(
            int(NAME.fullmatch(f.name).group(2)) > value
            for root in (p['spool'], p['repo']) for f in entry_files(root, area, strict=True)
            if NAME.fullmatch(f.name).group(1) == mid):
        return value
    best = value or 0
    check_signers(p)
    runs_at_start = VERIFY_RUNS
    for root in (p['spool'], p['repo']):
        # newest first: once one note verifies, every older name fails the `<= best` test and costs no ssh-keygen run
        for f in sorted(entry_files(root, area, strict=True), key=lambda f: int(NAME.fullmatch(f.name).group(2)), reverse=True):
            m = NAME.fullmatch(f.name)
            if m.group(1) != mid or int(m.group(2)) <= best:
                continue
            blob = read_file(f, store['max_entry_bytes'])
            parsed = parse_note(blob) if blob is not None and len(blob) <= store['max_entry_bytes'] else None
            if parsed is None:
                continue
            header, header_bytes, sig, ciphertext = parsed
            relpath = f.relative_to(root).as_posix()
            if header['author'] == mid and header['area'] == area and header['counter'] == int(m.group(2)):
                if VERIFY_RUNS - runs_at_start >= RECOVERY_VERIFIES:
                    raise Broken(f'counter recovery for {area}: more than {RECOVERY_VERIFIES} notes of this machine need checking '
                                 '(the results are saved; run it again), or the counter file is lost')
                if verify(p, sig, signed_bytes(store['repo_id'], relpath, header_bytes, ciphertext), strict=True):
                    best = int(m.group(2))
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


def strings_in(value, depth=0):
    """Every string value in a decoded JSON value, at any depth (key names are scanned on their own)."""
    if depth > 20:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for v in value:
            yield from strings_in(v, depth + 1)
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings_in(v, depth + 1)


def too_deep(value, depth=0):
    """A decoded JSON value nested more than 20 levels (the limit secret_in and controls_in stop at)."""
    if depth > 20:
        return True
    if isinstance(value, list):
        return any(too_deep(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return any(too_deep(v, depth + 1) for v in value.values())
    return False


def secret_in(value, depth=0):
    """A decoded JSON value that holds something secret-looking, or a string under a secret-sounding key."""
    if depth > 20:
        return True
    if isinstance(value, str):
        return bool(SECRET.search(value))
    if isinstance(value, list):
        return any(secret_in(v, depth + 1) for v in value)
    if isinstance(value, dict):
        for k, v in value.items():
            if SECRET.search(k) or secret_in(k, depth + 1):
                return True
            if SENSITIVE_KEY.search(CAMEL.sub('_', k)) and any(len(t) >= 8 for t in strings_in(v)):
                return True
            if secret_in(v, depth + 1):
                return True
    return False


CONTROLS = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]')  # all but tab, newline, return


def controls_in(value, depth=0):
    """A decoded JSON value with a control or bidirectional-override character in a string or a key."""
    if depth > 20:
        return True
    if isinstance(value, str):
        return bool(CONTROLS.search(value))
    if isinstance(value, list):
        return any(controls_in(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return any(controls_in(k, depth + 1) or controls_in(v, depth + 1) for k, v in value.items())
    return False


def finite_float(text):
    value = float(text)
    if value in (float('inf'), float('-inf')):
        raise ValueError(text)
    return value


def no_constant(name):
    raise ValueError(name)


def check_payload(area, item_id, event, raw, store):
    if area not in store['areas']:
        raise Refused('unknown area')
    if event not in EVENTS.get(area, DEFAULT_EVENTS):
        raise Refused('that event is not allowed in this area')
    if not ITEM.fullmatch(item_id):
        raise Refused('the id must be 1-128 characters of letters, digits and . _ : + space -')
    if len(raw) > CLI_CAP:
        raise Refused(f'the payload is over {CLI_CAP} bytes')
    try:
        text = raw.decode('utf-8')
        payload = json.loads(text, parse_constant=no_constant, parse_float=finite_float)
        json.dumps(payload, ensure_ascii=False).encode('utf-8')
    except (ValueError, UnicodeError, RecursionError):
        raise Refused('the payload is not UTF-8 JSON')
    if not isinstance(payload, dict):
        raise Refused('the payload must be one JSON object')
    if '\0' in text or '\\u0000' in text.lower():
        raise Refused('the payload holds a NUL character')
    if too_deep(payload):
        raise Refused('the payload is nested more than 20 levels')
    if SECRET.search(text) or SECRET.search(item_id) or secret_in(payload):
        raise Refused('the payload looks like it holds a secret')
    if controls_in(payload):
        raise Refused('the payload holds a control or text-direction character')
    return payload


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic(dest, blob):
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # a fresh name each time (mode 600): a run killed before the rename leaves a stray file, never a blocked next run
    fd, name = tempfile.mkstemp(dir=dest.parent, prefix='.' + dest.name + '.', suffix='.tmp')
    tmp = Path(name)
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
    fsync_dir(dest.parent)


def append(area, item_id, event, raw):
    p = paths()
    store, mid = need_setup(p)
    payload = check_payload(area, item_id, event, raw, store)
    inner = json.dumps({'id': item_id, 'event': event, 'payload': payload}, sort_keys=True,
                       separators=(',', ':'), ensure_ascii=False).encode()
    p['state'].mkdir(mode=0o700, parents=True, exist_ok=True)
    p['spool'].mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(p['state'] / 'lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if need_setup(p)[0] != store:       # make agent-notes-init replaced the store while this waited
            raise Broken('the store was replaced while this ran: run the append again')
        counter = last_counter(p, mid, area, store) + 1
        if counter > MAX_COUNTER:
            raise Broken(f'the counter for area {area} is used up')
        ts = int(time.time())
        header = json.dumps({'v': VERSION, 'author': mid, 'counter': counter, 'ts': ts, 'area': area}, sort_keys=True,
                            separators=(',', ':')).encode()
        ciphertext = encrypt(store['age_recipient'], inner)
        event_id = hashlib.sha256(header + b'\0' + ciphertext).hexdigest()[:32]
        relpath = f'{area}/{month(ts)}/{mid}-{counter:08d}-{event_id[:12]}.note'
        sig = sign(p, signed_bytes(store['repo_id'], relpath, header, ciphertext))
        blob = MAGIC + header + b'\n' + sig.encode() + b'\n' + ciphertext
        if len(blob) > store['max_entry_bytes']:
            raise Refused('the note would be over the store size cap')
        if spool_bytes(p['spool']) + len(blob) > SPOOL_CAP:
            raise NotConfigured(f'the spool is over {SPOOL_CAP // (1024 * 1024)} MB: run sync or free it')
        # the counter is reserved first: a failure after this leaves a gap that `read` reports, never two notes with one number
        write_atomic(p['state'] / f'counter-{area}', f'{counter}\n'.encode())
        write_atomic(p['spool'] / relpath, blob)
    spawn_quick_sync(p)
    return event_id


def parse_note(blob):
    """(header dict, header bytes, signature text, ciphertext) or None for a file that is not a note."""
    if not blob.startswith(MAGIC):
        return None
    parts = blob[len(MAGIC):].split(b'\n', 2)
    if len(parts) != 3:
        return None
    header_bytes, sig, ciphertext = parts
    if len(header_bytes) > 1024:
        return None
    try:
        header = json.loads(header_bytes)
        sig_text = sig.decode('ascii')
    except (ValueError, RecursionError):
        return None
    ok = (isinstance(header, dict) and header.get('v') == VERSION and isinstance(header.get('author'), str)
          and MACHINE.fullmatch(header['author']) and type(header.get('counter')) is int and 1 <= header['counter'] <= MAX_COUNTER
          and type(header.get('ts')) is int and 0 <= header['ts'] <= MAX_TS
          and isinstance(header.get('area'), str) and AREA.fullmatch(header['area']))
    return (header, header_bytes, sig_text, ciphertext) if ok else None


def listed_inode(parent, name):
    """A lookup alone can still succeed after a case-only rename."""
    with os.scandir(parent) as entries:
        return next((e.inode() for e in entries if e.name == name), None)


def read_file(path, cap, *, dir_fd=None, identity=None):
    """The bytes of a regular file (at most cap + 1 of them), opened without following a link and without blocking."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if identity is not None and ((info.st_dev, info.st_ino) != identity or listed_inode(dir_fd, path) != info.st_ino):
            return None
        if not stat.S_ISREG(info.st_mode) or (dir_fd is not None and info.st_nlink != 1):
            return None
        with os.fdopen(fd, 'rb', closefd=False) as fh:
            return fh.read(cap + 1)
    finally:
        os.close(fd)


def read_notes(area, item_id=None, since=None, latest=False, out=None, err=None, own_latest=False):
    out = out or sys.stdout
    for r in records_for(area, item_id, since, latest, err, own_latest):
        out.write(json.dumps(r, sort_keys=True) + '\n')  # ASCII only: a note from elsewhere cannot drive a terminal


def records_for(area, item_id=None, since=None, latest=False, err=None, own_latest=False, strict=False):
    err = err or sys.stderr
    p = paths()
    store, _mid = need_setup(p, signing=False)
    if area not in store['areas']:
        raise Refused('unknown area')
    check_signers(p)
    cap = store['max_entry_bytes']
    seen, records, bad, unreadable = set(), [], 0, 0
    listing_failed = False
    allowed_events = EVENTS.get(area, DEFAULT_EVENTS)

    def listing_error(e):
        nonlocal listing_failed
        listing_failed = True
        err.write(f'agent-notes: could not list {area} history: {tidy(str(e))}\n')

    # Spool first, then the checkout: a sync copies a note into the checkout before it drops the spool copy, so a note moved between
    # the two listings is in the second. The other order can list the checkout before the move and the spool after it.
    files = ((root, f) for root in (p['spool'], p['repo']) for f in entry_files(root, area, on_error=listing_error))
    if own_latest:
        # Highest counter first, by name: below an author's own update nothing needs a signature check or a decryption.
        files = sorted(files, key=lambda item: int(NAME.fullmatch(item[1].name).group(2)), reverse=True)
    own = {}  # author -> (counter, ts) and record of its newest `update` about itself
    for root, f in files:
        relpath = f.relative_to(root).as_posix()
        if own_latest:
            name = NAME.fullmatch(f.name)
            if name.group(1) in own and own[name.group(1)][0][0] > int(name.group(2)):
                continue
        try:
            blob = read_file(f, cap)
        except OSError as exc:
            blob = None
            if isinstance(exc, FileNotFoundError) and root == p['spool']:
                # a sync moved it into the checkout since the listing; the copy there has the same path and bytes
                try:
                    blob = read_file(p['repo'] / relpath, cap)
                except FileNotFoundError:
                    continue
                except OSError:
                    pass
            if blob is None:
                unreadable += 1
                continue
        parsed = parse_note(blob) if blob is not None and len(blob) <= cap else None
        if parsed is None:
            unreadable += 1
            continue
        header, header_bytes, sig, ciphertext = parsed
        event_id = hashlib.sha256(header_bytes + b'\0' + ciphertext).hexdigest()[:32]
        if event_id in seen:
            continue
        name = NAME.fullmatch(f.name)
        placed = (header['area'] == area and name.group(1) == header['author'] and int(name.group(2)) == header['counter']
                  and name.group(3) == event_id[:12] and relpath.split('/')[1] == month(header['ts']))
        good = (placed
                and verify(p, sig, signed_bytes(store['repo_id'], relpath, header_bytes, ciphertext)))
        base = {'event_id': event_id, 'author': header['author'], 'counter': header['counter'], 'ts': header['ts'], 'area': area}
        if not good:
            bad += 1
            continue
        plain = decrypt(p, ciphertext)
        try:
            inner = json.loads(plain) if plain is not None else None
        except (ValueError, RecursionError):
            inner = None
        if not (isinstance(inner, dict) and isinstance(inner.get('id'), str) and ITEM.fullmatch(inner['id'])
                and isinstance(inner.get('event'), str) and inner['event'] in allowed_events
                and isinstance(inner.get('payload'), dict)):
            unreadable += 1
            continue
        record = dict(base, id=inner['id'], event=inner['event'], payload=inner['payload'], sig='ok')
        try:
            json.dumps(record, sort_keys=True, ensure_ascii=False).encode('utf-8')
        except (UnicodeError, RecursionError):
            unreadable += 1
            continue
        seen.add(event_id)
        records.append(record)
        # --since applies before a note can win: a clock set back gives the higher counter the earlier time.
        if (own_latest and record['id'] == record['author'] and record['event'] == 'update'
                and (since is None or record['ts'] >= since - SKEW)):
            order = (record['counter'], record['ts'])
            if record['author'] not in own or order > own[record['author']][0]:
                own[record['author']] = (order, record)
    if own_latest:
        records = [record for _, record in own.values()]
    records.sort(key=lambda r: (r['ts'], r['author'], r['counter']))
    if not own_latest:  # the older notes were not read, so their counters say nothing
        flag_gaps(records, err)
    if item_id is not None:
        records = [r for r in records if r['id'] == item_id]
    if since is not None:
        records = [r for r in records if r['ts'] >= since - SKEW]
    if latest:
        by_author = {}  # an author's counter says which note is newer, whatever its clock said; timestamps only rank authors
        for r in records:
            if (r['id'], r['author']) not in by_author or r['counter'] >= by_author[(r['id'], r['author'])]['counter']:  # a reused counter: the later time
                by_author[(r['id'], r['author'])] = r
        newest = {}
        for r in sorted(by_author.values(), key=lambda r: (r['ts'], r['author'])):
            newest[r['id']] = r
        records = list(newest.values())
    if bad:
        err.write(f'agent-notes: {bad} note(s) in {area} failed verification and were left out\n')
    if unreadable:
        err.write(f'agent-notes: {unreadable} file(s) in {area} were not readable notes and were skipped\n')
    if strict and (bad or unreadable or listing_failed):
        raise Broken('incomplete notes for ' + area)
    return records


PROJECT = re.compile(r'[A-Za-z0-9_+-][A-Za-z0-9._+ -]*')
MARKDOWN = re.compile(r'[A-Za-z0-9._+ -]+\.md')


def latest_memory():
    """(rows, complete): each author's newest available note per id, with complete False if some history was skipped."""
    try:
        records, complete = records_for('memory', strict=True), True
    except Broken:
        records, complete = records_for('memory'), False
    newest = {}
    for row in records:  # oldest first; ids under another author are dropped before picking, so they hide nothing
        parts = row['id'].split(':')
        if not (len(parts) == 4 and parts[:2] == ['claude', row['author']]
                and PROJECT.fullmatch(parts[2]) and MARKDOWN.fullmatch(parts[3])):
            continue
        if row['id'] not in newest or row['counter'] >= newest[row['id']]['counter']:
            newest[row['id']] = row
    return list(newest.values()), complete


@contextmanager
def memory_directory(project):
    """Pin each component, including the personal Claude home. Never resolve a profile or project link."""
    fd = os.open(home(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            for part in ('.claude', 'projects', project, 'memory'):
                inode = listed_inode(fd, part)
                if inode is None:  # only the exact listed name counts on a case-folding volume
                    names = {}
                    break
                # At a mount point the listed inode belongs to the parent filesystem, stat and open see the mount.
                before = os.stat(part, dir_fd=fd, follow_symlinks=False)
                parent, fd = fd, os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    info = os.fstat(fd)
                    if not os.path.samestat(before, info) or listed_inode(parent, part) != inode:
                        names = None
                        break
                finally:
                    os.close(parent)
            else:
                with os.scandir(fd) as entries:
                    names = {e.name: (info.st_dev, e.inode()) for e in entries}
        except OSError:
            names = None  # an inaccessible or linked directory is not evidence of deletion
        yield fd, names
    finally:
        os.close(fd)


def save_memory(item_id, payload, previous):
    if previous == payload:
        return
    try:
        append('memory', item_id, 'update' if previous is not None else 'item',
               json.dumps(payload, ensure_ascii=False).encode())
    except Refused:
        print(f"agent-notes: memory refused: {item_id.split(':')[-1]}", file=sys.stderr)


def collect_memory(p, mid):
    try:
        projects = json.loads(read_small(p['config'] / 'memory-projects.json'))
    except (Broken, OSError, ValueError, RecursionError):
        return
    if not isinstance(projects, list) or not projects or not all(isinstance(x, str) and PROJECT.fullmatch(x) for x in projects):
        return
    try:
        rows, complete = latest_memory()
        previous = {r['id']: r['payload'] for r in rows if r['author'] == mid}
        collect_projects(mid, sorted(set(projects)), previous, complete)
    except (Broken, NotConfigured) as e:  # NotConfigured: a full spool, which only the rest of the sync can drain  # an unreadable note must not stop the other areas from syncing
        print(f'agent-notes: memory not collected: {e}', file=sys.stderr)


def collect_projects(mid, projects, previous, complete):
    for project in projects:
        prefix = f'claude:{mid}:{project}:'
        with memory_directory(project) as (folder, names):
            if names is None:
                continue
            for name in sorted(names):
                if not MARKDOWN.fullmatch(name):
                    if name.endswith('.md'):
                        print(f'agent-notes: memory refused: {ascii(name)}', file=sys.stderr)
                    continue
                try:
                    data = read_file(name, CLI_CAP, dir_fd=folder, identity=names[name])
                    if data is None or len(data) > CLI_CAP:
                        raise Refused()
                    text = data.decode('utf-8')
                except (OSError, UnicodeError, Refused):
                    print(f'agent-notes: memory refused: {name}', file=sys.stderr)
                    continue
                save_memory(prefix + name, {'text': text}, previous.get(prefix + name))
        for item_id, payload in previous.items() if complete else ():  # a missing note is not a deletion
            if item_id.startswith(prefix) and item_id[len(prefix):] not in names and not payload.get('removed'):
                save_memory(item_id, {'text': '', 'removed': True}, payload)


def restore_memory():
    rows, _ = latest_memory()  # an incomplete read has already said so on stderr
    stage = Path(tempfile.mkdtemp(prefix='agent-memory-', dir=home()))
    fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for row in rows:
            payload = row['payload']
            if payload.get('removed') or not isinstance(payload.get('text'), str):
                continue
            # One flat, validated id per file. Exclusive creation refuses links, and ids that differ only in case on a
            # case-folding volume: the later one gets a number.
            for number in itertools.count(1):
                name = row['id'] if number == 1 else f"{row['id']}~{number}"
                try:
                    dest = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
                    break
                except FileExistsError:
                    continue
            with os.fdopen(dest, 'wb') as fh:
                fh.write(payload['text'].encode())
    finally:
        os.close(fd)
    print(stage)


def flag_gaps(records, err):
    """Counters run 1, 2, 3 ... per author and area; report a hole or a repeat, never fail on one."""
    by_author = {}
    for r in records:
        by_author.setdefault(r['author'], []).append(r['counter'])
    for author, counters in sorted(by_author.items()):
        unique = set(counters)
        missing = max(unique) - len(unique)
        if missing or len(unique) != len(counters):
            err.write(f'agent-notes: author {author}: {"repeated counters, " if len(unique) != len(counters) else ""}'
                      f'{missing} counter(s) missing between 1 and {max(unique)}\n')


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
        for name in ('signer_ed25519', 'identity.age', 'deploy_key'):
            if (p['config'] / name).is_file() and (p['config'] / name).stat().st_mode & 0o077:
                return 2, [f'broken: {name} must not be readable by others (chmod 600)']
        check_signers(p)
        probe = b'agent-notes check probe'
        sig = sign(p, signed_bytes(store['repo_id'], 'check/probe', b'{}', probe))
        if not verify(p, sig, signed_bytes(store['repo_id'], 'check/probe', b'{}', probe), cached=False):
            return 2, ['broken: allowed_signers does not hold the public half of signer_ed25519']
        if verify(p, sig, signed_bytes(store['repo_id'], 'check/other', b'{}', probe), cached=False):
            return 2, ['broken: a signature still verified for another path']
        if decrypt(p, encrypt(store['age_recipient'], probe)) != probe:
            return 2, ['broken: identity.age does not decrypt what store.yml age_recipient encrypts']
        if not p['repo'].is_dir():
            return 0, [f'ok (machine {mid}; no checkout yet, notes wait in the spool)']
        return 0, [f'ok (machine {mid})']
    except Broken as e:
        return 2, [f'broken: {e}']


SYNC_TRIES = 5
GIT_SECONDS = 90
AUTH_BACKOFF = 3600
DIFF_CAP = 16 << 20
QUICK_DEBOUNCE = 30
LOG_CAP = 256 * 1024
AUTH_ERRORS = re.compile(r'permission denied|authentication failed|could not read (username|password)|host key verification failed'
                         r'|repository not found|access denied|invalid credentials|publickey', re.I)
RACE_ERRORS = re.compile(r'rejected|non-fast-forward|fetch first|failed to update ref|cannot lock ref', re.I)


class SyncRefused(Exception):
    """What came from the remote is not acceptable (rollback, a changed note or store.yml): nothing was merged (exit 2)."""


class Offline(Exception):
    """The remote did not answer or refused us: the notes are safe in the checkout and are pushed on a later sync (exit 5)."""

    def __init__(self, kind, detail):
        super().__init__(detail)
        self.kind = kind


def git_env(p, mid):
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(home()), 'LC_ALL': 'C', 'GIT_CONFIG_GLOBAL': '/dev/null',
           'GIT_CONFIG_SYSTEM': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '/bin/false',
           'SSH_ASKPASS_REQUIRE': 'never', 'GIT_AUTHOR_NAME': 'agent-notes', 'GIT_COMMITTER_NAME': 'agent-notes',
           'GIT_AUTHOR_EMAIL': f'{mid}@agent-notes.invalid', 'GIT_COMMITTER_EMAIL': f'{mid}@agent-notes.invalid'}
    key = p['config'] / 'deploy_key'
    if plain_file(key):
        # -F /dev/null: the user's ssh config would add their own keys (a touch prompt) or reuse their connection
        env['GIT_SSH_COMMAND'] = (f'ssh -F /dev/null -i {shlex.quote(str(key))} -o IdentitiesOnly=yes -o BatchMode=yes '
                                  '-o StrictHostKeyChecking=yes -o ConnectTimeout=20')
    else:
        env['GIT_SSH_COMMAND'] = 'ssh -o BatchMode=yes -o ConnectTimeout=20'
    return env


def git(p, mid, *args, ok=(0,), limit=1 << 20):
    """git in the checkout with the user's and the system's config ignored, no hooks, no prompts, no signing, no terminal.
    Returns (code, stdout bytes, stderr text); a code outside `ok` raises Broken."""
    cmd = ['git', '-C', str(p['repo']), '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false',
           '-c', 'pull.rebase=false', '-c', 'core.fsmonitor=false', '-c', 'core.protectNTFS=true', '-c', 'core.protectHFS=true',
           '-c', 'fetch.fsckObjects=true', '-c', 'transfer.fsckObjects=true', '-c', 'protocol.ext.allow=never',
           '-c', 'gc.auto=0', '-c', 'maintenance.auto=false', '-c', 'core.fsync=all', '-c', 'core.fsyncMethod=fsync', *args]
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env(p, mid),
                                start_new_session=True)
    except FileNotFoundError:
        raise Broken('git is not installed')
    try:
        stdout, stderr = proc.communicate(timeout=GIT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise Offline('offline', f'git {args[0]} did not finish in {GIT_SECONDS} s')
    err = tidy(stderr, 300)
    if proc.returncode not in ok:
        raise Broken(f'git {args[0]} failed: {err}')
    return proc.returncode, stdout[:limit], err


def log_line(p, text):
    p['state'].mkdir(mode=0o700, parents=True, exist_ok=True)
    f = p['state'] / 'sync.log'
    try:
        if f.stat().st_size > LOG_CAP:
            os.replace(f, p['state'] / 'sync.log.1')
    except OSError:
        pass
    with open(f, 'a') as out:
        out.write(f'{datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")} {tidy(text, 400)}\n')


def read_health(p):
    try:
        data = json.loads(read_small(p['state'] / 'remote-health.json'))
        return data if isinstance(data, dict) else {}
    except (Broken, ValueError, OSError):
        return {}


def write_health(p, state, detail='', next_try=0):
    old = read_health(p)
    now = int(time.time())
    data = {'state': state, 'detail': tidy(detail, 300), 'next_try': next_try, 'last_ok': now if state == 'ok' else old.get('last_ok', 0),
            'since': old.get('since', now) if old.get('state') == state else now}
    write_atomic(p['state'] / 'remote-health.json', json.dumps(data, sort_keys=True).encode())


STALE_LOCK_SECONDS = 600     # far longer than any git run here lasts (GIT_SECONDS), so a lock this old has no owner


def clear_stale_locks(p):
    """git lock files left by a git that was killed (a crash, the power). Only this program writes to the checkout and the sync
    lock is held here, so a lock older than any git run can last is stale and would fail every sync from then on."""
    git_dir = p['repo'] / '.git'
    for rel in ('index.lock', 'HEAD.lock', 'refs/heads/main.lock', 'refs/remotes/origin/main.lock', 'shallow.lock',
                'ORIG_HEAD.lock', 'packed-refs.lock', 'AUTO_MERGE.lock'):
        f = git_dir / rel
        try:
            if f.is_file() and not f.is_symlink() and time.time() - f.stat().st_mtime > STALE_LOCK_SECONDS:
                f.unlink()
                log_line(p, f'removed a stale git lock: {rel}')
        except OSError:
            pass


GIT_BATCH = 200     # paths per git call


def move_spool(p, store, mid):
    """Move this machine's spooled notes into the checkout and commit them as one commit. Returns (moved, blocked): the names moved, and how many of this machine's own notes could not move."""
    areas, moved, sources, left = set(), [], [], 0
    signers_ok = False
    for area in sorted(store['areas']):
        for f in entry_files(p['spool'], area):
            name = NAME.fullmatch(f.name)
            if name.group(1) != mid:
                continue
            rel = f.relative_to(p['spool']).as_posix()
            try:
                blob = read_file(f, store['max_entry_bytes'])
            except OSError:
                blob = None
            parsed = parse_note(blob) if blob is not None and len(blob) <= store['max_entry_bytes'] else None
            if (parsed is None or parsed[0]['author'] != mid or parsed[0]['area'] != area
                    or parsed[0]['counter'] != int(name.group(2))):
                left += 1
                log_line(p, f'spool note {rel} is unreadable or malformed and stays in the spool')
                continue
            if not signers_ok:
                check_signers(p)
                signers_ok = True
            if not verify(p, parsed[2], signed_bytes(store['repo_id'], rel, parsed[1], parsed[3])):
                left += 1       # a note of ours that does not verify must not travel as if it did
                log_line(p, f'spool note {rel} does not verify and stays in the spool')
                continue
            dest = p['repo'] / rel
            if any(os.path.islink(d) or (os.path.lexists(d) and not os.path.isdir(d)) for d in (dest.parent.parent, dest.parent)):
                left += 1
                log_line(p, f'spool note {rel} stays in the spool: its directory in the checkout is a link or a file')
                continue
            if os.path.lexists(dest):
                try:
                    same = plain_file(dest) and read_file(dest, store['max_entry_bytes']) == blob
                except OSError as e:
                    left += 1
                    log_line(p, f'spool note {rel} stays in the spool: cannot read its checkout copy: {tidy(str(e))}')
                    continue
                if not same:
                    left += 1
                    log_line(p, f'spool note {rel} differs from the checkout copy and stays in the spool')
                    continue
            else:
                write_atomic(dest, blob)
            sources.append(f)
            moved.append(rel)
            areas.add(area)
    if moved:
        changed = False
        for i in range(0, len(moved), GIT_BATCH):     # a long argument list can pass the system's limit
            batch = moved[i:i + GIT_BATCH]
            git(p, mid, 'add', '--', *batch)
            code, _, _ = git(p, mid, 'diff', '--cached', '--quiet', '--', *batch, ok=(0, 1))
            changed = changed or code == 1
        if changed:
            with tempfile.NamedTemporaryFile() as paths:
                paths.write(b'\0'.join(rel.encode() for rel in moved) + b'\0')
                paths.flush()
                git(p, mid, 'commit', '-q', '-s', '-m', 'note: ' + ', '.join(sorted(areas)),
                    '--only', f'--pathspec-from-file={paths.name}', '--pathspec-file-nul')
        for f in sources:       # only now: until the commit exists the spool copy is the only safe one
            os.unlink(f)
    return moved, left


def upstream_ok(p, store, mid, sha):
    """Refuse a fetched commit that rolls history back, changes store.yml or changes or removes a note already there."""
    accepted = p['state'] / 'accepted'
    if plain_file(accepted):
        prev = read_small(accepted, 200).strip()
        if re.fullmatch(r'[0-9a-f]{40,64}', prev):
            code, _, _ = git(p, mid, 'merge-base', '--is-ancestor', prev, sha, ok=(0, 1))
            if code != 0:
                raise SyncRefused(f'rollback suspected: the remote main {sha[:12]} does not contain the last accepted {prev[:12]}')
    code, out, _ = git(p, mid, 'show', f'{sha}:store.yml', ok=(0, 128), limit=65537)
    if code != 0 or len(out) > 65536:
        raise SyncRefused('the remote has no usable store.yml')
    try:
        theirs = parse_store(out.decode('utf-8', errors='replace'))
    except Broken as e:
        raise SyncRefused(f'the remote store.yml is not usable ({e})')
    if str(theirs.get('version')) != str(VERSION):
        raise SyncRefused('the remote store.yml has another version: update agent-notes')
    for need in ('repo_id', 'age_recipient'):
        if theirs.get(need) != store[need]:
            raise SyncRefused(f'the remote store.yml {need} differs from the one this machine pins')
    code, bases, _ = git(p, mid, 'merge-base', '--all', 'HEAD', sha, ok=(0, 1))
    if code != 0 or not bases.split():
        raise SyncRefused('the remote history shares nothing with this checkout')
    additions = {}
    for base in bases.decode().split():     # more than one after criss-cross merges: every one must pass
        additions.update(tree_changes_ok(p, store, mid, base, sha))
    return additions


def tree_changes_ok(p, store, mid, base, sha, initial=False):
    _, diff, _ = git(p, mid, 'diff', '--raw', '--no-abbrev', '-z', '--no-renames', base, sha, limit=DIFF_CAP + 1)
    if len(diff) > DIFF_CAP:
        raise SyncRefused('the remote adds too many files at once')
    parts = diff.decode('utf-8', errors='replace').split('\0')
    if parts and parts[-1] == '':
        parts.pop()
    if len(parts) % 2:
        raise SyncRefused('the remote diff could not be read')
    additions = {}
    for meta, path in zip(parts[0::2], parts[1::2]):
        fields = meta.lstrip(':').split()
        if initial and path == 'store.yml' and fields[:2] == ['000000', '100644'] and fields[4:] == ['A']:
            continue
        where = path.split('/')
        name = NAME.fullmatch(where[-1])
        if not (len(fields) == 5 and fields[4] == 'A' and fields[0] == '000000' and fields[1] == '100644' and len(where) == 3
                and where[0] in store['areas'] and MONTH.fullmatch(where[1]) and name):
            if path.endswith('.note') and len(fields) == 5 and fields[4] != 'A':
                raise SyncRefused(f'the remote changed or removed an existing note ({tidy(path, 80)})')
            raise SyncRefused(f'the remote changed something other than a new note ({tidy(path, 80)})')
        additions[path] = fields[3]
    return additions


def prepare_partial_checkout(p, mid, additions):
    """Keep identical notes in place and let the fast-forward recreate only missing copies."""
    for path, oid in additions.items():
        _, tracked, _ = git(p, mid, 'ls-tree', 'HEAD', '--', path)
        if tracked:
            continue
        _, staged, _ = git(p, mid, 'ls-files', '--stage', '-z', '--', path)
        if staged and staged != f'100644 {oid} 0\t{path}\0'.encode():
            raise SyncRefused(f'staged note differs from the remote ({path})')
        dest = p['repo'] / path
        try:
            for directory in (dest.parent.parent, dest.parent):
                if not stat.S_ISDIR(directory.lstat().st_mode):
                    raise SyncRefused(f'checkout note directory is a link or a file ({path})')
            if not stat.S_ISREG(dest.lstat().st_mode):
                raise SyncRefused(f'checkout note is not a plain file ({path})')
        except FileNotFoundError:
            if staged:
                git(p, mid, 'update-index', '--force-remove', '--', path)
            continue
        _, local, _ = git(p, mid, 'hash-object', '--no-filters', '--', path)
        if local.decode().strip() != oid:
            raise SyncRefused(f'checkout note differs from the remote ({path})')
        if not staged:
            git(p, mid, 'update-index', '--add', '--cacheinfo', '100644', oid, path)


def pull_and_push(p, store, mid, tries):
    """fetch, check, merge, push; again on a push race."""
    for attempt in range(tries):
        try:
            git(p, mid, 'fetch', '-q', '--no-tags', '--no-recurse-submodules', 'origin', 'refs/heads/main')
        except Broken as e:
            kind = 'auth' if AUTH_ERRORS.search(str(e)) else 'offline'
            raise Offline(kind, str(e))
        _, out, _ = git(p, mid, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')
        sha = out.decode().strip()
        additions = upstream_ok(p, store, mid, sha)
        code, _, _ = git(p, mid, 'merge-base', '--is-ancestor', sha, 'HEAD', ok=(0, 1))
        if code != 0:
            try:
                # Merge commits only. A normal divergent merge tries to stash even unreadable checkout copies.
                target = sha
                code, _, _ = git(p, mid, 'merge-base', '--is-ancestor', 'HEAD', sha, ok=(0, 1))
                if code != 0:
                    code, tree, _ = git(p, mid, 'merge-tree', '--write-tree', 'HEAD', sha, ok=(0, 1))
                    if code:
                        raise Broken('conflicting notes in the checkout and on the remote')
                    _, commit, _ = git(p, mid, 'commit-tree', tree.decode().strip(), '-p', 'HEAD', '-p', sha,
                                       '-m', 'Merge remote notes')
                    target = commit.decode().strip()
                prepare_partial_checkout(p, mid, additions)
                git(p, mid, 'merge', '-q', '--ff-only', target)
            except Broken as e:
                raise SyncRefused(f'the merge failed ({e})')
        write_atomic(p['state'] / 'accepted', (sha + '\n').encode())
        _, ahead, _ = git(p, mid, 'rev-list', '--count', f'{sha}..HEAD')
        if ahead.decode().strip() == '0':
            return
        _, head, _ = git(p, mid, 'rev-parse', '--verify', 'HEAD')
        try:
            git(p, mid, 'push', '-q', 'origin', f'{head.decode().strip()}:refs/heads/main')
        except Broken as e:
            if AUTH_ERRORS.search(str(e)):
                raise Offline('auth', str(e))
            if not RACE_ERRORS.search(str(e)):
                raise Offline('offline', str(e))
            time.sleep(0.2 * 2 ** attempt + random.random() * 0.5)
        else:
            write_atomic(p['state'] / 'accepted', head)
            return
    raise Offline('offline', f'the push lost the race {tries} times')


def offline_exit(p, e):
    write_health(p, e.kind, str(e), int(time.time()) + AUTH_BACKOFF if e.kind == 'auth' else 0)
    log_line(p, f'remote {e.kind}: {e}')
    print(f'agent-notes: the remote is not reachable ({e.kind}); notes are safe in the checkout', file=sys.stderr)
    return 5


def sync(quick=False):
    """Spool -> checkout -> remote. 0 in step, 5 when only the remote part failed (notes are safe in the checkout)."""
    p = paths()
    store, mid = need_setup(p, signing=False)
    if not (p['repo'] / '.git').exists():
        raise NotConfigured('there is no checkout yet (run the store setup: make agent-notes-init)')
    p['state'].mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = p['state'] / 'last-quick'
    if quick:
        try:
            if time.time() - stamp.stat().st_mtime < QUICK_DEBOUNCE:
                return 0
        except OSError:
            pass
    with open(p['state'] / 'sync.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        stamp.touch()
        try:
            clear_stale_locks(p)        # first: a stale lock would also fail the abort below
            if (p['repo'] / '.git' / 'MERGE_HEAD').exists():
                git(p, mid, 'merge', '--abort', ok=(0, 1, 128))
            _, branch, _ = git(p, mid, 'symbolic-ref', '--short', 'HEAD', ok=(0, 128))
            if branch.decode().strip() != 'main':
                raise Broken('the checkout is not on main')
            if not quick and 'memory' in store['areas']:
                collect_memory(p, mid)
            moved, left = move_spool(p, store, mid)
        except Offline as e:
            return offline_exit(p, e)
        except (Broken, OSError) as e:
            write_health(p, 'broken', str(e))
            log_line(p, f'broken: {e}')
            raise Broken(str(e))
        if moved:
            log_line(p, f'{len(moved)} note(s) moved into the checkout')
        health = read_health(p)
        if health.get('state') == 'auth' and time.time() < health.get('next_try', 0) and not quick:
            print('agent-notes: the remote refused this machine; next try after ' + time.strftime(
                '%H:%M', time.localtime(health['next_try'])), file=sys.stderr)
            return 5
        if health.get('state') == 'auth' and time.time() < health.get('next_try', 0):
            return 5
        try:
            pull_and_push(p, store, mid, 2 if quick else SYNC_TRIES)
        except SyncRefused as e:
            write_health(p, 'refused', str(e))
            log_line(p, f'refused: {e}')
            raise Broken(str(e))
        except (Broken, OSError) as e:
            write_health(p, 'broken', str(e))
            log_line(p, f'broken: {e}')
            raise Broken(str(e))
        except Offline as e:
            return offline_exit(p, e)
        if left:
            text = f'{left} note(s) stay in the spool and are not synced: see sync.log for the affected paths and reasons'
            write_health(p, 'stuck', text)
            raise Broken(text)
        write_health(p, 'ok')
    return 0


def spawn_quick_sync(p):
    """A detached best-effort sync after an append: never waits, never fails the append, at most one per debounce window."""
    if os.environ.get('AGENT_NOTES_NO_AUTOSYNC') or not (p['repo'] / '.git').exists():
        return
    try:
        if time.time() - (p['state'] / 'last-quick').stat().st_mtime < QUICK_DEBOUNCE:
            return
    except OSError:
        pass
    try:
        subprocess.Popen([sys.executable, '-I', '-B', os.path.abspath(__file__), 'sync', '--quick'], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                         env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(home())})
    except OSError:
        pass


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
    health = read_health(p)
    info['remote'] = health.get('state', 'unknown')
    info['remote_since'] = health.get('since', 0)
    info['last_ok'] = health.get('last_ok', 0)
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
    r = sub.add_parser('read')
    r.add_argument('--area', required=True)
    r.add_argument('--id')
    r.add_argument('--since', type=int)
    r.add_argument('--latest', action='store_true')
    r.add_argument('--own-latest', action='store_true')
    r.add_argument('--json', action='store_true')
    sub.add_parser('restore').add_argument('--area', choices=['memory'], required=True)
    sub.add_parser('check')
    y = sub.add_parser('sync')
    y.add_argument('--quick', action='store_true')
    s = sub.add_parser('status')
    s.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)
    try:
        if args.cmd == 'append':
            print(append(args.area, args.id, args.event, sys.stdin.buffer.read(CLI_CAP + 1)))
        elif args.cmd == 'read':
            read_notes(args.area, args.id, args.since, args.latest, own_latest=args.own_latest)
        elif args.cmd == 'restore':
            restore_memory()
        elif args.cmd == 'sync':
            return sync(args.quick)
        elif args.cmd == 'check':
            code, lines = check()
            print('\n'.join(lines))
            return code
        else:
            info = status()
            if args.json:
                print(json.dumps(info, sort_keys=True))
            else:
                print(f'remote: {info["remote"]}')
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
    except OSError as e:
        print(f'agent-notes: broken: {tidy(str(e))}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
