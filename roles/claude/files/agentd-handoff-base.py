#!/usr/bin/env python3
"""Print the folder agent-handoff keys the machine manager's handoff on: the git top level of FOLDER, else FOLDER, resolved.

Usage: agentd-handoff-base.py FOLDER

The same steps as top_level() and key() in agent-handoff.py (roles/claude/files): git runs with every GIT_* variable
removed and a 5 second timeout, and the result goes through Path.resolve(). agentd.yml runs this so the permission rule
for the manager's own handoff file names the file agent-handoff will write, however the playbook's environment is set.
"""
import os
import subprocess
import sys
from pathlib import Path


def main(folder):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    top = None
    try:
        out = subprocess.run(["git", "-C", folder, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             timeout=5, env=env)
        if out.returncode == 0 and out.stdout.strip():
            top = Path(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    print((top or Path(folder)).resolve())
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__.strip(), file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
