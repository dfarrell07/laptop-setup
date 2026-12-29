#!/usr/bin/env python3
"""todo-here: what only the owner can do at this machine, added by any agent on any account (docs/todo-here.md).

  todo-here add ID --needs NEEDS --what TEXT [--command CMD] [--why TEXT] [--by LABEL]
  todo-here list [--json] [--mine]
  todo-here order ID [ID ...]
  todo-here done ID [--account NAME]
  todo-here path

Example: todo-here add restore-yubikey-slot --needs "YubiKey touch" --what "Restore the backup slot" \\
           --command "cd ~/laptop-setup && make setup-yubikeys" --by health-agent

NEEDS: root password, YubiKey touch, browser login, in person, reboot, review (a pull request that is ready) (repeat
--needs or separate with commas).
One spool directory per machine (never synced), one subdirectory per account (<uid>, created by that account), one small
JSON file per item inside it, named <ID>.json. The account that added an item owns it, not a field in it. Exit codes: 0 ok, 1 bad input, 2 spool unavailable, 75 busy lock (add: try again).
Python 3.9 standard library only (macOS /usr/bin/python3).
"""
import argparse
import errno
import fcntl
import json
import os
import pwd
import re
import secrets
import socket
import stat
import sys
import textwrap
import time
import unicodedata
from datetime import datetime, timezone

# Replaced at deploy time by the claude role: the spool path (todo_here_dir) and the provisioning user's uid. Empty means
# the platform default below and the owner of this file.
BAKED_DIR = ""
BAKED_OWNER_UID = ""
DEFAULT_DIR = "/Users/Shared/todo-here" if sys.platform == "darwin" else "/var/lib/todo-here"

NEEDS = ("root password", "YubiKey touch", "browser login", "in person", "reboot", "review")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}\Z")
UIDNAME = re.compile(r"^(0|[1-9][0-9]*)\Z")  # a per-account subdirectory of the spool
NAME = re.compile(r"^([a-z0-9][a-z0-9-]{0,47})\.json\Z")  # an item inside it
LIMITS = {"what": 200, "command": 400, "why": 1600, "by": 60, "host": 64}
MAX_PER_ACCOUNT = 100  # valid items added and read per account (uid)
LOCK_NAME = ".lock"  # the adders' lock file in each account directory (never an item)
REMOVED = re.compile(r"\.removed-(0|[1-9][0-9]*)\Z")  # the name the refusal message tells the spool's owner to move a squatted directory to
LOCK_SECONDS = 10  # how long add waits for the account directory lock
MAX_OPENS = 200  # files opened per account (uid) while looking for those items
MAX_FILE = 8192
ORDER_NAME = ".order"  # in the account directory: the IDs `order` was given, one per line; never an item
ORDER_MAX = 16384
DONE_LOG = ".done-log"  # in the account directory, beside the items; `done` appends a line, never read by list
DONE_LOG_MAX = 16384  # past this the log moves to .done-log.1 (replacing the older one) and a new one starts
ADDED = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")  # exactly 20 characters
# Allowlist of Unicode categories: letters, numbers, punctuation, symbols and the ASCII space. Everything else is refused
# (controls, format characters such as bidi, zero-width and the zero-width joiner, separators, surrogates, private use,
# unassigned), plus characters that look blank although they are letters or symbols. Combining marks (Mn, Mc) are allowed
# only directly after a letter, number or symbol, at most MAX_MARKS in a row (accents, emoji variation selectors, Indic scripts).
ALLOWED_CATEGORIES = ("L", "N", "P", "S")
MARK_BASES = ("L", "N", "S")
MAX_MARKS = 2
BLANK_LOOKING = frozenset("ᅟᅠㅤﾠ⠀")
SECRET_PATTERNS = (
    re.compile(r"gh[opsur]_[A-Za-z0-9]{16,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"glpat-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])sk-(?!ssh-|ecdsa-)[A-Za-z0-9_-]{16,}"),
    re.compile(r"xox[abeprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ASIA[0-9A-Z]{16}"),
    re.compile(r"AIza[A-Za-z0-9_-]{30,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"),
)
LONG_RUN = re.compile(r"[A-Za-z0-9+/=_-]{40,}")


