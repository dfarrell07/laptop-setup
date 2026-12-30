#!/usr/bin/env python3
"""fleet-hashes-check: would the fleet-sign screen still show the hashes the owner was told to compare with?

The owner's todo items (fleet-sign-thinkpad, fleet-sign-mac) carry the catalog sha256 and the swarm digest that `make fleet-sign-preview`
printed when the fleet was staged. `make pull` then `make fleet-sign` shows what main renders at signing time, so a change on main to a
prompt, the stager, the digest code or the posture file moves the hashes under him. This script answers before he signs: it checks out a
ref (default origin/main) into a temporary worktree, runs that tree's own `fleet-sign.py --preview` against this machine's staging (read
only: no key, no touch, nothing installed), and compares the two printed values with the pinned ones.

    python3 scripts/fleet-hashes-check.py                    # pins from this machine's fleet-sign todo item, ref origin/main
    python3 scripts/fleet-hashes-check.py --ref HEAD --catalog SHA --swarm DIGEST

Exit 0: the hashes match (or, with --unpinned-ok, no todo item is open). 1: they differ (the new values and the todo command are printed). 2: could not tell (nothing is claimed).
"""
import argparse
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
HEX = r'([0-9a-f]{64})'
# `catalog sha256   X`
CATALOG_RE = re.compile(r'^catalog sha256\s+' + HEX, re.M)
SWARM_RE = re.compile(r'^swarm signing digest\s+' + HEX, re.M)
TODO_CATALOG_RE = re.compile(r'catalog\s+sha256\s+' + HEX)  # `todo-here list` wraps long lines, even between two words
TODO_SWARM_RE = re.compile(r'swarm\s+digest\s+' + HEX)


class Unknown(Exception):
    """The check cannot say match or differ."""


class Unpinned(Unknown):
    """No open todo item: nobody was told a value to compare with."""


def parse_preview(text):
    """(catalog sha256, swarm digest) from `fleet-sign.py --preview` output."""
    catalog, swarm = CATALOG_RE.search(text), SWARM_RE.search(text)
    if not catalog or not swarm:
        raise Unknown('the preview printed no catalog sha256 and swarm digest:\n' + text[-600:])
    return catalog.group(1), swarm.group(1)


def parse_todo(text, ident):
    """(catalog, swarm) pinned in the why of todo item `ident` from `todo-here list` output; None when the item is not listed."""
    blocks = [chunk for chunk in re.split(r'\n(?=\S)', text)
              if re.match(r'[^\s:]+:\s+' + re.escape(ident) + r'(?=\s|$)', chunk.split('\n', 1)[0])]
    if not blocks:
        return None
    if len(blocks) > 1:
        raise Unknown(f'todo item {ident} is listed {len(blocks)} times (another account?): ambiguous')
    block = blocks[0]
    catalogs, swarms = set(TODO_CATALOG_RE.findall(block)), set(TODO_SWARM_RE.findall(block))
    if not catalogs or not swarms:
        raise Unknown(f'todo item {ident} carries no catalog sha256 and swarm digest to compare with')
    if len(catalogs) > 1 or len(swarms) > 1:
        raise Unknown(f'todo item {ident} carries more than one catalog sha256 or swarm digest: ambiguous, fix the item first')
    return catalogs.pop(), swarms.pop()


def run(cmd, timeout=60, **kw):
    """A finished process; a missing program, an OS error or a timeout is Unknown, never a crash that reads as 'moved'."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        raise Unknown(f'{cmd[0]} did not finish within {timeout} s') from None
    except OSError as err:
        raise Unknown(f'could not run {cmd[0]}: {err}') from None


def preview_at(ref, python, config, repo):
    """The preview of `ref`'s own tree: a detached worktree with this checkout's config.yml, removed afterwards. A python given as a
    relative path (`make fleet-hashes-check` passes .venv/bin/python3) is made absolute first: it runs from the temporary worktree."""
    if os.sep in python:
        python = os.path.abspath(python)
    try:
        scratch = Path(tempfile.mkdtemp(prefix='fleet-hashes-', dir=os.environ.get('TMPDIR') or None))
    except OSError as err:
        raise Unknown(f'no scratch folder: {err}') from None
    tree = scratch / 'tree'
    try:
        run(['git', '-C', str(repo), 'worktree', 'prune'])  # a worktree an earlier killed run left registered
        if ref.startswith('-'):
            raise Unknown(f'{ref!r} is not a ref')
        resolved = run(['git', '-C', str(repo), 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}'])
        if resolved.returncode != 0:
            raise Unknown(f'{ref} is not a commit here: {resolved.stderr.strip()[:200]}')
        added = run(['git', '-C', str(repo), 'worktree', 'add', '--detach', '--', str(tree), resolved.stdout.strip()])
        if added.returncode != 0:
            raise Unknown(f'git worktree add {ref} failed: {added.stderr.strip()[:300]}')
        if config.is_file():
            try:
                shutil.copyfile(config, tree / 'config.yml')
                (tree / 'config.yml').chmod(0o600)
            except OSError as err:
                raise Unknown(f'could not copy {config}: {err}') from None
        # the copy is detached, where fleet-sign refuses staging older than the tree; on a clean main it renders the tree, so ask for that
        judge = ['--as-main'] if ref in ('origin/main', 'refs/remotes/origin/main') else []
        done = run([python, str(tree / 'scripts/fleet-sign.py'), '--preview', *judge], timeout=300, cwd=tree)
        if done.returncode != 0:
            raise Unknown(f'fleet-sign --preview at {ref} exited {done.returncode}:\n' + (done.stdout + done.stderr)[-800:])
        return parse_preview(done.stdout)
    finally:
        try:
            run(['git', '-C', str(repo), 'worktree', 'remove', '--force', str(tree)])
        except Unknown:
            pass
        shutil.rmtree(scratch, ignore_errors=True)
        try:
            run(['git', '-C', str(repo), 'worktree', 'prune'])
        except Unknown:
            pass


def preview_here(python, repo):
    """The preview of the checkout itself, as fleet-sign is about to run it. A detached copy would refuse staging that is older
    than the checkout, which fleet-sign accepts on main by showing the checkout's own render."""
    done = run([python, '-I', str(repo / 'scripts/fleet-sign.py'), '--preview'], timeout=300, cwd=repo)
    if done.returncode != 0:
        raise Unknown(f'fleet-sign --preview exited {done.returncode}:\n' + (done.stdout + done.stderr)[-800:])
    return parse_preview(done.stdout)


