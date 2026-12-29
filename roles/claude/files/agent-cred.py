#!/usr/bin/env python3
"""agent-cred: let agents use a stored credential without ever seeing or printing it (docs/agent-vault.md).

  agent-cred run --env VAR=NAME[.field] [--env ...] -- CMD ARGS...
      Fetch the named secrets from the Bitwarden Secrets Manager project the read token can see, pass them to CMD in
      its environment only, and replace them with [REDACTED:NAME] in CMD's stdout and stderr.
      NAME is the secret's key; a JSON value {"url","username","password"} is read by .field (default: password).
  agent-cred list         names and URLs only
  agent-cred check        token present, vault reachable; prints no values
  agent-cred setup        owner: store the read token (hidden prompt, never argv) in the OS keyring
  agent-cred add NAME     owner: create a secret (hidden prompts for the write token and the password)

No command prints a secret. This is hygiene, not a sandbox: see "Threat model" in the design document.
Exit codes: 0 ok, 1 error, 2 usage, 3 keyring locked (never prompts), 4 not set up.
"""

import base64
import getpass
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.parse

SERVICE = "laptop-setup-agent-cred"
ACCOUNT = "read-token"
MIN_SECRET_LEN = 6
KEYRING_TIMEOUT = 8
EXIT_LOCKED = 3
EXIT_NOT_SETUP = 4

# Overrides exist for the test suite only.
TEST = os.environ.get("AGENT_CRED_TEST") == "1"


def tool(name):
    if TEST and os.environ.get("AGENT_CRED_" + name.upper().replace("-", "_")):
        return os.environ["AGENT_CRED_" + name.upper().replace("-", "_")]
    return {"security": "/usr/bin/security"}.get(name) or shutil.which(name) or name


class Fail(Exception):
    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