class SpoolError(Exception):
    """The spool directory is missing or not safe to use (exit code 2)."""


class SpoolBusy(SpoolError):
    """The account's lock is held by someone else: try again (exit code 75, not 2: the spool itself is fine)."""


class InputError(Exception):
    """Bad input (exit code 1)."""


def spool_dir():
    override = os.environ.get("TODO_HERE_DIR")
    return override or BAKED_DIR or DEFAULT_DIR


def trusted_uids():
    """The uids that may own the spool: root and the provisioning user."""
    if os.environ.get("TODO_HERE_DIR"):  # tests only
        return {0, int(os.environ.get("TODO_HERE_TRUSTED_UID", os.geteuid()))}
    if BAKED_OWNER_UID.isdigit():
        return {0, int(BAKED_OWNER_UID)}
    return {0, os.stat(os.path.realpath(__file__)).st_uid}


def check_spool(directory):
    """Return the spool's lstat result, or raise SpoolError: missing, a symlink, not a directory, or writable by
    group or others without the sticky bit."""
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        raise SpoolError("the spool %s does not exist (the claude role creates it: make apply CHUNK=agents)" % directory)
    except OSError as exc:
        raise SpoolError("the spool %s is unreadable: %s" % (directory, exc.strerror))
    if stat.S_ISLNK(st.st_mode):
        raise SpoolError("the spool %s is a symlink; refusing it" % directory)
    if not stat.S_ISDIR(st.st_mode):
        raise SpoolError("the spool %s is not a directory" % directory)
    if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
        raise SpoolError("the spool %s is writable by others without the sticky bit; refusing it" % directory)
    return st


