#!/usr/bin/env python3
"""Run test commands in parallel and report each one; exit 1 if any failed.

Usage: run-tests.py [--jobs N] [--shard K/N] [--list] -- 'cmd one' 'cmd two' ...
Each command runs in its own shell with its output captured; a failure prints that command's full output. JOBS
(or --jobs) sets the parallelism, default the CPU count; JOBS=1 runs them one at a time. The test
suites use private temporary directories, so they are safe to run side by side.
--shard K/N runs only the K-th of N deterministic, time-balanced slices of the suites (CI runs the slices as
parallel jobs); --list prints the commands that would run instead of running them.
"""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import subprocess
import sys
import tempfile
import time


# Seconds of test time per suite, summed over its split pieces: medians of what make test-scripts printed in the Script
# Tests slices of eight CI runs on 2026-12-16 (four commands at once on a 4-CPU runner, suites of 15 s or more). They
# balance --shard and order the start; a suite missing here counts DEFAULT_WEIGHT and still runs. Refresh them when a
# suite is added or grows. A runner can be 1.6 times slower than another, which no weights predict, and a slice can
# never finish before its longest single command does.
WEIGHTS = {
    'test-agentd.py': 1140, 'test-laptop-migration.py': 744, 'test-agent-start.py': 694, 'test-browser-cli.py': 505,
    'test-vault-shared.py': 467, 'test-ansible-input-guards.py': 408, 'test-keyless.py': 354,
    'test-repos-dnf.py': 302, 'test-config-parser.py': 287, 'test-rendered-configs.py': 259, 'test-logins.py': 243,
    'test-workstation-audit.py': 222, 'test-vault-merge.py': 171, 'test-agent-config-sync.py': 160,
    'test-aerospace-terminal.py': 141, 'test-agent-getty.py': 120, 'test-auto-apply.py': 114,
    'test-smoke-test.py': 111, 'test-git-repos.py': 105, 'test-delegate-cron-scenarios.py': 101,
    'test-drive-sync.py': 92, 'test-auto-updates.py': 86, 'test-checkout-guard.py': 75, 'test-chrome.py': 75,
    'test-agent-tmp.py': 61, 'test-agent-swarm.py': 59, 'test-agents-chrome-profile.py': 59, 'test-agent-wait.py': 58,
    'test-delegate-cron-prefetch.py': 51, 'test-rollout.py': 51, 'test-vault-signing-key.py': 50,
    'test-agent-notes-init.py': 49, 'test-vault-ssh-auth-keys.py': 46, 'test-agent-notes.py': 46,
    'test-agent-layout.py': 45, 'test-delegate-cron.py': 45, 'test-claude-privacy.py': 43, 'test-pull.py': 33,
    'test-delegate-cron-watch.py': 32, 'test-podman-distrobox.py': 31, 'test-chrome-bookmarks-curated.py': 30,
    'test-vault-acli-token.py': 28, 'test-agent-handoff.py': 27, 'test-delegate-lapse-burner.py': 25,
    'test-machine-board.py': 24, 'test-agentd-recover.py': 22, 'test-net-menu.py': 18, 'test-var-override.sh': 15,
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


def split(command):
    """`python3 scripts/test-x.py` -> one command per test method, so a long suite spreads across CPUs. A class with
    setUpClass runs as one command, so its shared fixture is built once."""
    parts = command.split()
    script = next((part for part in parts if part.endswith('.py')), None)
    if script is None:
        return [command]
    tree = ast.parse(open(script, encoding='utf-8').read())
    if any(isinstance(node, ast.FunctionDef) and node.name == 'setUpModule' for node in tree.body):
        return [command]
    tests, units = [], []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        methods = [f'{node.name}.{item.name}' for item in node.body
                   if isinstance(item, ast.FunctionDef) and item.name.startswith('test')]
        tests += methods
        shared = any(isinstance(item, ast.FunctionDef) and item.name == 'setUpClass' for item in node.body)
        units += [node.name] if shared and methods else methods
    # Cross-check with unittest's own loader: tests inherited from another module are invisible to ast, and a
    # split that misses them would silently skip them, so such a suite runs whole.
    loader = ('import importlib.util, sys, unittest\n'
              'spec = importlib.util.spec_from_file_location("suite", sys.argv[1])\n'
              'module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\n'
              'print(unittest.defaultTestLoader.loadTestsFromModule(module).countTestCases())')
    counted = subprocess.run([parts[0], '-c', loader, script], capture_output=True, text=True, check=False)
    if counted.returncode or counted.stdout.strip() != str(len(tests)):
        return [command]
    return [f'{command} {unit}' for unit in units] or [command]


def run(command):
    start = time.monotonic()
    # `python3 -I` ignores PYTHONDONTWRITEBYTECODE (set below), so a suite that imports a script with
    # spec_from_file_location would write scripts/__pycache__ mid-run, which test-checkout-guard refuses: add -B.
    shell = re.sub(r'(\bpython3(?:\.\d+)?) -I ', r'\1 -I -B ', command)
    result = subprocess.run(shell, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            check=False)
    return command, result.returncode, time.monotonic() - start, result.stdout


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--jobs', type=int, default=int(os.environ.get('JOBS') or len(getattr(os, 'sched_getaffinity', lambda _: ())(0)) or os.cpu_count() or 1))
    parser.add_argument('--split', action='append', default=[],
                        help='a test file whose test methods run as separate processes (repeatable)')
    parser.add_argument('--shard', metavar='K/N', help='run only slice K of N (1 <= K <= N)')
    parser.add_argument('--list', action='store_true', help='print the commands instead of running them')
    parser.add_argument('commands', nargs='+')
    args = parser.parse_args()
    selected = args.commands
    if args.shard:
        index, _, count = args.shard.partition('/')
        if not (index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count)):
            parser.error(f'--shard wants K/N with 1 <= K <= N, not {args.shard!r}')
        selected = shard(args.commands, int(index), int(count))
    commands, estimate = [], {}
    for command in selected:
        pieces = split(command) if any(name in command for name in args.split) else [command]
        commands += pieces
        estimate.update((piece, weight(command) / len(pieces)) for piece in pieces)
    # Longest first (a split suite's pieces share its weight), so no long process starts last and holds up the end;
    # ties keep their Makefile order.
    commands.sort(key=lambda command: -estimate[command])
    args.commands = commands
    if args.list:
        print('\n'.join(commands))
        return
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
