#!/usr/bin/env python3
"""slot-watch: log in to a booking site and report open slots that are new since the last run. It never books.

Run it under agent-cred so the login never appears in argv, a file or output:

  agent-cred run --env SLOT_WATCH_USER=gym.username --env SLOT_WATCH_PASS=gym.password -- slot-watch NAME

NAME selects ~/.config/slot-watch/NAME.json (private: it holds the site address, so it is never committed):

  {"login_url": "https://...", "user_field": "username", "pass_field": "password", "extra_fields": {"remember": "0"},
   "slots_url": "https://...",
   "json_path": ["data", "slots"], "id": "id", "label": ["start", "lane"]}     # slots are a JSON list
  or "slots_regex": "(?P<start>...)(?P<lane>...)"                             # slots are matched in the page text

Sites behind a bot check (Mindbody, for one) cannot be logged in to by a script, and this tool never tries to get past one.
For those, a real signed-in browser session (Claude in Chrome) copies the schedule page's text to a file and this tool only
compares it, with no network and no credential:

  slot-watch NAME --text FILE     # FILE, or - for stdin; the config needs {"slots_regex": "..."} and may add
                                  # "empty_text": "<what the page says when no slot is open>"; with no match and no
                                  # such text the state is kept (a bot-check page matches nothing)

Output: one `NEW <label>` line per slot not seen before, then `SEEN n` (all slots currently open). State lives in
~/.local/state/slot-watch/NAME.json (only slot ids; an empty page clears it, so a slot that reopens is announced again). Exit codes: 0 ok, 1 error, 2 usage or bad config, 3 login rejected.
Errors name the step, never a response body, header or the credential.
"""
import http.client
import hashlib
import http.cookiejar
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
TIMEOUT = 30
MAX_BYTES = 5_000_000
MAX_LABEL = 200
MAX_ID = 64
MAX_SLOTS = 1000  # a regex with overlapping captures cannot grow the state or the output without bound


class Fail(Exception):
    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


def allow_http():
    """Plain http exists for the test suite only."""
    return os.environ.get("SLOT_WATCH_TEST") == "1" and bool(os.environ.get("SLOT_WATCH_ALLOW_HTTP"))


def clean(text, cap=MAX_LABEL):
    return "".join(c if c.isprintable() else "?" for c in text)[:cap]


def config_dir():
    return os.environ.get("SLOT_WATCH_CONFIG") or os.path.join(os.path.expanduser("~"), ".config", "slot-watch")


def state_dir():
    return os.environ.get("SLOT_WATCH_STATE") or os.path.join(os.path.expanduser("~"), ".local", "state", "slot-watch")


def load_text_config(name):
    cfg = load_config(name, text_mode=True)
    if not cfg.get("slots_regex"):
        raise Fail("--text needs slots_regex in the config", 2)
    return cfg


def read_text(src):
    try:
        if src == "-":
            raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        else:
            with open(src, "rb") as f:
                raw = f.read(MAX_BYTES + 1)
    except OSError:
        raise Fail("cannot read the text file", 2)
    if len(raw) > MAX_BYTES:
        raise Fail("text too large", 2)
    return raw.decode("utf-8", "replace")


def load_config(name, text_mode=False):
    path = os.path.join(config_dir(), name + ".json")
    try:
        with open(path) as f:
            cfg = json.load(f)
    except OSError:
        raise Fail(f"no config {path}", 2)
    except ValueError:
        raise Fail(f"config {path} is not valid JSON", 2)
    if not isinstance(cfg, dict):
        raise Fail(f"config {path} must be a JSON object", 2)
    if not isinstance(cfg.get("extra_fields", {}), dict):
        raise Fail("extra_fields must be an object", 2)
    if text_mode:
        if not isinstance(cfg.get("slots_regex"), str):
            return {}
        try:
            re.compile(cfg["slots_regex"])
        except re.error:
            raise Fail("slots_regex does not compile", 2)
        return cfg
    for key in ("login_url", "user_field", "pass_field", "slots_url"):
        if not isinstance(cfg.get(key), str) or not cfg[key]:
            raise Fail(f"config needs {key}", 2)
    for key in ("login_url", "slots_url"):
        if urllib.parse.urlsplit(cfg[key]).scheme != "https" and not allow_http():
            raise Fail(f"{key} must be https", 2)
    if bool(cfg.get("json_path") is not None or cfg.get("id")) == bool(cfg.get("slots_regex")):
        raise Fail("config needs either json_path with id and label, or slots_regex", 2)
    if cfg.get("slots_regex"):
        try:
            re.compile(cfg["slots_regex"])
        except (re.error, TypeError):
            raise Fail("slots_regex does not compile", 2)
    else:
        if not isinstance(cfg.get("json_path"), list) or not isinstance(cfg.get("id"), str) or not isinstance(cfg.get("label"), list):
            raise Fail("json_path (list), id (string) and label (list) are all needed", 2)
        if not all(isinstance(k, str) for k in cfg["json_path"] + cfg["label"]):
            raise Fail("json_path and label hold strings", 2)
    return cfg


def make_opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoHttpDowngrade())


