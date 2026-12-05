#!/usr/bin/env python3
"""Exit 0 if existing Git files mention signing, 1 if absent, 2 on inspection errors.

Read text conservatively, including comments and disabled settings. Use Git only
to decode config keys and include paths, never to evaluate includeIf conditions.
No config, helpers or includes are executed, and no files are written.
"""
import os
from pathlib import Path
import re
import subprocess
import sys


SIGNING = re.compile(rb'gpgsign|signingkey|gpg\.format', re.I)
INCLUDE = re.compile(r'include(?:if\..*)?\.path\Z', re.I)


def mentions_signing(home):
    directory = home / '.config/git'
    pending = [(home / '.gitconfig', True), (directory / 'config', True)]
    seen_directories = set()

    def unreadable(error):
        raise error

    # Follow directory symlinks too, while bounding cycles by their real paths.
    walk = os.walk(directory, followlinks=True, onerror=unreadable) if directory.exists() else ()
    for parent, dirs, files in walk:
        real = Path(parent).resolve()
        if real in seen_directories:
            dirs[:] = []
            continue
        seen_directories.add(real)
        pending.extend((Path(parent) / name, False) for name in files)

    seen_files = set()
    while pending:
        path, config = pending.pop()
        # Relative includes are based on the supplied config path, even when it
        # is a symlink. Resolve only the identity used to bound include cycles.
        identity = (path.resolve(), path.parent.resolve(), config)
        if not path.exists() or identity in seen_files:
            continue
        seen_files.add(identity)
        if SIGNING.search(path.read_bytes()):
            return True
        parsed = subprocess.run(['git', 'config', '--no-includes', '--null', '--file', str(path), '--list'],
                                capture_output=True, check=False)
        if parsed.returncode:
            # The Git directory also contains hooks, helpers and non-config data.
            if config:
                raise ValueError('cannot parse an existing Git config or include')
            continue
        for entry in parsed.stdout.split(b'\0'):
            key, _, value = entry.partition(b'\n')
            name = os.fsdecode(key)
            if name.lower() == 'gpg.format':
                return True
            if INCLUDE.fullmatch(name):
                target = os.fsdecode(value)
                if target.startswith('~/'):
                    included = home / target[2:]
                else:
                    included = Path(target).expanduser()
                if not included.is_absolute():
                    included = path.parent / included
                pending.append((included, True))
    return False


if __name__ == '__main__':
    try:
        sys.exit(0 if mentions_signing(Path(sys.argv[1])) else 1)
    except (OSError, ValueError, RuntimeError) as error:
        print('Cannot inspect existing Git signing configuration: ' + str(error), file=sys.stderr)
        sys.exit(2)
