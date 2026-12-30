#!/usr/bin/env python3
"""Remove a retired seeded `model` from an agy settings.json, leaving everything else alone.

Usage: drop-agy-model.py SETTINGS_JSON [--check] RETIRED_MODEL...

agy owns the file: the key goes only when its value is exactly one this role seeded before and agy has since dropped,
so agy falls back to its own current default. A missing file, one that is not a JSON object, or any other model is
left as it is. Prints "changed" or "unchanged".
"""
import json
import os
import sys
import tempfile


def main(argv):
    args = [a for a in argv[1:] if a != '--check']
    check = '--check' in argv
    if len(args) < 2:
        sys.exit('drop-agy-model: usage: SETTINGS_JSON [--check] RETIRED_MODEL...')
    path, retired = os.path.realpath(args[0]), args[1:]
    try:
        before = os.stat(path)
        with open(path, encoding='utf-8') as handle:
            settings = json.load(handle)
    except (OSError, ValueError):
        settings = None
    if not isinstance(settings, dict) or settings.get('model') not in retired:
        print('unchanged')
        return
    del settings['model']
    if not check:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.settings-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(settings, handle, indent=2)
                handle.write('\n')
            os.chmod(tmp, 0o600)
            now = os.stat(path)
            if (now.st_mtime_ns, now.st_size, now.st_ino) != (before.st_mtime_ns, before.st_size, before.st_ino):
                os.unlink(tmp)
                print('unchanged')  # agy wrote meanwhile: the next apply retries
                return
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    print('changed')


if __name__ == '__main__':
    main(sys.argv)
