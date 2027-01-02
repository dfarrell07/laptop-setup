#!/usr/bin/env python3
"""agent-handoff: the short state file that lets a fresh context pick up a task (docs/agent-config.md § "Context").

  agent-handoff path          the handoff file: one per named session (claude -n or /rename, or the name `agent-start`
                              gave a Codex or Antigravity session: AGENT_NAME) and the folder it was
                              started in; unnamed, one per checkout (its git top level), or outside a repository one
                              per session (CLAUDE_CODE_SESSION_ID: kept through compaction; /clear starts a new one)
  agent-handoff show          print it
  agent-handoff session-start Claude Code SessionStart hook: show saved laptop-setup machine state in every source;
                              after a compaction or /clear, also put this checkout's handoff into the new context
                              (stdin: the hook's JSON; prints nothing when there is none). A named session is also
                              given a HANDOFF_ACK:<rev>:<nonce> line to repeat, and so is the session `agent-start
                              restart` starts from a handoff (docs/agent-config.md § "Read check")
  agent-handoff mirror        run by the hooks: copy a handoff, or that it was confirmed, to the shared notes store
  agent-handoff done          mark the task finished, after the handoff is saved: <handoff>.done records when
  agent-handoff pre-compact   Claude Code PreCompact hook: instructions for the compaction summary (its stdout)
  agent-handoff stop          Claude Code Stop hook: once a task is marked done in a large context, tell the person
                              /clear would start the next one fresh (the manager clears tmux sessions itself).
                              A named session whose handoff has a "Standing: ..." line is sent back to work when it
                              ends a turn with no background task or timer to wake it, at most once in 10 minutes.
                              A named session near its compact window is asked to save its handoff, then gets a
                              restart-ready marker (docs/agent-config.md § "Restart before compaction")
  agent-handoff stop-failure  Claude Code StopFailure hook (a turn that ended on an API error such as a rate limit):
                              records it in stop-failures/ and tells the manager through the notes store. Prints
                              nothing, retries nothing and starts nothing: the session stays as it is

Files live outside the repository, in ~/.local/state/agent-handoff/: a worktree per task gives a file per task.
Agents write them with their normal file tools.
"""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
DIR = HOME / ".local/state/agent-handoff"
STANDING = re.compile(r"^[ \t]*(?:[-*] )?Standing:[ \t]*\S", re.M)
HOLD_EVERY = 600  # seconds
WAIT_HOLD_EVERY = 900  # seconds between two "nothing will wake you" holds of one session
REPLY_TAIL = 256 << 10  # bytes of the transcript read for the last reply
# A closing line that promises later action: "once the gate is green I will push", "waiting on CI", "I'll rerun it when ...".
WAIT_PROMISE = re.compile(
    r"\b(?:once|when|after|as soon as|until)\b[^.\n]{0,80}\b(?:green|passes|passed|finish(?:es|ed)?|completes?|completed|done|"
    r"lands?|landed|merges?|merged|ready|reports?|replies|answers?|arrives?|returns?|ends?|exits?)\b"
    r"|\b(?:waiting|wait) (?:for|on)\b(?! (?:you|your|the user|the owner|daniel|his|a decision|an answer|a reply)\b)"
    r"|\bI(?:'ll| will) (?:then )?(?:push|merge|continue|resume|check|report|rerun|re-run|"
    r"proceed|apply|land|start|run|send)\b|\b(?:will|then) (?:push|merge|continue|resume|proceed)\b", re.I)
# A closing line that holds work for the owner: "held for your OK", "waiting on your call", "want me to push?".
OWNER_HOLD = re.compile(
    r"\b(?:held|holding|parked|paused) (?:for|on|until) (?:your|daniel's|the owner's)\b"
    r"|\b(?:waiting|wait) (?:for|on) (?:your|daniel's|the owner's) "
    r"(?:ok|okay|go-ahead|go|call|approval|decision|confirmation|answer)\b"
    r"|\bneeds? (?:your|daniel's|the owner's) (?:ok|okay|go-ahead|call|approval|decision|confirmation)\b"
    r"|\b(?:want|would you like) me to\b[^?\n]{0,160}\?|\b(?:shall|should) I\b[^?\n]{0,160}\?"
    r"|\bok(?:ay)? to\b[^?\n]{0,120}\?|\b(?:awaiting|pending) (?:your|daniel's|the owner's)\b"
    r"|\blet me know if you(?:'d)? (?:want|like) me to\b|\bsay the word\b"
    r"|\b(?:blocked|held|holding|paused|parked|waiting) until you\b", re.I)
# a trigger right after a negation names nothing: "no sudo was needed", "without a YubiKey touch"
NEGATED = re.compile(r"(?:\b(?:no|without|not|never|nor)|n't(?: need| require)?)\s+(?:\w+\s+)?$", re.I)
# What only the owner can give, or a step costly to undo; a reply tail naming one is a real hold (~/.claude/CLAUDE.md).
OWNER_TRIGGER = re.compile(
    r"\b(?:yubikey|security key|(?:a|your|one|key) touch|touch (?:the|your) key|root password|as root|root access|sudo|"
    r"password|passphrase|(?:browser|sso|web) login|log ?in|sign[- ]?in|kinit|2fa|mfa|credentials?|"
    r"vpn (?:login|connection|access|token)|(?:connect\w*|log ?in) to the vpn|on the vpn|"
    r"(?:api|access|auth|gh|github|new|expired) tokens?|tokens? (?:expired|scopes?)|token scopes?|rotat\w*|"
    r"money|payments?|purchase|billing|invoice|spend|irreversible|cannot be undone|"
    r"(?:delet(?:e|es|ed|ing)|wip(?:e|es|ed|ing))\b[^.\n]{0,30}\b"
    r"(?:branch(?:es)?|repo\w*|data|files?|accounts?|database|backups?|snapshots?|volumes?)|"
    r"drop(?:s|ped|ping)?\b[^.\n]{0,30}\b(?:database|backups?|snapshots?|volumes?)|purg(?:e|es|ing)|branch protection|upstream issue|"
    r"permanent(?:ly)? (?:delet\w*|remov\w*|eras\w*)|public (?:post|comment|reply)|publish\w*\b[^.\n]{0,30}\b(?:post|blog|article)|"
    r"(?:gpg|ssh)[- ](?:sign\w*|signatures?)|signing (?:key|with)|sign[- ]off|"
    r"sign(?:ed|ing)? (?:the |a |this )?(?:\w+ )?(?:tag|release|commit|cla)|(?:tag|release|commit) (?:must|needs? to) be signed|"
    r"(?:relax|widen|broaden)\w*\b[^.\n]{0,30}\b(?:permissions?|sandbox|guards?|hooks?|limits?|rights?)|"
    r"(?:more|new) (?:agent )?rights|allow entr(?:y|ies)|agents?\b[^.\n]{0,20}\b(?:write|push|merge) access|"
    r"agents?(?:'s?)? (?:rights|permissions)|"
    r"force-push\w*|email|slack|comment on|post (?:a |the )?comments?|lgtm|on your behalf|(?:sent|posted) as (?:you|him|daniel)|"
    r"in your name|upstream (?:pr|pull request|repo\w*|maintainers?)|someone else's|others(?=')|"
    r"their (?:pr|thread|repo)|reboot|in person|physically|at the console|loosen\w*|allow rule|deny rule|"
    r"repo(?:sitory)? settings|owner-only|only (?:you|daniel|the owner) can)\b|(?-i:\bPIN\b)|/approve\b"
    r"|\bpush\w*\b[^.\n]{0,40}\bopen (?:pr|pull request)\b"
    r"|\bmerges?\b[^.\n]{0,80}\b(?:stays?|kept|keeps?|rests?|is|are|remains?) (?:with|for|up to) (?:you|daniel|the owner)\b"
    r"|\b(?:repo|repository)(?:'s)? (?:own )?(?:rule|restriction)", re.I)
