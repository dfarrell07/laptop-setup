"""Prototype of the scheduler side: what each run is given. Not wired into anything.

pick.py simulate LS_REPO CS_REPO [RUNS]   show that no area starves
pick.py assign LS_REPO CS_REPO PROMPT [LEDGER.json]   print the next assignment (does not write the ledger)

The ledger is {"runs": n, "credit": {area: x}, "done": {area:key: [blob, run]}, "leads": [{"path", "line"}]}. The
scheduler updates "done" only from the `reviewed:` rows of a valid journal block, so a failed or cut run leaves coverage
unchanged. A large file is cut into parts; a part's ledger key is path#n, so it survives the file growing.
"""
import collections
import json
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from areas import AREAS, SECURITY, SKIP, TESTS  # noqa: E402

Item = collections.namedtuple("Item", "key label path first last blob size")
SLICE = 100 * 1024
CHUNK = 60 * 1024
PART_LINES = 800  # fixed line blocks: a part keeps its ledger key when the file grows
# Areas whose mistakes cost most get half as many runs again.
RISKY = {"guards-browser", "agent-setup", "skills-delegate", "system-hardening", "vault-keys", "shell-logins",
         "entry-guards", "supply-chain", "agent-limits", "secrets", "lockout"}


def cut(data):
    """-> [(first line, last line, bytes, byte span or None)]: at most PART_LINES lines and CHUNK bytes each."""
    lines = data.split(b"\n")
    if lines and not lines[-1]:
        lines.pop()  # a final newline; an unterminated last line stays and is counted
    out, first, size = [], 1, 0
    for n, line in enumerate(lines, 1):
        length = len(line) + int(n < len(lines) or data.endswith(b"\n"))
        if size and (n - first >= PART_LINES or size + length > CHUNK):
            out.append((first, n - 1, size, None))
            first, size = n, 0
        if length > CHUNK:  # one over-budget line: byte spans of it
            out += [(n, n, min(CHUNK, length - at), (at, min(at + CHUNK, length))) for at in range(0, length, CHUNK)]
            first, size = n + 1, 0
            continue
        size += length
    if size:
        out.append((first, len(lines), size, None))
    return out or [(1, 1, 0, None)]


def tree(repo, tag):
    """(name, blob, parts) per tracked file."""
    out = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "origin/main"], capture_output=True, text=True, check=True).stdout
    rows = [(path, meta.split()[2]) for meta, path in (line.split("\t", 1) for line in out.splitlines())
            if meta.split()[1] == "blob"]
    batch = subprocess.run(["git", "-C", repo, "cat-file", "--batch"], input="".join(b + "\n" for _p, b in rows).encode(),
                           capture_output=True, check=True).stdout
    at = 0
    for path, blob in rows:
        end = batch.index(b"\n", at)
        size = int(batch[at:end].split()[2])
        data = batch[end + 1:end + 1 + size]
        at = end + 2 + size
        yield f"{tag}:{path}", blob, cut(data)


def owner(name):
    return next((p, a) for p, a, _d, pats in AREAS if any(re.match(x, name) for x in pats))


def queues(files, prompt):
    """{area: [Item]}."""
    out = {}
    for name, blob, parts in files:
        if any(re.match(x, name) for x in SKIP):
            continue
        if prompt == "security":
            areas = [a for a, _d, pats in SECURITY if any(re.match(x, name) for x in pats)] or ["other"]
        else:
            mine, area = owner(name)
            areas = [area] if mine == prompt else []
        for area in areas:
            for i, (first, last, size, byte_span) in enumerate(parts):
                key, label = name, name
                if len(parts) > 1:
                    key, label = f"{name}#{i}", f"{name}:{first}-{last}"
                    if byte_span:
                        label += f" bytes {byte_span[0]}-{byte_span[1]}"
                out.setdefault(area, []).append(Item(key, label, name, first, last, blob, size))
    return out


def is_test(path):
    return any(re.match(x, path) for x in TESTS)


def matches(item, lead):
    return item.path == lead["path"] and (lead.get("line") is None or item.first <= lead["line"] <= item.last)


def covered(item, lead):
    return [item.key, item.blob] in lead.get("covered", [])


def resolve(q, lead):
    """-> (area, the items still owed) for a lead in this prompt's queue, else None. Its destination area is fixed the
    first time, and every part that holds its line (the spans of a long one too) must be reviewed there, in the same
    version of the file. A lead that matches nothing stays for the owner."""
    for area in sorted(q) if not lead.get("area") else [lead["area"]]:
        items = [i for i in q.get(area, []) if matches(i, lead) and not covered(i, lead)]
        if items:
            lead["area"] = area
            return area, items
    return None


