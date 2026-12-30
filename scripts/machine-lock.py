#!/usr/bin/env -S python3 -I
"""Start a heavy job when the machine has room: machine-lock.py [--shared] NAME -- CMD...

The claude role also installs it as ~/.local/bin/heavy-wait, for heavy jobs outside this repository: `heavy-wait && CMD`
does the memory check alone. Under that name it runs nothing, since deny rules and command guards read a command's first
word and a wrapper on PATH would hide CMD from them; CMD gets no queue and no caps.

CMD holds a per-user, machine-wide lock called NAME while it runs; with --shared it takes no lock. Several agent
sessions run `make gate` in their own worktrees; one at a time with all cores finishes sooner than several thrashing.
The lock is an exclusive flock on ~/.cache/laptop-setup/locks/NAME.lock (XDG_CACHE_HOME honoured), held by this process
while CMD runs as its child (the lock fd is not inherited, so a daemon the command leaves running never holds it), and a
killed holder frees it. Where the file system has no flock (some NFS mounts) the command runs unlocked with a warning.
The holder's pid, directory and start time are written into the file for the waiters' message.

Before CMD starts, memory is checked: it waits while less than 8 GB (or a quarter of a smaller machine) is available or
/proc/pressure/memory "some avg10" is over 20%, and after 30 minutes gives up (exit 75) with nothing started. macOS
has neither file: there it waits while the kernel reports memory pressure (kern.memorystatus_vm_pressure_level 2, warn,
or 4, critical; its free percentage counts inactive pages, so it says little). A figure that cannot be read is not
checked. MACHINE_GUARD_WAIT and MACHINE_GUARD_POLL set the seconds. A job started by a
job that came through here (under the LAPTOP_SETUP_HEAVY_JOB process, or the lock's holder) neither queues nor waits
again.

The job runs in a systemd user scope of its own (MemoryHigh 35%, MemoryMax 45%, MemorySwapMax 2G; set them with
MACHINE_GUARD_MEMORY_HIGH, _MEMORY_MAX and _SWAP_MAX), so that one over its share is slowed, then killed, without
taking a session or a watcher with it: those stay in their own cgroups. Containers and VMs a job starts have their own.
"""
import errno
import fcntl
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

NESTED = 'LAPTOP_SETUP_HEAVY_JOB'
MIN_AVAILABLE_KB = 8 << 20
MAX_PRESSURE = 20.0  # percent of the last 10 s in which some task stalled on memory
REPEAT = 300  # seconds between the messages of one wait
# of physical memory: above High the job is slowed and reclaimed from, at Max the kernel kills it and only it
CAPS = (('MemoryHigh', 'MACHINE_GUARD_MEMORY_HIGH', '35%'), ('MemoryMax', 'MACHINE_GUARD_MEMORY_MAX', '45%'),
        ('MemorySwapMax', 'MACHINE_GUARD_SWAP_MAX', '2G'))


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


def parent(pid):
    try:
        with open('/proc/%d/stat' % pid, 'rb') as handle:  # some containers have no ps; a process name may not be UTF-8
            return int(handle.read().rsplit(b')', 1)[1].split()[1])
    except FileNotFoundError:  # macOS
        return int(subprocess.run(['ps', '-o', 'ppid=', '-p', str(pid)], capture_output=True, text=True).stdout)


def ancestor(holder):
    """True when process HOLDER is a parent of this one."""
    try:
        holder = int(holder)
        pid = os.getppid()
        while pid > 1 and pid != holder:
            pid = parent(pid)
        return pid == holder > 1
    except (ValueError, OSError):
        return False


def holder_line(name, fd):
    try:
        pid, where, started = os.pread(fd, 4096, 0).decode().split('\t')[:3]
        return '%s: waiting for the %s in %s (pid %s, since %s)' % (
            name, name, where, pid, time.strftime('%H:%M', time.localtime(int(started))))
    except (ValueError, OSError):
        return '%s: waiting for another %s on this machine' % (name, name)