# a shell watcher that loops on sleep with no deadline (agent-wait and the guard hook's own rule: background-guard.py)
UNBOUNDED_WATCH = re.compile(r"\b(?:until|while)\b[\s\S]*\bsleep\b")
BOUNDED_WATCH = re.compile(r"\btimeout\b|\bSECONDS\b|date\s+\+%s|\bdeadline\b|agent-wait", re.I)
LIMIT = 8000  # characters injected; a handoff is a page, not a log
SOURCES = ("compact", "clear")
SESSION_START_SOURCES = ("startup", "resume", "clear", "compact")
NUDGE_AT = 100_000  # context tokens above which a finished task is worth a fresh start
TAIL = 4 << 20  # bytes of the transcript the Stop hook reads: its end holds the last reply
MIN_TRANSCRIPT = 100_000  # bytes: a shorter transcript is too short to hold NUDGE_AT tokens of context, so the hook does not parse it
DEFAULT_WINDOW = 200_000  # auto-compact window (tokens) when the settings env does not say
RESTART_FRACTION = 0.70  # of the window: 140k of 200k, 70k of the manager's 100k
RESTART_AGE = 6 * 3600  # seconds a session may live before a fresh start pays, when it is also big
RESTART_AGE_MIN_TOKENS = 60_000  # below this a restart gains nothing: a fresh session starts near 38k
RESTART_GRACE = 900  # seconds a session with a restart-ready marker waits for its executor before it works again
LOCK_WAIT = 2.0  # seconds a stop waits for another one that is deciding whether to ask
MARKER_SKEW = 60  # seconds a marker may be dated ahead (a clock stepped back) and still count as live


def marker_fresh(path, lives):
    """The file's age is under `lives` seconds. One dated further ahead than MARKER_SKEW is not fresh: it would hold
    its place for as long as the clock takes to catch up. Raises OSError as stat does."""
    return -MARKER_SKEW <= time.time() - path.stat().st_mtime < lives


RESTART_ASKS = 3  # times a session is asked for its handoff before we give up
RESTART_ASK_EVERY = 600  # seconds between two asks
MIN_RESTART_TRANSCRIPT = 30_000  # bytes: a shorter transcript cannot be near any restart threshold
MARKERS = DIR / "restart-ready"
FAILURES = DIR / "stop-failures"  # one record per session: its latest turn that ended on an API error
FAILURE_KEEP = 2 * 86400  # seconds a record stays
FAILURE_MIRROR_EVERY = 3600  # seconds: the same error of one session is mirrored once an hour
ERROR_KINDS = {"rate_limit", "authentication_failed", "billing_error", "invalid_request", "server_error",
               "max_output_tokens", "oauth_org_not_allowed", "account_on_hold", "model_not_found",
               "cloud_credential_error", "unknown"}
NOTES = HOME / ".local/bin/agent-notes"  # the shared notes store, when this machine has it
NOTES_SECONDS = 60  # in a process of its own: the hook never waits for the store
SESSION_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
APPLIED_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def top_level(cwd):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        out = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def named(session):
    """(name, folder) of a session the person named, from Claude's session registry, else None. A name outlives
    /clear, compaction and a restart, so it keeps two sessions in one folder apart and finds a role's handoff again."""
    if not session or not SESSION_ID.match(session):
        return None
    registry = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude") / "sessions"
    newest = None  # a resumed session can leave an older entry behind a crash: the latest one holds its name
    try:
        for entry in registry.glob("*.json"):
            try:
                d = json.loads(entry.read_text())
                if d["sessionId"] == session and (newest is None or entry.stat().st_mtime > newest[0]):
                    newest = (entry.stat().st_mtime, d)
            except (OSError, ValueError, KeyError, TypeError):
                continue
    except OSError:
        return None
    d = newest[1] if newest else {}
    name, folder = d.get("name"), d.get("cwd")
    if d.get("nameSource") != "user" or not isinstance(name, str) or not isinstance(folder, str) or not name.strip():
        return None
    return name.strip(), folder


def started_by_agent_start():
    """(name, folder) of a session `agent-start` started on a harness with no Claude session id (Codex, Antigravity), from the
    environment it sealed: the name it gave the harness and the folder it started in, the two parts a Claude name has in the
    registry, so one name and folder keep one handoff whichever harness runs it. None when the environment is not complete, or in
    a delegate child, which inherits it and is not the session."""
    name, folder = os.environ.get("AGENT_NAME", "").strip(), os.environ.get("AGENT_START_DIR", "")
    if os.environ.get("DELEGATE_DEPTH") or not os.environ.get("AGENT_START_SESSION") or not name or not os.path.isabs(folder):
        return None
    return name, folder


def key(cwd, session=None, owner=None):
    """The handoff's file name: a named session's (its name and the folder it started in), else the checkout's (a
    readable slug plus a hash of the full path, so no two checkouts share one), or outside a repository the session's;
    None when none is known. owner is named(session), looked up once by the caller."""
    if owner:
        name, folder = owner
        base = (top_level(folder) or Path(folder)).resolve()
        digest = hashlib.sha256(f"{base}\0{name}".encode()).hexdigest()[:10]
        return "named-" + re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:60] + f"-{digest}.md"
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


