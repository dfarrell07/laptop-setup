#!/usr/bin/env python3
"""agentd-restart: restart, from its handoff, each Claude session that left a restart-ready marker.

  agentd-restart [SELECTOR] [--dry-run]

With no SELECTOR every marker is considered (the timer's run); SELECTOR picks one session as `agentd-recover` does.
Markers come from the Stop hook (docs/agent-config.md "Restart before compaction"). A session is restarted only while
it is still the one that wrote the marker: same pid, idle, up 15 minutes, the handoff unchanged, the marker under an
hour old and no turn since. Only sessions agent-start started are restarted, through `agent-start restart` (a fresh
conversation in the same folder under the same title); any other is left alone: /clear does the same by hand. At most
3 restarts an hour per handoff; a fresh session that does not stay up halts its handoff for a day and the old
conversation is resumed. A stop that has not finished is remembered and put right by a later run. Names, ids and states
only: never a prompt or a transcript.
"""
import argparse
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

MARKER_MAX_AGE = 3600  # seconds, the contract's
MARKER_MIN_AGE = 15  # seconds for Claude Code to finish appending to the transcript after the Stop that wrote a marker
MIN_UPTIME = 900  # seconds a session must have lived: a restart loop is slower than this at worst
PER_HOUR = 3
HALT = 24 * 3600
BACK_WAIT = 60  # seconds for the fresh session to be listed
STAY = 30  # seconds after the restart at which it must still run
PENDING_FOR = 6 * 3600  # seconds an unfinished restart is still put right
TAIL = 4 << 20  # bytes of the transcript read for turns since the marker
NAME = re.compile(r"[0-9a-f]{16}\.json")
FIELDS = {"session_id": str, "session_name": str, "pid": int, "cwd": str, "transcript": str, "handoff": str,
          "rev": str}  # and "at", a time (int or float, see number)


def load(tool):
    """TOOL as a module, from beside this file (the source tree) or beside it as installed."""
    here = Path(__file__).resolve().parent
    for name in (tool + ".py", tool):
        if (here / name).is_file():
            loader = importlib.machinery.SourceFileLoader(tool.replace("-", "_"), str(here / name))
            module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(module)
            return module
    raise SystemExit("agentd-restart: %s is not beside it" % tool)


recover = load("agentd-recover")
handoffs = load("agent-handoff")  # how the hook names a session's handoff
# permission modes by how much they allow: a restart must not allow more than the session does now
ALLOWS = {"plan": 0, "dontAsk": 0, "default": 1, "acceptEdits": 2, "auto": 3, "bypass": 4, "bypassPermissions": 4}
Refused = recover.Refused


class Gone(Refused):
    """The marker no longer describes its session: it is given up, and the hook may ask again later."""


