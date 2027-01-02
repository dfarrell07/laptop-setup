#!/usr/bin/env python3
"""agent-swarm: the declared agents of this machine, read-only phase (docs/agent-swarm.md in laptop-setup).

The owner keeps a spec (swarm.yml and the prompts it names) in agent_swarm_dir, signs it with a touch key, and applies it:
the signed spec and every prompt are copied into a private snapshot that sessions are launched from. Only `ensure` starts a
session (a missing standing agent, from the verified snapshot, when agent_swarm_ensure_enabled is on); nothing here stops a
live session or schedules one. Runs with Ansible's own python (it has PyYAML); Python 3.9 compatible.

    agent-swarm validate [--spec DIR] [--syntax-only]
    agent-swarm plan [--spec DIR]
    agent-swarm sign --key KEYFILE [--spec DIR] [--expect-sha256 DIGEST]
    agent-swarm verify [--spec DIR]
    agent-swarm apply [--spec DIR]
    agent-swarm status [--json]
    agent-swarm results NAME
    agent-swarm ensure [NAME] [--plan] [--json] [--expect-applied DIGEST]

Exit codes: 0 done, 1 refused or invalid, 2 bad usage.
"""
import argparse
import base64
import calendar
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import posixpath
import pwd
import re
from shutil import rmtree as remove_tree
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata

import yaml

# The settings sit next to the installed script (the role writes both); a copy with none beside it is a test's, which
# alone may pass --config. Not HOME-relative: a caller's HOME must not pick the settings.
CONFIG = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'settings.json')
SPEC_FILE = 'swarm.yml'
SIG_FILE = 'swarm.sig'
META_FILE = 'meta.json'
MAX_FILE = 100000  # bytes per file: agent-start takes at most 100000 bytes of prompt
HEADER_RESERVE = 4096  # bytes of a concatenated prompt kept free for the swarm's header (later phase)
NAMESPACE = 'agent-swarm'  # ssh-keygen -Y namespace and allowed-signers principal
DIGEST_TAG = b'agent-swarm-spec-v1'
# Signers the owner pins must be touch keys. Tests replace this tuple in-process to exercise the plumbing with a software
# key (no hardware key can be made in a test); nothing at run time changes it.
ALLOWED_KEY_TYPES = ('sk-ssh-ed25519@openssh.com',)
KNOWN_PAIRS = ('claude/personal', 'claude/work', 'codex/work', 'codex/personal', 'agy/personal', 'claude/personal2',
               'codex/personal2', 'agy/personal2')  # agent-start's own list (agent-start.j2 pair_setup)
# Version 1 runs every swarm session in mode auto: it must write its result file (codex read-only cannot) and must not
# stall on a plan approval (claude and agy plan). Posture draft-only is a claude posture file (agent-start --settings
# is for claude pairs only). What an agent may touch is its content class (CONTENT_CLASSES), checked against its pair here
# and against the folder by agent-start check.
MODES = {'claude': ('auto',), 'codex': ('auto',), 'agy': ('auto',)}
# The content class of what an agent works on, the one rule delegate --content, delegate-cron and agent-start share
# (docs/agent-swarm.md "Content classes"): open (an upstream contribution: any account), internal (work data: work
# accounts only), personal (the owner's own: personal accounts only).
CONTENT_CLASSES = ('open', 'internal', 'personal')
LEGACY_GROUPS = {'work': 'internal', 'personal': 'personal'}  # the old `group:` key, which keeps working
MAX_DEPTH = 32  # nesting levels swarm.yml may use (the schema needs 6)
SK_TYPE = 'sk-ssh-ed25519@openssh.com'
SK_USER_PRESENT = 0x01  # FIDO flag: the key was touched for this signature
NAME_RE = re.compile(r'[a-z0-9][a-z0-9-]{0,13}\Z')
SCHED_RE = re.compile(r'[a-z0-9][a-z0-9-]*\Z')
MACHINE_RE = re.compile(r'[A-Za-z0-9-]{1,63}\Z')
MODEL_RE = re.compile(r'[A-Za-z0-9._@:\[\]][A-Za-z0-9._@:\[\]-]*\Z')
DURATION_RE = re.compile(r'([1-9][0-9]{0,5})([smh])\Z')
SNAP_RE = re.compile(r'([0-9a-f]{64})-([0-9]{1,20})-([0-9]{1,10})\Z')  # applied/<digest>-<time ns>-<pid>
FLOOR_RE = re.compile(r'([1-9][0-9]{0,18}) ([0-9a-f]{64})\n?\Z')
FLOOR_FILE = 'floor'  # in the state folder: "<serial> <digest>", the highest serial apply has switched to
SERIAL_MAX = 2 ** 63 - 1
KEEP_OLD = 5  # snapshots kept besides the current one
ENSURE_FILE = 'ensure.json'  # in the state folder: the last ensure run, counts only (board rows read it)
ENSURE_STARTS = 'ensure-starts.json'  # in the state folder: when ensure last started each standing agent
STALL_GRACE = 1800  # seconds a session stays stalled before ensure replaces it
STALL_FAILS = ('hung', 'login', 'limit-menu', 'waiting')  # these fail the timer's run: a limit passes, the rest may only quote a phrase
STALL_RESTARTS = ('hung', 'limit-menu')  # the stalls a new session clears: on plain limit claude goes on by itself at the reset
ENSURE_SPECS = 'ensure-specs.json'  # in the state folder: the definition ensure last started each standing agent with
ENSURE_MAX_STARTS = 3  # starts of one standing agent ensure makes in ENSURE_WINDOW seconds and one boot, then it gives up
ENSURE_DAY_STARTS = 12  # and in ENSURE_WINDOW over all boots: an agent that takes the machine down is not started for ever
ENSURE_WINDOW = 86400
ENSURE_ASKS = 6  # refusals of an agent's start (its account, a content mark; each is a launch) since its last start, then once an hour
ENSURE_ASK_AGAIN = 3600
# seconds awake since boot after which the boot job of agent-start revive is past its last try (96, 5 minutes apart, each up
# to a little over a minute). A backstop: the dry run already says `left:` for a session it gave up, but not where the job never ran
REVIVE_TRIES = 12 * 3600
API_HOSTS = {'claude/personal': 'api.anthropic.com', 'claude/personal2': 'api.anthropic.com'}  # what a pair's first turn needs
TITLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 '_.,&():-]{0,59}\Z")  # agent-start --title, before the word count
# sha256 of the shipped posture files: validate and status show a same-user edit of a deployed copy. no-post is draft-only
# without the git push rules: the agent pushes branches and posts nothing. It denies the ways round the pre-push hook and
# the gh credential helper, which keep tokens off others' repos
POSTURE_SHA256 = {'draft-only': 'c30301d35586425a8315b31a973143480b9146067772cd5e6ae3b14fecdf02c2',
                  'no-post': 'ab18ea5abb4a672f28a4fff727b416060795a7169b3758c0c6b21a3a1a4093e8'}
LOCK_WAIT = 10  # seconds apply waits for another apply
NAME_BUDGET = 40  # agent-start's --name cap; the swarm passes <agent>-<sched>-<7 base36 characters>

TOP_KEYS = ('version', 'serial', 'machines')
MACHINE_KEYS = ('agents', 'partner_dirs')
AGENT_KEYS = ('name', 'pair', 'content', 'group', 'dir', 'mode', 'posture', 'memory', 'person', 'worktree', 'model', 'schedules',
              'keepalive', 'title', 'prompt')
SCHED_KEYS = ('id', 'cron', 'prompts', 'pick', 'overlap', 'catchup', 'catchup_window', 'timeout')
# Keys and values the design names but version 1 does not have: say so instead of "unknown key"
CUT_KEYS = {
    'common': 'a shared common: section comes with repo sync (a later phase); declare each machine in full',
    'restart': 'restart policies are not in version 1: ensure starts a missing standing agent, nothing else',
    'history': 'history is not in version 1',
    'lifecycle': 'lifecycle is vocabulary in the docs, not a spec field',
    'role': 'role is vocabulary in the docs, not a spec field; the manager stays an agent-getty pair',
}
CUT_VALUES = {('pick', 'rotate'): 'pick: rotate is not in version 1 (concat only)',
              ('pick', 'random'): 'pick: random is not in version 1 (concat only)',
              ('overlap', 'queue'): 'overlap: queue is not in version 1 (skip only)'}
CRON_MACROS = ('@hourly', '@daily', '@weekly')
MONTHS = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
DAYS = ('sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat')
CRON_FIELDS = (('minute', 0, 59, None), ('hour', 0, 23, None), ('day of month', 1, 31, None),
               ('month', 1, 12, MONTHS), ('day of week', 0, 7, DAYS))

SYNTAX, FILES, HOST = 0, 1, 2  # validation depth: the spec alone, plus its prompt files, plus this machine


class SwarmError(Exception):
    pass


class NoSignature(SwarmError):
    """`sign` got as far as ssh-keygen and it gave no signature: no touch in time, another key, a PIN. Exit status 3, so that a caller
    can tell what another touch may cure from a refusal."""
    status = 3


class Missing(SwarmError):
    """A file or folder that does not exist (a missing swarm.sig is a state, not an error)."""


def say(message, stream=None):
    print(message, file=stream or sys.stdout)


# ---- settings ---------------------------------------------------------------------------------------------------------

def load_settings(path):
    try:
        data = json.loads(read_file_nofollow(path, MAX_FILE).decode('utf-8'))
    except (OSError, ValueError, RecursionError, SwarmError) as exc:
        raise SwarmError('cannot read the settings %s (%s): make apply CHUNK=agents_swarm NOSUDO=1' % (path, exc))
    if not isinstance(data, dict):
        raise SwarmError('settings %s is not a JSON object: make apply CHUNK=agents_swarm NOSUDO=1' % path)
    want = {'spec_dir': str, 'roots': list, 'machine': str, 'allowed_signers': str,
            'agent_start': str, 'state_dir': str, 'agent_start_state': str, 'home': str, 'posture_draft_only': str}
    for key, kind in want.items():
        if not isinstance(data.get(key), kind) or isinstance(data.get(key), bool):
            raise SwarmError('settings %s: %s is missing or not a %s' % (path, key, kind.__name__))
    for key in ('spec_dir', 'allowed_signers', 'agent_start', 'state_dir', 'agent_start_state', 'home',
                'posture_draft_only'):
        if not data[key].startswith('/'):
            raise SwarmError('settings %s: %s must be an absolute path' % (path, key))
    if not data['roots'] or not all(isinstance(r, str) and r.startswith('/') and r.rstrip('/') for r in data['roots']):
        raise SwarmError('settings %s: roots must be a non-empty list of absolute paths other than /' % path)
    if not isinstance(data.get('ensure_enabled', False), bool):
        raise SwarmError('settings %s: ensure_enabled must be true or false' % path)
    if data.get('delegate') is not None and not (isinstance(data['delegate'], str) and data['delegate'].startswith('/')):
        raise SwarmError('settings %s: delegate must be an absolute path' % path)
    return data


# ---- safe file reading ------------------------------------------------------------------------------------------------

def _read_fd(fd, cap, label):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise SwarmError('%s is not a regular file' % label)
    if info.st_size > cap:
        raise SwarmError('%s is %d bytes, over the %d-byte cap' % (label, info.st_size, cap))
    chunks, total = [], 0
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > cap:
            raise SwarmError('%s grew over the %d-byte cap while read' % (label, cap))
    return b''.join(chunks), info


_HOME = {'path': None}  # tests point check_parents at a temporary home here; else the password database's


def home_anchors():
    """The effective user's home folder as the password database spells it and as its real path (Silverblue /home and
    macOS /var are links), never $HOME, which the caller sets. A home of /, or one that is empty or relative (realpath
    would take it from the working folder), gives none: every folder is then the system's."""
    home = _HOME['path']
    if home is None:
        try:
            home = pwd.getpwuid(os.geteuid()).pw_dir
        except KeyError:
            raise SwarmError('uid %d has no entry in the password database: cannot tell its home folder' % os.geteuid())
    anchors = set()
    if not home.startswith('/'):
        return anchors
    for spelling in (home, os.path.realpath(home)):
        parts = [p for p in spelling.split('/') if p not in ('', '.')]
        if spelling.startswith('/') and parts and '..' not in parts:
            anchors.add('/' + '/'.join(parts))
    return anchors


def path_parts(path):
    """The components of path as the kernel walks them. A relative path and any .. are refused: a .. after a link climbs
    from the link's target, so no check on the path's text could tell where it leads. Callers open this very string, so
    it must be plain too: after a trailing /, // or . the kernel follows a link in the last component even under
    O_NOFOLLOW."""
    if not isinstance(path, str) or not path.startswith('/'):
        raise SwarmError('%s is not an absolute path' % (path,))
    if path == '/':
        return []
    parts = path[1:].split('/')
    if '..' in parts:
        raise SwarmError('%s has a .. component: name the folder without it' % path)
    if '' in parts or '.' in parts:
        raise SwarmError('%s is not a plain path (no //, . or trailing /)' % path)
    return parts


def plain_path(path):
    """A path typed on the command line, made plain once (relative ones from the working folder, a real path; //, . and
    a trailing / dropped) so the string checked is the string opened; .. is kept for path_parts to refuse."""
    if not path.startswith('/'):
        path = os.path.join(os.getcwd(), path)
    parts = path.split('/')
    if '..' in parts:
        return path
    return '/' + '/'.join(p for p in parts if p not in ('', '.'))


def check_system_folder(path, folder, seen):
    """folder, at or above home or outside it, followed through links: it and every folder of its real path must belong
    to root or this user, and none may be writable by group or others unless it has the sticky bit (/tmp). folder
    itself, a link or not, must belong to root or this user too: a link another user left in a sticky folder could point
    anywhere."""
    try:
        own = os.lstat(folder)
        info = os.stat(folder)
    except FileNotFoundError:
        raise Missing('%s: folder %s does not exist' % (path, folder))
    except OSError as exc:
        raise SwarmError('%s: %s: %s' % (path, folder, exc.strerror))
    if not stat.S_ISDIR(info.st_mode):
        raise SwarmError('%s: %s is not a folder' % (path, folder))
    if own.st_uid not in (0, os.geteuid()):
        raise SwarmError('%s: %s belongs to uid %d, neither root nor you' % (path, folder, own.st_uid))
    real = [p for p in os.path.realpath(folder).split('/') if p]
    for i in range(len(real) + 1):
        step = '/' + '/'.join(real[:i])
        if step in seen:
            continue
        try:
            info = os.lstat(step)
        except OSError as exc:
            raise SwarmError('%s: %s: %s' % (path, step, exc.strerror))
        if not stat.S_ISDIR(info.st_mode):
            raise SwarmError('%s: %s is not a folder' % (path, step))
        if info.st_uid not in (0, os.geteuid()):
            raise SwarmError('%s: folder %s on the way belongs to uid %d, neither root nor you' % (path, step, info.st_uid))
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise SwarmError('%s: folder %s on the way is writable by group or others' % (path, step))
        seen.add(step)


def check_parents(path, create=False):
    """Every folder above path, from /, walked as the kernel will walk path itself (callers open exactly this string;
    relative paths and .. are refused). Strictly below the home folder (either spelling, home_anchors) none may be a
    symbolic link, and each must be a folder of this user's that neither group nor others can write; with create a
    missing one is made 0700, each only after the one above it passed. The home folder, the folders above it and every
    folder of a path outside home are the system's (check_system_folder). Raises Missing for a missing folder, SwarmError
    for the rest."""
    parts = path_parts(path)
    anchors = home_anchors()
    seen = set()
    for i in range(len(parts)):  # '/', '/a', '/a/b', ... up to the parent of path
        folder = '/' + '/'.join(parts[:i])
        if not any(folder.startswith(anchor + '/') for anchor in anchors):
            check_system_folder(path, folder, seen)
            continue
        try:
            info = os.lstat(folder)
        except FileNotFoundError:
            if not create:
                raise Missing('%s: folder %s does not exist' % (path, folder))
            try:
                os.mkdir(folder, 0o700)
            except FileExistsError:
                pass
            info = os.lstat(folder)
        if stat.S_ISLNK(info.st_mode):
            raise SwarmError('%s passes through a symbolic link (%s)' % (path, folder))
        if not stat.S_ISDIR(info.st_mode):
            raise SwarmError('%s: %s is not a folder' % (path, folder))
        owned_private(info, 'folder %s on the way to %s' % (folder, path))


def owned_private(info, label):
    """A file or folder this user owns that neither group nor others can write, else SwarmError."""
    if info.st_uid != os.geteuid():
        raise SwarmError('%s is not yours' % label)
    if info.st_mode & 0o022:
        raise SwarmError('%s is writable by group or others (chmod go-w it)' % label)