def path_for(cwd, session=None, owner=None):
    k = key(cwd, session, owner)
    return DIR / k if k else None


def hook_path(hook):
    session = hook.get("session_id")
    return path_for(hook.get("cwd") or os.getcwd(), session, named(session))


def finished(p):
    """Whether the task this handoff describes was marked done and not taken up again since. A done marker dated further
    ahead than MARKER_SKEW (the clock was stepped back after it) is not a word: it would outlast a re-taken task."""
    try:
        done = done_path(p).stat().st_mtime
        return done >= p.stat().st_mtime and done - time.time() <= MARKER_SKEW
    except OSError:
        return False


def note_conversation(hook):
    """A kept agent-start session (--keep) is resumed after a reboot by conversation id, which /clear changes. Only
    /clear: a nested claude started from the session inherits the variable, but starts with another source."""
    target, session = os.environ.get("AGENT_START_CONVERSATION"), hook.get("session_id")
    if hook.get("source") != "clear" or not target or not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return
    p = Path(target)
    state = Path.home() / ".local/state/agent-start"
    if p.name != "conversation" or p.parent.parent != state or p.is_symlink() or not p.is_file():
        return
    try:
        p.write_text(session + "\n")
    except OSError:
        pass


def session_start(hook):
    note_conversation(hook)
    if hook.get("source") == "resume" and os.environ.get("AGENT_START_CONVERSATION"):
        print("This kept session was resumed: if it has a pull request, refresh its state, CI and review comments before you answer.")
    if work_session():  # before any return: a resumed session writes the file too
        session = hook.get("session_id")
        if not note_work(path_for(hook.get("cwd") or os.getcwd(), session, named(session))):
            print(WORK_ERROR)
            return
    if hook.get("source") not in SESSION_START_SOURCES:
        return
    root = checkout_root(hook.get("cwd") or os.getcwd())
    if root is not None:
        machine_state_line(root)
    source, session = hook.get("source"), hook.get("session_id")
    if source == "resume" and isinstance(session, str) and SESSION_ID.fullmatch(session):
        ack = ack_path(session)  # a line asked for before the session stopped is not held against the resumed one
        try:
            ack.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            try:  # a folder that takes no removal may still take the write
                ack.write_text("{}")
            except OSError:
                pass
    if source not in SOURCES and source != "startup":
        return
    owner = named(session)
    if source == "startup" and not owner:  # nothing to say: start no git process
        return
    cwd = hook.get("cwd") or os.getcwd()
    p = path_for(cwd, session, owner)
    # agent-start restart names the handoff it starts a fresh session from: that one gets the text, not the pointer
    restarted = os.environ.get("AGENT_START_RESTART") == str(p)
    if source == "startup" and not (restarted and p.is_file() and not finished(p)):
        if p.is_file() and not finished(p):
            print(f"An earlier session named {owner[0]!r} left a handoff: {p} (read it before continuing its work).")
        return
    if not p or not p.is_file():
        if owner:  # never hand a named session another's state: only say where its unnamed predecessor is
            shared = path_for(cwd, session)  # the checkout's, or outside a repository this session's before /rename
            if shared and shared.is_file() and not finished(shared):
                print(f"No handoff yet for this session ({p}). {shared} was written without its name, possibly by "
                      f"another session: read it only if it is yours.")
        return
    if finished(p):  # whatever comes next is a new task: only say where the last one is
        print(f"The previous task here is finished; its handoff is {p} if the next task needs it.")
        return
    text = p.read_text(errors="replace")
    cut = len(text) > LIMIT
    scope = f"session {owner[0]!r}" if owner else "this checkout"
    print(f"Handoff for {scope} ({p}), written by the agent before the context was reset; continue from it "
          f"and keep it current:\n\n{text[:LIMIT]}" + (f"\n\n[cut at {LIMIT} of {len(text)} characters: read the file for the rest, "
                                    "then trim it to a page]" if cut else ""))
    token = owner and ack_expect(session, p)
    if token:
        print(f"\nSo it is known that this handoff reached you, put this line in your next reply: {token}")


def work_session():
    """A work session of any harness: its handoff stays on this machine, the notes store is in a personal repository.
    Claude work (Vertex, or a work config folder), a work Codex home, or data marked work or internal by the
    launcher (AGENT_DATA_GROUP, AGENT_DATA_CONTENT), whatever the account."""
    env = os.environ
    vertex = env.get("CLAUDE_CODE_USE_VERTEX", "").lower() in ("1", "true", "yes", "on")
    homes = (env.get(v) or "" for v in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"))
    return (vertex or env.get("AGENT_ACCOUNT") == "work" or any("work" in Path(h).name for h in homes)
            or env.get("AGENT_DATA_GROUP") == "work" or env.get("AGENT_DATA_CONTENT") == "internal")


WORK_ERROR = "Cannot mark the handoff as work. Until the marker can be written, do not update the handoff."


def note_work(p):
    """Mark a handoff a work session has had: a personal session of the same name and folder shares the file, so it
    is never mirrored again."""
    if p and work_session():
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.with_suffix(".work").touch()
        except OSError:
            return False
    return True


def mirror(kind, p, *extra):
    """Start the copy to the notes store (`agent-handoff mirror`) in a process of its own."""
    if work_session() or p.with_suffix(".work").exists() or not os.access(NOTES, os.X_OK):
        return
    try:
        subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "mirror", kind, str(p), *extra],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        pass


