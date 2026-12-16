"""Assign every tracked file of both repos to its area and print sizes. Usage: check.py LS_REPO CS_REPO [--list AREA]."""
import re
import subprocess
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from areas import AREAS  # noqa: E402

# The border cases the prompts promise: the path map must agree with them.
BORDERS = {
    "agent-tools": ["ls:roles/claude/tasks/main.yml", "ls:roles/codex/files/package.json", "ls:AGENTS.md", "cs:Makefile",
                    "cs:.github/workflows/linting.yml"],
    "machine-setup": ["ls:roles/dotfiles/files/gh-keyring-guard", "ls:roles/dotfiles/files/acli-session-guard",
                      "ls:roles/common/tasks/launchd-agent.yml", "ls:scripts/smoke-test.sh", "ls:default.config.yml",
                      "ls:group_vars/all/vars.yml"],
    "build-checks": ["ls:Makefile", "ls:scripts/verify-ansible-args.sh", "ls:pre-flight.yml", "ls:scripts/verify-vault-stub.py",
                     "ls:CLAUDE.md", "ls:README.md", "ls:SECURITY.md"],
}


def files(repo, tag):
    out = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "-l", "origin/main"], capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        size = meta.split()[3]
        yield tag + ":" + path, int(size) if size.isdigit() else 0


def owner(name):
    for prompt, area, _desc, patterns in AREAS:
        if any(re.match(p, name) for p in patterns):
            return prompt, area
    return None


def main():
    ls_repo, cs_repo = sys.argv[1], sys.argv[2]
    show = sys.argv[4] if len(sys.argv) > 4 else None
    totals, unowned = {}, []
    for name, size in [*files(ls_repo, "ls"), *files(cs_repo, "cs")]:
        if name.startswith("ls:collections-dist/"):
            size = 0
        key = owner(name)
        if key is None:
            unowned.append(name)
            continue
        n, b = totals.get(key, (0, 0))
        totals[key] = (n + 1, b + size)
        if show == key[1]:
            print(name)
    if show:
        return
    for prompt, area, _desc, _patterns in AREAS:
        n, b = totals.get((prompt, area), (0, 0))
        print(f"{prompt:14} {area:26} {n:4} files {b // 1024:6} KB")
    wrong = [(n, want, owner(n)) for want, names in BORDERS.items() for n in names if (owner(n) or ("",))[0] != want]
    print("border cases:", sum(map(len, BORDERS.values())), "wrong:", wrong)
    print("files:", sum(n for n, _ in totals.values()), "unowned:", len(unowned), unowned[:10])
    if wrong or unowned:
        raise SystemExit(1)


main()