def read_file_nofollow(path, cap):
    """The bytes of a file of this user's (settings, allowed signers, the applied pointer): no link, no pipe, not
    writable by group or others, at most cap bytes, reached through folders check_parents accepts."""
    check_parents(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SwarmError('%s is a symbolic link' % path)
        raise
    try:
        data, info = _read_fd(fd, cap, path)
        owned_private(info, 'file ' + path)
        return data
    finally:
        os.close(fd)


def open_dir_nofollow(path):
    check_parents(path)
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise (Missing if exc.errno == errno.ENOENT else SwarmError)('%s: %s' % (path, exc.strerror))
    if stat.S_ISLNK(info.st_mode):
        raise SwarmError('%s is a symbolic link' % path)
    if not stat.S_ISDIR(info.st_mode):
        raise SwarmError('%s is not a folder' % path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SwarmError('%s: %s' % (path, exc.strerror))
    try:
        owned_private(os.fstat(fd), 'folder ' + path)
    except SwarmError:
        os.close(fd)
        raise
    return fd


def read_in_dir(dirfd, rel, cap, label):
    """The bytes of rel (a relative path checked by prompt_path_error) below the open folder dirfd. No component may be a
    symbolic link, the file must be a regular file of this user's that neither group nor others can write, at most cap."""
    parts = rel.split('/')
    fds = []
    try:
        cur = dirfd
        for part in parts[:-1]:
            try:
                cur = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise SwarmError('%s: %s is a symbolic link or not a folder' % (label, part))
                raise SwarmError('%s: %s' % (label, exc.strerror))
            fds.append(cur)
            owned_private(os.fstat(cur), 'folder %s of %s' % (part, label))
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SwarmError('%s is a symbolic link' % label)
            raise (Missing if exc.errno == errno.ENOENT else SwarmError)('%s: %s' % (label, exc.strerror))
        fds.append(fd)
        data, info = _read_fd(fd, cap, label)
        owned_private(info, label)
        return data
    finally:
        for fd in reversed(fds):
            os.close(fd)


# ---- YAML -------------------------------------------------------------------------------------------------------------

class _Loader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        if key_node.tag == 'tag:yaml.org,2002:merge':
            raise SwarmError('line %d: merge keys (<<) are not allowed' % (key_node.start_mark.line + 1))
        key = loader.construct_object(key_node, deep=True)
        if not isinstance(key, str):
            raise SwarmError('line %d: every key must be a string' % (key_node.start_mark.line + 1))
        if key in result:
            raise SwarmError('line %d: duplicate key %s' % (key_node.start_mark.line + 1, key))
        result[key] = loader.construct_object(value_node, deep=True)
    return result


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def parse_yaml(data):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise SwarmError('%s is not UTF-8' % SPEC_FILE)
    depth = 0
    try:
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            line = token.start_mark.line + 1
            if isinstance(token, (yaml.BlockMappingStartToken, yaml.BlockSequenceStartToken,
                                  yaml.FlowMappingStartToken, yaml.FlowSequenceStartToken)):
                depth += 1
                if depth > MAX_DEPTH:
                    raise SwarmError('%s line %d: nested more than %d levels deep' % (SPEC_FILE, line, MAX_DEPTH))
            elif isinstance(token, (yaml.BlockEndToken, yaml.FlowMappingEndToken, yaml.FlowSequenceEndToken)):
                depth -= 1
            if isinstance(token, yaml.AnchorToken):
                raise SwarmError('%s line %d: anchors (&) are not allowed' % (SPEC_FILE, line))
            if isinstance(token, yaml.AliasToken):
                raise SwarmError('%s line %d: aliases (*) are not allowed (quote a cron expression that starts with *)'
                                 % (SPEC_FILE, line))
            if isinstance(token, yaml.TagToken):
                raise SwarmError('%s line %d: tags (!) are not allowed' % (SPEC_FILE, line))
            if isinstance(token, yaml.DirectiveToken):
                raise SwarmError('%s line %d: directives (%%) are not allowed' % (SPEC_FILE, line))
        docs = list(yaml.load_all(text, Loader=_Loader))  # noqa: S506 (a SafeLoader subclass)
    except yaml.YAMLError as exc:
        raise SwarmError('%s does not parse: %s' % (SPEC_FILE, str(exc).replace('\n', ' ')))
    except RecursionError:
        raise SwarmError('%s is nested too deeply to read' % SPEC_FILE)
    except ValueError as exc:  # an integer past Python's digit limit, a date out of range
        raise SwarmError('%s holds a value that cannot be read: %s' % (SPEC_FILE, str(exc)[:120]))
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise SwarmError('%s must hold exactly one mapping' % SPEC_FILE)
    return docs[0]


# ---- small checks -----------------------------------------------------------------------------------------------------

def duration(value):
    match = DURATION_RE.match(value) if isinstance(value, str) else None
    if not match:
        return None
    return int(match.group(1)) * {'s': 1, 'm': 60, 'h': 3600}[match.group(2)]


def cron_error(expr):
    """Why a cron expression is not 5-field vixie syntax (lists, ranges, steps, month and day names), or None. Syntax only:
    the schedule engine comes in a later phase."""
    if not isinstance(expr, str) or not expr.strip(' '):
        return 'must be a string'
    if re.search(r'[^\S ]', expr):
        return 'may hold no tab, newline or other whitespace than single spaces'
    expr = expr.strip(' ')
    if expr.startswith('@'):
        return None if expr in CRON_MACROS else 'only %s are supported' % ', '.join(CRON_MACROS)
    fields = expr.split(' ')
    if '' in fields:
        return 'fields must be separated by single spaces'
    if len(fields) != 5:
        return 'needs 5 fields (minute hour day-of-month month day-of-week), got %d' % len(fields)
    for text, (label, low, high, names) in zip(fields, CRON_FIELDS):
        for item in text.split(','):
            match = re.match(r'(\*|[0-9A-Za-z]{1,3}(?:-[0-9A-Za-z]{1,3})?)(?:/([0-9]{1,3}))?\Z', item)
            if not match:
                return '%s: %r is not a value, range or step' % (label, item)
            base, step = match.group(1), match.group(2)
            if step is not None and not 1 <= int(step) <= high:
                return '%s: step %s is out of range' % (label, step)
            if base == '*':
                continue
            if step is not None and '-' not in base:
                return '%s: a step needs * or a range (%r)' % (label, item)
            ends = []
            for end in base.split('-'):
                if end.isdigit():
                    ends.append(int(end))
                elif names and end.lower() in names:
                    ends.append(names.index(end.lower()) + (1 if names is MONTHS else 0))
                else:
                    return '%s: %r is not a number%s' % (label, end, ' or a name' if names else '')
                if not low <= ends[-1] <= high:
                    return '%s: %s is out of range %d-%d' % (label, end, low, high)
            if len(ends) == 2 and ends[0] > ends[1]:
                return '%s: range %s runs backwards' % (label, base)
    return None


# plan and validate print paths raw where the owner decides to sign, and a surrogate cannot be encoded for the digest. Refused by
# category (controls, formats such as bidi and zero-width marks and the tag characters, separators, surrogates), and the few
# characters of other categories that print as nothing
ODD_CHARS_RE = re.compile('[\u034f\u115f\u1160\u2800\u3164\uffa0\ufffc\ufe00-\ufe0f\U000e0100-\U000e01ef]')


def odd_char(text):
    return bool(ODD_CHARS_RE.search(text)) or any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in text)


def prompt_path_error(rel):
    if not isinstance(rel, str) or not rel:
        return 'must be a relative path'
    if rel.startswith('/') or rel.startswith('~'):
        return 'must be relative to the spec folder'
    if any(ord(c) < 32 or ord(c) == 127 for c in rel) or '\\' in rel or odd_char(rel):
        return 'has control characters, hidden or reordering marks, or a backslash'
    parts = rel.split('/')
    if any(part in ('', '.', '..') for part in parts):
        return 'must stay inside the spec folder (no empty, . or .. parts)'
    if fold(parts[0]) in (SPEC_FILE, SIG_FILE, META_FILE):
        return 'names a file of the spec itself (or a folder named like one)'
    return None


def fold(name):
    """A name as a case-insensitive file system (macOS) sees it: one Unicode form, one case."""
    return unicodedata.normalize('NFC', unicodedata.normalize('NFC', name).casefold())


def expand(path, home):
    if path == '~' or path.startswith('~/'):
        return home.rstrip('/') + path[1:]
    return path


def plain_dir_error(path):
    if not path.startswith('/'):
        return 'must be absolute or start with ~/'
    if posixpath.normpath(path) != path or path.startswith('//'):
        return 'must be a plain path (no ., .., // or trailing /)'
    if any(ord(c) < 32 or ord(c) == 127 for c in path) or odd_char(path):
        return 'has control characters or hidden or reordering marks'
    return None


def overlap(a, b):
    return a == b or a.startswith(b.rstrip('/') + '/') or b.startswith(a.rstrip('/') + '/')


def session_prefix(pair, directory):
    """agent-start's session name before --name: <harness>-<account>-<basename of --dir>-, other characters as _."""
    raw = ('%s-%s-%s-' % (pair.split('/')[0], pair.split('/')[1], posixpath.basename(directory))).encode('utf-8', 'replace')
    return re.sub(rb'[^A-Za-z0-9_-]', b'_', raw).decode('ascii')


# ---- the spec ---------------------------------------------------------------------------------------------------------

class Spec(object):
    """A spec folder read once: swarm.yml and every prompt it names, as bytes, with the digest over them all."""

    def __init__(self, path, data, files, signature):
        self.path = path
        self.data = data
        self.files = files
        self.signature = signature
        self.digest = digest(files)


def digest(files):
    """sha256 over every file (swarm.yml and each referenced prompt), sorted by name, each as name, length and bytes."""
    h = hashlib.sha256(DIGEST_TAG + b'\0')
    for name in sorted(files):
        body = files[name]
        h.update(name.encode('utf-8') + b'\0' + str(len(body)).encode('ascii') + b'\0' + body)
    return h.hexdigest()


def signed_message(hexdigest):
    return DIGEST_TAG + b' sha256:' + hexdigest.encode('ascii') + b'\n'


def prompt_refs(data):
    """Every well-formed prompt path any machine's schedules name, sorted (malformed ones are validate's to report)."""
    refs = set()
    machines = data.get('machines') if isinstance(data, dict) else None
    for machine in (machines.values() if isinstance(machines, dict) else ()):
        agents = machine.get('agents') if isinstance(machine, dict) else None
        for agent in (agents if isinstance(agents, list) else ()):
            if isinstance(agent, dict) and prompt_path_error(agent.get('prompt')) is None:
                refs.add(agent['prompt'])
            schedules = agent.get('schedules') if isinstance(agent, dict) else None
            for sched in (schedules if isinstance(schedules, list) else ()):
                prompts = sched.get('prompts') if isinstance(sched, dict) else None
                for rel in (prompts if isinstance(prompts, list) else ()):
                    if prompt_path_error(rel) is None:
                        refs.add(rel)
    return sorted(refs)


def load_spec(path, read_prompts=True):
    """Read the spec folder: swarm.yml (parsed), every referenced prompt and swarm.sig if present. Refuses links,
    non-regular files and files over the cap. Raises SwarmError for anything that stops reading."""
    dirfd = open_dir_nofollow(path)  # also refuses a folder that is not yours or that others can write
    try:
        raw = read_in_dir(dirfd, SPEC_FILE, MAX_FILE, posixpath.join(path, SPEC_FILE))
        data = parse_yaml(raw)
        files = {SPEC_FILE: raw}
        if read_prompts:
            for rel in prompt_refs(data):
                files[rel] = read_in_dir(dirfd, rel, MAX_FILE, posixpath.join(path, rel))
        try:
            signature = read_in_dir(dirfd, SIG_FILE, 16384, posixpath.join(path, SIG_FILE))
        except Missing:
            signature = None
        return Spec(path, data, files, signature)
    finally:
        os.close(dirfd)


# ---- validation -------------------------------------------------------------------------------------------------------

class Report(object):
    def __init__(self):
        self.errors = []
        self.warnings = []

    def error(self, where, message):
        self.errors.append('%s: %s' % (where, message))

    def warn(self, where, message):
        self.warnings.append('%s: %s' % (where, message))


def unknown_keys(report, where, obj, allowed):
    for key in obj:
        if key in CUT_KEYS:
            report.error(where, '%s is not in version 1: %s' % (key, CUT_KEYS[key]))
        elif key not in allowed:
            report.error(where, 'unknown key %s (allowed: %s)' % (key, ', '.join(allowed)))


def check_schedule(report, where, sched, agent_name, spec):
    if not isinstance(sched, dict):
        report.error(where, 'each schedule must be a mapping')
        return None
    unknown_keys(report, where, sched, SCHED_KEYS)
    sid = sched.get('id')
    if not isinstance(sid, str) or not SCHED_RE.match(sid):
        report.error(where, 'id must be lower-case letters, digits and - (starting with a letter or digit)')
        sid = None
    elif isinstance(agent_name, str) and len(agent_name) + len(sid) + 9 > NAME_BUDGET:
        report.error(where, 'agent name and schedule id are %d characters together; at most %d (agent-start --name '
                     'holds <agent>-<id>-<7-character stamp>)' % (len(agent_name) + len(sid), NAME_BUDGET - 9))
    why = cron_error(sched.get('cron'))
    if why:
        report.error(where, 'cron %s' % why)
    for key, default, allowed in (('pick', 'concat', ('concat',)), ('overlap', 'skip', ('skip',)),
                                  ('catchup', 'once', ('once', 'none'))):
        value = sched.get(key, default)
        if isinstance(value, str) and (key, value) in CUT_VALUES:
            report.error(where, CUT_VALUES[(key, value)])
        elif value not in allowed:
            report.error(where, '%s must be %s' % (key, ' or '.join(allowed)))
    for key, default, low, high in (('timeout', '30m', 60, 86400), ('catchup_window', '2h', 60, 86400)):
        seconds = duration(sched.get(key, default))
        if seconds is None or not low <= seconds <= high:
            report.error(where, '%s must be a duration such as 30m or 2h, from 1m to 24h' % key)
    prompts = sched.get('prompts')
    if not isinstance(prompts, list) or not prompts:
        report.error(where, 'prompts must be a non-empty list of files in the spec folder')
        prompts = []
    total = 0
    for i, rel in enumerate(prompts):
        why = prompt_path_error(rel)
        if why:
            report.error('%s.prompts[%d]' % (where, i), why)
        elif spec is not None and rel in spec.files:
            total += len(spec.files[rel]) + 2
    if spec is not None and total > MAX_FILE - HEADER_RESERVE:
        report.error(where, 'its prompts joined are %d bytes, over %d (agent-start takes %d, less room for the header)'
                     % (total, MAX_FILE - HEADER_RESERVE, MAX_FILE))
    return sid


def content_class(report, where, agent):
    """The agent's declared content class: `content` (open, internal or personal), or the old `group` (work is internal);
    one of the two, never both. None, with an error, when it is missing or wrong."""
    content, group = agent.get('content'), agent.get('group')
    if 'content' in agent and 'group' in agent:  # presence, so a null in one cannot hide the other
        report.error(where, 'declare content or the old group, not both')
        return None
    if 'content' not in agent and 'group' not in agent:
        report.error(where, 'content is required (open, internal or personal)')
        return None
    if 'content' in agent:
        if not isinstance(content, str) or content not in CONTENT_CLASSES:
            report.error(where, 'content must be one of %s (auto is not allowed: declare it)' % ', '.join(CONTENT_CLASSES))
            return None
        return content
    if group == 'auto':
        report.error(where, 'group auto is not allowed: declare content')
        return None
    if not isinstance(group, str) or group not in LEGACY_GROUPS:
        report.error(where, 'group must be work or personal (or declare content)')
        return None
    return LEGACY_GROUPS[group]


def check_content_pair(report, where, content, pair):
    """The pair rule, in one place: open runs on any account except a second person's, internal on work accounts only,
    personal on personal accounts only (a */personal2 pair takes only its own person's personal data)."""
    if pair.endswith('/personal2'):
        if content != 'personal':
            report.error(where, '%s takes only content personal (the second person\'s own data)' % pair)
    elif pair.endswith('/work'):
        if content == 'personal':
            report.error(where, '%s is a work account: content personal never runs on it' % pair)
    elif content == 'internal':
        report.error(where, '%s is a personal account: content internal (work data) runs only on a work account '
                     '(claude/work, codex/work)' % pair)


def check_agent(report, where, agent, home):
    """The agent's own fields; returns a normalized copy or None."""
    if not isinstance(agent, dict):
        report.error(where, 'each agent must be a mapping')
        return None
    unknown_keys(report, where, agent, AGENT_KEYS)
    out = {}
    name = agent.get('name')
    if not isinstance(name, str) or not NAME_RE.match(name):
        report.error(where, 'name must be 1-14 lower-case letters, digits and - (starting with a letter or digit)')
        name = None
    else:
        where = '%s (%s)' % (where, name)
    out['name'] = name
    pair = agent.get('pair')
    if pair not in KNOWN_PAIRS:
        report.error(where, 'pair must be one agent-start knows: %s' % ', '.join(KNOWN_PAIRS))
        pair = None
    out['pair'] = pair
    content = content_class(report, where, agent)
    out['content'] = content
    if pair and content:
        check_content_pair(report, where, content, pair)
    # agent-start's own name for the data class, derived: personal data is personal, everything else is work-side
    out['group'] = None if content is None else ('personal' if content == 'personal' else 'work')
    person = agent.get('person', 'owner')
    if person not in ('owner', 'partner'):
        report.error(where, 'person must be owner or partner')
    elif pair and pair.endswith('/personal2') and person != 'partner':
        report.error(where, '%s is the second person\'s account: set person: partner' % pair)
    elif pair and person == 'partner' and not pair.endswith('/personal2'):
        report.error(where, 'person: partner runs only on a */personal2 pair')
    out['person'] = person
    directory = agent.get('dir')
    if not isinstance(directory, str) or not directory:
        report.error(where, 'dir is required')
        directory = None
    else:
        directory = expand(directory, home)
        why = plain_dir_error(directory)
        if why:
            report.error(where, 'dir %s' % why)
            directory = None
    out['dir'] = directory
    mode = agent.get('mode', 'auto')
    harness = pair.split('/')[0] if pair else None
    if not isinstance(mode, str):
        report.error(where, 'mode must be a string')
    elif 'bypass' in mode.lower():
        report.error(where, 'mode bypass is never allowed for a swarm agent')
    elif harness and mode not in MODES[harness]:
        report.error(where, 'mode for %s must be %s in version 1 (a swarm session writes its result and must not wait '
                     'on a plan approval)' % (harness, ' or '.join(MODES[harness])))
    out['mode'] = mode
    posture = agent.get('posture', 'draft-only')
    if posture not in ('draft-only', 'no-post', 'normal'):
        report.error(where, 'posture must be draft-only, no-post or normal')
    elif posture != 'normal' and harness and harness != 'claude':
        report.error(where, 'posture %s runs only on claude pairs (its posture file is agent-start --settings, '
                     'which only claude takes): set posture: normal for a %s agent' % (posture, harness))
    out['posture'] = posture
    for key, default in (('memory', False), ('worktree', True)):
        value = agent.get(key, default)
        if not isinstance(value, bool):
            report.error(where, '%s must be true or false' % key)
        out[key] = value
    model = agent.get('model')
    if model is not None:
        if not isinstance(model, str) or not MODEL_RE.match(model):
            report.error(where, 'model may hold only letters, digits and . _ @ : [ ] -')
        elif harness and harness != 'claude':
            report.error(where, 'model is for claude pairs')
    out['model'] = model
    keepalive = agent.get('keepalive', False)
    if not isinstance(keepalive, bool):
        report.error(where, 'keepalive must be true or false')
        keepalive = False
    out['keepalive'] = keepalive
    for key in ('title', 'prompt'):
        if key in agent and not keepalive:
            report.error(where, '%s is for a standing agent (keepalive: true); a scheduled agent takes prompts in its '
                         'schedules' % key)
        elif keepalive and agent.get(key) is None:
            report.error(where, 'a standing agent needs a %s' % key)
    title = agent.get('title') if keepalive else None
    if keepalive and title is not None:
        why = title_error(title)
        if why:
            report.error(where, 'title %s' % why)
            title = None
    if title is not None and out.get('content') in CONTENT_CLASSES:
        why = title_error(launch_title({'title': title, 'content': out['content']}))
        if why:
            report.error(where, 'title %s once -%s is joined to it (content %s changes the handoff name)' % (why, out['content'],
                                                                                                     out['content']))
            title = None
    if title is not None and out.get('content') in (None, 'internal') and re.search(r'-(open|personal)\Z', title.rstrip(" .,&():'-_"), re.I):
        # such a title is started as it is, and an open or personal agent is started as its title with that suffix: the same handoff name
        report.error(where, 'title %s ends in -open or -personal, which is how open and personal agents are told apart in their handoff '
                            'name: pick another ending' % title[:60])
        title = None
    out['title'] = title
    prompt = agent.get('prompt') if keepalive else None
    if keepalive and prompt is not None:
        why = prompt_path_error(prompt)
        if why:
            report.error(where, 'prompt %s' % why)
            prompt = None
    out['prompt'] = prompt
    return out


OLD_LAUNCHER_HINT = (' (agent-start is older than its content-class change, agent-start #683: apply it on this machine '
                     'before signing or starting this spec)')


def launch_title(agent):
    """The title an agent is started with, which agent-handoff names its handoff file by (with the folder): the declared title for
    internal content, so every handoff that exists keeps its name, and the title with `-open` or `-personal` joined to its last
    word for the others. Changing an agent's content class is then a new identity: an internal handoff is never inherited by an
    agent that is open (and may run on a personal account), nor the reverse."""
    title = agent.get('title')
    if not isinstance(title, str) or agent.get('content') in (None, 'internal'):
        return title
    return '%s-%s' % (title.rstrip(" .,&():'-_"), agent['content'])  # trailing punctuation is no part of a title (agent-start)


def title_key(title):
    """What agent-start's title_taken compares titles by."""
    return ' '.join(title.casefold().split()).rstrip(" .,&():'-_")


def title_error(title):
    """agent-start --title's rules: one to four words, 1-60 characters, a limited alphabet, not a slug."""
    if not isinstance(title, str) or not TITLE_RE.match(title):
        return ('must be 1-60 characters of ASCII letters, digits, space and \' - _ . , & ( ) :, starting with a letter or '
                'digit')
    if title != title.rstrip() or len(title.split()) > 4 or '  ' in title:
        return 'must be at most 4 words, single-spaced, not ending in a space'
    if title.lower().startswith(('claude-', 'codex-', 'agy-')):
        return 'must be a readable name, not a session slug'
    return None


def validate(spec_data, spec, settings, level, machine=None):
    """Check the spec. level SYNTAX: the YAML alone (every machine); FILES: and the prompt files read into spec; HOST: and
    this machine (its entry, roots, folders, agent-start check). Returns (report, {machine: [agents]})."""
    report = Report()
    home = settings['home']
    data = spec_data
    unknown_keys(report, 'top level', data, TOP_KEYS)
    if type(data.get('version')) is not int or data.get('version') != 1:
        report.error('top level', 'version must be 1')
    if type(data.get('serial')) is not int or not 1 <= data.get('serial') <= SERIAL_MAX:
        report.error('top level', 'serial must be a positive whole number up to 2**63-1, raised with every change you '
                     'sign (apply refuses a lower one, so an old signed spec cannot be applied again)')
    names, kinds = {}, {}
    for rel in prompt_refs(data):
        parts = rel.split('/')
        for i in range(1, len(parts) + 1):
            name, kind = '/'.join(parts[:i]), 'file' if i == len(parts) else 'folder'
            other = names.setdefault(fold(name), name)
            if other != name:
                report.error('top level', 'prompt paths %s and %s differ only in case or Unicode form (one name on macOS)'
                             % (other, name))
                names[fold(name)] = name  # one error per pair
            if kinds.setdefault(fold(name), kind) != kind:
                report.error('top level', 'prompt path %s is used as both a file and a folder' % name)
                kinds[fold(name)] = 'both'
    machines = data.get('machines')
    if not isinstance(machines, dict) or not machines:
        report.error('top level', 'machines must be a mapping of machine ids (agent_swarm_machine) to their agents')
        machines = {}
    result = {}
    for mid, entry in machines.items():
        where = 'machines.%s' % mid
        if not isinstance(mid, str) or not MACHINE_RE.match(mid):
            report.error(where, 'machine id must be letters, digits and - (agent_swarm_machine)')
        if not isinstance(entry, dict):
            report.error(where, 'must be a mapping with agents:')
            continue
        unknown_keys(report, where, entry, MACHINE_KEYS)
        partner_dirs = []
        raw_partner = entry.get('partner_dirs', [])
        if not isinstance(raw_partner, list):
            report.error(where, 'partner_dirs must be a list of folders')
            raw_partner = []
        for i, d in enumerate(raw_partner):
            d2 = expand(d, home) if isinstance(d, str) else ''
            why = plain_dir_error(d2) if d2 else 'must be a folder'
            if why:
                report.error('%s.partner_dirs[%d]' % (where, i), why)
            else:
                partner_dirs.append(d2)
        agents = entry.get('agents')
        if not isinstance(agents, list):
            report.error(where, 'agents must be a list')
            agents = []
        seen, titles, sessions_named, checked = set(), set(), set(), []
        for i, agent in enumerate(agents):
            awhere = '%s.agents[%d]' % (where, i)
            out = check_agent(report, awhere, agent, home)
            if out is None:
                continue
            if out['name']:
                awhere = '%s (%s)' % (awhere, out['name'])
                if out['name'] in seen:
                    report.error(awhere, 'name %s is used twice on this machine' % out['name'])
                seen.add(out['name'])
            schedules = agent.get('schedules')
            if out['keepalive']:
                if 'schedules' in agent:
                    report.error(awhere, 'a standing agent (keepalive: true) has no schedules: ensure keeps it running')
                if out['memory'] is True:
                    report.error(awhere, 'memory is for scheduled agents in version 1: a standing agent has no memory folder')
                schedules = []
                if (isinstance(out.get('pair'), str) and out['pair'].count('/') == 1 and isinstance(out.get('dir'), str)
                        and out['name']):
                    if not posixpath.basename(out['dir']).isascii():
                        # agent-start's tr works per byte on Linux and per character in a UTF-8 locale on macOS
                        report.error(awhere, 'the folder name %s is not ASCII: a standing agent is found by its session '
                                     'name, which differs between systems for such names' % posixpath.basename(out['dir']))
                    resolved = session_prefix(out['pair'], out['dir']) + out['name']
                    if resolved in sessions_named:
                        report.error(awhere, 'session name %s is also the name of another standing agent here' % resolved)
                    sessions_named.add(resolved)
                if out['title']:
                    norm = title_key(launch_title(out))
                    if norm in titles:
                        report.error(awhere, 'title %s belongs to another agent on this machine' % out['title'])
                    titles.add(norm)
            elif not isinstance(schedules, list) or not schedules:
                report.error(awhere, 'schedules must be a non-empty list (a scheduled agent runs on its cron; set '
                             'keepalive: true for a standing agent)')
                schedules = []
            else:  # it would be signed and applied, and then silently never run
                report.warn(awhere, 'nothing starts a scheduled agent yet: give its work to a delegate-cron task')
            ids, out['schedules'] = set(), []
            for j, sched in enumerate(schedules):
                sid = check_schedule(report, '%s.schedules[%d]' % (awhere, j), sched, out['name'],
                                     spec if level >= FILES else None)
                if sid is not None:
                    if sid in ids:
                        report.error('%s.schedules[%d]' % (awhere, j), 'id %s is used twice for this agent' % sid)
                    ids.add(sid)
                if isinstance(sched, dict):
                    out['schedules'].append(sched)
            # the second person's agents work only in folders listed as hers; the owner's never touch them
            if out['dir'] and out['person'] == 'partner':
                if not any(out['dir'] == p or out['dir'].startswith(p + '/') for p in partner_dirs):
                    report.error(awhere, 'a partner agent\'s dir must be one of this machine\'s partner_dirs (or below one)')
            elif out['dir'] and out['person'] == 'owner':
                for p in partner_dirs:
                    if overlap(out['dir'], p):
                        report.error(awhere, 'dir %s overlaps the partner folder %s: the owner\'s agents stay out of it'
                                     % (out['dir'], p))
            checked.append((awhere, out))
        # a --no-worktree agent works in its dir itself: no other agent may share or nest with that folder
        for a in range(len(checked)):
            for b in range(a + 1, len(checked)):
                (wa, x), (wb, y) = checked[a], checked[b]
                if x['dir'] and y['dir'] and (x['worktree'] is False or y['worktree'] is False) and overlap(x['dir'], y['dir']):
                    report.error(wb, 'shares its folder with %s, and one of them works without a worktree' % wa)
        # result files are found by name: <session prefix><agent>-<id>-<stamp>; one fire's name may not begin another's
        stems = []
        for awhere, out in checked:
            if out['name'] and out['pair'] and out['dir']:
                for sched in out['schedules']:
                    if isinstance(sched.get('id'), str) and SCHED_RE.match(sched['id']):
                        stems.append((session_prefix(out['pair'], out['dir']) + '%s-%s-' % (out['name'], sched['id']),
                                      '%s/%s' % (out['name'], sched['id'])))
        for a in range(len(stems)):
            for b in range(a + 1, len(stems)):
                (sa, na), (sb, nb) = stems[a], stems[b]
                if sa.startswith(sb) or sb.startswith(sa):
                    report.error(where, 'schedules %s and %s would share result file names (same pair and folder name): '
                                 'rename one' % (na, nb))
        result[mid] = [out for _, out in checked]
    if level >= HOST:
        if machine not in machines:
            report.error('machines', 'this machine (%s, agent_swarm_machine) is not in the spec' % machine)
        elif report.errors:
            report.warn('machines', 'host checks skipped until the errors above are fixed')
        else:
            host_checks(report, result.get(machine, []), spec, settings)
    return report, result


def posture_path(settings, name):
    """The deployed file of a posture: they lie together, so settings.json names only the draft-only one."""
    if name == 'draft-only':
        return settings['posture_draft_only']
    return os.path.join(os.path.dirname(settings['posture_draft_only']), 'posture-%s.json' % name)


def posture_error(settings, names=None):
    """Why a deployed posture file is not the shipped one, or None."""
    for name in names or POSTURE_SHA256:
        path = posture_path(settings, name)
        if not names and name != 'draft-only' and not os.path.lexists(path):
            continue  # no agent asked for it, and agent-start refuses a start whose file is missing
        try:
            body = read_file_nofollow(path, 65536)
        except (OSError, SwarmError) as exc:
            return 'cannot read the %s posture file (%s)' % (name, exc)
        if hashlib.sha256(body).hexdigest() != POSTURE_SHA256[name]:
            return ('the %s posture file %s differs from the shipped one (edited after the chunk wrote it): '
                    'make apply CHUNK=agents_swarm NOSUDO=1' % (name, path))
    return None


def host_checks(report, agents, spec, settings, roster=None):
    """This machine's facts: roots, folders on disk and agent-start's own check of each agent."""
    used = [name for name in POSTURE_SHA256 if any(a['posture'] == name for a in agents)]
    if used:
        why = posture_error(settings, used)
        if why:
            report.error('posture', why)
    roots = []
    for root in settings['roots']:
        try:
            if stat.S_ISLNK(os.lstat(root).st_mode):
                report.error('roots', '%s is a symbolic link (agent_swarm_roots)' % root)
                continue
        except OSError:
            report.warn('roots', '%s does not exist' % root)
            continue
        real = os.path.realpath(root)
        if real != root.rstrip('/'):
            report.error('roots', '%s passes through a symbolic link (agent_swarm_roots)' % root)
            continue
        roots.append(real)
    guarded = [settings['spec_dir'], settings['state_dir']]
    for agent in agents:
        where = 'agent %s' % agent['name']
        d = agent['dir']
        if not d:
            continue
        try:
            info = os.lstat(d)
        except OSError:
            report.error(where, 'dir %s does not exist' % d)
            continue
        if stat.S_ISLNK(info.st_mode) or os.path.realpath(d) != d:
            report.error(where, 'dir %s is or passes through a symbolic link' % d)
            continue
        if not stat.S_ISDIR(info.st_mode):
            report.error(where, 'dir %s is not a folder' % d)
            continue
        if not any(d.startswith(r + '/') for r in roots):
            report.error(where, 'dir %s is not strictly below a root (agent_swarm_roots: %s)'
                         % (d, ', '.join(settings['roots'])))
            continue
        if any(overlap(d, g) for g in guarded):
            report.error(where, 'dir %s overlaps the swarm\'s own spec or state folder' % d)
            continue
        # agent-start falls back to working in d itself outside Git. Only overlapping assignments need a worktree.
        if any(other is not agent and overlap(d, other['dir']) for other in roster or agents):
            try:
                git = subprocess.run(['git', '-C', d, 'rev-parse', '--show-toplevel', '--show-prefix'],
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError) as exc:
                report.error(where, 'cannot check for a worktree: %s' % exc)
                continue
            if git.returncode or not git.stdout.partition(b'\n')[0]:
                report.error(where, 'shared folder %s has no Git worktree: agent-start would work directly in it' % d)
                continue
        agent_start_check(report, where, agent, spec, settings)


def session_flags(agent, settings):
    """The agent-start flags that follow from the agent's own settings: the same for the check and the real start."""
    flags = []
    if agent['worktree'] is False:
        flags.append('--no-worktree')
    if agent['model']:
        flags += ['--model', agent['model']]
    if agent['posture'] != 'normal':
        flags += ['--settings', posture_path(settings, agent['posture'])]
    return flags


def agent_start_check(report, where, agent, spec, settings):
    """agent-start check with the arguments a fire would pass: pair, content, folder, mode, name budget, worktree, model."""
    if agent.get('keepalive'):
        name, prompts = agent['name'], [agent['prompt']] if agent.get('prompt') else []
    else:
        sched = max(agent['schedules'], key=lambda s: len(s.get('id') or ''), default=None)
        if sched is None:
            return
        name = '%s-%s-%s' % (agent['name'], sched.get('id'), 'z' * 7)
        prompts = [p for p in sched.get('prompts') or [] if isinstance(p, str) and prompt_path_error(p) is None]
    if not prompts or not agent['pair'] or agent['content'] not in CONTENT_CLASSES:
        return
    argv = [settings['agent_start'], 'check', '--pair', agent['pair'], '--content', agent['content'], '--dir', agent['dir'],
            '--name', name, '--prompt-file', posixpath.join(spec.path, prompts[0]), '--mode', agent['mode'],
            '--via', 'swarm']
    if agent.get('title'):
        argv += ['--title', launch_title(agent)]
    argv += session_flags(agent, settings)
    try:
        run = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        report.error(where, 'agent-start check could not run: %s' % exc)
        return
    if run.returncode != 0:
        why = (run.stderr.strip().splitlines() or run.stdout.strip().splitlines() or ['no message'])[-1][:300]
        old = re.search(r'(unrecogni[sz]ed|unknown)\b[^\n]*--content', run.stderr + run.stdout, re.I)  # an older launcher, not a refusal that names the flag
        report.error(where, 'agent-start check refused (exit %d): %s%s' % (run.returncode, why, OLD_LAUNCHER_HINT if old else ''))
        return
    lines = [line for line in run.stdout.splitlines() if line.startswith('ok ')]
    if len(lines) != 1:
        report.error(where, 'agent-start check printed no ok line')
        return
    facts = dict(tok.split('=', 1) for tok in lines[0].split()[1:] if '=' in tok)
    if 'content' not in facts:  # an older agent-start accepts the flag and says nothing of it
        report.error(where, 'agent-start check did not report the content class%s' % OLD_LAUNCHER_HINT)
        return
    for key in ('pair', 'content', 'mode'):
        if facts.get(key) != agent[key]:
            report.error(where, 'agent-start check resolved %s=%s, the spec says %s' % (key, facts.get(key), agent[key]))
    if facts.get('guessed') == '1':
        if agent['person'] == 'partner':
            report.error(where, 'agent-start check could not confirm the folder as personal data (guessed=1): a partner '
                         'agent needs a folder data-group confirms')
        else:
            report.warn(where, 'only the machine\'s profile says this folder is personal (guessed=1)')
    if facts.get('trust') not in ('trusted', 'untrusted'):  # untrusted and not refused: run grants the folder for the session
        report.warn(where, 'folder trust is %s: a fire may be refused until the folder is trusted' % facts.get('trust'))


# ---- signatures -------------------------------------------------------------------------------------------------------

def allowed_signers_lines(path):
    """The pinned signer lines, each `agent-swarm namespaces="agent-swarm" TYPE KEY [comment]` with TYPE a touch key type
    and no other option (no-touch-required in particular). Anything else fails closed."""
    try:
        text = read_file_nofollow(path, 65536).decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise SwarmError('cannot read the allowed signers %s (%s)' % (path, exc))
    lines = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        parts = line.split()
        if len(parts) < 4 or parts[0] != NAMESPACE or parts[1] != 'namespaces="%s"' % NAMESPACE:
            raise SwarmError('%s line %d: not a pinned agent-swarm signer line' % (path, number))
        if parts[2] not in ALLOWED_KEY_TYPES:
            raise SwarmError('%s line %d: key type %s is not a touch key (%s)'
                             % (path, number, parts[2], ', '.join(ALLOWED_KEY_TYPES)))
        if not re.match(r'AAAA[A-Za-z0-9+/]+={0,3}\Z', parts[3]):
            raise SwarmError('%s line %d: the key is not base64' % (path, number))
        lines.append(line)
    if not lines:
        raise SwarmError('no signer is pinned (agent_swarm_allowed_signers is empty)')
    return lines


SSH_KEYGEN_PATHS = ('/usr/bin/ssh-keygen', '/bin/ssh-keygen')  # the same choice as delegate-cron.py: both signatures use one tool
SSH_KEYGEN_SIGN_EXTRA = ('/opt/homebrew/bin/ssh-keygen', '/usr/local/bin/ssh-keygen')
TRUSTED_UIDS = (0,)


def trusted_ssh_keygen(sign=False):
    """The absolute path of a system ssh-keygen (never one found through PATH, which the caller's environment decides): a
    regular executable owned by root, or for signing also by the user, that no group or other can write. On macOS signing
    prefers a package manager's copy, since Apple's cannot use a security key. Keep in step with delegate-cron.py."""
    allowed = TRUSTED_UIDS + ((os.getuid(),) if sign else ())
    paths = SSH_KEYGEN_PATHS + (SSH_KEYGEN_SIGN_EXTRA if sign else ())
    if sign and sys.platform == 'darwin':
        paths = SSH_KEYGEN_SIGN_EXTRA + SSH_KEYGEN_PATHS
    for path in paths:
        try:
            info = os.stat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_uid in allowed and not info.st_mode & 0o022 and os.access(path, os.X_OK):
            return path
    raise SwarmError('no trusted ssh-keygen (a system copy owned by root, not writable by others: %s)'
                     % ', '.join(SSH_KEYGEN_PATHS + (SSH_KEYGEN_SIGN_EXTRA if sign else ())))


def verify_signature(spec, settings):
    """'ok', or raises SwarmError: the spec's swarm.sig must be a signature by a pinned touch key over its digest."""
    if spec.signature is None:
        raise SwarmError('%s has no %s: sign it (agent-swarm sign --key KEY)' % (spec.path, SIG_FILE))
    lines = allowed_signers_lines(settings['allowed_signers'])
    with tempfile.TemporaryDirectory(prefix='agent-swarm-') as tmp:
        signers = os.path.join(tmp, 'allowed_signers')
        sig = os.path.join(tmp, 'swarm.sig')
        for target, body in ((signers, ('\n'.join(lines) + '\n').encode('utf-8')), (sig, spec.signature)):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(body)
        try:
            run = subprocess.run([trusted_ssh_keygen(), '-Y', 'verify', '-f', signers, '-I', NAMESPACE, '-n', NAMESPACE,
                                  '-s', sig], input=signed_message(spec.digest), capture_output=True, timeout=30,
                                 env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})  # as delegate-cron's verify: no caller variable
        except (OSError, subprocess.SubprocessError) as exc:
            raise SwarmError('ssh-keygen -Y verify could not run: %s' % exc)
    if run.returncode != 0:
        why = (run.stderr.decode('utf-8', 'replace').strip().splitlines() or ['no reason given'])[-1][:200]
        raise SwarmError('the signature does not match this spec by a pinned key: %s' % why)
    touch_error = signature_touch_error(spec.signature)
    if touch_error:
        raise SwarmError('the signature was not made with a touch: %s (sign again and touch the key)' % touch_error)
    return 'ok'


