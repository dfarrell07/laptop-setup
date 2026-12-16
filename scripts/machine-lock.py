#!/usr/bin/env python3
"""Run a command while holding a per-user, machine-wide lock: machine-lock.py NAME -- CMD...

Several agent sessions run `make gate` in their own worktrees; one at a time with all cores finishes sooner than
several thrashing. The lock is an exclusive flock on ~/.cache/laptop-setup/locks/NAME.lock (XDG_CACHE_HOME honoured),
held by this process while CMD runs as its child (the lock fd is not inherited, so a daemon the command leaves running
never holds it), and a killed holder frees it. Where the file system has no flock (some NFS mounts) the command runs
unlocked with a warning. The holder's pid, directory and start time are written into the file for the waiters' message.
"""
import errno
import fcntl
import os
import re
import signal
import stat
import subprocess
import sys
import time


def fail(message):
    print('machine-lock: %s' % message, file=sys.stderr)
    sys.exit(2)


def open_lock(name):
    base = os.environ.get('XDG_CACHE_HOME') or os.path.join(os.path.expanduser('~'), '.cache')
    directory = os.path.join(base, 'laptop-setup', 'locks')
    os.makedirs(os.path.dirname(directory), mode=0o700, exist_ok=True)
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(directory)
    if os.path.islink(directory):
        fail('%s is a symlink' % directory)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        fail('%s is not private to this user' % directory)
    path = os.path.join(directory, name + '.lock')
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as err:
        if err.errno in (errno.ELOOP, errno.EMLINK):
            fail('%s is a symlink' % path)
        raise
    return fd, path


def holder_line(name, fd):
    try:
        pid, where, started = os.pread(fd, 4096, 0).decode().split('\t')[:3]
        return '%s: waiting for the %s in %s (pid %s, since %s)' % (
            name, name, where, pid, time.strftime('%H:%M', time.localtime(int(started))))
    except (ValueError, OSError):
        return '%s: waiting for another %s on this machine' % (name, name)


def run(cmd):
    pending, holder = [], {}

    def forward(number, _frame):  # a kill of the holder stops the command too
        if 'child' in holder:
            holder['child'].send_signal(number)
        else:
            pending.append(number)

    for sig in (signal.SIGTERM, signal.SIGHUP):  # before the child starts: no window to orphan it
        signal.signal(sig, forward)
    child = holder['child'] = subprocess.Popen(cmd)  # close_fds: the lock stays with this process only
    for number in pending:
        child.send_signal(number)
    while True:
        try:
            code = child.wait()
            break
        except KeyboardInterrupt:  # the child got the same Ctrl-C; wait for it to finish
            continue
    return 128 - code if code < 0 else code


def main(argv):
    if len(argv) < 4 or argv[2] != '--' or not re.fullmatch(r'[A-Za-z0-9_-]+', argv[1]):
        fail('usage: machine-lock.py NAME -- CMD...')
    name, cmd = argv[1], argv[3:]
    fd, path = open_lock(name)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        fail('%s is not a regular file' % path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as err:
        if err.errno in (errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP):
            print('machine-lock: no file locks on %s, running unlocked' % path, file=sys.stderr, flush=True)
            return run(cmd)
        if err.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            raise
        print(holder_line(name, fd), file=sys.stderr, flush=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except KeyboardInterrupt:
            return 130
    os.ftruncate(fd, 0)
    os.pwrite(fd, ('%d\t%s\t%d\n' % (os.getpid(), os.getcwd(), time.time())).encode(), 0)
    return run(cmd)


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv))
    except (FileNotFoundError, IsADirectoryError) as err:
        fail(str(err))
