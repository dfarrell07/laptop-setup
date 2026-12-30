#!/usr/bin/env python3
"""push-checked: run the focused tests and the lint, and push only when every one of them passed.

    scripts/push-checked.py --test scripts/test-agent-review.py --test scripts/test-agent-cred.py
    scripts/push-checked.py --test scripts/test-x.py -- -u origin my-branch    # push the current branch and set its upstream
    scripts/push-checked.py --no-lint --test scripts/test-x.py                 # docs-only or script-only change

Each test runs with the repository's .venv python (or this python when there is none) and its own exit code counts: a pipe such
as `| tail` hides that code, which is how a failing commit once got pushed. Output goes straight to the terminal. The lint is
`make lint` unless --no-lint. With no --test and no lint there is nothing to check and nothing is pushed.

The checks run on the working tree, but the push sends commits: a change to a tracked file that is not committed is refused (exit 2).

Exit codes: 0 pushed, 1 a check failed (nothing pushed), 2 bad arguments or uncommitted changes, 3 push or upstream setup failed.
Pushes only the checked HEAD to one branch, with verification enabled. Supply [REMOTE [HEAD:BRANCH]]
or use the configured push destination. -u and --force-with-lease are supported."""
import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def python():
    venv = ROOT / '.venv/bin/python3'
    return str(venv) if venv.exists() else sys.executable


def run(command):
    print('push-checked: ' + ' '.join(command), flush=True)
    return subprocess.run(command, cwd=ROOT).returncode


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()


def snapshot():
    dirty = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=ROOT, capture_output=True, text=True)
    if dirty.returncode:
        print('push-checked: git status failed: %s' % dirty.stderr.strip(), file=sys.stderr)
        return None
    if dirty.stdout.strip():
        print('push-checked: uncommitted changes to tracked files: the checks would run on them, but the push sends only the commits;\n'
              'commit or set them aside first\n' + dirty.stdout.rstrip(), file=sys.stderr)
        return None
    try:
        return git('symbolic-ref', 'HEAD').removeprefix('refs/heads/'), git('rev-parse', '--verify', 'HEAD')
    except subprocess.CalledProcessError:
        print('push-checked: check out a branch with a commit first', file=sys.stderr)
        return None


def push_target(push_args, branch):
    # Parse only options that cannot disable verification or add another ref to the push.
    push = argparse.ArgumentParser(prog='push-checked: git push', allow_abbrev=False)
    push.add_argument('-u', '--set-upstream', action='store_true')
    push.add_argument('-n', '--dry-run', action='store_true')
    push.add_argument('--force-with-lease', action='store_true')
    push.add_argument('remote', nargs='?')
    push.add_argument('refspec', nargs='?', default='HEAD')
    target = push.parse_args(push_args)
    source, colon, dest = target.refspec.partition(':')
    if source not in ('HEAD', branch, 'refs/heads/' + branch):
        push.error('the source must be HEAD or the current branch')
    if target.remote is None:
        # Resolve the configured push destination before replacing the source with an object ID.
        configured = git('for-each-ref', '--format=%(push:remotename) %(push)', 'refs/heads/' + branch)
        target.remote, _, dest = configured.partition(' ')
        prefix = f'refs/remotes/{target.remote}/'
        if not target.remote or not dest.startswith(prefix):
            push.error('no single configured push destination; specify REMOTE BRANCH')
        dest = dest[len(prefix):]
    elif not colon:
        dest = branch
    elif dest.startswith('refs/') and not dest.startswith('refs/heads/'):
        push.error('only branch destinations are supported')
    else:
        dest = dest.removeprefix('refs/heads/')
    if (not target.remote or target.remote.startswith('-') or dest.startswith('-') or
            subprocess.run(['git', 'check-ref-format', 'refs/heads/' + dest], cwd=ROOT).returncode):
        push.error('expected a remote and a branch destination')
    options = ['--force-with-lease'] if target.force_with_lease else []
    if target.dry_run:
        options.append('--dry-run')
    return target, dest, options


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0], allow_abbrev=False,
                                     usage='%(prog)s [--test FILE ...] [--no-lint] [-- GIT PUSH ARGS]')
    parser.add_argument('--test', action='append', default=[], metavar='FILE', help='a scripts/test-*.py suite to run (repeatable)')
    parser.add_argument('--no-lint', action='store_true', help='skip `make lint`')
    args, push_args = parser.parse_known_args(argv)
    if push_args and push_args[0] == '--':
        push_args = push_args[1:]
    if not args.test and args.no_lint:
        print('push-checked: nothing to check: name a --test or leave the lint on', file=sys.stderr)
        return 2
    for name in args.test:
        path = (ROOT / name).resolve()
        if not path.is_file() or not path.is_relative_to(ROOT):
            print(f'push-checked: no such test in this repository: {name}', file=sys.stderr)
            return 2
    before = snapshot()
    if not before:
        return 2
    branch, head = before
    target, dest, options = push_target(push_args, branch)
    for name in args.test:
        code = run([python(), '-I', name])
        if code:
            print(f'push-checked: NOT PUSHED: {name} exited {code}', file=sys.stderr)
            return 1
    if not args.no_lint:
        code = run(['make', 'lint'])
        if code:
            print(f'push-checked: NOT PUSHED: make lint exited {code}', file=sys.stderr)
            return 1
    if snapshot() != before:
        print('push-checked: NOT PUSHED: branch, HEAD or tracked files changed during checks', file=sys.stderr)
        return 2
    code = run(['git', 'push', '--verify', '--no-follow-tags', *options, '--', target.remote, f'{head}:refs/heads/{dest}'])
    if code:
        print(f'push-checked: git push failed (git exited {code}); the checks passed', file=sys.stderr)
        return 3
    # Git cannot infer the local branch for -u when the source is an object ID.
    if target.set_upstream and not target.dry_run:
        if run(['git', 'branch', '--set-upstream-to', f'refs/remotes/{target.remote}/{dest}', '--', branch]):
            print('push-checked: pushed, but could not set upstream', file=sys.stderr)
            return 3
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
