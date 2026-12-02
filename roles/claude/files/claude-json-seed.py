#!/usr/bin/env python3
"""Seed top-level keys in a Claude Code state file (.claude.json) only where they are absent.

Usage: claude-json-seed.py STATE_FILE [--check] KEY=JSON...

Never changes or removes a key that is already there, so a choice made in /config wins. A missing state file is left
missing (Claude creates it on first run; the next provisioning run seeds it). Claude rewrites the file while running,
so the write is skipped, not forced, when the file changes between reading and replacing it (the same pattern as
roles/common/files/agent-trust.py). Prints "changed", "unchanged", "missing" or "busy".
"""
import json
import os
import sys
import tempfile


def main(argv):
    args = [a for a in argv[1:] if a != '--check']
    check = '--check' in argv
    if len(args) < 2 or any('=' not in a for a in args[1:]):
        sys.exit('claude-json-seed: usage: STATE_FILE [--check] KEY=JSON...')
    path = os.path.realpath(args[0])
    try:
        seeds = {key: json.loads(value) for key, value in (a.split('=', 1) for a in args[1:])}
    except ValueError as error:
        sys.exit('claude-json-seed: a value is not JSON (%s)' % error)
    if not os.path.exists(path):
        print('missing')
        return
    before = os.stat(path)
    with open(path, encoding='utf-8') as handle:
        old = handle.read()
    try:
        data = json.loads(old)
    except ValueError as error:
        sys.exit('claude-json-seed: %s does not parse (%s); left unchanged' % (path, error))
    if not isinstance(data, dict):
        sys.exit('claude-json-seed: %s is not a JSON object; left unchanged' % path)
    missing = {key: value for key, value in seeds.items() if key not in data}
    if missing and not check:
        new = json.dumps(dict(data, **missing), indent=2, ensure_ascii=False) + '\n'
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.claude-json-seed-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(new)
            os.chmod(tmp, 0o600)
            now = os.stat(path)
            if (now.st_mtime_ns, now.st_size, now.st_ino) != (before.st_mtime_ns, before.st_size, before.st_ino):
                print('busy')  # a running session rewrote it; the next run seeds it
                return
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    print('changed' if missing else 'unchanged')


if __name__ == '__main__':
    main(sys.argv)