class _NoHttpDowngrade(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https" and not allow_http():
            raise Fail("redirected away from https", 1)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(opener, url, data=None, step="request"):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    try:
        with opener.open(urllib.request.Request(url, data=body), timeout=TIMEOUT) as r:
            raw = r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        if step == "login" and e.code in (401, 403):
            raise Fail("login rejected", 3)
        raise Fail(f"{step} failed: HTTP {e.code}")
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as e:
        raise Fail(f"{step} failed: {type(e).__name__}")
    if len(raw) > MAX_BYTES:
        raise Fail(f"{step} response too large")
    return raw.decode("utf-8", "replace")


def login(opener, cfg, user, password):
    fields = dict(cfg.get("extra_fields") or {})
    fields[cfg["user_field"]] = user
    fields[cfg["pass_field"]] = password
    page = fetch(opener, cfg["login_url"], fields, "login")
    marker = cfg.get("login_failed_text")
    if marker and marker in page:
        raise Fail("login rejected", 3)


def dig(obj, path):
    for key in path:
        if isinstance(obj, dict) and key in obj:
            obj = obj[key]
        else:
            raise Fail("slot data not where the config says")
    return obj


def parse_slots(cfg, text):
    """Return {slot id: label}."""
    slots = {}
    if cfg.get("slots_regex"):
        for m in re.finditer(cfg["slots_regex"], text):
            parts = [v for v in m.groupdict().values() if v]
            full = clean(" ".join(parts) if parts else m.group(0), None).strip()
            if full:
                # The id is the whole text, so two slots that share their first MAX_LABEL characters stay apart; a long one
                # is kept as a digest behind a NUL, which a cleaned label never holds (the state holds short ids).
                sid = full if len(full) <= MAX_ID else "\0sha256:" + hashlib.sha256(full.encode()).hexdigest()[:32]
                slots[sid] = full[:MAX_LABEL]
                if len(slots) > MAX_SLOTS:
                    raise Fail(f'slot response exceeds the {MAX_SLOTS} distinct slot limit')
        return slots
    try:
        items = dig(json.loads(text), cfg["json_path"])
    except (ValueError, RecursionError):
        raise Fail("slots response is not JSON (login probably failed)")
    if not isinstance(items, list):
        raise Fail("slot data is not a list")
    for it in items:
        if not isinstance(it, dict) or cfg["id"] not in it:
            raise Fail("a slot lacks the id field")
        label = clean(" ".join(str(it.get(k, "")) for k in cfg["label"])).strip()
        slots[str(it[cfg["id"]])] = label or clean(str(it[cfg["id"]]))
    return slots


def load_state(name):
    try:
        with open(os.path.join(state_dir(), name + ".json")) as f:
            seen = json.load(f)
        return set(seen) if isinstance(seen, list) else set()
    except (OSError, ValueError):
        return set()


def save_state(name, ids):
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    path = os.path.join(state_dir(), name + ".json")
    fd, tmp = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=state_dir())  # 0600, unique per run
    with os.fdopen(fd, "w") as f:
        json.dump(sorted(ids), f)
    os.replace(tmp, path)


def report(name, slots):
    seen = load_state(name)
    for sid in sorted(set(slots) - seen):
        print("NEW", slots[sid])
    print("SEEN", len(slots))
    save_state(name, set(slots))


def main(argv):
    if len(argv) == 3 and argv[1] == "--text":
        name = argv[0]
        if not NAME_RE.match(name):
            raise Fail("NAME may use letters, digits, . _ - only", 2)
        cfg = load_text_config(name)
        text = read_text(argv[2])
        slots = parse_slots(cfg, text)
        if not slots and not (cfg.get("empty_text") and cfg["empty_text"] in text):
            # A capture of a bot-check or logged-out page matches nothing too: keep the state, so nothing is re-announced.
            print("SEEN 0")
            print("slot-watch: no slot matched slots_regex and no empty_text marker; state kept", file=sys.stderr)
            return 0
        report(name, slots)
        return 0
    if len(argv) != 1 or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    name = argv[0]
    if not NAME_RE.match(name):
        raise Fail("NAME may use letters, digits, . _ - only", 2)
    cfg = load_config(name)
    user, password = os.environ.get("SLOT_WATCH_USER", ""), os.environ.get("SLOT_WATCH_PASS", "")
    if not user or not password:
        raise Fail("SLOT_WATCH_USER and SLOT_WATCH_PASS are not set: run under agent-cred run --env ...", 2)
    opener = make_opener()
    login(opener, cfg, user, password)
    slots = parse_slots(cfg, fetch(opener, cfg["slots_url"], None, "slot list"))
    if not slots and cfg.get("slots_regex"):
        # Every run logs in again, so an empty page is taken as empty (a slot that comes back is announced again); the
        # note is for a page whose layout changed.
        print("slot-watch: no slot matched slots_regex (an empty page, or a changed layout)", file=sys.stderr)
    report(name, slots)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Fail as e:
        print(f"slot-watch: {e}", file=sys.stderr)
        sys.exit(e.code)
    except Exception as e:  # never a traceback: it could carry request data
        print(f"slot-watch: failed: {type(e).__name__}", file=sys.stderr)
        sys.exit(1)