def next_slice(q, ledger):
    """Dispatch one area's slice. A waiting lead picks the area, at most every other run; otherwise weighted round-robin,
    an area never ATTEMPTED first, so one that keeps failing cannot starve the rest. Inside the area: its leads, then
    never-reviewed items with the fewest tries (code before tests), then the oldest, changed files ageing 3x."""
    run = ledger["runs"] = ledger.get("runs", 0) + 1
    credit = ledger.setdefault("credit", {})
    attempts = ledger.setdefault("attempts", {})
    tries = ledger.setdefault("tries", {})
    done = ledger.setdefault("done", {})
    weight = {a: max(1.0, len(items) ** 0.5) * (1.5 if a in RISKY else 1.0) for a, items in q.items()}
    if "other" in weight and len(weight) > 1:
        rest = [w for a, w in weight.items() if a != "other"]
        weight["other"] = sum(rest) / len(rest)
    for a in q:
        credit[a] = credit.get(a, 0.0) + weight[a]
    due = [(lead, hit) for lead in ledger.get("leads", []) if lead.get("not_before", 0) <= run
           for hit in [resolve(q, lead)] if hit]
    led = bool(due) and ledger.get("led") != run - 1
    fresh = [a for a in sorted(q) if not attempts.get(a)]
    area = due[0][1][0] if led else max(fresh or sorted(q), key=lambda a: credit[a])
    if led:
        ledger["led"] = run
    credit[area] -= sum(weight.values())
    attempts[area] = attempts.get(area, 0) + 1

    def urgency(item):
        seen = done.get(f"{area}:{item.key}")
        if seen is None:
            return (5_000 if is_test(item.path) else 10_000) - 100 * tries.get(f"{area}:{item.key}", 0)
        age = run - seen[1]
        return age * 3 if seen[0] != item.blob else age

    picked, total, sent = [], 0, []
    owed = [(lead, item) for lead, hit in due if hit[0] == area for item in hit[1]]
    for lead, item in [*owed, *((None, i) for i in sorted(q[area], key=lambda i: (-urgency(i), i.key)))]:
        if item not in picked:
            if picked and total + item.size > SLICE:
                continue
            picked.append(item)
            total += item.size
        if lead:
            if lead not in sent:
                sent.append(lead)
                lead["sent"] = []
            lead["sent"].append([item.key, item.blob])
    for lead in sent:  # not reviewed yet: it stays, and waits longer each time it has been sent
        lead["tries"] = lead.get("tries", 0) + 1
        lead["not_before"] = run + 4 * lead["tries"]
    for item in picked:
        tries[f"{area}:{item.key}"] = tries.get(f"{area}:{item.key}", 0) + 1
    return area, picked


def mark(ledger, area, picked):
    """What the scheduler does with the `reviewed:` rows of a valid journal."""
    for item in picked:
        ledger["done"][f"{area}:{item.key}"] = [item.blob, ledger["runs"]]
    for lead in ledger.get("leads", []):
        here = [[i.key, i.blob] for i in picked if lead.get("area") == area and matches(i, lead)]
        if here:
            lead["covered"] = [*lead.get("covered", []), *here]
            if all(part in lead["covered"] for part in lead.get("sent", [])):
                lead["not_before"] = 0  # all that was sent is done: the rest is due at once, else the delay holds


def settle(q, ledger):
    """Drop the leads whose every part, in the file as it is now, has been reviewed."""
    keep = []
    for lead in ledger.get("leads", []):
        parts = [i for i in q.get(lead.get("area"), []) if matches(i, lead)]
        if not (parts and all(covered(i, lead) for i in parts)):
            keep.append(lead)
    ledger["leads"] = keep


def simulate(files, runs):
    for prompt in ("agent-tools", "machine-setup", "build-checks", "security"):
        q = queues(files, prompt)
        total = sum(len(v) for v in q.values())
        for broken in (None, sorted(q)[0]):
            ledger, first, visits = {}, {}, {}
            for n in range(1, runs + 1):
                area, picked = next_slice(q, ledger)
                if area != broken:  # a broken area never returns a valid journal
                    mark(ledger, area, picked)
                    settle(q, ledger)
                first.setdefault(area, n)
                visits[area] = visits.get(area, 0) + 1
            print(f"{prompt}{' (' + broken + ' always fails)' if broken else ''}: {len(q)} areas, "
                  f"{sum(i.size for v in q.values() for i in v) // 1024} KB queued; after {runs} runs every area tried by run "
                  f"{max(first.values()) if len(first) == len(q) else 'NEVER'}, {len(ledger['done'])}/{total} items reviewed, "
                  f"visits per area {min(visits.values())}-{max(visits.values())}")


def main():
    mode, ls_repo, cs_repo = sys.argv[1:4]
    files = [*tree(ls_repo, "ls"), *tree(cs_repo, "cs")]
    if mode == "simulate":
        simulate(files, int(sys.argv[4]) if len(sys.argv) > 4 else 30)
        return
    prompt = sys.argv[4]
    ledger = json.loads(pathlib.Path(sys.argv[5]).read_text()) if len(sys.argv) > 5 else {}
    area, picked = next_slice(queues(files, prompt), ledger)
    print(f"area: {area}")
    for item in picked:
        print(item.label)


if __name__ == "__main__":
    main()