def _sshsig_fields(blob, count):
    """count SSH strings (uint32 length, bytes) from blob, and what is left."""
    out = []
    for _ in range(count):
        if len(blob) < 4:
            raise ValueError('truncated')
        size = struct.unpack('>I', blob[:4])[0]
        if len(blob) < 4 + size:
            raise ValueError('truncated')
        out.append(blob[4:4 + size])
        blob = blob[4 + size:]
    return out, blob


def signature_touch_error(armored):
    """None when the SSHSIG holds a touch key's signature with the user-presence flag set, else why not.
    ssh-keygen -Y verify accepts a security key signature made without a touch (flags 0) whatever the allowed signers
    line says, so the flag is read here (PROTOCOL.sshsig, PROTOCOL.u2f)."""
    try:
        text = armored.decode('ascii').strip().splitlines()
        if not text or text[0] != '-----BEGIN SSH SIGNATURE-----' or text[-1] != '-----END SSH SIGNATURE-----':
            return 'not an SSH signature'
        blob = base64.b64decode(''.join(text[1:-1]), validate=True)
        if blob[:6] != b'SSHSIG' or struct.unpack('>I', blob[6:10])[0] != 1:
            return 'not an SSHSIG version 1 signature'
        (pub, ns, _reserved, _hash, sigblob), rest = _sshsig_fields(blob[10:], 5)
        if rest or ns != NAMESPACE.encode('ascii'):
            return 'not an agent-swarm signature'
        (key_type,), _ = _sshsig_fields(pub, 1)
        (sig_type, _sig), tail = _sshsig_fields(sigblob, 2)
    except (ValueError, UnicodeDecodeError, struct.error) as exc:
        return 'unreadable signature (%s)' % exc
    key_type = key_type.decode('ascii', 'replace')
    if key_type not in ALLOWED_KEY_TYPES or sig_type.decode('ascii', 'replace') != key_type:
        return 'key type %s is not a touch key' % key_type
    if key_type == SK_TYPE:
        if len(tail) != 5:
            return 'the security key fields are missing'
        if not tail[0] & SK_USER_PRESENT:
            return 'the key reported no user presence'
    return None