def failure_digest(body):
    """What a failure record (a dict) says, apart from when: a later failure of the same kind only moves its times, so a copy
    started for the first still runs; a record another error, folder, name or work session wrote over it is a different digest."""
    body = {k: v for k, v in body.items() if k not in ("at", "mirrored_at")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def mirror_run(kind, path, rev="", session=""):
    """Best effort: append to area handoff, id <machine>:<handoff file name>, the handoff (item) or that it was
    confirmed (ack, under the same id plus :ack, so the newest note under the id stays the handoff). The local file
    stays authoritative: no store, a refusal or a failing tool changes nothing."""
    p = Path(path)
    try:
        info = json.loads(subprocess.run([str(NOTES), "status", "--json"], capture_output=True,
                                         timeout=NOTES_SECONDS).stdout)
        if not info["configured"]:
            return
        item = f"{info['machine']}:" + re.sub(r"[^A-Za-z0-9._+ -]", "-", p.stem)[-90:]
        if kind == "failure":
            if (p.is_symlink() or FAILURES.is_symlink() or p.parent.resolve() != FAILURES.resolve()
                    or not re.fullmatch(r"[0-9a-f]{16}", p.stem)):
                return
            data = p.read_bytes()
            # the record is the one this copy was started for, not what a later failure of the session (a work one too) wrote over it
            payload = json.loads(data)
            if not isinstance(payload, dict) or failure_digest(payload) != rev or payload.get("work") is not False:  # never a work one
                return
            item, event = f"{info['machine']}:stop-failure:{p.stem}", "item"
        elif kind == "item":
            data = p.read_bytes()
            # the mark is looked for after the read: a work session is marked before it can write the file
            if p.with_suffix(".work").exists() or hashlib.sha256(data).hexdigest() != rev:
                return
            text = data.decode(errors="replace")
            event, payload = "item", {"text": text[:2 * LIMIT], "cut": len(text) > 2 * LIMIT,
                                      "rev": rev}
        else:
            item, event, payload = item + ":ack", "update", {"ack": rev, "session": session}
        # no pipes for output: the sync that append starts in the background must not be waited on
        subprocess.run([str(NOTES), "append", "--area", "handoff", "--id", item, "--event", event],
                       input=json.dumps(payload, ensure_ascii=False).encode(errors="replace"),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=NOTES_SECONDS)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass


def session_key(session):
    """A conversation id can be live in more than one Claude home."""
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude").resolve()
    return hashlib.sha256(f"{home}\0{session}".encode()).hexdigest()


def ack_path(session):
    return DIR / f"ack-{session_key(session)}.json"


def ack_expect(session, p):
    """Record which line the next reply of this session has to carry for the handoff p just shown to it, and return the
    line; None where no Stop hook could check it."""
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return None
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return None
    try:
        rev = hashlib.sha256(p.read_bytes()).hexdigest()
        token = f"HANDOFF_ACK:{rev[:8]}:{os.urandom(4).hex()}"
        ack_path(session).write_text(json.dumps({"token": token, "handoff": str(p), "rev": rev, "state": "waiting"}))
    except OSError:
        return None
    try:
        for old in DIR.glob("ack-*.json"):
            if old.stat().st_mtime < time.time() - 2 * 86400:
                old.unlink()
    except OSError:
        pass
    return token


def said(hook, token):
    """Whether a reply of this session holds token. Only its own replies count: the hook's text holds it too."""
    if token in str(hook.get("last_assistant_message") or ""):
        return True
    try:
        with open(hook["transcript_path"], "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - TAIL))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except (OSError, KeyError, TypeError):
        return False
    for line in lines:
        if token not in line:
            continue
        try:
            d = json.loads(line)
            if d["type"] == "assistant" and not d.get("isSidechain") and any(
                    token in x.get("text", "") for x in d["message"]["content"] if x.get("type") == "text"):
                return True
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    return False


def ack_hold(hook):
    """A turn that ends without the line asked for when the handoff was shown is sent back once; what came of it stays
    in the ack file (state ok, ok-reminded or missed). Returns the hook output to print, or None."""
    session = hook.get("session_id")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return None
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return None  # a headless run is one-shot: never hold it
    path = ack_path(session)
    try:
        ack = json.loads(path.read_text())
        state, token, handoff = ack["state"], ack["token"], ack["handoff"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if state not in ("waiting", "reminded"):
        return None
    out = None
    if said(hook, token):
        ack["state"] = "ok" if state == "waiting" else "ok-reminded"  # the reminder itself holds the line
    elif state == "waiting" and not hook.get("stop_hook_active"):
        ack["state"] = "reminded"
        out = {"decision": "block", "reason": f"Your reply did not carry {token}. Read your handoff at {handoff} if its "
                                              "text is not in your context, then reply with that line and go on."}
    else:
        ack["state"] = "missed"
        out = {"systemMessage": f"The session never confirmed its handoff ({handoff}): check that it is following it."}
    try:
        path.write_text(json.dumps(ack))
    except OSError:
        return None  # a state that cannot be kept must not block every turn, nor stop the rest of the hook
    if ack["state"] == "ok" and ack.get("rev"):  # a line asked for before the upgrade has none
        mirror("ack", Path(handoff), ack["rev"], session)
    return out


def checkout_root(cwd):
    """The nearest directory at or above cwd holding .git, by stat alone: no git process on every session start."""
    try:
        for d in (Path(cwd).resolve(), *Path(cwd).resolve().parents):
            if (d / ".git").exists():
                return d
    except (OSError, RuntimeError):
        pass
    return None


def machine_state_line(root):
    """Print a short, untrusted-data-only status line for a laptop-setup checkout."""
    if not (root / "site.yml").is_file() or not (root / "scripts/machine-state.py").is_file():
        return
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                                text=True, timeout=2, env=env)
        current = result.stdout.strip()
        if result.returncode != 0 or not re.fullmatch(r"[0-9a-fA-F]{40,64}", current):
            return
        state_home = Path(os.environ.get("XDG_STATE_HOME") or (HOME / ".local/state"))
        state_file = state_home / "laptop-setup/state.json"
        try:
            raw = state_file.read_text()
        except FileNotFoundError:
            print("laptop-setup: machine state never checked; run make state (no root)")
            return
        saved = json.loads(raw)
        generated = saved["generated_at"]
        stamp = datetime.strptime(generated, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        saved_head = saved["repo"]["head"]
        summary = saved["summary"]
        if (not isinstance(saved_head, str) or not re.fullmatch(r"[0-9a-fA-F]{40,64}", saved_head)
                or not isinstance(summary, str)):
            return
        age = max(0, (datetime.now(timezone.utc) - stamp).total_seconds())
        for unit, scale in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
            if age >= scale or scale == 1:
                age_text = f"{int(age) // scale}{unit}"
                break
        changed = current.lower() != saved_head.lower()
        stale = age > 3600 or changed
        suffix = f"; checked {age_text} ago at {saved_head[:8]}"
        if changed:
            suffix += f" (this checkout at {current[:8]})"
        if stale:
            suffix += "; stale, refresh: make state QUICK=1"
        body = " ".join(summary.splitlines())
        print(body[:max(0, 250 - len(suffix))] + suffix)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return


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
    """<handoff>.done: {"done_at": epoch, "cwd": checkout}, written atomically (agentd reads it)."""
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


def applied_stamp():
    """The successful agents apply time; absent or malformed state is not a signal."""
    state = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state")
    stamp = state / "laptop-setup/applied/agents.json"
    try:
        stamp.stat()
        value = json.loads(stamp.read_text())
        text = value["last_success"]["time"]
        seconds = utc_seconds(text)
        return None if seconds is None else (text, seconds)
    except (OSError, ValueError, KeyError, TypeError):
        return None


MAX_DEPTH = 16  # ancestors walked from the hook to its Claude process


def utc_seconds(text):
    """Epoch seconds for a 'YYYY-MM-DDTHH:MM:SSZ' stamp, or None."""
    if not isinstance(text, str) or not APPLIED_STAMP.fullmatch(text):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def linux_process(pid):
    """(parent, start epoch, process name and command line) from /proc, or None."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rfind(")") + 2:].split()  # begins with field 3 (state)
        btime = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                     if line.startswith("btime "))
        start = btime + int(fields[19]) / os.sysconf("SC_CLK_TCK")  # field 22: starttime
        command = Path(f"/proc/{pid}/comm").read_text().strip() + " " + \
            Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        return int(fields[1]), start, command  # field 4: ppid
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def ps_processes():
    """pid -> (parent, start epoch, command) from one ps snapshot (macOS), or {} on failure."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,lstart=,command="], capture_output=True, text=True,
                             timeout=3, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in out.stdout.splitlines() if out.returncode == 0 else []:
        parts = line.split(None, 7)  # pid, ppid, five lstart words ("Sat Dec  5 02:16:00 2026"), command
        try:
            start = datetime.strptime(" ".join(parts[2:7]), "%a %b %d %H:%M:%S %Y").astimezone().timestamp()
            table[int(parts[0])] = int(parts[1]), start, parts[7] if len(parts) > 7 else ""
        except (ValueError, IndexError):
            continue
    return table


def is_claude(command):
    """Whether a process is the Claude CLI: its name, or the basename of argv[0] or argv[1] (a node or shell launcher),
    is claude. The hook's own `sh -c '... agent-handoff stop'` wrapper does not match."""
    return any(os.path.basename(word) == "claude" for word in command.split()[:3])


def ps_start(pid):
    """Start epoch of one process from `ps -p` (macOS), or None."""
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=3,
                             env={**os.environ, "LC_ALL": "C"})
        return datetime.strptime(out.stdout.strip(), "%a %b %d %H:%M:%S %Y").astimezone().timestamp() \
            if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def process_start(pid):
    """Start epoch of process pid, or None when it is gone."""
    if sys.platform.startswith("linux"):
        info = linux_process(pid)
        return None if info is None else info[1]
    return ps_start(pid)


def claude_process(lookup):
    """(pid, start epoch) of the nearest Claude CLI ancestor of this hook, or None."""
    pid = os.getppid()
    for _ in range(MAX_DEPTH):
        info = lookup(pid)
        if info is None:
            return None
        parent, start, command = info
        if is_claude(command):
            return pid, start
        if parent <= 1:
            return None
        pid = parent
    return None


def claude_start_time(session=None):
    """Start time of the nearest Claude CLI ancestor of this hook, or None. With a session id the answer is cached in
    DIR with the Claude pid: while that process still has that start time, the next turn skips the walk (on macOS a
    snapshot of every process)."""
    fake = os.environ.get("LAPTOP_SETUP_TEST_CLAUDE_START_TIME")  # test seam
    if fake:
        return utc_seconds(fake)
    cache = None
    if isinstance(session, str) and SESSION_ID.fullmatch(session):
        cache = DIR / f"claude-start-{session_key(session)}"
        try:
            pid, start = json.loads(cache.read_text())
            now = process_start(pid)
            if now is not None and abs(now - start) < 2:  # lstart has one-second resolution
                return start
        except (OSError, ValueError, TypeError):
            pass
    found = claude_process(linux_process if sys.platform.startswith("linux") else ps_processes().get)
    if found is None:
        return None
    if cache is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(found))
            for old in DIR.glob("claude-start-*"):  # a session's cache is dead a month after its last turn
                if old.stat().st_mtime < time.time() - 30 * 86400:
                    old.unlink()
        except OSError:
            pass
    return found[1]


