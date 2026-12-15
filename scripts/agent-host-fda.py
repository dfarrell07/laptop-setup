#!/usr/bin/env python3
"""Probe for the owner-todo step `agent-host-fda` (scripts/owner-actions.yml, docs/macos-prompts.md): do the agents' hosts
have Full Disk Access?

On macOS a privacy prompt names the responsible process: for agents in tmux sessions started by launchd jobs (agent-start,
getty) that is the tmux server, for lapse-burner and delegate runs it is the Homebrew Python of the launch agent. Both are
ad-hoc signed, so a grant holds for one build only and an upgrade drops it without a word.

The probe starts each host the way launchd does (`launchctl submit`, no root), lets it list a folder that only Full Disk
Access opens (~/Library/Mail, Safari or Messages) and reads the answer. Without the grant macOS denies that folder silently:
it never asks, so the probe raises no prompt. It never reads the TCC database. Each submitted job removes itself once it has
answered, so a probe killed midway leaves no job respawning.
Exit status: 0 both hosts have the grant, 1 at least one lacks it, 2 cannot tell (not macOS, a host missing, no probe folder,
no answer in time). `--open` prints the binaries to add, opens the Full Disk Access pane and shows them in Finder.
"""
import argparse
import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

TMUX = ('/opt/homebrew/bin/tmux', '/usr/local/bin/tmux')
# The PATH of the Python launch agents (roles/dotfiles/templates/logins.plist.j2, delegate-lapse-burner.plist.j2): their
# `/usr/bin/env python3` is the interpreter whose grant counts.
AGENT_PATH = ('~/.local/bin', '~/.npm-global/bin', '~/go/bin', '~/.cargo/bin', '/opt/homebrew/bin', '/usr/local/bin')
FOLDERS = ('Library/Mail', 'Library/Safari', 'Library/Messages')
WAIT_SECONDS = 1.5
CALL_SECONDS = 0.4
BUDGET_SECONDS = 4  # all of it, under owner-todo's 5 s probe timeout, which kills without cleanup
PANE = 'x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles'
# Run by the host under test: writes 0 listed, 1 denied, 3 no probe folder here; then takes its own launchd job out.
PAYLOAD = '''import os, subprocess, sys
out, label, folders = sys.argv[1], sys.argv[2], sys.argv[3:]
code = 3
for folder in folders:
    try:
        os.listdir(folder)
        code = 0
        break
    except FileNotFoundError:
        continue
    except OSError:
        code = 1
        break
try:
    with open(out + '.tmp', 'w') as f:
        f.write(str(code))
    os.replace(out + '.tmp', out)
finally:
    try:
        subprocess.run(['launchctl', 'remove', label], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        pass
'''


def host_paths():
    tmux = next((p for p in TMUX if os.access(p, os.X_OK)), None) or shutil.which('tmux')
    python = shutil.which('python3', path=os.pathsep.join(os.path.expanduser(d) for d in AGENT_PATH))
    return {'tmux': tmux, 'python': python}


def grant_targets(paths):
    """The files to add under Full Disk Access: tmux, the python3.X launcher (the responsible process macOS names) and the
    Python.app it starts (the process that reads), both real paths."""
    targets = [os.path.realpath(paths['tmux']), os.path.realpath(paths['python'])]
    app = Path(targets[1]).parents[1] / 'Resources/Python.app'
    if app.is_dir():
        targets.append(str(app))
    return targets


def call(argv, deadline, env=None):
    left = min(CALL_SECONDS, deadline - time.monotonic())
    if left <= 0:
        return None
    try:
        return subprocess.run(argv, capture_output=True, timeout=left, check=False, env=env).returncode
    except (OSError, subprocess.SubprocessError):
        return None


def probe(paths, home):
    """Return {host: 0 | 1 | 3 | None}; None means no answer."""
    folders = [str(home / folder) for folder in FOLDERS]
    python = os.path.realpath(paths['python'])
    tag = f'{os.getpid()}-{time.time_ns()}'
    results = {}
    with tempfile.TemporaryDirectory(prefix='afda-') as scratch:
        out = {name: Path(scratch) / name for name in paths}
        labels = {name: f'com.laptop-setup.fda-probe.{name}.{tag}' for name in paths}
        # A named socket in tmux's own folder, not the scratch folder: a tmux job that outlives the probe can still start
        # and reach its payload, which removes the job. launchd jobs have no TMUX_TMPDIR, so kill-server drops it too.
        socket = f'fda-probe-{tag}'
        launchd_env = {k: v for k, v in os.environ.items() if k != 'TMUX_TMPDIR'}
        jobs = {
            'python': [python, '-I', '-c', PAYLOAD, str(out['python']), labels['python'], *folders],
            # The server tmux forks is the responsible process; the command runs in its session, without a shell. The payload
            # runs on the Python under test: TCC checks the responsible process only, so its grant does not count here.
            'tmux': [paths['tmux'], '-L', socket, '-f', '/dev/null', 'new-session', '-d',
                     python, '-I', '-c', PAYLOAD, str(out['tmux']), labels['tmux'], *folders],
        }
        start = time.monotonic()
        cleanup = start + BUDGET_SECONDS  # the cleanup calls keep the rest of the budget: 3 x CALL_SECONDS
        try:
            for name, argv in jobs.items():
                call(['launchctl', 'submit', '-l', labels[name], '--', *argv], cleanup - 3 * CALL_SECONDS)
            deadline = min(time.monotonic() + WAIT_SECONDS, cleanup - 3 * CALL_SECONDS)
            while time.monotonic() < deadline and not all(path.exists() for path in out.values()):
                time.sleep(0.05)
        finally:
            for label in labels.values():  # a job that never answered is still there: submitted jobs keep alive
                call(['launchctl', 'remove', label], cleanup)
            call([paths['tmux'], '-L', socket, 'kill-server'], cleanup, launchd_env)
            with contextlib.suppress(OSError):  # tmux leaves the socket file of a server that has exited
                os.unlink(f'/tmp/tmux-{os.getuid()}/{socket}')
        for name, path in out.items():
            try:
                results[name] = int(path.read_text())
            except (OSError, ValueError):
                results[name] = None
    return results


def run(args):
    if sys.platform != 'darwin':
        print('not macOS')
        return 2
    paths = host_paths()
    missing = [name for name, path in paths.items() if not path]
    if missing:
        print(f"not installed: {', '.join(missing)}")
        return 2
    if args.open:
        print('Add these in System Settings > Privacy & Security > Full Disk Access (+, then Cmd-Shift-G to paste a path):')
        for target in grant_targets(paths):
            print(f'  {target}')
            subprocess.run(['open', '-R', target], check=False)
        subprocess.run(['open', PANE], check=False)
        return 0
    results = probe(paths, Path.home())
    lacking = [name for name, code in results.items() if code == 1]
    if lacking:
        print('no Full Disk Access: ' + ', '.join(f'{name} ({os.path.realpath(paths[name])})' for name in lacking))
        return 1
    if all(code == 0 for code in results.values()):
        return 0
    unknown = [name for name, code in results.items() if code != 0]
    print('cannot tell for ' + ', '.join(f"{name} ({'no probe folder' if results[name] == 3 else 'no answer'})"
                                         for name in unknown))
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    parser.add_argument('--open', action='store_true', help='open the Full Disk Access pane and show the binaries in Finder')
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Exception as error:  # noqa: BLE001 - an unexpected failure is cannot tell, never todo
        print(f'probe failed: {type(error).__name__}')
        return 2


if __name__ == '__main__':
    sys.exit(main())
