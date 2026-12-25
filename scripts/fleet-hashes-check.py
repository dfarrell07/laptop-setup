#!/usr/bin/env python3
"""fleet-hashes-check: would the fleet-sign screen still show the hashes the owner was told to compare with?

The owner's todo items (fleet-sign-thinkpad, fleet-sign-mac) carry the catalog sha256 and the swarm digest that `make fleet-sign-preview`
printed when the fleet was staged. `make pull` then `make fleet-sign` shows what main renders at signing time, so a change on main to a
prompt, the stager, the digest code or the posture file moves the hashes under him. This script answers before he signs: it checks out a
ref (default origin/main) into a temporary worktree, runs that tree's own `fleet-sign.py --preview` against this machine's staging (read
only: no key, no touch, nothing installed), and compares the two printed values with the pinned ones.

    python3 scripts/fleet-hashes-check.py                    # pins from the open fleet-sign-* todo items, ref origin/main
    python3 scripts/fleet-hashes-check.py --ref HEAD --catalog SHA --swarm DIGEST

Exit 0: the hashes match. 1: they differ (the new values and the todo command are printed). 2: could not tell (nothing is claimed).
"""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
HEX = r'([0-9a-f]{64})'
# `catalog sha256   X` or, with a live-proof placeholder, the stable line `catalog sha256 before the live-proof fill (...): X  <- the value to compare`
CATALOG_RE = re.compile(r'^catalog sha256 (?:before the live-proof fill[^\n]*?:\s+|\s*)' + HEX, re.M)
SWARM_RE = re.compile(r'^swarm signing digest\s+' + HEX, re.M)
TODO_CATALOG_RE = re.compile(r'catalog sha256\s+' + HEX)
TODO_SWARM_RE = re.compile(r'swarm digest\s+' + HEX)


class Unknown(Exception):
    """The check cannot say match or differ."""


def parse_preview(text):
    """(catalog sha256, swarm digest) from `fleet-sign.py --preview` output."""
    catalog, swarm = CATALOG_RE.search(text), SWARM_RE.search(text)
    if not catalog or not swarm:
        raise Unknown('the preview printed no catalog sha256 and swarm digest:\n' + text[-600:])
    return catalog.group(1), swarm.group(1)


def parse_todo(text, ident):
    """(catalog, swarm) pinned in the why of todo item `ident` from `todo-here list` output; None when the item is not listed."""
    block = None
    for chunk in re.split(r'\n(?=\S)', text):
        if ident in chunk.split('\n', 1)[0]:
            block = chunk
            break
    if block is None:
        return None
    catalog, swarm = TODO_CATALOG_RE.search(block), TODO_SWARM_RE.search(block)
    if not catalog or not swarm:
        raise Unknown(f'todo item {ident} carries no catalog sha256 and swarm digest to compare with')
    return catalog.group(1), swarm.group(1)


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, check=False, **kw)


def preview_at(ref, python, config, repo):
    """The preview of `ref`'s own tree: a detached worktree with this checkout's config.yml, removed afterwards."""
    scratch = Path(tempfile.mkdtemp(prefix='fleet-hashes-', dir=os.environ.get('TMPDIR') or None))
    tree = scratch / 'tree'
    try:
        added = run(['git', '-C', str(repo), 'worktree', 'add', '--detach', str(tree), ref])
        if added.returncode != 0:
            raise Unknown(f'git worktree add {ref} failed: {added.stderr.strip()[:300]}')
        if config.is_file():
            shutil.copyfile(config, tree / 'config.yml')
            (tree / 'config.yml').chmod(0o600)
        done = run([python, str(tree / 'scripts/fleet-sign.py'), '--preview'], cwd=tree)
        if done.returncode != 0:
            raise Unknown(f'fleet-sign --preview at {ref} exited {done.returncode}:\n' + (done.stdout + done.stderr)[-800:])
        return parse_preview(done.stdout)
    finally:
        run(['git', '-C', str(repo), 'worktree', 'remove', '--force', str(tree)])
        shutil.rmtree(scratch, ignore_errors=True)


def pins(args):
    if args.catalog or args.swarm:
        if not (args.catalog and args.swarm):
            raise Unknown('give --catalog and --swarm together')
        return args.catalog, args.swarm
    listed = run(['todo-here', 'list'])
    if listed.returncode != 0:
        raise Unknown('todo-here list failed: ' + listed.stderr.strip()[:200])
    found = parse_todo(listed.stdout, args.item)
    if found is None:
        raise Unknown(f'no open todo item {args.item}: nothing is waiting to be signed here (or pass --catalog and --swarm)')
    return found


def main(argv=None, out=print):
    parser = argparse.ArgumentParser(prog='fleet-hashes-check', description=__doc__.splitlines()[0])
    parser.add_argument('--ref', default='origin/main', help='the tree to preview (default origin/main)')
    parser.add_argument('--item', default='fleet-sign-thinkpad', help='the todo-here item that carries the pinned hashes')
    parser.add_argument('--catalog', help='pinned catalog sha256 (instead of the todo item)')
    parser.add_argument('--swarm', help='pinned swarm digest (instead of the todo item)')
    parser.add_argument('--repo', default=str(ROOT), help='the checkout whose config.yml and remote are used')
    parser.add_argument('--python', default=sys.executable, help='a python with PyYAML')
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    try:
        pinned = pins(args)
        run(['git', '-C', str(repo), 'fetch', '-q'])
        now = preview_at(args.ref, args.python, repo / 'config.yml', repo)
    except Unknown as err:
        out(f'fleet-hashes-check: cannot tell: {err}')
        return 2
    names = ('catalog sha256', 'swarm digest')
    moved = [(n, p, c) for n, p, c in zip(names, pinned, now) if p != c]
    if not moved:
        out(f'fleet-hashes-check: OK, {args.ref} still renders the pinned hashes (catalog {now[0][:8]}, swarm {now[1][:8]})')
        return 0
    for name, was, is_now in moved:
        out(f'fleet-hashes-check: MOVED {name}: pinned {was}, {args.ref} now {is_now}')
    out(f'the todo item must carry: catalog sha256 {now[0]} and swarm digest {now[1]}')
    out('restage on this machine (python3 scripts/stage-delegate-cron.py, and the swarm spec), then update the todo-here item with these values')
    return 1


if __name__ == '__main__':
    sys.exit(main())