def stale_settings_candidate(hook):
    """Cheap checks first; return the apply stamp and marker only when the session predates it."""
    stamp = applied_stamp()
    session = hook.get("session_id")
    if stamp is None or not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return None
    text, applied_at = stamp
    started = claude_start_time(session)
    if started is None or started >= applied_at:
        return None
    # Once per process, however many applies follow; a restart under the same id (--continue) can be told again.
    ident = session_key(session) + "\0" + str(started)
    marker = DIR / f"stale-settings-{hashlib.sha256(ident.encode()).hexdigest()}.shown"
    return None if marker.exists() else (text, marker)


def nothing_running(hook):
    """Only completed jobs and no timers. Missing or unknown status cannot establish that."""
    tasks = hook.get("background_tasks")
    return (hook.get("session_crons") == [] and isinstance(tasks, list)
            and all(isinstance(t, dict) and t.get("status") == "completed" for t in tasks))


def standing_hold(hook, p):
    """Why a session with standing work must not end its turn: nothing would wake it again."""
    if not nothing_running(hook):
        return None  # something will wake it, or this Claude Code does not say
    owner = named(hook.get("session_id"))
    if not p or not p.is_file() or not owner:
        return None  # unnamed sessions share a checkout's handoff
    done = finished(p)
    if done and (os.environ.get("AGENT_START_STANDING") != "1" or started_by_agent_start() != owner):
        return None  # only the standing swarm session itself can finish a task and still have a role
    if not STANDING.search(p.read_text(errors="replace")):
        return None
    held = p.with_suffix(".held")
    try:
        if marker_fresh(held, HOLD_EVERY):
            return None  # asked a moment ago: never trap a session
    except OSError:
        pass  # no marker, or one removed since: ask
    held.touch()
    if done:
        return (f"You marked the task done, but your swarm handoff ({p}) still has a Standing: line and nothing "
                "will wake you. Leave the finished task closed. If authorized standing work remains, update the "
                "handoff and continue or arm a watcher or timer. Otherwise remove the Standing: line and run "
                "agent-handoff done again after saving.")
    return (f"Your handoff ({p}) has standing work, and nothing would wake you after this turn. Take the next useful "
            "item now. If every item is blocked, first arm what will wake you (a background watcher on what you wait "
            "for, or CronCreate 30 minutes or more out). If the user ended the request, delete the Standing: line.")


