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
import os
from pathlib import Path
import re
import sys
import time

import yaml

ROOT = Path(__file__).resolve().parent.parent
STALE_SECONDS = 7200  # of time awake: the timer runs every 5 minutes, and a start can take long
TIMER = 'agent-swarm-ensure.timer'


def load_swarm():
    """agent-swarm.py of this checkout: the clocks its record was made with."""
    spec = importlib.util.spec_from_file_location('agent_swarm', ROOT / 'roles/claude/files/agent-swarm.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


def reasons_of(data):
    """{reason: count} of the record; a key or count of another shape is left out."""
    found = data.get('reasons')
    return {k: v for k, v in (found.items() if isinstance(found, dict) else ())
            if isinstance(v, int) and v > 0 and re.fullmatch(r'[a-z-]{1,20}(: [a-z-]{1,20})?', k)}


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
    # the first run writes its record at its end, minutes after the switch, which is a line of config.yml
    first = 0 <= time.time() - config_path.stat().st_mtime < STALE_SECONDS
    if first and not os.path.lexists(record):
        return 0, 'config.yml just changed and no ensure run is on record yet'
    try:
        # never through a link, never a wait on a pipe, never more than a record's size
        with open(os.open(record, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
            data = json.loads(handle.read(65536))
        result, running, total = str(data['result'])[:30], int(data['running']), int(data['spec'])
        age = int(time.time() - data['at'])
        # asleep or off since is not late: after a boot the clock is small again, so this counts from the boot
        swarm = load_swarm()
        now = swarm.awake_seconds()
        since = now - int(data.get('awake', 0))
        # a record of an earlier boot (its boot time moves a little with clock corrections): the whole of this one counts
        earlier = 'boot' in data and abs(int(data['boot']) - swarm.boot_time()) > 600
        late = min(age, now if earlier or since < 0 else since)
        bad = int(data.get('bad', 2))
        reasons = reasons_of(data)
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return 1, 'no readable record of an ensure run'
    if age < -300:
        return 1, 'the record of the last ensure run is dated in the future: was the clock set back?'
    if late > STALE_SECONDS and not first:
        return 1, 'the last ensure run was %d h ago' % (age // 3600)
    if result not in ('ok', 'failed'):
        return 1, 'ensure: %s (%d of %d standing agents running)' % (result, running, total)
    if result == 'failed':
        named = ', '.join('%d %s' % (n, reason) for reason, n in sorted(reasons.items()))
        # these pass by themselves; a refused start is down for that reason, any other down agent is told after two runs
        if reasons and set(reasons) <= {'stalled: limit', 'offline', 'start-refused: limit'} and (
                total - running <= reasons.get('start-refused: limit', 0) or bad < 2):
            return 0, 'waiting on a usage limit or the network (%s)' % named
        lasting = {'blocked', 'gave-up', 'outdated', 'dropped', 'stalled: login'} & set(reasons)
        if not lasting and bad < 2:
            return 0, 'one ensure run failed; the next one tells'
        return 1, 'ensure: failed (%d of %d running)%s' % (running, total, ': ' + named if named else '')
    if not total:
        return 0, 'on, but the applied spec has no standing agent'
    down = ' (%d down, within its grace)' % (total - running) if running < total else ''
    return 0, 'ok: %d of %d standing agents running%s' % (running, total, down)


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
