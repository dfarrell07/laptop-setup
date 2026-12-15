#!/usr/bin/env python3
"""Probe for the owner-todo step `agent-host-fda` (scripts/owner-actions.yml, docs/macos-prompts.md): do the agents' hosts
have Full Disk Access?

On macOS a privacy prompt names the responsible process: for agents in tmux sessions started by launchd jobs (agent-start,
getty) that is the tmux server, for lapse-burner and delegate runs it is the Homebrew Python of the launch agent. Both are
ad-hoc signed, so a grant holds for one build only and an upgrade drops it without a word.

The probe starts each host the way launchd does (`launchctl submit`, no root), lets it list a folder that only Full Disk
Access opens (~/Library/Mail, Safari or Messages) and reads the answer. Without the grant macOS denies that folder silently:
it never asks, so the probe raises no prompt. It never reads the TCC database.
Exit status: 0 both hosts have the grant, 1 at least one lacks it, 2 cannot tell (not macOS, a host missing, no probe folder,
no answer in time). `--open` prints the binaries to add, opens the Full Disk Access pane and shows them in Finder.
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

HOSTS = {'tmux': ('/opt/homebrew/bin/tmux', '/usr/local/bin/tmux'),
         'python': ('/opt/homebrew/bin/python3', '/usr/local/bin/python3')}
FOLDERS = ('Library/Mail', 'Library/Safari', 'Library/Messages')
WAIT_SECONDS = 3
PANE = 'x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles'
# Run by the host under test: 0 listed, 1 denied, 3 no probe folder here.
PAYLOAD = '''import os, sys
code = 3
for folder in sys.argv[2:]:
    try:
        os.listdir(folder)
        code = 0
        break
    except FileNotFoundError:
        continue
    except OSError:
        code = 1
        break
open(sys.argv[1] + '.tmp', 'w').write(str(code))
os.replace(sys.argv[1] + '.tmp', sys.argv[1])
'''


def host_paths():
    found = {}
    for name, candidates in HOSTS.items():
        path = next((p for p in candidates if os.access(p, os.X_OK)), None) or shutil.which('python3' if name == 'python' else name)
        found[name] = path
    return found


def submit(label, argv):
    subprocess.run(['launchctl', 'submit', '-l', label, '--', *argv], check=True, capture_output=True, timeout=5)


def remove(label):
    subprocess.run(['launchctl', 'remove', label], capture_output=True, timeout=5, check=False)


def probe(paths, home):
    """Return {host: 0 | 1 | 3 | None}; None means no answer."""
    folders = [str(home / folder) for folder in FOLDERS]
    python = os.path.realpath(paths['python'])
    tag = f'{os.getpid()}-{int(time.time())}'
    results = {}
    with tempfile.TemporaryDirectory(prefix='agent-host-fda-') as scratch:
        out = {name: Path(scratch) / name for name in paths}
        labels = {name: f'com.laptop-setup.fda-probe.{name}.{tag}' for name in paths}
        socket = f'fda-probe-{tag}'
        try:
            submit(labels['python'], [python, '-I', '-c', PAYLOAD, str(out['python']), *folders])
            # The server tmux forks is the responsible process; the command runs in its session.
            submit(labels['tmux'], [paths['tmux'], '-L', socket, '-f', '/dev/null', 'new-session', '-d',
                                    python, '-I', '-c', PAYLOAD, str(out['tmux']), *folders])
            deadline = time.monotonic() + WAIT_SECONDS
            while time.monotonic() < deadline and not all(path.exists() for path in out.values()):
                time.sleep(0.1)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            for label in labels.values():  # submitted jobs keep alive: take them out at once
                remove(label)
            subprocess.run([paths['tmux'], '-L', socket, 'kill-server'], capture_output=True, timeout=5, check=False)
        for name, path in out.items():
            try:
                results[name] = int(path.read_text())
            except (OSError, ValueError):
                results[name] = None
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    parser.add_argument('--open', action='store_true', help='open the Full Disk Access pane and show the binaries in Finder')
    args = parser.parse_args(argv)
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
        for path in paths.values():
            print(f'  {os.path.realpath(path)}')
            subprocess.run(['open', '-R', os.path.realpath(path)], check=False)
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


if __name__ == '__main__':
    sys.exit(main())