def read_marker(path):
    """The marker's fields, from a plain file only this user can write."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # a FIFO must not hang the run
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise Refused("not a plain file of this user's")
            data = json.loads(handle.read(65536))
    except (OSError, ValueError, RecursionError) as why:  # the last: a deeply nested file within the cap overflows the decoder
        raise Refused("unreadable: %s" % recover.clean(why, 120))
    if (not isinstance(data, dict) or data.get("v") != 1
            or any(type(data.get(key)) is not kind for key, kind in FIELDS.items())
            # a value that cannot be an argument or a time would stop every other restart
            or not all(text(data[key]) for key, kind in FIELDS.items() if kind is str) or data["pid"] < 1 or not number(data.get("at"))):
        raise Refused("not a version 1 marker")
    return data


def turns_since(transcript, at):
    """True when a user or assistant entry is later than AT. The file itself always changes after the hook ran (Claude
    Code appends the hook summary and turn timing), so its mtime says nothing."""
    with open(transcript, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - TAIL))
        lines = handle.read().splitlines()
    found = False
    for line in lines:  # every turn is looked at: the times need not rise down the file
        try:
            entry = json.loads(line)  # (the first line of the tail may be cut, and the last half written: neither is a record)
        except ValueError:
            continue
        except RecursionError:  # nested past what the decoder reads: whether it is a turn is unknown
            raise Refused("a transcript record cannot be read")
        if not isinstance(entry, dict) or entry.get("type") not in ("user", "assistant"):
            continue
        try:
            when = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            raise Refused("a turn in the transcript has no readable time")  # it may be the newest: not taken for an old one
        found = True
        if when > at:  # the hook runs after the last turn it saw, and AT is its time to the fraction
            return True
    return not found  # no turn found at all: not the transcript the marker was written from


def own_files(marker, record):
    """Gone unless the marker names this session's own handoff and transcript: another's would hand it that work, or
    hide its turns."""
    owner = (record["name"].strip(), marker["cwd"])
    try:
        named = str(handoffs.path_for(marker["cwd"], owner=owner))
    except (UnicodeError, RuntimeError, OSError):  # a symlink to a name that is not UTF-8, or (before Python 3.13) in a loop
        raise Gone("the marker's folder has a name that cannot be read")
    if marker["handoff"] != named:
        raise Gone("the marker does not name this session's handoff")
    transcript = os.path.realpath(marker["transcript"])
    projects = os.path.realpath(os.path.join(record["config_dir"], "projects")) + os.sep
    if not transcript.startswith(projects) or os.path.basename(transcript) != record["id"] + ".jsonl":
        raise Gone("the marker does not name this session's transcript")
    if not os.path.isfile(marker["handoff"]) or not os.path.isfile(transcript):
        raise Gone("its handoff or transcript is missing")


def mode_now(transcript):
    """The latest permission mode the transcript records, else None. It reads back through the whole file in blocks: output
    after a change to a stricter mode can be longer than any one tail, and the change must still be seen. A line is read
    whole only when it mentions the key, so a long record of output costs one block, not its length."""
    key = b"permissionMode"
    with open(transcript, "rb") as handle:
        pos = line_end = handle.seek(0, os.SEEK_END)  # line_end: where the line being scanned ends
        keyed, head = False, b""  # that line mentions the key in the blocks seen; head: its first bytes seen (a key cut by a block)
        while pos > 0:
            start = max(0, pos - TAIL)
            handle.seek(start)
            block = handle.read(pos - start)
            cut = len(block)
            while True:
                nl = block.rfind(b"\n", 0, cut)
                first = nl + 1  # the line's start in this block
                keyed = keyed or block.find(key, first, cut) >= 0 or key in block[max(first, cut - len(key) + 1):cut] + head
                if nl < 0 and start:  # the line starts in an earlier block
                    head = (block[first:first + len(key) - 1] + head)[:len(key) - 1]
                    break
                if keyed:
                    handle.seek(start + nl + 1)
                    try:
                        mode = json.loads(handle.read(line_end - start - nl - 1)).get("permissionMode")
                    except (ValueError, AttributeError):  # a line torn by a write in progress
                        mode = None
                    except RecursionError:  # nested past what the decoder reads: the mode it may hold is unknown
                        raise Refused("a transcript record that names the permission mode cannot be read")
                    if isinstance(mode, str):
                        return mode
                line_end, keyed, head = start + nl, False, b""
                if nl < 0:
                    break
                cut = nl
            pos = start
    return None


def same_mode(marker, session, state):
    """Return the generation checked, refusing a restart that would allow more."""
    with open(os.path.join(state, session, "meta"), errors="replace") as handle:
        meta = dict(line.rstrip("\n").partition("=")[::2] for line in handle)
    now = mode_now(marker["transcript"])
    if now is not None and ALLOWS.get(now, -1) < ALLOWS.get(meta.get("mode"), 5):
        raise Refused("it is in %s mode now, and a restart would allow more" % recover.clean(now, 20))
    return meta.get("generation", "-")


class IncompleteListing(Refused):
    """Another account may still have the marker's process."""


