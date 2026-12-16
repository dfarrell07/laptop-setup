#!/usr/bin/env python3
# AeroSpace's launchd PATH resolves python3 to /usr/bin/python3, the Command Line Tools shim: without them installed every
# focus change would raise the install dialog. The desktop role's other scripts make the same assumption.
"""Leave macOS native fullscreen for a focused window that is not on screen (AeroSpace focus-follows-mouse guard).

A window in native fullscreen lives on its own macOS Space, but AeroSpace lists it as a floating window covering the
whole screen. Floating windows are hit-tested first, so with focus-follows-mouse every mouse move over the tiled
windows focuses that invisible window. AeroSpace's on-focus-changed runs this script (exec-and-forget): when the
focused window is floating and stays focused and off screen for two seconds, it leaves native fullscreen.

Usage: aerospace-ffm-guard --aerospace PATH. Never fails loudly: it runs on every focus change.
"""
import ctypes
import ctypes.util
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

SETTLE_SECONDS = 2.0  # a held trackpad swipe or Mission Control can keep a fullscreen app's Space off screen for a while
MAX_ROUNDS = 3
FORMAT = '%{window-id}|%{window-layout}|%{app-name}'
LOG = Path.home() / 'Library/Logs/aerospace-ffm-guard.log'


def run(argv):
    """Run a command; return (rc, stdout). A command that cannot run is rc 1."""
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return 1, ''
    return result.returncode, result.stdout


def focused(aerospace, runner=run):
    """(window id, layout, app name) of the focused window, or None."""
    rc, out = runner([aerospace, 'list-windows', '--focused', '--format', FORMAT])
    if rc != 0:
        return None
    parts = out.strip().split('|', 2)
    if len(parts) != 3 or not parts[0].isdigit():
        return None
    return parts[0], parts[1], parts[2]


def on_screen_ids():
    """CGWindowIDs currently on screen, or None when CoreGraphics is unavailable."""
    try:
        cg = ctypes.CDLL(ctypes.util.find_library('CoreGraphics'))
        cf = ctypes.CDLL(ctypes.util.find_library('CoreFoundation'))
        cg.CGWindowListCreate.restype = ctypes.c_void_p
        cg.CGWindowListCreate.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        array = cg.CGWindowListCreate(1, 0)  # kCGWindowListOptionOnScreenOnly, kCGNullWindowID
        if not array:
            return None
        try:
            return {str(cf.CFArrayGetValueAtIndex(array, i) or 0) for i in range(cf.CFArrayGetCount(array))}
        finally:
            cf.CFRelease(array)
    except (OSError, TypeError, AttributeError):
        return None


def guard(aerospace, runner=run, on_screen=on_screen_ids, sleep=time.sleep, log=None):
    """Return True when a window was taken out of native fullscreen."""
    first = focused(aerospace, runner)
    if first is None or first[1] != 'floating':
        return False
    sleep(SETTLE_SECONDS)  # cmd-tab to a fullscreen app switches Spaces, after which its window is on screen
    second = focused(aerospace, runner)
    if second is None or second[0] != first[0]:
        return False
    visible = on_screen()
    if visible is None or second[0] in visible:
        return False
    rc, _ = runner([aerospace, 'macos-native-fullscreen', '--window-id', second[0], '--fail-if-noop', 'off'])
    if rc != 0:  # not in native fullscreen: nothing changed
        return False
    if log is not None:
        log(f'{time.strftime("%Y-%m-%d %H:%M:%S")} left native fullscreen: {second[2]} window {second[0]}\n')
    return True


def append_log(line):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open('a') as handle:
        handle.write(line)


def lock_path():
    base = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'laptop-setup'
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path(os.environ.get('TMPDIR') or '/tmp')
    return base / 'aerospace-ffm-guard.lock'


def main(argv, runner=run, on_screen=on_screen_ids, sleep=time.sleep, lock=None):
    try:
        args = list(argv)
        if len(args) != 2 or args[0] != '--aerospace':
            return 0
        handle = open(lock or lock_path(), 'w')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return 0  # another instance is already waiting
        try:
            # Focus events that arrive while this instance holds the lock are dropped, so look again afterwards: a
            # second off-screen floating window focused meanwhile is checked too (bounded, each window once)
            checked = set()
            for _ in range(MAX_ROUNDS):
                current = focused(args[1], runner)
                if current is None or current[1] != 'floating' or current[0] in checked:
                    break
                checked.add(current[0])
                guard(args[1], runner, on_screen, sleep, append_log)
        finally:
            handle.close()
    except Exception:  # runs on every focus change: never raise
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