def open_spool(directory):
    """Open the spool once, without following a symlink, and verify the open descriptor like check_spool: (fd, st).
    Account directories are opened relative to this descriptor, so the path cannot be swapped under us."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise SpoolError("the spool %s is a symlink or not a directory; refusing it" % directory)
        if exc.errno == errno.ENOENT:
            raise SpoolError("the spool %s does not exist (the claude role creates it: make apply CHUNK=agents)" % directory)
        raise SpoolError("the spool %s is unreadable: %s" % (directory, exc.strerror))
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise SpoolError("the spool %s is not a directory" % directory)
        if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
            raise SpoolError("the spool %s is writable by others without the sticky bit; refusing it" % directory)
    except BaseException:
        os.close(fd)
        raise
    return fd, st


class Missing(str):
    """The reason text for an account directory that does not exist."""


def owner_warning(st):
    if st.st_uid not in trusted_uids():
        return "the spool is owned by uid %d, not root or the provisioning user: someone may have created it first" % st.st_uid
    return None


def text_problem(name, value):
    if not isinstance(value, str):
        return "%s must be text" % name
    if not value.strip():
        return "%s must not be empty" % name
    if len(value) > LIMITS[name]:
        return "%s is longer than %d characters" % (name, LIMITS[name])
    if unicodedata.normalize("NFC", value) != value:
        return "%s is not in Unicode NFC form" % name
    previous = " "
    marks = 0
    for ch in value:
        category = unicodedata.category(ch)
        if category in ("Mn", "Mc"):
            marks += 1
            if marks > MAX_MARKS or previous[0] not in MARK_BASES:
                return "%s has a combining mark that does not follow a letter, number or symbol, or too many (U+%04X)" % (
                    name, ord(ch))
        elif ch != " " and (category[0] not in ALLOWED_CATEGORIES or ch in BLANK_LOOKING):
            return "%s contains a character that is not a letter, number, punctuation, symbol or space (U+%04X)" % (name, ord(ch))
        else:
            marks = 0
        if category not in ("Mn", "Mc"):
            previous = category
    return None


def clean_text(value):
    """What add stores: NFC, without emoji variation selectors."""
    return unicodedata.normalize("NFC", value).replace("\ufe0f", "")


def show(value):
    """Text for the terminal: runs of spaces collapsed, and never an encoding error (a bad character is escaped)."""
    return re.sub(r" {2,}", " ", value).encode("utf-8", "backslashreplace").decode("utf-8")


def secret_problem(name, value):
    for pattern in SECRET_PATTERNS:
        if pattern.search(value):
            return "%s looks like a token or key; never store secrets in a todo item" % name
    for run in LONG_RUN.findall(value):
        if re.search(r"[a-z]", run) and re.search(r"[A-Z]", run) and re.search(r"[0-9]", run):
            return "%s contains a 40+ character base64-looking run; never store secrets in a todo item" % name
    return None


def parse_needs(values):
    needs = []
    for chunk in values:
        for item in chunk.split(","):
            item = item.strip()
            if item not in NEEDS:
                raise InputError("needs must be one of: %s (got %r)" % (", ".join(NEEDS), item))
            if item not in needs:
                needs.append(item)
    if not needs:
        raise InputError("--needs is required")
    return needs


def short_host():
    host = re.sub(r"[^A-Za-z0-9._-]", "", socket.gethostname().split(".")[0])
    return host[: LIMITS["host"]] or "unknown"


def account_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return "uid%d" % uid


def parse_added(value):
    if not isinstance(value, str) or not ADDED.match(value):
        raise ValueError("bad timestamp")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def validate_item(data, uid, ident):
    """Return the cleaned item dict, or None when it is not a valid item of that uid and id."""
    if not isinstance(data, dict) or set(data) != {"id", "needs", "what", "command", "why", "by", "added", "host"}:
        return None
    if data["id"] != ident or not isinstance(data["needs"], list) or not data["needs"]:
        return None
    if any(n not in NEEDS for n in data["needs"]):
        return None
    for name in ("what", "command", "why", "by", "host"):
        value = data[name]
        if name in ("command", "why", "by") and value == "":
            continue
        if text_problem(name, value):
            return None
    try:
        parse_added(data["added"])
    except (TypeError, ValueError):
        return None
    item = dict(data)
    item["uid"] = uid
    item["account"] = account_name(uid)
    return item


def read_json(dfd, name, uid):
    """Open one entry of the account directory dfd without following symlinks and parse it; None when it is not a regular
    file of at most 8 KiB owned by uid, or not JSON. A hardlink is fine: it gives its creator no control over the content,
    and the content must still validate and carry the id in the name."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE or st.st_uid != uid:
            return None
        raw = os.read(fd, MAX_FILE + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_FILE:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


def account_dir(directory, uid):
    return os.path.join(directory, str(uid))


def open_account_dir(sfd, uid):
    """Open spool/<uid> relative to the open spool sfd and verify the open descriptor: (fd, None), or (None, why not;
    a Missing when it does not exist). It must be a real directory (never a symlink), owned by that uid and not writable
    by group or others. Everything after this works relative to the fd, so the account cannot swap the directory for a
    symlink afterwards."""
    name = str(uid)
    label = "spool/%d" % uid
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=sfd)
    except OSError as exc:
        try:
            mode = os.lstat(name, dir_fd=sfd).st_mode
        except FileNotFoundError:
            return None, Missing("%s does not exist" % label)
        except OSError:
            return None, "%s is unreadable: %s" % (label, exc.strerror)
        if stat.S_ISLNK(mode):
            return None, "%s is a symlink" % label
        if not stat.S_ISDIR(mode):
            return None, "%s is not a directory" % label
        return None, "%s is unreadable: %s" % (label, exc.strerror)
    problem = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            problem = "%s is not a directory" % label
        elif st.st_uid != uid:
            problem = "%s is not owned by that account (owner uid %d)" % (label, st.st_uid)
        elif st.st_mode & 0o022:
            problem = "%s is writable by group or others" % label
    except OSError as exc:
        problem = "%s is unreadable: %s" % (label, exc.strerror)
    if problem:
        os.close(fd)
        return None, problem
    return fd, None


