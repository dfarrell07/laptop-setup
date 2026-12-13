#!/usr/bin/env python3
"""todo-here: what only the owner can do at this machine, added by any agent on any account (docs/todo-here.md).

  todo-here add ID --needs NEEDS --what TEXT [--command CMD] [--why TEXT] [--by LABEL]
  todo-here list [--json] [--mine]
  todo-here done ID [--account NAME]       (alias: clear)
  todo-here path

Example: todo-here add restore-yubikey-slot --needs "YubiKey touch" --what "Restore the backup slot" \\
           --command "make setup-yubikeys" --by health-agent

NEEDS: root password, YubiKey touch, browser login, in person, reboot (repeat --needs or separate with commas).
One spool directory per machine (never synced), one small JSON file per item, named <uid>-<ID>.json. The account
that added an item is the file's owner, not a field in it. Exit codes: 0 ok, 1 bad input, 2 spool unavailable.
Python 3.9 standard library only (macOS /usr/bin/python3).
"""
import argparse
import errno
import json
import os
import pwd
import re
import secrets
import socket
import stat
import sys
import unicodedata
from datetime import datetime, timezone

# Replaced at deploy time by the claude role: the spool path (todo_here_dir) and the provisioning user's uid. Empty means
# the platform default below and the owner of this file.
BAKED_DIR = ""
BAKED_OWNER_UID = ""
DEFAULT_DIR = "/Users/Shared/todo-here" if sys.platform == "darwin" else "/var/lib/todo-here"

NEEDS = ("root password", "YubiKey touch", "browser login", "in person", "reboot")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}\Z")
NAME = re.compile(r"^(0|[1-9][0-9]*)-([a-z0-9][a-z0-9-]{0,47})\.json\Z")
LIMITS = {"what": 200, "command": 400, "why": 400, "by": 60, "host": 64}
MAX_PER_ACCOUNT = 20  # valid items added and read per account (uid)
MAX_OPENS = 100  # files opened per account (uid) while looking for those items
MAX_FILE = 4096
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


