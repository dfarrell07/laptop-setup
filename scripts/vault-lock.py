#!/usr/bin/env python3
"""Lock a ciphertext installer (ansible-vault) and its inheriting children.

The kernel lock lasts while those processes hold its descriptor. A surviving
editor alone does not keep the lock when it was launched without the descriptor.
"""
import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys

FD_ENV = 'VAULT_LOCK_FD'


class LockError(Exception):
    def __init__(self, message, status=1):
        super().__init__(message)
        self.status = status


def acquire(root, inherited_only=False, fresh=False):
    result = subprocess.run(['git', '-C', str(root), 'rev-parse', '--absolute-git-dir'],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        raise LockError('cannot find the vault checkout Git directory')
    # The physical Git directory is the boundary; symlinks above it are allowed.
    path = Path(result.stdout.strip()).resolve() / 'vault-write.lock'
    if path.is_symlink():
        raise LockError('vault lock has a symlink component: ' + str(path))
    inherited = None if fresh else os.environ.get(FD_ENV)
    owned = inherited is None
    if inherited_only and owned:
        raise LockError('missing inherited vault lock descriptor')
    fd = None
    try:
        if owned:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        else:
            try:
                fd = int(inherited)
                actual, expected = os.fstat(fd), os.stat(path, follow_symlinks=False)
                if fd < 3 or (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                    raise ValueError('wrong lock file')
            except (OSError, ValueError):
                raise LockError('invalid inherited vault lock descriptor') from None
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise LockError('vault lock must be a regular file owned by this user: ' + str(path))
        os.fchmod(fd, 0o600)
        try:
            # Also acquire on inherited descriptors: an environment variable alone never bypasses flock.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockError('another vault operation is running (lock ' + str(path) + ')', 75) from None
        os.set_inheritable(fd, True)
        return fd, owned
    except (OSError, LockError):
        if owned and fd is not None:
            os.close(fd)
        raise


@contextmanager
def checkout_lock(root, fresh=False):
    fd, owned = acquire(root, fresh=fresh)
    if fd < 10:
        # Shell helpers reserve low descriptors (shared-vault uses 9).
        try:
            held = fcntl.fcntl(fd, fcntl.F_DUPFD, 10)
        except OSError:
            if owned:
                os.close(fd)
            raise
        if owned:
            os.close(fd)
        fd, owned = held, True
    previous = os.environ.get(FD_ENV)
    os.environ[FD_ENV] = str(fd)
    try:
        yield fd
    finally:
        # Never LOCK_UN: the ciphertext installer or inheriting children may still hold this descriptor.
        if owned:
            os.close(fd)
        if previous is None:
            os.environ.pop(FD_ENV, None)
        else:
            os.environ[FD_ENV] = previous


def ensure_locked(root):
    """Python entry points re-enter under the wrapper before resolving any vault path."""
    if FD_ENV in os.environ:
        try:
            acquire(root, inherited_only=True)
        except (LockError, OSError) as error:
            print('ERROR: ' + str(error), file=sys.stderr)
            sys.exit(getattr(error, 'status', 1))
    else:
        sys.exit(main(['--root', str(root), '--', sys.executable, '-I', *sys.argv]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default='.')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--fresh', action='store_true', help='acquire independently of any inherited descriptor')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command[:1] == ['--']:
        command = command[1:]
    if not args.check and not command:
        parser.error('a command after -- is required')
    try:
        if args.check:
            acquire(args.root, inherited_only=True)
            return 0  # The caller retains the validated descriptor after this process exits.
        with checkout_lock(args.root, fresh=args.fresh) as fd:
            child = None
            pending = []

            def forward(signum, _frame):
                if child is None:
                    pending.append(signum)
                elif child.poll() is None:
                    child.send_signal(signum)

            previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                child = subprocess.Popen(command, pass_fds=(fd,))
                for sig in pending:
                    forward(sig, None)
                rc = child.wait()
                return rc if rc >= 0 else 128 - rc
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
    except (LockError, OSError) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        return getattr(error, 'status', 1)


if __name__ == '__main__':
    sys.exit(main())
