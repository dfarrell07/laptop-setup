#!/usr/bin/env python3
"""Restore the backed-up work and personal bookmarks into the matching Chrome profiles; verify every link.

Usage: chrome-bookmarks-install.py [--machine NAME | --archive FILE | --curated] [--identity FILE] [--chrome-dir DIR]
                                   [--check | --verify-only | --extract DIR]

With --curated, or when no machine or archive is named and chrome-bookmarks/curated.yml.age exists, it installs the
curated sets instead (chrome-bookmarks-curated.py): shared + work into the work profile, shared + personal into the
personal one, on the bookmarks bar, with the same merge. The raw archives below are then the fallback, named with
--machine.

The archive (chrome-bookmarks/<NAME>.tar.age; with one archive there, that one) must be encrypted to exactly the keys in
chrome-bookmarks/recipients and match the SHA-256 in <NAME>.counts.json. It is decrypted with age, by default with the
plugged-in YubiKey (one touch; the identity stub comes from age-plugin-yubikey --identity), and checked against its
manifest: every raw file's SHA-256, every url field read, the sets holding exactly the profiles' links. --verify-only
stops there and touches no Chrome file: passing it with each key plugged in alone proves each key opens a complete
backup. --extract DIR writes the raw Bookmarks files out (0700 directory) for a restore by hand.

The set work goes to the one profile signed in to a redhat.com account, personal to the one signed in to a gmail.com
or googlemail.com account (names do not matter). Each root's items are merged into that root of the profile's
Bookmarks file: folders are matched by name and by order among same-named siblings, or created; a link is added unless
its folder already holds it as often as the set does. A second run adds nothing, and nothing is ever removed or
renamed. Account storage (Sync's copy) is not counted, since it may be reset. Chrome must be closed (it rewrites the
file from memory); this is checked again right before writing. The previous file is kept as
Bookmarks.laptop-setup-bak-<time> (0600), and the file is read back afterwards and every link checked. Chrome's
encrypted copy (EncryptedBookmarks2 and its .bak), which it would load in place of the edited file, moves aside under
the same suffix. Prints counts only.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / 'chrome-bookmarks'
_spec = importlib.util.spec_from_file_location('chrome_bookmarks_backup', ROOT / 'scripts/chrome-bookmarks-backup.py')
backup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backup)
ACCOUNTS = {'work': ('redhat.com',), 'personal': ('gmail.com', 'googlemail.com')}
KNOWN_ROOTS = ('bookmark_bar', 'other', 'synced')
ENCRYPTED = ('EncryptedBookmarks2', 'EncryptedBookmarks2.bak')  # Chrome's encrypted copy of Bookmarks and its backup
ARCHIVE = 'Archive'  # a top-level bar folder of this exact name always stays last on the bar


class Failure(Exception):
    pass


def now():
    """Chrome's time: microseconds since 1601-01-01, as a string."""
    return str(int((datetime.now(timezone.utc).timestamp() + 11644473600) * 1_000_000))


