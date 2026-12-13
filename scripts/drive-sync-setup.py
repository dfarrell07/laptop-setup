#!/usr/bin/env python3
"""Probe for the owner-todo step `drive-sync-setup` (scripts/owner-actions.yml, docs/drive-sync.md): is Drive sync set up here?

Needs no root and reads no credential: only `profile` and `drive_sync_accounts` from config.yml, and the text that
`drive-sync status` prints (it says "not set up" or "not authorized" per account without touching the network; for an
authorized account it asks Drive how much space is used, which is why the wait is short).
Exit status: 0 nothing to do (work profile, which never syncs, or every account authorized), 1 the owner still has to set it up
(no accounts, the command not deployed yet, or an account not set up or not authorized), 2 cannot tell (unreadable config.yml,
a status that gave no answer in time).
"""
import argparse
from pathlib import Path
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parent.parent
WAIT_SECONDS = 3


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor('!unsafe', lambda loader, node: loader.construct_scalar(node))  # a plain string for Ansible too


def check(config_path, command):
    try:
        config = yaml.load(config_path.read_text(), Loader=_Loader) or {}  # noqa: S506 - SafeLoader subclass
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        print('config.yml cannot be read')
        return 2
    if not isinstance(config, dict):
        print('config.yml is not a mapping')
        return 2
    if config.get('profile', 'work') != 'personal':  # the default is work, which never syncs personal Drive
        return 0
    accounts = config.get('drive_sync_accounts') or []
    if not isinstance(accounts, list) or not all(isinstance(a, str) for a in accounts):
        print('drive_sync_accounts is not a list of names')
        return 2
    if not accounts:
        print('no drive_sync_accounts in config.yml')
        return 1
    try:
        done = subprocess.run([str(command), 'status'], capture_output=True, text=True, errors='replace', timeout=WAIT_SECONDS,
                              stdin=subprocess.DEVNULL)
        out = done.stdout
    except FileNotFoundError:
        print('the drive-sync command is not deployed: make apply CHUNK=drive_sync')
        return 1
    except subprocess.TimeoutExpired as error:
        out = error.stdout.decode(errors='replace') if isinstance(error.stdout, bytes) else error.stdout or ''
        if 'not authorized' not in out and 'not set up' not in out:
            print('drive-sync status gave no answer in time')
            return 2
    except (OSError, ValueError, subprocess.SubprocessError):
        print('drive-sync status did not run')
        return 2
    for line in out.splitlines():
        if 'not authorized' in line or 'not set up' in line:
            print(line.strip()[:160])
            return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--config', type=Path, default=ROOT / 'config.yml')
    parser.add_argument('--drive-sync', type=Path, default=Path.home() / '.local/bin/drive-sync', help='the drive-sync command (for tests)')
    args = parser.parse_args(argv)
    sys.exit(check(args.config, args.drive_sync))


if __name__ == '__main__':
    main()
