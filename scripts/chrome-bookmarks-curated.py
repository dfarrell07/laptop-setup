#!/usr/bin/env python3
"""Curated Chrome bookmarks: shared, work and personal sets, kept encrypted in chrome-bookmarks/curated.yml.age.

Usage: chrome-bookmarks-curated.py check FILE | seal FILE | edit | decrypt --out FILE | verify
       [--identity FILE] [--recipients FILE] [--store DIR]

The plaintext is YAML, `chrome_bookmarks:` with the sets `shared`, `work` and `personal` (at least one), each a list
in the local_bookmarks.yml item schema (name and url, or folder and items), and optionally
`chrome_bookmarks_bar_order:`, top-level bar names in the order the bar shows them (unlisted ones after, a top-level
Archive folder always last). A work profile gets shared + work, a personal profile shared + personal
(chrome-bookmarks-install.py). No URL may be in more than one set: a link both kinds of profile need belongs in shared.

check validates a plaintext file. seal validates it and encrypts it with age to every key in chrome-bookmarks/recipients
(public keys: no YubiKey needed), writing curated.yml.age and curated.counts.json (counts and the SHA-256 only).
edit decrypts with a plugged-in YubiKey (one touch) into a private temporary directory (tmpfs /run/user/<uid> where
there is one), opens $VISUAL or $EDITOR, validates (reopening the editor on an error) and seals the result if it
changed; the plaintext is deleted. decrypt writes the plaintext to FILE, which must be outside the repository or
gitignored. verify decrypts with each plugged-in listed key and validates the result. Prints counts, never links.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import time

import yaml

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / 'chrome-bookmarks'
SETS = ('shared', 'work', 'personal')
ORDER = 'chrome_bookmarks_bar_order'  # optional: top-level bar names in the order the bar shows them


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _module('chrome_bookmarks', 'scripts/chrome-bookmarks.py')
render.REDACT = True  # an agent may run these: errors name places, never contents
install = _module('chrome_bookmarks_install', 'scripts/chrome-bookmarks-install.py')
backup = install.backup


class Failure(Exception):
    pass


class Sets(dict):
    """{set: items}, plus bar_order: the chrome_bookmarks_bar_order names (empty when not given)."""
    bar_order = ()


def links(items):
    for item in items:
        if 'folder' in item:
            yield from links(item['items'])
        else:
            yield item['url']


def parse(text, where):
    """The validated sets of a curated plaintext: {set: items}, with .bar_order."""
    try:  # YAML's own messages quote the offending line: name only the problem and its place
        data = yaml.load(text, Loader=render.UniqueKeyLoader)  # noqa: S506 (a SafeLoader)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark
        at = f' at line {mark.line + 1}, column {mark.column + 1}' if mark else ''
        raise Failure(f'{where}: not valid YAML ({error.problem}{at})') from None
    except yaml.YAMLError:
        raise Failure(f'{where}: not valid YAML') from None
    order = ()
    if isinstance(data, dict) and ORDER in data:
        order = data.pop(ORDER)
        if not isinstance(order, list) or not all(isinstance(n, str) and n.strip() for n in order) \
                or len(set(order)) != len(order) or install.ARCHIVE in order:
            raise Failure(f'{where}: {ORDER} is a list of unique, non-empty top-level bar names, without '
                          f'{install.ARCHIVE} (always last)')
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    try:
        sets = Sets(render.load_text(text, where))
    except render.Invalid as error:
        raise Failure(str(error)) from None
    unknown = sorted(set(sets) - set(SETS))
    if unknown:
        raise Failure(f'{where}: sets are {", ".join(SETS)} only, not {", ".join(unknown)}')
    owner = {}
    for name, items in sets.items():
        for url in set(links(items)):
            if url in owner:
                raise Failure(f'{where}: a link is in both {owner[url]} and {name} (one set per link: shared for both)')
            owner[url] = name
    sets.bar_order = tuple(order)
    return sets


def combine(*lists):
    """One item list from several: same-named folders at the same level merge (the first one's place), links append."""
    out = []
    for items in lists:
        for item in items:
            if 'folder' in item:
                same = next((o for o in out if 'folder' in o and o['folder'] == item['folder']), None)
                if same:
                    same['items'] = combine(same['items'], item['items'])
                    continue
                item = {'folder': item['folder'], 'items': combine(item['items'])}
            out.append(dict(item))
    return out


def arrange(items, order=()):
    """Top-level bar items: those named in order first, in its order (names not present skipped), then the rest in
    their own order, then a folder named Archive last. Nested folders are not moved."""
    rank = {n: i for i, n in enumerate(order)}

    def key(pair):
        i, item = pair
        name = item.get('folder', item.get('name'))
        if 'folder' in item and name == install.ARCHIVE:
            return (2, 0, i)
        return (0, rank[name], i) if name in rank else (1, 0, i)
    return [item for _, item in sorted(enumerate(items), key=key)]


def for_sets(sets, names):
    """The items of the named sets, in the order shared, work, personal (same-named folders merged), arranged for the
    bar by the sets' bar_order with Archive last."""
    merged = combine(*(sets.get(name) or [] for name in SETS if name in names))
    return arrange(merged, getattr(sets, 'bar_order', ()))


def committable(path):
    """Would git pick this path up? Asked of the work tree the path is in (any checkout, any letter case), if any."""
    path = path.absolute()
    parent = next(p for p in path.parents if p.is_dir())
    top = subprocess.run(['git', '-C', str(parent), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
    if top.returncode:
        return False  # not in a git work tree
    result = subprocess.run(['git', '-C', str(parent), 'check-ignore', '-q', str(path)], capture_output=True)
    return result.returncode != 0


def private_dir():
    base = Path(f'/run/user/{os.getuid()}')  # tmpfs on systemd Linux; macOS has none, so its per-user TMPDIR (0700)
    return Path(tempfile.mkdtemp(prefix='curated-bookmarks-', dir=base if base.is_dir() else None))


def seal(text, store, recipients_file):
    sets = parse(text, 'curated bookmarks')
    recipients = backup.recipients_of(recipients_file)
    if len(recipients) < 2:
        raise Failure(f'{recipients_file} lists {len(recipients)} recipient(s): at least two, so one lost key cannot '
                      'lose the curated set')
    out = store / 'curated.yml.age'
    store.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=store, prefix='.curated.yml.age.')
    os.close(fd)
    try:
        cmd = ['age', '--encrypt', '-o', temporary] + [a for r in recipients for a in ('-r', r)]
        result = subprocess.run(cmd, input=text.encode('utf-8'), capture_output=True)
        if result.returncode:
            raise Failure(f'age failed: {result.stderr.decode(errors="replace").strip()[:200]}')
        backup.check_header(Path(temporary).read_bytes(), recipients)
        os.chmod(temporary, 0o644)  # ciphertext, committed to the repository
        os.replace(temporary, out)
    finally:
        Path(temporary).unlink(missing_ok=True)
    counts = {name: len(list(links(sets.get(name) or []))) for name in SETS}
    public = {'created': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
              'archive_sha256': backup.sha(out.read_bytes()), 'recipients': len(recipients), 'sets': counts}
    (store / 'curated.counts.json').write_text(json.dumps(public, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    return counts, len(recipients)


def open_curated(store, recipients_file, identity, key=None):
    """Decrypt curated.yml.age (checked against recipients and its counts file); return its plaintext."""
    archive = store / 'curated.yml.age'
    if not archive.is_file():
        raise Failure(f'no {archive}: seal a curated file first')
    data = archive.read_bytes()
    try:
        backup.check_header(data, backup.recipients_of(recipients_file))
    except backup.Refused as error:
        raise Failure(f'{archive.name}: {error}') from None
    counts = store / 'curated.counts.json'
    if not counts.is_file() or json.loads(counts.read_text(encoding='utf-8')).get('archive_sha256') != backup.sha(data):
        raise Failure(f'{archive.name} does not match the SHA-256 in {counts.name}')
    try:
        text = install.decrypt(archive, identity, key).decode('utf-8')
    except install.Failure as error:
        raise Failure(str(error)) from None
    except UnicodeDecodeError:
        raise Failure(f'{archive.name}: not UTF-8 text') from None
    parse(text, archive.name)
    return text


def one_key(recipients_file, identity):
    if identity:
        return None
    keys = install.recipient_keys(backup.recipients_of(recipients_file))
    if not keys:
        raise Failure('no plugged-in YubiKey is listed in recipients: plug in an enrolled key')
    return keys[0]


def _raise_exit(signum, frame):
    raise SystemExit(128 + signum)  # so the finally below deletes the plaintext when the terminal closes


def edit(args):
    for signum in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, _raise_exit)
    text = open_curated(args.store, args.recipients, args.identity, one_key(args.recipients, args.identity))
    directory = private_dir()
    path = directory / 'curated.yml'
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(text)
        editor = shlex.split(os.environ.get('VISUAL') or os.environ.get('EDITOR') or 'vi')
        if Path(editor[0]).name in ('vi', 'vim', 'nvim'):  # no swap, undo, backup or viminfo copy of the plaintext
            editor += ['-n', '-i', 'NONE', '--cmd', 'set clipboard= noswapfile noundofile nobackup nowritebackup']
        while True:
            started = time.monotonic()
            if subprocess.run(editor + [str(path)]).returncode:
                raise Failure('the editor failed: nothing sealed')
            new = path.read_text(encoding='utf-8')
            if new == text and time.monotonic() - started < 2:
                raise Failure('the editor returned at once without a change: use one that waits until the file is '
                              'closed (code --wait, subl -w), or a terminal editor; nothing sealed')
            try:
                parse(new, 'curated.yml')
                break
            except Failure as error:
                print(f'chrome-bookmarks-curated: {error}', file=sys.stderr)
                try:
                    again = input('Edit again? [Y/n] ').strip().lower() != 'n'
                except EOFError:  # no terminal to answer on
                    again = False
                if not again:
                    raise Failure('not valid: nothing sealed') from None
        if new == text:
            print('unchanged: nothing sealed')
            return 0
        counts, n = seal(new, args.store, args.recipients)
        print(f'sealed: {summary(counts)}; encrypted to {n} recipients. Commit chrome-bookmarks/curated.*')
        return 0
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def summary(counts):
    return ', '.join(f'{name} {counts[name]}' for name in SETS)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('command', choices=('check', 'seal', 'edit', 'decrypt', 'verify'))
    parser.add_argument('file', nargs='?', type=Path,
                        default=Path(os.environ['CHROME_BOOKMARKS_FILE']) if os.environ.get('CHROME_BOOKMARKS_FILE') else None)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--identity', type=Path)
    parser.add_argument('--recipients', type=Path, default=STORE / 'recipients')
    parser.add_argument('--store', type=Path, default=STORE)
    args = parser.parse_args()
    try:
        if args.command in ('check', 'seal'):
            if not args.file:
                raise Failure(f'{args.command} needs the plaintext FILE')
            try:
                text = args.file.read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError) as error:
                raise Failure(f'{args.file}: {error}') from None
            if committable(args.file):
                if args.command == 'seal':
                    raise Failure(f'{args.file} is in a git work tree and not ignored: keep the plaintext outside the '
                                  'repository or in a gitignored file (curated.yml is ignored everywhere)')
                print(f'warning: {args.file} is in a git work tree and not ignored: do not commit it', file=sys.stderr)
            if args.command == 'check':
                sets = parse(text, str(args.file))
                print(f'valid: {summary({n: len(list(links(sets.get(n) or []))) for n in SETS})}')
                return 0
            counts, n = seal(text, args.store, args.recipients)
            print(f'sealed: {summary(counts)}; encrypted to {n} recipients: {args.store / "curated.yml.age"}. Delete the '
                  'plaintext when done')
            return 0
        if args.command == 'edit':
            return edit(args)
        if args.command == 'decrypt':
            if not args.out:
                raise Failure('decrypt needs --out FILE')
            if committable(args.out):
                raise Failure(f'{args.out} is in the repository and not gitignored: the plaintext would be committable')
            text = open_curated(args.store, args.recipients, args.identity, one_key(args.recipients, args.identity))
            fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(text)
            print(f'plaintext in {args.out} (0600): seal it again with seal, then delete it')
            return 0
        # verify: every plugged-in listed key, each opening and validating the curated set
        recipients = backup.recipients_of(args.recipients)
        keys = [None] if args.identity else install.recipient_keys(recipients)
        if not keys:
            raise Failure('no plugged-in YubiKey is listed in recipients: plug in every enrolled key')
        opened = []
        for key in keys:
            try:
                sets = parse(open_curated(args.store, args.recipients, args.identity, key), 'curated.yml.age')
            except Failure as error:
                print(f'{"YubiKey " + key["serial"] if key else "identity"}: failed ({error})')
                continue
            opened.append(key)
            counts = Counter({n: len(list(links(sets.get(n) or []))) for n in SETS})
            print(f'curated.yml.age: {"YubiKey " + key["serial"] if key else "the given identity"} opens it; valid: '
                  f'{summary(counts)}')
        if args.identity:
            return 0 if opened else 1
        missing = [backup.recipient_tag(r) or r[:16] for r in recipients if r not in {k['recipient'] for k in opened}]
        if missing:
            print(f'not checked: {", ".join(missing)}: safe to rely on once every listed key has opened it')
        else:
            print(f'all {len(recipients)} listed keys open it: safe to rely on')
        return 0 if opened and len(opened) == len(keys) else 1
    except (Failure, backup.Refused) as error:
        print(f'chrome-bookmarks-curated: {error}', file=sys.stderr)
        return 1
    except ValueError:
        print('chrome-bookmarks-curated: chrome-bookmarks/curated.counts.json is not valid JSON', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