def last_reply(transcript):
    """Text of the last main-thread assistant message in the transcript's end, or ''."""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - REPLY_TAIL))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    text = ""
    for line in data.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("isSidechain") or d.get("type") != "assistant":
            continue
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        c = msg.get("content")
        parts = [x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text"] if isinstance(c, list) \
            else [c] if isinstance(c, str) else []
        if parts:  # a tool-only message keeps the last text before it out of the answer: only the final reply counts
            text = "\n".join(p for p in parts if isinstance(p, str))
        else:
            text = ""
    return text.strip()


def owner_hold(hook, p):
    """Why a session with standing work must not end its turn holding for the owner when it names nothing only he can give
    (prompt audit 2026-12-25, clusters 4 and 5: "held for your OK" on work the standing rules already decide)."""
    if hook.get("stop_hook_active") or not isinstance(hook.get("transcript_path"), str):
        return None  # already sent back once this turn
    if not p or not p.is_file() or finished(p) or not named(hook.get("session_id")):
        return None
    if not STANDING.search(p.read_text(errors="replace")):
        return None
    lines = last_reply(hook["transcript_path"]).splitlines()
    tail = "\n".join(x for x in lines if not x.lstrip().startswith(">"))[-700:]  # quoted history is not this reply's hold
    if not OWNER_HOLD.search(tail) or any(not NEGATED.search(tail[max(0, m.start() - 24):m.start()])
                                          for m in OWNER_TRIGGER.finditer(tail)):
        return None  # no hold, or it names a trigger ("no sudo was needed" names none)
    # stop_hook_active above is its only loop guard within a turn; this marker spaces the asks across turns
    held = p.with_suffix(".owner-held")  # its own marker: standing_hold still asks on its own schedule
    lock = os.open(p.parent, os.O_RDONLY)  # one lock for the read, the expiry decision and the write: two stops never both ask
    try:
        for _ in range(int(LOCK_WAIT / 0.05)):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.05)
        else:
            return None  # another stop is deciding right now: it asks, or has just asked
        try:
            age = time.time() - held.stat().st_mtime
        except FileNotFoundError:
            age = None
        if age is not None and -MARKER_SKEW <= age < HOLD_EVERY:  # a marker dated far in the future is stale, not a reason to stay quiet
            return None  # asked a moment ago: never trap a session
        fresh = held.with_name("%s.%d" % (held.name, os.getpid()))
        fresh.unlink(missing_ok=True)
        os.close(os.open(fresh, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600))
        os.replace(fresh, held)  # the old marker, a link included, is replaced and never written through
    finally:
        os.close(lock)
    return ("A hold needs a named owner-only trigger (touch, root, login, signing, money, permanent deletion, a public post or "
            "message sent as him, more rights for agents, repository settings, a restriction he set, a push to a branch with an "
            "open PR). If you cannot name one, act on your standing authority, say which you chose, and keep working.")


def unbounded_watchers(tasks):
    """The running shell tasks that loop on sleep with no deadline: nothing makes them end if their marker never comes."""
    return [t for t in tasks if isinstance(t, dict) and t.get("type") == "shell" and t.get("status") in ("running", "starting")
            and isinstance(t.get("command"), str) and UNBOUNDED_WATCH.search(t["command"])
            and not BOUNDED_WATCH.search(t["command"])]


def idle_hold(hook):
    """Why a named session must not end its turn: it promised to continue and nothing would wake it, or the only thing
    that would is a watcher that may never end (Gym Swim idled 30 minutes on both, 2026-12-15)."""
    tasks, crons = hook.get("background_tasks"), hook.get("session_crons")
    if not isinstance(tasks, list) or not isinstance(crons, list) or hook.get("stop_hook_active"):
        return None  # this Claude Code does not say, or the session was already sent back once this turn
    session = hook.get("session_id")
    if not named(session) or not isinstance(hook.get("transcript_path"), str):
        return None
    live = [t for t in tasks if not isinstance(t, dict) or t.get("status") in ("running", "starting", None)]
    stuck = unbounded_watchers(live)
    if live or crons:
        if not stuck or len(stuck) != len(live) or crons:
            return None  # something bounded will wake it
        what = "your only watcher has no deadline and may never end"
    else:
        reply = last_reply(hook["transcript_path"])
        if not reply or reply.endswith("?") or not WAIT_PROMISE.search(reply[-700:]):
            return None
        what = "your last message promises to continue, and nothing is running that would wake you"
    held = DIR / f"wait-held-{session_key(session)}"
    try:
        if marker_fresh(held, WAIT_HOLD_EVERY):
            return None  # asked a moment ago: never trap a session
    except OSError:
        pass
    try:
        held.parent.mkdir(parents=True, exist_ok=True)
        held.touch()
    except OSError:
        return None
    return (f"Nothing will wake you after this turn: {what}. Do one of these now: start the job itself with "
            "run_in_background (no &, nohup or setsid around it), or wait on it with `agent-wait --timeout 45m pid P` / "
            "`file LOG REGEX --pid P` / `cmd TEST` as a background job (it ends with WAIT-DONE, WAIT-TIMEOUT or WAIT-DEAD), "
            "or CronCreate 30 minutes or more out; or take the next item. If you are done or only the user can act, say "
            "that plainly and end the turn again.")


def compact_window():
    """The auto-compact window this session runs with (settings env), else Claude's 200k default for this fleet."""
    try:
        window = int(os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") or 0)
    except ValueError:
        window = 0
    return window if window >= 20_000 else DEFAULT_WINDOW


def restart_reason(context, hook):
    """Why this session should hand off and restart now: its context reached RESTART_FRACTION of the compact window
    (auto-compact fires about 33k tokens below the window, so the handoff comes first), or it is old and big enough
    that a fresh start pays; else None."""
    if context >= RESTART_FRACTION * compact_window():
        return "context"
    if context >= RESTART_AGE_MIN_TOKENS:
        started = claude_start_time(hook.get("session_id"))
        if started is not None and time.time() - started >= RESTART_AGE:
            return "age"
    return None


def claude_pid():
    """The pid of the Claude Code process running this hook, or None."""
    fake = os.environ.get("LAPTOP_SETUP_TEST_CLAUDE_PID")  # test seam
    if fake:
        return int(fake)
    found = claude_process(linux_process if sys.platform.startswith("linux") else ps_processes().get)
    return found[0] if found else None


CLAIM_LIVES = 2 * 3600  # seconds a claimed marker (mtime = when it was claimed) still means "an executor is restarting it"


def restart_marker(hook, owner, p, reason, context, pid):
    """Write the marker an executor (agentd restart) acts on: this session's handoff is saved and it is idle.
    cwd is the folder the named session started in (what its handoff is keyed by), current_cwd where it is now."""
    session = hook["session_id"]
    marker = restart_marker_path(session)
    try:
        seen = os.stat(hook["transcript_path"]).st_mtime_ns
    except (OSError, KeyError, TypeError):
        seen = None
    body = {"v": 1, "session_id": session, "session_name": owner[0], "pid": pid, "cwd": owner[1],
            "current_cwd": hook.get("cwd") or os.getcwd(), "transcript": hook.get("transcript_path"),
            "transcript_mtime_ns": seen, "handoff": str(p), "rev": hashlib.sha256(p.read_bytes()).hexdigest(),
            "at": time.time(),
            "reason": reason, "tokens": context}
    try:
        if MARKERS.is_symlink():
            return False  # never follow a link planted where the markers live
        MARKERS.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(MARKERS, 0o700)
    except OSError:
        return False
    try:
        marker.with_suffix(".claimed").unlink()  # a claim from an earlier marker is not this one's
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=MARKERS, suffix=".tmp")  # mode 0600, a name no other writer shares
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(body))
        os.replace(tmp, marker)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    try:
        for old in [*MARKERS.glob("*.json"), *MARKERS.glob("*.claimed")]:  # a session that died leaves one behind
            if old.stat().st_mtime < time.time() - 2 * 86400:
                old.unlink()
    except OSError:
        pass
    return body["rev"]  # what the marker records, for the notes mirror