# --- keyring (never prompts: bounded, no stdin, locked state reported) ---
def _run_quiet(argv, stdin_text=None):
    try:
        return subprocess.run(argv, input=stdin_text, capture_output=True, text=True, timeout=KEYRING_TIMEOUT,
                              stdin=None if stdin_text is not None else subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None


def keyring_get():
    if sys.platform == "darwin":
        sec = tool("security")
        info = _run_quiet([sec, "show-keychain-info"])
        if info is None or info.returncode != 0:
            raise Fail("vault locked: the login keychain is locked or unavailable", EXIT_LOCKED)
        r = _run_quiet([sec, "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"])
    else:
        # Ask the Secret Service whether the collection is locked first: a lookup on a locked one opens an unlock dialog.
        # Properties.GetAll, never Properties.Get: gnome-keyring 50 aborts on a new connection's first Get and locks the
        # login keyring (docs/logins.md, Locked keyring after a crash).
        g = _run_quiet([tool("busctl"), "--user", "call", "org.freedesktop.secrets",
                        "/org/freedesktop/secrets/collection/login", "org.freedesktop.DBus.Properties", "GetAll", "s",
                        "org.freedesktop.Secret.Collection"])
        if g is None or g.returncode != 0 or '"Locked" b false' not in g.stdout:
            raise Fail("vault locked: the keyring is locked or has no session bus", EXIT_LOCKED)
        r = _run_quiet([tool("secret-tool"), "lookup", "service", SERVICE, "account", ACCOUNT])
    if r is None:
        raise Fail("vault locked: the keyring did not answer", EXIT_LOCKED)
    token = r.stdout.strip()
    if r.returncode != 0 or not token:
        raise Fail("not set up: no read token stored; the owner runs `make agent-cred-setup`", EXIT_NOT_SETUP)
    return token


def keyring_set(token):
    """Store through stdin, never argv, so the token is not in `ps`."""
    if any(c in token for c in " \t\r\n\"'\\"):
        raise Fail("token has characters the keyring helper cannot take safely")
    if sys.platform == "darwin":
        line = f"add-generic-password -U -s {SERVICE} -a {ACCOUNT} -w {token}\n"
        r = _run_quiet([tool("security"), "-i"], stdin_text=line)
    else:
        r = _run_quiet([tool("secret-tool"), "store", "--label", SERVICE, "service", SERVICE, "account", ACCOUNT],
                       stdin_text=token)
    if r is None or r.returncode != 0:
        raise Fail("could not store the token in the keyring (locked?)", EXIT_LOCKED)
    if keyring_get() != token:
        raise Fail("the keyring did not keep the token")


# --- bws ---
def bws(args, token):
    """Run bws with the token in the environment only, and its state/cache in a throwaway HOME."""
    with tempfile.TemporaryDirectory(prefix="agent-cred-") as home:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_CRED", "BWS_"))}
        env.update({"HOME": home, "XDG_CONFIG_HOME": home, "XDG_CACHE_HOME": home, "BWS_ACCESS_TOKEN": token})
        try:
            r = subprocess.run([tool("bws")] + args, env=env, capture_output=True, text=True, timeout=60,
                               stdin=subprocess.DEVNULL)
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            raise Fail(f"bws unavailable: {type(e).__name__}")
    if r.returncode != 0:
        # bws stderr can echo arguments: show only that it failed.
        raise Fail(f"bws {args[0]} {args[1] if len(args) > 1 else ''} failed (exit {r.returncode})")
    return r.stdout


def load_secrets(token):
    try:
        items = json.loads(bws(["secret", "list", "--output", "json"], token))
    except json.JSONDecodeError:
        raise Fail("bws returned something that is not JSON")
    return {i["key"]: i["value"] if isinstance(i.get("value"), str) else ""
            for i in items if isinstance(i, dict) and isinstance(i.get("key"), str)}


def field_of(name, raw, field):
    try:
        obj = json.loads(raw)
    except ValueError:
        obj = None
    if isinstance(obj, dict):
        if field not in obj or not isinstance(obj[field], str):
            raise Fail(f"secret {name} has no field {field}")
        return obj[field]
    if field != "password":
        raise Fail(f"secret {name} is not JSON, so it has no field {field}")
    return raw


# --- redaction ---
def variants(value):
    b = value.encode()
    quoted = urllib.parse.quote(value, safe="")
    out = {b, base64.b64encode(b), base64.b64encode(b).rstrip(b"="), base64.urlsafe_b64encode(b),
           base64.urlsafe_b64encode(b).rstrip(b"="), quoted.encode(), quoted.lower().encode(),
           urllib.parse.quote(value, safe="!'()*~").encode(), json.dumps(value)[1:-1].encode(),
           json.dumps(value)[1:-1].replace("/", "\\/").encode(), html.escape(value).encode()}
    # base64 of a longer string (HTTP Basic "user:password"): the stable middle of the three alignments
    for pad in (1, 2):
        enc = base64.b64encode(b"x" * pad + b).decode()
        r = (len(b) + pad) % 3
        stable = enc[[0, 2, 3][pad]:(len(enc) // 4 - (1 if r else 0)) * 4 + {0: 0, 1: 1, 2: 2}[r]]
        out.add(stable.encode())
    return sorted((v for v in out if len(v) >= MIN_SECRET_LEN), key=len, reverse=True)


class Redactor:
    """Streaming replace that holds back a tail so a secret split across reads is still caught."""

    def __init__(self, secrets):
        self.pairs = []
        for name, value in secrets.items():
            for v in variants(value):
                self.pairs.append((v, f"[REDACTED:{name}]".encode()))
        self.pairs.sort(key=lambda p: len(p[0]), reverse=True)
        self.hold = max((len(p[0]) for p in self.pairs), default=1) - 1
        self.buf = b""

    def _sub(self, data):
        for v, rep in self.pairs:
            data = data.replace(v, rep)
        return data

    def feed(self, chunk):
        self.buf = self._sub(self.buf + chunk)
        if len(self.buf) <= self.hold:
            return b""
        out, self.buf = self.buf[:len(self.buf) - self.hold], self.buf[len(self.buf) - self.hold:]
        return out

    def finish(self):
        out, self.buf = self._sub(self.buf), b""
        return out


def pump(src, dst, red):
    """Copy src to dst through the redactor. If dst goes away, close src so the child gets EPIPE like in a pipeline."""
    def emit(data):
        if data:
            dst.write(data)
            dst.flush()

    try:
        while True:
            chunk = os.read(src.fileno(), 4096)
            if not chunk:
                break
            emit(red.feed(chunk))
        emit(red.finish())
    except (OSError, ValueError):
        src.close()


# --- commands ---
def cmd_run(args):
    if "--" not in args:
        raise Fail("usage: agent-cred run --env VAR=NAME[.field] ... -- CMD...", 2)
    i = args.index("--")
    opts, cmd = args[:i], args[i + 1:]
    if not cmd:
        raise Fail("usage: agent-cred run --env VAR=NAME[.field] ... -- CMD...", 2)
    wanted = []
    it = iter(opts)
    for o in it:
        if o != "--env":
            raise Fail(f"unknown option {o}", 2)
        spec = next(it, "")
        var, sep, ref = spec.partition("=")
        if not sep or not var.isidentifier() or not ref:
            raise Fail("--env wants VAR=NAME or VAR=NAME.field", 2)
        name, _, field = ref.partition(".")
        wanted.append((var, name, field or "password"))
    if not wanted:
        raise Fail("give at least one --env", 2)
    secrets = load_secrets(keyring_get())
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_CRED", "BWS_"))}
    redact = {}
    for var, name, field in wanted:
        if name not in secrets:
            raise Fail(f"no secret named {name} in the agent vault")
        value = field_of(name, secrets[name], field)
        if field not in ("url", "username") and len(value) < MIN_SECRET_LEN:
            raise Fail(f"secret {name}.{field} is shorter than {MIN_SECRET_LEN} characters: refusing, it could not be redacted")
        env[var] = value
        if field != "url" and len(value) >= MIN_SECRET_LEN:  # a short username is not secret: passed on unredacted
            redact[f"{name}.{field}"] = value
    try:
        p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        raise Fail(f"cannot run {cmd[0]}: {type(e).__name__}", 127)
    # A terminal's Ctrl-C and hangup reach the child through the process group; only SIGTERM needs forwarding.
    signal.signal(signal.SIGTERM, lambda n, _f: p.send_signal(n))
    threads = [threading.Thread(target=pump, args=(p.stdout, sys.stdout.buffer, Redactor(redact)), daemon=True),
               threading.Thread(target=pump, args=(p.stderr, sys.stderr.buffer, Redactor(redact)), daemon=True)]
    for t in threads:
        t.start()
    rc = p.wait()
    for t in threads:
        t.join(timeout=5)
    return 128 - rc if rc < 0 else rc


def _clean(text):
    return "".join(c if c.isprintable() else "?" for c in text)


def cmd_list(_args):
    for name, raw in sorted(load_secrets(keyring_get()).items()):
        url = ""
        try:
            obj = json.loads(raw)
            url = obj.get("url", "") if isinstance(obj, dict) else ""
        except ValueError:
            pass
        print(f"{_clean(name)}\t{_clean(url)}")
    return 0


def cmd_check(_args):
    n = len(load_secrets(keyring_get()))
    print(f"ok: read token works, {n} secret(s) visible")
    return 0


def cmd_setup(_args):
    if not sys.stdin.isatty():
        raise Fail("setup is for the owner at a terminal", 2)
    token = getpass.getpass("Secrets Manager read-only access token (hidden): ").strip()
    if not token:
        raise Fail("empty token")
    load_secrets(token)  # verify before storing
    keyring_set(token)
    print("stored; run `agent-cred check`")
    return 0


def cmd_add(args):
    if len(args) != 1 or not args[0] or args[0].startswith("-"):
        raise Fail("usage: agent-cred add NAME", 2)
    name = args[0]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise Fail("NAME may use letters, digits, dash and underscore only (at most 64; a dot separates the field in --env NAME.field)", 2)
    if not sys.stdin.isatty():
        raise Fail("add is for the owner at a terminal", 2)
    write_token = getpass.getpass("Write access token (hidden, not stored): ").strip()
    project = input("Project id: ").strip()
    url = input("Site URL: ").strip()
    user = input("Username: ").strip()
    password = getpass.getpass("Password (hidden): ")
    if len(password) < MIN_SECRET_LEN:
        raise Fail(f"password shorter than {MIN_SECRET_LEN} characters: it could not be redacted")
    value = json.dumps({"url": url, "username": user, "password": password})
    # bws takes the value as an argument, so it is visible in `ps` for the length of this one call; the web vault
    # (Secrets Manager > New secret) avoids that.
    bws(["secret", "create", name, value, project], write_token)
    print(f"created {name}")
    return 0


COMMANDS = {"run": cmd_run, "list": cmd_list, "check": cmd_check, "setup": cmd_setup, "add": cmd_add}


def main(argv):
    if len(argv) < 2 or argv[1] not in COMMANDS:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        return COMMANDS[argv[1]](argv[2:])
    except Fail as e:
        print(f"agent-cred: {e}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    code = main(sys.argv)
    try:
        sys.stdout.flush()
    except OSError:  # the reader went away: do not let the exit flush replace the child's exit code
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    sys.exit(code)
