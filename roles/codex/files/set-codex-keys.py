#!/usr/bin/env python3
"""Set top-level keys in a Codex config.toml, leaving every other line alone.

Usage: set-codex-keys.py CONFIG_TOML [--check] [--drop=KEY=JSON_VALUE...] KEY=JSON_VALUE...

--drop removes a top-level KEY whose value is exactly JSON_VALUE (one laptop-setup seeded and has since retired) and
leaves any other value, which the user set, alone.

The result must parse to the old contents plus exactly these keys, or the file is left alone. Only the part of
the file before the first [table] header is top level, so a key of the same name inside a table
(for example [profiles.x]) is never touched. Prints "changed" or "unchanged"; creates the file if it is missing.
"""
import json
import os
import re
import sys
import tempfile

import tomllib  # Python 3.11+; Ansible's own Python runs this helper


def main(argv):
    args = [a for a in argv[1:] if a != '--check' and not a.startswith('--drop=')]
    drops = [a[len('--drop='):] for a in argv[1:] if a.startswith('--drop=')]
    check = '--check' in argv
    if len(args) < 2 or not all('=' in a for a in args[1:] + drops):
        sys.exit('set-codex-keys: usage: CONFIG_TOML [--check] [--drop=KEY=JSON_VALUE...] KEY=JSON_VALUE...')
    path = os.path.realpath(args[0])
    wanted, values, retired = {}, {}, {}
    for pair in drops:
        key, value = pair.split('=', 1)
        if not re.fullmatch(r'[A-Za-z0-9_-]+', key):
            sys.exit('set-codex-keys: invalid key %r' % key)
        retired.setdefault(key, []).append(json.loads(value))
    for pair in args[1:]:
        key, value = pair.split('=', 1)
        if not re.fullmatch(r'[A-Za-z0-9_-]+', key):
            sys.exit('set-codex-keys: invalid key %r' % key)
        values[key] = json.loads(value)
        wanted[key] = '%s = %s' % (key, json.dumps(values[key]))
    before = os.stat(path) if os.path.exists(path) else None
    if before:
        with open(path, encoding='utf-8') as handle:
            old = handle.read()
    else:
        old = ''
    lines = old.splitlines()
    head_end = next((i for i, line in enumerate(lines) if re.match(r'\s*\[', line)), len(lines))
    head, tail = lines[:head_end], lines[head_end:]
    # A duplicate key would not parse, so the first match is the only one. Missing keys go after the leading comment
    # and blank lines: that point is always top level, even when a later multi-line value has a line starting with
    # "[". Line endings become LF.
    try:
        current = tomllib.loads(old)
    except tomllib.TOMLDecodeError:
        current = {}
    dropped = [k for k, vs in retired.items() if k not in values and k in current and current[k] in vs]
    for key in dropped:
        pattern = re.compile(r'\s*%s\s*=' % re.escape(key))
        head = [line for line in head if not pattern.match(line)]
    end = next((i for i, line in enumerate(head) if line.strip() and not line.lstrip().startswith('#')), len(head))
    for key, line in wanted.items():
        pattern = re.compile(r'\s*%s\s*=' % re.escape(key))
        match = next((i for i, existing in enumerate(head) if pattern.match(existing)), None)
        if match is None:
            head.insert(end, line)
            end += 1
        else:
            head[match] = line
    new = '\n'.join(head + tail) + '\n'
    # The edit must change exactly these keys: a key-like line inside a multi-line string, a quoted or dotted key,
    # or a table header inside an array would otherwise slip through a parse-only check.
    try:
        ok = tomllib.loads(new) == {k: v for k, v in dict(tomllib.loads(old), **values).items() if k not in dropped}
    except tomllib.TOMLDecodeError:
        ok = False
    if not ok:
        sys.exit('set-codex-keys: could not set %s safely in %s; set them by hand' % (', '.join(values), path))
    changed = new != old
    if changed and not check:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.config-')
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(new)
        os.chmod(tmp, 0o600)
        now = os.stat(path) if os.path.exists(path) else None
        if (now is None) != (before is None) or (now and (now.st_mtime_ns, now.st_size, now.st_ino) !=
                                                  (before.st_mtime_ns, before.st_size, before.st_ino)):
            os.unlink(tmp)
            return False  # written meanwhile: merge again
        os.replace(tmp, path)
    print('changed' if changed else 'unchanged')


if __name__ == '__main__':
    for _ in range(5):
        if main(sys.argv) is not False:
            break
    else:
        sys.exit('set-codex-keys: the config file keeps changing; nothing was written')