def signature_state(spec, settings):
    if spec.signature is None:
        return 'missing', None
    try:
        verify_signature(spec, settings)
        return 'ok', None
    except SwarmError as exc:
        return 'bad', str(exc)


# ---- applied snapshots ------------------------------------------------------------------------------------------------

def private_dir(path):
    """A 0700 folder of this user's at path; every folder above it is checked (check_parents) before any is made."""
    check_parents(path, create=True)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SwarmError('%s is not a folder (or is a symbolic link): %s' % (path, exc.strerror))
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise SwarmError('%s is not yours' % path)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return path


def write_new(dirfd, name, body, mode=0o600):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dirfd)
    try:
        view = memoryview(body)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


def write_snapshot(stage, spec, meta):
    dirfd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for rel in sorted(spec.files):
            parts = rel.split('/')
            cur, opened = dirfd, []
            try:
                for part in parts[:-1]:
                    try:
                        os.mkdir(part, 0o700, dir_fd=cur)
                    except FileExistsError:
                        pass
                    cur = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
                    opened.append(cur)
                write_new(cur, parts[-1], spec.files[rel])
            finally:
                for fd in reversed(opened):
                    os.close(fd)
        write_new(dirfd, SIG_FILE, spec.signature)
        write_new(dirfd, META_FILE, (json.dumps(meta, sort_keys=True) + '\n').encode('utf-8'))
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


def state_paths(settings):
    state = settings['state_dir']
    return state, os.path.join(state, 'applied'), os.path.join(state, 'applied', 'current')


def read_current(settings):
    """The current snapshot's folder name in applied/ (<digest>-<time ns>-<pid>), or None."""
    _, applied, current = state_paths(settings)
    try:
        text = read_file_nofollow(current, 128).decode('ascii').strip()
    except (FileNotFoundError, Missing):
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise SwarmError('cannot read %s (%s)' % (current, exc))
    if not SNAP_RE.match(text):
        raise SwarmError('%s does not name a snapshot' % current)
    return text