def candidates(dfd, names, uid):
    """Group the item names (<ID>.json) in the account directory dfd that the uid owns (by lstat, no open) by inode:
    {(st_dev, st_ino): [(name, ident), ...]}, names sorted. Hardlinks of one file share one inode, so one open serves all
    of them."""
    groups = {}
    for name in sorted(names):
        match = NAME.match(name)
        if not match:
            continue
        try:
            st = os.lstat(name, dir_fd=dfd)
        except OSError:
            continue
        if st.st_uid == uid:
            groups.setdefault((st.st_dev, st.st_ino), []).append((name, match.group(1)))
    return groups


def valid_items(dfd, uid, groups):
    """The valid items of one account from its candidate groups: read until MAX_PER_ACCOUNT are valid, opening at most 200 files (one
    per inode). Only the account itself can create entries in its subdirectory; the caps are defence in depth."""
    items = []
    opens = 0
    for entries in groups.values():
        if len(items) >= MAX_PER_ACCOUNT or opens >= MAX_OPENS:
            break
        opens += 1
        data = read_json(dfd, entries[0][0], uid)
        if not isinstance(data, dict):
            continue
        for name, ident in entries:  # only the name that carries the id in the content can be the item
            if data.get("id") == ident:
                item = validate_item(data, uid, ident)
                if item is not None:
                    item["file"] = "%d/%s" % (uid, name)
                    items.append(item)
                break
    return items


def load_items(directory, notes=None):
    """Return (items, ignored_count): every valid item, oldest first, as dicts with all fields plus uid and account
    (the file's owner, never taken from the JSON). Only the subdirectories <uid>/ are entered, and only when the opened
    directory is a real one (never a symlink) owned by that uid and not writable by group or others; anything else at the
    top level (files, links, other names; not a `.removed-<uid>` set aside) is counted in ignored_count and never read. Inside, items are checked as in
    read_json and validate_item, at most MAX_PER_ACCOUNT valid per account. If a list is given as notes, one line per refused
    subdirectory is appended to it. A missing spool gives ([], 0); an unsafe one raises SpoolError."""
    try:
        sfd, _ = open_spool(directory)
    except SpoolError:
        if not os.path.lexists(directory):
            return [], 0
        raise
    try:
        return scan_spool(sfd, directory, notes)
    finally:
        os.close(sfd)


def scan_spool(sfd, directory, notes):
    try:
        top = sorted(os.listdir(sfd))
    except OSError as exc:
        raise SpoolError("the spool %s is unreadable: %s" % (directory, exc.strerror))
    items = []
    orders = []
    ignored = 0
    for entry in top:
        if REMOVED.match(entry):
            continue    # a directory set aside as the message of a refused account says: not an entry to warn about for good
        if not UIDNAME.match(entry):
            ignored += 1
            continue
        uid = int(entry)
        dfd, problem = open_account_dir(sfd, uid)
        if problem:
            ignored += 1
            if notes is not None:
                notes.append("ignored: " + problem)
            continue
        try:
            inner = [n for n in os.listdir(dfd) if n not in (DONE_LOG, DONE_LOG + ".1", ORDER_NAME) and not n.startswith(".tmp-") and n != LOCK_NAME]
            found = valid_items(dfd, uid, candidates(dfd, inner, uid))
            placed = read_order(dfd, uid)
            if placed is not None:
                orders.append(placed + (uid,))
        except OSError as exc:
            ignored += 1
            if notes is not None:
                notes.append("ignored: spool/%d is unreadable: %s" % (uid, exc.strerror))
            continue
        finally:
            os.close(dfd)
        items.extend(found)
        ignored += len(inner) - len(found)
    rank = {ident: n for n, ident in enumerate(max(orders)[1])} if orders else {}  # the newest `order` of any account decides
    items.sort(key=lambda i: (rank.get(i["id"], len(rank)), i["added"], i["uid"], i["id"]))
    return items, ignored


