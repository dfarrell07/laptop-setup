"""Render the seven prompts into the parent directory from areas.py, common.py and bodies.py."""
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common as c  # noqa: E402
from areas import AREAS, SECURITY  # noqa: E402
from bodies import BODIES  # noqa: E402


def areas_of(prompt):
    rows = [(a, d) for a, d, _ in SECURITY] if prompt == "security" else [(a, d) for p, a, d, _ in AREAS if p == prompt]
    return "\n".join(f"- {a}: {d}" for a, d in rows)


def render(name, body):
    parts = [body["title"], c.HEAD, body["job"], body["not"]]
    if body.get("seven", True):
        parts += [c.SEVEN, c.ROUTING]
    if name in ("agent-tools", "machine-setup", "build-checks", "security"):
        parts.append(f"## Your areas\n{areas_of(name)}")
    extra = body["extra_rows"] + "\n" if "extra_rows" in body else ""
    parts += [c.ASSIGNMENT.format(what=body["given"]), body.get("snapshot", c.SNAPSHOT), body["run"],
              body.get("findings", c.FINDINGS), body.get("rules", c.RULES), c.ANSWER,
              body.get("block") or c.BLOCK.replace("ruled-out: <what", extra + "ruled-out: <what")]
    text = "\n\n".join(p.strip() for p in parts if p) + "\n"
    for old, new in body.get("edits", []):
        assert old in text, (name, old)
        text = text.replace(old, new)
    return text


def main():
    out = HERE.parent
    for name, body in BODIES.items():
        text = render(name, body)
        (out / f"{name}.txt").write_text(text, encoding="utf-8")
        print(f"{name:14} {len(text.split()):5} words")


main()
