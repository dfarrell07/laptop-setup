"""Artifacts folders for delegate-cron's jobs and agent-swarm's agents (docs/agent-artifacts.md).

<base>/<name>/artifacts/<class>/ holds what a job or agent keeps. With `account` set, the `personal` class lives instead
in that drive-sync account's tree, <drive_root>/<account>/agent-artifacts/<kind>/<name>/, with a link to it in its place.
A run writes into <base>/<name>/staging/<class>/<run>/, which no push reads. finish() marks it done and publish() moves
every done folder into the kept folder.
"""
import contextlib
import errno
import filecmp
import os
import re
import secrets
import shutil
import stat
import time

CLASSES = ('open', 'internal', 'personal', 'work', 'partner')
BACKED = 'personal'  # the only class that ever reaches a Drive: the owner's own
KINDS = ('jobs', 'elastic', 'agents')
SYNCED_DIR = 'agent-artifacts'
DONE = '.done'
NAME_RE = re.compile(r'[a-z0-9][a-z0-9-]{0,39}\Z')
RUN_RE = re.compile(r'[0-9]{8}T[0-9]{6}-[0-9a-f]{6}\Z')
NEVER_PUSHED = '*.partial, *.tmp, *.incomplete, .env*, *.pem, *.key, .~lock*, .DS_Store and SSH key names'


class ArtifactsError(Exception):
    """A folder that cannot be made or is not where its class may be."""


def settings_error(account, drive_root):
    """Why the `artifacts_account` and `drive_root` settings are not usable, or None. Both may be absent."""
    if drive_root is not None and not (isinstance(drive_root, str) and drive_root.startswith('/') and drive_root.rstrip('/')):
        return 'drive_root must be an absolute path'
    if account is None:
        return None
    if not isinstance(account, str) or not NAME_RE.match(account):
        return 'artifacts_account must name a drive-sync account'
    if drive_root is None:
        return 'artifacts_account needs drive_root'
    return None