def figures(variable, path, pattern):
    try:
        with open(os.environ.get(variable) or path) as handle:
            return dict(re.findall(pattern, handle.read(), re.M))
    except (OSError, ValueError):
        return {}


def mac_level():
    """macOS's memory pressure level, 1 while all is well; None elsewhere or where it cannot be read."""
    tool = os.environ.get('MACHINE_GUARD_SYSCTL') or ('/usr/sbin/sysctl' if sys.platform == 'darwin' else None)
    if not tool:
        return None
    try:
        answer = subprocess.run([tool, '-n', 'kern.memorystatus_vm_pressure_level'], capture_output=True, timeout=10)
        return None if answer.returncode else int(answer.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def shortage():
    """Why a heavy job should not start now, or None."""
    memory = figures('MACHINE_GUARD_MEMINFO', '/proc/meminfo', r'^(MemTotal|MemAvailable):\s+(\d+)')
    if len(memory) == 2:
        need = min(MIN_AVAILABLE_KB, int(memory['MemTotal']) // 4)
        have = int(memory['MemAvailable'])
        if have < need:
            return '%.1f GB of memory available, under the %.1f GB a heavy job needs' % (have / 2**20, need / 2**20)
    stalled = figures('MACHINE_GUARD_PSI', '/proc/pressure/memory', r'^(some) avg10=([0-9]+(?:\.[0-9]+)?)').get('some')
    if stalled and float(stalled) > MAX_PRESSURE:
        return 'memory pressure %.0f%% (the limit is %.0f%%)' % (float(stalled), MAX_PRESSURE)
    level = mac_level()
    if level and level > 1:
        return 'macOS memory pressure level %d (1 is normal)' % level
    return None


def seconds(variable, default):
    try:
        value = float(os.environ.get(variable) or default)
    except ValueError:
        value = math.nan
    return max(0.0, value) if math.isfinite(value) else float(default)  # inf or nan would remove the bound


def admit(name):
    """Wait while memory is short: True once it is not, False after the bound."""
    why = shortage()
    if not why:
        return True
    limit, poll = seconds('MACHINE_GUARD_WAIT', 1800), seconds('MACHINE_GUARD_POLL', 5) or 5.0
    deadline = time.monotonic() + limit
    said = None
    while why:
        now = time.monotonic()
        if now >= deadline:
            waited = '%d min' % (limit // 60) if limit >= 60 else '%g s' % limit
            print('%s: gave up after %s: %s; nothing was started, run it again when memory is free'
                  % (name, waited, why), file=sys.stderr, flush=True)
            return False
        if said is None or now - said >= REPEAT:
            print('%s: not started yet: %s; waiting up to %d min' % (name, why, (deadline - now + 59) // 60),
                  file=sys.stderr, flush=True)
            said = now
        time.sleep(min(poll, deadline - now))
        why = shortage()
    print('%s: memory is free again, starting' % name, file=sys.stderr, flush=True)
    return True


def scope(name):
    """The systemd-run prefix for a memory-capped user scope, or None where there is none (macOS, most containers)."""
    tool = shutil.which('systemd-run')
    if tool:
        caps = [part for unit, variable, value in CAPS
                for part in ('-p', '%s=%s' % (unit, os.environ.get(variable) or value))]
        for extra in (['--expand-environment=no'], []):  # systemd 252 (RHEL 9) has no such option and expands nothing
            prefix = [tool, '--user', '--scope', '--quiet', '--collect', *extra, *caps]
            try:
                if subprocess.run(prefix + ['--', 'true'], capture_output=True, timeout=30).returncode == 0:
                    # a name of its own: by default it follows the process, which the job keeps, so that a job
                    # running systemd-run --scope itself would ask for the same one
                    return prefix + ['--unit=heavy-%s-%d-%d' % (name, os.getpid(), time.time_ns()), '--']
            except (OSError, subprocess.TimeoutExpired):
                break
    return None


def run_capped(cmd, name):
    """CMD in a scope of its own; uncapped, and saying so, where that cannot be had."""
    prefix = scope(name)
    if prefix:
        with tempfile.TemporaryDirectory() as scratch:
            began = os.path.join(scratch, 'began')  # written inside the scope: without it the job never started
            try:
                code = run(prefix + ['sh', '-c', ': >"$1" && shift && exec "$@"', 'machine-lock', began, *cmd])
            except OSError:  # the launcher went away or lost its mode since the probe
                code = 126
            if code == 128 + signal.SIGKILL:
                print('%s: the job was killed: over its memory cap? (the journal names the heavy-%s scope)' % (name, name),
                      file=sys.stderr, flush=True)
            if code == 0 or code > 128 or os.path.exists(began):
                return code
        print('%s: the memory-capped scope did not start, so no memory cap' % name, file=sys.stderr, flush=True)
    elif sys.platform.startswith('linux'):
        print('%s: no user scope here, so no memory cap' % name, file=sys.stderr, flush=True)
    return run(cmd)


def start(cmd, name):
    """Run CMD once there is room, telling its own heavy jobs not to ask again."""
    try:
        if not admit(name):
            return 75
    except KeyboardInterrupt:
        return 130
    os.environ[NESTED] = str(os.getpid())  # the job's parent: a daemon the job leaves behind is no longer under it
    return run_capped(cmd, name)


def run(cmd):
    child, pending, deadline = None, [], None

    def forward(number, _frame=None):
        nonlocal deadline
        if child is None:
            pending.append(number)
            return
        if deadline is None:
            deadline = time.monotonic() + 1
        try:
            os.killpg(child.pid, number)
        except ProcessLookupError:
            pass

    # The separate group needs Ctrl-C forwarded too. Install handlers before starting the job.
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, forward)
    child = subprocess.Popen(cmd, start_new_session=True)
    for number in pending:
        forward(number)
    while deadline is None:
        try:
            code = child.wait(timeout=1)
            break
        except subprocess.TimeoutExpired:
            pass
    if deadline is not None:
        # The leader may exit first, leaving a descendant that ignored the signal.
        while time.monotonic() < deadline:
            child.poll()
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            forward(signal.SIGKILL)
        code = child.wait(timeout=2)
    return 128 - code if code < 0 else code


def main(argv):
    # in any case of the name, as macOS finds the file by each; nor does a symlink to or from it
    if 'heavy-wait' in (os.path.basename(path).lower() for path in (argv[0], os.path.realpath(argv[0]))):
        if len(argv) > 1:
            fail('heavy-wait takes no arguments and runs nothing: heavy-wait && CMD')
        try:
            return 0 if ancestor(os.environ.get(NESTED, 0)) or admit('heavy-wait') else 75
        except KeyboardInterrupt:
            return 130
    shared = argv[1:2] == ['--shared']
    args = argv[2 if shared else 1:]
    if len(args) < 3 or args[1] != '--' or not re.fullmatch(r'[A-Za-z0-9_-]+', args[0]):
        fail('usage: machine-lock.py [--shared] NAME -- CMD...')
    name, cmd = args[0], args[2:]
    if ancestor(os.environ.get(NESTED, 0)):
        return run(cmd)
    if shared:
        return start(cmd, name)
    fd, path = open_lock(name)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        fail('%s is not a regular file' % path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as err:
        if err.errno in (errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP):
            print('machine-lock: no file locks on %s, running unlocked' % path, file=sys.stderr, flush=True)
            return start(cmd, name)
        if err.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            raise
        if ancestor(os.pread(fd, 4096, 0).split(b'\t')[0]):  # waiting for a parent would never end
            return run(cmd)
        print(holder_line(name, fd), file=sys.stderr, flush=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except KeyboardInterrupt:
            return 130
    os.ftruncate(fd, 0)
    os.pwrite(fd, ('%d\t%s\t%d\n' % (os.getpid(), os.getcwd(), time.time())).encode(), 0)
    return start(cmd, name)


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv))
    except (FileNotFoundError, IsADirectoryError) as err:
        fail(str(err))
