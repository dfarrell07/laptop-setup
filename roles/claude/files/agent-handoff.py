#!/usr/bin/env python3
"""agent-handoff: the short state file that lets a fresh context pick up a task (docs/agent-config.md § "Context").

  agent-handoff path          the handoff file: one per checkout (its git top level), or outside a repository one per
                              session (CLAUDE_CODE_SESSION_ID: kept through compaction; /clear starts a new one)
  agent-handoff show          print it
  agent-handoff session-start Claude Code SessionStart hook: after a compaction or /clear, put this checkout's
                              handoff into the new context (stdin: the hook's JSON; prints nothing when there is none)
  agent-handoff done          mark the task finished, after the handoff is saved: <handoff>.done records when
  agent-handoff pre-compact   Claude Code PreCompact hook: instructions for the compaction summary (its stdout)
  agent-handoff stop          Claude Code Stop hook: once a task is marked done in a large context, tell the person
                              /clear would start the next one fresh (the manager clears tmux sessions itself)

Files live outside the repository, in ~/.local/state/agent-handoff/: a worktree per task gives a file per task.
Agents write them with their normal file tools.
"""
import hashlib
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
TAIL = 4 << 20  # bytes of the transcript the Stop hook reads: its end holds the last reply
SESSION_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def top_level(cwd):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        out = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def key(cwd, session=None):
    """The handoff's file name: the checkout's (a readable slug plus a hash of the full path, so no two checkouts
    share one), or outside a repository the session's; None when neither is known."""
    root = top_level(cwd)
    if root is None:
        return f"session-{session}.md" if session and SESSION_ID.match(session) else None
    root = root.resolve()
    try:
        slug = str(root.relative_to(HOME.resolve()))
    except ValueError:
        slug = "root/" + str(root).lstrip("/")
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:10]
    return re.sub(r"[^A-Za-z0-9._-]+", "_", slug)[:80] + f"-{digest}.md"


def path_for(cwd, session=None):
    k = key(cwd, session)
    return DIR / k if k else None


def hook_path(hook):
    return path_for(hook.get("cwd") or os.getcwd(), hook.get("session_id"))


def finished(p):
    """Whether the task this handoff describes was marked done and not taken up again since."""
    try:
        return done_path(p).stat().st_mtime >= p.stat().st_mtime
    except OSError:
        return False


def session_start(hook):
    if hook.get("source") not in SOURCES:
        return
    p = hook_path(hook)
    if not p or not p.is_file():
        return
    if finished(p):  # whatever comes next is a new task: only say where the last one is
        print(f"The previous task here is finished; its handoff is {p} if the next task needs it.")
        return
    text = p.read_text(errors="replace")
    cut = len(text) > LIMIT
    print(f"Handoff for this checkout ({p}), written by the agent before the context was reset; continue from it "
          f"and keep it current:\n\n{text[:LIMIT]}" + ("\n\n[cut: read the file for the rest]" if cut else ""))


def pre_compact(hook):
    p = hook_path(hook)
    have = p is not None and p.is_file() and not finished(p)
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
    """(context tokens of the last main-thread reply, epoch of the last message a person or peer typed; when none is in
    the part read, the epoch of the first entry read, which is later than any such message)."""
    context, human, first = 0, None, None
    with open(transcript, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL))
        if size > TAIL:
            f.readline()  # a partial line
        data = f.read().decode("utf-8", errors="replace")
    for line in data.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        try:
            at = datetime.fromisoformat(str(d.get("timestamp")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            at = None
        if first is None and at is not None:
            first = at
        if d.get("isSidechain"):
            continue
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        if d.get("type") == "assistant" and isinstance(msg.get("usage"), dict):
            u = msg["usage"]
            try:
                context = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                            "cache_creation_input_tokens"))
            except (TypeError, ValueError):
                pass
        elif d.get("type") == "user" and not d.get("isMeta") and at is not None:
            c = msg.get("content")
            if isinstance(c, str) or (isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "text"
                                                                   for x in c)):
                human = at
    if human is None:
        human = first if size > TAIL and first is not None else 0.0
    return context, human


def stop(hook):
    p = hook_path(hook)
    if not p or not finished(p):
        return
    try:
        done = json.loads(done_path(p).read_text())["done_at"]
    except (OSError, ValueError, KeyError, TypeError):
        return
    shown = done_path(p).with_suffix(".shown")
    try:
        if shown.read_text().strip() == str(done):
            return  # once per finished task
    except OSError:
        pass
    context, human = last_turns(hook["transcript_path"])
    if done <= human:  # a message came after it: the session moved on, never nudge for this one again
        shown.write_text(str(done))
        return
    if context < NUDGE_AT:
        return
    shown.write_text(str(done))
    print(json.dumps({"systemMessage": f"Task done and its handoff saved, with {context // 1000}k tokens of context: "
                                       f"/clear starts the next task fresh."}))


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
    p = path_for(os.getcwd(), os.environ.get("CLAUDE_CODE_SESSION_ID"))
    if not p:
        print("agent-handoff: outside a repository the handoff is per session, and no session id is set "
              "(CLAUDE_CODE_SESSION_ID): work from a checkout", file=sys.stderr)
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