def _own_dir(path):
    """A 0700 folder of this user's at path (made if missing), never a symbolic link."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ArtifactsError('%s is not a folder of yours (or is a symbolic link)' % path)
    if info.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def _make(path, *parts):
    _own_dir(path)
    for part in parts:
        path = _own_dir(os.path.join(path, part))
    return path


def _inside(path, parent):
    """True when path (resolved) is parent or below it. Folders are compared, not spellings: a macOS volume ignores case."""
    if path == parent or path.startswith(parent.rstrip('/') + '/'):
        return True
    try:
        target = os.stat(parent)
    except OSError:
        return False
    while True:
        try:
            if os.path.samestat(os.stat(path), target):
                return True
        except FileNotFoundError:
            pass
        up = os.path.dirname(path)
        if up == path:
            return False
        path = up


def _trees(drive_root):
    """{entry of drive_root: its real path}: what a push may read."""
    try:
        names = os.listdir(drive_root)
    except FileNotFoundError:
        return {}
    return {name: os.path.realpath(os.path.join(drive_root, name)) for name in names}


def _check_local(path, drive_root):
    """A folder that is not backed up must be outside every tree a push reads, symbolic links followed."""
    if drive_root is None:
        return
    real = os.path.realpath(path)
    for tree in [os.path.realpath(drive_root)] + list(_trees(drive_root).values()):
        if _inside(real, tree):
            raise ArtifactsError('%s is inside %s, which drive-sync pushes' % (path, tree))


def _account_root(drive_root, account):
    """The account's folder, refused when another account's push would read it too (or it reads theirs)."""
    root = os.path.join(drive_root, account)
    if not os.path.isdir(root):
        raise ArtifactsError('%s does not exist: make apply CHUNK=drive_sync' % root)
    real = os.path.realpath(root)
    for name, tree in _trees(drive_root).items():
        if name != account and (_inside(tree, real) or _inside(real, tree)):
            raise ArtifactsError('%s and %s overlap' % (root, os.path.join(drive_root, name)))
    return root


def folders(base, kind, name, cls, account=None, drive_root=None):
    """Make and check the folders of one job or agent. -> (kept, staging, note): the kept folder's real path, the folder
    that holds this class's unfinished runs, and a line for the log when `personal` files are not backed up although an
    account is set (else None). Raises ArtifactsError or OSError."""
    if kind not in KINDS or cls not in CLASSES or not NAME_RE.match(name):
        raise ArtifactsError('no artifacts folder for %r %r %r' % (kind, name, cls))
    if _linked_above(os.path.join(base, name, 'staging', cls)):  # before anything is made: a mkdir would follow the link
        raise ArtifactsError('%s is reached through a symbolic link' % base)
    home = _make(base, name)
    staging = _make(home, 'staging', cls)
    _check_local(staging, drive_root)
    link = os.path.join(_make(home, 'artifacts'), cls)
    note = None
    if account and cls == BACKED:
        root = _account_root(drive_root, account)
        kept = os.path.join(root, SYNCED_DIR, kind, name)
        if os.path.isdir(link) and not os.path.islink(link):
            if os.listdir(link):  # files from before the account was set up: the owner moves them, nothing is hidden
                note = '%s is not backed up: move its files into %s and remove it' % (link, kept)
            else:
                os.rmdir(link)
        if note is None:
            _make(os.path.join(root, SYNCED_DIR), kind, name)  # plain folders all the way below the account root
            if os.path.islink(link) and os.readlink(link) != kept:
                os.unlink(link)
            if not os.path.islink(link):
                os.symlink(kept, link)
            return os.path.realpath(kept), staging, None
    elif os.path.islink(link):  # a link left from when this was backed up: the files stay where they are
        os.unlink(link)
    _own_dir(link)
    kept = os.path.realpath(link)
    _check_local(kept, drive_root)
    return kept, staging, note


def planned(base, kind, name, cls, account=None, drive_root=None):
    """Where folders() would keep these files. Makes and checks nothing."""
    if account and cls == BACKED:
        return os.path.join(drive_root, account, SYNCED_DIR, kind, name)
    return os.path.join(base, name, 'artifacts', cls)


def new_run(staging):
    """A new empty folder for one run below a staging folder."""
    path = os.path.join(staging, '%s-%s' % (time.strftime('%Y%m%dT%H%M%S', time.gmtime()), secrets.token_hex(3)))
    os.mkdir(path, 0o700)
    return path


def drop_empty(run):
    """Remove a run's folder if nothing is in it. -> False when it holds something or is reached through a symbolic link
    (and stays)."""
    if _linked_above(os.path.dirname(run)):
        return False
    try:
        os.rmdir(run)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


def _linked_above(staging):
    """True when a symbolic link stands for the staging folder of a class or one of the four above it (`staging`, the job's
    folder, the folder of all jobs, the catalog folder): what is below would be another tree."""
    for _ in range(5):
        if os.path.islink(staging):
            return True
        staging = os.path.dirname(staging)
    return False


def finish(run):
    """Mark a run's folder done. Only when its writer has stopped. A folder already marked or gone is left alone. -> False
    when it was left unmarked because it is reached through a symbolic link."""
    if _linked_above(os.path.dirname(run)):
        return False
    try:
        if stat.S_ISDIR(os.lstat(run).st_mode):
            os.rename(run, run + DONE)
    except FileNotFoundError:
        pass
    return True


def _raise(exc):
    raise exc


def _clean(run, lines):
    """Remove what is not a plain file or folder (one link stops a whole push). -> (files left, folders, outermost first)."""
    files, seen = 0, []
    for top, dirs, names in os.walk(run, onerror=_raise):
        seen.append(top)
        for entry in dirs + names:
            path = os.path.join(top, entry)
            info = os.lstat(path)
            mode = info.st_mode
            if stat.S_ISREG(mode) and info.st_nlink == 1:
                files += 1
            elif not stat.S_ISDIR(mode):  # a link, a device, or a second name for a file that is somewhere else too
                os.unlink(path)
                lines.append('artifacts: removed %s: not a plain file or folder (or a hard link)' % path)
                if entry in dirs:
                    dirs.remove(entry)  # a link to a folder: gone, so the walk must not enter it
    return files, seen


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_kept(path):
    """Open each component without following links, so the destination stays pinned even during a rename."""
    fd = os.open('/', DIR_FLAGS)
    try:
        for part in os.path.abspath(path).split('/')[1:]:
            if part:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
        if os.fstat(fd).st_uid != os.geteuid():
            raise ArtifactsError('%s is not a folder of yours' % path)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _copy_tree(source, name, parent):
    """Copy a cleaned run across file systems, with every destination write relative to an open directory."""
    os.mkdir(name, 0o700, dir_fd=parent)
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        with os.scandir(source) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    _copy_tree(entry.path, entry.name, fd)
                    continue
                in_fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(in_fd, 'rb') as src:
                    info = os.fstat(src.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ArtifactsError('%s changed while copying' % entry.path)
                    out_fd = os.open(entry.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, info.st_mode & 0o777, dir_fd=fd)
                    with os.fdopen(out_fd, 'wb') as dst:
                        shutil.copyfileobj(src, dst)
                        dst.flush()
                        os.utime(dst.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
    finally:
        os.close(fd)


def _move(source, kept, name, fd):
    try:
        os.rename(source, name, dst_dir_fd=fd)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        partial = name + '.partial'  # a push skips it until the whole copy is there
        with contextlib.suppress(FileNotFoundError):
            for _, dirs, files, folder in os.fwalk(partial, topdown=False, dir_fd=fd):
                for file in files:
                    os.unlink(file, dir_fd=folder)
                for directory in dirs:
                    os.rmdir(directory, dir_fd=folder)
            os.rmdir(partial, dir_fd=fd)
        _copy_tree(source, partial, fd)
        if not _copied(source, os.path.join(kept, partial)):
            raise ArtifactsError('%s was copied wrong or changed meanwhile' % source)
        os.rename(partial, name, src_dir_fd=fd, dst_dir_fd=fd)
        shutil.rmtree(source)


def _copied(source, dest):
    """True when every file in source is in dest with the same bytes: a move across file systems got as far as the
    rename and stopped before, or partway through, removing the source."""
    filecmp.clear_cache()  # it trusts size and time, and a retry must read the bytes again
    for top, _, names in os.walk(source, onerror=_raise):
        for name in names:
            path = os.path.join(top, name)
            other = os.path.join(dest, os.path.relpath(path, source))
            # a link anywhere on the way could lead back to the source itself
            if os.path.realpath(other) != other or not os.path.isfile(other) or not filecmp.cmp(path, other, shallow=False):
                return False
    return True


def publish(staging, kept):
    """Move every done run below staging into kept, dropping those that hold no file. -> the lines to log. What cannot be
    moved stays and is tried again by the next call."""
    lines = []
    if _linked_above(staging):
        return ['artifacts: %s is reached through a symbolic link' % staging]
    try:
        names = sorted(os.listdir(staging))
    except OSError as exc:
        return ['artifacts: cannot read %s: %s' % (staging, exc)]
    try:
        fd = _open_kept(kept)
    except (OSError, ArtifactsError) as exc:
        return ['artifacts: cannot open destination %s (check for symbolic links): %s' % (kept, exc)]
    try:
        for name in names:
            run = os.path.join(staging, name)
            if not (name.endswith(DONE) and RUN_RE.match(name[:-len(DONE)])):
                continue
            try:
                if not stat.S_ISDIR(os.lstat(run).st_mode):
                    continue
                files, seen = _clean(run, lines)
                if not files:
                    for path in reversed(seen):
                        os.rmdir(path)
                    continue
                target = name[:-len(DONE)]
                dest = os.path.join(kept, target)
                try:
                    info = os.stat(target, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    _move(run, kept, target, fd)
                else:
                    if not stat.S_ISDIR(info.st_mode) or not _copied(run, dest):
                        raise ArtifactsError('%s is already there' % dest)
                    shutil.rmtree(run)
            except (OSError, shutil.Error, ArtifactsError) as exc:
                lines.append('artifacts: left in %s: %s' % (run, exc))
    finally:
        os.close(fd)
    return lines


def run_block(kept, run):
    """What a scheduled run is told."""
    return ('\n<artifacts>\nFiles kept from earlier runs (read only): %s\nPut what is worth keeping long term (binary files, '
            'files later runs need) in: %s\nIt is the one folder outside $TMPDIR you may write. Plain files and folders only. '
            'To change a kept file, write a new copy there. Never backed up: %s.\n</artifacts>\n' % (kept, run, NEVER_PUSHED))


def standing_block(kept):
    """What a standing agent is told: it writes into the kept folder itself."""
    return ('\n<artifacts>\nYour folder for what is worth keeping long term (binary files, files shared between sessions): '
            '%s\nAdd files; never overwrite or delete one, since the backup follows. Write under a name ending .partial and '
            'rename it when done. Plain files and folders only, no links. Never backed up: %s.\n</artifacts>\n'
            % (kept, NEVER_PUSHED))
