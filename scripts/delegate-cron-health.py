#!/usr/bin/env python3
"""One line on whether scheduled delegate runs work here: the probe of the owner-todo step `delegate-cron-health`
(scripts/owner-actions.yml, docs/delegate-cron.md § "Watching it"), also meant for a status row.

It reads `delegate-cron status --json` now and judges it with delegate-cron-watch's own rules, so it does not depend on the
`todo-here`; it changes no state of its own. From the watcher come the awake time a task has waited, its two-look rule (a
stale tick or no answer counts only once the watcher has seen it too: just after wake both are normal) and its timer, which
is asked for directly (the age of its state says nothing after a weekend asleep). An agent repairs these first: a finding is
the owner's only once it has stood for the hours below, unless nothing records how long (a dead or older watcher).
Exit status: 0 nothing wrong (delegate-cron off here, all well, or only the unsigned catalog that the step
`delegate-cron-sign` already lists), 1 something is wrong, 2 cannot tell (unreadable config.yml, the command not deployed or
too slow to answer).
"""
import argparse
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import yaml

ROOT = Path(__file__).resolve().parent.parent
WATCHER = ROOT / 'roles/claude/files/delegate-cron-watch.py'
CALL_SECONDS = 2.5  # for `status`
DEADLINE_SECONDS = 4.0  # for all the calls together: owner-todo gives a probe 5 s
RUN_HOURS = 24  # watched time a run that failed or a pause may stand; what stops every run: the watcher's OWNER_AFTER_HOURS
TIMER = 'delegate-cron-watch'
LABEL = 'com.laptop-setup.delegate-cron-watch'
TRUE_WORDS = ('true', 'yes', 'on', '1')


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor('!unsafe', lambda loader, node: loader.construct_scalar(node))  # a plain string for Ansible too


def load_watcher():
    sys.dont_write_bytecode = True  # a __pycache__ in the checkout makes the playbook wrapper refuse it
    spec = importlib.util.spec_from_file_location('delegate_cron_watch', WATCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ask(argv, deadline=None):
    """(exit status, output), or (None, '') when the command cannot say in time."""
    seconds = 1 if deadline is None else min(1, max(0.05, deadline - time.monotonic()))
    try:
        done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                              timeout=seconds, check=False, text=True, errors='replace')
    except (OSError, subprocess.TimeoutExpired):
        return None, ''
    return done.returncode, done.stdout


def timer_problem(platform, deadline=None):
    """Why the watcher will not run again or did not finish its last run, or None (also when the service manager cannot be
    asked). The watcher exits 0 (well) or 1 (findings); the unit's SuccessExitStatus says the same to systemd."""
    if platform == 'darwin':
        code, out = ask(['launchctl', 'print', 'gui/%d/%s' % (os.getuid(), LABEL)], deadline)
        if code == 113:  # no such service; any other failure is the question's, as in roles/claude/tasks/launchd_cleanup.yml
            return 'delegate-cron-watch is not loaded'
        if code == 0 and re.search(r'^\s*(last terminating signal = |last exit code = (?![01]$)\d+$)', out, re.M):
            return 'the last run of delegate-cron-watch crashed'
        return None
    code, out = ask(['systemctl', '--user', 'is-active', TIMER + '.timer'], deadline)
    if code is not None and code != 0 and out.strip() in ('inactive', 'failed'):
        return 'the delegate-cron-watch timer is %s' % out.strip()
    code, out = ask(['systemctl', '--user', 'is-failed', TIMER + '.service'], deadline)
    return 'the last run of delegate-cron-watch crashed' if code == 0 else None


def summary(watch, data):
    now = watch.now()
    ran = [t['last']['at'] for t in data['tasks'].values()
           if isinstance(t, dict) and isinstance(t.get('last'), dict) and watch.num(t['last'].get('at'))
           and t['last']['at'] <= now]
    last = 'the latest result or start %d h ago' % ((now - max(ran)) // 3600) if ran else 'no run yet'
    return 'ok: %d tasks, %s' % (len(data['tasks']), last)


def with_agents(watch, found):
    """The findings an agent still has time to repair. A finding the watcher has not recorded yet has just begun; `state` is not
    one of its kinds, a starved task has waited its day already, and a watcher that records no times holds nothing back."""
    stood = watch.load_stood(watch.state_dir())
    if stood is None:
        return []

    def hours(kind):
        return watch.OWNER_AFTER_HOURS if kind in watch.OWNER_NEEDS else RUN_HOURS
    return [f for f in sorted(found) if f.split(':')[0] not in ('state', 'starved')
            and stood.get(f, {'awake': 0})['awake'] < hours(f.split(':')[0]) * 3600]


def check(config_path, command, platform=sys.platform):
    """(exit status, line)."""
    try:
        config = yaml.load(config_path.read_text(), Loader=_Loader) or {}  # noqa: S506 - SafeLoader subclass
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return 2, 'config.yml cannot be read'
    if not isinstance(config, dict):
        return 2, 'config.yml is not a mapping'
    if str(config.get('delegate_cron_enabled', False)).strip().lower() not in TRUE_WORDS:
        return 0, 'off: delegate_cron_enabled is not set'
    if not os.path.exists(command):
        return 2, 'delegate-cron is not deployed: an agent runs make apply CHUNK=delegate_cron NOSUDO=1'
    deadline = time.monotonic() + DEADLINE_SECONDS
    watch = load_watcher()
    watch.CALL_TIMEOUT = CALL_SECONDS
    os.environ['DCW_CRON'] = str(command)
    findings, tracked, _todos, suspects = watch.load_state(watch.state_dir())
    data, why = watch.read_status()
    if data is None and 'did not finish' in why:
        return 2, why  # a busy machine, not a finding
    found, _waits = watch.find_problems(data, why, findings, tracked)
    found, _ = watch.confirm(found, findings, suspects)
    if data and data.get('state_error'):  # status then shows an empty state: 'no tick' would name the wrong thing
        found.pop('stale-clock', None)
        found['state'] = str(data['state_error'])
    # `verify` also says no to an edited or older catalog: the step delegate-cron-sign lists every such case
    unsure = None
    if 'untrusted' in found:
        code = ask([str(command), 'verify'], deadline)[0]
        if code != 0:
            del found['untrusted']
        if code not in (0, 1):  # not finished, killed or crashed: no verdict
            unsure = 'delegate-cron verify gave no answer'
    problem = timer_problem(platform, deadline)
    held = [] if problem else with_agents(watch, found)
    for finding in held:
        del found[finding]
    if problem:
        found['watcher'] = problem
    if unsure and not found:
        return 2, unsure
    if not found:
        if held:
            return 0, watch.clean('an agent repairs this first: %s' % ', '.join(held), 160)
        if data is None:
            return 2, why
        if data.get('trust') != 'ok':
            return 0, 'the catalog is not signed and current (see delegate-cron-sign)'
        return 0, summary(watch, data)
    # the ids first: owner-todo shows the first 160 characters
    return 1, watch.clean('%s: %s' % (', '.join(sorted(found)), found[sorted(found)[0]]), 160)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--config', type=Path, default=ROOT / 'config.yml')
    parser.add_argument('--delegate-cron', type=Path, default=Path.home() / '.local/bin/delegate-cron',
                        help='the delegate-cron command (for tests)')
    args = parser.parse_args(argv)
    status, line = check(args.config, args.delegate_cron)
    print(line)
    sys.exit(status)


if __name__ == '__main__':
    main()