def read_order(dfd, uid):
    """(changed, [ID, ...]) from the account's `.order`, or None when there is none or it is not a plain file of that uid, of at
    most ORDER_MAX bytes, of at least one ID, IDs only, one per line, none twice. A file that is wrong in any way is ignored whole.
    `changed` is the inode change time, not the modification time: the file's owner can set the latter to any date, never the
    former, so no account can pin the order with a future time (any change to the file still makes it the newest)."""
    try:
        fd = os.open(ORDER_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_size > ORDER_MAX:
            return None
        data = os.read(fd, ORDER_MAX + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > ORDER_MAX:
        return None
    try:
        ids = data.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return None
    if ids and ids[-1] == "":
        ids.pop()
    if not ids or len(ids) != len(set(ids)) or not all(SLUG.match(i) for i in ids):
        return None
    return st.st_ctime_ns, ids


def own_names(dfd, uid):
    """The item names that count against this uid's limit: its valid items only, as load_items would read them."""
    try:
        # A fresh descriptor for the listing: on btrfs a directory descriptor opened before another adder's rename does not
        # list that new entry, so the count under the lock would miss it and two adders could take the last slot.
        fresh = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=dfd)
        try:
            inner = os.listdir(fresh)
        finally:
            os.close(fresh)
    except OSError:
        return []
    return [item["file"].split("/", 1)[1] for item in valid_items(dfd, uid, candidates(dfd, inner, uid))]


def ensure_account_dir(sfd, directory, uid):
    """Create spool/<uid> (0755, owned by the caller) on first use, or check the existing one; return its verified open
    descriptor. SpoolError when someone else created it first."""
    path = account_dir(directory, uid)
    created = False
    try:
        os.mkdir(str(uid), 0o755, dir_fd=sfd)
        created = True
    except FileExistsError:
        pass
    except OSError as exc:
        raise SpoolError("cannot create %s: %s" % (path, exc.strerror))
    dfd, problem = open_account_dir(sfd, uid)
    if problem:
        raise SpoolError("%s; refusing to add (someone may have created it first: the spool's owner sets it aside with "
                         "mv %s %s)" % (problem, path, os.path.join(directory, ".removed-%d" % uid)))
    if created:
        try:
            os.fchmod(dfd, 0o755)  # the umask may have narrowed it
        except OSError as exc:
            os.close(dfd)
            raise SpoolError("cannot set the mode of %s: %s" % (path, exc.strerror))
    return dfd


def age_text(added, now):
    seconds = max(0, int((now - parse_added(added)).total_seconds()))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 86400:
        return "%dh" % (seconds // 3600)
    return "%dd" % (seconds // 86400)


def store_item(args, dfd, sub_path, uid, needs, fields):
    """Write the item into the verified account directory dfd, atomically, all relative to the descriptor. The quota check and
    the rename happen under one lock on the directory, so two adders cannot both take the last slot."""
    lock_fd = None
    try:    # a private lock file in the directory: the directory itself is world-readable, so anyone could hold a flock on it
        lock_fd = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dfd)
        if os.fstat(lock_fd).st_uid != uid or not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            os.close(lock_fd)
            lock_fd = None
    except OSError:
        lock_fd = None      # no lock file: the quota may be off by the number of racing adders
    deadline = time.monotonic() + LOCK_SECONDS
    while lock_fd is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() > deadline:
                os.close(lock_fd)
                raise SpoolBusy("another process holds the lock on %s; try again" % sub_path)
            time.sleep(0.02)
        except OSError:
            break       # a filesystem without flock
    try:
        store_item_locked(args, dfd, sub_path, uid, needs, fields)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)       # closing drops the lock


def store_item_locked(args, dfd, sub_path, uid, needs, fields):
    final = "%s.json" % args.id
    first = read_json(dfd, final, uid)  # a replaced item keeps the time it was first added, so it keeps its place
    first = first["added"] if validate_item(first, uid, args.id) else None
    mine = own_names(dfd, uid)
    if final not in mine and len(mine) >= MAX_PER_ACCOUNT:
        raise InputError("already %d items for this account; clear some first (todo-here done ID)" % MAX_PER_ACCOUNT)
    item = {"id": args.id, "needs": needs, "what": fields["what"], "command": fields["command"], "why": fields["why"],
            "by": fields["by"], "added": first or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "host": short_host()}
    payload = (json.dumps(item, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    if len(payload) > MAX_FILE:
        raise InputError("the item is larger than %d bytes" % MAX_FILE)
    tmp = ".tmp-" + secrets.token_hex(8)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dfd)
    except OSError as exc:
        raise SpoolError("cannot write in %s: %s" % (sub_path, exc.strerror))
    try:
        try:
            os.fchmod(fd, 0o644)
            view = memoryview(payload)
            while len(view):
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, final, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException as exc:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        if not isinstance(exc, OSError):
            raise
        raise SpoolError("cannot store the item: %s" % exc.strerror)
    try:  # make the rename durable; not every filesystem can fsync a directory
        os.fsync(dfd)
    except OSError:
        pass


def cmd_add(args):
    if not SLUG.match(args.id):
        raise InputError("ID must match [a-z0-9][a-z0-9-]{0,47}")
    needs = parse_needs(args.needs or [])
    fields = {"what": clean_text(args.what), "command": clean_text(args.command), "why": clean_text(args.why),
              "by": clean_text(args.by)}
    for name, value in fields.items():
        if value == "" and name != "what":
            continue
        problem = text_problem(name, value) or secret_problem(name, value)
        if problem:
            raise InputError(problem)
    directory = spool_dir()
    st = check_spool(directory)
    warning = owner_warning(st)
    if warning:
        raise SpoolError(warning + "; refusing to add")
    uid = os.geteuid()
    sub_path = account_dir(directory, uid)
    sfd, _ = open_spool(directory)
    try:
        dfd = ensure_account_dir(sfd, directory, uid)
    finally:
        os.close(sfd)
    try:
        store_item(args, dfd, sub_path, uid, needs, fields)
    finally:
        os.close(dfd)
    print("todo-here: added %s (%s)" % (args.id, ", ".join(needs)))
    return 0


def cmd_order(args):
    """Put these IDs first, in this order, in the list for everyone; the others follow oldest first. The newest `order` run by
    any account on this machine counts. An ID that is not an item is only said, since it may have just been cleared."""
    ids = args.ids
    if any(not SLUG.match(i) for i in ids) or len(ids) != len(set(ids)):
        raise InputError("give each ID once, each as [a-z0-9][a-z0-9-]{0,47}")
    payload = "".join(i + "\n" for i in ids).encode("ascii")
    if len(payload) > ORDER_MAX:
        raise InputError("too many IDs: the order file holds at most %d bytes" % ORDER_MAX)
    directory = spool_dir()
    warning = owner_warning(check_spool(directory))
    if warning:
        raise SpoolError(warning + "; refusing to write")
    items, _ = load_items(directory)
    sfd, _ = open_spool(directory)
    try:
        dfd = ensure_account_dir(sfd, directory, os.geteuid())
    finally:
        os.close(sfd)
    tmp = ".tmp-" + secrets.token_hex(8)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dfd)
        try:
            os.fchmod(fd, 0o644)
            view = memoryview(payload)
            while len(view):
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, ORDER_NAME, src_dir_fd=dfd, dst_dir_fd=dfd)
    except OSError as exc:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        os.close(dfd)
        raise SpoolError("cannot write the order: %s" % exc.strerror)
    try:  # make the rename durable; not every filesystem can fsync a directory
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)
    unknown = [i for i in ids if i not in {item["id"] for item in items}]
    if unknown:
        print("todo-here: no item with the ID %s (kept in the order anyway)" % ", ".join(unknown), file=sys.stderr)
    print("todo-here: order set (%d IDs first)" % len(ids))
    return 0


