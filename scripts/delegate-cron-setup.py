#!/usr/bin/env python3
"""Probe for the owner-todo step `delegate-cron-sign` (scripts/owner-actions.yml, docs/delegate-cron.md): is the catalog signed?

Needs no root, no network and no touch: it reads `delegate_cron_enabled` from config.yml and runs `delegate-cron verify`, which
checks the catalog signature with ssh-keygen -Y verify alone.
Exit status: 0 nothing to do (delegate-cron off here, or the catalog is signed and current), 1 the owner still has to sign it
(`verify` exited 1: unsigned, stale or a changed prompt), 2 cannot tell (unreadable config.yml, the command not deployed yet
(an agent applies the chunk, no sudo, no touch), or a verify that failed, timed out or exited any other way).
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
TRUE_WORDS = ('true', 'yes', 'on', '1')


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
    if str(config.get('delegate_cron_enabled', False)).strip().lower() not in TRUE_WORDS:
        return 0
    try:
        process = subprocess.Popen([str(command), 'verify'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   errors='replace', stdin=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError:
        print('the delegate-cron command is not deployed: an agent runs make apply CHUNK=delegate_cron NOSUDO=1')
        return 2
    except (OSError, ValueError):
        print('delegate-cron verify did not run')
        return 2
    try:
        out, _ = process.communicate(timeout=WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)  # the command and any ssh-keygen it started
        except ProcessLookupError:  # it ended just now
            pass
        process.communicate()
        print('delegate-cron verify gave no answer in time')
        return 2
    lines = [line.strip()[:160] for line in out.splitlines() if line.strip()]
    if process.returncode == 0:
        return 0
    if lines:
        print(lines[-1])
    if process.returncode == 1:
        if not lines:
            print('the catalog is unsigned, stale or changed')
        return 1
    if not lines:
        print(f'delegate-cron verify exited {process.returncode} with no answer')
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--config', type=Path, default=ROOT / 'config.yml')
    parser.add_argument('--delegate-cron', type=Path, default=Path.home() / '.local/bin/delegate-cron',
                        help='the delegate-cron command (for tests)')
    args = parser.parse_args(argv)
    sys.exit(check(args.config, args.delegate_cron))


if __name__ == '__main__':
    main()