def read_json(directory, name, uid):
    """Open one spool entry without following symlinks and parse it; None when it is not a regular file of at most 4 KiB
    owned by uid, or not JSON. A hardlink is fine: it gives its creator no control over the content, and the content
    must still validate and carry the id in the name."""
    try:
        fd = os.open(os.path.join(directory, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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


def candidates(directory, names, only_uid=None):
    """Group the names <uid>-<ID>.json that the uid in the name owns (by lstat, no open) by uid, then by inode:
    {uid: {(st_dev, st_ino): [(name, ident), ...]}}, names sorted. Hardlinks of one file share one inode, so one open
    serves all of them."""
    by_uid = {}
    for name in sorted(names):
        match = NAME.match(name)
        if not match:
            continue
        uid = int(match.group(1))
        if only_uid is not None and uid != only_uid:
            continue
        try:
            st = os.lstat(os.path.join(directory, name))
        except OSError:
            continue
        if st.st_uid == uid:
            by_uid.setdefault(uid, {}).setdefault((st.st_dev, st.st_ino), []).append((name, match.group(2)))
    return by_uid


def valid_items(directory, uid, groups):
    """The valid items of one uid from its candidate groups: read until 20 are valid, opening at most 100 files (one per
    inode). A hardlink under another name, junk or an invalid file uses an open but never hides a valid item that is
    reached within the cap and never counts against the account's limit."""
    items = []
    opens = 0
    for entries in groups.values():
        if len(items) >= MAX_PER_ACCOUNT or opens >= MAX_OPENS:
            break
        opens += 1
        data = read_json(directory, entries[0][0], uid)
        if not isinstance(data, dict):
            continue
        for name, ident in entries:  # only the name that carries the id in the content can be the item
            if data.get("id") == ident:
                item = validate_item(data, uid, ident)
                if item is not None:
                    item["file"] = name
                    items.append(item)
                break
    return items


def load_items(directory):
    """Return (items, ignored_count): every valid item, oldest first, as dicts with all fields plus uid and account
    (the file's owner, never taken from the JSON). Of the files named <uid>-<ID>.json that the uid really owns, each uid
    gets up to 20 valid items, found by opening at most 100 files (hardlinks of one file count once). Everything else
    (other names, files owned by someone else, aliases, too large or invalid files, anything past those limits) is
    counted in ignored_count. A missing spool gives ([], 0); an unsafe one raises SpoolError. Importable by path
    (scripts/owner-todo.py)."""
    try:
        check_spool(directory)
    except SpoolError:
        if not os.path.lexists(directory):
            return [], 0
        raise
    try:
        names = sorted(n for n in os.listdir(directory) if not n.startswith(".tmp-"))
    except OSError as exc:
        raise SpoolError("the spool %s is unreadable: %s" % (directory, exc.strerror))
    by_uid = candidates(directory, names)
    items = []
    for uid in sorted(by_uid):
        items.extend(valid_items(directory, uid, by_uid[uid]))
    items.sort(key=lambda i: (i["added"], i["uid"], i["id"]))
    return items, len(names) - len(items)


def own_names(directory, uid):
    """The names that count against this uid's limit: its valid items only, as load_items would read them."""
    groups = candidates(directory, os.listdir(directory), only_uid=uid).get(uid, {})
    return [item["file"] for item in valid_items(directory, uid, groups)]


def age_text(added, now):
    seconds = max(0, int((now - parse_added(added)).total_seconds()))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 86400:
        return "%dh" % (seconds // 3600)
    return "%dd" % (seconds // 86400)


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
    final = os.path.join(directory, "%d-%s.json" % (uid, args.id))
    mine = own_names(directory, uid)
    if os.path.basename(final) not in mine and len(mine) >= MAX_PER_ACCOUNT:
        raise InputError("already %d items for this account; clear some first (todo-here done ID)" % MAX_PER_ACCOUNT)
    item = {"id": args.id, "needs": needs, "what": fields["what"], "command": fields["command"], "why": fields["why"],
            "by": fields["by"], "added": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "host": short_host()}
    payload = (json.dumps(item, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    if len(payload) > MAX_FILE:
        raise InputError("the item is larger than %d bytes" % MAX_FILE)
    tmp = os.path.join(directory, ".tmp-" + secrets.token_hex(8))
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except OSError as exc:
        raise SpoolError("cannot write in the spool %s: %s" % (directory, exc.strerror))
    try:
        try:
            os.fchmod(fd, 0o644)
            view = memoryview(payload)
            while len(view):
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, final)
    except BaseException as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if not isinstance(exc, OSError):
            raise
        hint = " (another account may have planted that name; the owner can remove it)" if exc.errno in (errno.EPERM, errno.EACCES) else ""
        raise SpoolError("cannot store the item: %s%s" % (exc.strerror, hint))
    try:  # make the rename durable; not every filesystem can fsync a directory
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    print("todo-here: added %s (%s)" % (args.id, ", ".join(needs)))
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
    items, ignored = load_items(directory)
    if args.mine:
        uid = os.geteuid()
        items = [i for i in items if i["uid"] == uid]
    now = datetime.now(timezone.utc)
    for item in items:
        item["age"] = age_text(item["added"], now)
    if ignored:
        print("todo-here: ignored %d spool entries (wrong owner, an alias, not a regular file, too large, invalid or over the "
              "%d-per-account limit)" % (ignored, MAX_PER_ACCOUNT), file=sys.stderr)
    if args.json:
        print(json.dumps({"items": items, "ignored": ignored}, ensure_ascii=False, indent=1))
        return 0
    for item in items:  # the account comes first so that item text can never push it out of sight
        by = show(item["by"]) + ", " if item["by"] else ""
        print("%s: %s  [%s]  %s  (%s%s ago)" % (show(item["account"]), item["id"], ", ".join(item["needs"]), show(item["what"]),
                                                by, item["age"]))
        if item["command"]:
            print("    run: " + show(item["command"]))
        if item["why"]:
            print("    why: " + show(item["why"]))
    return 0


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
        if target != uid and uid not in (0, st.st_uid):
            raise InputError("only the spool's owner may clear another account's item")
        uid = target
    path = os.path.join(directory, "%d-%s.json" % (uid, args.id))
    try:
        os.unlink(path)
    except FileNotFoundError:
        print("todo-here: no item %s for %s (nothing to clear)" % (args.id, account_name(uid)))
        return 0
    except OSError as exc:
        raise InputError("cannot remove %s: %s" % (os.path.basename(path), exc.strerror))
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
    add.add_argument("--why", default="", help="why it is needed (max 400)")
    add.add_argument("--by", default="", help="who is asking, e.g. the agent's name (max 60)")
    lst = sub.add_parser("list", help="show the items, oldest first")
    lst.add_argument("--json", action="store_true")
    lst.add_argument("--mine", action="store_true", help="only this account's items")
    for name in ("done", "clear"):
        done = sub.add_parser(name, help="remove an item (clear is an alias)")
        done.add_argument("id")
        done.add_argument("--account", help="the spool owner only: another account's item")
    sub.add_parser("path", help="print the spool directory")
    return parser


def main(argv):
    args = build_parser().parse_args(argv)
    handlers = {"add": cmd_add, "list": cmd_list, "done": cmd_done, "clear": cmd_done, "path": cmd_path}
    if args.cmd is None:
        build_parser().error("a command is required (add, list, done, path)")
    try:
        return handlers[args.cmd](args)
    except InputError as exc:
        print("todo-here: %s" % exc, file=sys.stderr)
        return 1
    except SpoolError as exc:
        print("todo-here: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