def cmd_list(args):
    directory = spool_dir()
    st = check_spool(directory)
    warning = owner_warning(st)
    if warning:
        print("todo-here: warning: " + warning, file=sys.stderr)
    for stream in (sys.stdout, sys.stderr):  # a bad character must never raise while printing
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass
    notes = []
    items, ignored = load_items(directory, notes)
    for note in notes:
        print("todo-here: " + note, file=sys.stderr)
    if args.mine:
        uid = os.geteuid()
        items = [i for i in items if i["uid"] == uid]
    now = datetime.now(timezone.utc)
    for item in items:
        item["age"] = age_text(item["added"], now)
    if ignored:
        print("todo-here: ignored %d spool entries (a top-level file, a per-account directory refused above, or an item "
              "that is not a regular file of its owner, too large, invalid or over the %d-per-account limit)" % (
                  ignored, MAX_PER_ACCOUNT), file=sys.stderr)
    if args.json:
        print(json.dumps({"items": items, "ignored": ignored, "notes": notes}, ensure_ascii=False, indent=1))
        return 0
    for item in items:  # the account comes first so that item text can never push it out of sight
        by = show(item["by"]) + ", " if item["by"] else ""
        print("%s: %s  [%s]  %s  (%s%s ago)" % (show(item["account"]), item["id"], ", ".join(item["needs"]), show(item["what"]),
                                                by, item["age"]))
        if item["command"]:
            print("    run: " + show(item["command"]))
        if item["why"]:  # a long reason (what it is, the options, the advice, the exact step) wraps under its label
            print(textwrap.fill(show(item["why"]), width=110, initial_indent="    why: ", subsequent_indent="         ",
                                break_long_words=False, break_on_hyphens=False))
    return 0


