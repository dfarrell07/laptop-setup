#!/usr/bin/env python3
"""The claude role's allowlist of systemd user units (roles/claude/tasks/main.yml, "Fail on unmanaged systemd user unit
files"): every user unit a role deploys is on it, or a task run with claude_queue_enabled fails on the playbook's own
files. System units (roles/system) are not user units and stay out."""
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
TASK = 'Fail on unmanaged systemd user unit files before daemon-reload'
# Units the allowlist adds only while their feature is on, by a separate expression (see the task's comment)
CONDITIONAL = {'agentd-upkeep', 'agent-start-reap', 'agentd-restart', 'agent-start-revive', 'agent-getty@',
               'antigravity-cli-daemon', 'claude-orchestrator'}


def find_task(tasks, name):
    for task in tasks:
        if task.get('name') == name:
            return task
        for key in ('block', 'rescue', 'always'):
            found = find_task(task.get(key) or [], name)
            if found:
                return found
    return None


def allowlist_when():
    tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
    return str(find_task(tasks, TASK)['when'])


def deployed_units():
    """Full file names (foo.service, foo.timer) of the user units every role but system ships."""
    units = set()
    for path in (ROOT / 'roles').glob('*/*/*'):
        if path.parts[-3] == 'system' or path.parent.name not in ('files', 'templates'):
            continue
        match = re.fullmatch(r'(.+\.(?:service|timer))(?:\.j2)?', path.name)
        if match:
            units.add(match.group(1))
    return units


class UserUnitAllowlistTests(unittest.TestCase):
    def test_every_deployed_user_unit_is_allowed(self):
        when = allowlist_when()
        missing = sorted(u for u in deployed_units()
                         if re.sub(r'\.(service|timer)$', '', u) not in CONDITIONAL and f"'{u}'" not in when)
        self.assertEqual(missing, [], 'user units a role deploys but the allowlist does not name')

    def test_the_test_sees_the_units(self):
        units = deployed_units()
        self.assertIn('delegate-cron.timer', units)
        self.assertIn('laptop-user-update.service', units)
        self.assertNotIn('aide-check.service', units)


if __name__ == '__main__':
    unittest.main()
