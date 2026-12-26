#!/usr/bin/env python3
"""Print the folder agent-handoff keys the machine manager's handoff on: the git top level of FOLDER, else FOLDER, resolved.

Usage: agentd-handoff-base.py AGENT-HANDOFF.PY FOLDER

It calls top_level() from the agent-handoff.py named first (git with every GIT_* variable removed, a 5 second timeout), so
the permission rule for the manager's own handoff file names the file agent-handoff will write, however the playbook's
environment is set. agentd.yml runs it with the role's own copy of agent-handoff.py.
"""
import importlib.machinery
import importlib.util
import sys
from pathlib import Path


def main(handoff, folder):
    sys.dont_write_bytecode = True  # python -I ignores PYTHONDONTWRITEBYTECODE; no __pycache__ may land in the checkout
    loader = importlib.machinery.SourceFileLoader("agent_handoff", handoff)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    print((module.top_level(folder) or Path(folder)).resolve())
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__.strip(), file=sys.stderr)
        sys.exit(2)
    sys.exit(main(*sys.argv[1:]))
