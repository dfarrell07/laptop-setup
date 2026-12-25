#!/usr/bin/env python3
"""Probe for the owner-todo step `delegate-cron-sign` (scripts/owner-actions.yml, docs/delegate-cron.md): are the catalog and the agent
set signed? One command, `make fleet-sign`, signs both, and a run that ended between its two touches leaves the second unsigned.

Needs no root, no network and no touch: it reads `delegate_cron_enabled` and `agent_swarm_enabled` from config.yml and runs
`delegate-cron verify` and `agent-swarm verify`, which check the signatures with ssh-keygen -Y verify alone.
Exit status: 0 nothing to do (all that is on here is signed and current), 1 the owner still has to sign
(a `verify` exited 1: unsigned, stale or a changed prompt), 2 cannot tell (unreadable config.yml, the command not deployed yet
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
WAIT_SECONDS = 2  # for each of the two calls: owner-todo gives a probe 5 s
TRUE_WORDS = ('true', 'yes', 'on', '1')


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor('!unsafe', lambda loader, node: loader.construct_scalar(node))  # a plain string for Ansible too


def enabled(config, key):
    return str(config.get(key, False)).strip().lower() in TRUE_WORDS


def check(config_path, command, swarm=None):
    try:
        config = yaml.load(config_path.read_text(), Loader=_Loader) or {}  # noqa: S506 - SafeLoader subclass
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        print('config.yml cannot be read')
        return 2
    if not isinstance(config, dict):
        print('config.yml is not a mapping')
        return 2
    code = verify(command, 'delegate-cron', 'delegate_cron', 'the catalog') if enabled(config, 'delegate_cron_enabled') else 0
    if code == 0 and swarm is not None and enabled(config, 'agent_swarm_enabled'):
        code = verify(swarm, 'agent-swarm', 'agents_swarm', 'the agent set')
    return code


def verify(command, name, chunk, what):
    try:
        process = subprocess.Popen([str(command), 'verify'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   errors='replace', stdin=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError:
        print(f'the {name} command is not deployed: an agent runs make apply CHUNK={chunk} NOSUDO=1')
        return 2
    except (OSError, ValueError):
        print(f'{name} verify did not run')
        return 2
    try:
        out, _ = process.communicate(timeout=WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)  # the command and any ssh-keygen it started
        except ProcessLookupError:  # it ended just now
            pass
        process.communicate()
        print(f'{name} verify gave no answer in time')
        return 2
    lines = [line.strip()[:160] for line in out.splitlines() if line.strip()]
    if process.returncode == 0:
        return 0
    if lines:
        print(lines[-1])
    if process.returncode == 1:
        if not lines:
            print(f'{what} is unsigned, stale or changed')
        return 1
    if not lines:
        print(f'{name} verify exited {process.returncode} with no answer')
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--config', type=Path, default=ROOT / 'config.yml')
    parser.add_argument('--delegate-cron', type=Path, default=Path.home() / '.local/bin/delegate-cron',
                        help='the delegate-cron command (for tests)')
    parser.add_argument('--agent-swarm', type=Path, default=Path.home() / '.local/bin/agent-swarm', help='the agent-swarm command (for tests)')
    args = parser.parse_args(argv)
    sys.exit(check(args.config, args.delegate_cron, args.agent_swarm))


if __name__ == '__main__':
    main()