def decrypt(archive, identity, key=None):
    """Decrypt with an identity file, or with the one plugged-in YubiKey key (by serial: other keys stay idle)."""
    # tmpfs on systemd Linux, never $TMPDIR (agents point it at disk); macOS has none, so its per-user TMPDIR (0700)
    private = Path(f'/run/user/{os.getuid()}')
    with tempfile.TemporaryDirectory(dir=private if private.is_dir() else None) as scratch:
        ids = identity
        if ids is None:
            ids = Path(scratch) / 'identity'
            stub = subprocess.run(['age-plugin-yubikey', '--identity', '--serial', key['serial'], '--slot', key['slot']],
                                  capture_output=True, text=True, timeout=60)
            if stub.returncode or not stub.stdout.strip():
                raise Failure(f'no age identity on YubiKey {key["serial"]} slot {key["slot"]}')
            fd = os.open(ids, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(stub.stdout)
            pin = '' if key.get('pin') == 'Never' else 'enter its PIN if asked, then '
            print(f'chrome-bookmarks-install: YubiKey {key["serial"]}: {pin}touch it when it blinks (within about 15 '
                  's)', file=sys.stderr)
        result = subprocess.run(['age', '--decrypt', '-i', str(ids), str(archive)], capture_output=True, timeout=300)
    if result.returncode:
        raise Failure(f'cannot decrypt {archive.name}: {result.stderr.decode(errors="replace").strip()[:200]}')
    return result.stdout


def recipient_keys(recipients):
    """The plugged-in YubiKeys whose recipient is listed: touch-only keys first, then by serial."""
    return sorted((k for k in backup.plugged_keys() if k['recipient'] in recipients),
                  key=lambda k: (k.get('pin') != 'Never', k['serial']))


def can_prompt():
    """age asks for a plugin's PIN on the terminal: is there one?"""
    try:
        with open('/dev/tty', 'rb'):
            return True
    except OSError:
        return False


def open_archive(archive, identity, recipients_file, key=None):
    data = archive.read_bytes()
    try:
        backup.check_header(data, backup.recipients_of(recipients_file))
    except backup.Refused as error:
        raise Failure(f'{archive.name}: {error}') from None
    counts = archive.with_name(archive.name.replace('.tar.age', '.counts.json'))
    if not counts.is_file():
        raise Failure(f'{counts.name} is missing: it holds the SHA-256 the archive must match')
    if json.loads(counts.read_text(encoding='utf-8')).get('archive_sha256') != backup.sha(data):
        raise Failure(f'{archive.name} does not match the SHA-256 in {counts.name}')
    members = backup.read_tar(decrypt(archive, identity, key))
    try:
        manifest = backup.verify(members)
    except (backup.Refused, ValueError, KeyError) as error:
        raise Failure(f'{archive.name} fails its manifest ({error})') from None
    return manifest, json.loads(members['sets.json']), members


def profiles_by_key(data_dir):
    try:
        cache = json.loads((data_dir / 'Local State').read_text(encoding='utf-8'))['profile']['info_cache']
    except (OSError, ValueError, KeyError, TypeError):
        cache = {}
    found = {key: [] for key in ACCOUNTS}
    for directory, info in (cache.items() if isinstance(cache, dict) else []):
        email = str(info.get('user_name') or '') if isinstance(info, dict) else ''
        domain = email.rsplit('@', 1)[-1].lower() if '@' in email else ''
        for key, domains in ACCOUNTS.items():
            if domain in domains and (data_dir / directory).is_dir():
                found[key].append(directory)
    return found


def empty_bookmarks(stamp):
    def root(i, name):
        return {'id': str(i), 'name': name, 'type': 'folder', 'children': [], 'date_added': stamp, 'date_modified': '0'}
    return {'version': 1, 'roots': {'bookmark_bar': root(1, 'Bookmarks bar'), 'other': root(2, 'Other bookmarks'),
                                    'synced': root(3, 'Mobile bookmarks')}}


def max_id(node):
    best, stack = 0, [node]
    while stack:  # no recursion: a deeply nested file must refuse cleanly, not overflow the stack
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        if str(node.get('id', '')).isdigit():
            best = max(best, int(node['id']))
        if isinstance(node.get('children'), list):
            stack.extend(node['children'])
    return best


MAX_DEPTH = 200  # JSON nesting Chrome's own reader accepts; the recursive walks here stay far below Python's limit


def too_deep(value):
    """True when lists and dicts nest deeper than MAX_DEPTH (checked without recursion)."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > MAX_DEPTH:
                return True
            stack.extend((v, depth + 1) for v in (value.values() if isinstance(value, dict) else value))
    return False


def bar_slot(children, name, is_folder, order):
    """Where a new top-level bar item goes: before the first existing item listed later than it in order, else before
    an existing top-level Archive folder, else last. Existing items never move."""
    if is_folder and name == ARCHIVE:
        return len(children)
    rank = {n: i for i, n in enumerate(order)}
    mine = rank.get(name)
    for i, child in enumerate(children):
        if not isinstance(child, dict):
            continue
        if mine is not None and rank.get(child.get('name'), -1) > mine:
            return i
        if 'url' not in child and child.get('name') == ARCHIVE:
            return i
    return len(children)


def merge(items, parent, ids, counts, stamp, bar_order=None):
    """Merge items into parent: the k-th folder named X matches the k-th child folder named X; a URL is added until
    the folder holds it as often as items do. With bar_order (the bookmark_bar root only), new items go where bar_slot
    says instead of last."""
    children = parent.setdefault('children', [])

    def add(node, is_folder):
        if bar_order is None:
            children.append(node)
        else:
            children.insert(bar_slot(children, node['name'], is_folder, bar_order), node)
    have = Counter(c['url'] for c in children if isinstance(c, dict) and isinstance(c.get('url'), str))
    wanted, seen = Counter(), Counter()
    for item in items:
        if 'folder' in item:
            seen[item['folder']] += 1
            same = [c for c in children if isinstance(c, dict) and 'url' not in c and c.get('name') == item['folder']]
            if len(same) >= seen[item['folder']]:
                node = same[seen[item['folder']] - 1]
            else:
                node = {'id': str(next(ids)), 'name': item['folder'], 'type': 'folder', 'children': [],
                        'date_added': stamp, 'date_modified': '0'}
                add(node, True)
            merge(item['items'], node, ids, counts, stamp)
            continue
        wanted[item['url']] += 1
        if wanted[item['url']] <= have[item['url']]:
            counts['present'] += 1
            continue
        add({'id': str(next(ids)), 'name': item['name'], 'type': 'url', 'url': item['url'], 'date_added': stamp},
            False)
        counts['added'] += 1


def place(data, by_root, ids, counts, stamp, bar_order=None):
    roots = data['roots']
    for key, items in by_root.items():
        if key in KNOWN_ROOTS and isinstance(roots.get(key), dict):
            merge(items, roots[key], ids, counts, stamp, bar_order if key == 'bookmark_bar' else None)
        else:  # a root this Chrome does not have: keep its items in a folder under Other bookmarks
            merge([{'folder': key, 'items': items}], roots['other'], ids, counts, stamp)


def missing(data, by_root):
    copy = json.loads(json.dumps(data))
    counts = {'added': 0, 'present': 0}
    place(copy, by_root, iter(range(10 ** 12, 10 ** 13)), counts, '0')
    return counts['added']


def signature(data):
    """Every link with its root, folder path and title, and every folder (url None), in order: what --replace makes
    exact, layout included."""
    out = []

    def walk(node, where):
        for child in node.get('children', []) if isinstance(node.get('children'), list) else []:
            if not isinstance(child, dict):
                continue
            if isinstance(child.get('url'), str):
                out.append((where, child.get('name'), child['url']))
            else:
                out.append((where, child.get('name'), None))
                walk(child, where + (child.get('name'),))
    for key in KNOWN_ROOTS:
        walk(data['roots'][key], (key,))
    return out


def sync_on(profile_dir):
    """Chrome Sync set up in this profile? It would merge the server's bookmarks back over a --replace. None when
    Preferences is missing or unreadable: Sync may be on."""
    try:
        prefs = json.loads((profile_dir / 'Preferences').read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(prefs, dict):
        return None
    sync = prefs.get('sync')
    return isinstance(sync, dict) and sync.get('has_setup_completed') is True and sync.get('requested') is not False


def backup_suffix(profile_dir):
    """laptop-setup-bak-<time> that no earlier backup in this profile uses: a second run within the same second gets
    -1, -2, ... instead of overwriting the first one's backups."""
    stamp = f'laptop-setup-bak-{datetime.now():%Y%m%d-%H%M%S}'
    for attempt in range(100):
        suffix = f'{stamp}-{attempt}' if attempt else stamp
        if not any(os.path.lexists(profile_dir / f'{name}.{suffix}') for name in ('Bookmarks',) + ENCRYPTED):
            return suffix
    raise Failure(f'{profile_dir.name}: no free backup name for {stamp}; run again in a second')


def keep_aside(source, target):
    """Move source to target, never over an existing file (a hard link fails on one; os.replace would not)."""
    try:
        os.link(source, target)
    except FileExistsError:
        raise Failure(f'{source.parent.name}: {target.name} already exists; run again (nothing replaced)') from None
    except OSError:  # a file system without hard links: check, then rename
        if os.path.lexists(target):
            raise Failure(f'{source.parent.name}: {target.name} already exists; run again (nothing replaced)') from None
        os.rename(source, target)
        return
    os.unlink(source)


def set_aside_encrypted(profile_dir, suffix=None):
    """Chrome (157 on Linux, EncryptBookmarks stage write_both_read_prefer_encrypted) loads its encrypted copy when there
    is one and writes it back over an edited Bookmarks; with the copy and its .bak moved aside it loads Bookmarks and
    makes a new copy. Kept, not deleted."""
    suffix = suffix or backup_suffix(profile_dir)
    for name in ENCRYPTED:
        if (profile_dir / name).exists():
            keep_aside(profile_dir / name, profile_dir / f'{name}.{suffix}')


def install(data_dir, profile_dir, by_root, check, replace=False, bar_order=None):
    """bar_order: None keeps the items' own layout (raw restores: new items go last); a tuple (curated sets) places
    new top-level bar items by it and before an existing Archive folder."""
    path = profile_dir / 'Bookmarks'
    if replace:
        sync = sync_on(profile_dir)
        if sync is None:
            raise Failure(f'{profile_dir.name}: cannot tell whether Chrome Sync is on (Preferences is missing or '
                          'unreadable), and Sync would merge the server\'s bookmarks back: open this profile in Chrome '
                          'once and quit Chrome so it writes Preferences, then run again; nothing written')
        if sync:
            raise Failure(f'{profile_dir.name}: Chrome Sync is on, and it would merge the server\'s bookmarks back: turn '
                          'it off (Settings > You and Google) or reset it first, then run again; nothing written')
    if too_deep(by_root):
        raise Failure(f'the set for {profile_dir.name} nests folders deeper than Chrome reads; nothing written')
    stamp = now()
    try:
        data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else empty_bookmarks(stamp)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        raise Failure(f'{profile_dir.name}/Bookmarks is unreadable') from None
    if too_deep(data):
        raise Failure(f'{profile_dir.name}/Bookmarks nests folders deeper than Chrome reads; nothing written')
    if not isinstance(data, dict) or not isinstance(data.get('roots'), dict) or \
            not all(isinstance(data['roots'].get(k), dict) for k in KNOWN_ROOTS):
        raise Failure(f'{profile_dir.name}/Bookmarks lacks the standard roots')
    counts = {'added': 0, 'present': 0}
    ids = iter(range(max_id({'children': list(data['roots'].values())}) + 1, 10 ** 12))
    if replace:  # the profile becomes exactly these items: every root emptied first, then filled
        before = signature(data)
        for key in KNOWN_ROOTS:
            data['roots'][key]['children'] = []
        place(data, by_root, ids, counts, stamp, bar_order)
        after = signature(data)
        old, new = Counter(e for e in before if e[2]), Counter(e for e in after if e[2])  # links only
        counts['removed'] = sum((old - new).values())
        counts['added'] = sum((new - old).values())
        counts['present'] = sum(new.values()) - counts['added']
        counts['reordered'] = before != after and not (counts['added'] or counts['removed'])
    else:
        place(data, by_root, ids, counts, stamp, bar_order)
    if check or not (counts['added'] or counts.get('removed') or counts.get('reordered')):
        if not check and path.exists() and 'checksum' not in data and not backup.chrome_running(data_dir):
            set_aside_encrypted(profile_dir)  # written earlier (or interrupted) and not loaded by Chrome since
        return counts
    if backup.chrome_running(data_dir):  # again: the YubiKey touch may have taken a while
        raise Failure(f'Chrome started meanwhile: quit it and run again (nothing written to {profile_dir.name}; a profile '
                      'printed above as added was written)')
    data.pop('checksum', None)  # Chrome recomputes it, and gives the new nodes GUIDs, when it loads the file
    suffix = backup_suffix(profile_dir)
    if path.exists():
        kept = profile_dir / f'Bookmarks.{suffix}'
        try:
            fd = os.open(kept, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never over an earlier backup
        except FileExistsError:
            raise Failure(f'{profile_dir.name}: {kept.name} already exists; run again (nothing written)') from None
        with os.fdopen(fd, 'wb') as stream, open(path, 'rb') as source:
            shutil.copyfileobj(source, stream)
        os.chmod(kept, 0o600)
    set_aside_encrypted(profile_dir, suffix)  # first: if the write then fails, Chrome loads the Bookmarks there is
    fd, temporary = tempfile.mkstemp(dir=profile_dir, prefix='.Bookmarks.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, indent=3, ensure_ascii=False)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    written = json.loads(path.read_text(encoding='utf-8'))
    if replace and signature(written) != signature(data):
        raise Failure(f'{profile_dir.name}: Bookmarks does not match the curated set after writing')
    left = missing(written, by_root)
    if left:
        raise Failure(f'{profile_dir.name}: {left} links missing after writing')
    return counts


def pick_archive(args):
    if args.archive:
        return args.archive
    if args.machine:
        if not backup.MACHINE.fullmatch(args.machine):
            raise Failure('--machine: lowercase letters, digits and hyphens')
        return args.store / f'{args.machine}.tar.age'
    found = sorted(args.store.glob('*.tar.age'))
    if len(found) != 1:
        raise Failure(f'{len(found)} archives in {args.store}: name one with --machine (make: MACHINE=)')
    return found[0]


def chrome_ready(data_dir):
    """Raise unless Chrome's data is readable here; return False (after saying so) while Chrome runs."""
    try:
        (data_dir / 'Local State').stat()
    except PermissionError as error:
        raise Failure(backup.mac_access_hint(error)) from None
    except OSError:
        pass
    if not (data_dir / 'Local State').is_file():
        raise Failure(f'no Chrome data at {data_dir}: start Chrome once and sign in')
    if backup.chrome_running(data_dir):
        print('chrome-bookmarks-install: running: Chrome holds its profiles; quit Chrome (every window) and run again')
        return False
    return True


# Which curated sets a profile gets when chrome_bookmarks_profiles does not name it: by the machine's profile (work or
# personal, config.yml `profile`) and the account kind. On a work machine the personal profile gets work too, since
# that is where the work may happen.
DEFAULT_SETS = {'work': {'work': ['shared', 'work'], 'personal': ['shared', 'work', 'personal']},
                'personal': {'work': ['shared', 'work'], 'personal': ['shared', 'personal']}}


class ConfigLoader(yaml.SafeLoader):
    """config.yml as data: !unsafe marks a literal string for Ansible, nothing more here."""


ConfigLoader.add_constructor('!unsafe', lambda loader, node: loader.construct_scalar(node))


def read_config(path):
    try:
        data = yaml.load(path.read_text(encoding='utf-8'), Loader=ConfigLoader)  # noqa: S506 (a SafeLoader)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise Failure(f'{path.name} is unreadable ({type(error).__name__})') from None
    return data if isinstance(data, dict) else {}


def curated_targets(data_dir, config, set_names):
    """[(profile directory, label, set names)] to fill. A profile is named in chrome_bookmarks_profiles by its Chrome
    display name, or by the kind of its account (work: redhat.com, personal: gmail.com); unnamed ones of a kind get
    DEFAULT_SETS. [] skips a profile. Returns the list and notes about kinds with no profile."""
    machine = str(config.get('profile') or 'work')
    if machine not in DEFAULT_SETS:
        raise Failure(f'config.yml profile must be work or personal, not {machine[:20]!r}')
    mapping = config.get('chrome_bookmarks_profiles') or {}
    if not isinstance(mapping, dict) or not all(
            isinstance(k, str) and isinstance(v, list) and all(n in set_names for n in v) and len(set(v)) == len(v)
            for k, v in mapping.items()):
        raise Failure(f'chrome_bookmarks_profiles maps a profile name (or work, personal) to a list of sets from '
                      f'{", ".join(set_names)} ([] skips it)')
    try:
        cache = json.loads((data_dir / 'Local State').read_text(encoding='utf-8'))['profile']['info_cache']
    except (OSError, ValueError, KeyError, TypeError):
        cache = {}
    cache = cache if isinstance(cache, dict) else {}
    targets, notes = {}, []
    for key, names in mapping.items():
        if key in ACCOUNTS:
            continue
        dirs = [d for d, info in cache.items() if isinstance(info, dict) and info.get('name') == key
                and (data_dir / d).is_dir()]
        if len(dirs) != 1:
            raise Failure(f'chrome_bookmarks_profiles: {len(dirs)} Chrome profiles are named {key!r}, not one')
        targets[dirs[0]] = (key, names)
    found = profiles_by_key(data_dir)
    for kind in ACCOUNTS:
        names = mapping.get(kind, DEFAULT_SETS[machine][kind])
        dirs = [d for d in found[kind] if d not in targets]
        if not names:
            continue
        if not dirs:
            if not found[kind]:  # profiles of this kind that were all named above need no note
                notes.append(f'{kind}: no Chrome profile signed in to {" or ".join(ACCOUNTS[kind])}; skipped')
        elif len(dirs) > 1:
            raise Failure(f'{len(dirs)} Chrome profiles are signed in to {" or ".join(ACCOUNTS[kind])}: name the one to '
                          'fill in chrome_bookmarks_profiles (by its Chrome name; [] skips the others)')
        else:
            targets[dirs[0]] = (kind, names)
    return [(d, label, names) for d, (label, names) in targets.items() if names], notes


def install_curated(args, data_dir):
    spec = importlib.util.spec_from_file_location('chrome_bookmarks_curated', ROOT / 'scripts/chrome-bookmarks-curated.py')
    curated = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(curated)
    try:
        if args.verify_only or args.extract:
            raise Failure('--curated installs; verify it with chrome-bookmarks-curated.py verify')
        if not chrome_ready(data_dir):
            return 2
        key = curated.one_key(args.recipients, args.identity)
        sets = curated.parse(curated.open_curated(args.store, args.recipients, args.identity, key), 'curated.yml.age')
        targets, notes = curated_targets(data_dir, read_config(args.config), curated.SETS)
        for note in notes:
            print(note)
        if not targets:
            raise Failure('no Chrome profile to fill: sign in, or name profiles in chrome_bookmarks_profiles')
        for directory, label, names in targets:
            counts = install(data_dir, data_dir / directory, {'bookmark_bar': curated.for_sets(sets, names)}, args.check,
                             args.replace, sets.bar_order or ())
            verb = 'would add' if args.check else 'added'
            gone = f', {"would remove" if args.check else "removed"} {counts["removed"]}' if args.replace else ''
            moved = f' ({"would reorder" if args.check else "reordered"})' if counts.get('reordered') else ''
            print(f'{label} (curated: {" + ".join(names)}): profile {directory}: {verb} {counts["added"]}{gone}, '
                  f'{counts["present"]} already in place{moved}' + ('' if args.check else
                  ('; the profile now matches its set exactly' if args.replace else '; every link verified in place')))
        return 0
    except (Failure, curated.Failure, backup.Refused) as error:
        print(f'chrome-bookmarks-install: {error}', file=sys.stderr)
        return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--machine', default=os.environ.get('CHROME_BOOKMARKS_MACHINE') or None)
    parser.add_argument('--archive', type=Path, default=None)
    parser.add_argument('--recipients', type=Path, default=STORE / 'recipients')
    parser.add_argument('--identity', type=Path, default=None)
    parser.add_argument('--chrome-dir', type=Path, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--verify-only', action='store_true')
    mode.add_argument('--extract', type=Path, metavar='DIR')
    parser.add_argument('--replace', action='store_true',
                        help='curated: make each profile exactly its set, removing other links (make a raw backup first: removed links are not kept otherwise)')
    parser.add_argument('--curated', action='store_true', help='install the curated sets (default when no archive is named)')
    parser.add_argument('--store', type=Path, default=STORE, help=argparse.SUPPRESS)
    parser.add_argument('--config', type=Path, default=ROOT / 'config.yml', help=argparse.SUPPRESS)
    args = parser.parse_args()
    data_dir = args.chrome_dir or backup.chrome_dir()
    if args.replace and (args.machine or args.archive):
        parser.error('--replace applies to the curated sets only')
    if args.curated and (args.machine or args.archive):
        parser.error('--curated installs the curated sets: leave out --machine and --archive (make: MACHINE=)')
    if args.curated or not (args.machine or args.archive or args.verify_only or args.extract) and \
            (args.store / 'curated.yml.age').is_file():
        return install_curated(args, data_dir)
    try:
        archive = pick_archive(args)
        if not archive.is_file():
            raise Failure(f'no archive {archive}')
        touches_chrome = not (args.verify_only or args.extract)
        if touches_chrome and not chrome_ready(data_dir):
            return 2
        recipients = backup.recipients_of(args.recipients)
        if args.identity:
            keys = [None]
        else:
            keys = recipient_keys(recipients)
            if not keys:
                raise Failure('no plugged-in YubiKey is listed in recipients: plug in an enrolled key')
        if not args.verify_only:
            keys = keys[:1]  # one key opens it; the others stay untouched
        no_pin = [] if args.identity or can_prompt() else [k for k in keys if k.get('pin') != 'Never']
        for key in no_pin:
            print(f'YubiKey {key["serial"]}: not checked here: it asks for its PIN, which needs a terminal; run '
                  f'make chrome-bookmarks-verify{" MACHINE=" + args.machine if args.machine else ""} in one')
        keys = [k for k in keys if k not in no_pin]
        if not keys:
            raise Failure('every plugged-in listed key needs a PIN and there is no terminal: run this in a terminal')
        opened, failed_keys = [], []
        for key in keys:
            try:
                manifest, sets, members = open_archive(archive, args.identity, args.recipients, key)
            except Failure as error:
                if not (args.verify_only and key):
                    raise
                hint = ': retry it (touch within ~15 s)' if str(error).startswith('cannot decrypt') else ''
                print(f'YubiKey {key["serial"]}: failed ({error}); not checked{hint}')
                failed_keys.append(key)
                continue
            opened.append(key)
            total = sum(e['links'] for e in manifest['profiles'].values())
            who = f'YubiKey {key["serial"]}' if key else 'the given identity'
            print(f'{archive.name}: {who} opens it; verified: {len(manifest["profiles"])} profiles, {total} links (work '
                  f'{manifest["sets"]["work"]}, personal {manifest["sets"]["personal"]}); every file and link matches the '
                  'manifest')
        if args.verify_only and not args.identity:
            opened = {k['recipient'] for k in opened}
            unchecked = [backup.recipient_tag(r) or r[:16] for r in recipients if r not in opened]
            if unchecked:
                print(f'not checked: {", ".join(unchecked)} (not plugged in, or no terminal for its PIN): the backup is '
                      'safe to rely on once every listed key has opened it')
            else:
                print(f'all {len(recipients)} listed keys open the archive: safe to rely on')
            if failed_keys or not opened:
                return 1
        if args.extract:
            args.extract.mkdir(mode=0o700, parents=True, exist_ok=False)
            base = args.extract.resolve()
            for name, data in members.items():
                if name.startswith('profiles/'):
                    target = (base / name).resolve()
                    if base not in target.parents:  # verify() already refuses such names; never write outside anyway
                        raise Failure(f'archive member {name[:80]!r} points outside {args.extract}')
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(data)
            print(f'raw files in {args.extract}/profiles/: copy one over a closed profile\'s Bookmarks to restore it as is. '
                  f'They are plaintext: delete {args.extract} when done')
            return 0
        if args.verify_only:
            return 0
        found, failed = profiles_by_key(data_dir), False
        for key in ('work', 'personal'):
            by_root = sets.get(key) or {}
            if not by_root:
                continue
            dirs = found[key]
            if len(dirs) != 1:
                print(f'{key}: {"no" if not dirs else len(dirs)} Chrome profile(s) signed in to '
                      f'{" or ".join(ACCOUNTS[key])}: sign in to exactly one, then run again')
                failed = True
                continue
            counts = install(data_dir, data_dir / dirs[0], by_root, args.check)
            verb = 'would add' if args.check else 'added'
            print(f'{key}: profile {dirs[0]}: {verb} {counts["added"]}, {counts["present"]} already in place'
                  + ('' if args.check else '; every link verified in place'))
        return 1 if failed else 0
    except Failure as error:
        print(f'chrome-bookmarks-install: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
