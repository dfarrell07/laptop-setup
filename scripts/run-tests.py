#!/usr/bin/env python3
"""Run test commands in parallel and report each one; exit 1 if any failed.

Usage: run-tests.py [--jobs N] [--shard K/N] [--list] [--discover] -- 'cmd one' 'cmd two' ...
Each command runs in its own shell with its output captured; a failure prints that command's full output. JOBS
(or --jobs) sets the parallelism, default the CPU count; JOBS=1 runs them one at a time. The test
suites use private temporary directories, so they are safe to run side by side.
--shard K/N runs only the K-th of N deterministic, time-balanced slices of the suites (CI runs the slices as
parallel jobs); --list prints the commands that would run instead of running them.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time


# Seconds of test time per suite, summed over its split pieces: medians of what make test-scripts printed in the Script
# Tests slices of seven CI runs on 2026-12-25 (four commands at once on a 4-CPU runner, suites of 15 s or more). They
# balance --shard and order the start; a suite missing here counts DEFAULT_WEIGHT and still runs. Refresh them when a
# suite is added or grows. A runner can be 1.6 times slower than another, which no weights predict, and a slice can
# never finish before its longest single command does.
WEIGHTS = {
    'test-drive-sync.py': 701, 'test-agent-start.py': 671, 'test-laptop-migration.py': 613,
    'test-agentd.py': 533, 'test-browser-cli.py': 517, 'test-vault-shared.py': 467, 'test-rendered-configs.py': 408,
    'test-ansible-input-guards.py': 407, 'test-keyless.py': 327, 'test-workstation-audit.py': 261,
    'test-config-parser.py': 234, 'test-repos-dnf.py': 234, 'test-logins.py': 226, 'test-aerospace-terminal.py': 199,
    'test-vault-merge.py': 197, 'test-agent-config-sync.py': 184, 'test-agent-getty.py': 125,
    'test-auto-updates.py': 124, 'test-auto-apply.py': 122, 'test-smoke-test.py': 120,
    'test-delegate-cron-scenarios.py': 116, 'test-delegate-cron.py': 109, 'test-agent-swarm.py': 102,
    'test-git-repos.py': 94, 'test-delegate-cron-prefetch.py': 87, 'test-rollout.py': 77,
    'test-checkout-guard.py': 72, 'test-data-group.py': 66, 'test-chrome.py': 65, 'test-agent-tmp.py': 62,
    'test-agents-chrome-profile.py': 61, 'test-agent-wait.py': 59, 'test-agent-notes-init.py': 50,
    'test-agent-layout.py': 44, 'test-vault-ssh-auth-keys.py': 44, 'test-agent-notes.py': 42,
    'test-vault-signing-key.py': 40, 'test-claude-privacy.py': 38, 'test-pull.py': 34, 'test-agent-handoff.py': 32,
    'test-delegate-lapse-burner.py': 31, 'test-delegate-cron-watch.py': 28, 'test-machine-board.py': 28,
    'test-chrome-bookmarks-curated.py': 26, 'test-podman-distrobox.py': 26, 'test-agentd-recover.py': 22,
    'test-fleet-sign.py': 22, 'test-yubikey-sync.py': 22, 'test-agent-issue.py': 21, 'test-yubikey-check.py': 21,
    'test-net-menu.py': 19, 'test-vault-acli-token.py': 19, 'test-machine-state.py': 18,
    'test-accept-post-sign.py': 16,
    'test-swarm-gh.py': 100, 'test-vault-gh-review-token.py': 30,
}
DEFAULT_WEIGHT = 10


def weight(command):
    return next((seconds for name, seconds in WEIGHTS.items() if name in command), DEFAULT_WEIGHT)


def shard(commands, index, count):
    """The index-th (1-based) of count slices: heaviest suite first onto the lightest slice (ties to the lowest
    slice), so the result depends only on the command list. Every command lands in exactly one slice."""
    loads = [0] * count
    owner = {}
    for position in sorted(range(len(commands)), key=lambda i: (-weight(commands[i]), i)):
        target = loads.index(min(loads))
        loads[target] += weight(commands[position])
        owner[position] = target
    return [command for position, command in enumerate(commands) if owner[position] == index - 1]


# Prints one line per test, as unittest itself loads them: the class (alone when it has a setUpClass, so its shared
# fixture is built once) or Class.method. Nothing for a suite with a setUpModule or a test it cannot name.
LIST_TESTS = '''
import importlib.util, sys, unittest
spec = importlib.util.spec_from_file_location("suite", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
def walk(suite):
    for item in suite:
        yield from walk(item) if isinstance(item, unittest.TestSuite) else [item]
units = []
for test in walk(unittest.defaultTestLoader.loadTestsFromModule(module)):
    case = type(test)
    if hasattr(module, "setUpModule") or getattr(module, case.__name__, None) is not case:
        sys.exit()
    shared = case.setUpClass.__func__ is not unittest.TestCase.setUpClass.__func__
    units.append(case.__name__ if shared else f"{case.__name__}.{test._testMethodName}")
print("\\n".join(dict.fromkeys(units)))
'''


def split(command):
    """`python3 scripts/test-x.py` -> one command per test method, so a long suite spreads across CPUs. A class with
    setUpClass runs as one command. unittest's own loader lists the tests, so inherited ones are never dropped; a suite
    it cannot list runs whole."""
    parts = shlex.split(command)
    script = next((part for part in parts if part.endswith('.py')), None)
    if script is None:
        return [command]
    listed = subprocess.run([*parts[:parts.index(script)], '-B', '-c', LIST_TESTS, script], capture_output=True, text=True, check=False)
    units = listed.stdout.split() if listed.returncode == 0 else []
    return [f'{command} {shlex.quote(unit)}' for unit in units] or [command]


def run(command):
    start = time.monotonic()
    # `python3 -I` ignores PYTHONDONTWRITEBYTECODE (set below), so a suite that imports a script with
    # spec_from_file_location would write scripts/__pycache__ mid-run, which test-checkout-guard refuses: add -B.
    shell = re.sub(r'(\bpython3(?:\.\d+)?) -I ', r'\1 -I -B ', command)
    # no stdin: Ansible refuses to start on a non-blocking one, which an agent's shell can hand down
    result = subprocess.run(shell, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, check=False)
    return command, result.returncode, time.monotonic() - start, result.stdout


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--jobs', type=int, default=int(os.environ.get('JOBS') or len(getattr(os, 'sched_getaffinity', lambda _: ())(0)) or os.cpu_count() or 1))
    parser.add_argument('--split', action='append', default=[],
                        help='a test file whose test methods run as separate processes (repeatable)')
    parser.add_argument('--shard', metavar='K/N', help='run only slice K of N (1 <= K <= N)')
    parser.add_argument('--list', action='store_true', help='print the commands instead of running them')
    parser.add_argument('--discover', action='store_true', help='include tracked Python suites in scripts/')
    parser.add_argument('commands', nargs='*')
    args = parser.parse_args()
    if args.discover:
        paths = subprocess.check_output(['git', 'ls-files', '-z', '--', ':(glob)scripts/test-*.py'])
        # Repository Guards runs the scanner configuration suite separately with its pinned binary.
        args.commands[:0] = ['.venv/bin/python3 -I ' + shlex.quote(os.fsdecode(path))
                             for path in sorted(paths.split(b'\0')) if path and path != b'scripts/test-gitleaks-config.py']
    if not args.commands:
        parser.error('no test commands')
    selected = args.commands
    if args.shard:
        index, _, count = args.shard.partition('/')
        if not (index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count)):
            parser.error(f'--shard wants K/N with 1 <= K <= N, not {args.shard!r}')
        selected = shard(args.commands, int(index), int(count))
    # Under parallel load the Ansible-driven suites run slower; give their internal deadlines room unless set.
    os.environ.setdefault('LAPTOP_SETUP_TEST_TIMEOUT', '300')
    # ansible.cfg's scripts/vault-pass.sh becomes the YubiKey script after make setup-yubikeys: no suite may call it.
    # Make targets a suite runs still go through verify-ansible-args.sh, which sets its own value.
    os.environ['ANSIBLE_VAULT_PASSWORD_FILE'] = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                             'scripts', 'vault-pass-ci.sh')
    # No __pycache__ beside role plugins: the make wrapper refuses untracked files there (parse-config.py --vars-files).
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    # The suites run verify-ansible-args.sh with the real HOME: a live unattended apply's lock there would make it
    # refuse every playbook run. An empty directory stands in for the job's.
    auto_apply_dir = tempfile.TemporaryDirectory(prefix='run-tests-auto-apply.')
    os.environ['LAPTOP_AUTO_APPLY_DIR'] = auto_apply_dir.name
    commands, estimate = [], {}
    for command in selected:
        pieces = split(command) if any(name in command for name in args.split) else [command]
        commands += pieces
        estimate.update((piece, weight(command) / len(pieces)) for piece in pieces)
    # Longest first (a split suite's pieces share its weight), so no long process starts last and holds up the end;
    # ties keep discovery order.
    commands.sort(key=lambda command: -estimate[command])
    args.commands = commands
    if args.list:
        print('\n'.join(commands))
        auto_apply_dir.cleanup()
        return
    start = time.monotonic()
    failed = []
    total = 0.0
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = [pool.submit(run, command) for command in args.commands]
        for future in as_completed(futures):
            command, code, seconds, output = future.result()
            total += seconds
            print(f'{"PASS" if code == 0 else "FAIL"} {seconds:6.1f}s  {command}', flush=True)
            if code:
                failed.append((command, output))
    for command, output in failed:
        print(f'\n===== FAILED: {command} =====\n{output}', flush=True)
    wall = time.monotonic() - start
    print(f'\n{len(args.commands) - len(failed)}/{len(args.commands)} passed in {wall:.0f}s wall '
          f'({total:.0f}s of test time, {args.jobs} jobs)')
    auto_apply_dir.cleanup()
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
