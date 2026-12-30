#!/usr/bin/env python3
"""One line on whether the standing agents are kept running here: the probe of the owner-todo step `agent-swarm-health`
(scripts/owner-actions.yml, docs/agent-swarm.md).

It reads the record of the last `agent-swarm ensure` run (ensure.json, counts only) and asks the service manager for the
timer; it starts and changes nothing.
Exit status: 0 nothing wrong (the ensure switch off here, or the last run was well), 1 something is wrong, 2 cannot tell
(unreadable config.yml).
"""
import argparse
import importlib.util
import json
from pathlib import Path
import sys
import time

import yaml

ROOT = Path(__file__).resolve().parent.parent
STALE_SECONDS = 7200  # the timer runs every 5 minutes; this leaves room for a long start and the first run after sleep
TIMER = 'agent-swarm-ensure.timer'


def load_cron_health():
    """delegate-cron-health.py: the same config reader and time-limited command."""
    sys.dont_write_bytecode = True  # a __pycache__ in the checkout makes the playbook wrapper refuse it
    spec = importlib.util.spec_from_file_location('delegate_cron_health', ROOT / 'scripts/delegate-cron-health.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def timer_problem(shared, platform):
    """Why ensure will not run again, or None (also when the service manager cannot be asked)."""
    if platform == 'darwin':
        code, out = shared.ask(['launchctl', 'list'])
        return 'the ensure job is not loaded' if code == 0 and '.claude-agent-swarm-ensure' not in out else None
    code, out = shared.ask(['systemctl', '--user', 'is-active', TIMER])
    return 'the ensure timer is %s' % out.strip() if code not in (None, 0) and out.strip() in ('inactive', 'failed') else None


def check(config_path, record, platform=sys.platform):
    """(exit status, line)."""
    shared = load_cron_health()
    try:
        config = yaml.load(config_path.read_text(), Loader=shared._Loader) or {}  # noqa: S506 - SafeLoader subclass
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return 2, 'config.yml cannot be read'
    if not isinstance(config, dict):
        return 2, 'config.yml is not a mapping'
    if str(config.get('agent_swarm_ensure_enabled', False)).strip().lower() not in shared.TRUE_WORDS:
        return 0, 'off: agent_swarm_ensure_enabled is not set'
    problem = timer_problem(shared, platform)
    if problem:
        return 1, problem
    try:
        data = json.loads(record.read_text())
        at, result, running, total = (data[k] for k in ('at', 'result', 'running', 'spec'))
        age = int(time.time() - at)
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        return 1, 'no readable record of an ensure run'
    if age > STALE_SECONDS:
        return 1, 'the last ensure run was %d h ago' % (age // 3600)
    if result != 'ok':
        return 1, 'ensure: %s (%s of %s standing agents running)' % (str(result)[:30], int(running), int(total))
    return 0, 'ok: %d of %d standing agents running' % (running, total)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--config', type=Path, default=ROOT / 'config.yml')
    parser.add_argument('--record', type=Path, default=Path.home() / '.local/state/agent-swarm/ensure.json',
                        help='the record of the last ensure run (for tests)')
    args = parser.parse_args(argv)
    status, line = check(args.config, args.record)
    print(line)
    sys.exit(status)


if __name__ == '__main__':
    main()