def pins(args):
    if args.catalog or args.swarm:
        if not (args.catalog and args.swarm):
            raise Unknown('give --catalog and --swarm together')
        return args.catalog, args.swarm
    path = f"{os.environ.get('PATH', os.defpath)}{os.pathsep}{Path.home() / '.local/bin'}"  # where it is installed, as a fallback
    try:
        listed = run(['todo-here', 'list'], timeout=30, env={**os.environ, 'PATH': path})
    except Unknown as err:
        if shutil.which('todo-here', path=path):
            raise
        raise Unknown(f'{err}; install it with `make apply CHUNK=agents NOKEY=1 NOSUDO=1`') from None
    if listed.returncode != 0:
        raise Unknown('todo-here list failed: ' + listed.stderr.strip()[:200])
    found = parse_todo(listed.stdout, args.item)
    if found is None:
        if listed.stderr.strip():  # todo-here skips what it cannot read and says so only here
            raise Unknown(f'todo item {args.item} is not listed, but the list is incomplete (run `todo-here list` and repair the entry it names): '
                          + listed.stderr.strip()[:300])
        raise Unpinned(f'no open todo item {args.item}: nothing is waiting to be signed here (or pass --catalog and --swarm)')
    return found


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)  # so the `finally` that removes the worktree and the config copy runs


def main(argv=None, out=print):
    """Exit 0 equal, 1 moved, 2 cannot tell: any other failure is 2, so a crash never reads as 'the hashes moved'."""
    try:
        return check(argv, out)
    except Unknown as err:
        out(f'fleet-hashes-check: cannot tell: {err}')
    except Exception as err:  # noqa: BLE001
        out(f'fleet-hashes-check: cannot tell: unexpected {type(err).__name__}: {err}')
    return 2


def check(argv, out):
    parser = argparse.ArgumentParser(prog='fleet-hashes-check', description=__doc__.splitlines()[0])
    parser.add_argument('--ref', default='origin/main', help='the tree to preview (default origin/main)')
    parser.add_argument('--here', action='store_true', help='preview the checkout itself instead of a ref (make fleet-sign)')
    parser.add_argument('--item', default='fleet-sign-mac' if sys.platform == 'darwin' else 'fleet-sign-thinkpad',
                        help="the todo-here item that carries the pinned hashes (default: this machine's)")
    parser.add_argument('--unpinned-ok', action='store_true', help='exit 0 when no such item is open (make fleet-sign)')
    parser.add_argument('--catalog', help='pinned catalog sha256 (instead of the todo item)')
    parser.add_argument('--swarm', help='pinned swarm digest (instead of the todo item)')
    parser.add_argument('--repo', default=str(ROOT), help='the checkout whose config.yml and remote are used')
    parser.add_argument('--python', default=sys.executable, help='a python with PyYAML')
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    try:
        pinned = pins(args)
    except Unpinned:
        if not args.unpinned_ok:
            raise
        out(f'fleet-hashes-check: no open todo item {args.item}, nothing to compare with')
        return 0
    if not args.here and args.ref.startswith(('origin/', 'refs/remotes/')):  # a stale remote-tracking ref is the false assurance this exists to stop
        fetched = run(['git', '-C', str(repo), 'fetch', '-q'])
        if fetched.returncode != 0:
            raise Unknown('git fetch failed, so ' + args.ref + ' may be stale: ' + fetched.stderr.strip()[:200])
    now = preview_here(args.python, repo) if args.here else preview_at(args.ref, args.python, repo / 'config.yml', repo)
    seen = 'this checkout' if args.here else args.ref
    names = ('catalog sha256', 'swarm digest')
    moved = [(n, p, c) for n, p, c in zip(names, pinned, now) if p != c]
    if not moved:
        out(f'fleet-hashes-check: OK, {seen} still renders the pinned hashes (catalog {now[0][:8]}, swarm {now[1][:8]})')
        return 0
    for name, was, is_now in moved:
        out(f'fleet-hashes-check: MOVED {name}: pinned {was}, {seen} now {is_now}')
    out(f'the todo item must carry: catalog sha256 {now[0]} and swarm digest {now[1]}')
    if args.here:  # the owner is waiting to sign: what is his and what is not
        out('nothing was signed or changed: what you would sign is no longer what the item was written for. Ask an agent to review the change '
            'and update the item with these values, then run make fleet-sign again')
    else:
        out('review the change, then update the todo-here item with these values (fleet-sign stages the catalog again itself)')
    return 1


if __name__ == '__main__':
    for _sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(_sig, _terminate)
    sys.exit(main())
