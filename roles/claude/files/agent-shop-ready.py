#!/usr/bin/env python3
"""agent-shop-ready: read-only check of what this machine lets an agent do toward an online purchase (docs/agent-shopping.md).

Prints one line per capability: `ok`, `gap` (an agent or the owner must close it) or `owner` (only the owner at the machine can).
It reads no cookie or Chrome profile and prints no secret; it runs `chrome-agents --policy` and `agent-cred check` (which
reads the vault token's presence through agent-cred's own locked-keyring-safe path) and looks for tools on PATH. Exit 0 when nothing is a `gap`, 1 otherwise (`owner` lines do not fail it: they are the owner's list).
"""
import shutil
import subprocess
import sys


def run(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return r.returncode, (r.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def checks():
    out = []
    ca = shutil.which("chrome-agents")
    if not ca:
        out.append(("gap", "chrome-agents", "not installed: make apply CHUNK=agents NOKEY=1 NOSUDO=1"))
    else:
        rc, text = run([ca, "--policy"])
        if rc != 0:
            out.append(("gap", "agents Chrome policy", f"`chrome-agents --policy` failed (exit {rc})"))
        first = (text.splitlines() or [""])[0][:120]
        if rc == 0:
            ask = first.startswith("personal profile")
            out.append(("ok", "agents Chrome policy", first or "no policy text"))
            out.append(("ok", "payment rule", "the agent stops before paying; the owner confirms each order"
                        + (" (this machine asks before using the browser at all)" if ask else "")))
    out.append(("ok" if shutil.which("playwright-cli") else "gap", "public browsing (playwright-cli)",
                "present" if shutil.which("playwright-cli") else "missing: make apply CHUNK=agents NOKEY=1 NOSUDO=1"))
    out.append(("owner", "Claude in Chrome signed in, in the Agents profile", "not readable by an agent: `make verify CHUNK=agents` "
                "(agents-chrome-profile) and the owner's sign-in"))
    out.append(("owner", "shop account signed in, with address and a saved card", "the owner signs in once: `chrome-agents URL`; "
                "no card number ever reaches an agent"))
    cred = shutil.which("agent-cred")
    if not cred:
        out.append(("gap", "agent-cred", "not installed: make apply CHUNK=agents NOKEY=1 NOSUDO=1"))
    else:
        rc, _ = run([cred, "check"])
        note = {0: "ready", 4: "no token yet: the owner runs `make agent-cred-setup`"}.get(rc, f"not ready (exit {rc}): see `agent-cred check`")
        out.append(("ok" if rc == 0 else "owner", "agent vault token (agent-cred)", note))
    out.append(("ok" if shutil.which("bws") else "gap", "bws (Secrets Manager CLI)", "present" if shutil.which("bws") else "missing"))
    return out


def main():
    rows = checks()
    for state, name, note in rows:
        print(f"{state:5} {name}: {note}")
    return 1 if any(s == "gap" for s, _, _ in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
