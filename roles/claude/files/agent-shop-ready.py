#!/usr/bin/env python3
"""agent-shop-ready: read-only check of what this machine lets an agent do toward an online purchase (docs/agent-shopping.md).

Prints one line per capability: `ok`, `gap` (an agent or the owner must close it) or `owner` (only the owner at the machine can).
It reads no credential, cookie, Chrome profile or vault; it runs `chrome-agents --policy` and `agent-cred check` and looks
for tools on PATH. Exit 0 when nothing is a `gap`, 1 otherwise (`owner` lines do not fail it: they are the owner's list).
"""
import os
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
        first = (text.splitlines() or [""])[0][:120]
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
        out.append(("ok" if rc == 0 else "owner", "agent vault token (agent-cred)",
                    "ready" if rc == 0 else f"no token yet (exit {rc}): the owner runs `make agent-cred-setup`"))
    out.append(("ok" if shutil.which("bws") else "gap", "bws (Secrets Manager CLI)", "present" if shutil.which("bws") else "missing"))
    return out


def main():
    rows = checks()
    for state, name, note in rows:
        print(f"{state:5} {name}: {note}")
    return 1 if any(s == "gap" for s, _, _ in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