def restart_live(session):
    """True while a marker under an hour old, or a claim under CLAIM_LIVES old, exists; older ones are removed."""
    if MARKERS.is_symlink():
        return False  # nothing is read or removed through a link planted where the markers live
    marker = restart_marker_path(session)
    for f, lives in ((marker, 3600), (marker.with_suffix(".claimed"), CLAIM_LIVES)):
        try:
            if marker_fresh(f, lives):  # one dated far ahead is stale: removed below
                return True
            f.unlink()
        except OSError:
            pass
    return False


def restart_cancel(session):
    """The session works again: a marker issued for it goes with the restart state, so a later restart starts from a
    fresh ask. Returns "claimed" when an executor renamed the marker to <hash>.claimed first: it owns the restart now.
    With no marker issued, the ask state stays (the cooldown and the three-ask cap still count)."""
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session) or MARKERS.is_symlink():
        return None
    marker = restart_marker_path(session)
    state_file = DIR / f"restart-{session_key(session)}.json"
    try:
        marker.unlink()
    except FileNotFoundError:
        claim = marker.with_suffix(".claimed")
        try:
            if marker_fresh(claim, CLAIM_LIVES):
                return "claimed"
            claim.unlink()  # an executor that died after claiming: the session was never restarted
        except FileNotFoundError:
            try:  # a marker was issued (state is done) and an executor gave up by deleting its claim
                if not json.loads(state_file.read_text()).get("done"):
                    return None
            except (OSError, ValueError, AttributeError):
                return None
        except OSError:
            return None
    except OSError:
        return None
    try:
        state_file.unlink()
    except OSError:
        pass
    return "cancelled"


def restart_marker_path(session):
    return MARKERS / f"{session_key(session)[:16]}.json"


def restart_pending(hook):
    """A restart-ready marker written in the last RESTART_GRACE seconds: the session waits for its restart instead of
    being sent back to work (which would make the saved handoff stale). With no executor it works again after the grace."""
    session = hook.get("session_id")
    if not isinstance(session, str) or MARKERS.is_symlink():
        return False
    try:
        return marker_fresh(restart_marker_path(session), RESTART_GRACE)
    except OSError:
        return False


def restart_monitor(hook, p, automatic):
    """A named session near its compact window (or old) saves its handoff and says it is ready to be restarted fresh,
    so a clean restart comes before auto-compaction. Asks (a block) for the handoff at most RESTART_ASKS times, 10
    minutes apart; once the handoff changed and nothing runs in the background, writes the restart-ready marker.
    Returns the hook output to print, or None."""
    session, tp = hook.get("session_id"), hook.get("transcript_path")
    owner = named(session)
    if not owner or not p or not isinstance(tp, str) or not SESSION_ID.fullmatch(session):
        return None
    if not isinstance(hook.get("background_tasks"), list) or not isinstance(hook.get("session_crons"), list):
        return None  # this Claude Code cannot tell us the session is idle: never ask for a handoff nothing will act on
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return None  # a headless run is one-shot: it never needs a restart
    try:
        if os.stat(tp).st_size < MIN_RESTART_TRANSCRIPT:
            return None
        context, _ = last_turns(tp)
    except OSError:
        return None
    reason = restart_reason(context, hook)
    if reason is None:
        return None
    state_file = DIR / f"restart-{session_key(session)}.json"
    try:
        state = json.loads(state_file.read_text())
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        return None
    if state.get("done"):
        if restart_live(session):
            return None
        # the marker went stale or an executor gave up: the ask budget stays, and only a save newer than the marked one
        # marks again, also one made before this Stop. State that did not record it takes the file as it is now.
        state.pop("done")
        state["handoff_mtime"] = state.pop("marked_mtime", p.stat().st_mtime if p.is_file() else 0)
        state_file.write_text(json.dumps(state))
    if finished(p):
        return None  # a fresh session would be told to continue a task that is done; old state is reset first
    pid = claude_pid()
    if pid is None:
        return None
    asks, now = int(state.get("asks") or 0), time.time()
    mtime = p.stat().st_mtime if p.is_file() else 0
    state_file.parent.mkdir(parents=True, exist_ok=True)
    if automatic and asks and mtime > state.get("handoff_mtime", 0):  # saved since we asked
        if not nothing_running(hook):
            return None  # work is running (or this Claude Code does not say): its end wakes the session, then we look again
        rev = restart_marker(hook, owner, p, reason, context, pid)
        if not rev:
            return None
        state.update(done=True, marked_mtime=mtime)
        state_file.write_text(json.dumps(state))
        mirror("item", p, rev)
        return {"systemMessage": f"Handoff saved at {context // 1000}k tokens ({reason}): the executor will check whether a fresh session "
                                 "can take over."}
    if hook.get("stop_hook_active") or asks >= RESTART_ASKS or now - float(state.get("asked_at") or 0) < RESTART_ASK_EVERY:
        return None
    state.update(asks=asks + 1, asked_at=now, handoff_mtime=mtime)
    state_file.write_text(json.dumps(state))
    if not automatic:
        return {"systemMessage": f"Save your handoff at {p} before compaction. No automatic restart is configured."}
    return {"decision": "block", "reason": (
        f"This session has reached {context // 1000}k tokens of context ({reason}); a clean restart beats auto-compaction. "
        f"Save your handoff now at {p}: goal, decisions and why, done, next, branches/PRs/paths, held items, what waits on "
        "the owner, peers, and the Standing: line if it applies; under a page. Start no new long task, then end your turn: "
        "a fresh session continues from the file once nothing is running.")}


