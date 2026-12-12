#!/usr/bin/env python3
"""agent-deferred: the owner's list of small changes held back until their PR has to be repushed anyway.

  agent-deferred list                       print the list (nothing printed when it is empty)
  agent-deferred add REPO#PR CHANGE WHERE   add one line: the PR (OWNER/REPO#N), what the change is, and where the commit
                                            lives (branch, sha, worktree or machine); the date is added for you
  agent-deferred done REPO#PR [TEXT]        remove the lines for that PR (only those whose CHANGE contains TEXT when given)

One plain file per machine, outside every repository so it outlives any session: ~/.local/state/agent-deferred.txt,
one line per item: `DATE | OWNER/REPO#N | CHANGE | WHERE`. Reading it is a plain `cat`. docs/agent-config.md § "Deferred changes".
"""
import fcntl
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

FILE = Path.home() / ".local/state/agent-deferred.txt"
PR = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+")


def one_line(text):
    return " ".join(text.split()).replace("|", "/")


def locked():
    FILE.parent.mkdir(parents=True, exist_ok=True)
    lock = open(FILE.with_name(FILE.name + ".lock"), "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def lines():
    return FILE.read_text().splitlines() if FILE.exists() else []


def matches(line, pr, text):
    fields = line.split(" | ")
    return len(fields) == 4 and fields[1] == pr and text in fields[2]


def write(items):
    tmp = FILE.with_name(FILE.name + ".new")
    tmp.write_text("".join(f"{line}\n" for line in items))
    os.replace(tmp, FILE)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "list"
    if cmd == "list" and len(argv) <= 2:
        sys.stdout.write("".join(f"{line}\n" for line in lines()))
        return 0
    if cmd == "add" and len(argv) == 5 and PR.fullmatch(argv[2]):
        row = " | ".join([datetime.now(timezone.utc).strftime("%Y-%m-%d"), argv[2].lower(), one_line(argv[3]), one_line(argv[4])])
        with locked():
            write(lines() + [row])
        return 0
    if cmd == "done" and len(argv) in (3, 4) and PR.fullmatch(argv[2]):
        text = one_line(argv[3]) if len(argv) == 4 else ""
        if len(argv) == 4 and not text:
            sys.stderr.write("done: TEXT is empty; give part of the change, or omit it to remove every line for the PR\n")
            return 2
        with locked():
            before = lines()
            kept = [line for line in before if not matches(line, argv[2].lower(), text)]
            write(kept)
        print(f"removed {len(before) - len(kept)}")
        return 0 if len(before) != len(kept) else 1
    sys.stderr.write(__doc__.split("\n\n")[0] + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
