#!/usr/bin/env python3
"""Describe the personal2 account homes for removal on a work machine, without reading any file.

Usage: personal2-homes.py PATH... --used USED_HOME...

Prints a JSON list with one object per PATH: {"path", "kind", "data"}. kind is absent, link (a symlink: only the link
is removed, never what it points to), dir or file. data lists the user data found in it ("projects/: 12 files,
3.4 MB"). Count every nonempty file except known login and cache files. Configuration and instructions
may contain local edits, even when originally seeded by a role. Only names, types and sizes are looked at. A
directory that cannot be listed counts as data, so a removal never goes ahead blind.

Exits non-zero, printing nothing on stdout, when a USED_HOME (a Claude, Codex or agy home this machine uses) resolves
to or inside what removing a PATH would delete, or that resolves inside a USED_HOME: through a symlink (~/.gemini
pointing at ~/.gemini-per2) or nesting (a home configured as ~/.codex-personal2/x). Both the resolved paths and file
identity (os.path.samestat over every ancestor) are compared, so a name differing only in case on a case-insensitive
filesystem (APFS: ~/.GEMINI-PER2 is ~/.gemini-per2) is caught too. Nothing is removed then.
"""
import json
import os
import sys

# Exact paths relative to a home. An unknown file requires explicit consent to delete.
GENERATED = {'.credentials.json', 'auth.json', 'tmp/bin/rg'}


def describe(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {'path': path, 'kind': 'absent', 'data': []}
    if os.path.islink(path):
        return {'path': path, 'kind': 'link', 'data': []}
    if not os.path.isdir(path):
        return {'path': path, 'kind': 'file', 'data': [f'a {st.st_size}-byte file'] if st.st_size else []}
    found, errors = {}, []
    for top, dirs, files in os.walk(path, onerror=errors.append, followlinks=False):
        rel = os.path.relpath(top, path)
        for name in files + [d for d in dirs if os.path.islink(os.path.join(top, d))]:
            relative = name if rel == '.' else os.path.join(rel, name)
            if relative in GENERATED and not os.path.islink(os.path.join(top, name)):
                continue
            marker = relative.split(os.sep, 1)[0] + ('/' if rel != '.' else '')
            try:
                size = os.lstat(os.path.join(top, name)).st_size
            except OSError as error:
                errors.append(error)
                continue
            if size:
                count, total = found.get(marker, (0, 0))
                found[marker] = (count + 1, total + size)
    data = [f'{m}: {c} file{"s" if c != 1 else ""}, '
            f'{t / 1e6:.1f} MB' for m, (c, t) in sorted(found.items())]
    data += [f'unreadable: {os.path.relpath(getattr(e, "filename", "") or path, path)}' for e in errors[:3]]
    return {'path': path, 'kind': 'dir', 'data': data}


def normalize(path):
    return os.path.expanduser(path).rstrip('/') or '/'


def removed(path):
    """What removing path deletes: the entry itself (a symlink is unlinked, not followed), its parents resolved."""
    path = os.path.abspath(normalize(path))
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def inside(child, parent):
    return os.path.commonpath([child, parent]) == parent


def ancestors(path):
    """path and each directory above it, up to /."""
    while True:
        yield path
        parent = os.path.dirname(path)
        if parent == path:
            return
        path = parent


def stat_or_none(path):
    try:
        return os.stat(path)
    except OSError:
        return None


def same_file_within(child, parent_stat):
    """Whether child, or a directory above it, is the file parent_stat describes (case folding, hard links)."""
    for path in ancestors(child):
        st = stat_or_none(path)
        if st is not None and os.path.samestat(st, parent_stat):
            return True
    return False


def main(argv):
    args = argv[1:]
    if '--used' not in args:
        sys.exit('personal2-homes: usage: PATH... --used USED_HOME...')
    index = args.index('--used')
    paths, used = args[:index], [normalize(u) for u in args[index + 1:] if u]
    if not paths:
        sys.exit('personal2-homes: usage: PATH... --used USED_HOME...')
    clashes = []
    for path in paths:
        target = removed(path)
        for home in used:
            resolved = os.path.realpath(home)
            # what removing a real directory deletes; a symlink target is only unlinked
            target_stat = None if os.path.islink(target) else stat_or_none(target)
            home_stat = stat_or_none(resolved)
            if (inside(resolved, target) or inside(target, resolved)
                    or (target_stat is not None and same_file_within(resolved, target_stat))
                    or (home_stat is not None and same_file_within(
                        os.path.dirname(target) if os.path.islink(target) else target, home_stat))):
                clashes.append(f'{home} (resolves to {resolved}) and {path}')
    if clashes:
        sys.exit('SECURITY: refusing to remove personal2 homes: a home this machine uses resolves to, into or around '
                 'one: ' + '; '.join(clashes) + '. Nothing was removed.')
    print(json.dumps([describe(path) for path in paths]))


if __name__ == '__main__':
    main(sys.argv)
