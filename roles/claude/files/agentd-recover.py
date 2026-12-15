#!/usr/bin/env python3
"""agentd-recover: find a running Claude session by id, id prefix or title and plan its recovery.

  agentd-recover resolve SELECTOR            print the one session SELECTOR names (or refuse, listing candidates)
  agentd-recover recover SELECTOR --dry-run  print what a recovery would stop and relaunch, and what would refuse it

SELECTOR is one word: a title, a session id prefix of at least 6 characters, or ID@ACCOUNT (ACCOUNT is the folder name
of the Claude config home, such as .claude-per2). An ambiguous selector is refused with its candidates. Sessions come
from `claude agents --json` of every Claude home in use, joined with <home>/sessions/<pid>.json. Names, ids, folders,
states and ages only: never a prompt, a transcript or a token. Only the dry run exists so far; the stop and relaunch
step arrives with `agent-start resume`.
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
        if not os.path.isdir(config_dir) or not (config_dir + "/").startswith(home + "/"):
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
    pick = None
    if "@" in selector:
        head, _, account = selector.rpartition("@")
        if len(head) >= MIN_PREFIX and ID_CHARS.fullmatch(head):
            pick = [r for r in records if r["id"].lower().startswith(head.lower()) and r["account"] == account]
    if pick is None and len(selector) >= MIN_PREFIX and ID_CHARS.fullmatch(selector):
        pick = [r for r in records if r["id"].lower().startswith(selector.lower())]
    if not pick:
        pick = [r for r in records if r["name"] == selector]
    if not pick:
        raise Refused("no running session matches %s" % clean(selector, 40))
    if len(pick) > 1:
        raise Refused("%s is ambiguous; use ID@ACCOUNT or a longer id:\n" % clean(selector, 40)
                      + "\n".join("  " + describe(r) for r in pick))
    return pick[0]


def command_of(pid):
    try:
        done = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=10,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def relaunch_flags(command):
    """The allowlisted flags of a running claude command line, or a refusal: never wider than the process had.
    The words after the program are options only; a prompt (a bare word) or any other flag refuses."""
    try:
        words = shlex.split(command)
    except ValueError:
        raise Refused("the process command line cannot be read")
    # the program (claude, a path, or a versions/ binary) is the first word
    args, flags, i = words[1:], [], 0
    while i < len(args):
        word, value = args[i], None
        if "=" in word and word.startswith("--"):
            word, _, value = word.partition("=")
        if word in BOOL_FLAGS and value is None:
            flags.append(word)
            i += 1
        elif word in VALUE_FLAGS:
            if value is None:
                i += 1
                if i >= len(args) or args[i].startswith("-"):
                    raise Refused("flag %s has no value in the process command line" % word)
                value = args[i]
            flags += [word, value]
            i += 1
        elif word in ("--continue", "--resume", "-c", "-r"):
            # how it was started; the relaunch always resumes by id
            i += 2 if word in ("--resume", "-r") and i + 1 < len(args) and not args[i + 1].startswith("-") else 1
        else:
            raise Refused("the process has %s, which a recovery does not copy: it would start narrower or wider" % clean(word, 30))
    return flags


def plan(record, roots, cmdline=None, caller_accounts=None):
    """What a recovery would do for RECORD, or Refused (checked before anything is stopped)."""
    if record["status"] != "idle":
        raise Refused("the session is %s: a recovery stops only an idle one" % record["status"])
    cwd = os.path.realpath(record["cwd"]) if record["cwd"] else ""
    if not cwd or not any((cwd + "/").startswith(os.path.realpath(r) + "/") for r in roots):
        raise Refused("its folder is outside the allowed roots")
    if caller_accounts is not None and record["account"] not in caller_accounts:
        raise Refused("the account %s is not allowed for this caller" % record["account"])
    command = cmdline if cmdline is not None else command_of(record["pid"])
    if not command:
        raise Refused("the process command line cannot be read")
    flags = relaunch_flags(command)
    if "--model" in flags and record["account"] == ".claude-work":
        raise Refused("a Vertex work session has no Remote Control")
    mode = flags[flags.index("--permission-mode") + 1] if "--permission-mode" in flags else None
    return {"id": record["id"], "account": record["account"], "config_dir": record["config_dir"], "cwd": cwd,
            "name": record["name"], "pid": record["pid"], "mode": mode, "flags": flags,
            "bridge_attached": bool(record["bridge"]),
            "steps": ["stop pid %d with SIGTERM (up to 20 s, never SIGKILL) after re-matching pid, start time and id" % record["pid"],
                      "relaunch in place in %s: claude --resume %s %s --remote-control" % (cwd, record["id"], " ".join(flags))]}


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
    if argv[1] == "recover" and argv[3] != "--dry-run":
        print("agentd-recover: only --dry-run exists so far (the relaunch needs agent-start resume)", file=sys.stderr)
        return 2
    records = load_records(default_homes(), os.environ.get("AGENTD_CLAUDE", "claude"))
    try:
        record = resolve(argv[2], records)
        if argv[1] == "resolve":
            print(json.dumps({k: record[k] for k in ("id", "account", "name", "pid", "cwd", "status")}))
            return 0
        roots = [os.path.expanduser(r) for r in os.environ.get("AGENTD_ROOTS", "~/src").split(":") if r]
        print(json.dumps(plan(record, roots), indent=2))
    except Refused as why:
        print("agentd-recover: " + str(why), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
