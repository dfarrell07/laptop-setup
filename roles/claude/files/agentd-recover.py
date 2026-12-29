#!/usr/bin/env python3
"""agentd-recover: find a running Claude session by id, id prefix or title and plan its recovery.

  agentd-recover resolve SELECTOR            print the one session SELECTOR names (or refuse, listing candidates)
  agentd-recover recover SELECTOR --dry-run  print what a recovery would stop and relaunch, and what would refuse it
  agentd-recover recover SELECTOR --run      do it through `agent-start resume`, for a session agent-start started

SELECTOR is one word: a title, a session id prefix of at least 6 characters, or ID@ACCOUNT (ACCOUNT is the folder name
of the Claude config home, such as .claude-per2). An ambiguous selector is refused with its candidates. Sessions come
from `claude agents --json` of every Claude home in use, joined with <home>/sessions/<pid>.json. Names, ids, folders,
states and ages only: never a prompt, a transcript or a token. --run hands the stop (SIGTERM, never SIGKILL) and the
relaunch to `agent-start resume`, which exists only for sessions agent-start started: any other session is refused. It
reports "conversation resumed" (the same session id is back under a new pid) and "Remote Control attached" separately.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time

MIN_PREFIX = 6
# the only flags a relaunch copies from the running process (value flags take one word)
VALUE_FLAGS = {"--model", "--permission-mode", "-n", "--name", "--autocompact"}
BOOL_FLAGS = {"--remote-control", "--no-chrome"}
ID_CHARS = re.compile(r"[0-9A-Za-z-]{1,36}")


def clean(text, width=60):
    return "".join(c if c.isprintable() else "?" for c in str(text))[:width]


def load_records(homes, claude="claude", home=None):
    """One record per interactive session: account, config_dir, id, name, pid, cwd, started (s), status, bridge."""
    home = os.path.abspath(home or os.path.expanduser("~"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC"))}
    records = []
    for config_dir in homes:
        config_dir = os.path.abspath(config_dir)
        if not os.path.isdir(config_dir) or not (os.path.realpath(config_dir) + "/").startswith(os.path.realpath(home) + "/"):
            continue
        try:
            done = subprocess.run([claude, "agents", "--json"], capture_output=True, text=True, timeout=30,
                                  stdin=subprocess.DEVNULL, cwd=home, env=dict(env, CLAUDE_CONFIG_DIR=config_dir))
            data = json.loads(done.stdout) if done.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            data = None
        if not isinstance(data, list):
            continue
        for entry in data:
            if not isinstance(entry, dict) or entry.get("kind") != "interactive" or not isinstance(entry.get("pid"), int):
                continue
            sid = entry.get("sessionId")
            if not isinstance(sid, str) or not ID_CHARS.fullmatch(sid):
                continue
            begun = entry.get("startedAt")
            begun = begun / 1000 if isinstance(begun, (int, float)) and not isinstance(begun, bool) and 0 < begun < 4e12 else 0
            bridge = None
            try:
                with open(os.path.join(config_dir, "sessions", "%d.json" % entry["pid"])) as handle:
                    extra = json.load(handle)
                if isinstance(extra, dict) and extra.get("sessionId") == sid and isinstance(extra.get("bridgeSessionId"), str):
                    bridge = extra["bridgeSessionId"]
            except (OSError, ValueError):
                pass
            status = entry.get("status") if entry.get("status") in ("idle", "busy") else "unknown"
            records.append({"account": os.path.basename(config_dir), "config_dir": config_dir, "id": sid,
                            "name": entry.get("name") if isinstance(entry.get("name"), str) else "",
                            "pid": entry["pid"], "cwd": entry.get("cwd") if isinstance(entry.get("cwd"), str) else "",
                            "started": begun, "status": status, "bridge": bridge})
    return records


def describe(record, now=None):
    age = max(0, int((now or time.time()) - record["started"])) if record["started"] else 0
    shown = "%dd" % (age // 86400) if age >= 86400 else "%dh" % (age // 3600) if age >= 3600 else "%dm" % (age // 60)
    return "%s %s %s %s" % (record["id"], record["account"], clean(record["name"]) or "-", shown if record["started"] else "-")


class Refused(Exception):
    pass


def resolve(selector, records):
    """The one record SELECTOR names, from the full records (before anything is cut or cleaned for display)."""
    if not isinstance(selector, str) or not selector or "\n" in selector or "\x00" in selector:
        raise Refused("the selector is one word: a title, an id prefix of at least %d characters, or ID@ACCOUNT" % MIN_PREFIX)
    pick = []
    if "@" in selector:
        head, _, account = selector.rpartition("@")
        if len(head) >= MIN_PREFIX and ID_CHARS.fullmatch(head):
            pick = [r for r in records if r["id"].lower().startswith(head.lower()) and r["account"] == account]
            if not pick:
                raise Refused("no running session with id %s on account %s" % (clean(head, 40), clean(account, 40)))
    if not pick:
        # an id prefix and a title can name different sessions: both count, and more than one is ambiguous
        if len(selector) >= MIN_PREFIX and ID_CHARS.fullmatch(selector):
            pick = [r for r in records if r["id"].lower().startswith(selector.lower())]
        pick += [r for r in records if r["name"] == selector and r not in pick]
    if not pick:
        raise Refused("no running session matches %s" % clean(selector, 40))
    if len(pick) > 1:
        raise Refused("%s is ambiguous; use ID@ACCOUNT or a longer id:\n" % clean(selector, 40)
                      + "\n".join("  " + describe(r) for r in pick))
    return pick[0]


def argv_of(pid):
    """The exact argument list of a process (never a space-joined ps line): /proc on Linux, KERN_PROCARGS2 on macOS."""
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as handle:
            raw = handle.read()
        return [os.fsdecode(w) for w in raw.split(b"\0")[:-1]] if raw.endswith(b"\0") else None
    except OSError:
        pass
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        size = ctypes.c_size_t(0)
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        raw = buf.raw[:size.value]
        argc = int.from_bytes(raw[:4], sys.byteorder)
        rest = raw[4:]
        rest = rest[rest.index(b"\0"):].lstrip(b"\0")  # skip the executable path and its padding
        words = rest.split(b"\0")
        return [os.fsdecode(w) for w in words[:argc]] if len(words) >= argc else None
    except (OSError, ValueError, ImportError, AttributeError):
        return None


def is_claude_argv(argv):
    """The program is claude (by name, a versions/ binary) or node running a claude script."""
    if not argv:
        return False
    first = os.path.basename(argv[0])
    if first == "claude" or "/claude/versions/" in argv[0]:
        return True
    return first == "node" and len(argv) > 1 and os.path.basename(argv[1]) == "claude"


def relaunch_flags(argv):
    """The allowlisted flags of a running claude argument list, or a refusal: never wider than the process had.
    Any other flag, a bare word (a prompt) or a value that starts with a dash refuses."""
    if not is_claude_argv(argv):
        raise Refused("the process is not a claude program, or its arguments cannot be read")
    args = argv[2:] if os.path.basename(argv[0]) == "node" else argv[1:]
    flags, i = [], 0
    while i < len(args):
        word, value = args[i], None
        if word.startswith("--") and "=" in word:
            word, _, value = word.partition("=")
        if word in BOOL_FLAGS and value is None:
            flags.append(word)
        elif word in VALUE_FLAGS:
            if value is None:
                i += 1
                value = args[i] if i < len(args) else None
            if not value or value.startswith("-"):
                raise Refused("flag %s has no usable value in the process arguments" % word)
            flags += [word, value]
        elif word in ("--continue", "-c") and value is None:
            pass  # how it was started; the relaunch always resumes by id
        elif word in ("--resume", "-r"):
            # attached (--resume=ID) or the next word, unless that is another flag
            if value is None and i + 1 < len(args) and not args[i + 1].startswith("-"):
                i += 1
        else:
            raise Refused("the process has %s, which a recovery does not copy: it would start narrower or wider" % clean(word, 30))
        i += 1
    return flags


NO_REMOTE_CONTROL = {".claude-work"}  # Vertex homes: Claude starts normally there and Remote Control stays off


def plan(record, roots, argv=None, caller_accounts=None, flags=True):
    """What a recovery would do for RECORD, or Refused (checked before anything is stopped)."""
    if record["status"] != "idle":
        raise Refused("the session is %s: a recovery stops only an idle one" % record["status"])
    if not os.path.isabs(record["cwd"] or ""):
        raise Refused("its folder is not an absolute path")
    cwd = os.path.realpath(record["cwd"])
    if not cwd or not any((cwd + "/").startswith(os.path.realpath(r) + "/") for r in roots):
        raise Refused("its folder is outside the allowed roots")
    if caller_accounts is not None and record["account"] not in caller_accounts:
        raise Refused("the account %s is not allowed for this caller" % record["account"])
    if record["account"] in NO_REMOTE_CONTROL:
        raise Refused("a Vertex work session has no Remote Control: there is nothing to reattach")
    # --run hands the relaunch to agent-start, which uses its own record of the session's flags, not this process's
    if flags:
        words = argv if argv is not None else argv_of(record["pid"])
        flags = relaunch_flags(words)
        if "--remote-control" not in flags:
            flags.append("--remote-control")
    else:
        flags = []
    mode = flags[flags.index("--permission-mode") + 1] if "--permission-mode" in flags else None
    return {"id": record["id"], "account": record["account"], "config_dir": record["config_dir"], "cwd": cwd,
            "name": record["name"], "pid": record["pid"], "mode": mode, "flags": flags,
            "bridge_attached": bool(record["bridge"]),
            "steps": [] if not flags else ["stop pid %d with SIGTERM (up to 20 s, never SIGKILL) after re-matching pid, start time and id" % record["pid"],
                      "relaunch in place in %s: claude --resume %s %s" % (cwd, record["id"], shlex.join(flags))]}


# the default folder names; a machine that moves a home fails safe here (refused), never onto another account
PAIR_ACCOUNT = {"claude/personal": ".claude", "claude/personal2": ".claude-per2", "claude/work": ".claude-work"}


def agent_start_session(record, state):
    """The one agent-start session (its state directory name) that started RECORD's session, else Refused."""
    found = []
    try:
        names = sorted(os.listdir(state))
    except OSError:
        names = []
    for name in names:
        meta = {}
        try:
            with open(os.path.join(state, name, "meta"), errors="replace") as handle:
                for line in handle:
                    key, _, value = line.rstrip("\n").partition("=")
                    meta.setdefault(key, value)
        except OSError:
            continue
        # agent-start recorded a worktree's own root with a trailing slash (".../wt.abc123/")
        folder = os.path.normpath(meta.get("start", ""))
        if PAIR_ACCOUNT.get(meta.get("pair")) != record["account"] or folder != os.path.realpath(record["cwd"]):
            continue
        if record["name"] == (meta.get("title") or name):
            found.append(name)
    if len(found) != 1:
        raise Refused("agent-start did not start this session%s: only its own sessions are resumed"
                      % ("" if not found else " unambiguously (%s)" % ", ".join(found)))
    return found[0]


