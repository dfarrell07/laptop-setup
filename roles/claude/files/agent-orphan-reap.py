#!/usr/bin/env python3
"""agent-orphan-reap [--root DIR] [--min-age-days N] [--min-rss-mb N] [--dry-run]

Ends a process that an agent session left behind: it still runs after its parent is gone, long after its work, and holds
gigabytes. Installed by roles/claude (Linux); runs every 30 minutes from agent-orphan-reap.timer (docs/agent-config.md
§ "Orphaned agent processes"). A process is ended only when ALL of these hold:

- it is this user's, and its parent is init or this user's systemd manager (its starter is gone);
- its working directory is inside the agent temp root (default ~/tmp/t), where the sessions' scratch work runs;
- it has run for at least --min-age-days (default 3) and its resident memory is at least --min-rss-mb (default 2048);
- it is not a VM, a container runtime, a browser or an agent (qemu, podman, conmon, crun, chrome, claude, codex, agy, node, ...),
  which labs and sessions keep on purpose, and none of its descendants is one either;
- neither its working directory nor a descendant's holds a file named .keep-running (put one there for a job meant to run for days).

On 2026-12-25 a ping sampler left by a test run 9.6 days earlier held 5.4 GB and helped fill the machine. The process and
its descendants get SIGTERM, then SIGKILL after 10 s. Each action is one line on stderr (the journal) and in
~/.local/state/laptop-setup/orphan-reap.log. --dry-run only prints. AGENT_ORPHAN_REAP_PROC replaces /proc (tests).
"""
import argparse
import os
import signal
import sys
import time
from pathlib import Path

KEEP = ('qemu', 'podman', 'conmon', 'crun', 'runc', 'chrome', 'chromium', 'headless', 'firefox', 'libvirt', 'virtqemud', 'krunkit',
        'gvproxy', 'virtiofsd', 'slirp4netns', 'pasta',
        # a live agent session (its daemon has parent init too) is never an orphan, nor is a family that holds one
        'claude', 'codex', 'agy', 'node')
KEEP_FILE = '.keep-running'


def read(path):
    try:
        return Path(path).read_text(errors='replace')
    except OSError:
        return ''


def processes(proc):
    """{pid: dict(ppid, comm, uid, start, rss_kb, cwd)} for every readable process."""
    found = {}
    for entry in Path(proc).iterdir():
        if not entry.name.isdigit():
            continue
        stat = read(entry / 'stat')
        if ') ' not in stat or '(' not in stat:
            continue
        comm = stat[stat.index('(') + 1:stat.rindex(')')]
        fields = stat[stat.rindex(')') + 2:].split()  # starts at field 3
        status = read(entry / 'status')
        if len(fields) < 20 or 'Uid:' not in status:
            continue  # truncated or gone while read: never guess an owner
        uid = rss = 0
        for line in status.splitlines():
            if line.startswith('Uid:'):
                uid = int(line.split()[1])
            elif line.startswith('VmRSS:'):
                rss = int(line.split()[1])
        try:
            cwd = os.readlink(entry / 'cwd')
        except OSError:
            cwd = ''
        found[int(entry.name)] = {'ppid': int(fields[1]), 'comm': comm, 'uid': uid, 'start': int(fields[19]), 'rss_kb': rss,
                                  'cwd': cwd}
    return found


def descendants(table, pid):
    kids = [p for p, v in table.items() if v['ppid'] == pid]
    out = list(kids)
    for kid in kids:
        out.extend(descendants(table, kid))
    return out


def protected(table, pid):
    """True when the family runs a VM, a browser or an agent, or a folder of it holds .keep-running: leave the whole family."""
    family = [pid, *descendants(table, pid)]
    if any(table[member]['comm'].startswith(KEEP) for member in family):
        return True
    return any((Path(table[member]['cwd'].removesuffix(' (deleted)')) / KEEP_FILE).exists() for member in family if table[member]['cwd'])


def candidates(table, proc, root, uid, min_age, min_rss_kb, ticks):
    try:
        uptime = float(read(Path(proc) / 'uptime').split()[0])
    except (IndexError, ValueError):
        return  # no readable clock to measure an age by: end nothing
    managers = {p for p, v in table.items() if v['uid'] == uid and v['comm'] == 'systemd' and v['ppid'] == 1}
    root = os.path.realpath(root)
    for pid, v in sorted(table.items()):
        age = uptime - v['start'] / ticks
        cwd = v['cwd'].removesuffix(' (deleted)')
        under = cwd == root or cwd.startswith(root.rstrip('/') + '/')
        if v['uid'] != uid or v['ppid'] not in managers | {1} or not under:
            continue
        if age < min_age or v['rss_kb'] < min_rss_kb or v['comm'].startswith(KEEP):
            continue
        if protected(table, pid):
            continue
        yield pid, v, age


def main(argv=None, kill=os.kill, sleep=time.sleep):
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=str(Path.home() / 'tmp/t'))
    parser.add_argument('--min-age-days', type=float, default=3)
    parser.add_argument('--min-rss-mb', type=int, default=2048)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    proc = os.environ.get('AGENT_ORPHAN_REAP_PROC', '/proc')
    uid = int(os.environ.get('AGENT_ORPHAN_REAP_UID', os.getuid()))  # the variable is for tests
    home = Path.home().resolve()
    root = Path(args.root).resolve()
    if home not in root.parents:
        print(f'agent-orphan-reap: refusing --root {root}: it must be a directory below the home', file=sys.stderr)
        return 2
    table = processes(proc)
    ticks = os.sysconf('SC_CLK_TCK') if proc == '/proc' else 100
    log = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'laptop-setup/orphan-reap.log'

    def say(line):  # each family is written down before it is signalled, so a crash mid-run still leaves the record
        print(f'agent-orphan-reap: {line}', file=sys.stderr, flush=True)
        if not args.dry_run:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open('a') as handle:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")

    for pid, v, age in candidates(table, proc, args.root, uid, args.min_age_days * 86400, args.min_rss_mb * 1024, ticks):
        family = [pid, *descendants(table, pid)]
        say(f"{'would end' if args.dry_run else 'ending'} orphan {pid} ({v['comm']}, {v['rss_kb'] // 1024} MB, "
            f"{int(age // 86400)} days, in {v['cwd']})")  # never the command line: it can hold a password or a token
        if args.dry_run:
            continue
        for sig in (signal.SIGTERM, signal.SIGKILL):
            now = processes(proc)  # read again: an earlier candidate's wait may have let a pid go to another process
            alive = [t for t in family if t in now and t in table and now[t]['start'] == table[t]['start']]  # same processes
            if sig == signal.SIGTERM and pid not in {candidate for candidate, _, _ in candidates(
                    now, proc, args.root, uid, args.min_age_days * 86400, args.min_rss_mb * 1024, ticks)}:
                say(f'sparing orphan {pid}: it no longer qualifies')
                break
            if any(protected(now, t) for t in alive):
                say(f'sparing orphan {pid}: it became protected')
                break  # a member started a VM, a browser or an agent meanwhile (an exec keeps the start time; a child can be reparented): stop
            for target in alive:
                try:
                    kill(target, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            if sig == signal.SIGTERM:
                sleep(10)
    return 0


if __name__ == '__main__':
    sys.exit(main())
