#!/usr/bin/env python3
"""agent-handoff: the short state file that lets a fresh context pick up a task (docs/agent-config.md § "Context").

  agent-handoff path [NAME]   the handoff file for this checkout (its git top level; NAME for work outside a repo)
  agent-handoff show [NAME]   print it
  agent-handoff session-start Claude Code SessionStart hook: after a compaction or /clear, put this checkout's
                              handoff into the new context (stdin: the hook's JSON; prints nothing when there is none)
  agent-handoff done [NAME]   mark the task finished, after the handoff is saved: <handoff>.done records when
  agent-handoff pre-compact   Claude Code PreCompact hook: instructions for the compaction summary (its stdout)
  agent-handoff stop          Claude Code Stop hook: once a task is marked done in a large context, tell the person
                              /clear would start the next one fresh (the manager clears tmux sessions itself)

Files live outside the repository, in ~/.local/state/agent-handoff/, one per checkout: a worktree per task gives a
file per task. Agents write them with their normal file tools.
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
DIR = HOME / ".local/state/agent-handoff"
LIMIT = 8000  # characters injected; a handoff is a page, not a log
SOURCES = ("compact", "clear")
NUDGE_AT = 100_000  # context tokens above which a finished task is worth a fresh start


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
    k = key(cwd, name or os.environ.get("AGENT_HANDOFF_NAME") or None)
    return DIR / k if k else None


def session_start(hook):
    if hook.get("source") not in SOURCES:
        return
    p = path_for(hook.get("cwd") or os.getcwd())
    if not p or not p.is_file():
        return
    try:
        finished = done_path(p).stat().st_mtime >= p.stat().st_mtime
    except OSError:
        finished = False
    if finished and hook.get("source") == "clear":  # the next task is a new one: only say where the last one is
        print(f"The previous task in this checkout is finished; its handoff is {p} if the next task needs it.")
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
          "anything finished that the next steps do not need. Keep it under about 2,000 tokens."
          + (f" The handoff file {p} is put back into the context after compaction: do not repeat what it says, "
             f"keep what it lacks." if have else ""))


def done_path(handoff):
    return handoff.with_suffix(".done")


def mark_done(p, cwd):
    """<handoff>.done: {"done_at": epoch, "cwd": checkout}, written atomically (agent-manager reads it)."""
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = done_path(p).with_suffix(".done.tmp")
    tmp.write_text(json.dumps({"done_at": time.time(), "cwd": str(top_level(cwd) or Path(cwd).resolve())}))
    tmp.replace(done_path(p))


def last_turns(transcript):
    """(context tokens of the last main-thread reply, epoch of the last message a person or peer typed)."""
    context, human = 0, 0.0
    with open(transcript) as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("isSidechain"):
                continue
            msg = d.get("message") or {}
            if d.get("type") == "assistant" and isinstance(msg.get("usage"), dict):
                u = msg["usage"]
                context = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                            "cache_creation_input_tokens"))
            elif d.get("type") == "user" and not d.get("isMeta"):
                c = msg.get("content")
                typed = isinstance(c, str) or any(isinstance(x, dict) and x.get("type") == "text" for x in c or [])
                if typed:
                    try:
                        human = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
                    except (KeyError, ValueError, AttributeError):
                        pass
    return context, human


def stop(hook):
    p = path_for(hook.get("cwd") or os.getcwd())
    if not p:
        return
    try:
        done = json.loads(done_path(p).read_text())["done_at"]
    except (OSError, ValueError, KeyError, TypeError):
        return
    shown = done_path(p).with_suffix(".shown")
    if shown.exists() and shown.read_text().strip() == str(done):
        return  # once per finished task
    context, human = last_turns(hook["transcript_path"])
    if done <= human or context < NUDGE_AT:
        return
    shown.write_text(str(done))
    print(json.dumps({"systemMessage": f"Task done and its handoff saved, with {context // 1000}k tokens of context: "
                                       f"/clear starts the next task fresh (the handoff comes back by itself)."}))


def main(argv):
    if not argv or argv[0] not in ("path", "show", "done", "session-start", "pre-compact", "stop"):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    if argv[0] in ("session-start", "pre-compact", "stop"):
        try:
            {"session-start": session_start, "pre-compact": pre_compact, "stop": stop}[argv[0]](json.load(sys.stdin))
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
    if argv[0] == "done":
        if not p.is_file():
            print(f"agent-handoff: write the handoff first ({p})", file=sys.stderr)
            return 1
        mark_done(p, os.getcwd())
        return 0
    if not p.is_file():
        print(f"agent-handoff: none yet ({p})", file=sys.stderr)
        return 1
    sys.stdout.write(p.read_text(errors="replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
