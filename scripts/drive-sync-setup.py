#!/usr/bin/env python3
"""Probe for the owner-todo step `drive-sync-setup` (scripts/owner-actions.yml, docs/drive-sync.md): is Drive sync set up here?

Needs no root and no network: it reads `profile` and `drive_sync_accounts` from config.yml and runs `drive-sync status --local`,
which lists the remotes in the rclone config and whether each has a token line (it never prints a token and never asks Drive).
Exit status: 0 nothing to do (work profile, which never syncs, or every account has a token), 1 the owner still has to set it up
(no accounts, the command not deployed yet, or an account not set up or not authorized), 2 cannot tell (unreadable config.yml,
a status that failed, timed out or said anything else).
"""
import argparse
import os
from pathlib import Path
import signal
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
        process = subprocess.Popen([str(command), 'status', '--local'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                   errors='replace', stdin=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError:
        print('the drive-sync command is not deployed: make apply CHUNK=drive_sync')
        return 1
    except (OSError, ValueError):
        print('drive-sync status did not run')
        return 2
    try:
        out, _ = process.communicate(timeout=WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)  # bash and any rclone it started
        except ProcessLookupError:  # it ended just now
            pass
        process.communicate()
        print('drive-sync status gave no answer in time')
        return 2
    lines = out.splitlines()
    for line in lines:
        if 'not authorized' in line or 'not set up' in line:
            print(line.strip()[:160])
            return 1
    # Done only on a clean exit that names every account with a token. A failing command (rclone missing, an unreadable rclone
    # config), a refused or unreachable Drive, or text this probe does not know is never taken for done.
    if process.returncode == 0 and all(any(line.startswith(f'{a}: token present') for line in lines) for a in accounts):
        return 0
    print((lines[-1].strip()[:160] if lines else f'drive-sync status exited {process.returncode} with no answer'))
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--config', type=Path, default=ROOT / 'config.yml')
    parser.add_argument('--drive-sync', type=Path, default=Path.home() / '.local/bin/drive-sync', help='the drive-sync command (for tests)')
    args = parser.parse_args(argv)
    sys.exit(check(args.config, args.drive_sync))


if __name__ == '__main__':
    main()
