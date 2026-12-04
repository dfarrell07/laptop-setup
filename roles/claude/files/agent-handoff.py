#!/usr/bin/env python3
"""agent-handoff: the short state file that lets a fresh context pick up a task (docs/agent-config.md § "Context").

  agent-handoff path [NAME]   the handoff file for this checkout (its git top level; NAME for work outside a repo)
  agent-handoff show [NAME]   print it
  agent-handoff session-start Claude Code SessionStart hook: after a compaction or /clear, put this checkout's
                              handoff into the new context (stdin: the hook's JSON; prints nothing when there is none)
  agent-handoff pre-compact   Claude Code PreCompact hook: instructions for the compaction summary (its stdout)

Files live outside the repository, in ~/.local/state/agent-handoff/, one per checkout: a worktree per task gives a
file per task. Agents write them with their normal file tools.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
DIR = HOME / ".local/state/agent-handoff"
LIMIT = 8000  # characters injected; a handoff is a page, not a log
SOURCES = ("compact", "clear")


def top_level(cwd):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        out = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def key(cwd, name=None):
    """A file name for the checkout at cwd, or for NAME; None in the home folder without a NAME (sessions there share
    it, so each names its own)."""
    if name:
        base = "name-" + name
    else:
        root = top_level(cwd) or Path(cwd).resolve()
        if root == HOME.resolve():
            return None
        try:
            base = str(root.relative_to(HOME.resolve()))
        except ValueError:
            base = str(root).lstrip("/")
    return re.sub(r"[^A-Za-z0-9._-]+", "_", base)[:150] + ".md"


def path_for(cwd, name=None):
    k = key(cwd, name)
    return DIR / k if k else None


def session_start(hook):
    if hook.get("source") not in SOURCES:
        return
    p = path_for(hook.get("cwd") or os.getcwd())
    if not p or not p.is_file():
        return
    text = p.read_text(errors="replace")
    cut = len(text) > LIMIT
    print(f"Handoff for this checkout ({p}), written by the agent before the context was reset; continue from it "
          f"and keep it current:\n\n{text[:LIMIT]}" + ("\n\n[cut: read the file for the rest]" if cut else ""))


def pre_compact(hook):
    p = path_for(hook.get("cwd") or os.getcwd())
    have = p is not None and p.is_file()
    print("Write the summary as a handoff a fresh context can continue from: the goal; decisions and why; what is "
          "done; what is next; branches, PRs, paths and commands that matter; peers and what was agreed with them; the "
          "user's instructions that still apply, verbatim; open questions. Drop tool output, file contents and "
          "anything finished that the next steps do not need."
          + (f" The handoff file {p} is put back into the context after compaction: do not repeat what it says, "
             f"keep what it lacks." if have else ""))


def main(argv):
    if not argv or argv[0] not in ("path", "show", "session-start", "pre-compact"):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    if argv[0] in ("session-start", "pre-compact"):
        try:
            (session_start if argv[0] == "session-start" else pre_compact)(json.load(sys.stdin))
        except Exception:  # a hook must never fail a session
            pass
        return 0
    p = path_for(os.getcwd(), argv[1] if len(argv) > 1 else None)
    if not p:
        print("agent-handoff: in the home folder, name it: agent-handoff path NAME", file=sys.stderr)
        return 2
    if argv[0] == "path":
        DIR.mkdir(parents=True, exist_ok=True)
        print(p)
        return 0
    if not p.is_file():
        print(f"agent-handoff: none yet ({p})", file=sys.stderr)
        return 1
    sys.stdout.write(p.read_text(errors="replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