def caller_label():
    """Who ran `done`, for the log: the agent session name and the first 8 characters of the Claude session id (the start
    of its transcript's file name), when the environment has them. Both are cut to a safe alphabet and length."""
    parts = []
    for var, label, size in (("AGENT_START_SESSION", "agent", 60), ("CLAUDE_CODE_SESSION_ID", "session", 8)):
        value = re.sub(r"[^A-Za-z0-9._-]", "", os.environ.get(var, ""))[:size]
        if value:
            parts.append("%s=%s" % (label, value))
    return " ".join(parts) or "caller=unknown"


def log_cleared(dfd, ident, by):
    """Append one line to the account's .done-log: when, which item, the item's `by` and who cleared it. A best effort: a log
    that cannot be written never fails or delays `done`."""
    line = "%s cleared %s by=%s %s\n" % (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), ident,
                                         json.dumps((by or "")[:LIMITS["by"]]), caller_label())
    try:
        try:
            if os.stat(DONE_LOG, dir_fd=dfd, follow_symlinks=False).st_size > DONE_LOG_MAX:
                os.rename(DONE_LOG, DONE_LOG + ".1", src_dir_fd=dfd, dst_dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = os.open(DONE_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=dfd)
        try:
            st = os.fstat(fd)  # a FIFO or a device put there would block or misdirect the write
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1:
                os.fchmod(fd, 0o644)  # whatever the umask
                os.write(fd, line.encode("ascii", "replace"))
        finally:
            os.close(fd)
    except OSError:
        pass


def cmd_done(args):
    if not SLUG.match(args.id):
        raise InputError("ID must match [a-z0-9][a-z0-9-]{0,47}")
    directory = spool_dir()
    st = check_spool(directory)
    uid = os.geteuid()
    if args.account:
        try:
            target = pwd.getpwnam(args.account).pw_uid
        except KeyError:
            raise InputError("no account named %r" % args.account)
        if target != uid and not (uid == 0 or (uid == st.st_uid and st.st_uid in trusted_uids())):
            raise InputError("only root or the provisioning user, as owner of the spool, may clear another account's item")
        uid = target
    sfd, _ = open_spool(directory)
    try:
        dfd, problem = open_account_dir(sfd, uid)
    finally:
        os.close(sfd)
    if isinstance(problem, Missing):
        print("todo-here: no item %s for %s (nothing to clear)" % (args.id, account_name(uid)))
        return 0
    if problem:
        raise InputError("%s; not clearing anything there" % problem)
    removed_by = None
    if uid == os.geteuid():  # the log is the caller's own: root clearing another account's item leaves none in its directory
        data = read_json(dfd, "%s.json" % args.id, uid)
        removed_by = str(data.get("by", "")) if isinstance(data, dict) else ""
    try:
        os.unlink("%s.json" % args.id, dir_fd=dfd)
    except FileNotFoundError:
        print("todo-here: no item %s for %s (nothing to clear)" % (args.id, account_name(uid)))
        return 0
    except OSError as exc:
        hint = ""
        if exc.errno in (errno.EPERM, errno.EACCES) and uid != os.geteuid():
            hint = (" (the subdirectory belongs to that account, so only it or root can remove one item; the spool's owner "
                    "can set the whole directory aside: mv %s %s)" % (account_dir(directory, uid),
                                                                       os.path.join(directory, ".removed-%d" % uid)))
        raise InputError("cannot remove %s.json: %s%s" % (args.id, exc.strerror, hint))
    else:
        if removed_by is not None:
            log_cleared(dfd, args.id, removed_by)
    finally:
        os.close(dfd)
    print("todo-here: cleared %s" % args.id)
    return 0


def cmd_path(args):
    print(spool_dir())
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):  # exit 1, not argparse's 2: 2 means the spool is unavailable
        self.print_usage(sys.stderr)
        print("todo-here: %s" % message, file=sys.stderr)
        sys.exit(1)