def replace_file(folder, name, text, mode=0o600):
    """folder/name holds text: a new file renamed over the old one, so a reader sees one or the other."""
    tmp = os.path.join(folder, '.%s-%d-%d' % (name, os.getpid(), time.monotonic_ns()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        try:
            data = text.encode('ascii')
            while data:
                written = os.write(fd, data)
                if written <= 0:
                    raise OSError(errno.EIO, 'a write made no progress')
                data = data[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, os.path.join(folder, name))
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise
    dirfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


def switch_current(applied, name):
    """Point applied/current at the snapshot folder name in one rename."""
    replace_file(applied, 'current', name + '\n')


FLOOR_FIX = ('fix it to "<serial> <digest>" of the newest spec applied here. Removing it takes the floor from the kept '
             'snapshots that still verify; after a key is unpinned or old snapshots are pruned the file is the only '
             'record, and an older serial could apply again')


def read_floor_file(settings):
    """(serial, digest) from the state folder's floor file, None when there is none; SwarmError when it is damaged."""
    path = os.path.join(settings['state_dir'], FLOOR_FILE)
    try:
        text = read_file_nofollow(path, 256).decode('ascii')
    except (FileNotFoundError, Missing):
        return None
    except (OSError, UnicodeDecodeError, SwarmError) as exc:
        raise SwarmError('cannot read the serial floor %s (%s): %s' % (path, exc, FLOOR_FIX))
    match = FLOOR_RE.match(text)
    if not match or int(match.group(1)) > SERIAL_MAX:
        raise SwarmError('the serial floor %s does not hold "<serial> <digest>": %s' % (path, FLOOR_FIX))
    return int(match.group(1)), match.group(2)


def snapshot_names(settings):
    """The snapshot folders in applied/, oldest first."""
    _, applied, _ = state_paths(settings)
    try:
        fd = open_dir_nofollow(applied)
    except Missing:
        return []
    try:
        with os.scandir(fd) as entries:
            names = [e.name for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError as exc:
        raise SwarmError('cannot list %s: %s' % (applied, exc.strerror))
    finally:
        os.close(fd)
    found = [(SNAP_RE.match(n), n) for n in names]
    return [n for m, n in sorted(found, key=lambda x: (int(x[0].group(2)), x[1]) if x[0] else (0, '')) if m]


def serial_floor(settings):
    """(serial, digest) of the highest serial applied here, (0, None) when nothing was: the floor file's, or a kept
    snapshot's that still verifies when that is higher. A pointer rewritten or removed by hand does not lower it."""
    best = read_floor_file(settings) or (0, None)
    for name in snapshot_names(settings):
        try:
            serial = serial_of(load_verified_applied(settings, name))
        except SwarmError:
            continue
        if serial is not None and serial > best[0]:
            best = (serial, name[:64])
    return best


def pointer_missing(floor):
    return ('the active pointer applied/current is missing though serial %d was applied here: apply again with a serial '
            'above %d or the same signed spec (digest %s)' % (floor[0], floor[0], (floor[1] or '-')[:12]))


def floor_error(serial, hexdigest, floor):
    """Why a spec with serial and digest may not be applied over floor (serial, digest), or None."""
    if serial is None:
        return 'it has no serial'
    if serial > floor[0] or (serial == floor[0] and hexdigest == floor[1]):
        return None
    return ('serial %d is not above serial %d, the highest applied here (an older spec, or another one signed with the '
            'same serial): raise serial above %d and sign again' % (serial, floor[0], floor[0]))


def write_floor(settings, serial, hexdigest):
    """Raise the floor file to serial (never lower it)."""
    old = read_floor_file(settings)
    if old is None or serial > old[0]:
        replace_file(settings['state_dir'], FLOOR_FILE, '%d %s\n' % (serial, hexdigest))


def prune_snapshots(settings, keep):
    """Remove all but the newest KEEP_OLD snapshot folders besides keep (the current one)."""
    _, applied, _ = state_paths(settings)
    old = [n for n in snapshot_names(settings) if n != keep]
    for name in old[:max(0, len(old) - KEEP_OLD)]:
        try:
            remove_tree(os.path.join(applied, name))
        except OSError as exc:
            say('warning: could not remove the old snapshot %s: %s' % (name, exc), sys.stderr)


class Lock(object):
    def __init__(self, path):
        self.path = path
        self.fd = None

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        except OSError as exc:
            raise SwarmError('cannot open the lock %s: %s' % (self.path, exc.strerror))
        if not stat.S_ISREG(os.fstat(self.fd).st_mode):
            os.close(self.fd)
            raise SwarmError('the lock %s is not a plain file' % self.path)
        end = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() > end:
                    os.close(self.fd)
                    raise SwarmError('another agent-swarm apply holds %s' % self.path)
                time.sleep(0.1)

    def __exit__(self, *exc):
        os.close(self.fd)


def load_applied(settings, name):
    """The snapshot in applied/name, its files checked against the digest its name holds."""
    _, applied, _ = state_paths(settings)
    spec = load_spec(os.path.join(applied, name))
    if spec.digest != name[:64]:
        raise SwarmError('the applied snapshot %s no longer matches its digest (changed on disk)' % name[:12])
    return spec


def load_verified_applied(settings, name):
    """The applied snapshot, its digest and its signature checked again (a same-user process can rewrite it)."""
    spec = load_applied(settings, name)
    try:
        verify_signature(spec, settings)
    except SwarmError as exc:
        raise SwarmError('the applied snapshot %s: %s' % (name[:12], exc))
    return spec


def load_current(settings, current):
    """The current snapshot, verified and not below the serial floor (a pointer moved back to an older one)."""
    spec = load_verified_applied(settings, current)
    why = floor_error(serial_of(spec), current[:64], serial_floor(settings))
    if why:
        raise SwarmError('the applied snapshot %s is older than one applied here before (%s): the pointer was moved '
                         'back; apply the newest signed spec' % (current[:12], why))
    return spec


def serial_of(spec):
    value = spec.data.get('serial') if isinstance(spec.data, dict) else None
    return value if type(value) is int and 1 <= value <= SERIAL_MAX else None


def discard_snapshot(settings, name):
    """Take back a snapshot that current never came to name (the switch failed): renamed out of the snapshot names
    first, so the floor never counts it even when the removal fails."""
    _, applied, _ = state_paths(settings)
    aside = os.path.join(applied, '.failed-' + name)
    try:
        os.rename(os.path.join(applied, name), aside)
        remove_tree(aside)
    except OSError as exc:
        say('warning: could not remove the snapshot %s that was never switched to: %s' % (name[:12], exc), sys.stderr)


# ---- commands ---------------------------------------------------------------------------------------------------------

def print_report(report, ok_line):
    for line in report.warnings:
        say('warning: ' + line, sys.stderr)
    for line in report.errors:
        say('error: ' + line, sys.stderr)
    if report.errors:
        say('invalid: %d error(s)' % len(report.errors), sys.stderr)
        return 1
    say(ok_line)
    return 0


def cmd_validate(args, settings):
    path = args.spec or settings['spec_dir']
    if args.syntax_only:
        dirfd = open_dir_nofollow(path)
        try:
            data = parse_yaml(read_in_dir(dirfd, SPEC_FILE, MAX_FILE, posixpath.join(path, SPEC_FILE)))
        finally:
            os.close(dirfd)
        report, _ = validate(data, None, settings, SYNTAX)
        return print_report(report, 'ok syntax (every machine; no files or host checks)')
    spec = load_spec(path)
    report, _ = validate(spec.data, spec, settings, HOST, settings['machine'])
    return print_report(report, 'ok machine=%s digest=%s' % (settings['machine'], spec.digest))


def describe(agent):
    keys = ('pair', 'content', 'dir', 'mode', 'posture', 'memory', 'person', 'worktree', 'model', 'keepalive', 'title')
    return dict((k, agent.get(k)) for k in keys)


def sched_view(sched, spec):
    view = dict((k, sched.get(k)) for k in SCHED_KEYS if k != 'prompts')
    view['prompts'] = [(p, hashlib.sha256(spec.files.get(p, b'')).hexdigest()[:12]) for p in sched.get('prompts') or []]
    return view


def prompt_view(agent, spec):
    rel = agent.get('prompt')
    return (rel, hashlib.sha256(spec.files.get(rel, b'')).hexdigest()) if rel and spec is not None else None


def plan_lines(new, new_spec, old, old_spec):
    """What applying new over old changes for this machine: one line per agent and schedule, no prompt text."""
    lines = []
    old_by = dict((a['name'], a) for a in old)
    new_by = dict((a['name'], a) for a in new)
    for name in sorted(set(old_by) | set(new_by)):
        a, b = old_by.get(name), new_by.get(name)
        if a is None:
            lines.append('+ agent %s (%s, content %s, %s, posture %s, %s)'
                         % (name, b['pair'], b['content'], b['dir'], b['posture'],
                            'standing, title "%s", session %s, prompt %s, worktree %s, model %s' % (
                                launch_title(b), session_prefix(b['pair'], b['dir']) + name, b['prompt'], b['worktree'],
                                b['model'] or 'default')
                            if b.get('keepalive') else '%d schedule(s)' % len(b['schedules'])))
            for s in b['schedules']:
                lines.append('+   schedule %s/%s cron "%s" prompts %s' % (name, s.get('id'), s.get('cron'),
                                                                        ', '.join(s.get('prompts') or [])))
            continue
        if b is None:
            lines.append('- agent %s' % name)
            continue
        da, db = describe(a), describe(b)
        for key in sorted(da):
            if da[key] != db[key]:
                lines.append('~ agent %s %s: %s -> %s' % (name, key, da[key], db[key]))
        if prompt_view(a, old_spec) != prompt_view(b, new_spec):
            lines.append('~ agent %s prompt changed (name or content)' % name)
        sa = dict((s.get('id'), s) for s in a['schedules'])
        sb = dict((s.get('id'), s) for s in b['schedules'])
        for sid in sorted(set(sa) | set(sb), key=str):
            if sid not in sa:
                lines.append('+   schedule %s/%s cron "%s"' % (name, sid, sb[sid].get('cron')))
            elif sid not in sb:
                lines.append('-   schedule %s/%s' % (name, sid))
            else:
                va, vb = sched_view(sa[sid], old_spec), sched_view(sb[sid], new_spec)
                for key in sorted(va):
                    if va[key] != vb[key]:
                        if key == 'prompts':
                            lines.append('~   schedule %s/%s prompts changed (names or content)' % (name, sid))
                        else:
                            lines.append('~   schedule %s/%s %s: %s -> %s' % (name, sid, key, va[key], vb[key]))
    return lines


_ARTIFACTS = {'module': None}


def artifacts_module():
    """agent_artifacts.py, installed next to this script and checked like it: a plain file only its owner can write."""
    if _ARTIFACTS['module'] is None:
        path = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'agent_artifacts.py')
        try:
            info = os.lstat(path)
        except OSError:
            raise SwarmError('agent_artifacts.py is not installed next to the script')
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in (os.geteuid(), 0) or info.st_mode & 0o022:
            raise SwarmError('agent_artifacts.py is not a plain file of yours that only you can write')
        spec = importlib.util.spec_from_file_location('agent_artifacts', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _ARTIFACTS['module'] = module
    return _ARTIFACTS['module']


def personal_confirmed(settings, directory):
    """True when delegate knows the folder is personal, not merely guesses it from the profile. A delegate that no longer
    judges folders says `personal` for every one, with a notice on stderr: that confirms nothing."""
    if not settings.get('delegate'):
        return False
    try:
        run = subprocess.run([settings['delegate'], 'group', '--strict', '--dir', directory], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=60)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False
    return run.returncode == 0 and run.stdout.strip() == 'personal' and not run.stderr.strip()


def artifacts_args(settings, agent):
    """(base, kind, name, class, account, drive_root) of an agent's artifacts folder, by what the spec declares."""
    cls, account = 'work', None
    if agent['content'] == 'personal':
        cls = 'partner' if agent['person'] == 'partner' else 'personal'
        if cls == 'personal' and settings.get('artifacts_account') and personal_confirmed(settings, agent['dir']):
            account = settings['artifacts_account']
    # an open agent never shares a folder with an internal agent of the same name: its own base, never on the drive
    base = os.path.join(settings['state_dir'], 'agents-open' if agent['content'] == 'open' else 'agents')
    return (base, 'agents', agent['name'], cls, account, settings.get('drive_root'))


def artifacts_folder(settings, agent):
    """The agent's kept folder, made if missing; None, with a warning, when it gets none."""
    try:
        art = artifacts_module()
        args = artifacts_args(settings, agent)
        why = art.settings_error(settings.get('artifacts_account'), settings.get('drive_root'))
        if why:
            raise SwarmError(why)
        private_dir(args[0])
        kept, _, note = art.folders(*args)
    except Exception as exc:  # no folder never stops an apply or a start
        say('warning: agent %s gets no artifacts folder: %s' % (agent['name'], exc), sys.stderr)
        return None
    if note:
        say('warning: ' + note, sys.stderr)
    return kept


def standing_prompt(settings, agent, body):
    """(path, '') of the prompt file a standing agent starts with, or (None, why). `body` is the prompt as the verified
    snapshot held it, read once with the digest and signature check; the launcher gets a private copy of exactly those bytes
    (plus the block naming the artifacts folder), never the snapshot's pathname, so a change on disk after the check cannot
    reach the agent. With no artifacts folder the copy is the verified bytes alone."""
    kept = artifacts_folder(settings, agent)
    block = b''
    if kept:
        try:
            block = artifacts_module().standing_block(kept).encode('utf-8', 'surrogateescape')
        except Exception as exc:
            say('warning: agent %s starts without its artifacts block: %s' % (agent['name'], exc), sys.stderr)
    try:
        return _write_standing_prompt(settings, agent, body + block), ''
    except OSError as exc:  # a write that failed is a failed start: no second try that could launch with other bytes
        return None, 'could not write the prompt copy: %s' % exc
    except SwarmError as exc:  # only "no room for the block" falls back to the verified bytes alone
        if not block:
            return None, 'could not write the prompt copy: %s' % exc
        say('warning: agent %s starts without its artifacts block: %s' % (agent['name'], exc), sys.stderr)
    try:
        return _write_standing_prompt(settings, agent, body), ''
    except (OSError, SwarmError) as exc:
        return None, 'could not write the prompt copy: %s' % exc


def _write_standing_prompt(settings, agent, body):
    if len(body) > MAX_FILE:
        raise SwarmError('the prompt has no room left for it (agent-start takes %d bytes)' % MAX_FILE)
    folder = private_dir(os.path.join(settings['state_dir'], 'prompts'))
    name = '%s.md' % agent['name']
    tmp = '.%s-%d' % (name, os.getpid())
    dirfd = open_dir_nofollow(folder)
    try:
        if os.path.lexists(os.path.join(folder, tmp)):
            os.unlink(tmp, dir_fd=dirfd)
        write_new(dirfd, tmp, body)
        os.replace(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
    finally:
        os.close(dirfd)
    return os.path.join(folder, name)


def artifacts_lines(settings, agents):
    """One `plan` line per agent: where its artifacts are kept."""
    lines = []
    for agent in sorted(agents, key=lambda a: a['name']):
        try:
            args = artifacts_args(settings, agent)
            where = artifacts_module().planned(*args)
        except Exception as exc:
            where = 'no folder: %s' % exc
        else:
            where += ' (backed up)' if args[4] and args[3] == 'personal' else ' (this machine only)'
        lines.append('artifacts %s: %s' % (agent['name'], where))
    return lines


def cmd_plan(args, settings):
    path = args.spec or settings['spec_dir']
    spec = load_spec(path)
    report, result = validate(spec.data, spec, settings, FILES)
    machine = settings['machine']
    if machine not in result:
        report.error('machines', 'no agents for this machine (%s): plan shows one machine' % machine)
    if report.errors:
        return print_report(report, '')
    for line in report.warnings:
        say('warning: ' + line, sys.stderr)
    old, old_spec, applied_note, code = [], None, 'nothing applied yet', 0
    try:
        current = read_current(settings)
    except SwarmError as exc:  # apply replaces a pointer it cannot read: so does plan, and --require-apply does not refuse it
        say('warning: %s: apply replaces it' % exc, sys.stderr)
        current, code = None, 1
    try:
        floor = serial_floor(settings)
        why = floor_error(serial_of(spec), spec.digest, floor)
    except SwarmError as exc:  # a damaged floor file fails plan as it fails status
        floor, why, code = None, None, 1
        say('error: %s' % exc, sys.stderr)
    if why:
        say('warning: apply will refuse this spec: %s' % why, sys.stderr)
        if args.require_apply:
            return 1
    elif args.require_apply and floor is None:  # the floor could not be read: no verdict, so no "apply would accept"
        return 1
    if not current and floor and floor[0] > 0:
        code, applied_note = 1, 'the active pointer is missing: showing everything as new'
        say('error: %s' % pointer_missing(floor), sys.stderr)
    if current:
        try:
            old_spec = load_current(settings, current)
            _, old_result = validate(old_spec.data, old_spec, settings, FILES)
            old = old_result.get(machine, [])
            applied_note = 'applied %s serial %s' % (current[:12], serial_of(old_spec))
        except SwarmError as exc:
            old_spec, code = None, 1
            applied_note = 'applied snapshot unusable (%s): showing everything as new' % exc
            say('error: %s' % exc, sys.stderr)
    sig, _ = signature_state(spec, settings)
    say('spec %s digest %s serial %s, signature %s; %s' % (path, spec.digest, serial_of(spec), sig, applied_note))
    for line in artifacts_lines(settings, result[machine]):
        say(line)
    verdict = 0 if args.require_apply else code  # --require-apply: the exit status is the floor verdict alone (above), not the rest
    if old_spec is not None and current[:64] == spec.digest:
        say('no changes')
        return verdict
    lines = plan_lines(result[machine], spec, old, old_spec)
    for line in lines or ['no agent changes for %s (other machines or files changed)' % machine]:
        say(line)
    if sig != 'ok':
        say('apply needs a signature: agent-swarm sign --key KEY (one touch)')
    return verdict


def cmd_sign(args, settings):
    path = args.spec or settings['spec_dir']
    spec = load_spec(path)
    report, _ = validate(spec.data, spec, settings, FILES)
    if report.errors:
        return print_report(report, '')
    if args.expect_sha256 is not None and len(args.expect_sha256) != 1:
        raise SwarmError('--expect-sha256 is given more than once')
    expect = args.expect_sha256[0] if args.expect_sha256 else None
    if expect is not None:
        if not re.fullmatch(r'[0-9a-fA-F]{64}', expect):
            raise SwarmError('--expect-sha256 is not 64 hex digits')
        if expect.lower() != spec.digest:
            raise SwarmError('the spec digest is %s, not the expected %s: it changed since it was read, so nothing is signed'
                             % (spec.digest, expect.lower()))
    why = floor_error(serial_of(spec), spec.digest, serial_floor(settings))
    if why:
        raise SwarmError('apply here would refuse this spec: %s' % why)
    if not os.path.isfile(args.key):
        raise SwarmError('--key %s is not a key file' % args.key)
    say('signing digest %s of %s (touch the key when it blinks)' % (spec.digest, path))
    try:
        run = subprocess.run([trusted_ssh_keygen(sign=True), '-Y', 'sign', '-f', args.key, '-n', NAMESPACE],
                             input=signed_message(spec.digest), stdout=subprocess.PIPE, timeout=120)
    except subprocess.TimeoutExpired:
        raise NoSignature('ssh-keygen -Y sign waited 120 seconds for the key')
    except (OSError, subprocess.SubprocessError) as exc:
        raise SwarmError('ssh-keygen -Y sign could not run: %s' % exc)
    if run.returncode != 0 or not run.stdout.startswith(b'-----BEGIN SSH SIGNATURE-----'):
        raise NoSignature('ssh-keygen -Y sign failed (exit %d)' % run.returncode)
    # the spec must not have changed while the key waited for its touch
    if load_spec(path).digest != spec.digest:
        raise SwarmError('the spec changed while it was being signed: sign again')
    replace_file(path, SIG_FILE, run.stdout.decode('ascii'), mode=0o644)
    say('wrote %s' % os.path.join(path, SIG_FILE))
    return 0


def cmd_verify(args, settings):
    path = args.spec or settings['spec_dir']
    spec = load_spec(path)
    verify_signature(spec, settings)
    say('ok signature digest=%s' % spec.digest)
    return 0


def cmd_apply(args, settings):
    path = args.spec or settings['spec_dir']
    state, applied, _ = state_paths(settings)
    private_dir(state)
    private_dir(applied)
    with Lock(os.path.join(state, 'lock')):
        spec = load_spec(path)  # read once: everything below uses these bytes
        verify_signature(spec, settings)
        serial = serial_of(spec)
        if serial is None:
            raise SwarmError('%s has no serial: add serial: N (a whole number above the applied one) and sign again'
                             % SPEC_FILE)
        # the floor, not the pointer, says what may come back: a pointer moved or removed by hand does not lower it
        why = floor_error(serial, spec.digest, serial_floor(settings))
        if why:
            raise SwarmError(why)
        try:
            current = read_current(settings)
        except SwarmError as exc:
            say('warning: %s: replaced' % exc, sys.stderr)
            current = None
        if current and current[:64] == spec.digest:
            try:
                load_verified_applied(settings, current)
            except SwarmError as exc:  # a broken copy of this spec: written again below
                say('warning: %s: written again' % exc, sys.stderr)
            else:
                write_floor(settings, serial, spec.digest)
                say('already applied %s serial %d for %s' % (spec.digest, serial, settings['machine']))
                return 0
        stage = tempfile.mkdtemp(prefix='.stage-', dir=applied)
        try:
            write_snapshot(stage, spec, {'digest': spec.digest, 'machine': settings['machine'], 'serial': serial,
                                         'applied_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                         'source': path})
            staged = load_spec(stage)
            if staged.digest != spec.digest:
                raise SwarmError('the staged snapshot does not match the spec it was copied from')
            # agent-start check reads the staged prompts, the copy the swarm would launch from
            report, result = validate(staged.data, staged, settings, HOST, settings['machine'])
            if report.errors:
                return print_report(report, '')
            for line in report.warnings:
                say('warning: ' + line, sys.stderr)
            # a new folder each time, so the one current names stays whole until current names the new one
            name = '%s-%d-%d' % (spec.digest, time.time_ns(), os.getpid())
            if os.path.lexists(os.path.join(applied, name)):
                raise SwarmError('%s exists already' % os.path.join(applied, name))
            os.rename(stage, os.path.join(applied, name))
            stage = None
            try:
                switch_current(applied, name)
            except BaseException:
                try:
                    switched = read_current(settings) == name
                except SwarmError:
                    switched = None  # current unreadable: it may name the new snapshot, so keep it
                if switched is False:  # else the rename landed and only the folder sync failed: keep what current names
                    discard_snapshot(settings, name)
                raise
            write_floor(settings, serial, spec.digest)
        finally:
            if stage and os.path.isdir(stage):
                remove_tree(stage)
        prune_snapshots(settings, name)
    say('applied %s serial %d for %s' % (spec.digest, serial, settings['machine']))
    for agent in result.get(settings['machine'], []):
        artifacts_folder(settings, agent)
    return 0


AGENT_FIELDS = ('name', 'pair', 'content', 'group', 'dir', 'mode', 'posture', 'model', 'person', 'keepalive', 'title')


def not_in_spec(settings, result):
    """Why this machine is not in the spec, or None. A machine the spec names with no agents is fine; one it does not name
    (a hostname that changed, a typo in agent_swarm_machine) would otherwise look like that."""
    if settings['machine'] in result:
        return None
    return ('the applied spec has no machine %s (agent_swarm_machine, from the hostname unless config.yml sets it); machines in it: '
            '%s' % (settings['machine'], ', '.join(sorted(result)) or 'none'))


def verified_agents(settings, spec):
    """This machine's agents of a verified snapshot, for a caller that starts them, with the validator's
    defaults filled in."""
    report, result = validate(spec.data, spec, settings, SYNTAX)
    if report.errors:
        raise SwarmError('the applied snapshot no longer validates: %s' % report.errors[0])
    if not_in_spec(settings, result):
        raise SwarmError(not_in_spec(settings, result))
    return [dict((key, agent.get(key)) for key in AGENT_FIELDS) for agent in result.get(settings['machine'], [])]


def status_data(settings):
    data = {'machine': settings['machine'], 'applied': None, 'applied_at': None, 'serial': None, 'signature': 'none',
            'floor': None, 'posture': None, 'spec': None, 'spec_signature': None, 'errors': [],
            'verified': False, 'agents': []}
    try:
        floor = serial_floor(settings)
        data['floor'] = floor[0]
    except SwarmError as exc:
        floor = None
        data['errors'].append(str(exc))
    why = posture_error(settings)
    data['posture'] = 'changed' if why else 'ok'
    if why:
        data['errors'].append(why)
    try:
        current = read_current(settings)
    except SwarmError as exc:
        data['errors'].append(str(exc))
        current = None
    else:
        if current is None and floor and floor[0] > 0:
            data['errors'].append(pointer_missing(floor))
    if current:
        data['applied'] = current[:64]
        try:
            spec = load_applied(settings, current)
            data['serial'] = serial_of(spec)
            state, why = signature_state(spec, settings)
            data['signature'] = state
            if state != 'ok':
                data['errors'].append('applied snapshot: ' + (why or 'it has no signature'))
            elif floor is not None and floor_error(data['serial'], current[:64], floor):
                if data['serial'] is None:
                    detail = 'it has no serial'
                elif data['serial'] == floor[0]:
                    detail = 'serial %d was applied here as another spec (%s)' % (floor[0], floor[1][:12])
                else:
                    detail = 'serial %d is below serial %d, the highest applied here' % (data['serial'], floor[0])
                data['errors'].append('applied snapshot: %s: the pointer was moved back; apply the newest signed spec'
                                      % detail)
            try:
                meta = json.loads(read_file_nofollow(os.path.join(state_paths(settings)[1], current, META_FILE),
                                                     MAX_FILE).decode('utf-8'))
                data['applied_at'] = meta.get('applied_at') if isinstance(meta, dict) else None
            except (OSError, ValueError, RecursionError, SwarmError):
                pass
        except (OSError, SwarmError) as exc:
            data['signature'] = 'bad'
            data['errors'].append('applied snapshot: %s' % exc)
    if current and not data['errors']:
        try:
            agents = verified_agents(settings, spec)
        except SwarmError as exc:
            data['errors'].append(str(exc))
        else:
            used = [n for n in POSTURE_SHA256 if any(a.get('posture') == n for a in agents)]
            why = used and posture_error(settings, used)
            if why:
                data['posture'] = 'changed'
                data['errors'].append(why)
            else:
                data.update(agents=agents, verified=True)
    try:
        spec = load_spec(settings['spec_dir'])
        data['spec'] = 'same' if current and spec.digest == current[:64] else 'changed'
        data['spec_signature'], _ = signature_state(spec, settings)
    except Missing:
        data['spec'] = 'missing'
    except (OSError, SwarmError) as exc:
        data['spec'] = 'unreadable'
        data['errors'].append('spec: %s' % exc)
    return data


def cmd_status(args, settings):
    data = status_data(settings)
    if args.json:
        say(json.dumps(data, sort_keys=True))
    else:
        say('machine: %s' % data['machine'])
        say('applied: %s%s' % (data['applied'] or 'none', ' at %s' % data['applied_at'] if data['applied_at'] else ''))
        say('serial: %s (highest applied here: %s)' % (data['serial'] if data['serial'] is not None else '-',
                                                        data['floor'] if data['floor'] is not None else '-'))
        say('posture file: %s' % (data['posture'] or '-'))
        say('signature: %s' % data['signature'])
        say('spec: %s (signature %s)' % (data['spec'], data['spec_signature'] or '-'))
        for line in data['errors']:
            say('error: %s' % line)
    return 1 if data['errors'] else 0


def cmd_results(args, settings):
    if not NAME_RE.match(args.name):
        raise SwarmError('NAME must be an agent name from the spec')
    current = read_current(settings)
    if not current:
        raise SwarmError('nothing applied yet')
    spec = load_current(settings, current)
    _, result = validate(spec.data, spec, settings, FILES)
    agent = next((a for a in result.get(settings['machine'], []) if a['name'] == args.name), None)
    if agent is None:
        raise SwarmError('no agent %s in the applied spec for %s' % (args.name, settings['machine']))
    folder = os.path.join(settings['agent_start_state'], 'results')
    # <prefix><agent>-<id>-<7-character stamp>, then the end, a dot or a dash: another schedule's id cannot match
    pattern = re.compile('(%s)[0-9a-z]{7}([.-]|$)' % '|'.join(
        re.escape('%s%s-%s-' % (session_prefix(agent['pair'], agent['dir']), agent['name'], s.get('id')))
        for s in agent['schedules']))
    if agent.get('keepalive'):  # a standing agent's session is <prefix><agent> itself: that name, then a dot or the end
        pattern = re.compile('%s([.]|$)' % re.escape(session_prefix(agent['pair'], agent['dir']) + agent['name']))
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    paths = []
    for name in names:
        if (agent['schedules'] or agent.get('keepalive')) and pattern.match(name):
            full = os.path.join(folder, name)
            try:
                info = os.lstat(full)
            except FileNotFoundError:
                continue  # removed since the listing
            if stat.S_ISREG(info.st_mode):
                paths.append((info.st_mtime, full))
    for _, full in sorted(paths):
        say(full)  # paths only: the swarm never reads result text back
    return 0

# ---- ensure: keep the standing agents running -------------------------------------------------------------------------

DEAD_GRACE = 600  # seconds a session may sit dead (exited or ended) before ensure replaces it: room for an in-place restart


def agent_start_sessions(settings):
    """{session: (state, started by the swarm, title, start time as shown)} from `agent-start list` (the PAIR column ends in +swarm for the
    swarm's). A title of over 28 characters is cut there, so its whole one is read from `agent-start status`: agent-start's own
    title check compares whole titles, and a cut one would match a different title that begins alike. One whose whole title
    cannot be read has the title ''."""
    try:
        run = subprocess.run([settings['agent_start'], 'list'], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=60)
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise SwarmError('agent-start list could not run: %s' % exc)
    if run.returncode != 0:
        raise SwarmError('agent-start list failed (exit %d): %s' % (
            run.returncode, (run.stderr.strip().splitlines() or ['no message'])[-1][:200]))
    sessions = {}
    for line in run.stdout.splitlines()[1:]:
        fields = line.split(None, 7)
        if len(fields) >= 7:
            title = ''.join(fields[7:]).split(' /')[0].strip()  # it holds spaces but no /; the folder follows
            if len(title) == 28 and title.endswith('...'):
                # a title whose whole is not read stays unknown (''): the cut one, with its dots dropped by title_key, would match
                # a title that merely begins alike
                title = (session_facts(settings, fields[0]) or {}).get('title') or ''
            sessions[fields[0]] = (fields[1], fields[6].endswith('+swarm'), title, fields[3])
    return sessions


def session_facts(settings, session):
    """The meta lines (pair, dir, title, ...) of `agent-start status`, or None when it does not answer."""
    try:
        run = subprocess.run([settings['agent_start'], 'status', session], stdin=subprocess.DEVNULL, capture_output=True,
                             encoding='utf-8', errors='replace', timeout=60)  # the screen's lines are cut by bytes
    except (OSError, subprocess.SubprocessError):
        return None
    if run.returncode != 0:
        return None
    facts = {}
    for line in run.stdout.split('\n'):
        if line.startswith('result: '):  # the meta lines come before it; the session's screen, any text, after
            break
        key, sep, value = line.partition('=')
        if sep:
            facts.setdefault(key, value)
    return facts


def session_identity(settings, session):
    """(pair, --dir) a session was started with, from `agent-start status`, or None when it does not say. The session name
    holds only the folder's basename and the agent's name, so it alone does not tell one agent's session from another's."""
    facts = session_facts(settings, session)
    return None if facts is None else (facts.get('pair'), facts.get('dir'))


def resumed(settings, agent, session):
    """Whether the agent's own session runs."""
    try:
        found = agent_start_sessions(settings).get(session)
    except SwarmError:
        return False
    return bool(found) and found[:2] == ('running', True) and session_identity(settings, session) == (agent['pair'], agent['dir'])


def returning_sessions(settings):
    """The kept sessions revive may still bring back after a reboot."""
    try:
        run = subprocess.run([settings['agent_start'], 'revive', '--dry-run'], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, errors='replace', timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SwarmError('agent-start revive --dry-run could not run: %s' % exc)
    if run.returncode:
        raise SwarmError('agent-start revive --dry-run failed (exit %d)' % run.returncode)
    return {line[len('would revive '):] for line in run.stdout.splitlines() if line.startswith('would revive ')}


def title_sessions(settings, returning):
    """List again after the probe and before each start. Revive or a hand start may have won the race."""
    sessions = agent_start_sessions(settings)
    for name in returning:
        found = sessions.get(name)
        if found and not found[1]:
            sessions[name] = ('running',) + found[1:]
    return sessions


def twins(agent, sessions):
    """The running sessions with the agent's declared title that the swarm did not start, when it starts under another one
    (launch_title): agent-start then refuses neither, and both would do the same work."""
    title = agent['title']
    if launch_title(agent) == title:
        return []
    return sorted(s for s, found in sessions.items()
                  if found[0] == 'running' and not found[1] and title_key(found[2]) == title_key(title))


def title_holders(agent, sessions):
    """The running sessions, the swarm's own included (an agent of an earlier spec, renamed since), with the title the agent starts
    under (launch_title, which for internal content is the declared one, where twins has none): agent-start refuses the start while
    one of them runs, whoever started it."""
    wanted = title_key(launch_title(agent))
    return sorted(s for s, found in sessions.items() if found[0] == 'running' and title_key(found[2]) == wanted)


def home_error(settings):
    """Why $HOME is not the home agent-swarm keeps its state in, or None. agent-swarm takes its home from the settings, but runs
    agent-start with the caller's environment, and agent-start keeps its sessions, socket and harness homes under $HOME: with
    another one every running agent reads as missing and a start would run beside it."""
    mine = os.environ.get('HOME', '')
    if not mine or not os.path.isabs(mine):
        return 'HOME is %s, not an absolute path: ensure needs the home %s' % (mine or 'unset', settings['home'])
    if os.path.realpath(mine) != os.path.realpath(settings['home']):
        return ('HOME is %s, but agent-swarm keeps its state in %s and agent-start finds the sessions through $HOME: ensure '
                'would not see the running agents. Run it with that home (as the account that owns it)' % (mine, settings['home']))
    return None


def read_ensure_book(settings):
    """{'starts': {agent: [epoch, ...]}, 'refused': {agent: [epoch, ...]}, 'dead': {agent: epoch}}: what ensure did, to cap
    restarts, space out the ones an account refuses and time a grace."""
    path = os.path.join(settings['state_dir'], ENSURE_STARTS)
    try:
        book = json.loads(read_file_nofollow(path, MAX_FILE).decode('utf-8'))
        if not (isinstance(book, dict) and isinstance(book.get('starts'), dict) and isinstance(book.get('dead'), dict)
                and isinstance(book.setdefault('refused', {}), dict)):  # a book older than `refused` has none
            raise ValueError('not the expected object')

        def number(value):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return False
            if not -1e12 < value < 1e12:  # also NaN and infinity
                raise ValueError('a time out of range')
            return True

        def times(key):
            return {k: [t for t in v if number(t)] if isinstance(v, list) else v
                    for k, v in book[key].items() if key == 'starts' or isinstance(v, list)}
        stalled, limited = book.get('stalled'), book.get('limited')
        return {'starts': times('starts'), 'refused': times('refused'),
                'dead': dict((k, v) for k, v in book['dead'].items() if number(v)),
                'stalled': dict((k, v) for k, v in stalled.items() if number(v)) if isinstance(stalled, dict) else {},
                'limited': dict((k, v) for k, v in limited.items() if number(v)) if isinstance(limited, dict) else {}}
    except (FileNotFoundError, Missing):
        pass
    except (OSError, ValueError, OverflowError, RecursionError, SwarmError):
        say('warning: %s is damaged: nothing is started until it is removed' % path, sys.stderr)
        return {'starts': {}, 'refused': {}, 'dead': {}, 'stalled': {}, 'limited': {}, 'damaged': True}
    return {'starts': {}, 'refused': {}, 'dead': {}, 'stalled': {}, 'limited': {}}


def swarm_name(settings, session):
    # The folder name can contain hyphens, so ask for the whole prefix.
    pair, folder = session_identity(settings, session) or (None, None)
    prefix = session_prefix(pair, folder) if pair and '/' in pair and folder else ''
    key = session[len(prefix):] if prefix and session.startswith(prefix) else session
    return key if NAME_RE.match(key) else session


def read_ensure_specs(settings, sessions):
    """Return recorded starts and the reason for rebuilding them. A missing file predates this record."""
    try:
        data = json.loads(read_file_nofollow(os.path.join(settings['state_dir'], ENSURE_SPECS), MAX_FILE).decode('utf-8'))
        records = {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get('session'), str)
                   and (v['session'].endswith('-' + k) or (v['session'] == k and v.get('spec') == ''))
                   and isinstance(v.get('spec'), str)
                   and (v['spec'] == '' or re.fullmatch('[0-9a-f]{64}', v['spec']))}
        known = {v['session'] for v in records.values()}
        damaged = len(records) != len(data)
        if not damaged and all(s in known for s, f in sessions.items() if f[:2] == ('running', True)):
            return records, None
    except (FileNotFoundError, Missing):
        return {}, None
    except (ValueError, AttributeError, RecursionError):
        records, known, damaged = {}, set(), True
    # Never assign today's fingerprint to a live agent we cannot account for.
    reason = 'is damaged' if damaged else 'has unrecorded swarm sessions'
    say('warning: %s %s: checking live swarm sessions for unknown definitions' % (ENSURE_SPECS, reason), sys.stderr)
    for session, found in sessions.items():
        if found[:2] != ('running', True) or session in known:
            continue
        key = swarm_name(settings, session)
        if key in records and sessions.get(records[key]['session'], ())[:2] == ('running', True):
            key = session
        records[key] = {'session': session, 'spec': ''}
    return records, 'damaged-specs' if damaged else 'unrecorded-sessions'


def fingerprint(spec, agent, machine):
    """What a standing agent is started from: its entry as signed (not this tool's reading of it, which an upgrade can change
    for every running agent at once) and its prompt."""
    body = spec.files.get(agent['prompt'], b'')
    entry = [a for a in spec.data['machines'][machine]['agents'] if a.get('name') == agent['name']]
    fields = json.dumps(entry, sort_keys=True, default=str).encode('utf-8')
    return hashlib.sha256(fields + b'\0' + body).hexdigest()


def boot_time():
    """The epoch this machine started at, or 0 when it does not say (every start of the day then counts)."""
    try:
        if sys.platform == 'darwin':
            run = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.boottime'], stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=10)
            return int(re.match(r'\{ sec = ([0-9]+),', run.stdout).group(1))
        with open('/proc/stat', encoding='ascii', errors='replace') as handle:
            return int(next(line.split()[1] for line in handle if line.startswith('btime ')))
    except (OSError, ValueError, AttributeError, IndexError, StopIteration, subprocess.SubprocessError):
        return 0


def awake_seconds():
    """A clock that stands still while the machine sleeps (CLOCK_MONOTONIC on Linux, CLOCK_UPTIME_RAW on macOS)."""
    return int(time.clock_gettime(getattr(time, 'CLOCK_UPTIME_RAW', time.CLOCK_MONOTONIC)))


def failed_runs(settings):
    """How many runs in a row had failed at the last one recorded."""
    try:
        data = read_file_nofollow(os.path.join(settings['state_dir'], ENSURE_FILE), 65536)
        return max(0, int(json.loads(data)['bad']))
    except (OSError, SwarmError, ValueError, KeyError, TypeError, RecursionError):
        return 0


def before_boot(shown, booted):
    """Whether a session's start time, as agent-start list shows it, is before the boot at epoch `booted` (0: not known)."""
    try:
        return calendar.timegm(time.strptime(shown, '%Y-%m-%dT%H:%M:%SZ')) < booted
    except ValueError:
        return False


def write_ensure_file(settings, data):
    replace_file(settings['state_dir'], ENSURE_FILE, json.dumps(data, sort_keys=True) + '\n')


def offline(settings, agent):
    """Why the agent's account cannot be reached now, or ''. A harness started without a network shows its prompt, gives its
    first turn up after a few minutes and then idles for good, and that session reads as running."""
    host = API_HOSTS.get(agent['pair'])
    if not host or settings.get('api_check') is not True or os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy'):
        return ''
    try:
        socket.create_connection((host, 443), timeout=10).close()
    except OSError as exc:
        return 'no connection to %s (%s): started once there is one' % (host, exc)
    return ''


START_SETTLE = '150'  # tenths of a second agent-start watches a start: a spent account shows only after claude's first request


def start_standing(settings, agent, prompt_path, row=None):
    """agent-start run for one standing agent, from the verified snapshot's prompt. Returns (session or None, message, exit).
    An earlier worktree the start moved aside (the fresh one takes its path) is put in row['kept_worktree'], started or not."""
    argv = [settings['agent_start'], 'run', '--pair', agent['pair'], '--content', agent['content'], '--dir', agent['dir'],
            '--name', agent['name'], '--title', launch_title(agent), '--prompt-file', prompt_path, '--mode', agent['mode'],
            '--via', 'swarm']
    argv += session_flags(agent, settings)
    try:
        # bytes, decoded here, and lines end at a newline only: a CR, NEL or U+2028 inside one is part of it
        run = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=600,
                             env={'AGENT_START_SETTLE': START_SETTLE, **os.environ})
        stdout, stderr = (b.decode('utf-8', 'replace') for b in (run.stdout, run.stderr))
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        return None, 'agent-start run could not run: %s' % exc, 1
    moved = [line[len('moved-worktree: '):].strip() for line in stdout.split('\n') if line.startswith('moved-worktree: ')]
    if row is not None and moved and os.path.isabs(moved[-1]):
        row['kept_worktree'] = moved[-1]
    if run.returncode != 0:
        # the whole line: cmd_ensure sorts refusals by their phrases, and cuts what it shows (shown_refusal)
        why = (stderr.strip().split('\n') if stderr.strip() else stdout.strip().split('\n') if stdout.strip() else ['no message'])[-1][:4000]
        return None, 'agent-start run refused (exit %d): %s' % (run.returncode, why), run.returncode
    named = [line[len('session: '):].strip() for line in stdout.split('\n') if line.startswith('session: ')]
    if len(named) != 1 or not named[0]:
        return None, 'agent-start run printed no session line', 1
    return named[0], '', 0


def shown_text(text):
    """Text for a terminal: control characters (an escape sequence among them) as \\xNN, and the marks that reorder or hide
    text (bidi marks and isolates, line and paragraph separators) as \\uNNNN, so what a tool printed cannot drive it."""
    return re.sub(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]',
                  lambda m: ('\\x%02x' if ord(m.group()) < 256 else '\\u%04x') % ord(m.group()), text)


def shown_refusal(why):
    """A start's failure for the row: the detail of agent-start's last line cut at 800 characters (its longest message ends in the
    command that cures it, after the worktree's and the repository's paths)."""
    head, sep, tail = why.partition('): ')
    return head + sep + tail[:800] if sep else why[:800]


def stalled_sessions(settings):
    """{session: kind} from `agent-start stalled`: the running sessions whose screen looks stuck. None for no answer."""
    try:
        run = subprocess.run([settings['agent_start'], 'stalled'], stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if run.returncode != 0:
        return None
    rows = [line.split('\t') for line in run.stdout.decode('utf-8', 'replace').split('\n')]
    return dict((r[0], r[2]) for r in rows if len(r) >= 3)


def stop_dead(settings, agent, session, only='--if-dead'):
    try:
        # bytes, decoded here: text mode would turn a CR in a path into a line end
        run = subprocess.run([settings['agent_start'], 'stop', only, '--if-swarm', agent['pair'], agent['dir'], session],
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        stdout, stderr = (b.decode('utf-8', 'replace') for b in (run.stdout, run.stderr))
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        return 'agent-start stop could not run: %s' % exc, None
    if run.returncode != 0:
        return 'agent-start stop refused (exit %d): %s' % (
            run.returncode, (stderr.strip().split('\n') if stderr.strip() else ['no message'])[-1][:200]), None
    # a line ends at a newline only: a CR, U+2028 or U+2029 in a path is part of it
    kept = [line[len('kept-worktree: '):].strip() for line in stdout.split('\n') if line.startswith('kept-worktree: ')]
    return None, (kept[-1] if kept and os.path.isabs(kept[-1]) else None)  # a worktree it would not remove: the owner's work


def switched_off(settings):
    """Whether starts were switched off since this run began: one that starts several agents takes many minutes, and what stops
    the timer (`make fleet-ensure-off`) does not end it. Settings that are gone or unreadable count as off."""
    try:
        return load_settings(settings['path']).get('ensure_enabled', False) is not True
    except SwarmError:
        return True


def cmd_ensure(args, settings):
    """Start the standing agents (keepalive: true) of the applied, verified snapshot that are not running. Stops only a
    session of the swarm that has been dead for DEAD_GRACE (listed again just before); fails closed on a snapshot that does not verify, and starts nothing while the switch is off or with --plan.

    With NAME it looks at that standing agent only, writes no ensure.json (the counts there are the whole machine's),
    refuses a name the spec has no standing agent of, and without --plan exits 0 only when that agent runs."""
    name = args.name
    if name is not None and not NAME_RE.match(name):
        raise SwarmError('NAME must be an agent name from the spec')
    state = settings['state_dir']
    enabled = settings.get('ensure_enabled', False) is True
    plan_only = args.plan or not enabled
    out = {'at': int(time.time()), 'result': 'no-snapshot', 'spec': 0, 'running': 0, 'missing': 0, 'started': 0,
           'serial': None, 'agents': [], 'enabled': enabled, 'plan': plan_only, 'dropped': [], 'reasons': {}}
    reasons = out['reasons']

    def count(reason):
        reasons[reason] = reasons.get(reason, 0) + 1

    if args.expect_applied is not None and not re.fullmatch(r'[0-9a-f]{64}', args.expect_applied):
        say('error: --expect-applied is not 64 lowercase hex digits (before anything is read or locked)', sys.stderr)
        return 2

    refused = []  # a run for a spec that is no longer the applied one leaves the board's file as it was

    def finish(code):
        if name and not args.plan and out['agents']:  # a named run answers one question: does it run now
            row = out['agents'][0]
            code = 0 if row['state'] in ('running', 'started') else 1
            if row['state'] == 'dead':
                row['why'] += '; agentd stop %s, then start it again, or wait for ensure to replace it' % name
            elif row['state'] == 'missing' and not enabled:
                row['why'] = 'agent_swarm_ensure_enabled is off: nothing is started'
        for a in out['agents']:
            if a.get('kept_worktree'):
                a['why'] = (a.get('why') + '; ' if a.get('why') else '') + 'the dead session\'s worktree is kept at %s' % a['kept_worktree']
        out['spec'] = len(out['agents'])
        out['running'] = sum(1 for a in out['agents'] if a['state'] in ('running', 'started'))
        out['missing'] = out['spec'] - out['running']
        for a in out['agents']:  # counts only: what the owner-todo probe reports
            if a['state'] in ('blocked', 'gave-up'):
                count(a['state'])
        if args.json:
            say(json.dumps(out, sort_keys=True))
        else:
            say('ensure %s: %s (%d standing, %d running, %d missing, %d started%s)' % (
                settings['machine'], out['result'], out['spec'], out['running'], out['missing'], out['started'],
                '; plan only' if plan_only else ''))
            for a in out['agents']:
                # what agent-start printed (the reason, a kept worktree's path) is shown with its control characters as \\xNN
                say(shown_text('  %s %s%s%s' % (a['state'], a['name'], ' (session %s, title "%s")' % (a['session'], a['title'])
                                                if a.get('title') else '', ': ' + a['why'] if a.get('why') else '')))
        if not args.plan and not name and not refused:  # a plan changes nothing, the file included; nor does a refused digest
            try:
                record = dict((k, out[k]) for k in ('at', 'result', 'spec', 'running', 'missing', 'started', 'serial'))
                record.update(reasons=reasons, awake=awake_seconds(), boot=boot_time(),
                              bad=failed_runs(settings) + 1 if out['result'] == 'failed' else 0)
                write_ensure_file(settings, record)
            except (OSError, SwarmError) as exc:
                say('warning: could not write %s: %s' % (ENSURE_FILE, exc), sys.stderr)
        return code

    def no_such(why):
        out['result'] = 'unknown'
        say('error: %s' % why, sys.stderr)
        return finish(1)

    if home_error(settings):  # before anything is read or locked, and the board's file stays as it was
        out['result'] = 'wrong-home'
        say('error: %s' % home_error(settings), sys.stderr)
        refused.append(1)
        return finish(1)
    if not args.plan:
        private_dir(state)
    lock_fd = None
    if not args.plan:
        lock_fd = os.open(os.path.join(state, 'ensure.lock'), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            os.close(lock_fd)
            raise SwarmError('%s/ensure.lock is not a regular file' % state)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say('another agent-swarm ensure is running: nothing done')
            return 1 if name else 0
    try:
        try:
            current = read_current(settings)
        except SwarmError as exc:
            out['result'] = 'unverified'
            say('error: %s' % exc, sys.stderr)
            return finish(1)
        if args.expect_applied is not None:
            if (current or '')[:64] != args.expect_applied:
                out['result'] = 'unverified'
                say('error: the applied spec is %s, not the expected %s: it changed since it was read, so nothing is done'
                    % ((current or 'none')[:64], args.expect_applied), sys.stderr)
                refused.append(1)
                return finish(1)
        if not current:
            try:
                floor = serial_floor(settings)
            except SwarmError as exc:
                out['result'] = 'unverified'
                say('error: %s' % exc, sys.stderr)
                return finish(1)
            if floor[0] > 0:
                out['result'] = 'unverified'
                say('error: ' + pointer_missing(floor), sys.stderr)
                return finish(1)
            if name:
                return no_such('nothing is applied yet, so no spec names %s' % name)
            return finish(0)
        try:
            spec = load_current(settings, current)  # digest, signature and serial floor, checked again
            report, result = validate(spec.data, spec, settings, FILES)
        except (OSError, SwarmError) as exc:
            out['result'] = 'unverified'
            say('error: %s' % exc, sys.stderr)
            return finish(1)
        out['serial'] = serial_of(spec)
        if report.errors or posture_error(settings):
            out['result'] = 'unverified'
            for line in report.errors + ([posture_error(settings)] if posture_error(settings) else []):
                say('error: %s' % line, sys.stderr)
            return finish(1)
        if not_in_spec(settings, result):  # not "ok, 0 standing": they would never be kept alive
            out['result'] = 'machine-not-in-spec'
            say('error: %s' % not_in_spec(settings, result), sys.stderr)
            return finish(1)
        agents = result[settings['machine']]
        if name and not any(a['name'] == name and a['keepalive'] for a in agents):
            if any(a['name'] == name for a in agents):
                return no_such('%s is a scheduled agent, not a standing one (keepalive: true): ensure does not start it' % name)
            return no_such('no agent %s in the applied spec for %s' % (name, settings['machine']))
        standing = [a for a in agents if a['keepalive'] and (name is None or a['name'] == name)]
        try:
            sessions = agent_start_sessions(settings)
        except SwarmError as exc:
            out['result'] = 'failed'
            say('error: %s' % exc, sys.stderr)
            return finish(1)
        book = read_ensure_book(settings)
        now = time.time()
        since_boot = boot_time()

        def day_starts(name):
            # a start dated after now (the clock was stepped back since) is one made just now: it counts, and leaves within a day of
            # the run that sees it (the book is rewritten with it clamped), rather than being forgotten or held until its date
            return [min(t, now) for t in book['starts'].get(name, []) if now - t < ENSURE_WINDOW]

        def starts_left(name):
            """What the caps leave: a session a restart ended did not fail, so the lower one counts from this boot."""
            day = day_starts(name)
            return max(0, min(ENSURE_MAX_STARTS - len([t for t in day if t >= since_boot]), ENSURE_DAY_STARTS - len(day)))

        def asked_later(agent):
            """Why an agent whose account refused its last ENSURE_ASKS starts is not started now, or ''. A named run asks."""
            asked = book['refused'].get(agent, [])
            if name or len(asked) < ENSURE_ASKS or not 0 <= now - asked[-1] < ENSURE_ASK_AGAIN:
                return ''
            return 'refused at the last %d starts (logged out, out of quota or a rule of agent-start): asked again in %d min ' \
                '(agentd start %s asks now and shows why)' % (
                len(asked), (ENSURE_ASK_AGAIN - (now - asked[-1])) // 60 + 1, agent)

        def save_book():
            if book.get('damaged'):
                return False
            try:
                replace_file(state, ENSURE_STARTS, json.dumps(book, sort_keys=True) + '\n')
            except (OSError, SwarmError) as exc:
                count('ledger-write-failed')
                out['result'] = 'failed'
                say('warning: could not write %s: %s' % (ENSURE_STARTS, exc), sys.stderr)
                return False
            return True
        todo = []
        try:
            started_as, rebuilt = read_ensure_specs(settings, sessions)
        except (OSError, SwarmError) as exc:
            say('warning: could not read %s: %s: nothing started' % (ENSURE_SPECS, exc), sys.stderr)
            out.update(result='failed', start_possible=False)
            refused.append(1)
            return finish(1)

        def save_specs():
            replace_file(state, ENSURE_SPECS, json.dumps(started_as, sort_keys=True) + '\n')

        if rebuilt:
            count(rebuilt)
            if not plan_only:  # ensure.lock covers both the read and the atomic replacement
                try:
                    save_specs()
                except (OSError, SwarmError) as exc:
                    say('warning: could not repair %s: %s' % (ENSURE_SPECS, exc), sys.stderr)
        outdated = stuck_seen = False
        stuck = False  # not asked yet
        # Recheck identities once per unknown session in case agent-start can now identify an earlier twin.
        unknown = {k: v for k, v in started_as.items() if k == v['session'] and sessions.get(k, ())[:2] == ('running', True)}
        unknown_names = {k: swarm_name(settings, k) for k in unknown}
        for agent in standing:
            session = session_prefix(agent['pair'], agent['dir']) + agent['name']
            found = sessions.get(session)
            old = started_as.get(agent['name']) or unknown.get(session)
            old = next((v for k, v in unknown.items() if k != session and unknown_names[k] == agent['name']), old)
            earlier = old and old['session'] != session and sessions.get(old['session'])
            if not found or found[0] != 'running':
                book['stalled'].pop(agent['name'], None)
            row = {'name': agent['name'], 'session': session, 'state': 'missing', 'why': '', 'pair': agent['pair'],
                   'dir': agent['dir'], 'title': launch_title(agent)}
            if earlier and earlier[:2] == ('running', True):
                row.update(state='blocked', why='its session from before its folder or pair changed still runs: agent-start stop '
                           '%s' % old['session'])
            elif found and not found[1]:
                row.update(state='blocked', why='a session of that name that the swarm did not start is there: left alone')
            elif found and session_identity(settings, session) != (agent['pair'], agent['dir']):
                row.update(state='blocked', why='a swarm session of that name for another folder or pair is there, or '
                           'agent-start status does not say: left alone (agent-start status %s)' % session)
            elif found and found[0] == 'running':
                row['state'] = 'running'
                book['dead'].pop(agent['name'], None)
                book['refused'].pop(agent['name'], None)  # started by hand since: the old refusals say nothing about the next start
                book['limited'].pop(agent['name'], None)
                if old and old['session'] == session and old['spec'] != fingerprint(spec, agent, settings['machine']):
                    # a live session is never stopped here: say so until someone does
                    definition = 'an older definition than the applied one' if old['spec'] else 'an unknown definition'
                    row['why'] = ('runs %s: close it with `agentd stop %s` and the next run starts it anew'
                                  % (definition, agent['name']))
                    outdated = True
                    count('outdated')
                if stuck is False:
                    stuck = stalled_sessions(settings)
                    if stuck is None:
                        count('stalled: no-answer')
                        say('warning: agent-start stalled gave no answer: a stuck agent is not seen', sys.stderr)
                kind = None if stuck is None else stuck.get(session)  # no answer keeps the grace as it was
                if kind:
                    stuck_seen = stuck_seen or kind in STALL_FAILS
                    count('stalled: %s' % kind)
                    row['why'] = (row['why'] + '; ' if row['why'] else '') + 'stalled: %s' % kind
                if kind in STALL_RESTARTS:
                    since = book['stalled'][agent['name']] = min(book['stalled'].get(agent['name'], now), now)
                    row['why'] += ' for %ds' % (now - since)
                    if now - since >= STALL_GRACE:
                        todo.append((agent, row, 'stalled'))
                elif stuck is not None:
                    book['stalled'].pop(agent['name'], None)
            elif found:
                # a time after now (the clock was stepped back since) is one of this run: the grace counts from now, never negative
                since = book['dead'][agent['name']] = min(book['dead'].setdefault(agent['name'], now), now)
                row.update(state='dead', why='%s for %ds' % (found[0], now - since))
                if now - since >= DEAD_GRACE or before_boot(found[3], since_boot):  # nobody restarts in place what a reboot ended
                    todo.append((agent, row, 'dead'))
            else:
                book['dead'].pop(agent['name'], None)
                todo.append((agent, row, ''))
            out['agents'].append(row)
        # a blocked agent stays down until the session in its way is ended
        # a plan and a named run do not fail on a warning: agentd stop and fleet ensure act on their exit code
        warned = (rebuilt or outdated or stuck_seen or stuck is None) and not plan_only and not name
        out['result'] = 'failed' if warned or any(r['state'] == 'blocked' for r in out['agents']) else 'ok'
        if not name:
            declared = {row['name'] for row in out['agents']}
            mapped = {row['session'] for row in out['agents']}
            recorded = {v['session']: k for k, v in started_as.items()}
            for session, found in sorted(sessions.items()):
                if not found[1] or session in mapped:
                    continue
                running = found[0] == 'running'
                dropped = recorded.get(session)
                if running and (not dropped or dropped in declared):
                    continue  # a live earlier session of a declared agent is reported as blocked above
                if not dropped:
                    dropped = swarm_name(settings, session)
                if not plan_only:
                    out['result'] = 'failed'
                count('dropped')
                out['dropped'].append({'name': dropped, 'session': session, 'state': 'running' if running else 'dead'})
                status = 'still running' if running else 'dead'
                say(shown_text('warning: %s is %s, and the applied spec no longer declares its session: agent-start '
                               'stop %s' % (dropped, status, session)), sys.stderr)
        # what a caller (fleet-agents after an apply) needs to know before it trusts the timer to start anything
        broken = {k for k, v in book['starts'].items() if not isinstance(v, list)}
        out['ledger'] = 'damaged' if book.get('damaged') or broken else 'ok'
        if broken:
            say('warning: repair the starts in %s for %s' % (ENSURE_STARTS, shown_text(', '.join(sorted(broken)))), sys.stderr)
            if not plan_only:
                out['result'] = 'failed'
        if out['ledger'] == 'damaged':
            count('damaged-ledger')
        for row in out['agents']:
            row['starts_left'] = 0 if book.get('damaged') or row['name'] in broken else starts_left(row['name'])
        # A plan checks every agent. A real run checks only candidates, after connectivity, once each.
        def host_errors(agent):
            report = Report()
            host_checks(report, [agent], spec, settings, agents)
            if report.errors:
                out['start_possible'] = False
            return report.errors

        if plan_only or todo:
            # a start waits only while the boot job may still bring one back: later the agent would stay down with it for good. A
            # plan names it always, for the next boot tries it again
            returning = None
            try:
                returning = returning_sessions(settings) if plan_only or awake_seconds() < REVIVE_TRIES else set()
                if plan_only:
                    sessions = title_sessions(settings, returning)
            except SwarmError as exc:
                say('warning: %s: nothing started' % exc, sys.stderr)
                if plan_only and returning is None:  # the revive probe failed, not the session listing
                    out['start_possible'] = False
                    return finish(0)
                out.update(result='failed', start_possible=False)
                return finish(1)
        # a session started by hand with the title an agent that is not running would start under: agent-start refuses that start
        # or a hand-started one with the declared title: agent-start would let the two run side by side, so ensure starts none
        held = dict((a['name'], sorted(set(title_holders(a, sessions) + twins(a, sessions))))
                    for a, r in zip(standing, out['agents']) if r['state'] in ('missing', 'dead'))
        out['start_possible'] = bool(enabled and out['ledger'] == 'ok' and not rebuilt and out['agents']
                                     and not any(held.values())
                                     and all(r['state'] != 'blocked' and r['starts_left'] > 0 and os.path.isdir(r['dir'])
                                             for r in out['agents']))

        def gave_up(agent):
            # starts_left counts the starts of the last day, and of those only the ones since this boot toward the 3: the cap of 12
            # outlasts a reboot, the cap of 3 does not
            day = day_starts(agent)
            if len(day) >= ENSURE_DAY_STARTS:
                lifts = 'the cap lifts 24 hours after the oldest of them, not at a reboot'
            else:
                lifts = 'the cap lifts at a reboot or 24 hours after the oldest start it counts'
            return ('started %d times in the last day: read why in %s, fix the cause, then remove %s to start again within 20 '
                    'minutes (it holds the counts of every agent here); %s' % (
                        len(day), os.path.join(settings['agent_start_state'], 'agent-start.log'), os.path.join(state, ENSURE_STARTS),
                        lifts))

        if plan_only:
            for agent, row in zip(standing, out['agents']):
                cannot = 'cannot start again: ' if row['state'] == 'running' else 'cannot start: '  # fleet-agents looks for it
                errors = host_errors(agent)
                if row['state'] != 'blocked' and errors:
                    row['why'] = cannot + errors[0]
                elif held.get(agent['name']):
                    row['why'] = cannot + ('%s, a running session (or one a reboot cut off, which revive brings back), has the title of %s: not started until '
                                           'agent-start stop ends it'
                                           % (', '.join(held[agent['name']]), row['title']))
                elif row['state'] != 'blocked' and not row['starts_left'] and not book.get('damaged') and agent['name'] not in broken:
                    row['why'] = cannot + gave_up(agent['name'])
                elif row['state'] in ('missing', 'dead') and asked_later(agent['name']):
                    row['why'] = asked_later(agent['name'])
                beside = ', '.join(twins(agent, sessions))
                if row['state'] == 'running' and beside:  # it runs already: a warning only
                    row['why'] += ('; ' if row['why'] else '') + (
                        'warning: %s, not started by the swarm, has its title and can run beside it: close that first' % beside)
        if not plan_only and todo:
            if os.environ.get('AGENT_START_DEPTH'):
                out['result'] = 'failed'
                say('error: ensure starts sessions: run it from a terminal or a timer, not inside an agent-start session',
                    sys.stderr)
                return finish(1)

            def changed_pointer():
                # Hold the lock only for the pointer read. Verification and starts can outlast apply's lock timeout.
                with Lock(os.path.join(state, 'lock')):
                    pointer = read_current(settings)
                if not pointer:
                    raise SwarmError('the applied spec disappeared since it was read')
                return pointer if pointer[:64] != current[:64] else None

            def change_error():
                try:
                    if changed_pointer():
                        return 'the applied spec changed since it was read: left for the next run'
                except SwarmError as exc:
                    return str(exc)
                return ''

            def cancel(recent, row, now):
                """Take a reserved attempt back; a rollback that cannot be saved fails the run (the book would count it)."""
                recent.remove(now)
                if not save_book():
                    row['why'] = (row.get('why') or '') + ' (the attempt might not have been taken back in %s)' % ENSURE_STARTS
                    out['result'] = 'failed'
            refused_accounts = {}  # (pair, model): agents its account refused in this run
            limited_accounts = set()
            limited_agents = set()
            down = {}  # pair: why it cannot be reached, asked until it is down (a dead name server answers slowly)
            for agent, row, dead in todo:
                if agent['name'] in broken:
                    continue
                # before the host checks: some need the network too, and an outage would read as a fault of this machine
                down[agent['pair']] = down.get(agent['pair']) or offline(settings, agent)
                if down[agent['pair']]:
                    out['start_possible'] = False
                    count('offline')
                    row['why'] = (row['why'] + '; ' if dead == 'stalled' else '') + down[agent['pair']]
                    out['result'] = 'failed'
                    continue
                errors = host_errors(agent)
                if errors:
                    row['why'] = errors[0]
                    out['result'] = 'failed'
                    for line in errors:
                        say('error: ' + line, sys.stderr)
                    continue
                if asked_later(agent['name']):
                    row['why'] = asked_later(agent['name'])
                    out['result'] = 'failed'
                    if agent['name'] in book['limited']:
                        limited_agents.add(agent['name'])
                    continue
                account = (agent['pair'], agent['model'])
                if refused_accounts.get(account, 0) >= 2:  # two agents said so: it is the account, and the rest would only ask again
                    row['why'] = '%s is logged out or out of quota: started once it works again' % agent['pair']
                    out['result'] = 'failed'
                    if account in limited_accounts:
                        limited_agents.add(agent['name'])
                    continue
                if book.get('damaged'):
                    row['why'] = '%s is damaged: remove it to start again' % ENSURE_STARTS
                    out['result'] = 'failed'
                    continue
                ahead = any(t > now for t in book['starts'].get(agent['name'], []))
                recent = book['starts'][agent['name']] = day_starts(agent['name'])
                if ahead:
                    save_book()  # clamped: a date far ahead must not keep counting as now at every run
                if not row['starts_left']:
                    if dead == 'stalled':  # it still runs
                        row['why'] += '; ' + gave_up(agent['name'])
                    else:
                        row.update(state='gave-up', why=gave_up(agent['name']))
                    out['result'] = 'failed'
                    continue
                recent.append(now)
                if not save_book():
                    recent.remove(now)
                    row['why'] = 'could not record the attempt in %s: not started' % ENSURE_STARTS
                    out['result'] = 'failed'
                    continue
                if agent['prompt'] not in spec.files:  # the verified snapshot must hold it: never an empty prompt in its place
                    row['why'] = 'the verified spec holds no prompt %s' % agent['prompt']
                    out['result'] = 'failed'
                    cancel(recent, row, now)
                    continue
                prompt_copy, why = standing_prompt(settings, agent, spec.files[agent['prompt']])
                if prompt_copy is None:
                    row['why'] = why
                    out['result'] = 'failed'
                    cancel(recent, row, now)
                    continue
                try:
                    fresh = title_sessions(settings, returning)
                except SwarmError as exc:
                    row['why'] = str(exc)
                    out.update(result='failed', start_possible=False)
                    cancel(recent, row, now)
                    continue
                holders = [s for s in title_holders(agent, fresh) if s != row['session']]
                beside = sorted(set(twins(agent, fresh) + holders))
                if beside:
                    row['why'] = ('%s has the title of %s: not started until agent-start stop ends it'
                                  % (', '.join(beside), row['title']))
                    out.update(result='failed', start_possible=False)
                    cancel(recent, row, now)
                    continue
                if dead == 'stalled':
                    why = change_error()
                    if why:
                        refused.append(1)  # the board's file is not rewritten for a spec no longer applied
                    elif switched_off(settings):
                        why = 'starts were switched off since this run began: left running'
                    if why:
                        row['why'] = why
                        out['result'] = 'failed'
                        cancel(recent, row, now)
                        continue
                    again = stalled_sessions(settings)
                    if again is None or again.get(row['session']) not in STALL_RESTARTS:
                        if again is not None:
                            book['stalled'].pop(agent['name'], None)
                        cancel(recent, row, now)
                        continue
                    why, kept = stop_dead(settings, agent, row['session'], '--if-no-typing')
                    if kept:
                        row['kept_worktree'] = kept
                    if why:
                        row['why'] = why
                        out['result'] = 'failed'
                        cancel(recent, row, now)
                        continue
                    book['stalled'].pop(agent['name'], None)
                    row['state'] = 'missing'
                elif dead:
                    again = fresh.get(row['session'])
                    why = 'the session changed since the list was read: left for the next run'
                    if again is None or again[0] == 'running' or not again[1]:
                        row['why'] = why
                        book['dead'].pop(agent['name'], None)  # its own clock starts again if it dies again
                        if again is None:
                            row['state'] = 'missing'
                        elif again[0] == 'running' and again[1]:
                            row['state'] = 'running'
                        else:
                            row['state'] = 'blocked'
                            out['result'] = 'failed'
                        cancel(recent, row, now)
                        continue
                    if switched_off(settings):  # a dead session is left for whoever switched off to look at
                        row['why'] = 'starts were switched off since this run began: not started'
                        out['result'] = 'failed'
                        cancel(recent, row, now)
                        continue
                    why, kept = stop_dead(settings, agent, row['session'])
                    if kept:  # the fresh session gets a new worktree: say where the old one, with its work, stayed
                        row['kept_worktree'] = kept
                    if why and resumed(settings, agent, row['session']):  # after the last look: its own grace starts over
                        row.update(state='running', why='')
                        book['dead'].pop(agent['name'], None)
                        cancel(recent, row, now)
                        continue
                    if why:
                        row['why'] = why
                        out['result'] = 'failed'
                        cancel(recent, row, now)
                        continue
                why = change_error()
                if why:
                    row['why'] = why
                    out['result'] = 'failed'
                    refused.append(1)
                    cancel(recent, row, now)
                    continue
                if switched_off(settings):  # again: the listing and stop above take long
                    row['why'] = 'starts were switched off since this run began: not started'
                    out['result'] = 'failed'
                    cancel(recent, row, now)
                    continue
                # before the start: one that outlives this run (stopped, or over its time) is still known when the spec changes
                started_as[agent['name']] = {'session': row['session'], 'spec': fingerprint(spec, agent, settings['machine'])}
                try:
                    save_specs()
                except (OSError, SwarmError) as exc:
                    row['why'] = 'could not write %s: %s: not started' % (ENSURE_SPECS, exc)
                    out['result'] = 'failed'
                    cancel(recent, row, now)
                    continue
                session, why, code = start_standing(settings, agent, prompt_copy, row)
                if session is None:
                    row['why'] = shown_refusal(why)
                    out['result'] = 'failed'
                    # before it launched anything: by run itself, or by the session's own second look at its folder (gh may fail
                    # between the two), which comes before the harness
                    refusal = '): agent-start: refused: ' in why or '): agent-start: %s failed: refused at launch: ' % row['session'] in why
                    # a refusal that passes by itself: a hand-started session with the title (closed soon) or agent-start's trust file
                    # kept busy by a running session; they retry at the normal pace. Read on the whole line, and only agent-start's own
                    # words (the whole detail, not a phrase anywhere): the message of a tool it calls may quote them. Not data-group's
                    # "gave no answer": its exit status (2 usage, 6 git unreadable, 1 a crash) does not say it passes
                    detail = why.partition('): agent-start: refused: ')[2]
                    passes = bool(re.fullmatch(
                        r'--title .+ is already the title or name of a running session \(agent-start list\); use another'
                        r'|.+ could not be trusted in .+: its state file stayed busy, a running session keeps writing it \(try again\)',
                        detail, re.DOTALL))
                    book['limited'].pop(agent['name'], None)
                    if code == 3 and why.endswith('[limit]'):  # agent-start's own word for a usage limit: it passes by itself
                        book['limited'][agent['name']] = now
                        limited_accounts.add(account)
                        limited_agents.add(agent['name'])
                    if code == 3:
                        refused_accounts[account] = refused_accounts.get(account, 0) + 1
                    asks = code == 3 or (refusal and not passes)
                    if asks:  # the same cause stays until a person acts (a login, a mark, a folder): ask once an hour
                        book['refused'][agent['name']] = (book['refused'].get(agent['name'], []) + [now])[-ENSURE_ASKS:]
                    # not a failed attempt: the account is logged out or out of quota (3; it starts once that is over, see
                    # asked_later), the lock is held (5), an older agent-start still says its pool is full (4), or agent-start refused
                    # before it launched anything (a content mark, a personal-only folder, a trust file busy)
                    if code in (3, 4, 5) or refusal:
                        cancel(recent, row, now)
                else:
                    row.update(state='started', session=session or row['session'], why='')
                    # an apply that landed during the start (it takes minutes) may have dropped the agent: say so and fail the run, never stop it
                    left = None
                    try:
                        now_current = changed_pointer()
                        if now_current:
                            spec_now = load_current(settings, now_current)
                            report_now, result_now = validate(spec_now.data, spec_now, settings, FILES)
                            if report_now.errors or not any(a['name'] == agent['name'] and a['keepalive']
                                                            for a in result_now.get(settings['machine'], [])):
                                left = 'the applied spec changed meanwhile and no longer declares it'
                    except (OSError, SwarmError, AttributeError, TypeError) as exc:
                        left = 'could not recheck the applied spec (%s)' % exc
                    if left:
                        row['why'] = 'if it should stop: agentd stop %s. It started, but %s' % (row['session'], left)
                        out['result'] = 'failed'
                        say('warning: ' + row['why'], sys.stderr)
                    out['started'] += 1
                    book['dead'].pop(agent['name'], None)
                    book['refused'].pop(agent['name'], None)
                    book['limited'].pop(agent['name'], None)
            for row in out['agents']:
                if row['state'] in ('missing', 'dead') and (row['name'] in limited_agents or book['refused'].get(row['name'])):
                    count('start-refused: limit' if row['name'] in limited_agents else 'start-refused')
            if not save_book():
                out['result'] = 'failed'
        elif not plan_only and not save_book():  # nothing to start: keep the dead-since times (a damaged book keeps none, so none is ever due)
            out['result'] = 'failed'
        for row in out['agents']:
            if row['name'] in broken:
                row['why'] += ('; ' if row['why'] else '') + 'repair the damaged starts list for %s in %s' % (row['name'], ENSURE_STARTS)
        if not enabled and out['result'] == 'ok':
            out['result'] = 'disabled'
        return finish(0 if out['result'] in ('ok', 'disabled') else 1)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-swarm', description='The declared agents of this machine '
                                     '(docs/agent-swarm.md). Only ensure starts a session.')
    parser.add_argument('--config', help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest='cmd')
    p = sub.add_parser('validate', help='check the spec (and, without --syntax-only, this machine\'s facts)')
    p.add_argument('--spec')
    p.add_argument('--syntax-only', action='store_true', help='swarm.yml alone: no prompt files, no host checks')
    p = sub.add_parser('plan', help='what applying the spec would change, compared with the applied snapshot')
    p.add_argument('--spec')
    p.add_argument('--require-apply', action='store_true', help='exit 1 when apply here would refuse the spec (the serial floor), '
                   'so a caller gets a verdict from the exit status, not from the wording of a warning')
    p = sub.add_parser('sign', help='sign the spec digest with a touch key (owner only)')
    p.add_argument('--spec')
    p.add_argument('--key', required=True, help='the touch key (ssh-keygen -f)')
    p.add_argument('--expect-sha256', metavar='DIGEST', action='append', help='sign only a spec whose digest is this (the 64 hex digits after '
                   'digest= in the output of validate): a spec read earlier and changed since is refused before the touch')
    p = sub.add_parser('verify', help='check the spec\'s signature against agent_swarm_allowed_signers')
    p.add_argument('--spec')
    p = sub.add_parser('apply', help='verify, validate and snapshot the spec')
    p.add_argument('--spec')
    p = sub.add_parser('status', help='the applied snapshot, its signature and the spec folder\'s state')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('results', help='paths of an agent\'s result files (never their text)')
    p.add_argument('name')
    p = sub.add_parser('ensure', help='start the standing agents of the applied snapshot that are not running')
    p.add_argument('name', nargs='?', help='only this standing agent; writes no ensure.json')
    p.add_argument('--plan', action='store_true', help='start nothing and write nothing: say what ensure would do')
    p.add_argument('--json', action='store_true')
    p.add_argument('--expect-applied', metavar='DIGEST', help='act only if the applied snapshot is this one (the 64 hex digits status '
                   'shows), so a spec applied after it was read is not started unseen')
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_usage(sys.stderr)
        return 2
    os.umask(0o077)
    if args.config and os.path.lexists(CONFIG):
        say('agent-swarm: --config is for tests; the installed copy reads %s' % CONFIG, sys.stderr)
        return 2
    if getattr(args, 'spec', None):
        args.spec = plain_path(args.spec)
    try:
        settings = load_settings(args.config or CONFIG)
        settings['path'] = args.config or CONFIG
        return {'validate': cmd_validate, 'plan': cmd_plan, 'sign': cmd_sign, 'verify': cmd_verify, 'apply': cmd_apply,
                'status': cmd_status, 'results': cmd_results, 'ensure': cmd_ensure}[args.cmd](args, settings)
    except FileNotFoundError as exc:
        message, status = '%s: %s' % (exc.filename, exc.strerror), 1
    except (SwarmError, OSError) as exc:
        message, status = str(exc), getattr(exc, 'status', 1)
    if args.cmd == 'status' and args.json:  # a caller parsing --json always gets an object
        say(json.dumps({'machine': None, 'errors': [message], 'verified': False, 'agents': []}, sort_keys=True))
    say('agent-swarm: %s' % message, sys.stderr)
    return status


if __name__ == '__main__':
    sys.exit(main())