def check(marker, list_records, clock):
    """The live record MARKER still describes, else Gone (give up) or Refused (leave it for a later run)."""
    failed = []
    records = list_records(failed)
    now = clock()  # after the listing: a slow one must not carry the marker past its hour
    if now - marker["at"] >= MARKER_MAX_AGE:
        raise Gone("the marker is over an hour old")
    if now - marker["at"] < MARKER_MIN_AGE:
        raise Refused("the marker was only just written")
    found = [r for r in records if r["id"] == marker["session_id"]]
    if failed and not any(r["pid"] == marker["pid"] for r in found):
        raise IncompleteListing("an account could not be listed")
    if len(found) > 1:  # the same conversation id listed on two accounts: the marker's own pid says which (none: it ended)
        found = [r for r in found if r["pid"] == marker["pid"]] or found
    if not found:
        raise Refused("the session is not listed as running")
    if len(found) != 1 or found[0]["pid"] != marker["pid"]:
        raise Gone("the session runs as another process now")
    record = found[0]
    own_files(marker, record)
    try:
        digest = hashlib.sha256(Path(marker["handoff"]).read_bytes()).hexdigest()
        moved = turns_since(marker["transcript"], marker["at"])
    except OSError as why:
        raise Gone("its handoff or transcript is unreadable: %s" % recover.clean(why, 120))
    if digest != marker["rev"]:
        raise Gone("the handoff changed since the marker")
    if handoffs.finished(Path(marker["handoff"])):  # the hook asked before the task was marked done: nothing is left to continue
        raise Gone("the task was marked done since the marker")
    if moved:
        raise Gone("the session worked again since the marker")
    if record["status"] != "idle":
        raise Refused("the session is %s" % record["status"])
    if not record["started"] or now - record["started"] < MIN_UPTIME:
        raise Refused("it has been up under %d minutes" % (MIN_UPTIME // 60))
    return record


def target(marker, record, opts):
    """The agent-start session that runs RECORD, else Refused."""
    # the folder it started in, which keys agent-start's record; the session may have moved since
    session = recover.agent_start_session(dict(record, cwd=marker["cwd"]), opts.state)
    try:
        record["generation"] = same_mode(marker, session, opts.state)
    except OSError as why:
        raise Refused("cannot read its mode: %s" % recover.clean(why, 120))
    return session


def number(value):
    """A time: finite and within a few thousand years, so that arithmetic on it cannot overflow or never compare."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e11


def text(value):
    """A string that can be an argument: no control character (a NUL) and valid UTF-8 (any lone surrogate, even one the file system
    would pass on, breaks the decoding of what git or ps say about it and would stop every other restart)."""
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def sound(entry):
    """True for a ledger entry of the shape this program writes: times, halt_until and pending (session, id, pid, at)."""
    if not isinstance(entry, dict):
        return False
    times, halt, pending = entry.get("times", []), entry.get("halt_until", 0), entry.get("pending")
    if not isinstance(times, list) or not all(number(t) for t in times) or not number(halt):
        return False
    return pending is None or (isinstance(pending, dict) and text(pending.get("session")) and text(pending.get("id"))
                               and isinstance(pending.get("pid"), int) and 0 < pending["pid"] < 2 ** 31
                               and number(pending.get("at")) and text(pending.get("started", ""))
                               and text(pending.get("generation", "-"))
                               and text(pending.get("started_utc", "")) and isinstance(pending.get("signalled", True), bool))


class Ledger:
    """Restart times and halts per handoff file (the session id changes with every restart)."""

    def __init__(self, path):
        self.path = path
        try:
            self.data = json.loads(path.read_text())
            if not isinstance(self.data, dict):
                raise ValueError("the restart ledger is not a JSON object")
        except FileNotFoundError:
            self.data = {}
        # an entry of the wrong shape is set aside, kept as it is: only restarts of its own handoff stop, not every run
        self.damaged = {key for key, entry in self.data.items() if not sound(entry)}

    def allowed(self, key, now):
        if key in self.damaged:
            raise Refused("the ledger entry for this handoff is damaged: remove it from %s to allow restarts" % self.path)
        entry = self.data.get(key) or {}
        if now < entry.get("halt_until", 0):
            raise Refused("restarts of this handoff are halted after a failed one")
        if len([t for t in entry.get("times", []) if now - t < 3600]) >= PER_HOUR:
            raise Refused("%d restarts in the last hour already" % PER_HOUR)

    def note(self, key, now, halt=False):
        entry = self.data.setdefault(key, {})
        entry["times"] = [t for t in entry.get("times", []) if now - t < 3600] + [now]
        if halt:
            entry["halt_until"] = now + HALT
        self.save()

    def halt(self, key, now):
        self.data.setdefault(key, {})["halt_until"] = now + HALT
        self.save()

    def unfinished(self):
        """{handoff: {session, id, pid, at}} for restarts that began and have no known outcome."""
        return {key: entry["pending"] for key, entry in self.data.items()
                if key not in self.damaged and isinstance(entry.get("pending"), dict)}

    def pending(self, key, what):
        entry = self.data.setdefault(key, {})
        if what is None:
            entry.pop("pending", None)
        else:
            entry["pending"] = what
        self.save()

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        os.replace(tmp, self.path)


def command(argv, limit=300):
    """Return (error or None, stdout). Keep the stop acknowledgement even on failure."""
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL)
    except OSError as why:
        return recover.clean(why, 200), ""
    try:
        out, err = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired as exc:
        proc.terminate()
        return "did not finish in %d s" % limit, (exc.stdout or b"").decode(errors="replace")
    if proc.returncode == 0:
        return None, out
    return recover.clean((err.strip() or out.strip()) or "exit %d" % proc.returncode, 300), out


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def started(pid):
    """When process PID began, so that a later process given the same number is not taken for it; "" when unreadable."""
    try:
        return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10,
                              env=dict(os.environ, LC_ALL="C", TZ="UTC0"),
                              stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def resume_if_empty(session, sid, pid, opts, generation):
    """Put conversation SID back into S, only when nothing runs there: --pid of the stopped harness makes agent-start
    refuse a slot another process holds. (why not, or None when resumed; whether trying again could help)."""
    why = command([opts.agent_start, "resume", session, "--session-id", sid, "--pid", str(pid),
                   "--generation", generation])[0]
    # held by another process, stopped and forgotten, or nowhere to run: trying again changes nothing
    final = ("different generation", "is not process", "no session", "is gone", "not agent-start's own launch")
    return why, bool(why) and not any(text in why for text in final)


def fresh_harness(record, new, opts):
    """What became of the fresh harness, process NEW: (its record or None, whether it still runs)."""
    found, launched = None, time.time()  # counted from the launch: stopping the old harness may have taken long
    while alive(new):
        found = next((r for r in opts.records() if r["pid"] == new and r["account"] == record["account"]), None)
        if found or time.time() - launched >= opts.back_wait:
            break
        time.sleep(1)
    time.sleep(max(0, opts.stay - (time.time() - launched)))
    return found, alive(new)


def restart(session, marker, record, size, opts):
    """Do the restart. (outcome, what happened): "done", "kept" (nothing was stopped), "stopping" (the old harness was
    signalled and has not ended), "failed" or "unresumed" (failed, and the old conversation is still to be put back)."""
    why, out = command([opts.agent_start, "restart", session, "--handoff", marker["handoff"], "--pid", str(record["pid"]),
                        "--transcript", marker["transcript"], "--size", str(size), "--generation", record["generation"]])
    signalled = "signalled: %d" % record["pid"] in out.splitlines()
    if why and signalled and alive(record["pid"]):
        return "stopping", "%s: %s" % (session, why)
    named = not why and re.search(r"\bpid=(\d+)$", out, re.MULTILINE)
    if named:
        new = int(named.group(1))
        back, running = fresh_harness(record, new, opts)
        if running:
            return "done", "%s restarted fresh as %s" % (session, back["id"] if back else "process %d, not listed yet" % new)
    if not signalled:
        return "kept", "%s: %s (nothing was stopped)" % (session, why or "did not stay up")
    # never leave a session stopped: put the old conversation back
    back, again = resume_if_empty(session, record["id"], record["pid"], opts, record["generation"])
    return "unresumed" if again else "failed", "%s: the fresh session %s; %s" % (
        session, why or "did not stay up", "the old conversation was not resumed: " + back if back
        else "the old conversation is resumed")


def manual_resume(was):
    """The command an owner can paste to bring a stopped session back; ledger values are quoted, they are not validated."""
    return "agent-start resume %s --session-id %s" % (shlex.quote(was["session"]), shlex.quote(was["id"]))


def reconcile(ledger, opts, only=None):
    """Restarts with no known outcome (a slow stop, a failed resume, a run that died): once the old harness is gone and
    nothing runs in its place, resume it; a resume that fails is tried again by the next run. A run for one session
    (ONLY, its id and pid: the same conversation id can be listed on two accounts) leaves the others' entries to the timer's run."""
    for key, was in sorted(ledger.unfinished().items()):
        if only is not None and (was["id"], was["pid"]) != only:
            continue
        said = None
        # Match agent-start reap: it may remove the session outside this window.
        if was.get("signalled") is not True:
            said = "cancelled unfinished restart without a confirmed stop"
            if "signalled" not in was:
                said += "; if stopped, recover manually: " + manual_resume(was)
        elif not -handoffs.MARKER_SKEW <= time.time() - was["at"] < PENDING_FOR:
            said = "given up on an unfinished restart; if it is stopped: " + manual_resume(was)
        elif alive(was["pid"]) and (not was.get("started_utc") or started(was["pid"]) in ("", was["started_utc"])):
            continue
        else:
            why, again = resume_if_empty(was["session"], was["id"], was["pid"], opts, was.get("generation", "-"))
            if again:
                print("agentd-restart: %s: not resumed yet: %s" % (was["session"], why), flush=True)
                continue
            if why:
                said = why
            else:
                said = "an unfinished restart had left it stopped; the old conversation is resumed"
                ledger.halt(key, time.time())
        if said:
            print("agentd-restart: %s: %s" % (was["session"], said), flush=True)
        ledger.pending(key, None)


def process(path, opts, ledger, only):
    """One marker file. Returns (ok, line to print or None)."""
    claim = path.with_suffix(".claimed")
    try:
        marker = read_marker(path)
    except Refused as why:
        return True, "%s: %s" % (path.name, why)
    if only is not None and (marker["session_id"], marker["pid"]) != only:
        return True, None
    label = recover.clean(marker["session_name"]) or marker["session_id"]
    try:
        ledger.allowed(marker["handoff"], time.time())
        record = check(marker, opts.records, time.time)
        session = target(marker, record, opts)
    except Gone as why:
        lost = None if opts.dry_run else discard(path, claim, marker)
        return True, "%s: given up, %s%s" % (label, why, "; " + lost if lost else "")
    except Refused as why:
        return True, "%s: not restarted, %s" % (label, why)
    if opts.dry_run:
        return True, "%s: would restart it through agent-start %s" % (label, session)
    try:  # the claim: the rename fails when the hook cancelled the marker first
        os.rename(path, claim)
    except OSError:
        return True, "%s: the marker was cancelled" % label
    try:
        # again on the claimed file: a new marker may have taken the name in between (another account's, or a later turn's),
        # and that one was never judged: it goes back for the next run
        read = marker
        try:
            marker = read_marker(claim)
        except Refused as why:  # a new marker may be the one that cannot be read now: back it goes, for the next run to judge
            return True, "%s: not restarted, %s" % (label, handed_back(claim, path, why))
        if marker != read:
            lost = put_back(claim, path)
            return True, "%s: %s" % (label, lost) if lost else None
        written = os.stat(claim)
        os.utime(claim)  # the claim's age starts now, not at the marker's
        # before the check for turns: agent-start refuses if the transcript grew after this
        size = os.path.getsize(marker["transcript"])
        record = check(marker, opts.records, time.time)
        session = target(marker, record, opts)
        ledger.allowed(marker["handoff"], time.time())
    except IncompleteListing as why:
        try:  # handed back as old as it was: a flaky listing must not renew the hook's grace for a standing hold
            os.utime(claim, ns=(written.st_atime_ns, written.st_mtime_ns))
        except OSError:
            pass
        return True, "%s: not restarted, %s" % (label, handed_back(claim, path, why))
    except (Refused, OSError) as why:
        give_up(claim)
        return True, "%s: given up, %s" % (label, why)
    key = marker["handoff"]
    ledger.note(key, time.time())  # before acting: a run that dies part way still counts
    # Reserve against reap before acting. A crash before confirmation must not turn a refusal into a resume.
    pending = {"session": session, "id": record["id"], "pid": record["pid"], "started_utc": started(record["pid"]),
               "at": time.time(), "signalled": False, "generation": record["generation"]}
    ledger.pending(key, pending)
    outcome, said = restart(session, marker, record, size, opts)
    ledger.pending(key, dict(pending, signalled=True) if outcome in ("stopping", "unresumed") else None)
    if outcome in ("failed", "unresumed"):
        ledger.halt(key, time.time())
    give_up(claim)  # spent: a resumed session is asked again only after the halt's marker checks
    return outcome == "done", "%s: %s" % (label, said)


def put_back(claim, path):
    """Return a claimed marker that belongs to another session to its name, unless a newer one has taken it. None when
    done; else the reason it could not be (the claim is kept: the hook lets it go after two hours)."""
    try:
        os.link(claim, path)
    except FileExistsError:
        pass  # a newer marker took the name: this one is stale
    except OSError as why:
        return "could not hand a newer marker back (kept as %s): %s" % (claim.name, why.strerror or why)
    give_up(claim)
    return None


def discard(path, claim, read):
    """give_up for the marker READ earlier: claim it first, and a different one that another account's hook (or a later turn)
    put under the name since was never judged, so it goes back for the next run."""
    try:
        os.rename(path, claim)
    except OSError:
        return
    try:
        marker = read_marker(claim)
    except Refused as why:
        return handed_back(claim, path, why)  # the marker may be a newer one that cannot be read now
    if marker != read:
        return put_back(claim, path)
    give_up(claim)
    return None


def handed_back(claim, path, why):
    """The claim sent back to its name after it could not be read: WHY, with the reason when that failed too."""
    lost = put_back(claim, path)
    return "%s; %s" % (why, lost) if lost else str(why)


def give_up(claim):
    """Delete the claim: the hook then treats it as an executor that gave up."""
    try:
        claim.unlink()
    except OSError:
        pass


def main(argv):
    home = os.path.expanduser("~")
    parser = argparse.ArgumentParser(prog="agentd-restart", description="restart sessions that left a restart-ready marker")
    parser.add_argument("selector", nargs="?")
    parser.add_argument("--dry-run", action="store_true")
    opts = parser.parse_args(argv[1:])
    markers = Path(home, ".local/state/agent-handoff/restart-ready")
    linked = markers.is_symlink()  # never followed: it could lead anywhere
    found = sorted(p for p in markers.glob("*.json") if NAME.fullmatch(p.name)) if not linked and markers.is_dir() else []
    env = os.environ.get
    opts.state = env("AGENTD_AGENT_START_STATE", os.path.join(home, ".local/state/agent-start"))
    opts.agent_start = env("AGENTD_AGENT_START", os.path.join(home, ".local/bin/agent-start"))
    opts.back_wait, opts.stay = int(env("AGENTD_BACK_WAIT", BACK_WAIT)), int(env("AGENTD_STAY", STAY))
    opts.records = lambda failed=None: recover.load_records(
        recover.default_homes(failed=failed), env("AGENTD_CLAUDE", "claude"), failed=failed)
    own = Path(home, ".local/state/agentd")
    own.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(own / "restart.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("agentd-restart: another run holds the lock", file=sys.stderr)
            return 0 if opts.selector is None else 1
        try:
            ledger = Ledger(own / "restarts.json")
            unlisted = []  # accounts whose listing failed: a selector that does not name its account may match a session there
            picked = None if opts.selector is None else recover.resolve(opts.selector, opts.records(unlisted), unlisted)
            only = None if picked is None else (picked["id"], picked["pid"])
        except (Refused, ValueError, AssertionError, OSError) as why:
            print("agentd-restart: %s" % (why or "the restart ledger is unreadable"), file=sys.stderr)
            return 1
        failed, said = False, False
        if not opts.dry_run:
            reconcile(ledger, opts, only)
        # the timer's runs say why a marker is left in place once, not every run; a run by hand always says it
        timed = opts.selector is None and not opts.dry_run
        seen = own / "left.json"
        try:
            before = dict(json.loads(seen.read_text()))
        except (OSError, ValueError, TypeError):
            before = {}
        left = {}
        for path in found:
            try:  # read before processing: a marker the hook writes meanwhile is news to the next run
                written = path.lstat().st_mtime_ns
            except OSError:
                written = None
            ok, line = process(path, opts, ledger, only)
            failed = failed or not ok
            if line:
                said = True
                if os.path.lexists(path):  # else given up or claimed: nothing is left to repeat
                    note = "%s %s" % (written, line)
                    left[path.name] = note
                    if timed and before.get(path.name) == note:
                        continue
                print("agentd-restart: " + line, flush=True)
        if timed and left != before:
            try:
                seen.write_text(json.dumps(left))
            except OSError:  # costs a repeated line, not the run
                pass
        if opts.selector is not None and not said:
            print("agentd-restart: no restart-ready marker for that session", file=sys.stderr)
            return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