def stop(hook):
    """The read check first: a session sent back for its line hears nothing else; its warning otherwise joins what the
    rest of the hook says, so a session that never confirmed is still held to its standing work."""
    p = hook_path(hook)
    if not note_work(p):
        print(json.dumps({"systemMessage": WORK_ERROR}))
        return
    ack = ack_hold(hook)
    if ack and "decision" in ack:
        print(json.dumps(ack))
        return
    out = stop_output(hook, p)
    if ack:
        also = (out or {}).get("systemMessage")
        out = dict(out or {}, systemMessage=ack["systemMessage"] + (f"\n{also}" if also else ""))
    if out:
        print(json.dumps(out))


def stop_failure(hook):
    """A turn that ended on an API error: record the closed error kind, the session's name and its folder, and
    mirror it to the notes store for the manager. The error's own text is never kept: an API error body can echo
    prompt text, account ids or secrets. Never answers the hook: StopFailure output is ignored, and nothing here
    retries, resumes or restarts the session."""
    session = hook.get("session_id")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return
    kind = hook.get("error")
    kind = kind if kind in ERROR_KINDS else "unknown"
    cwd = hook.get("cwd")
    owner = named(session)
    body = {"v": 1, "session_id": session, "session_name": owner[0][:200] if owner else None, "error": kind,
            "cwd": cwd if isinstance(cwd, str) and len(cwd) <= 1024 else None, "work": bool(work_session()),
            "at": int(time.time())}
    try:
        if FAILURES.is_symlink():
            return  # never follow a link planted where the records live
        FAILURES.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(FAILURES, 0o700)
    except OSError:
        return
    path = FAILURES / f"{session_key(session)[:16]}.json"
    # `at` is the latest failure; `mirrored_at` the last time the store was told, and the same failure (as failure_digest
    # says) is mirrored again only an hour after that, so an ongoing outage shows up hourly with a current `at`
    mirrored_at = 0
    try:
        before = json.loads(path.read_text()) if path.is_file() and not path.is_symlink() else {}
        if failure_digest(before) == failure_digest(body):
            mirrored_at = int(before.get("mirrored_at") or 0)
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        pass
    repeat = 0 <= body["at"] - mirrored_at < FAILURE_MIRROR_EVERY  # a clock set back mirrors again
    body["mirrored_at"] = mirrored_at if repeat else body["at"]
    fd, tmp = tempfile.mkstemp(dir=FAILURES, suffix=".tmp")
    try:
        text = json.dumps(body)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return
    for old in [*FAILURES.glob("*.json"), *FAILURES.glob("*.tmp")]:  # a session that died, or a hook cut off, leaves one
        try:  # one file at a time: a vanished one does not end the sweep
            if old.lstat().st_mtime < time.time() - FAILURE_KEEP:
                old.unlink()
        except OSError:
            pass
    if not repeat:
        mirror("failure", path, failure_digest(body))


def stop_output(hook, p):
    """What the Stop hook answers apart from the read check, or None. p: this session's handoff path."""
    launch = started_by_agent_start()
    automatic = (launch is not None and os.environ.get("AGENT_HARNESS") == "claude"
                 and launch == named(hook.get("session_id")) and os.access(HOME / ".local/bin/agentd-restart", os.X_OK))
    out = restart_monitor(hook, p, automatic)
    if automatic and out:
        return out
    reason = None
    if not automatic or not restart_pending(hook):
        try:
            owner = owner_hold(hook, p)
        except OSError:
            owner = None  # a marker it cannot read or write must not cost the other checks
        # the owner reason goes back with whichever of the others fired, since the re-stop carries stop_hook_active
        reason = " ".join(r for r in (owner, standing_hold(hook, p) or idle_hold(hook)) if r) or None
    if reason:
        # on "claimed" each check that fired has set its marker though nothing is sent: harmless, the session restarts
        if restart_cancel(hook.get("session_id")) == "claimed" and automatic:
            return None  # an executor took the marker and is restarting this session: no hold, let it go idle
        return dict(out or {}, decision="block", reason=reason)
    if out:
        return out
    stale = stale_settings_candidate(hook)
    done, shown = None, None
    if p and finished(p):
        try:
            done = json.loads(done_path(p).read_text())["done_at"]
            shown = done_path(p).with_suffix(".shown")
        except (OSError, ValueError, KeyError, TypeError):
            done = None
        if done is not None:
            try:
                if shown.read_text().strip() == str(done):
                    done = None  # once per finished task
            except OSError:
                pass
    if stale is None and done is None:
        return None
    if os.stat(hook["transcript_path"]).st_size < MIN_TRANSCRIPT:
        return None  # too short to hold NUDGE_AT tokens: nothing to say yet, and a later turn looks again
    context, human = last_turns(hook["transcript_path"])
    messages = []
    if done is not None:
        if done <= human:  # a message came after it: the session moved on, never nudge for this one again
            shown.write_text(str(done))
        elif context >= NUDGE_AT:
            shown.write_text(str(done))
            messages.append(f"Task done and its handoff saved, with {context // 1000}k tokens of context: "
                            f"/clear starts the next task fresh.")
    if stale is not None:
        stamp, marker = stale
        if context > NUDGE_AT:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(stamp)
            messages.append(f"agent settings were applied after this session started ({stamp}); restart it at an idle "
                            f"point with no background work running (same launcher, --continue) to pick them up.")
    return {"systemMessage": "\n".join(messages)} if messages else None


def main(argv):
    if len(argv) >= 3 and argv[0] == "mirror":
        mirror_run(*argv[1:5])
        return 0
    if not argv or argv[0] not in ("path", "show", "done", "session-start", "pre-compact", "stop", "stop-failure"):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    if argv[0] in ("session-start", "pre-compact", "stop", "stop-failure"):
        try:
            {"session-start": session_start, "pre-compact": pre_compact, "stop": stop,
             "stop-failure": stop_failure}[argv[0]](json.load(sys.stdin))
        except Exception:  # a hook must never fail a session
            pass
        return 0
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    p = path_for(os.getcwd(), session, named(session) if session else started_by_agent_start())
    if not p:
        print("agent-handoff: outside a repository the handoff is per session, and no session id is set "
              "(CLAUDE_CODE_SESSION_ID): work from a checkout", file=sys.stderr)
        return 2
    if not note_work(p):
        print(WORK_ERROR, file=sys.stderr)
        return 1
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