def build_parser():
    parser = Parser(prog="todo-here", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", parser_class=Parser)
    add = sub.add_parser("add", help="add or replace one item")
    add.add_argument("id")
    add.add_argument("--needs", action="append", required=True, help="one of: " + ", ".join(NEEDS) + " (repeat or comma list)")
    add.add_argument("--what", required=True, help="what the owner must do (max 200 characters)")
    add.add_argument("--command", default="", help="the command to run, if any (max 400)")
    add.add_argument("--why", default="", help="why it is needed (max 1600)")
    add.add_argument("--by", default="", help="who is asking, e.g. the agent's name (max 60)")
    lst = sub.add_parser("list", help="show the items, oldest first")
    lst.add_argument("--json", action="store_true")
    lst.add_argument("--mine", action="store_true", help="only this account's items")
    order = sub.add_parser("order", help="put these items first, in this order, for everyone; the rest follow oldest first")
    order.add_argument("ids", nargs="+", metavar="ID")
    done = sub.add_parser("done", help="remove an item")
    done.add_argument("id")
    done.add_argument("--account", help="the spool owner only: another account's item")
    sub.add_parser("path", help="print the spool directory")
    return parser


def main(argv):
    args = build_parser().parse_args(argv)
    handlers = {"add": cmd_add, "list": cmd_list, "order": cmd_order, "done": cmd_done, "path": cmd_path}
    if args.cmd is None:
        build_parser().error("a command is required (add, list, order, done, path)")
    try:
        return handlers[args.cmd](args)
    except InputError as exc:
        print("todo-here: %s" % exc, file=sys.stderr)
        return 1
    except SpoolError as exc:
        print("todo-here: %s" % exc, file=sys.stderr)
        return 75 if isinstance(exc, SpoolBusy) else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
