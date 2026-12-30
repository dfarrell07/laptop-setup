#!/usr/bin/env python3
"""push-checked: run the focused tests and the lint, and push only when every one of them passed.

    scripts/push-checked.py --test scripts/test-agent-review.py --test scripts/test-agent-cred.py
    scripts/push-checked.py --test scripts/test-x.py -- -u origin my-branch    # arguments after -- go to `git push`
    scripts/push-checked.py --no-lint --test scripts/test-x.py                 # docs-only or script-only change

Each test runs with the repository's .venv python (or this python when there is none) and its own exit code counts: a pipe such
as `| tail` hides that code, which is how a failing commit once got pushed. Output goes straight to the terminal. The lint is
`make lint` unless --no-lint. With no --test and no lint there is nothing to check and nothing is pushed.

The checks run on the working tree, but the push sends commits: a change to a tracked file that is not committed is refused (exit 2).

Exit codes: 0 pushed, 1 a check failed (nothing pushed), 2 bad arguments or uncommitted changes, 3 `git push` itself failed.
Never uses --no-verify: the pre-push hook still runs."""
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
    dirty = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=ROOT, capture_output=True, text=True)
    if dirty.returncode:
        print('push-checked: git status failed: %s' % dirty.stderr.strip(), file=sys.stderr)
        return 2
    if dirty.stdout.strip():
        print('push-checked: uncommitted changes to tracked files: the checks would run on them, but the push sends only the commits;\n'
              'commit or set them aside first\n' + dirty.stdout.rstrip(), file=sys.stderr)
        return 2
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
    code = run(['git', 'push', *push_args])
    if code:
        print(f'push-checked: git push failed (git exited {code}); the checks passed', file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
