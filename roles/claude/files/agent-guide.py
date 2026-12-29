#!/usr/bin/env python3
"""agent-guide: print the owner's standing guidance for one kind of job (docs/agent-config.md § "Job guides").

  agent-guide list          one line per guide: name and purpose
  agent-guide show NAME     the guide, front matter removed

A guide is a short file the owner's feedback on how that job is done goes into, by pull request, dated. A prompt that
runs `agent-guide show NAME` as its first step gets every later correction; the baseline tells agents to run it. The
guides are deployed from the repository to ~/.local/share/agent-guides (AGENT_GUIDES_DIR overrides it).
"""
import os
import re
import sys
from pathlib import Path

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
MAX_BYTES = 6000  # a guide is read at the start of every run: keep it short


def guides_dir():
    return Path(os.environ.get("AGENT_GUIDES_DIR") or Path.home() / ".local/share/agent-guides")


def split(text):
    """(front matter dict, body); a file with no front matter has an empty dict."""
    if not text.startswith("---\n"):
        return {}, text
    rest = text[4:]
    head, sep, body = rest.partition("\n---\n")
    if not sep and rest.endswith("\n---"):  # closed by the last line, with no newline after it
        head, sep, body = rest[:-4], "\n---", ""
    if not sep:
        return {}, text
    meta = {}
    for line in head.splitlines():
        key, colon, value = line.partition(":")
        if colon:
            meta[key.strip()] = value.strip()
    return meta, body.lstrip("\n")


def read(path):
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("%s is over %d bytes: split it or cut it" % (path.name, MAX_BYTES))
    return split(path.read_text(encoding="utf-8"))


def main(argv):
    root = guides_dir()
    if argv[:1] == ["list"] and len(argv) == 1:
        if not root.is_dir():
            print("agent-guide: no guides folder at %s (run: make apply CHUNK=agents)" % root, file=sys.stderr)
            return 1
        for path in sorted(root.glob("*.md")):
            if not NAME.fullmatch(path.stem):
                continue
            try:
                meta, _ = read(path)
            except (OSError, ValueError) as err:
                print("%s\t(unreadable: %s)" % (path.stem, err))
                continue
            print("%s\t%s" % (path.stem, meta.get("purpose", "")))
        return 0
    if len(argv) == 2 and argv[0] == "show":
        if not NAME.fullmatch(argv[1]):
            print("agent-guide: %r is not a guide name (lowercase letters, digits, -)" % argv[1], file=sys.stderr)
            return 2
        path = root / (argv[1] + ".md")
        try:
            _, body = read(path)
        except FileNotFoundError:
            print("agent-guide: no guide %s (agent-guide list)" % argv[1], file=sys.stderr)
            return 1
        except (OSError, ValueError) as err:
            print("agent-guide: %s" % err, file=sys.stderr)
            return 1
        sys.stdout.write(body)
        return 0
    print(__doc__.strip().split("\n\n")[0], file=sys.stderr)
    print("usage: agent-guide list | show NAME", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
