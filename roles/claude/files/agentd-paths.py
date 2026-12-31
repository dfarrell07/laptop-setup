"""Check the machine manager's folder and home before the role writes into them (run with python3 -I -c on the target).

Usage: agentd-paths.py AGENTD_DIR AGENTD_HOME OWNER_HOME INSTANCE_HOME...

Prints nothing when both paths are their own. Otherwise prints one line of problems, from a fixed vocabulary (a link target
cannot put a line break into it): a path that is itself a link, a folder that is the owner's home, a home that is the owner's
home or a signed-in Claude instance's (the folder too: the role writes a CLAUDE.md and settings into it). Existing paths are compared by file identity, which sees through a case-insensitive
volume (macOS) where /Users/a and /users/a are one directory but resolve to different spellings; paths not there yet are
compared by their resolved names. A home reached through a link (/home on an atomic desktop) stays fine.
"""
import os
import sys


def same(one, other):
    try:
        return os.path.samestat(os.stat(one), os.stat(other))
    except OSError:
        return os.path.realpath(one) == os.path.realpath(other)


def problems(folder, home, owner, instances):
    found = []
    for name, path in (("agentd_dir", folder), ("agentd_home", home)):
        if os.path.islink(path.rstrip("/")):
            found.append("%s is a symbolic link" % name)
    if same(folder, owner):
        found.append("agentd_dir is the owner's home directory")
    if same(home, owner):
        found.append("agentd_home is the owner's home directory")
    for name, path in (("agentd_dir", folder), ("agentd_home", home)):
        if any(same(path, instance) for instance in instances):
            found.append("%s is a Claude instance's home" % name)
    return found


if __name__ == "__main__":
    args = sys.argv[1:]
    print("; ".join(problems(args[0], args[1], args[2], args[3:])))
