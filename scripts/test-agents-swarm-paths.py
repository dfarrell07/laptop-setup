#!/usr/bin/env python3
"""group_vars/all/rollout.yml: the agents_swarm chunk lists every file its tasks install, so `make state` sees a change to any of them."""
from pathlib import Path
import re
import subprocess
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent


class ChunkPaths(unittest.TestCase):
    """make state calls a chunk pending only for the files its catalog entry lists: every file agent_swarm.yml installs must be there."""

    def test_agents_swarm_lists_every_file_its_tasks_install(self):
        tasks = (ROOT / 'roles/claude/tasks/agent_swarm.yml').read_text()
        wanted = {f'roles/claude/files/{m}' for m in re.findall(r'\{src: ([\w./-]+),', tasks)}
        wanted |= {f'roles/claude/templates/{m}' for m in re.findall(r'src: ([\w.-]+\.j2)', tasks)}
        wanted |= {f'roles/claude/templates/{n}.j2' for n in ('agent-swarm-ensure.service', 'agent-swarm-ensure.timer',
                                                              'agent-swarm-ensure.plist')}
        wanted |= {f'roles/claude/tasks/{m}' for m in re.findall(r'include_tasks: (launchd_\w+\.yml)', tasks)}
        self.assertGreaterEqual(len(wanted), 8, wanted)
        catalog = yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())['rollout_catalog']
        specs = catalog['agents_swarm']['paths']
        listed = set(subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z', '--', *specs], capture_output=True, text=True,
                                    check=True).stdout.split('\0'))
        self.assertEqual(sorted(w for w in wanted if w not in listed), [])


if __name__ == '__main__':
    unittest.main()