def recover(record, state, agent_start, claude, homes, wait=60, home=None):
    """Resume RECORD's conversation through agent-start; report the two outcomes separately."""
    session = agent_start_session(record, state)
    # still the same idle session just before the stop (the plan was made earlier)
    now = [r for r in load_records(homes, claude, home) if r["id"] == record["id"] and r["account"] == record["account"]]
    if len(now) != 1 or now[0]["pid"] != record["pid"] or now[0]["status"] != "idle":
        raise Refused("the session changed since the plan (not idle, or a new process): nothing was stopped")
    try:
        proc = subprocess.Popen([agent_start, "resume", session, "--session-id", record["id"], "--pid", str(record["pid"])],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    except OSError as why:
        raise Refused("cannot run agent-start: %s" % clean(why, 200))
    try:
        out, err = proc.communicate(timeout=wait + 60)
    except subprocess.TimeoutExpired:
        proc.terminate()  # never SIGKILL: the outcome is unknown, look at agent-start list
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        raise Refused("agent-start resume did not finish in %d s: outcome unknown (agent-start list)" % (wait + 60))
    if proc.returncode != 0:
        raise Refused("agent-start resume refused: " + clean(err.strip() or out.strip(), 300))
    deadline = time.time() + wait
    while True:
        back = [r for r in load_records(homes, claude, home)
                if r["id"] == record["id"] and r["account"] == record["account"] and r["pid"] != record["pid"]]
        if back or time.time() >= deadline:
            break
        time.sleep(1)
    result = {"session": session, "id": record["id"], "conversation_resumed": bool(back),
              "remote_control_attached": bool(back and back[0]["bridge"])}
    if back:
        result["pid"] = back[0]["pid"]
    return result


def default_homes(home=None):
    home = os.path.abspath(home or os.path.expanduser("~"))
    found = [os.path.join(home, ".claude")]
    try:
        for name in sorted(os.listdir(home)):
            if name.startswith(".claude-") and os.path.isdir(os.path.join(home, name, "sessions")):
                found.append(os.path.join(home, name))
    except OSError:
        pass
    return found


def main(argv):
    if len(argv) >= 3 and argv[1] in ("resolve", "recover") and len(argv) == (3 if argv[1] == "resolve" else 4):
        pass
    else:
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    if argv[1] == "recover" and argv[3] not in ("--dry-run", "--run"):
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    records = load_records(default_homes(), os.environ.get("AGENTD_CLAUDE", "claude"))
    try:
        record = resolve(argv[2], records)
        if argv[1] == "resolve":
            print(json.dumps({k: record[k] for k in ("id", "account", "name", "pid", "cwd", "status")}))
            return 0
        state = os.environ.get("AGENTD_AGENT_START_STATE", os.path.expanduser("~/.local/state/agent-start"))
        roots = [os.path.expanduser(r) for r in os.environ.get("AGENTD_ROOTS", "~/src:" + os.path.join(state, "worktrees")).split(":") if r]
        accounts = [a for a in os.environ.get("AGENTD_ACCOUNTS", "").split(":") if a] or None
        planned = plan(record, roots, caller_accounts=accounts, flags=False)
        if argv[3] == "--dry-run":  # the same checks --run makes, ending before anything is stopped
            planned["session"] = agent_start_session(record, state)
            planned["steps"] = ["agent-start resume %s --session-id %s --pid %d (SIGTERM, up to AGENT_START_RESUME_WAIT s, never SIGKILL)"
                                % (planned["session"], record["id"], record["pid"])]
            print(json.dumps(planned, indent=2))
            return 0
        out = recover(record, state, os.environ.get("AGENTD_AGENT_START", os.path.expanduser("~/.local/bin/agent-start")),
                      os.environ.get("AGENTD_CLAUDE", "claude"), default_homes())
        print(json.dumps(out))
        return 0 if out["conversation_resumed"] else 1
    except Refused as why:
        print("agentd-recover: " + str(why), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
