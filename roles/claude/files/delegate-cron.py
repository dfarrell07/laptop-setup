#!/usr/bin/env python3
"""delegate-cron: timer-driven `delegate run`s from the owner's signed catalog (docs/delegate-cron.md in laptop-setup).

A systemd user timer (Linux) or a LaunchAgent (macOS) runs `delegate-cron tick` once a minute. The tick starts the runs that
are due and collects the ones that finished; it never waits for a run. It runs no LLM session and starts no agent of its own:
every run goes through `delegate run`, which picks the account, so an exhausted account never stops the schedule. The script
names no account (delegate picks), starts no other program than delegate and ssh-keygen and makes no network call itself.
Only a task that asks for a prefetch, or names a CHECKOUT (one fetch of its GitHub main into our own mirror), loads the sibling module delegate-cron-prefetch.py, which reads PUBLIC GitHub data
(api.github.com and github.com only, with the owner's read-only token file when there is one) into a snapshot folder the
run reads. Every run is read-only (it never asks for write access). Every delegate call carries DELEGATE_SCHEDULED=1 and
every run and pick call a --content class from the catalog. Runs with Ansible's own python (it has PyYAML); Python 3.9
compatible.

    delegate-cron validate | plan | verify | tick | status [--json] | check | hashes
    delegate-cron sign --key KEYFILE [--bump]
    delegate-cron run ID | results [ID] | pause [--elastic] | resume [--elastic]
    delegate-cron token-set | token-check

Exit codes: 0 done, 1 refused or invalid (verify: unsigned, stale or tampered), 2 bad usage.
"""
import argparse
import base64
import contextlib
import datetime
import faulthandler
import errno
import fcntl
import getpass
import hashlib
import importlib.util
import json
import math
import os
import pwd
import re
import secrets
import shutil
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
CATALOG_FILE = 'catalog.yml'
SIG_FILE = 'catalog.yml.sig'
NAMESPACE = 'delegate-cron'  # ssh-keygen -Y namespace and allowed-signers principal
DIGEST_TAG = b'delegate-cron-catalog-v2'  # v2 binds the catalog's generation into what is signed
MAX_FILE = 100000
MAX_TASKS = 60
MAX_DEPTH = 32
ALLOWED_KEY_TYPES = ('sk-ssh-ed25519@openssh.com',)
SK_TYPE = 'sk-ssh-ed25519@openssh.com'
SK_USER_PRESENT = 0x01
KINDS = ('lookup', 'review', 'audit')
CONTENTS = ('open', 'internal', 'personal')  # which accounts may take a run is delegate's rule
ID_RE = re.compile(r'[a-z0-9][a-z0-9-]{0,39}\Z')
HEX_RE = re.compile(r'[0-9a-f]{64}\Z')
PROMPT_RE = re.compile(r'prompts/[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*\Z')
FOLDER_RE = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9._-]{0,39}\Z')
GUARD_RE = re.compile(r'(~/|/)\.?[A-Za-z0-9_][A-Za-z0-9._/-]{0,200}\Z')  # a repository whose hooks guard the run
TARGET_RE = re.compile(r'[a-z0-9][a-z0-9-]{0,30}:[a-z0-9][a-z0-9-]{0,30}\Z')  # an account as `pick` names it
# a confined run reads nothing of the home: a prompt that names a path there would stop at its first step
HOME_PATH_RE = re.compile(r'(?<![\w/.-])(?:~/|\$\{?HOME\}?["\x27]?/|/home/\w|/var/home/\w|/Users/\w)[\w./~-]*')
CHECKOUT_LINE_RE = re.compile(r'CHECKOUT ([A-Za-z0-9._-]+):')
ELASTIC_NAME_RE = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9._-]{0,60}\.(?:txt|md)\Z')
TOP_KEYS = ('version', 'generation', 'settings', 'tasks', 'elastic_sha256')
MAX_GENERATION = 10 ** 9
SETTINGS_KEYS = ('max_runs', 'elastic', 'checkouts')
MAX_CHECKOUTS = 8
ELASTIC_KEYS = ('enabled', 'workers', 'prompts', 'content')
TASK_KEYS = ('id', 'cron', 'prompt', 'sha256', 'kind', 'content', 'timeout_min', 'expect', 'prefetch', 'web', 'guard')
EXPECTS = ('verdict', 'any')  # what a finished run's result must look like; catalog tasks default to verdict
CRON_MACROS = {'@hourly': '0 * * * *', '@daily': '0 0 * * *', '@weekly': '0 0 * * 0'}
CRON_FIELDS = (('minute', 0, 59), ('hour', 0, 23), ('day of month', 1, 31), ('month', 1, 12), ('day of week', 0, 7))
DEFAULT_MAX_RUNS = 2
DEFAULT_TIMEOUT_MIN = 50  # a filler run's limit; the prompts' own budgets are 15, 25 or 35 minutes
STUCK_EXTRA_MIN = 10
COPY_TRIES = 3  # an ok run whose results cannot be copied (a full disk) is looked at again this many ticks before it counts as no-result
CLASSIFY_TIMEOUT = 180  # seconds for the folder classifier: cold on a busy machine it took over 60

PAUSE_FILE = 'paused'  # in the state folder while `pause` holds: a file of its own, so that a tick at work sees it too
ELASTIC_PAUSE_FILE = 'paused-elastic'  # the same for `pause --elastic`: a damaged state.json does not lift it
# failures that say nothing about the file: it is read again at a later tick, never counted as missing or damaged
PASSING_ERRNOS = (errno.EAGAIN, errno.EINTR, errno.EIO, errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.ESTALE)
SLEEP_GAP = 300  # seconds between two ticks that mean the machine slept: that time is not a run's (its own limit stops too)
SCAN_CAP_MIN = 48 * 60  # a tick never looks further back than this
RUN_TIMEOUT = 120  # `delegate run` starts in the background and prints the run directory at once
CALL_TIMEOUT = 60
TICK_DEADLINE = 240  # seconds into a tick after which no new run is started
FAIL_BACKOFF_MIN = (5, 10, 20)
ELASTIC_BACKOFF_MIN = (5, 10, 20, 30)
ELASTIC_COOLDOWN = 60
# results and log cover two weeks with nobody looking: 28 runs of a twice-daily task and their second tries, about 25 filler
# runs and 25 KB of log a day
KEEP_RESULTS = 40
KEEP_ELASTIC_RESULTS = 400
RUNTIMES_FILE = 'runtimes.tsv'
CURSOR_FILE = 'cursor.txt'  # a prompt's resume cursor in its artifacts folder; its `covered:` line says what a run reviewed
HARVESTED_FILE = 'harvested-ok'  # written beside findings.md when the run's answer was recorded ok: its `reported` line is true
FINDINGS_FILE = 'findings.md'  # what a run writes as it goes in its artifacts folder; copied to the result folder
HIT_LIMIT = 0.9  # a run that did not finish ok after this share of its limit is counted as having hit it
LOG_MAX = 500000
LOG_KEEP = 400000
LOG_LINE = 400
LOG_QUIET = 600  # one log line per reason in this many seconds
MAX_RESULT_FILE = 2000000
WALL_YEARS = 8
ENV_KEEP = ('PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'TZ', 'USER', 'LOGNAME')
# The only DELEGATE_* names a child gets besides DELEGATE_SCHEDULED=1, which is always set. A knob such as DELEGATE_WRITE,
# DELEGATE_SHARED_OK or DELEGATE_ALLOW_SUBAGENTS in the timer's environment must not reach a scheduled run: add a name here
# only after reviewing what it changes.
DELEGATE_ENV_KEEP = ()
# ssh-keygen is called by absolute path, never found through PATH: the system copies (owned by root, not group or world
# writable) check a signature; signing may also use a package manager's copy (owned by root or the user), as a touch key's
# helper may live there.
SSH_KEYGEN_PATHS = ('/usr/bin/ssh-keygen', '/bin/ssh-keygen')
SSH_KEYGEN_SIGN_EXTRA = ('/opt/homebrew/bin/ssh-keygen', '/usr/local/bin/ssh-keygen')
TRUSTED_UIDS = (0,)
START_ACTIONS = ('run', 'start')
NO_FILLER = 'no account on this machine may take a filler run'
STOP_CODES = (2, 4)  # delegate run: usage error (a config or scheduler bug), content class refused (a catalog bug)
WAIT_CODE = 3  # delegate run: no allowed account has room: not a failure
EXIT_CATEGORIES = {2: 'usage error', 3: 'no account has room', 4: 'content class refused'}  # never delegate's own words
UNIT_TIMEOUT = 600  # TimeoutStartSec of delegate-cron.service, and the tick's own limit (launchd has none): the longest one can take to die
LAUNCH_GRACE = 300  # seconds a launch that may have started is searched for before it is let go
RUNDIR_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')
RUN_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')  # a run's id: a task id, or elastic-<prompt name>
STAMP_RE = re.compile(r'[0-9]{8}T[0-9]{6}Z(-[0-9]{1,4})?\Z')  # a results/<id>/ folder this script made
STAGED_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.txt\Z')
ITEM_RE = re.compile(r'[a-z0-9-]{1,40}\Z')  # one prefetched item of a task: main, pr123, weekly
TOKEN_FILE = 'github-token'
TOKEN_RE = re.compile(r'[A-Za-z0-9_.-]{8,255}\Z')
PREFETCH_FILE = 'delegate-cron-prefetch.py'
ARTIFACTS_FILE = 'agent_artifacts.py'
ARTIFACTS_BASES = {'jobs': 'jobs', 'elastic': 'elastic-jobs'}  # below the catalog folder
TEST_MARKER = 'test-marker'  # a file in state/ that lets DELEGATE_CRON_TEST_BASE point the fetchers at a local fake
SNAP_KEEP_SECONDS = 7 * 86400
CHECKOUT_KEEP_SECONDS = 86400  # an unused checkout copy is made again when wanted
CHECKOUT_TOTAL_MAX = 2 * 1024 ** 3  # all checkout copies together; the oldest go first, none newer than CHECKOUT_BUSY_SECONDS
CHECKOUT_BUSY_SECONDS = 7200  # a copy this new is kept whatever the total; one a run going may read is kept at any age
SNAP_TOTAL_MAX = 4 * 1024 ** 3  # all snapshots together; the oldest not in use go first
MIRRORS_MAX = 6 * 1024 ** 3  # all cached mirrors together; the least recently fetched go first
MIRROR_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}__[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}\.git\Z')
MIRRORS_FOLDER = 'mirrors-checkout'  # the folder those mirrors are in; a literal, so a tick never loads the fetcher module for it (a test pins it to the module's)
CAP_CHECK_SECONDS = 1800  # sizes are measured this often, not every tick
QUEUE_MAX_AGE = 24 * 3600  # a fetched item that has found no free slot for this long is let go (the next fetch makes it again)
QUEUE_MAX = 20
RATE_WAIT_MIN = 15
ROOM_WAIT_MIN = 5  # between two asks for an account: delegate reads an account's usage at most this often
RECENT_WALL_MIN = 26 * 60  # minutes a fired wall-clock minute is remembered: a fall-back, or a machine carried west, shows it again
CLOCK_STEP_MIN = 60  # a step back of at most this many minutes does not make the scan start again



class CronError(Exception):
    pass


class Later(CronError):
    """Nothing is wrong: there was no time left to try."""


class NoSignature(CronError):
    """`sign` got as far as ssh-keygen and it gave no signature: no touch in time, another key, a PIN. Exit status 3, so that a caller
    can tell what another touch may cure from a refusal."""
    status = 3


class Missing(CronError):
    """A file or folder that does not exist (a missing catalog.yml.sig is a state, not an error)."""


def say(message, stream=None):
    print(message, file=stream or sys.stdout)


NOW = [None]  # tests set the clock here


def now():
    return NOW[0] if NOW[0] is not None else time.time()


# ---- settings ---------------------------------------------------------------------------------------------------------

def load_settings(path):
    try:
        data = json.loads(read_file_nofollow(path, MAX_FILE).decode('utf-8'))
    except (OSError, ValueError, RecursionError, CronError) as exc:
        raise CronError('cannot read the settings %s (%s): make apply CHUNK=delegate_cron NOSUDO=1' % (path, exc))
    if not isinstance(data, dict):
        raise CronError('settings %s is not a JSON object' % path)
    for key in ('catalog_dir', 'allowed_signers', 'home'):
        if not isinstance(data.get(key), str) or not data[key].startswith('/'):
            raise CronError('settings %s: %s is missing or not an absolute path' % (path, key))
    if data.get('delegate') is not None and (not isinstance(data['delegate'], str) or not data['delegate'].startswith('/')):
        raise CronError('settings %s: delegate must be an absolute path' % path)
    return data


# ---- safe file reading ------------------------------------------------------------------------------------------------

def _read_fd(fd, cap, label):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise CronError('%s is not a regular file' % label)
    if info.st_size > cap:
        raise CronError('%s is %d bytes, over the %d-byte cap' % (label, info.st_size, cap))
    chunks, total = [], 0
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > cap:
            raise CronError('%s grew over the %d-byte cap while read' % (label, cap))
    return b''.join(chunks), info


_HOME = {'path': None}  # tests point check_parents at a temporary home here; else the password database's


def home_anchors():
    """The effective user's home folder as the password database spells it and as its real path, never $HOME, which the
    caller sets."""
    home = _HOME['path']
    if home is None:
        try:
            home = pwd.getpwuid(os.geteuid()).pw_dir
        except KeyError:
            raise CronError('uid %d has no entry in the password database: cannot tell its home folder' % os.geteuid())
    anchors = set()
    if not home.startswith('/'):
        return anchors
    for spelling in (home, os.path.realpath(home)):
        parts = [p for p in spelling.split('/') if p not in ('', '.')]
        if spelling.startswith('/') and parts and '..' not in parts:
            anchors.add('/' + '/'.join(parts))
    return anchors


def path_parts(path):
    if not isinstance(path, str) or not path.startswith('/'):
        raise CronError('%s is not an absolute path' % (path,))
    if path == '/':
        return []
    parts = path[1:].split('/')
    if '..' in parts:
        raise CronError('%s has a .. component: name the folder without it' % path)
    if '' in parts or '.' in parts:
        raise CronError('%s is not a plain path (no //, . or trailing /)' % path)
    return parts


def check_system_folder(path, folder, seen):
    """A folder at or above home, or outside it, followed through links: it and every folder of its real path belong to
    root or this user and none is writable by group or others (unless sticky, /tmp)."""
    try:
        own = os.lstat(folder)
        info = os.stat(folder)
    except FileNotFoundError:
        raise Missing('%s: folder %s does not exist' % (path, folder))
    except OSError as exc:
        raise CronError('%s: %s: %s' % (path, folder, exc.strerror))
    if not stat.S_ISDIR(info.st_mode):
        raise CronError('%s: %s is not a folder' % (path, folder))
    if own.st_uid not in (0, os.geteuid()):
        raise CronError('%s: %s belongs to uid %d, neither root nor you' % (path, folder, own.st_uid))
    real = [p for p in os.path.realpath(folder).split('/') if p]
    for i in range(len(real) + 1):
        step = '/' + '/'.join(real[:i])
        if step in seen:
            continue
        try:
            info = os.lstat(step)
        except OSError as exc:
            raise CronError('%s: %s: %s' % (path, step, exc.strerror))
        if not stat.S_ISDIR(info.st_mode):
            raise CronError('%s: %s is not a folder' % (path, step))
        if info.st_uid not in (0, os.geteuid()):
            raise CronError('%s: folder %s on the way belongs to uid %d, neither root nor you' % (path, step, info.st_uid))
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise CronError('%s: folder %s on the way is writable by group or others' % (path, step))
        seen.add(step)


def check_parents(path, create=False):
    """Every folder above path, walked as the kernel will walk it. Strictly below home none may be a symbolic link and
    each must be this user's and not writable by group or others (with create, a missing one is made 0700)."""
    parts = path_parts(path)
    anchors = home_anchors()
    seen = set()
    for i in range(len(parts)):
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
            raise CronError('%s passes through a symbolic link (%s)' % (path, folder))
        if not stat.S_ISDIR(info.st_mode):
            raise CronError('%s: %s is not a folder' % (path, folder))
        owned_private(info, 'folder %s on the way to %s' % (folder, path))


def owned_private(info, label):
    if info.st_uid != os.geteuid():
        raise CronError('%s is not yours' % label)
    if info.st_mode & 0o022:
        raise CronError('%s is writable by group or others (chmod go-w it)' % label)


def read_file_nofollow(path, cap, private=False):
    check_parents(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CronError('%s is a symbolic link' % path)
        if exc.errno == errno.ENOENT:
            raise Missing('%s: %s' % (path, exc.strerror))
        raise
    try:
        data, info = _read_fd(fd, cap, path)
        owned_private(info, 'file ' + path)
        if private and info.st_mode & 0o077:
            raise CronError('%s is not private (chmod 600 it)' % path)
        return data
    finally:
        os.close(fd)


def open_dir_nofollow(path):
    check_parents(path)
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise (Missing if exc.errno == errno.ENOENT else CronError)('%s: %s' % (path, exc.strerror))
    if stat.S_ISLNK(info.st_mode):
        raise CronError('%s is a symbolic link' % path)
    if not stat.S_ISDIR(info.st_mode):
        raise CronError('%s is not a folder' % path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise CronError('%s: %s' % (path, exc.strerror))
    try:
        owned_private(os.fstat(fd), 'folder ' + path)
    except CronError:
        os.close(fd)
        raise
    return fd


def read_in_dir(dirfd, rel, cap, label):
    """The bytes of rel below the open folder dirfd: no component a symbolic link, a regular file of this user's that
    neither group nor others can write, at most cap bytes."""
    parts = rel.split('/')
    fds = []
    try:
        cur = dirfd
        for part in parts[:-1]:
            try:
                cur = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise CronError('%s: %s is a symbolic link or not a folder' % (label, part))
                raise (Missing if exc.errno == errno.ENOENT else CronError)('%s: %s' % (label, exc.strerror))
            fds.append(cur)
            owned_private(os.fstat(cur), 'folder %s of %s' % (part, label))
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise CronError('%s is a symbolic link' % label)
            raise (Missing if exc.errno == errno.ENOENT else CronError)('%s: %s' % (label, exc.strerror))
        fds.append(fd)
        data, info = _read_fd(fd, cap, label)
        owned_private(info, label)
        return data
    finally:
        for fd in reversed(fds):
            os.close(fd)


def list_in_dir(dirfd, rel):
    """The names in the folder rel below dirfd, without following a link on the way."""
    cur, fds = dirfd, []
    try:
        for part in rel.split('/'):
            try:
                cur = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
            except OSError as exc:
                raise (Missing if exc.errno == errno.ENOENT else CronError)('%s: %s' % (rel, exc.strerror))
            fds.append(cur)
        return sorted(os.listdir(cur))
    finally:
        for fd in reversed(fds):
            os.close(fd)


def own_dir(path):
    """A 0700 folder of this user's at path (made if missing), never a symbolic link."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise CronError('%s is not a folder (or is a symbolic link)' % path)
    if info.st_uid != os.geteuid():
        raise CronError('%s is not yours' % path)
    if info.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


# ---- YAML -------------------------------------------------------------------------------------------------------------

class _Loader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        if key_node.tag == 'tag:yaml.org,2002:merge':
            raise CronError('line %d: merge keys (<<) are not allowed' % (key_node.start_mark.line + 1))
        key = loader.construct_object(key_node, deep=True)
        if not isinstance(key, str):
            raise CronError('line %d: every key must be a string' % (key_node.start_mark.line + 1))
        if key in result:
            raise CronError('line %d: duplicate key %s' % (key_node.start_mark.line + 1, key))
        result[key] = loader.construct_object(value_node, deep=True)
    return result


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def parse_yaml(data):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise CronError('%s is not UTF-8' % CATALOG_FILE)
    depth = 0
    try:
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            line = token.start_mark.line + 1
            if isinstance(token, (yaml.BlockMappingStartToken, yaml.BlockSequenceStartToken,
                                  yaml.FlowMappingStartToken, yaml.FlowSequenceStartToken)):
                depth += 1
                if depth > MAX_DEPTH:
                    raise CronError('%s line %d: nested more than %d levels deep' % (CATALOG_FILE, line, MAX_DEPTH))
            elif isinstance(token, (yaml.BlockEndToken, yaml.FlowMappingEndToken, yaml.FlowSequenceEndToken)):
                depth -= 1
            if isinstance(token, yaml.AnchorToken):
                raise CronError('%s line %d: anchors (&) are not allowed' % (CATALOG_FILE, line))
            if isinstance(token, yaml.AliasToken):
                raise CronError('%s line %d: aliases (*) are not allowed (quote a cron expression that starts with *)'
                                % (CATALOG_FILE, line))
            if isinstance(token, yaml.TagToken):
                raise CronError('%s line %d: tags (!) are not allowed' % (CATALOG_FILE, line))
            if isinstance(token, yaml.DirectiveToken):
                raise CronError('%s line %d: directives (%%) are not allowed' % (CATALOG_FILE, line))
        docs = list(yaml.load_all(text, Loader=_Loader))  # noqa: S506 (a SafeLoader subclass)
    except yaml.YAMLError as exc:
        raise CronError('%s does not parse: %s' % (CATALOG_FILE, str(exc).replace('\n', ' ')))
    except RecursionError:
        raise CronError('%s is nested too deeply to read' % CATALOG_FILE)
    except ValueError as exc:
        raise CronError('%s holds a value that cannot be read: %s' % (CATALOG_FILE, str(exc)[:120]))
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise CronError('%s must hold exactly one mapping' % CATALOG_FILE)
    return docs[0]


# ---- cron -------------------------------------------------------------------------------------------------------------

class Cron(object):
    def __init__(self, minutes, hours, doms, months, dows, dom_star, dow_star, clock=False):
        self.minutes, self.hours, self.doms, self.months, self.dows = minutes, hours, doms, months, dows
        self.dom_star, self.dow_star = dom_star, dow_star
        self.clock = clock  # a wildcard minute or hour: follows the clock through a fall-back instead of firing once
        self.sorted_minutes, self.sorted_hours = sorted(minutes), sorted(hours)

    def day_matches(self, day):
        """vixie rule: when both day of month and day of week are restricted either one matches; else both must."""
        dow = (day.weekday() + 1) % 7
        dom_ok, dow_ok = day.day in self.doms, dow in self.dows
        if self.dom_star or self.dow_star:
            return dom_ok and dow_ok
        return dom_ok or dow_ok

    def matches(self, dt):
        return (dt.minute in self.minutes and dt.hour in self.hours and dt.month in self.months
                and self.day_matches(dt))


def parse_field(text, lo, hi, name):
    """(set of values, starts with *). Numbers only: lists, ranges, steps and *; no names, no `a/n` without a range."""
    values = set()
    for item in text.split(','):
        body, step = item, 1
        if '/' in item:
            body, _, step_text = item.partition('/')
            if not re.match(r'[1-9][0-9]{0,2}\Z', step_text):
                raise CronError('%s: bad step in %r' % (name, item))
            step = int(step_text)
        if body == '*':
            first, last = lo, hi
        elif re.match(r'[0-9]{1,2}-[0-9]{1,2}\Z', body):
            first, last = (int(x) for x in body.split('-'))
        elif re.match(r'[0-9]{1,2}\Z', body):
            if '/' in item:
                raise CronError('%s: %r needs a range before the step' % (name, item))
            first = last = int(body)
        else:
            raise CronError('%s: %r is not a number, range, list or *' % (name, item))
        if first < lo or last > hi or first > last:
            raise CronError('%s: %r is outside %d-%d' % (name, item, lo, hi))
        values.update(range(first, last + 1, step))
    return values, text.startswith('*')


def parse_cron(expr):
    if not isinstance(expr, str):
        raise CronError('cron must be a string')
    fields = CRON_MACROS.get(expr, expr).split()
    if len(fields) != 5:
        raise CronError('cron %r needs 5 fields (minute hour day-of-month month day-of-week) or @hourly, @daily, @weekly'
                        % expr)
    parsed = []
    for text, (name, lo, hi) in zip(fields, CRON_FIELDS):
        parsed.append(parse_field(text, lo, hi, name))
    dows = set(0 if v == 7 else v for v in parsed[4][0])
    cron = Cron(parsed[0][0], parsed[1][0], parsed[2][0], parsed[3][0], dows, parsed[2][1], parsed[4][1],
                clock=parsed[0][1] or parsed[1][1])
    if next_after(cron, datetime.datetime(2024, 1, 1)) is None:
        raise CronError('cron %r never fires (within %d years)' % (expr, WALL_YEARS))
    return cron


def next_after(cron, dt):
    """The first scheduled wall-clock minute strictly after dt (naive local), or None within WALL_YEARS years."""
    day = dt.date()
    for offset in range(WALL_YEARS * 366 + 1):
        d = day + datetime.timedelta(days=offset)
        if d.month not in cron.months or not cron.day_matches(d):
            continue
        for hour in cron.sorted_hours:
            for minute in cron.sorted_minutes:
                cand = datetime.datetime(d.year, d.month, d.day, hour, minute)
                if cand > dt:
                    return cand
    return None


def previous_at_or_before(cron, dt):
    """The last scheduled wall-clock minute at or before dt (naive local), or None within WALL_YEARS years."""
    day = dt.date()
    for offset in range(WALL_YEARS * 366 + 1):
        d = day - datetime.timedelta(days=offset)
        if d.month not in cron.months or not cron.day_matches(d):
            continue
        for hour in reversed(cron.sorted_hours):
            for minute in reversed(cron.sorted_minutes):
                cand = datetime.datetime(d.year, d.month, d.day, hour, minute)
                if cand <= dt:
                    return cand
    return None


def wall_key(dt):
    return [dt.year, dt.month, dt.day, dt.hour, dt.minute]


def wall_minute(key):
    dt = datetime.datetime(*key)
    return dt.toordinal() * 1440 + dt.hour * 60 + dt.minute


def wall_history(walls):
    """Fixed fires as [wall minute, epoch minute, length] ranges. Accept the old [wall key, epoch minute] too."""
    if not isinstance(walls, list):
        return []
    recent = []
    for w in walls[-RECENT_WALL_MIN - 1:]:
        if not isinstance(w, list) or len(w) not in (2, 3) or _num(w[1]) is None:
            continue
        if len(w) == 3:
            if _num(w[0], datetime.date.max.toordinal() * 1440 + 1439) is not None and _num(w[2], RECENT_WALL_MIN + 1):
                recent.append(w)
        elif isinstance(w[0], list) and len(w[0]) == 5 and all(is_int(x) for x in w[0]):
            try:
                recent.append([wall_minute(w[0]), w[1], 1])
            except (ValueError, OverflowError):
                pass
    return recent


def occurrences(cron, start_min, end_min, left=None):
    """Scheduled occurrences in the epoch minutes (start_min, end_min], as (epoch minute, wall key), oldest first, by the
    wall clock of the local zone. Fall-back: a fixed-time job (no wildcard minute or hour) fires once for a wall minute the
    clock shows twice, however many other minutes of that hour it also matches; a wildcard job follows the clock.
    Spring-forward: a wall minute the clock skipped fires once, at the first minute after the gap. left: what the wall clock
    showed at start_min when that was earlier than this zone says (the machine was carried east): the same kind of gap."""
    out = []
    prev = left or datetime.datetime.fromtimestamp(start_min * 60)
    done = set()
    for e in range(start_min + 1, end_min + 1):
        dt = datetime.datetime.fromtimestamp(e * 60)
        gap = int((dt - prev).total_seconds() // 60)
        if gap > 1:
            for k in range(1, gap):
                cand = prev + datetime.timedelta(minutes=k)
                if cron.matches(cand):
                    out.append((e, wall_key(cand)))
                    if cron.clock:  # a fixed time counts each one: the caller drops those that already fired
                        break
        if cron.matches(dt):
            key = wall_key(dt)
            if cron.clock or tuple(key) not in done:
                out.append((e, key))
            done.add(tuple(key))
        prev = dt
    return out


# ---- the catalog ------------------------------------------------------------------------------------------------------

class Report(object):
    def __init__(self):
        self.errors, self.warnings = [], []

    def error(self, where, message):
        self.errors.append('%s: %s' % (where, message))

    def warn(self, where, message):
        self.warnings.append('%s: %s' % (where, message))


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def signed_message(hexdigest, generation):
    """What the touch key signs: the catalog's digest and its generation (the catalog also holds the generation, so the
    digest covers it too: a signature for one generation never verifies as another)."""
    return DIGEST_TAG + b' gen:%d sha256:' % generation + hexdigest.encode('ascii') + b'\n'


class Catalog(object):
    def __init__(self, path, raw, data, signature):
        self.path, self.raw, self.data, self.signature = path, raw, data, signature
        self.digest = sha256_hex(raw)
        generation = data.get('generation')
        self.generation = generation if is_int(generation) and 1 <= generation <= MAX_GENERATION else None
        settings = data.get('settings') if isinstance(data.get('settings'), dict) else {}
        self.max_runs = settings.get('max_runs', DEFAULT_MAX_RUNS)
        elastic = settings.get('elastic') if isinstance(settings.get('elastic'), dict) else {}
        self.elastic = {'enabled': elastic.get('enabled', False), 'workers': elastic.get('workers', 1),
                        'prompts': elastic.get('prompts', 'elastic'), 'content': elastic.get('content', 'open')}
        self.checkouts = settings.get('checkouts') if isinstance(settings.get('checkouts'), dict) else {}
        self.tasks = data.get('tasks') if isinstance(data.get('tasks'), list) else []
        self.elastic_names = []
        self.elastic_sha = data.get('elastic_sha256') if isinstance(data.get('elastic_sha256'), dict) else {}
        self.crons = {}
        for task in self.tasks:
            if isinstance(task, dict) and isinstance(task.get('id'), str):
                try:
                    self.crons[task['id']] = parse_cron(task.get('cron'))
                except CronError:
                    pass

    def task(self, task_id):
        for task in self.tasks:
            if isinstance(task, dict) and task.get('id') == task_id:
                return task
        return None

    def elastic_dir(self):
        return 'prompts/' + self.elastic['prompts']


def load_catalog(settings, signature=True):
    fd = open_dir_nofollow(settings['catalog_dir'])
    try:
        raw = read_in_dir(fd, CATALOG_FILE, MAX_FILE, CATALOG_FILE)
        sig = None
        if signature:
            try:
                sig = read_in_dir(fd, SIG_FILE, MAX_FILE, SIG_FILE)
            except Missing:
                sig = None
    finally:
        os.close(fd)
    return Catalog(settings['catalog_dir'], raw, parse_yaml(raw), sig)


def check_keys(report, where, obj, allowed):
    for key in obj:
        if key not in allowed:
            report.error(where, 'unknown key %s (allowed: %s)' % (key, ', '.join(allowed)))


_PREFETCH = {'module': None}


def sibling_module(filename, name):
    """A module installed next to this script. It is the owner's own file like this script, so it is checked like one: a
    plain file, owned by the user or root, not writable by group or others."""
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), filename)
    try:
        info = os.lstat(path)
    except OSError:
        raise CronError('%s is not installed next to the script' % filename)
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (os.geteuid(), 0) or info.st_mode & 0o022:
        raise CronError('%s is not a plain file of yours that only you can write' % filename)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except (SyntaxError, ImportError, OSError) as exc:
        raise CronError('%s cannot be loaded: %s' % (filename, type(exc).__name__))
    return module


_ARTIFACTS = {'module': None}


def artifacts_module():
    if _ARTIFACTS['module'] is None:
        _ARTIFACTS['module'] = sibling_module(ARTIFACTS_FILE, 'agent_artifacts')
    return _ARTIFACTS['module']


def artifacts_key(name, elastic, prompt_path):
    """(kind, folder name) of a run. A filler prompt is keyed by its whole file name: the run id keeps only its start."""
    if not elastic:
        return 'jobs', name
    base = os.path.basename(prompt_path)
    stem = re.sub(r'[^a-z0-9-]', '-', os.path.splitext(base)[0].lower()).lstrip('-')[:30] or 'prompt'
    return 'elastic', '%s-%s' % (stem, sha256_hex(base.encode('utf-8', 'surrogateescape'))[:8])


def artifacts_folders(ctx, kind, name, cls):
    """(kept, staging) of a job, its finished runs published first; None, with the reason logged, when it gets none."""
    try:
        art = artifacts_module()
        account, drive_root = ctx.settings.get('artifacts_account'), ctx.settings.get('drive_root')
        why = art.settings_error(account, drive_root)
        if why:
            raise CronError(why)
        base = os.path.join(ctx.settings['catalog_dir'], ARTIFACTS_BASES[kind])
        kept, staging, note = art.folders(base, kind, name, cls, account, drive_root)
    except Exception as exc:  # no folder never stops a run or a harvest
        ctx.log_once('artifacts:%s' % name, '%s gets no artifacts folder: %s' % (name, one_line(str(exc), 300)))
        return None
    for line in ([note] if note else []) + art.publish(staging, kept):
        ctx.log(one_line(line, 300))
    return kept, staging


def staging_run_dir(ctx, meta):
    """The folder a run writes its artifacts to, from the launch record."""
    return os.path.join(ctx.settings['catalog_dir'], ARTIFACTS_BASES[meta['kind']], meta['name'], 'staging', meta['class'],
                        meta['run'])


def restore_folder_mode(ctx, run):
    """A run is over: its artifacts folder is the scheduler's again. A run that did `chmod 0 .` (or 500) would otherwise hide its
    findings and cursor from the harvest and keep its marker. The mode is set on the folder the parent names, never on what a link
    swapped in: Linux through an O_PATH descriptor, elsewhere with follow_symlinks=False. A failure is only logged: what the folder
    holds is then read as far as it can be, and clear_harvested holds the folder back if a marker may be left."""
    meta = run.get('artifacts')
    if not meta:
        return
    try:
        folder = staging_run_dir(ctx, meta)
        if os.path.realpath(folder) != os.path.abspath(folder):
            return  # reached through a link: nothing is chmodded there
        name = os.path.basename(folder)
        try:
            parent = os.open(os.path.dirname(folder), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return
        try:
            if hasattr(os, 'O_PATH'):
                try:
                    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
                except FileNotFoundError:
                    return  # no folder: nothing to restore (a failed /proc chmod below is not this, and is logged)
                try:
                    os.chmod('/proc/self/fd/%d' % fd, 0o700)
                finally:
                    os.close(fd)
            else:
                try:
                    os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    return  # no folder: nothing to restore
        finally:
            os.close(parent)
    except (OSError, KeyError, ValueError, NotImplementedError) as exc:
        ctx.log('%s: the mode of the run folder is not restored: %s' % (run.get('id'), one_line(str(exc), 200)))


def clear_harvested(ctx, run):
    """Remove a HARVESTED_FILE the run left in its own artifacts folder (a file, a link or a folder): only the scheduler writes it, and
    only after an `ok` harvest. Never follows a link. -> False when one may be left (a folder the mode of which could not be restored):
    what that folder holds is then not published."""
    meta = run.get('artifacts')
    if not meta:
        return True
    try:
        folder = staging_run_dir(ctx, meta)
        if os.path.realpath(folder) != os.path.abspath(folder):
            return False  # reached through a link: nothing is removed there, and the folder is not published
        top = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                os.unlink(HARVESTED_FILE, dir_fd=top)
            except FileNotFoundError:
                return True
            except (IsADirectoryError, PermissionError):  # a folder (Linux: EISDIR, macOS: EPERM): moved out of the name, not walked
                os.rename(HARVESTED_FILE, '%s.left-by-run-%s' % (HARVESTED_FILE, secrets.token_hex(4)), src_dir_fd=top, dst_dir_fd=top)
        finally:
            os.close(top)
    except FileNotFoundError:
        return True
    except (OSError, KeyError) as exc:
        ctx.log('%s: the run folder is not cleared of a harvested-ok: %s' % (run.get('id'), one_line(str(exc), 200)))
        return False
    return True


def mark_harvested(ctx, run):
    """The run's answer reached the results: put HARVESTED_FILE beside its findings.md in its artifacts folder, so that the next run
    counts those findings as reported. A cut run, or one whose answer was lost (`no-result`), gets none: the `reported` line it
    wrote right before answering is then not true. Never follows a link; a run could have left anything."""
    meta = run.get('artifacts')
    if not meta:
        return
    try:
        folder = staging_run_dir(ctx, meta)
        if os.path.realpath(folder) != os.path.abspath(folder):
            return
        top = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.stat(FINDINGS_FILE, dir_fd=top, follow_symlinks=False).st_mode):
                return  # no findings.md, nothing to mark (and no file only for the marker)
            os.close(os.open(HARVESTED_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=top))
        finally:
            os.close(top)
    except FileNotFoundError:
        pass
    except (OSError, KeyError) as exc:  # a marker that is not written only means the findings are given once more
        ctx.log('%s: harvested-ok not written: %s' % (run.get('id'), one_line(str(exc), 200)))


def settle_artifacts(ctx, entry, finished):
    """A run is over. finished: its writer has stopped, so what it left is published. Else it stays where it is."""
    meta = entry.get('artifacts')
    if not meta:
        return
    try:
        art = artifacts_module()
        run = staging_run_dir(ctx, meta)
        if finished:
            if not art.finish(run):  # first: publishing is retried later even if the folders cannot be used now
                ctx.log('%s: %s is reached through a symbolic link and is not published' % (entry['id'], run))
                return
            artifacts_folders(ctx, meta['kind'], meta['name'], meta['class'])
        elif not art.drop_empty(run):
            ctx.log('%s: what the run wrote stays in %s (its writer may still run)' % (entry['id'], run))
    except (CronError, OSError) as exc:
        ctx.log('could not settle the artifacts of %s: %s' % (entry['id'], one_line(str(exc), 300)))


def prefetch_module():
    """The fetcher module installed next to this script, loaded once and checked like the script itself."""
    if _PREFETCH['module'] is None:
        _PREFETCH['module'] = sibling_module(PREFETCH_FILE, 'delegate_cron_prefetch')
    return _PREFETCH['module']


def prefetch_error(spec):
    """Why a task's `prefetch:` mapping is not valid, or None."""
    if not isinstance(spec, dict) or not isinstance(spec.get('fetcher'), str):
        return 'prefetch must be a mapping with a fetcher name'
    try:
        return prefetch_module().params_error(spec['fetcher'], spec)
    except CronError as exc:
        return str(exc)


def validate_schema(cat, report):
    data = cat.data
    check_keys(report, 'catalog', data, TOP_KEYS)
    if data.get('version') != 1 or isinstance(data.get('version'), bool):
        report.error('catalog', 'version must be 1')
    if cat.generation is None:
        report.error('catalog', 'generation must be a whole number 1 to %d (raise it with every change you sign)'
                     % MAX_GENERATION)
    settings = data.get('settings', {})
    if not isinstance(settings, dict):
        report.error('settings', 'must be a mapping')
        settings = {}
    check_keys(report, 'settings', settings, SETTINGS_KEYS)
    if 'max_runs' in settings and not (is_int(settings['max_runs']) and 1 <= settings['max_runs'] <= 4):
        report.error('settings', 'max_runs must be a whole number 1 to 4')
    checkouts = settings.get('checkouts', {})
    if not isinstance(checkouts, dict) or len(checkouts) > MAX_CHECKOUTS:
        report.error('settings.checkouts', 'must be a mapping of at most %d names to directories' % MAX_CHECKOUTS)
    else:
        for name, path in checkouts.items():
            if not (isinstance(name, str) and FOLDER_RE.match(name) and isinstance(path, str) and GUARD_RE.match(path)
                    and '..' not in path.split('/')):
                report.error('settings.checkouts', 'each entry is NAME: /path or ~/path')
    elastic = settings.get('elastic', {})
    if not isinstance(elastic, dict):
        report.error('settings.elastic', 'must be a mapping')
        elastic = {}
    check_keys(report, 'settings.elastic', elastic, ELASTIC_KEYS)
    if 'enabled' in elastic and not isinstance(elastic['enabled'], bool):
        report.error('settings.elastic', 'enabled must be true or false')
    if 'workers' in elastic and not (is_int(elastic['workers']) and 1 <= elastic['workers'] <= 2):
        report.error('settings.elastic', 'workers must be 1 or 2')
    if 'prompts' in elastic and not (isinstance(elastic['prompts'], str) and FOLDER_RE.match(elastic['prompts'])):
        report.error('settings.elastic', 'prompts must be a folder name under prompts/')
    if 'content' in elastic and elastic['content'] not in CONTENTS:
        report.error('settings.elastic', 'content must be one of %s' % ', '.join(CONTENTS))
    tasks = data.get('tasks')
    if not isinstance(tasks, list):
        report.error('catalog', 'tasks must be a list')
        return
    if len(tasks) > MAX_TASKS:
        report.error('catalog', 'at most %d tasks' % MAX_TASKS)
    seen = set()
    for i, task in enumerate(tasks):
        where = 'tasks[%d]' % i
        if not isinstance(task, dict):
            report.error(where, 'must be a mapping')
            continue
        check_keys(report, where, task, TASK_KEYS)
        task_id = task.get('id')
        if not (isinstance(task_id, str) and ID_RE.match(task_id)):
            report.error(where, 'id must match [a-z0-9][a-z0-9-]{0,39}')
        elif task_id == 'elastic':
            report.error(where, 'elastic is reserved for filler results')
        elif task_id in seen:
            report.error(where, 'duplicate id %s' % task_id)
        else:
            seen.add(task_id)
            where = 'task %s' % task_id
        try:
            parse_cron(task.get('cron'))
        except CronError as exc:
            report.error(where, str(exc))
        if not (isinstance(task.get('prompt'), str) and PROMPT_RE.match(task['prompt'])):
            report.error(where, 'prompt must be a plain path under prompts/')
        if not (isinstance(task.get('sha256'), str) and HEX_RE.match(task['sha256'])):
            report.error(where, 'sha256 must be 64 lowercase hex digits')
        if task.get('kind') not in KINDS:
            report.error(where, 'kind must be one of %s' % ', '.join(KINDS))
        if 'content' not in task:
            report.error(where, 'content is required: %s' % ', '.join(CONTENTS))
        elif task['content'] not in CONTENTS:
            report.error(where, 'content must be one of %s' % ', '.join(CONTENTS))
        if 'web' in task and not isinstance(task['web'], bool):
            report.error(where, 'web must be true or false')
        if 'guard' in task and not (isinstance(task['guard'], str) and GUARD_RE.match(task['guard'])
                                    and '..' not in task['guard'].split('/')):
            report.error(where, 'guard must be a directory, as /path or ~/path')
        if task.get('content') == 'personal' and task.get('web') is True and 'guard' not in task:
            report.error(where, 'personal content with web on needs a guard')
        if 'expect' in task and task['expect'] not in EXPECTS:
            report.error(where, 'expect must be one of %s' % ', '.join(EXPECTS))
        if 'timeout_min' in task and not (is_int(task['timeout_min']) and 5 <= task['timeout_min'] <= 60):
            report.error(where, 'timeout_min must be a whole number 5 to 60')
        if 'prefetch' in task:
            problem = prefetch_error(task['prefetch'])
            if problem:
                report.error(where, problem)
            elif task['prefetch'].get('fetcher') == 'jira-issues':
                if task.get('content') != 'internal':
                    report.error(where, 'a jira-issues prefetch needs content: internal (Jira text is not public)')
                if sys.platform == 'darwin':
                    report.error(where, 'jira-issues is not on macOS: the Jira command line is signed in on the ThinkPad only')
    sums = data.get('elastic_sha256', {})
    if not isinstance(sums, dict):
        report.error('elastic_sha256', 'must be a mapping of file name to sha256')
    else:
        for name, digest in sums.items():
            if not ELASTIC_NAME_RE.match(name) or not (isinstance(digest, str) and HEX_RE.match(digest)):
                report.error('elastic_sha256', '%r: want a *.txt or *.md file name and 64 lowercase hex digits' % name)


def prompt_paths(cat, report, where, body):
    """A prompt may only send its run to what a confined run can read."""
    text = body.decode('utf-8', 'replace')
    found = HOME_PATH_RE.search(text)
    if found:
        report.error(where, 'the prompt names %s: a confined run cannot see the home (give it a repository with '
                            'settings.checkouts and name its `CHECKOUT name:` line)' % found.group(0)[:80])
    for name in sorted(set(CHECKOUT_LINE_RE.findall(text))):
        if name not in cat.checkouts:
            report.error(where, 'the prompt names CHECKOUT %s, which settings.checkouts does not declare' % name[:40])


def prompt_problems(cat, report, dirfd):
    """Every task prompt and elastic prompt must be a plain file with the pinned hash."""
    for task in cat.tasks:
        if not isinstance(task, dict) or not isinstance(task.get('prompt'), str) or not PROMPT_RE.match(task['prompt']):
            continue
        where = 'task %s' % task.get('id')
        try:
            body = read_in_dir(dirfd, task['prompt'], MAX_FILE, task['prompt'])
        except CronError as exc:
            report.error(where, str(exc))
            continue
        prompt_paths(cat, report, where, body)
        if isinstance(task.get('sha256'), str) and sha256_hex(body) != task['sha256']:
            report.error(where, 'prompt %s changed: sha256 is %s, the catalog pins %s'
                         % (task['prompt'], sha256_hex(body)[:12], task['sha256'][:12]))
    elastic_problems(cat, report, dirfd)


def elastic_problems(cat, report, dirfd):
    cat.elastic_names.clear()
    if cat.elastic['enabled'] is True and isinstance(cat.elastic['prompts'], str) and FOLDER_RE.match(cat.elastic['prompts']):
        try:
            names = [n for n in list_in_dir(dirfd, cat.elastic_dir()) if n.endswith(('.txt', '.md'))]
        except CronError as exc:
            report.error('elastic', str(exc))
            return
        if not names:
            report.error('elastic', 'enabled, but %s holds no *.txt or *.md prompt' % cat.elastic_dir())
        for name in names:
            pinned = cat.elastic_sha.get(name)
            if pinned is None:
                report.error('elastic', '%s/%s has no entry in elastic_sha256' % (cat.elastic_dir(), name))
                continue
            try:
                body = read_in_dir(dirfd, '%s/%s' % (cat.elastic_dir(), name), MAX_FILE, name)
            except CronError as exc:
                report.error('elastic', str(exc))
                continue
            prompt_paths(cat, report, 'elastic %s' % name, body)
            if sha256_hex(body) != pinned:
                report.error('elastic', '%s changed: sha256 is %s, the catalog pins %s'
                             % (name, sha256_hex(body)[:12], pinned[:12]))
            else:
                cat.elastic_names.append(name)
        for name in cat.elastic_sha:
            if name not in names:
                report.warn('elastic', 'elastic_sha256 names %s, which is not in %s' % (name, cat.elastic_dir()))


def validate(cat, settings, files=True):
    report = Report()
    validate_schema(cat, report)
    if files:
        try:
            fd = open_dir_nofollow(settings['catalog_dir'])
        except CronError as exc:
            report.error('catalog dir', str(exc))
        else:
            try:
                prompt_problems(cat, report, fd)
            finally:
                os.close(fd)
    if not report.errors:
        info = os.lstat(settings['catalog_dir'])
        if info.st_mode & 0o077:
            report.warn('catalog dir', 'mode is %o, not 700' % (info.st_mode & 0o777))
    return report


# ---- signature --------------------------------------------------------------------------------------------------------

def allowed_signers_lines(path):
    """The pinned signer lines, each `delegate-cron namespaces="delegate-cron" TYPE KEY [comment]` with TYPE a touch key
    type and no other option. Anything else fails closed."""
    try:
        text = read_file_nofollow(path, 65536).decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise CronError('cannot read the allowed signers %s (%s)' % (path, exc))
    lines = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        parts = line.split()
        if len(parts) < 4 or parts[0] != NAMESPACE or parts[1] != 'namespaces="%s"' % NAMESPACE:
            raise CronError('%s line %d: not a pinned delegate-cron signer line' % (path, number))
        if parts[2] not in ALLOWED_KEY_TYPES:
            raise CronError('%s line %d: key type %s is not a touch key (%s)'
                            % (path, number, parts[2], ', '.join(ALLOWED_KEY_TYPES)))
        if not re.match(r'AAAA[A-Za-z0-9+/]+={0,3}\Z', parts[3]):
            raise CronError('%s line %d: the key is not base64' % (path, number))
        lines.append(line)
    if not lines:
        raise CronError('no signer is pinned (the pinned touch keys list is empty)')
    return lines


def trusted_ssh_keygen(sign=False):
    """The absolute path of a system ssh-keygen (never one found through PATH, which the caller's environment decides):
    a regular executable owned by root, or for signing also by the user, that no group or other can write.
    The one shared selection: fleet-sign checks before the first touch that both signers pick the same copy; load this file
    (importlib) and call it rather than keeping a copy of the rule. Raises CronError for none."""
    allowed = TRUSTED_UIDS + ((os.getuid(),) if sign else ())
    paths = SSH_KEYGEN_PATHS + (SSH_KEYGEN_SIGN_EXTRA if sign else ())
    if sign and sys.platform == 'darwin':  # Apple's copy cannot use a security key: a package manager's goes first
        paths = SSH_KEYGEN_SIGN_EXTRA + SSH_KEYGEN_PATHS
    for path in paths:
        try:
            info = os.stat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_uid in allowed and not info.st_mode & 0o022 and os.access(path, os.X_OK):
            return path
    raise CronError('no trusted ssh-keygen (a system copy owned by root, not writable by others: %s)'
                    % ', '.join(SSH_KEYGEN_PATHS + (SSH_KEYGEN_SIGN_EXTRA if sign else ())))


def verify_signature(cat, settings):
    """'ok', or raises CronError: catalog.yml.sig must be a signature by a pinned touch key over the catalog's digest and
    generation."""
    if cat.signature is None:
        raise CronError('%s has no %s: sign it (delegate-cron sign --key KEY)' % (cat.path, SIG_FILE))
    if cat.generation is None:
        raise CronError('the catalog has no valid generation: add `generation: N` and sign it (delegate-cron sign --bump)')
    lines = allowed_signers_lines(settings['allowed_signers'])
    keygen = trusted_ssh_keygen()
    with tempfile.TemporaryDirectory(prefix='delegate-cron-') as tmp:
        signers = os.path.join(tmp, 'allowed_signers')
        sig = os.path.join(tmp, 'catalog.sig')
        for target, body in ((signers, ('\n'.join(lines) + '\n').encode('utf-8')), (sig, cat.signature)):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(body)
        try:
            run = subprocess.run([keygen, '-Y', 'verify', '-f', signers, '-I', NAMESPACE, '-n', NAMESPACE, '-s', sig],
                                 input=signed_message(cat.digest, cat.generation), capture_output=True, timeout=30,
                                 env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
        except (OSError, subprocess.SubprocessError) as exc:
            raise CronError('ssh-keygen -Y verify could not run: %s' % exc)
    if run.returncode != 0:
        raise CronError('the signature does not match this catalog and generation by a pinned key (edited since it was '
                        'signed, or another signer; ssh-keygen exit %d)' % run.returncode)
    touch_error = signature_touch_error(cat.signature)
    if touch_error:
        raise CronError('the signature was not made with a touch: %s (sign again and touch the key)' % touch_error)
    return 'ok'


def _sshsig_fields(blob, count):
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
    """None when the SSHSIG holds a touch key's signature with the user-presence flag set, else why not
    (ssh-keygen -Y verify accepts a security key signature made without a touch)."""
    try:
        text = armored.decode('ascii').strip().splitlines()
        if not text or text[0] != '-----BEGIN SSH SIGNATURE-----' or text[-1] != '-----END SSH SIGNATURE-----':
            return 'not an SSH signature'
        blob = base64.b64decode(''.join(text[1:-1]), validate=True)
        if blob[:6] != b'SSHSIG' or struct.unpack('>I', blob[6:10])[0] != 1:
            return 'not an SSHSIG version 1 signature'
        (pub, ns, _reserved, _hash, sigblob), rest = _sshsig_fields(blob[10:], 5)
        if rest or ns != NAMESPACE.encode('ascii'):
            return 'not a delegate-cron signature'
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


def check_generation(state, cat):
    """None, or why the catalog is refused: a signed catalog older than the highest generation accepted before (an earlier
    owner-signed copy put back), or a different catalog at the generation already in use."""
    seen = state.get('generation')
    if not is_int(seen):
        return None
    if cat.generation < seen:
        return ('generation %d is older than the %d accepted before: an earlier signed catalog was put back '
                '(sign the current one with a higher generation)' % (cat.generation, seen))
    if cat.generation == seen and state.get('gen_digest') not in (None, cat.digest):
        return 'generation %d is already used by another catalog: raise generation and sign again' % seen
    return None


def trust_error(settings, state=None):
    """None when the catalog is valid, signed by a pinned touch key and its prompts match; else the reason (one line).
    With the state given, also refuses a replayed older generation and records the one accepted (the caller saves)."""
    try:
        cat = load_catalog(settings)
        verify_signature(cat, settings)
        report = validate(cat, settings)
    except CronError as exc:
        return None, str(exc)
    if report.errors:
        return None, report.errors[0] + (' (+%d more)' % (len(report.errors) - 1) if len(report.errors) > 1 else '')
    if state is not None:
        why = check_generation(state, cat)
        if why:
            return None, why
        state['generation'], state['gen_digest'] = cat.generation, cat.digest
    return cat, None


# ---- log --------------------------------------------------------------------------------------------------------------

def one_line(text, limit=LOG_LINE):
    return re.sub(r'[^\x20-\x7e]+', ' ', str(text)).strip()[:limit]


def stamp(ts=None):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now() if ts is None else ts))


def trim(path):
    if os.path.getsize(path) <= LOG_MAX:
        return
    with open(path, 'rb') as handle:
        lines = handle.read().splitlines(keepends=True)
    kept, size = [], 0
    for line in reversed(lines):
        if size + len(line) > LOG_KEEP:
            break
        kept.append(line)
        size += len(line)
    fd, tmp = tempfile.mkstemp(prefix='.trim.', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(b''.join(reversed(kept)))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def valid_rundir(runs_root, path):
    """Is path a run folder of delegate's: a plain name directly under its runs folder (by name; nothing is touched)?"""
    return (isinstance(path, str) and os.path.dirname(path) == runs_root and RUNDIR_RE.match(os.path.basename(path)) is not None)


def _num(value, hi=4 * 10 ** 9):
    return value if is_int(value) and 0 <= value <= hi else None


def _clean_last(value):
    if not isinstance(value, dict):
        return None
    out = {}
    if isinstance(value.get('outcome'), str):
        out['outcome'] = one_line(value['outcome'], 24)
    for key in ('at', 'for'):
        if _num(value.get(key)) is not None:
            out[key] = value[key]
    for key in ('secs', 'limit_min'):
        if _num(value.get(key)) is not None:
            out[key] = value[key]
    for key in ('run', 'results'):
        out[key] = one_line(value[key], 300) if isinstance(value.get(key), str) else None
    if isinstance(value.get('item'), str) and ITEM_RE.match(value['item']):
        out['item'] = value['item']
    if value.get('verdict') in VERDICTS:
        out['verdict'] = value['verdict']
    return out


def _clean_holder(raw, ints, flags, future):
    """The known counters, flags and `last` of a task's or the elastic state; the rest is dropped."""
    out = {}
    for key in ints:
        if _num(raw.get(key)) is not None:
            out[key] = min(raw[key], future) if key in ('next_try', 'start_try', 'cooldown_until') else raw[key]
    for key in flags:
        if raw.get(key) is True:
            out[key] = True
    last = _clean_last(raw.get('last'))
    if last is not None:
        out['last'] = last
    return out


def task_def(task):
    """A digest of what a task may do (its prompt, fetcher, content class, kind, web and guard): a queued snapshot is started
    only under the definition it was fetched under."""
    parts = {k: task.get(k) for k in ('sha256', 'prefetch', 'content', 'kind', 'web', 'guard')}
    return sha256_hex(json.dumps(parts, sort_keys=True, default=str).encode('utf-8'))


def snap_ok(snap, snap_dir, owner, item):
    """Is snap exactly <snap_dir>/<owner>/<a stamp this script made>/<item>?"""
    if not (isinstance(snap, str) and snap == os.path.normpath(snap) and snap.startswith(snap_dir + os.sep)):
        return False
    parts = snap[len(snap_dir) + 1:].split(os.sep)
    return len(parts) == 3 and parts[0] == owner and STAMP_RE.match(parts[1]) is not None and parts[2] == item


def _clean_item(raw, owner, snap_dir):
    """The item fields of a queue entry or a run (item, snap, commit) in a form safe to act on, or None."""
    item, snap = raw.get('item'), raw.get('snap')
    if not (isinstance(item, str) and ITEM_RE.match(item) and snap_ok(snap, snap_dir, owner, item)):
        return None
    module = prefetch_module()  # outside the try: a module that will not load fails the command, it does not drop entries
    try:
        ops = module.clean_ops(raw.get('commit', []))
    except CronError:
        return None
    if ops is None:
        return None
    return {'item': item, 'snap': snap, 'commit': ops}


def _clean_artifacts(raw):
    """A saved run's artifacts record, safe to build a path from, or None."""
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ('kind', 'name', 'class', 'run')):
        return None
    if raw['kind'] not in ARTIFACTS_BASES or raw['class'] not in CONTENTS:
        return None
    if not (re.match(r'[a-z0-9][a-z0-9-]{0,39}\Z', raw['name']) and re.match(r'[0-9]{8}T[0-9]{6}-[0-9a-f]{6}\Z', raw['run'])):
        return None
    return {k: raw[k] for k in ('kind', 'name', 'class', 'run')}


def _clean_run(raw, runs_root, staged_dir, launching, snap_dir):
    """One running (or, launching, reserved) entry in a form that is safe to act on, or None."""
    if not isinstance(raw, dict):
        return None
    elastic = raw.get('elastic') is True
    run_id = raw.get('id')
    if not isinstance(run_id, str):
        return None
    if elastic and not (run_id.startswith('elastic-') and RUN_ID_RE.match(run_id)):
        return None
    if not elastic and not ID_RE.match(run_id):
        return None
    started = _num(raw.get('at' if launching else 'started'))
    if started is None:
        return None
    timeout = raw.get('timeout_min')
    staged = raw.get('staged')
    if not (isinstance(staged, str) and os.path.dirname(staged) == staged_dir and STAGED_RE.match(os.path.basename(staged))):
        staged = None
    out = {'id': run_id, 'elastic': elastic, 'timeout_min': timeout if is_int(timeout) and 5 <= timeout <= 60
           else DEFAULT_TIMEOUT_MIN, 'staged': staged, 'prompt': one_line(raw['prompt'], 200) if isinstance(raw.get('prompt'), str)
           else '', 'expect': raw['expect'] if raw.get('expect') in EXPECTS else ('any' if elastic else 'verdict')}
    if raw.get('item') is not None:
        fields = _clean_item(raw, run_id, snap_dir) if not elastic else None
        if fields is None:
            return None
        out.update(fields)
        if not (isinstance(raw.get('token'), str) and TOKEN8_RE.match(raw['token'])):
            return None  # a run of a fetched item always has its check token: without one it cannot be told from a stray answer
        out['token'] = raw['token']
    meta = _clean_artifacts(raw.get('artifacts'))
    if meta:
        out['artifacts'] = meta
    if launching:
        if not (isinstance(raw.get('nonce'), str) and re.match(r'[0-9a-f]{12}\Z', raw['nonce'])
                and isinstance(raw.get('sha'), str) and HEX_RE.match(raw['sha']) and _num(raw.get('size')) is not None
                and isinstance(raw.get('real'), (int, float)) and not isinstance(raw['real'], bool)):
            return None
        if elastic and _num(raw.get('index')) is not None:
            out['index'] = raw['index']
        real = raw['real']
        if not 0 <= real <= time.time() + 3600:
            real = time.time()  # NaN, infinity or a time far ahead would never pass the grace test: the grace starts now
        out.update(at=started, nonce=raw['nonce'], sha=raw['sha'], size=raw['size'], real=real, due=_num(raw.get('due')))
        return out
    if not valid_rundir(runs_root, raw.get('dir')):
        return None
    out.update(dir=raw['dir'], started=started)
    for key in ('asleep', 'looked', 'due', 'copy_tries'):
        if _num(raw.get(key)) is not None:
            out[key] = raw[key]
    return out


def clean_state(state, runs_root, staged_dir, snap_dir):
    """The loaded state with only well-formed entries, as (state, number of entries dropped). Nothing in a state file is
    trusted as a path or an identifier: a task id must match ID_RE, a run folder must sit directly in delegate's runs
    folder and a staged prompt in ours, or the entry is dropped."""
    dropped = [0]
    future = int(now()) + 3600
    out = {'v': 1, 'seen': None}
    if _num(state.get('seen')) is not None:
        out['seen'] = state['seen']
    try:
        out['seen_wall'] = wall_key(datetime.datetime(*[int(x) for x in state['seen_wall']][:5]))
    except (KeyError, TypeError, ValueError, OverflowError):
        pass  # none yet, or damaged: the zone counts as unchanged
    for key in ('last_tick', 'generation'):
        if _num(state.get(key)) is not None:
            out[key] = state[key]
    for key in ('paused', 'paused_elastic'):
        if state.get(key) is True:
            out[key] = True
    for key in ('digest', 'gen_digest'):
        if isinstance(state.get(key), str) and HEX_RE.match(state[key]):
            out[key] = state[key]
    logged = state.get('logged') if isinstance(state.get('logged'), dict) else {}
    out['logged'] = {one_line(k, 80): min(v, future) for k, v in logged.items() if isinstance(k, str) and _num(v) is not None}
    out['tasks'] = {}
    tasks = state.get('tasks') if isinstance(state.get('tasks'), dict) else {}
    for task_id, raw in tasks.items():
        if not (isinstance(task_id, str) and ID_RE.match(task_id) and isinstance(raw, dict)):
            dropped[0] += 1
            continue
        st = _clean_holder(raw, ('pending', 'due_since', 'last_fired', 'fails', 'bad', 'next_try', 'start_try', 'last_started_at', 'retried'), (), future)
        queue = []
        for entry in (raw.get('queue') if isinstance(raw.get('queue'), list) else [])[:QUEUE_MAX]:
            fields = _clean_item(entry, task_id, snap_dir) if isinstance(entry, dict) else None
            if fields is None or _num(entry.get('at')) is None:
                dropped[0] += 1
                continue
            fields['at'] = entry['at']
            if isinstance(entry.get('def'), str) and HEX_RE.match(entry['def']):
                fields['def'] = entry['def']
            queue.append(fields)
        if queue:
            st['queue'] = queue
        day = raw.get('items_day')
        if isinstance(day, list) and len(day) == 2 and isinstance(day[0], str) and re.match(r'[0-9]{8}\Z', day[0]) \
                and _num(day[1], 10000) is not None:
            st['items_day'] = [day[0], day[1]]
        if isinstance(raw.get('stopped'), str):
            st['stopped'] = one_line(raw['stopped'], 200)
        if raw.get('recent_walls'):
            st['recent_walls'] = wall_history(raw['recent_walls'])
        if st.get('pending', 0) > future // 60:
            # an occurrence is never far in the future: a crafted state must not make a task run at once, and the wall
            # minutes of such occurrences were never really fired
            del st['pending']
            st['recent_walls'] = [w for w in st.get('recent_walls', []) if w[1] <= future // 60]
        out['tasks'][task_id] = st
    elastic = state.get('elastic') if isinstance(state.get('elastic'), dict) else {}
    out['elastic'] = _clean_holder(elastic, ('skips', 'bad', 'fails', 'index', 'next_try', 'cooldown_until'), ('off', 'no_account'),
                                   future)
    for key, launching in (('running', False), ('launching', True)):
        entries = state.get(key) if isinstance(state.get(key), list) else []
        out[key] = []
        dirs = set()
        for raw in entries:
            entry = _clean_run(raw, runs_root, staged_dir, launching, snap_dir)
            if entry is not None and not launching:
                if entry['dir'] in dirs:
                    entry = None  # one run listed twice would be harvested and counted twice, and hold two slots
                else:
                    dirs.add(entry['dir'])
            if entry is None:
                dropped[0] += 1
            else:
                out[key].append(entry)
    return out, dropped[0]


class Ctx(object):
    """One command's view of the machine: settings, folders, the state and the log."""

    def __init__(self, settings):
        self.settings = settings
        self.root = settings['catalog_dir']
        self.state_dir = os.path.join(self.root, 'state')
        self.results_dir = os.path.join(self.root, 'results')
        self.log_path = os.path.join(self.root, 'log')
        self.staged_dir = os.path.join(self.state_dir, 'staged')
        self.snap_dir = os.path.join(self.state_dir, 'snap')
        # where `delegate run` makes its folders
        self.runs_root = os.path.normpath(os.path.join(settings['home'], '.cache', 'delegate', 'runs'))
        self.pause_path = os.path.join(self.state_dir, PAUSE_FILE)
        self.elastic_pause_path = os.path.join(self.state_dir, ELASTIC_PAUSE_FILE)
        self.state = None
        self.deadline = None  # monotonic time after which a tick starts nothing new (set by tick)
        self.checkout_class = {}  # (checkout name, folder, its remote) -> the class that folder has now: asked once per command
        self.checkout_cache = {}  # (name, folder, its remote) -> (refreshed copy, commit) or the CronError

    def prepare(self):
        check_parents(self.root)
        own_dir(self.state_dir)
        own_dir(self.results_dir)
        own_dir(self.staged_dir)
        own_dir(self.snap_dir)

    def read_token(self):
        """The GitHub token from <catalog folder>/github-token (a private plain file), or None. Never logged or printed."""
        try:
            data = read_file_nofollow(os.path.join(self.root, TOKEN_FILE), 1000, private=True)
        except Missing:
            return None
        text = data.decode('ascii', 'replace').strip()
        return text if TOKEN_RE.match(text) else None

    def prefetch_env(self, github=False):
        """Where the fetchers get their data: GitHub, unless a test (marker file in state/) points both at local fakes."""
        api, git_base, allow_file = 'https://api.github.com', 'https://github.com', False
        override = os.environ.get('DELEGATE_CRON_TEST_BASE')
        if override and os.path.lexists(os.path.join(self.state_dir, TEST_MARKER)):
            parts = override.split(',')
            if len(parts) == 2 and parts[0].startswith('http://127.0.0.1:'):
                api, git_base, allow_file = parts[0], parts[1], True
        home = own_dir(os.path.join(self.state_dir, 'git-home'))
        env = prefetch_module().Env(api, git_base, token=self.read_token() if github else None, allow_file=allow_file, scratch_home=home)
        env.deadline = self.deadline
        return env

    def log(self, message):
        """Never raises for a log that cannot be written: the line goes to stderr, and what the tick was doing goes on."""
        line = '%s %s\n' % (stamp(), one_line(message, LOG_LINE - 21))
        try:
            fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, 'ab') as handle:
                handle.write(line.encode('ascii'))
            trim(self.log_path)
        except OSError:
            try:
                sys.stderr.write('delegate-cron: cannot write the log: ' + line)
            except Exception:  # stderr is gone too (closed, broken, or None): the line is lost, the tick is not
                pass

    def log_once(self, reason, message):
        """One log line per reason in LOG_QUIET seconds (each tick is a new process, so the memory is in the state)."""
        logged = self.state.setdefault('logged', {})
        if now() - logged.get(reason, 0) < LOG_QUIET:
            return
        logged[reason] = int(now())
        self.log(message)

    # -- state
    def state_file(self):
        return os.path.join(self.state_dir, 'state.json')

    def load_state(self, repair=True):
        """The state. repair=False is for a command that only looks, without the lock: nothing is moved or logged (a tick
        may be writing), and a damaged file reads as an empty state with self.damaged set."""
        path = self.state_file()
        state = None
        fresh = False
        self.damaged = False
        try:
            # never wait on a FIFO put there, and never take a link to some other file as the state (ELOOP: moved aside)
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('not a plain file')
                with open(fd, 'rb', closefd=False) as handle:
                    text = handle.read(4000000).decode('utf-8')
            finally:
                os.close(fd)
            state = json.loads(text)
            if not isinstance(state, dict) or not isinstance(state.get('tasks', {}), dict) \
                    or not isinstance(state.get('running', []), list):
                raise ValueError('not a state object')
        except FileNotFoundError:
            state = None
        except (OSError, ValueError, RecursionError, UnicodeDecodeError) as exc:
            if isinstance(exc, OSError) and exc.errno != errno.ELOOP:
                raise  # a failed read says nothing about the contents, including the generation floor
            self.damaged = 'is unreadable: the next tick moves it aside'
            if repair:
                bad = keep_damaged(path)
                state = {'v': 1, 'seen': int(now() // 60)}  # no catch-up from before the damage
                self.state = state
                self.log('state.json was unreadable: moved to %s, catch-up starts from now' % os.path.basename(bad))
                fresh = True
            else:
                state = None
        if state is None:
            state = {'v': 1, 'seen': None}
        elif not fresh:
            state, dropped = clean_state(state, self.runs_root, self.staged_dir, self.snap_dir)
            if dropped and repair:
                self.log('state.json: %d malformed entr%s dropped' % (dropped, 'y' if dropped == 1 else 'ies'))
        for key in ('tasks', 'elastic', 'logged'):
            state.setdefault(key, {})
        for key in ('running', 'launching'):
            state.setdefault(key, [])
        if os.path.lexists(self.pause_path):  # also after a damaged state, or when a tick saved its state over the pause
            state['paused'] = state['paused_elastic'] = True
        if os.path.lexists(self.elastic_pause_path):
            state['paused_elastic'] = True
        self.state = state
        return state

    def save_state(self):
        path = self.state_file()
        tmp = '%s.%d.tmp' % (path, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w') as handle:
                handle.write(json.dumps(self.state, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def task_state(self, task_id):
        return self.state['tasks'].setdefault(task_id, {})


class Lock(object):
    """A non-blocking flock on state/lock; held means another tick or command is working. wait: seconds to retry."""

    def __init__(self, ctx, wait=0):
        self.path = os.path.join(ctx.state_dir, 'lock')
        self.wait = wait
        self.fd = None

    def __enter__(self):
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        end = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return self
            except BlockingIOError:
                if time.monotonic() >= end:
                    os.close(fd)
                    return None
                time.sleep(0.1)

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)


# ---- delegate ---------------------------------------------------------------------------------------------------------

def find_delegate(settings):
    """The delegate to call, resolved once per process: the probe of its usage (scheduled_refusal) and the launch must be the same
    executable, and a second look at PATH could find another one in between."""
    if settings.get('delegate'):
        return settings['delegate'] if os.access(settings['delegate'], os.X_OK) else None
    if settings.get('_delegate_found'):
        return settings['_delegate_found']
    found = shutil.which('delegate')
    if not found:
        home = os.path.join(settings['home'], '.local', 'bin', 'delegate')
        found = home if os.access(home, os.X_OK) else None
    if found:
        settings['_delegate_found'] = os.path.abspath(found)
        return settings['_delegate_found']
    return None


def child_env(settings):
    """An allowlist: the shell's PATH, HOME, locale and the DELEGATE_* names in DELEGATE_ENV_KEEP (none today);
    DELEGATE_SCHEDULED=1 is always set, to mark a call made by the timer (a delegate with the scheduled-call change, its
    repository's PR #194, never uses another person's account for it)."""
    env = {k: os.environ[k] for k in ENV_KEEP + DELEGATE_ENV_KEEP if k in os.environ}
    local = os.path.join(settings['home'], '.local', 'bin')
    env['PATH'] = local + (':' + env['PATH'] if env.get('PATH') else '')
    env['HOME'] = settings['home']
    env['DELEGATE_SCHEDULED'] = '1'
    return env


def delegate_call(settings, argv, timeout, usage=False, run_limit=None):
    """(exit code, stdout, why); -1 when it could not run or ran out of time. Only stdout is ever read (for the run folder
    and `pick`'s JSON); what delegate writes is never logged or stored, so the third value is one of our own words
    ('', 'not installed', 'timed out', 'could not run').

    `usage` is for `check` asking for `--help`, which the real delegate prints on stderr with exit 2: both streams come back
    as stdout, to be searched for a few fixed words and dropped.

    `run_limit` is for `run`: the seconds delegate may let the run take before it kills it (DELEGATE_TIMEOUT)."""
    exe = find_delegate(settings)
    if exe is None:
        return -1, '', 'not installed'
    env = child_env(settings)
    if run_limit:
        env['DELEGATE_TIMEOUT'] = str(run_limit)
    try:
        run = subprocess.run([exe] + argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if usage else subprocess.DEVNULL,
                             timeout=timeout, env=env, cwd=settings['home'])
    except subprocess.TimeoutExpired:
        return -1, '', 'timed out'
    except OSError:
        return -1, '', 'could not run'
    return run.returncode, run.stdout.decode('utf-8', 'replace'), ''


def lists_flag(usage, flag):
    """True when the usage text names the whole flag: `--web-search` does not stand for `--web`."""
    return re.search(r'(?<![\w-])' + re.escape(flag) + r'(?![\w-])', usage) is not None


def call_budget(ctx, limit):
    return limit if ctx.deadline is None else max(0, min(limit, ctx.deadline - time.monotonic()))


def lacking_flags(ctx, argv, command='run'):
    """The flags of argv that a newer delegate brought and the installed `delegate <command>` does not list. A delegate with
    no such command lacks no flag of it."""
    limit = call_budget(ctx, CALL_TIMEOUT)
    if not limit:
        return []
    usage = delegate_call(ctx.settings, [command, '--help'], limit, usage=True)[1]
    if "invalid choice: '%s'" % command in usage or 'unknown command %s;' % command in usage:
        return []
    return [flag for flag in ('--content', '--web', '--guard', '--confine') if flag in argv and not lists_flag(usage, flag)]


SCHEDULED_MARK = 'DELEGATE_SCHEDULED'
SCHEDULED_LINE = re.compile(r'^\s*DELEGATE_SCHEDULED=1:', re.M)  # the usage line delegate prints once it honours the variable


def usage_knows_scheduled(usage):
    return SCHEDULED_LINE.search(usage) is not None


def scheduled_refusal(ctx, command):
    """None when the installed `delegate <command>` prints the `DELEGATE_SCHEDULED=1:` usage line, else why nothing may be
    started. A delegate older than delegate's #194 change ignores the variable, and a scheduled call would then be free to use
    another person's account, so every failure to see the line (not installed, cannot run, no such command, timeout, or an old
    usage) refuses before anything is staged or started; the task backs off and is tried again. Asked once per command and
    tick."""
    known = ctx.__dict__.setdefault('scheduled_known', {})
    if command not in known:
        limit = call_budget(ctx, CALL_TIMEOUT)
        if not limit:
            return 'tick deadline reached'
        code, usage, why = delegate_call(ctx.settings, [command, '--help'], limit, usage=True)
        # missing, cannot run, timed out, or no usage at all (a wrapper whose plugin is gone exits 126 or 127): broken, not old
        ctx.__dict__.setdefault('scheduled_broken', set()).discard(command)
        if why or code in (126, 127) or not usage.strip():
            ctx.scheduled_broken.add(command)
        if why in ('not installed', 'could not run', 'timed out'):
            known[command] = 'delegate %s (cannot read its usage)' % ('is not installed' if why == 'not installed' else
                                                                       'could not run' if why == 'could not run' else 'timed out')
        elif "invalid choice: '%s'" % command in usage or 'unknown command %s;' % command in usage:
            known[command] = 'delegate has no `%s` command (update delegate)' % command
        elif code == -1 or not usage_knows_scheduled(usage):
            known[command] = 'delegate does not know %s (update delegate)' % SCHEDULED_MARK
        else:
            known[command] = None
    return known[command]


def parse_rundir(ctx, out):
    """The run folder `delegate run` printed: its first line, and the `next: delegate wait DIR` line. Each must be a plain
    name directly under delegate's runs folder and a real directory (not a link); when both are there they must agree.
    None otherwise (the start is then looked for by reconcile_launches)."""
    found = []
    match = re.search(r'^\s*next:\s*delegate wait (\S+)\s*$', out, re.M)
    if match:
        found.append(match.group(1))
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    if lines and not lines[0].startswith('next:'):
        found.append(lines[0])
    found = [path for path in found if valid_rundir(ctx.runs_root, path) and real_dir(path)]
    return found[0] if found and len(set(found)) == 1 else None


def real_dir(path):
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


# ---- starting runs ----------------------------------------------------------------------------------------------------

def running_count(state, elastic=None):
    """Runs going, counting those being started (a reservation may be a run that already started)."""
    return len([r for key in ('running', 'launching') for r in state[key]
                if elastic is None or bool(r.get('elastic')) == elastic])


def write_all(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if not written:
            raise OSError('short write')
        view = view[written:]


def stage_prompt(ctx, name, body):
    """Write the prompt to a new, uniquely named file in state/staged/ (created exclusively, never over an existing name
    or through a link, relative to the folder's own descriptor) and make it read-only. -> its path."""
    dirfd = os.open(ctx.staged_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for _attempt in range(8):
            fname = '%s-%d-%s.txt' % (name, int(now()), secrets.token_hex(6))
            try:
                fd = os.open(fname, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dirfd)
            except FileExistsError:
                continue
            try:
                write_all(fd, body)
                os.fchmod(fd, 0o400)
                fd, closing = -1, fd
                os.close(closing)  # a late write error shows here on a network disk
            except BaseException:
                os.unlink(fname, dir_fd=dirfd)  # a part-written prompt: nothing sweeps this folder
                raise
            finally:
                if fd >= 0:
                    os.close(fd)
            return os.path.join(ctx.staged_dir, fname)
    finally:
        os.close(dirfd)
    raise CronError('could not make a new file in %s' % ctx.staged_dir)


def drop_staged(path):
    if path and os.path.basename(os.path.dirname(path)) == 'staged' and STAGED_RE.match(os.path.basename(path)):
        try:
            os.unlink(path)
        except OSError:
            pass


CHECKOUT_NOTE = ('Each CHECKOUT above is a read-only copy of that repository\'s main from GitHub, fetched at the start of this scheduler pass. '
                 'Nothing else of the home can be read.\n\n')


def checkout_path(ctx, path):
    return os.path.join(ctx.settings['home'], path[2:]) if path.startswith('~/') else path


DATA_GROUP_REL = os.path.join('.local', 'libexec', 'agent-start', 'data-group')  # the folder classifier the launcher installs


def checkout_identity(ctx, real, env=None):
    """The GitHub repository (owner/name) the folder's own origin names now, '' for any other origin or when it cannot be read: what the
    classification and the copy are bound to, so a folder whose remote is re-pointed in place is asked about and copied again."""
    try:
        return prefetch_module().checkout_repo(env or ctx.prefetch_env(), real) or ''
    except Exception:
        return ''


def checkout_class(ctx, name, real, ident, env=None):
    """The data class (open, internal or personal) of a checkout's real folder on this machine, as the installed folder
    classifier reads it now: the catalog names a folder but carries no class, and the folder may hold more private data
    than the task may see. `real` is the resolved folder: the one classified is the one copied. Raises CronError for
    anything else (no classifier, one that is not ours or others can write, an old one,
    a guess from the profile alone: --strict makes the helper refuse those, and an older one exits 2 on the flag)."""
    key = (name, real, ident)
    if key in ctx.checkout_class:
        if isinstance(ctx.checkout_class[key], CronError):
            raise ctx.checkout_class[key]
        return ctx.checkout_class[key]
    limit = call_budget(ctx, CLASSIFY_TIMEOUT)
    if not limit:
        raise Later('checkout %s: the tick deadline passed before its folder class was read' % name)
    home = ctx.settings['home']
    helper = os.path.join(home, DATA_GROUP_REL)
    try:
        info = os.lstat(helper)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise OSError('not a file of ours that no one else can write')
        # its own home and a short list of system folders, never the caller's PATH or working folder
        # (the user's own bin comes first: it holds the managed GitHub client guard that stops the GitHub client prompting for a login)
        run_env = {'HOME': home, 'PATH': os.path.join(home, '.local', 'bin') + ':/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin',
               'LANG': 'C.UTF-8'}
        # the classifier runs git inside the owner's checkout, and a checkout's own .git/config can name programs git then runs
        # (core.fsmonitor, a hooks folder): command-line config outranks that file, so these hold whatever the folder says
        run_env.update({'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'core.fsmonitor',
                        'GIT_CONFIG_VALUE_0': 'false', 'GIT_CONFIG_KEY_1': 'core.hooksPath', 'GIT_CONFIG_VALUE_1': os.devnull})
        for var in ('DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR'):  # that guard reaches the user's session bus through these
            if os.environ.get(var):
                run_env[var] = os.environ[var]
        run = subprocess.run([helper, '--dir', real, '--content', '--strict'], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=limit, env=run_env, cwd=home)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        if ctx.deadline is not None and time.monotonic() >= ctx.deadline:
            raise Later('checkout %s: the tick deadline passed during classification' % name)
        ctx.checkout_class[key] = CronError('checkout %s: the folder class could not be read (%s is missing, not ours or did not run)'
                                            % (name, DATA_GROUP_REL))
        raise ctx.checkout_class[key]
    if not call_budget(ctx, CALL_TIMEOUT):
        raise Later('checkout %s: the tick deadline passed during classification' % name)
    if checkout_identity(ctx, real, env) != ident:  # the answer is of the folder as it was read: a remote moved meanwhile is another folder
        raise CronError('checkout %s: the remote of the folder changed while its class was read' % name)
    found = run.stdout.strip()
    if run.returncode != 0 or found not in CONTENTS:
        why = {4: ': only the machine profile supplied a class', 5: ': internal only because a GitHub fork check failed'}
        raise CronError('checkout %s: its folder class is not confirmed (the classifier exited %d%s)'
                        % (name, run.returncode, why.get(run.returncode, '')))
    ctx.checkout_class[key] = found
    return found


def checkout_allowed(found, content):
    """A run may read a folder of public data whatever its mark, and a folder of its own class; never another private
    class (work data in a personal run, personal data in a work run) and never a folder looser than it looks."""
    return found == 'open' or found == content


def checkout_copies(ctx, checkouts, content):
    """[(name, folder, commit)]: a copy of each of the catalog's checkouts as it is on GitHub now. Raises CronError, before anything
    is copied, when a folder's data class is not one the task's content may read; and when a copy was not just fetched from the
    GitHub remote the folder names now. Only a fetch from that remote shows the commit belongs to it: the folder's own origin/main
    may be a ref kept from before the remote was changed (an internal folder re-pointed to a personal remote, say), so a copy of it
    is never given, whatever the class."""
    made = []
    real, ident, found_class, refusal = {}, {}, {}, None
    for name, path in sorted(checkouts.items()):
        if not call_budget(ctx, CALL_TIMEOUT):
            raise Later('checkout %s: the tick deadline passed before its remote was read' % name)
        real[name] = os.path.realpath(checkout_path(ctx, path))  # the folder classified is the folder copied
        ident[name] = checkout_identity(ctx, real[name])
        if not ident[name]:  # nothing a fetch could be bound to: refused before any folder is fetched
            refusal = refusal or CronError('checkout %s: the folder names no readable GitHub remote, so it cannot be given to a run' % name)
            continue
        try:
            found_class[name] = checkout_class(ctx, name, real[name], ident[name])
        except CronError as exc:  # raised once every named folder was asked
            refusal = refusal or exc
            continue
        if not checkout_allowed(found_class[name], content) and not refusal:
            refusal = CronError('checkout %s holds %s data and this task is %s: not given to the run' % (name, found_class[name], content))
    if refusal:
        raise refusal
    for name, path in sorted(checkouts.items()):
        key = (name, real[name], ident[name])  # a link retargeted, or a remote changed, between two tasks of one command is another folder
        try:
            parent = os.path.join(ctx.state_dir, 'checkouts', name)
            own_dir(os.path.dirname(parent))  # each level yours, 0700 and not a link: a copy is read through its path
            own_dir(parent)
            if isinstance(ctx.checkout_cache.get(key), CronError):  # a failure is kept too: no second try in one command
                raise ctx.checkout_cache[key]
            cached = ctx.checkout_cache.get(key)  # fetched once per command
            if cached and real_dir(cached[0]):
                folder, head = cached
                os.utime(folder)
            else:
                info = {}
                budget = None if ctx.deadline is None else max(0, ctx.deadline - time.monotonic())
                if budget == 0:
                    raise Later('checkout %s: the tick deadline passed before its copy was made' % name)
                folder, head = prefetch_module().checkout_snapshot(ctx.prefetch_env(), real[name], parent,
                                                                   ctx.state_dir, info, budget, ident[name])
                if info.get('short'):
                    raise Later('checkout %s: too little of the tick was left for its first fetch' % name)
                if not info.get('refreshed'):
                    raise CronError('its copy could not be refreshed from the GitHub remote of the folder (every checkout needs the '
                                    'fresh fetch: the folder\'s own origin/main may be from before its remote changed)')
            if not real_dir(folder) or os.path.realpath(folder) != os.path.join(os.path.realpath(parent), head):
                raise CronError('the copy of %s is not a plain folder' % name)
            if not call_budget(ctx, CALL_TIMEOUT):
                raise Later('checkout %s: the tick deadline passed before its remote was checked' % name)
            if checkout_identity(ctx, real[name]) != ident[name]:  # asked again at the grant: the remote moved while it was fetched
                raise CronError('the remote of the folder changed while it was copied')
            ctx.checkout_cache[key] = (folder, head)
        except Later:  # no time left: not a failure of the folder, so neither cached nor counted
            raise
        except Exception as exc:  # FetchError and CronError carry our own text; anything else is named by its type only
            if exc is ctx.checkout_cache.get(key):
                raise
            known = type(exc).__name__ in ('FetchError', 'CronError')
            failure = CronError('checkout %s: %s' % (name, one_line(str(exc), 200) if known else type(exc).__name__))
            ctx.checkout_cache[key] = failure
            raise failure
        made.append((name, os.path.realpath(folder), head))  # the prompt and the read grant name the same path
    return made


def checkouts_held_from(ctx, ts):
    """The time from which a checkout copy may be one that a run still going reads (a run that slept can be days old): a copy is
    made, or marked used, in the tick that starts its run."""
    starts = [r['started'] for r in ctx.state.get('running', [])] + [r['at'] for r in ctx.state.get('launching', [])]
    return min(starts + [ts]) - UNIT_TIMEOUT


def prune_checkouts(ctx, ts):
    """Remove checkout copies (and unfinished ones) no run has started on for CHECKOUT_KEEP_SECONDS and none going may read."""
    root = os.path.join(ctx.state_dir, 'checkouts')
    held = checkouts_held_from(ctx, ts)
    if not real_dir(root):
        return
    for name in os.listdir(root):
        folder = os.path.join(root, name)
        if not (FOLDER_RE.match(name) and real_dir(folder)):
            continue
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        for entry in entries:
            path = os.path.join(folder, entry)
            try:
                if not real_dir(path):
                    continue
                if not entry.startswith('.gone-'):
                    if os.lstat(path).st_mtime >= min(held, ts - CHECKOUT_KEEP_SECONDS):
                        continue
                    gone = os.path.join(folder, '.gone-' + entry.lstrip('.'))
                    os.rename(path, gone)  # out of the way first: an interrupted removal leaves no copy under a commit's name
                    path = gone
                shutil.rmtree(path, ignore_errors=True)
            except OSError:
                continue
    prune_checkout_total(ctx, ts, root)


def prune_checkout_total(ctx, ts, root):
    """Keep all checkout copies under CHECKOUT_TOTAL_MAX: past it, remove the oldest copies first, never one a run may still be
    reading (checkouts_held_from) or one newer than CHECKOUT_BUSY_SECONDS. Measured every CAP_CHECK_SECONDS."""
    if now() - ctx.state['logged'].get('checkout-cap-checked', 0) < CAP_CHECK_SECONDS:
        return
    ctx.state['logged']['checkout-cap-checked'] = int(now())
    copies = []
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        folder = os.path.join(root, name)
        if not (FOLDER_RE.match(name) and real_dir(folder)):
            continue
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        for entry in entries:
            path = os.path.join(folder, entry)
            if entry.startswith('.gone-'):
                continue  # prune_checkouts finishes these
            try:
                if real_dir(path):
                    copies.append((os.lstat(path).st_mtime, path, tree_bytes(path)))
            except OSError:
                continue
    total = sum(c[2] for c in copies)
    held = checkouts_held_from(ctx, ts)
    for mtime, path, size in sorted(copies):
        if total <= CHECKOUT_TOTAL_MAX:
            break
        if mtime >= min(held, ts - CHECKOUT_BUSY_SECONDS):
            continue
        try:
            gone = os.path.join(os.path.dirname(path), '.gone-' + os.path.basename(path).lstrip('.'))
            # out of the way first, as prune_checkouts does: an interrupted removal leaves no copy under a commit's name
            os.rename(path, gone)
        except OSError:
            continue
        shutil.rmtree(gone, ignore_errors=True)
        total -= size
        ctx.log('removed the checkout copy %s (all copies were over %d MB)' % (os.path.relpath(path, root), CHECKOUT_TOTAL_MAX >> 20))


def paused_since(ctx, elastic):
    """A tick's start (`run ID` is by hand): paused since the tick began."""
    return ctx.deadline is not None and (os.path.lexists(ctx.pause_path)
                                         or elastic and os.path.lexists(ctx.elastic_pause_path))


def start_run(ctx, name, kind, content, prompt_path, body, timeout_min, elastic, expect='verdict', due=None, item=None,
              web=False, guard=None, target=None, reads=(), checkouts=None):
    """Stage the checked prompt and call `delegate run`. -> (outcome, detail): 'started', 'waiting', 'stopped', 'failed'
    or 'unconfirmed' (delegate may have started a run we could not see: the reservation stays, and reconcile_launches
    adopts it). The reservation is saved before delegate is called, so a crash between its start and ours never leads to
    a second run. The staged file is a copy of the checked prompt; delegate reads it by name, so what a same-user process
    could do between the check and the read is not prevented (see docs/delegate-cron.md). Every run is confined: it reads
    the system, its artifacts folders and `reads` (folders this script made for it), and writes only its run folder."""
    if paused_since(ctx, elastic):
        return 'waiting', 'paused by hand'
    refusal = scheduled_refusal(ctx, 'run')
    if refusal:
        return 'failed', refusal
    named = set(CHECKOUT_LINE_RE.findall(body.decode('utf-8', 'replace')))
    try:
        copies = checkout_copies(ctx, {n: p for n, p in (checkouts or {}).items() if n in named}, content)
    except Later as exc:
        return 'later', str(exc)
    except CronError as exc:
        return 'failed', str(exc)
    if not call_budget(ctx, RUN_TIMEOUT):
        return 'later', 'tick deadline reached'
    if paused_since(ctx, elastic):  # the copies can take minutes
        return 'waiting', 'paused by hand'
    if copies:
        head = ''.join('CHECKOUT %s: %s (origin/main %s)\n' % (n, os.path.realpath(p), sha[:12]) for n, p, sha in copies)
        body = (head + CHECKOUT_NOTE).encode('utf-8', 'surrogateescape') + body
        reads = tuple(reads) + tuple(os.path.realpath(p) for _n, p, _sha in copies)
    # delegate reads the prompt as text and records it with LF line ends: stage those bytes, so that record still matches
    body = body.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
    kind_name = artifacts_key(name, elastic, prompt_path)
    folders = artifacts_folders(ctx, kind_name[0], kind_name[1], content)
    run_dir = None
    if folders:
        try:
            run_dir = artifacts_module().new_run(folders[1])
        except OSError as exc:  # a full or broken disk costs the run its folder, never the run or the tick
            ctx.log('%s gets no artifacts folder: %s' % (name, one_line(str(exc), 300)))
            folders = None
        else:
            run_dir = os.path.realpath(run_dir)  # the prompt names the paths delegate allows, resolved: the run cannot see links
            folders = (os.path.realpath(folders[0]),) + tuple(folders[1:])
            body += artifacts_module().run_block(folders[0], run_dir).encode('utf-8', 'surrogateescape')
    try:
        staged = stage_prompt(ctx, name, body)
    except OSError as exc:  # a full disk costs this start, never the tick: its prunes are what free space
        if run_dir:
            artifacts_module().drop_empty(run_dir)  # delegate started nothing
        return 'failed', 'could not stage the prompt: %s' % one_line(str(exc), 200)
    reservation = {'nonce': secrets.token_hex(6), 'id': name, 'at': int(now()), 'real': time.time(), 'staged': staged,
                   'timeout_min': timeout_min, 'elastic': elastic, 'prompt': prompt_path, 'expect': expect,
                   'size': len(body), 'sha': sha256_hex(body), 'due': due}
    if elastic:
        reservation['index'] = ctx.state['elastic'].get('index', 0) + 1
    if item:
        reservation.update(item)  # item, snap, commit
    if run_dir:
        reservation['artifacts'] = {'kind': kind_name[0], 'name': kind_name[1], 'class': content,
                                    'run': os.path.basename(run_dir)}
    ctx.state['launching'].append(reservation)
    try:
        ctx.save_state()
    except BaseException:  # a full disk: no saved state names these files, and every tick would leave another pair
        drop_staged(staged)
        if run_dir:
            artifacts_module().drop_empty(run_dir)
        raise
    # always: the prompt carries text from outside, so the run never reads the home. A delegate without the flag refuses it.
    argv = ['run', '--kind', kind, '--content', content, '--prompt-file', staged, '--confine']
    for path in reads:
        argv += ['--allow-read', path]
    if folders:
        argv += ['--allow-read', folders[0], '--allow-write', run_dir]
    if not web:  # off unless the signed catalog asks for it
        argv += ['--web', 'off']
    if guard:
        argv += ['--guard', os.path.join(ctx.settings['home'], guard[2:]) if guard.startswith('~/') else guard]
    if target:
        argv += ['--target', target]
    # Checkout preparation can be slow. Check the snapshot at the grant without resolving a substituted link.
    failure = 'failed'
    try:
        if item:
            with cache_dir(ctx, item['snap']) as fd:
                if not os.path.samestat(os.fstat(fd), os.stat(reads[0], follow_symlinks=False)):
                    raise CronError('snapshot changed')
    except (CronError, OSError) as exc:
        failure = 'later' if getattr(exc, 'errno', None) in PASSING_ERRNOS else 'refused'
        code, out, why = -1, '', 'unsafe or missing snapshot'
        ctx.log('task %s: %s' % (name, why))
    else:
        limit = call_budget(ctx, RUN_TIMEOUT)
        if limit:
            code, out, why = delegate_call(ctx.settings, argv, limit, run_limit=60 * timeout_min)
        else:
            failure = 'later'
            code, out, why = -1, '', 'tick deadline reached'
    # A negative subprocess status means a signal. Only our synthetic -1 for a spawn error rules out a worker.
    if code == 0 or code < -1 or (code == -1 and why in ('', 'timed out')):
        rundir = parse_rundir(ctx, out) if code == 0 else None
        if rundir:
            promote_launch(ctx, reservation, rundir)
            ctx.save_state()
            return 'started', rundir
        return 'unconfirmed', 'exit 0 without a usable run folder' if code == 0 else why or 'signal %d' % -code
    ctx.state['launching'].remove(reservation)
    drop_staged(staged)
    if run_dir:
        artifacts_module().drop_empty(run_dir)  # delegate started nothing
    ctx.save_state()
    if code == -1:
        return failure, why
    category = EXIT_CATEGORIES.get(code, 'failed')
    missing = lacking_flags(ctx, argv) if code == 2 else []
    if missing:  # an older delegate: nothing wrong with the task, so it is tried again and not stopped
        return 'failed', 'delegate lacks %s (update delegate)' % ' '.join(missing)
    if code == 2 and guard:  # also what delegate says of a guard it cannot read now (its checkout is being updated): tried again
        return 'failed', 'exit 2 (usage error, or an unusable guard folder)'
    if code == WAIT_CODE:
        return 'waiting', category
    if code in STOP_CODES:
        return 'stopped', 'exit %d (%s)' % (code, category)
    return 'failed', 'exit %d (%s)' % (code, category)


def promote_launch(ctx, reservation, rundir, started=None):
    """A reserved launch is now a known run: move it from `launching` to `running`."""
    state = ctx.state
    if reservation in state['launching']:
        state['launching'].remove(reservation)
    state['running'].append({'id': reservation['id'], 'dir': rundir, 'started': int(started if started else now()),
                             'staged': reservation['staged'], 'timeout_min': reservation['timeout_min'],
                             'elastic': reservation['elastic'], 'prompt': reservation['prompt'],
                             'expect': reservation['expect']})
    for key in ('item', 'snap', 'commit', 'token', 'artifacts', 'due'):
        if reservation.get(key) is not None:
            state['running'][-1][key] = reservation[key]
    consume_launch(ctx, reservation, rundir)


def consume_launch(ctx, res, rundir):
    """The occurrence or queued item a launch was made for is used up, in the same save that makes the run known."""
    if res.get('elastic'):
        el = ctx.state['elastic']
        el.update(index=res.get('index', el.get('index', 0)), skips=0, fails=0, cooldown_until=int(now() + ELASTIC_COOLDOWN))
        return
    st = ctx.task_state(res['id'])
    st['fails'] = 0
    st['start_try' if res.get('item') else 'next_try'] = 0
    st['last'] = {'outcome': 'started', 'at': int(now()), 'run': rundir}
    if res.get('item'):
        st['last']['item'] = res['item']
    st['last_started_at'] = res['at']  # a harvest replaces `last`; saved with the run, so a crash cannot lose it
    if res.get('due') is not None and st.get('pending') == res['due']:
        st['last_fired'] = res['due']
        st['pending'] = None
    if res.get('item') and st.get('queue'):
        left = [q for q in st['queue'] if not (q.get('item') == res.get('item') and q.get('snap') == res.get('snap'))]
        if left:
            st['queue'] = left
        else:
            st.pop('queue', None)


def read_plan(path):
    """A run folder's plan.json as a dict, or None (unreadable, a link, too big or not an object)."""
    try:
        fd = os.open(os.path.join(path, 'plan.json'), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        data, _ = _read_fd(fd, MAX_FILE, 'plan.json')
        plan = json.loads(data.decode('utf-8'))
    except (CronError, OSError, ValueError, RecursionError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)
    return plan if isinstance(plan, dict) else None


def find_launched(ctx, reservation, known):
    """The run folder a reserved launch made, or None: a new folder in delegate's runs folder started just after the
    reservation, from our working folder, whose prompt.md starts with the very bytes staged for it."""
    try:
        names = sorted(os.listdir(ctx.runs_root))
    except OSError:
        return None
    home = ctx.settings['home']
    for name in names:
        path = os.path.join(ctx.runs_root, name)
        if path in known or not RUNDIR_RE.match(name) or not real_dir(path):
            continue
        plan = read_plan(path)
        started = plan.get('started') if plan else None
        if not isinstance(started, (int, float)) or isinstance(started, bool) \
                or not reservation['real'] - 2 <= started <= time.time() + 3600:
            continue
        if plan.get('from') not in (home, os.path.realpath(home)):
            continue
        try:
            fd = os.open(os.path.join(path, 'prompt.md'), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            data, _ = _read_fd(fd, 2 * MAX_FILE, 'prompt.md')  # a queued item's SNAP header comes on top of MAX_FILE
        except CronError:
            continue
        finally:
            os.close(fd)
        if sha256_hex(data[:reservation['size']]) == reservation['sha'] and len(data) >= reservation['size']:
            return path, started
    return None


def reconcile_launches(ctx):
    """Settle the launches that were reserved but not confirmed (a crash, a timeout, an unreadable answer): adopt the run
    folder delegate made, or let the reservation go after LAUNCH_GRACE seconds with no sign of one."""
    state = ctx.state
    if not state['launching']:
        return
    known = set(r['dir'] for r in state['running'])
    keep = []
    for res in list(state['launching']):
        found = find_launched(ctx, res, known)
        if found:
            rundir, started = found
            known.add(rundir)
            promote_launch(ctx, res, rundir, started)
            ctx.log('adopted the run %s of %s (its start was not confirmed)' % (os.path.basename(rundir), res['id']))
        elif time.time() - res['real'] > LAUNCH_GRACE:
            drop_staged(res['staged'])
            settle_artifacts(ctx, res, False)
            holder = ctx.state['elastic'] if res['elastic'] else ctx.task_state(res['id'])
            holder['last'] = {'outcome': 'lost', 'at': int(now()), 'run': None}
            if res.get('item'):
                holder['last']['item'] = res['item']
            note_outcome(ctx, res, 'lost')  # a delegate that hangs (on a login, say) is not called again at once, every time
            ctx.log('no run found for the unconfirmed start of %s: let go' % res['id'])
        else:
            keep.append(res)
    state['launching'] = keep


def backoff_minutes(table, fails):
    return table[min(max(fails, 1), len(table)) - 1]


def try_task(ctx, cat, task, due=None, entry=None):
    """Start one task's run. -> (outcome, detail): the outcome of start_run, or 'refused' when its prompt changed. entry: a
    queued prefetch item; its run gets `SNAP: <folder>` as the first line, then the pinned prompt bytes."""
    st = ctx.task_state(task['id'])
    retry_key = 'start_try' if entry else 'next_try'  # a queued item has its own retry time
    try:
        fd = open_dir_nofollow(ctx.root)
        try:
            body = read_in_dir(fd, task['prompt'], MAX_FILE, task['prompt'])
        finally:
            os.close(fd)
    except (CronError, OSError) as exc:
        if getattr(exc, 'errno', getattr(exc.__context__, 'errno', None)) in PASSING_ERRNOS:
            return 'later', str(exc)
        ctx.log_once('prompt:' + task['id'], 'task %s refused: %s' % (task['id'], exc))
        return 'refused', str(exc)
    if sha256_hex(body) != task['sha256']:
        ctx.log_once('prompt:' + task['id'], 'task %s refused: prompt %s changed since it was signed'
                     % (task['id'], task['prompt']))
        return 'refused', 'prompt changed'
    item = None
    if entry and entry.get('def') != task_def(task):
        ctx.log_once('def:' + task['id'], 'task %s: a fetched item is let go: the task changed since it was fetched' % task['id'])
        return 'refused', 'task changed'
    if entry:
        token = secrets.token_hex(4)
        snap = os.path.join(os.path.realpath(ctx.state_dir), os.path.relpath(entry['snap'], ctx.state_dir))
        body = (SNAP_HEADER % (snap, token, token)).encode('utf-8') + body
        item = {'item': entry['item'], 'snap': entry['snap'], 'commit': entry['commit'], 'token': token}
    outcome, detail = start_run(ctx, task['id'], task['kind'], task['content'], task['prompt'], body,
                                task.get('timeout_min', DEFAULT_TIMEOUT_MIN), False, task.get('expect', 'verdict'), due, item,
                                web=task.get('web', False), guard=task.get('guard'),
                                reads=(snap,) if entry else (), checkouts=cat.checkouts)
    ts = now()
    label = task['id'] + (' item ' + entry['item'] if entry else '')
    if outcome == 'started':
        ctx.log('started %s: %s' % (label, detail))
    elif outcome == 'unconfirmed':
        ctx.log('task %s: delegate run gave no usable run folder (%s): looking for the run next tick' % (label, detail))
    elif outcome == 'waiting':
        st[retry_key] = int(ts + 60 * ROOM_WAIT_MIN)
        ctx.log_once('wait:' + task['id'], 'task %s waiting: no account has room (%s)' % (label, detail))
    elif outcome == 'later':
        ctx.log_once('later:' + task['id'], 'task %s: %s: tried again next tick' % (label, detail))
    elif outcome == 'stopped':
        st['stopped'] = detail
        ctx.log('task %s STOPPED, not retried until resume or a new catalog: %s' % (label, detail))
    else:
        st['fails'] = st.get('fails', 0) + 1
        st[retry_key] = int(ts + 60 * backoff_minutes(FAIL_BACKOFF_MIN, st['fails']))
        ctx.log('task %s start failed (%d in a row), next try in %d min: %s'
                % (label, st['fails'], backoff_minutes(FAIL_BACKOFF_MIN, st['fails']), detail))
    return outcome, detail


# ---- harvest ----------------------------------------------------------------------------------------------------------

RESULT_FILE_RE = re.compile(r'[0-9]{1,3}\.(md|status)\Z')


def result_stamp(path_parent, ts, prefix=''):
    """A free name `<prefix><stamp>` in path_parent, with `-N` after the stamp when one of that second is there; the part
    after the prefix is returned."""
    base = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(ts))
    name, n = base, 1
    while os.path.lexists(os.path.join(path_parent, prefix + name)):
        n += 1
        name = '%s-%d' % (base, n)
    return name


KEEP_DAMAGED = 5


def run_folder_gone(path):
    """Only a certain answer: a passing error says nothing of the folder."""
    try:
        return not stat.S_ISDIR(os.stat(path).st_mode)
    except OSError as exc:
        return exc.errno in (errno.ENOENT, errno.ENOTDIR)


def keep_damaged(path):
    """Move a damaged state file aside as `<path>.bad-<stamp>[-N]` (a second damage in the same second gets its own name) and
    keep only the newest KEEP_DAMAGED of them. Return the new name."""
    folder, prefix = os.path.dirname(path), os.path.basename(path) + '.bad-'
    bad = os.path.join(folder, prefix + result_stamp(folder, now(), prefix))
    os.replace(path, bad)
    try:
        names = [n[len(prefix):] for n in os.listdir(folder) if n.startswith(prefix) and STAMP_RE.match(n[len(prefix):])]
    except OSError:
        return bad
    names = sorted((n for n in names if n != os.path.basename(bad)[len(prefix):]), key=stamp_order)  # the new one is always kept
    for name in names[:max(len(names) - (KEEP_DAMAGED - 1), 0)]:
        try:
            os.unlink(os.path.join(folder, prefix + name))
        except OSError:
            pass
    return bad


def stamp_order(name, ts=None):
    """The sort key of a result folder's name (STAMP_RE), oldest first: its time, then its number within that second (-10 is
    after -9). A name more than a day ahead of now, made while the clock was wrong, sorts before every other: kept as newest it
    would outlive every result made once the clock is right, and each new one would be pruned at once."""
    stamp_text, _, number = name.partition('-')
    try:
        made = datetime.datetime.strptime(stamp_text, '%Y%m%dT%H%M%SZ').replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        made = 0.0
    if made > (now() if ts is None else ts) + 86400:
        made = -1.0
    return (made, int(number) if number.isdigit() else 1, name)


def prune_results(folder, keep, new=None):
    """Keep the newest `keep` result folders. `new`, the one just made, is always one of them: a clock that ran ahead by less
    than a day names older folders after a later time than it."""
    try:
        names = os.listdir(folder)
    except OSError:
        return
    names = sorted((n for n in names if STAMP_RE.match(n) and n != new), key=stamp_order)  # only the folders this script made
    keep -= 1 if new else 0
    for name in names[:max(len(names) - keep, 0)]:
        path = os.path.join(folder, name)
        if real_dir(path):
            shutil.rmtree(path, ignore_errors=True)


VERDICT_RE = re.compile(r'[\s#>*_`-]*VERDICT:')
FAILED_RE = re.compile(r'[\s#>*_`-]*FAILED[*_`]*:')
VERDICTS = ('clean', 'minor', 'blocking')  # what the prompts ask for, mildest first
VERDICT_WORD_RE = re.compile(VERDICT_RE.pattern + r'[\s*_`]*((?ai:%s))\b' % '|'.join(VERDICTS))
TOKEN8_RE = re.compile(r'[0-9a-f]{8}\Z')
# What a prefetch run's prompt starts with: where the snapshot is, and a per-run token the answer must carry, so that an answer
# from a model that never saw this header cannot count as a review.
SNAP_HEADER = ('SNAP: %s\nSNAP-TOKEN: %s\n'
               'Scheduler check: put "[snap %s]" at the end of the first line of your answer, or the answer is recorded as no-result.\n')


def visible(line):
    """Does the line hold a character that can be read: not white space, a control or format character (NUL, an escape, a
    zero-width space) or the mark for a byte that is not UTF-8?"""
    return any(not (ch.isspace() or ch == '\ufffd' or unicodedata.category(ch) in ('Cc', 'Cf')) for ch in line)


def result_ok(expect, texts, token=None):
    """Is a finished run's result real? Every answer file (N.md) must have text; with expect 'verdict' its first non-blank
    line must start with `VERDICT:` (markdown emphasis around it is fine). A run that wrote its findings elsewhere and
    answered with a pointer, or nothing, is lost work: it must not be recorded ok. With a token (a prefetch run) the answer's
    first line must carry `[snap <token>]`."""
    if not texts:
        return False
    for data in texts:
        text = data.decode('utf-8', 'replace').replace('\ufeff', '')
        if not any(visible(line) for line in text.splitlines()):
            return False  # NULs from a crashed write, zero-width marks or bytes that are not UTF-8 are no answer
        first = next(line for line in text.splitlines() if visible(line))
        first = ''.join(ch for ch in first if unicodedata.category(ch) != 'Cf')  # zero-width marks, also inside `**VERDICT`
        if FAILED_RE.match(first):  # the run says it could not do the work: not a result, whatever the task expects
            return False
        if expect == 'verdict' and not VERDICT_RE.match(first):
            return False
        if token and ('[snap %s]' % token) not in first:
            return False
    return True


def worst_verdict(texts):
    """The worst of the answers' verdicts, as one of our own three words, or None. It is all of an answer that status shows."""
    found = []
    for data in texts:
        first = next((line for line in data.decode('utf-8', 'replace').splitlines() if visible(line)), '')
        match = VERDICT_WORD_RE.match(''.join(ch for ch in first if unicodedata.category(ch) != 'Cf'))  # as result_ok reads it
        if match:
            found.append(match.group(1).lower())
    return max(found, key=VERDICTS.index) if found else None


def status_seconds(data):
    """The run time delegate recorded in a N.status file, or None."""
    try:
        value = json.loads(data.decode('utf-8', 'replace').strip().splitlines()[-1]).get('secs')
    except (ValueError, IndexError, AttributeError, RecursionError):
        return None
    return value if _num(value) is not None and 0 <= value < 10 * 86400 else None


def run_time(run, outcome, ts, ran):
    """(seconds the run took, its limit in minutes, whether it hit the limit). delegate's own timing when it wrote one, else
    the time from our start to this harvest (which can be a minute late), without the time the machine slept."""
    limit = run.get('timeout_min', DEFAULT_TIMEOUT_MIN)
    timed = [value for value in ran if value is not None]
    secs = int(max(timed)) if timed else 0
    if secs <= 0:  # no figure, or the 0 delegate writes for a run it stopped: the time from our start to this harvest
        secs = max(0, int(ts - run['started'] - run.get('asleep', 0)))
    elif 0 < run.get('asleep', 0) < secs:  # both are wall-clock times; a sleep longer than the run itself came after it
        secs = min(secs, max(0, int(ts - run['started'] - run['asleep'])))
    return secs, limit, outcome != 'ok' and secs >= HIT_LIMIT * 60 * limit


def copy_findings(ctx, run, dest):
    """Copy what the run wrote to findings.md in its artifacts folder, if anything, to the result folder, so a run that was
    cut keeps its work. -> the number of bytes copied (0 for none). Never follows a link; a run could have left anything."""
    meta = run.get('artifacts')
    if not meta:
        return 0
    try:
        folder = staging_run_dir(ctx, meta)
        if os.path.realpath(folder) != os.path.abspath(folder):
            return 0
        top = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)  # the leaf is opened below this folder itself
        try:
            fd = os.open(FINDINGS_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=top)
        finally:
            os.close(top)
    except (OSError, KeyError):
        return 0
    try:
        if os.fstat(fd).st_nlink != 1:  # a second name for some other file of this user's: never read it
            raise CronError('%s has more than one name' % FINDINGS_FILE)
        data, _ = _read_fd(fd, MAX_RESULT_FILE, FINDINGS_FILE)
    except (CronError, OSError) as exc:  # a side file must not turn an answered run into a failed one
        ctx.log('%s: findings not copied: %s' % (run.get('id'), one_line(str(exc), 200)))
        return 0
    finally:
        os.close(fd)
    if not data.strip():
        return 0
    target = os.path.join(dest, FINDINGS_FILE)
    made = False
    try:
        out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        made = True
        with os.fdopen(out, 'wb') as handle:
            handle.write(data)
    except OSError as exc:
        ctx.log('%s: findings not copied: %s' % (run.get('id'), one_line(str(exc), 200)))
        if made:  # only a file this call made: no half a file that the outcome file does not mention
            try:
                os.unlink(target)
            except OSError:
                pass
        return 0
    return len(data)


def note_runtime(ctx, run, outcome, secs, limit, hit, findings):
    """One line per finished run in runtimes.tsv, so the limits can be set from what runs took (`delegate-cron runtimes`)."""
    path = os.path.join(ctx.root, RUNTIMES_FILE)
    line = '%s\t%s\t%s\t%d\t%d\t%s\t%d\n' % (stamp(), one_line(run['id'], 60).replace('\t', ' '), outcome, secs, limit,
                                               'yes' if hit else 'no', findings)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, 'ab') as handle:
            handle.write(line.encode('ascii'))
        trim(path)
    except OSError:
        pass  # the numbers are for tuning: losing a line costs nothing


RUNTIME_NOTED = 'runtime noted'


def mark_noted(dest):
    """Say in the result folder's outcome file that its runtimes.tsv line is written (a failure here at worst repeats the line)."""
    try:
        fd = os.open(os.path.join(dest, 'outcome'), os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'a') as handle:
            handle.write(RUNTIME_NOTED + '\n')
    except OSError:
        pass


def harvested_before(folder, run, outcome):
    """{'dest', 'outcome', 'secs', 'limit', 'hit', 'findings', 'noted', 'verdict'} of a complete result folder this script
    already made for this very run (its `outcome` file names the run's folder), or None. A harvest copies the results and only
    then saves the state; when that save fails (a full disk) the next tick harvests the run again. A folder recorded `stuck` is
    not reused for a run that has since ended: the answer it brought is copied to a folder of its own, and that run
    has two runtimes lines (the stuck one, then its real end)."""
    try:
        names = sorted((n for n in os.listdir(folder) if STAMP_RE.match(n)), reverse=True)
    except OSError:
        return None
    wanted = 'run %s' % run['dir']
    for name in names:
        try:
            fd = os.open(os.path.join(folder, name, 'outcome'), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            data, _ = _read_fd(fd, MAX_FILE, 'outcome')
        except (CronError, OSError):
            continue
        finally:
            os.close(fd)
        lines = data.decode('utf-8', 'replace').splitlines()
        if len(lines) < 3 or wanted not in lines[1:4] or lines[0] not in ('ok', 'failed', 'stuck', 'no-result'):
            continue
        if lines[0] == 'stuck' and outcome != 'stuck':
            continue
        found = {'dest': os.path.join(folder, name), 'outcome': lines[0], 'secs': 0,
                 'limit': run.get('timeout_min', DEFAULT_TIMEOUT_MIN), 'hit': False, 'findings': 0, 'noted': False, 'verdict': None}
        for line in lines:
            key, _, value = line.partition(' ')
            if key in ('seconds', 'limit_min') and value.isdigit():
                found['secs' if key == 'seconds' else 'limit'] = int(value)
            elif key == 'hit_limit':
                found['hit'] = value == 'yes'
            elif key == 'findings' and value.split(' ')[0].isdigit():
                found['findings'] = int(value.split(' ')[0])
            elif key == 'verdict' and value in VERDICTS and lines[0] == 'ok':
                found['verdict'] = value  # status and results show it as they did after the first harvest
            elif line == RUNTIME_NOTED:
                found['noted'] = True
        return found
    return None


def copy_results(ctx, run, outcome, ts, last=False):
    """Copy the run's result files to results/<id>/<UTC stamp>/ and keep the newest KEEP_RESULTS of them.
    -> (folder, outcome): an 'ok' run whose answer is empty or not what the task expects comes back 'no-result'.
    A copy that fails leaves no half-written folder (one with no `outcome` file) for the next try to sit beside."""
    made = []
    try:
        return _copy_results(ctx, run, outcome, ts, made, last)
    except (OSError, CronError):
        if made and not os.path.lexists(os.path.join(made[0], 'outcome')):
            shutil.rmtree(made[0], ignore_errors=True)
        raise


def _copy_results(ctx, run, outcome, ts, made, last):
    group = 'elastic' if run.get('elastic') else run['id']
    if not (group == 'elastic' or ID_RE.match(group)):
        raise CronError('not a task id: %s' % one_line(group, 40))
    folder = own_dir(os.path.join(ctx.results_dir, group))
    if run.get('item'):
        if not ITEM_RE.match(run['item']):
            raise CronError('not an item name: %s' % one_line(run['item'], 40))
        folder = own_dir(os.path.join(folder, run['item']))  # results/<id>/<item>/<stamp>/
    earlier = harvested_before(folder, run, outcome)
    if earlier:  # a harvest whose state could not be saved (a full disk): the same run is not copied and counted twice
        run['secs'], run['hit_limit'], run['verdict'] = earlier['secs'], earlier['hit'], earlier['verdict']
        if not earlier['noted']:
            note_runtime(ctx, run, earlier['outcome'], earlier['secs'], earlier['limit'], earlier['hit'], earlier['findings'])
            mark_noted(earlier['dest'])
        return earlier['dest'], earlier['outcome']
    dest = os.path.join(folder, result_stamp(folder, ts))
    os.mkdir(dest, 0o700)
    made.append(dest)
    texts = []
    wanted, got = set(), set()  # the answer files (N.md) that a finished run should have, and those read
    ran = []  # the seconds delegate timed each answer at (its N.status files)
    try:
        names = sorted(os.listdir(run['dir']))
    except OSError as exc:
        if exc.errno in PASSING_ERRNOS and not last:
            raise
        names = []
    for name in names:
        if not RESULT_FILE_RE.match(name):
            continue
        src = os.path.join(run['dir'], name)
        wanted.add(name[:name.index('.')])
        try:
            fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno in PASSING_ERRNOS and not last:
                raise
            continue
        try:
            data, _ = _read_fd(fd, MAX_RESULT_FILE, src)
        except CronError:
            continue
        except OSError as exc:
            if exc.errno in PASSING_ERRNOS and not last:
                raise
            continue
        finally:
            os.close(fd)
        out = os.open(os.path.join(dest, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(out, 'wb') as handle:
            handle.write(data)
        if name.endswith('.md'):
            texts.append(data)
            got.add(name[:name.index('.')])
        else:
            ran.append(status_seconds(data))
    findings = copy_findings(ctx, run, dest)
    if outcome == 'ok' and wanted - got:
        outcome = 'no-result'  # an answer file that is missing or could not be read is not hidden by another that is fine
    if outcome == 'ok' and not result_ok(run.get('expect') or ('any' if run.get('elastic') else 'verdict'), texts, run.get('token')):
        outcome = 'no-result'
    secs, limit, hit = run_time(run, outcome, ts, ran)
    run['secs'], run['hit_limit'] = secs, hit
    run['verdict'] = worst_verdict(texts) if outcome == 'ok' else None
    if outcome == 'ok' and any('cover' in op['data'] for op in run.get('commit', [])):
        # Publication moves the staging folder. Keep the cursor decision with the result for harvest replay.
        covered = prefetch_module().cursor_tokens(read_cursor(ctx, run))
        replace_file(os.path.join(dest, 'covered'), '\n'.join(sorted(covered)).encode('utf-8'), 0o600)
    # the outcome file first, whole (written aside, then renamed), and the runtimes line after it, marked in that file once
    # written: a tick that dies between the two leaves a folder the next harvest reuses and adds the one missing line to
    tmp = os.path.join(dest, '.outcome.tmp')
    out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(out, 'w') as handle:
        handle.write('%s\nid %s\nrun %s\nstarted %s\nended %s\n' % (outcome, run['id'], run['dir'], stamp(run['started']),
                                                                    stamp(ts)))
        handle.write('seconds %d\nlimit_min %d\nhit_limit %s\n' % (secs, limit, 'yes' if hit else 'no'))
        if not any(ran):
            handle.write('timing estimated\n')
        if findings:
            handle.write('findings %d bytes%s\n' % (findings, ' (the answer is missing: these are what the run wrote)'
                                                    if outcome != 'ok' else ''))
        if run['verdict']:
            handle.write('verdict %s\n' % run['verdict'])
        if run.get('item'):
            handle.write('item %s\n' % run['item'])
    os.rename(tmp, os.path.join(dest, 'outcome'))
    note_runtime(ctx, run, outcome, secs, limit, hit, findings)
    mark_noted(dest)
    prune_results(folder, KEEP_ELASTIC_RESULTS if run.get('elastic') else KEEP_RESULTS, os.path.basename(dest))
    return dest, outcome


def run_figures(run):
    """What copy_results measured, for the `last` record ({} when the results were not copied)."""
    if 'secs' not in run:
        return {}
    return {'secs': run['secs'], 'limit_min': run.get('timeout_min', DEFAULT_TIMEOUT_MIN),
            **({'verdict': run['verdict']} if run.get('verdict') else {})}


def note_outcome(ctx, run, outcome):
    """A failed or result-less run backs the next start off (5, 10, 20 minutes; elastic 5, 10, 20, 30); an ok run clears it."""
    holder = ctx.state['elastic'] if run.get('elastic') else ctx.task_state(run['id'])
    if outcome in ('failed', 'no-result', 'stuck', 'lost'):
        holder['bad'] = holder.get('bad', 0) + 1
        table = ELASTIC_BACKOFF_MIN if run.get('elastic') else FAIL_BACKOFF_MIN
        retry = 'start_try' if outcome == 'lost' and run.get('item') and 'nonce' in run else 'next_try'
        holder[retry] = max(holder.get(retry, 0), int(now() + 60 * backoff_minutes(table, holder['bad'])))
        due = run.get('due')  # none for elastic, a fetched item (the next fetch makes it again) and a run started by hand
        if outcome in ('failed', 'no-result') and due is not None and holder.get('pending') is None and holder.get('retried') != due:
            holder['pending'] = holder['retried'] = due  # once more: the next fire of a weekly task is a week away
    elif outcome == 'ok':
        holder['bad'] = 0


def read_cursor(ctx, run):
    """The text of the cursor.txt the run left in its artifacts folder ('' for none or any trouble). Never follows a link."""
    meta = run.get('artifacts')
    if not meta:
        return ''
    try:
        folder = staging_run_dir(ctx, meta)
        if os.path.realpath(folder) != os.path.abspath(folder):
            ctx.log('%s: cursor not read: the artifacts folder is behind a link' % run.get('id'))
            return ''
        top = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(CURSOR_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=top)
        finally:
            os.close(top)
    except (OSError, KeyError):
        return ''
    try:
        if os.fstat(fd).st_nlink != 1:
            return ''
        data, _ = _read_fd(fd, MAX_RESULT_FILE, CURSOR_FILE)
        return data.decode('utf-8', 'replace')
    except (CronError, OSError):
        return ''
    finally:
        os.close(fd)


def record_reviewed(ctx, run, dest=None):
    """An ok run of a prefetched item: remember what it reviewed (the head it saw), so the next fetch starts from there. A
    run that did not end ok records nothing, and its item is fetched again."""
    try:
        module = prefetch_module()
        covered = None
        if any('cover' in op['data'] for op in run['commit']):
            if dest:
                data = read_file_nofollow(os.path.join(dest, 'covered'), 3 * MAX_RESULT_FILE)
                covered = set(data.decode('utf-8').splitlines())
            else:
                covered = module.cursor_tokens(read_cursor(ctx, run))
        module.apply_commit(ctx.state_dir, run['commit'], covered)
    except Exception as exc:  # a fetch module bug or a full disk must not stop the harvest of the other runs
        ctx.log('could not record what %s item %s reviewed: %s' % (run['id'], run.get('item'), type(exc).__name__))


def harvest(ctx):
    """Look at every running run: `delegate status DIR` (0 ok, 1 failed, 124 running). A finished one is copied and
    recorded; one that is still going after its limit is over is recorded stuck and let go (never killed). delegate may give a
    run two full limits: one whose account ran out part way is started again on the next account."""
    still = []
    for run in ctx.state['running']:
        run['started'] = min(run['started'], int(now()))  # the clock was ahead when it started
        # since the last look at this run, or its start: no time counts twice. Not since `last_tick`, the end of a tick: the
        # machine may have slept inside that tick, after its look
        gap = now() - run.get('looked', run['started'])
        if gap > SLEEP_GAP or gap < 0:  # below 0 the clock was put back: what the jump ahead added is taken off again
            run['asleep'] = max(0, run.get('asleep', 0) + int(gap))
        run['looked'] = int(now())
        code, _out, why = delegate_call(ctx.settings, ['status', run['dir']], CALL_TIMEOUT)
        age = now() - run['started'] - run.get('asleep', 0)
        outcome = {0: 'ok', 1: 'failed'}.get(code)
        if outcome is None:
            limit = 60 * (2 * run.get('timeout_min', DEFAULT_TIMEOUT_MIN) + STUCK_EXTRA_MIN)
            if code == 2 and run_folder_gone(run['dir']):
                outcome = 'lost'
            elif age > limit and code not in (126, 127) and why not in ('not installed', 'could not run'):
                outcome = 'stuck'  # a delegate that is missing or cannot run says nothing of the run: asked again until it is back
            else:
                if code not in (124,):
                    ctx.log_once('status:' + run['dir'], 'delegate status %s gave exit %d'
                                 % (os.path.basename(run['dir']), code))
                still.append(run)
                continue
        if code in (0, 1):
            restore_folder_mode(ctx, run)  # before anything of the run's folder is read
        dest = None
        if outcome in ('ok', 'failed', 'stuck'):
            try:
                dest, outcome = copy_results(ctx, run, outcome, now(), run.get('copy_tries', 0) + 1 >= COPY_TRIES)
            except (OSError, CronError) as exc:
                ctx.log('could not copy the results of %s: %s' % (run['id'], exc))
                run['copy_tries'] = run.get('copy_tries', 0) + 1
                if run['copy_tries'] < COPY_TRIES:
                    still.append(run)  # copied at a later tick: the fire is not run a second time
                    continue
                if outcome == 'ok':
                    outcome = 'no-result'  # an answer that could not be read is not a good one
        if outcome == 'ok' and run.get('commit'):
            record_reviewed(ctx, run, dest)
        note_outcome(ctx, run, outcome)
        if not clear_harvested(ctx, run):  # whatever the outcome: a run cannot vouch for its own answer
            ctx.log('%s: not published: a harvested-ok could not be removed from %s' % (run['id'], run['artifacts'].get('run')))
        else:
            expect = run.get('expect') or ('any' if run.get('elastic') else 'verdict')
            if outcome == 'ok' and (expect == 'verdict' or run.get('verdict')):  # filler is `ok` with any text: it needs a VERDICT
                mark_harvested(ctx, run)
            settle_artifacts(ctx, run, code in (0, 1))
        drop_staged(run.get('staged'))
        if not run.get('elastic'):
            ctx.task_state(run['id'])['last'] = {'outcome': outcome, 'at': int(now()), 'run': run['dir'],
                                                 'results': dest, **run_figures(run)}
            if run.get('item'):
                ctx.task_state(run['id'])['last']['item'] = run['item']
        else:
            ctx.state['elastic']['last'] = {'outcome': outcome, 'at': int(now()), 'run': run['dir'], 'results': dest,
                                            **run_figures(run)}
        ctx.log('%s %s: %s%s' % ('elastic run' if run.get('elastic') else 'task ' + run['id']
                                 + (' item ' + run['item'] if run.get('item') else ''), outcome,
                                 os.path.basename(run['dir']), ' -> ' + dest if dest else ''))
    ctx.state['running'] = still


# ---- the tick ---------------------------------------------------------------------------------------------------------

def scan_clock(ctx, cat, ts):
    """Register the scheduled occurrences since the last scan as each task's `pending` one (a newer supersedes an older)."""
    state = ctx.state
    now_min = int(ts // 60)
    seen = state.get('seen')
    now_wall = wall_key(datetime.datetime.fromtimestamp(now_min * 60))
    if seen is None:
        state['seen'], state['seen_wall'] = now_min, now_wall  # first tick ever: no history to catch up
        return
    if 0 < seen - now_min <= CLOCK_STEP_MIN:
        # A small step back (an NTP correction): everything up to `seen` was already registered, so nothing is scanned
        # again until the clock gets past it, and an occurrence not run yet still runs.
        ctx.log_once('clock-step', 'the clock stepped back %d min: the occurrences up to the old time are not repeated'
                     % (seen - now_min))
        return
    if seen > now_min:
        # The clock went back (a correction, a bad battery or an NTP step). Scanning from a `seen` in the future would find
        # nothing until the clock caught up, and a `pending` from that future would run at once: start again from here.
        state['seen'], state['seen_wall'] = now_min, now_wall
        for task in cat.tasks:
            st = ctx.task_state(task['id'])
            # a wall minute from the future was fired by a clock that was wrong: it must not hide the real one
            st['recent_walls'] = [[wall, e, min(n, now_min - e + 1)] for wall, e, n in st.get('recent_walls', []) if e <= now_min]
            if st.get('pending') is not None and st['pending'] > now_min:
                # it never ran: it is due again when the clock gets there
                st['pending'] = None
            if st.get('pending') is None and st.get('due_since') is not None and cat.crons.get(task['id']) is not None:
                # a real fire that one from the future replaced before it ran (last_fired is then older) is still due
                real = previous_at_or_before(cat.crons[task['id']], datetime.datetime.fromtimestamp(now_min * 60))
                e = int(time.mktime(real.timetuple()) // 60) if real is not None else 0
                if e > max(st['due_since'], st.get('last_fired', 0)):
                    st['pending'] = e
        ctx.log_once('clock-back', 'the clock went back %d min: the scan restarts from now' % (seen - now_min))
        return
    start = max(seen, now_min - SCAN_CAP_MIN)
    if now_min <= start:
        return
    # the wall clock at the last scan, when the time zone has changed since to one further east: the wall minutes it skipped
    # were never shown to a scan, and a task due in them still runs once
    left = datetime.datetime(*state['seen_wall']) if state.get('seen_wall') else None
    if left is not None and not datetime.timedelta(0) < datetime.datetime.fromtimestamp(seen * 60) - left <= datetime.timedelta(hours=26):
        left = None  # the same zone, one further west (recent_walls covers that), or no real wall clock
    for task in cat.tasks:
        cron = cat.crons.get(task['id'])
        st = ctx.task_state(task['id'])
        if cron is None:
            continue
        found = occurrences(cron, start, now_min, left if start == seen else None)
        if start > seen and not found:
            # a long absence: the minute scan covers only the last SCAN_CAP_MIN, and this task did not fire inside it; the
            # latest occurrence before that still counts (the task runs once, however long the machine was off)
            older = previous_at_or_before(cron, datetime.datetime.fromtimestamp(start * 60))
            if older is not None:
                e = int(time.mktime(older.timetuple()) // 60)
                if e > seen or (left is not None and older > left):
                    found = [(max(e, seen + 1), wall_key(older))]
        recent = []
        if not cron.clock:
            # Compare against the previous scan before trimming: a long sleep can span the whole window.
            previous = st.get('recent_walls', [])
            found = [(e, wall_minute(key)) for e, key in found]
            found = [(e, w) for e, w in found if not any(a <= w < a + n for a, _, n in previous)]
            for wall, e, n in previous:
                skip = max(0, now_min - RECENT_WALL_MIN - e)
                if skip < n:
                    recent.append([wall + skip, e + skip, n - skip])
        superseded = []
        if found and st.get('pending') is None:
            st['due_since'] = seen  # nothing before this minute waits: what comes after it has not run while one is pending
        for e, key in found:
            if not cron.clock and e >= now_min - RECENT_WALL_MIN:
                if recent and recent[-1][0] + recent[-1][2] == key and recent[-1][1] + recent[-1][2] == e:
                    recent[-1][2] += 1
                else:
                    recent.append([key, e, 1])
            if st.get('pending') is not None and st['pending'] != e:
                superseded.append(st['pending'])
            st['pending'] = e
        if superseded:
            ctx.log('task %s: %d earlier occurrences (from %s) were superseded by a later one'
                    % (task['id'], len(superseded), stamp(superseded[0] * 60)))
        st['recent_walls'] = recent
    state['seen'], state['seen_wall'] = now_min, now_wall


def snap_parent(ctx, task_id):
    return own_dir(os.path.join(ctx.snap_dir, task_id))


@contextlib.contextmanager
def cache_dir(ctx, path):
    """Open every component below state/ relative to its parent, without following links."""
    fd = open_dir_nofollow(ctx.state_dir)
    try:
        for part in os.path.relpath(path, ctx.state_dir).split(os.sep):
            if part == '..':
                raise CronError('outside the cache')
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def drop_cache(ctx, path):
    if not path:
        return False
    try:
        with cache_dir(ctx, os.path.dirname(path)) as parent:
            if sys.version_info < (3, 11):  # rmtree gained dir_fd in 3.11
                here = os.open('.', os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fchdir(parent)
                    shutil.rmtree(os.path.basename(path))
                finally:
                    os.fchdir(here)
                    os.close(here)
            else:
                shutil.rmtree(os.path.basename(path), dir_fd=parent)
        return True
    except (CronError, OSError):
        return False


def fetch_task(ctx, task, ts, due=None):
    """Run a task's fetcher and queue what it found. -> (outcome, detail): 'fetched' (the items are queued), 'nothing-to-do',
    'waiting' (GitHub's rate limit: tried again later) or 'fetch-failed' (backed off like a failed start)."""
    st = ctx.task_state(task['id'])
    spec = dict(task['prefetch'])
    name = spec.pop('fetcher')
    day = time.strftime('%Y%m%d', time.gmtime(ts))
    used = st['items_day'][1] if st.get('items_day') and st['items_day'][0] == day else 0
    cap = spec.get('max_items_per_day')
    limit = max(0, cap - used) if cap is not None else None
    # counted as failed and saved before the fetch: one that dies with the tick (the unit's time limit) is backed off too
    fails = st.get('fails', 0)
    st['fails'] = fails + 1
    st['next_try'] = int(now() + UNIT_TIMEOUT + 60 * backoff_minutes(FAIL_BACKOFF_MIN, fails + 1))
    ctx.save_state()
    snap_root = None
    try:
        parent = snap_parent(ctx, task['id'])
        path = os.path.join(parent, result_stamp(parent, ts))
        os.mkdir(path, 0o700)
        snap_root = path
        pf = prefetch_module()
        result = pf.run_fetcher(ctx.prefetch_env(github=name != 'jira-issues'), name, spec, ctx.state_dir, snap_root, task['id'], limit)
    except Exception as exc:  # FetchError and RateLimited carry fixed text; anything else is reported by its type only
        drop_cache(ctx, snap_root)
        if type(exc).__name__ == 'RateLimited':
            st['fails'] = fails  # not a failure
            st['next_try'] = int(now() + 60 * RATE_WAIT_MIN)
            st['last'] = {'outcome': 'waiting', 'at': int(ts), 'run': None}
            ctx.log_once('rate:' + task['id'], 'task %s waiting: rate limited or the source is unavailable, next try in %d min'
                         % (task['id'], RATE_WAIT_MIN))
            ctx.save_state()
            return 'waiting', 'rate limited'
        # CronError (no module, a token file that is not private) and FetchError carry our own fixed text
        known = isinstance(exc, CronError) or type(exc).__name__ == 'FetchError'
        detail = one_line(str(exc), 200) if known else type(exc).__name__
        st['next_try'] = int(now() + 60 * backoff_minutes(FAIL_BACKOFF_MIN, st['fails']))  # from the failure, not the tick
        st['last'] = {'outcome': 'fetch-failed', 'at': int(ts), 'run': None}
        ctx.log('task %s fetch failed (%d in a row), next try in %d min: %s'
                % (task['id'], st['fails'], backoff_minutes(FAIL_BACKOFF_MIN, st['fails']), detail))
        ctx.save_state()
        return 'fetch-failed', detail
    st['fails'] = 0
    st['next_try'] = 0
    busy = set(r.get('item') for key in ('running', 'launching') for r in ctx.state[key]
               if r['id'] == task['id'] and r.get('item'))
    queue, skipped_busy = [], False
    for item in result.items:
        path = os.path.join(snap_root, item.name)
        if not (ITEM_RE.match(item.name) and item.path == path and real_dir(path)) or item.name in busy:
            skipped_busy = skipped_busy or item.name in busy
            if ITEM_RE.match(item.name) and item.path == path:
                drop_cache(ctx, path)
            continue
        ops = prefetch_module().clean_ops(item.commit)
        if ops is None:
            drop_cache(ctx, path)
            continue
        queue.append({'item': item.name, 'snap': path, 'commit': ops, 'at': int(ts), 'def': task_def(task)})
    if due is not None:
        st['last_fired'], st['pending'] = due, None
    queue = queue[:QUEUE_MAX]
    if not queue:
        drop_cache(ctx, snap_root)
        note = result.note or ('skipped: still running' if skipped_busy else 'no new items')
        st['last'] = {'outcome': 'nothing-to-do', 'at': int(ts), 'run': None}
        ctx.log_once('nothing:' + task['id'], 'task %s: nothing to do (%s)' % (task['id'], one_line(note, 120)))
        ctx.save_state()
        return 'nothing-to-do', note
    st['queue'] = queue
    st['items_day'] = [day, used + len(queue)]
    ctx.log('task %s fetched %d item(s): %s' % (task['id'], len(queue), ' '.join(q['item'] for q in queue)))
    ctx.save_state()
    return 'fetched', ' '.join(q['item'] for q in queue)


def process_queues(ctx, cat, ts, deadline, only=None):
    """Start the queued prefetch items of each task as slots allow (of the task `only` alone, for `run ID`: a slot it frees
    is not given to another task's item). An item that waited QUEUE_MAX_AGE is let go."""
    state = ctx.state
    for task_id, st in state['tasks'].items():
        keep = []
        for entry in st.get('queue', []):
            if ts - entry['at'] > QUEUE_MAX_AGE and not any(r.get('snap') == entry['snap'] for r in state['launching']):
                drop_cache(ctx, entry['snap'])
                st['last'] = {'outcome': 'expired', 'at': int(ts), 'run': None, 'item': entry['item']}
                ctx.log('task %s item %s waited over %d h for a run: let go (the next fetch makes it again)'
                        % (task_id, entry['item'], QUEUE_MAX_AGE // 3600))
            else:
                keep.append(entry)
        if keep:
            st['queue'] = keep
        else:
            st.pop('queue', None)
    outcomes = []
    if state.get('paused'):
        return outcomes
    for task in sorted(cat.tasks, key=lambda t: min((waiting_since(ctx.task_state(t['id']), q)
                                                     for q in ctx.task_state(t['id']).get('queue', [])), default=0)):
        st = ctx.task_state(task['id'])
        if not task.get('prefetch') or st.get('stopped') or ts < st.get('start_try', 0) or only not in (None, task['id']):
            continue
        for entry in list(st.get('queue', [])):
            if running_count(state) >= cat.max_runs:
                ctx.log_once('cap', 'waiting: %d runs going (max_runs %d)' % (running_count(state), cat.max_runs))
                return outcomes
            if time.monotonic() > deadline:
                ctx.log_once('deadline', 'tick deadline reached: the rest starts next tick')
                return outcomes
            if any(r['id'] == task['id'] and r.get('item') == entry['item'] for key in ('running', 'launching')
                   for r in state[key]):
                continue  # the same item is being reviewed (a fetch made it again): this one waits for that run
            outcome, _detail = try_task(ctx, cat, task, None, entry)
            outcomes.append(outcome)
            if outcome == 'refused':
                st['queue'].remove(entry)
                drop_cache(ctx, entry['snap'])
            if outcome == 'waiting':
                break  # no account has room for this task's kind: its other items would hear the same, other tasks may not
            if outcome in ('stopped', 'failed', 'later'):
                break
        if not st.get('queue'):
            st.pop('queue', None)
    return outcomes


def cache_folders(ctx, root, pattern):
    """Yield each matching plain folder with its descriptor open for measurement."""
    try:
        with cache_dir(ctx, root) as parent:
            for name in os.listdir(parent):
                if not pattern.match(name):
                    continue
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                except OSError:
                    continue
                try:
                    yield os.path.join(root, name), fd, os.fstat(fd).st_mtime
                finally:
                    os.close(fd)
    except (CronError, OSError):
        return


def snapshots(ctx):
    live = {os.path.dirname(q['snap']) for st in ctx.state['tasks'].values() for q in st.get('queue', [])}
    live.update(os.path.dirname(r['snap']) for key in ('running', 'launching') for r in ctx.state[key] if r.get('snap'))
    for folder, _, _mtime in cache_folders(ctx, ctx.snap_dir, ID_RE):
        for path, fd, mtime in cache_folders(ctx, folder, STAMP_RE):
            yield path, fd, mtime, path in live


def prune_snapshots(ctx, ts):
    for path, _fd, mtime, live in snapshots(ctx):
        if not live and ts - mtime > SNAP_KEEP_SECONDS and drop_cache(ctx, path):
            ctx.log('removed the snapshot %s (older than %d days)' % (os.path.relpath(path, ctx.snap_dir), SNAP_KEEP_SECONDS // 86400))


def tree_bytes(path, dir_fd=None):
    total = 0
    for _base, _dirs, files, fd in os.fwalk(path, dir_fd=dir_fd):
        for name in files:
            try:
                total += os.stat(name, dir_fd=fd, follow_symlinks=False).st_size
            except OSError:
                pass
    return total


def prune_caches(ctx, ts):
    """Keep snapshots and mirrors under their total caps: past the cap, remove the oldest snapshot folders no queued item or
    run uses, then the least recently fetched mirrors (a mirror is only a cache: the next fetch rebuilds it, and a lost review
    ref just means a full diff next time). Measured every CAP_CHECK_SECONDS."""
    if now() - ctx.state['logged'].get('caps-checked', 0) < CAP_CHECK_SECONDS:
        return
    ctx.state['logged']['caps-checked'] = int(now())
    folders = [(mtime, path, tree_bytes('.', fd), live) for path, fd, mtime, live in snapshots(ctx)]
    total = sum(f[2] for f in folders)
    for _mtime, path, size, live in sorted(folders):
        if total <= SNAP_TOTAL_MAX:
            break
        if live or not drop_cache(ctx, path):
            continue
        total -= size
        ctx.log('removed the snapshot %s (all snapshots were over %d MB)' % (os.path.relpath(path, ctx.snap_dir), SNAP_TOTAL_MAX >> 20))
    root = os.path.join(ctx.state_dir, MIRRORS_FOLDER)  # the only mirrors that are written
    mirrors = []
    for path, fd, fetched in cache_folders(ctx, root, MIRROR_RE):
        try:
            fetched = os.stat('FETCH_HEAD', dir_fd=fd, follow_symlinks=False).st_mtime
        except FileNotFoundError:
            pass
        except OSError:
            continue
        mirrors.append((fetched, path, tree_bytes('.', fd)))
    total = sum(m[2] for m in mirrors)
    for mtime, path, size in sorted(mirrors):
        if total <= MIRRORS_MAX:
            break
        if ts - mtime < 3600:
            continue  # fetched within the hour: a fetch may be using it
        if not drop_cache(ctx, path):
            continue
        total -= size
        ctx.log('removed the mirror %s (all mirrors were over %d MB)' % (os.path.basename(path), MIRRORS_MAX >> 20))


def queued_longer(ctx, cat):
    """Whether a fetched item has waited longer than any due run, of the tasks that would start one now. A batch waits anew from
    each start of its task, so that it takes turns with the clock tasks."""
    ts = now()
    states = [(task, ctx.task_state(task['id'])) for task in cat.tasks]
    states = [(task, st) for task, st in states if could_start(st, ts)]
    queued = [waiting_since(st, q) for _task, st in states for q in st.get('queue', [])]
    # `pending` moves to each newer occurrence: the oldest one still waiting is the minute after `due_since`
    due = [(st['due_since'] + 1 if st.get('due_since') is not None else st['pending']) * 60 for task, st in states
           if st.get('pending') is not None and not task.get('prefetch')]
    return bool(queued) and bool(due) and min(queued) < min(due)


def waiting_since(st, entry):
    return max(entry['at'], st.get('last_started_at', 0))


def process_clock(ctx, cat, ts, deadline):
    state = ctx.state
    # the longest without a start first: a task due every minute cannot keep another from the slot it frees
    for task in sorted(cat.tasks, key=lambda t: ctx.task_state(t['id']).get('last_fired', 0)):
        st = ctx.task_state(task['id'])
        pending = st.get('pending')
        if pending is None:
            continue
        # No time limit: a run that fell due while the machine was off still starts when it is back, once.
        if st.get('stopped'):
            continue
        if task.get('prefetch'):
            if st.get('queue') or st.get('next_try', 0) > ts or time.monotonic() > deadline:
                continue  # earlier items still wait for a slot, or a fetch failed lately
            fetch_task(ctx, task, ts, pending)
            continue
        if any(r['id'] == task['id'] and not r.get('elastic') for r in state['launching']):
            continue  # a start of this task is not confirmed yet: it is settled (adopted or let go) before another is made
        going = [r for r in state['running'] if r['id'] == task['id'] and not r.get('elastic')]
        if any(r.get('copy_tries') for r in going):
            continue  # the worker finished; copying its answer does not consume another occurrence
        if any(r.get('due') is not None and r['due'] == st.get('retried') for r in going):
            continue  # the second try of an older fire: this one starts after it, or its failure would cost two fires
        if going:
            st['last'] = {'outcome': 'skipped-overlap', 'at': int(ts), 'run': None, 'for': pending * 60}
            st['last_fired'] = pending
            st['pending'] = None
            ctx.log('task %s skipped the run due %s: the previous run is still going' % (task['id'], stamp(pending * 60)))
            continue
        if running_count(state) >= cat.max_runs:
            ctx.log_once('cap', 'waiting: %d runs going (max_runs %d)' % (running_count(state), cat.max_runs))
            continue
        if st.get('next_try', 0) > ts:
            continue
        if time.monotonic() > deadline:
            ctx.log_once('deadline', 'tick deadline reached: the rest starts next tick')
            break
        try_task(ctx, cat, task, pending)


def pick_says_go(obj):
    """`delegate pick --json`: go only on action run/start; an empty `targets` list means nothing is spare."""
    if not isinstance(obj, dict):
        return False
    if 'targets' in obj and not obj['targets']:
        return False
    if 'action' in obj:
        return obj['action'] in START_ACTIONS
    return bool(obj.get('targets'))


def elastic_skip(ctx, el, reason):
    el['skips'] = el.get('skips', 0) + 1
    wait = backoff_minutes(ELASTIC_BACKOFF_MIN, el['skips'])
    el['next_try'] = int(now() + 60 * wait)
    ctx.log_once('elastic-skip', 'elastic skipped, next look in %d min: %s' % (wait, reason))


def could_start(st, ts):
    """Is work of this task held up by nothing but a slot? Not when the task is stopped, or waits for an account or a retry:
    that can last days (an account of its content class out of budget) and must not hold the filler too."""
    if st.get('stopped'):
        return False
    return bool((st.get('queue') and st.get('start_try', 0) <= ts)
                or (st.get('pending') is not None and not st.get('queue') and st.get('next_try', 0) <= ts))


def process_elastic(ctx, cat, ts, deadline):
    state, el = ctx.state, ctx.state['elastic']
    cfg = cat.elastic
    if not cfg['enabled'] or state.get('paused') or state.get('paused_elastic') or el.get('off'):
        return
    if any(r.get('elastic') for r in state['launching']):
        return  # rotation is undecided until the previous launch is adopted or released
    if running_count(state, True) >= cfg['workers'] or running_count(state) >= cat.max_runs - 1:
        return  # the last free slot is kept for the clock tasks
    if any(could_start(ctx.task_state(t['id']), ts) for t in cat.tasks):
        return  # clock work is due and waits for a slot: it goes first, elastic only uses what is spare
    if ts < el.get('cooldown_until', 0) or ts < el.get('next_try', 0) or time.monotonic() > deadline:
        return
    good = cat.elastic_names
    if not good:
        elastic_skip(ctx, el, 'no usable prompt')
        return
    refusal = scheduled_refusal(ctx, 'pick')
    if refusal:
        if 'pick' in ctx.__dict__.get('scheduled_broken', ()):
            el['fails'] = el.get('fails', 0) + 1  # a broken delegate, as below; an old one asks for an update in the log
        elastic_skip(ctx, el, refusal)
        return
    limit = call_budget(ctx, CALL_TIMEOUT)
    if not limit:
        return
    code, out, _why = delegate_call(ctx.settings, ['pick', '--kind', 'review', '--content', cfg['content'], '--json',
                                                   '--web', 'off', '--confine'], limit)
    if code == 2 and lacking_flags(ctx, ['--content', '--web', '--confine'], 'pick'):
        elastic_skip(ctx, el, 'delegate lacks --content, --web or --confine (update delegate)')
        return
    if code == 2:
        el['off'] = True
        ctx.log('elastic OFF: this delegate has no usable `pick` (exit 2)')
        return
    try:
        obj = json.loads(out) if code == 0 else None
    except ValueError:
        obj = None
    el['no_account'] = isinstance(obj, dict) and obj.get('accounts') == []  # it looked at none: no reset will change that
    if not isinstance(obj, dict):
        # a signed-out or broken delegate (exit 1, 126, 127, a timeout, no JSON) is not "nothing spare": counted, so that a
        # streak of them is a watcher finding (`elastic.fails`) and not a filler that is silently idle for ever
        el['fails'] = el.get('fails', 0) + 1
        elastic_skip(ctx, el, 'pick exit %d' % code if code else 'pick printed no answer')
        return
    if not pick_says_go(obj):
        el['fails'] = 0  # a delegate that answers no is working
        elastic_skip(ctx, el, NO_FILLER if el['no_account'] else 'nothing spare')
        return
    target = obj.get('target')
    if not (isinstance(target, str) and TARGET_RE.match(target)):
        # filler runs where `pick` said or not at all: an untargeted run may fall back to the account kept for last
        elastic_skip(ctx, el, 'pick named no account')
        return
    index = el.get('index', 0)
    name = good[index % len(good)]
    try:
        fd = open_dir_nofollow(ctx.root)
        try:
            body = read_in_dir(fd, '%s/%s' % (cat.elastic_dir(), name), MAX_FILE, name)
        finally:
            os.close(fd)
    except CronError:
        body = None
    if body is None or sha256_hex(body) != cat.elastic_sha.get(name):
        # `pick` takes a moment and the prompt is read again after it: what is run is checked against the signed hash
        # at the moment it is staged, not at the moment the list was made
        elastic_skip(ctx, el, '%s changed since it was checked' % name)
        return
    outcome, detail = start_run(ctx, 'elastic-' + name.rsplit('.', 1)[0][:30], 'review', cfg['content'],
                                '%s/%s' % (cat.elastic_dir(), name), body, DEFAULT_TIMEOUT_MIN, True, 'any', target=target,
                                checkouts=cat.checkouts)
    if outcome == 'unconfirmed':
        ctx.log('elastic: delegate run gave no usable run folder (%s): looking for the run next tick' % detail)
    elif outcome == 'started':
        ctx.log('elastic started %s: %s' % (name, detail))
    elif outcome == 'stopped':
        el['off'] = True
        ctx.log('elastic STOPPED, off until resume or a new catalog: %s' % detail)
    else:
        if outcome == 'failed':
            el['fails'] = el.get('fails', 0) + 1
        elastic_skip(ctx, el, detail)


def tick(settings):
    ctx = Ctx(settings)
    ctx.prepare()
    with Lock(ctx) as lock:
        if lock is None:
            return 0  # another tick or command is working
        ctx.load_state()
        state = ctx.state
        started = time.monotonic()
        deadline = started + TICK_DEADLINE
        ctx.deadline = deadline
        ts = now()
        reconcile_launches(ctx)
        harvest(ctx)
        cat, why = trust_error(settings, state)
        if cat is None:
            ctx.log_once('untrusted', 'catalog not trusted, nothing started: %s' % why)
        else:
            if state.get('digest') != cat.digest:
                state['digest'] = cat.digest
                for task_id, st in state['tasks'].items():
                    st.pop('stopped', None)
                for key in ('off', 'no_account'):  # `no_account` is only set anew by a `pick`, which a filler now off never asks
                    state['elastic'].pop(key, None)
            state['logged'].pop('untrusted', None)
            if not state.get('paused'):
                scan_clock(ctx, cat, ts)
                order = [process_clock, process_queues]
                if queued_longer(ctx, cat):  # a fetched item that has waited longer than any due task goes first
                    order.reverse()
                for process in order:
                    process(ctx, cat, ts, deadline)
                process_elastic(ctx, cat, ts, deadline)
            prune_snapshots(ctx, ts)
            prune_checkouts(ctx, ts)
            prune_caches(ctx, ts)
        state['logged'] = {k: v for k, v in state['logged'].items() if now() - v < 3600}
        state['last_tick'] = int(now())
        ctx.save_state()
    return 0


# ---- commands ---------------------------------------------------------------------------------------------------------

def print_report(report, ok_line):
    for line in report.warnings:
        say('WARN  %s' % line)
    for line in report.errors:
        say('ERROR %s' % line)
    if report.errors:
        say('%d error(s)' % len(report.errors))
        return 1
    if ok_line:
        say(ok_line)
    return 0


def cmd_validate(args, settings):
    cat = load_catalog(settings, signature=False)
    return print_report(validate(cat, settings), 'ok: %d task(s), catalog sha256 %s' % (len(cat.tasks), cat.digest[:12]))


def local_time(dt):
    return dt.strftime('%Y-%m-%d %H:%M')


def cmd_plan(args, settings):
    cat = load_catalog(settings, signature=False)
    report = validate(cat, settings, files=False)
    if report.errors:
        return print_report(report, '')
    today = datetime.datetime.fromtimestamp(now()).replace(second=0, microsecond=0)
    say('catalog sha256 %s, max_runs %d' % (cat.digest[:12], cat.max_runs))
    for task in cat.tasks:
        nxt = next_after(cat.crons[task['id']], today)
        prev = previous_at_or_before(cat.crons[task['id']], today)
        extras = ('  web on' if task.get('web') else '') + ('  guard ' + task['guard'] if task.get('guard') else '')
        if task.get('prefetch'):
            extras += '  prefetch ' + task['prefetch']['fetcher']
        say('  %-24s next %s  last due %s  %s/%s  %s%s' % (task['id'], local_time(nxt) if nxt else 'never',
                                                           local_time(prev) if prev else 'never', task['kind'],
                                                           task['content'], task['cron'], extras))
    if cat.elastic['enabled']:
        ctx = Ctx(settings)
        try:
            ctx.load_state(repair=False)  # only looks: a folder that is only staged gets no state or results folder
            index = ctx.state['elastic'].get('index', 0)
        except (CronError, OSError):
            index = 0
        fd = open_dir_nofollow(ctx.root)
        try:
            elastic_problems(cat, report, fd)
        finally:
            os.close(fd)
        good = cat.elastic_names
        if good:
            say('elastic: %d prompt(s) in %s, up to %d worker(s), content %s; next in rotation: %s'
                % (len(good), cat.elastic_dir(), cat.elastic['workers'], cat.elastic['content'], good[index % len(good)]))
        for line in report.errors:
            say('WARN  %s' % line)
    else:
        say('elastic: off')
    return 0


def cmd_hashes(args, settings):
    """sha256 of every file under prompts/ (folders walked without following links), sorted by path."""
    fd = open_dir_nofollow(settings['catalog_dir'])
    lines = []
    try:
        stack = ['prompts']
        while stack:
            rel = stack.pop()
            for name in list_in_dir(fd, rel):
                path = rel + '/' + name
                try:
                    body = read_in_dir(fd, path, MAX_FILE, path)
                except CronError:
                    try:
                        list_in_dir(fd, path)
                        stack.append(path)
                    except CronError as exc:
                        lines.append((path, '# %s' % exc))
                    continue
                lines.append((path, '%s  %s' % (sha256_hex(body), path)))
    finally:
        os.close(fd)
    for _path, text in sorted(lines):
        say(text)
    return 0


GENERATION_LINE_RE = re.compile(rb'^generation:[ \t]*[0-9]+[ \t]*(#[^\n]*)?$', re.M)


def accepted_state(settings):
    """The state as tick reads it (so verify and check judge a catalog as tick does), read without repair."""
    return Ctx(settings).load_state(repair=False)


def accepted_generation(settings):
    """The highest generation this machine accepted, or None."""
    return accepted_state(settings).get('generation')


def cmd_accepted(args, settings):
    """One JSON line: the generation this machine accepted and the digest of the catalog accepted at it (null for none), read
    without repair. fleet-sign compares both, since the same generation with another digest is refused at the next verify."""
    state = accepted_state(settings)
    generation, digest = state.get('generation'), state.get('gen_digest')
    say(json.dumps({'generation': generation if is_int(generation) else None,
                    'gen_digest': digest if isinstance(digest, str) and HEX_RE.match(digest) else None}, sort_keys=True))
    return 0


def replace_file(path, data, mode):
    tmp = os.path.join(os.path.dirname(path), '.%s.%d' % (os.path.basename(path), os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        try:
            write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def bump_generation(settings, cat):
    """Rewrite the `generation:` line of catalog.yml to one more than the catalog's and the machine's accepted one."""
    new = max(cat.generation or 0, accepted_generation(settings) or 0) + 1
    if new > MAX_GENERATION:
        raise CronError('generation would pass %d' % MAX_GENERATION)
    if len(GENERATION_LINE_RE.findall(cat.raw)) != 1:
        raise CronError('--bump needs exactly one top-level `generation: N` line in catalog.yml')
    raw = GENERATION_LINE_RE.sub(b'generation: %d' % new, cat.raw)
    path = os.path.join(settings['catalog_dir'], CATALOG_FILE)
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    replace_file(path, raw, mode)
    say('generation is now %d' % new)
    return load_catalog(settings, signature=False)


def expected_digest(args):
    """The digest --expect-sha256 gave, in lower case, or None without the option. An empty value is refused, not ignored."""
    given = args.expect_sha256
    if given is None:
        return None
    if len(given) != 1:
        raise CronError('--expect-sha256 is given more than once')
    if not re.fullmatch(r'[0-9a-fA-F]{64}', given[0]):
        raise CronError('--expect-sha256 is not 64 hex digits')
    if args.bump:
        raise CronError('--expect-sha256 cannot go with --bump, which rewrites the catalog')
    return given[0].lower()


def cmd_sign(args, settings):
    expect = expected_digest(args)
    cat = load_catalog(settings, signature=False)
    # cat.digest is of the one read that is validated and signed, so nothing can be swapped in after this comparison
    if expect is not None and expect != cat.digest:
        raise CronError('the sha256 of catalog.yml is %s, not the expected %s: it changed since it was read, so nothing is signed'
                        % (cat.digest, expect))
    if args.bump:
        cat = bump_generation(settings, cat)
    report = validate(cat, settings)
    if report.errors:
        return print_report(report, '')
    if not os.path.isfile(args.key):
        raise CronError('--key %s is not a key file' % args.key)
    seen = accepted_generation(settings)
    if seen is not None and cat.generation < seen:
        say('WARN  generation %d is below the %d this machine accepted: it will refuse this catalog (use --bump)'
            % (cat.generation, seen), sys.stderr)
    keygen = trusted_ssh_keygen(sign=True)
    say('signing catalog generation %d, sha256 %s (touch the key when it blinks)' % (cat.generation, cat.digest))
    try:
        run = subprocess.run([keygen, '-Y', 'sign', '-f', args.key, '-n', NAMESPACE],
                             input=signed_message(cat.digest, cat.generation), stdout=subprocess.PIPE, timeout=120)
    except subprocess.TimeoutExpired:
        raise NoSignature('ssh-keygen -Y sign waited 120 seconds for the key')
    except (OSError, subprocess.SubprocessError) as exc:
        raise CronError('ssh-keygen -Y sign could not run: %s' % type(exc).__name__)
    if run.returncode != 0 or not run.stdout.startswith(b'-----BEGIN SSH SIGNATURE-----'):
        raise NoSignature('ssh-keygen -Y sign failed (exit %d)' % run.returncode)
    if load_catalog(settings, signature=False).digest != cat.digest:
        raise CronError('the catalog changed while it was being signed: sign again')
    path = os.path.join(settings['catalog_dir'], SIG_FILE)
    replace_file(path, run.stdout, 0o644)
    say('wrote %s' % path)
    return 0


def cmd_verify(args, settings):
    cat = load_catalog(settings)
    try:
        verify_signature(cat, settings)
    except CronError as exc:
        say('NOT TRUSTED: %s' % exc)
        return 1
    report = validate(cat, settings)
    if report.errors:
        for line in report.errors:
            say('NOT TRUSTED: %s' % line)
        return 1
    why = check_generation(accepted_state(settings), cat)  # what tick would refuse is not verified (the role relies on it)
    if why:
        say('NOT TRUSTED: %s' % why)
        return 1
    say('ok signed catalog sha256 %s' % cat.digest)
    return 0


def cmd_tick(args, settings):
    # launchd has no time limit for a job: a tick that hangs (a stalled read, a dead mount) would hold the lock for ever. It ends
    # as systemd ends one, with where it hung on stderr (file names and lines, no data); the next tick settles what it left.
    faulthandler.dump_traceback_later(UNIT_TIMEOUT, exit=True, file=2)
    try:
        return tick(settings)
    except (CronError, OSError, ValueError, KeyError) as exc:
        try:
            ctx = Ctx(settings)
            ctx.log('tick failed: %s: %s' % (type(exc).__name__, exc))
        except (OSError, CronError):
            pass
        say('delegate-cron: tick failed: %s' % exc, sys.stderr)
        return 0
    except Exception as exc:  # a bug: put its type in the log, then let the traceback reach stderr
        try:
            Ctx(settings).log('tick failed: %s' % type(exc).__name__)
        except (OSError, CronError):
            pass
        raise
    finally:
        faulthandler.cancel_dump_traceback_later()


def cmd_run(args, settings):
    ctx = Ctx(settings)
    ctx.prepare()
    with Lock(ctx) as lock:
        if lock is None:
            raise CronError('a tick is working right now: try again in a minute')
        ctx.load_state()
        cat, why = trust_error(settings, ctx.state)
        if cat is None:
            raise CronError('the catalog is not trusted, nothing started: %s' % why)
        task = cat.task(args.id)
        if task is None:
            raise CronError('no task %s in the catalog (ids: %s)' % (args.id, ', '.join(t['id'] for t in cat.tasks)))
        reconcile_launches(ctx)
        harvest(ctx)
        if task.get('prefetch'):
            queue = ctx.task_state(task['id']).get('queue')
            if queue:
                outcome, detail = 'queued', ' '.join(q['item'] for q in queue)
            else:
                outcome, detail = fetch_task(ctx, task, now())
            if outcome in ('queued', 'fetched'):
                tried = process_queues(ctx, cat, now(), time.monotonic() + TICK_DEADLINE, only=task['id'])
                if 'started' in tried:
                    outcome = 'started'
                elif tried:
                    outcome = tried[-1]
            ctx.save_state()
            say('%s: %s' % (outcome, detail))
            return 0 if outcome in ('started', 'nothing-to-do') else 1
        if any(r['id'] == task['id'] and not r.get('elastic') for key in ('running', 'launching') for r in ctx.state[key]):
            ctx.save_state()  # harvest and reconciliation still count when the requested start is refused
            raise CronError('task %s already has a run going' % task['id'])
        if running_count(ctx.state) >= cat.max_runs:
            ctx.save_state()
            raise CronError('%d runs are going (max_runs %d)' % (running_count(ctx.state), cat.max_runs))
        outcome, detail = try_task(ctx, cat, task)
        ctx.save_state()
    say('%s: %s' % (outcome, detail))
    return 0 if outcome == 'started' else 1


def status_data(settings):
    ctx = Ctx(settings)
    try:
        check_parents(ctx.state_file())  # status only looks: it makes, moves and logs nothing
    except Missing:
        pass
    state = ctx.load_state(repair=False)
    out = {'paused': bool(state.get('paused')), 'paused_elastic': bool(state.get('paused_elastic')),
           'last_tick': state.get('last_tick'), 'running': state['running'], 'launching': len(state['launching']),
           'tasks': {}, 'trust': None,
           'elastic': state['elastic']}
    if ctx.damaged:
        out['state_error'] = 'state.json %s' % ctx.damaged
    cat, why = trust_error(settings, dict(state))  # a copy: looking never records a generation
    out['trust'] = 'ok' if cat else why
    if cat:
        out['elastic_enabled'] = bool(cat.elastic['enabled'])
        today = datetime.datetime.fromtimestamp(now()).replace(second=0, microsecond=0)
        for task in cat.tasks:
            nxt = next_after(cat.crons[task['id']], today)
            st = state['tasks'].get(task['id'], {})
            out['tasks'][task['id']] = {'next': local_time(nxt) if nxt else None, 'last': st.get('last'),
                                        'stopped': st.get('stopped'), 'pending': st.get('pending') is not None,
                                        'pending_since': st['pending'] * 60 if type(st.get('pending')) is int else None,
                                        'fails': st.get('fails', 0) if type(st.get('fails')) is int else 0,
                                        'queued': [q['item'] for q in st.get('queue', [])],
                                        'last_started_at': st.get('last_started_at')}
    return out


def cmd_status(args, settings):
    data = status_data(settings)
    if args.json:
        say(json.dumps(data, sort_keys=True))
        return 0
    say('catalog: %s' % data['trust'])
    if data.get('state_error'):
        say('state: %s' % data['state_error'])
    say('paused: %s' % ('yes' if data['paused'] else 'elastic only' if data['paused_elastic'] else 'no'))
    if data['launching']:
        say('launching: %d unconfirmed (checked next tick)' % data['launching'])
    say('last tick: %s' % (stamp(data['last_tick']) if data['last_tick'] else 'never'))
    for run in data['running']:
        say('running: %s since %s (%s)' % (run['id'], stamp(run['started']), run['dir']))
    for task_id, view in data['tasks'].items():
        last = view['last'] or {}
        say('  %-24s next %s  last %s%s%s%s%s' % (task_id, view['next'], last.get('outcome', '-'),
                                                ', verdict ' + last['verdict'] if last.get('verdict') else '',
                                                ' (%.1f of %d min)' % (last['secs'] / 60, last['limit_min'])
                                                if 'secs' in last and 'limit_min' in last else '',
                                              ' (due, waiting)' if view['pending'] else '',
                                              ' STOPPED: %s' % view['stopped'] if view['stopped'] else '')
            + ('  queued: %s' % ' '.join(view['queued']) if view['queued'] else ''))
    el = data['elastic']
    if not data.get('elastic_enabled'):
        mode = 'off (catalog)' if 'elastic_enabled' in data else 'unavailable (catalog not trusted)'
    elif el.get('off'):
        mode = 'off (no usable pick or stopped)'
    elif data['paused'] or data['paused_elastic']:
        mode = 'paused'
    else:
        mode = 'on, but ' + NO_FILLER if el.get('no_account') else 'on'
    say('elastic: %s%s' % (mode, ', last %s' % el['last']['outcome'] if el.get('last') else ''))
    return 0


def runtime_rows(ctx):
    """[(id, outcome, seconds, limit_min, hit, findings bytes)] from runtimes.tsv; a damaged line is skipped."""
    rows = []
    try:
        with open(os.path.join(ctx.root, RUNTIMES_FILE), encoding='ascii', errors='replace') as handle:
            lines = handle.read().splitlines()
    except OSError:
        return rows
    for line in lines:
        parts = line.split('\t')
        if len(parts) != 7 or not (parts[3].isdigit() and parts[4].isdigit() and parts[6].isdigit()):
            continue
        rows.append((parts[1], parts[2], int(parts[3]), int(parts[4]), parts[5] == 'yes', int(parts[6])))
    return rows


def cmd_runtimes(args, settings):
    """How long each task's runs took against their limit: the data for setting the budgets."""
    ctx = Ctx(settings)
    groups = {}
    for ident, outcome, secs, limit, hit, findings in runtime_rows(ctx):
        groups.setdefault(ident, []).append((outcome, secs, limit, hit, findings))
    if not groups:
        say('no runs recorded yet')
        return 0
    width = max([24] + [len(key) for key in groups])
    say('%-*s %4s %4s %7s %7s %6s %5s %s' % (width, 'task', 'runs', 'ok', 'median', 'longest', 'limit', 'hit', 'cut with findings'))
    for key, rows in sorted(groups.items()):
        secs = sorted(row[1] for row in rows)
        say('%-*s %4d %4d %6.1fm %6.1fm %5dm %5d %d' % (
            width, key, len(rows), sum(1 for row in rows if row[0] == 'ok'), secs[len(secs) // 2] / 60, secs[-1] / 60,
            max(row[2] for row in rows), sum(1 for row in rows if row[3]),
            sum(1 for row in rows if row[3] and row[4])))
    return 0


def result_line(path):
    """One result folder for `results`: its path, its files and, from its outcome file, how the run ended and its verdict."""
    files = sorted(f for f in os.listdir(path) if f.endswith('.md'))
    facts = ''
    try:
        with open(os.path.join(path, 'outcome'), encoding='ascii', errors='replace') as handle:
            lines = handle.read(4000).splitlines()
        verdict = [line for line in lines[1:] if line in ['verdict ' + word for word in VERDICTS]]
        facts = '  ' + ', '.join([one_line(lines[0], 24)] + verdict) if lines else ''
    except OSError:
        pass
    return '%s  %s%s' % (path, ' '.join(files) or '(no result file)', facts)


def cmd_results(args, settings):
    ctx = Ctx(settings)
    if args.id and not (args.id == 'elastic' or ID_RE.match(args.id)):
        raise CronError('%s is not a task id' % one_line(args.id, 40))
    groups = [args.id] if args.id else sorted(os.listdir(ctx.results_dir)) if os.path.isdir(ctx.results_dir) else []
    for group in groups:
        folder = os.path.join(ctx.results_dir, group)
        names = sorted(os.listdir(folder), key=stamp_order, reverse=True) if os.path.isdir(folder) else []
        if args.id and not names:
            say('no results for %s' % group)
        for name in (names if args.id else names[:1]):
            path = os.path.join(folder, name)
            if not STAMP_RE.match(name) and os.path.isdir(path):  # a prefetched task: results/<id>/<item>/<stamp>/
                stamps = sorted((n for n in os.listdir(path) if STAMP_RE.match(n)), key=stamp_order, reverse=True)
                for stamp_name in (stamps if args.id else stamps[:1]):
                    say(result_line(os.path.join(path, stamp_name)))
                continue
            say(result_line(path))
    return 0


def cmd_token_set(args, settings):
    """Save a read-only GitHub token (public repositories) to <catalog folder>/github-token, mode 0600. It is read from the
    terminal without echo or from standard input, never from an argument, and never printed."""
    if sys.stdin.isatty():
        text = getpass.getpass('GitHub token (read-only, public repositories; not shown): ')
    else:
        text = sys.stdin.read(1000)
    text = text.strip()
    if not TOKEN_RE.match(text):
        raise CronError('that is not a GitHub token (letters, digits, _ . - only, 8 to 255 characters)')
    root = settings['catalog_dir']
    check_parents(root)
    replace_file(os.path.join(root, TOKEN_FILE), (text + '\n').encode('ascii'), 0o600)
    say('saved the token (%d characters) to %s' % (len(text), os.path.join(root, TOKEN_FILE)))
    return 0


def cmd_token_check(args, settings):
    """Ask GitHub for the token's rate limit (the only call made; it shows no account name or token)."""
    ctx = Ctx(settings)
    if ctx.read_token() is None:
        say('FAIL  no usable token file at %s (delegate-cron token-set)' % os.path.join(ctx.root, TOKEN_FILE))
        return 1
    ctx.prepare()
    pf = prefetch_module()
    try:
        data, _headers = pf.api_get(ctx.prefetch_env(github=True), '/rate_limit')
        core = data['resources']['core']
        say('ok  GitHub accepts the token: %s of %s calls left this hour' % (int(core['remaining']), int(core['limit'])))
        return 0
    except (pf.FetchError, KeyError, TypeError, ValueError) as exc:
        say('FAIL  the token check did not work: %s' % one_line(str(exc) or type(exc).__name__, 120))
        return 1


def cmd_pause(args, settings, value):
    ctx = Ctx(settings)
    ctx.prepare()
    if value:  # before the lock: a tick can hold it for minutes, and starts nothing more once the full pause is there
        marker = ctx.elastic_pause_path if args.elastic else ctx.pause_path
        os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600))
    with Lock(ctx, wait=10) as lock:
        if lock is None:
            if value:
                say('paused%s (a tick is working right now: a start it is making may still go through, no other will)'
                    % (' the filler' if args.elastic else ''))
                return 0
            raise CronError('a tick is working right now: try again in a minute')
        if not value:
            for marker in [ctx.elastic_pause_path] + ([] if args.elastic else [ctx.pause_path]):
                try:
                    os.unlink(marker)
                except FileNotFoundError:
                    pass
        state = ctx.load_state()
        if args.elastic:
            state['paused_elastic'] = value
        else:
            state['paused'] = value
            state['paused_elastic'] = value
        if not value:
            for st in ([] if args.elastic else state['tasks'].values()):  # --elastic: the clock tasks keep their state
                st.pop('stopped', None)
                st['fails'] = 0
                st['bad'] = 0
                st['next_try'] = 0
                st['start_try'] = 0
            state['elastic'].pop('off', None)
            state['elastic'].pop('no_account', None)
            state['elastic']['skips'] = 0
            state['elastic']['bad'] = 0
            state['elastic']['fails'] = 0
            state['elastic']['next_try'] = 0
        ctx.log('%s%s by hand' % ('paused' if value else 'resumed', ' (elastic only)' if args.elastic else ''))
        ctx.save_state()
    say(('paused' if value else 'resumed') + (' (elastic only)' if args.elastic else ''))
    return 0


def tasks_naming_checkouts(cat, settings):
    """{checkout name: [(task id, content)]} for the tasks whose prompt names a `CHECKOUT name:` line: what a start would hand each
    folder to. A prompt that cannot be read names nothing here (validate says why)."""
    named = {}
    try:
        fd = open_dir_nofollow(settings['catalog_dir'])
    except CronError:
        return named
    try:
        for task in cat.tasks:
            if not isinstance(task, dict) or not isinstance(task.get('prompt'), str) or not PROMPT_RE.match(task['prompt']):
                continue
            try:
                body = read_in_dir(fd, task['prompt'], MAX_FILE, task['prompt'])
            except CronError:
                continue
            for name in set(CHECKOUT_LINE_RE.findall(body.decode('utf-8', 'replace'))):
                named.setdefault(name, []).append(('task %s' % task.get('id'), task.get('content')))
        folder_ok = isinstance(cat.elastic.get('prompts'), str) and FOLDER_RE.match(cat.elastic['prompts'])
        if cat.elastic.get('enabled') is True and folder_ok:  # an elastic launch may be handed checkouts too, with the content of settings.elastic
            try:
                names = [n for n in list_in_dir(fd, cat.elastic_dir()) if n.endswith(('.txt', '.md'))]
            except CronError:
                names = []
            for pname in names:
                try:
                    body = read_in_dir(fd, '%s/%s' % (cat.elastic_dir(), pname), MAX_FILE, pname)
                except CronError:
                    continue
                for name in set(CHECKOUT_LINE_RE.findall(body.decode('utf-8', 'replace'))):
                    named.setdefault(name, []).append(('elastic prompt %s' % pname, cat.elastic.get('content')))
    finally:
        os.close(fd)
    return named


def cmd_check(args, settings):
    bad = [False]

    def line(level, text):
        say('%-5s %s' % (level, text))
        if level == 'FAIL':
            bad[0] = True

    root = settings['catalog_dir']
    try:
        info = os.lstat(root)
        line('PASS' if not info.st_mode & 0o077 else 'WARN', 'catalog folder %s mode %o' % (root, info.st_mode & 0o777))
    except OSError as exc:
        line('WARN', 'catalog folder %s: %s (copy the example, docs/delegate-cron.md)' % (root, exc.strerror))
        return 0
    exe = find_delegate(settings)
    if exe is None:
        line('WARN', 'delegate is not installed: nothing can start')
    else:
        line('PASS', 'delegate at %s' % exe)
        code, usage, _why = delegate_call(settings, ['run', '--help'], CALL_TIMEOUT, usage=True)
        if code == 127 or not usage.strip():
            # the wrapper is there but prints no usage at all (the plugin it opens is not installed yet: first provision):
            # nothing can start, which is not the same as a delegate that ignores the mark, so it does not stop fleet-sign
            line('WARN', 'delegate gives no usage text (exit %s): its plugin is not installed yet? nothing can start' % code)
            usage = ''
        elif 'usage: delegate run' not in usage:
            line('FAIL', 'delegate run prints a usage this cannot read (update delegate: nothing is started)')
            usage = ''
        for flag in ('--content', '--web', '--guard', '--confine') if usage else ():
            has = lists_flag(usage, flag)  # every run is started with --confine: a delegate without it refuses them all
            line('PASS' if has else 'WARN', 'delegate run %s %s' % ('has' if has else 'lacks (update delegate)', flag))
        knows = usage_knows_scheduled(usage)  # delegate #194: older, it ignores the variable and could use another person's account
        if usage:
            line('PASS' if knows else 'FAIL', 'delegate run %s' % ('knows ' + SCHEDULED_MARK if knows else
                                                                   'does not know %s (update delegate: nothing is started)' % SCHEDULED_MARK))
        pick_usage = delegate_call(settings, ['pick', '--help'], CALL_TIMEOUT, usage=True)[1]
        has_pick = 'usage: delegate pick' in pick_usage
        line('PASS' if has_pick else 'WARN', 'delegate pick %s' % ('available' if has_pick else 'missing: elastic stays off'))
        if has_pick:
            knows = usage_knows_scheduled(pick_usage)
            line('PASS' if knows else 'FAIL', 'delegate pick %s' % ('knows ' + SCHEDULED_MARK if knows else
                                                                   'does not know %s (update delegate: elastic is skipped until then)' % SCHEDULED_MARK))
        for flag in ('--web', '--confine') if has_pick else ():  # elastic asks pick with both
            has = flag in pick_usage
            line('PASS' if has else 'WARN', 'delegate pick %s %s' % ('has' if has else 'lacks (update delegate: elastic stays off)', flag))
    cat, why = trust_error(settings, accepted_state(settings))  # a copy: looking never records a generation
    line('PASS' if cat else 'WARN', 'catalog %s' % ('is signed, valid and its prompts match' if cat else 'is not trusted: ' + why))
    if cat is not None:
        for task in cat.tasks:
            if task['content'] == 'internal':
                line('PASS', 'task %s is internal content (work accounts only)' % task['id'])
    pre = cat
    if pre is None:  # the check before signing: an unsigned or stale catalog still gets the questions a start would ask
        try:
            pre = load_catalog(settings, signature=False)
        except Exception:
            pre = None
    if pre is not None:
        naming = tasks_naming_checkouts(pre, settings)
        ctx = Ctx(settings)
        for name, path in sorted(pre.checkouts.items()) if isinstance(pre.checkouts, dict) else ():
            try:
                # check only looks: git reads the folder with a temporary home, so nothing is made under the catalog folder
                head = prefetch_module().checkout_head(prefetch_module().Env(), checkout_path(ctx, path))
            except Exception as exc:  # no checkout: every run that starts would fail
                line('WARN', 'checkout %s: %s' % (name, one_line(str(exc), 200)))
            else:
                line('PASS', 'checkout %s is at origin/main %s' % (name, head[:12]))
            if name not in naming:
                continue
            # the question a start asks, so a catalog whose checkout tasks would all be refused is not signed (the classifier runs git there with the folder's own program settings off)
            try:
                real = os.path.realpath(checkout_path(ctx, path))
                ident = checkout_identity(ctx, real, prefetch_module().Env())
                if not ident:
                    raise CronError('checkout %s: the folder names no readable GitHub remote, so it cannot be given to a run' % name)
                found = checkout_class(ctx, name, real, ident, prefetch_module().Env())  # the same read-only environment for both reads
            except (CronError, OSError, ValueError) as exc:
                line('FAIL', '%s (tasks naming it would fail to start: apply the folder classifier first)' % exc)
                continue
            line('PASS', 'checkout %s holds %s data' % (name, found))
            for who, content in naming[name]:
                if not checkout_allowed(found, content):
                    line('FAIL', '%s (%s content) names checkout %s, which holds %s data: it would never start'
                         % (who, content, name, found))
    if cat is not None:
        github = [t['id'] for t in cat.tasks if isinstance(t, dict) and isinstance(t.get('prefetch'), dict)
                  and t['prefetch'].get('fetcher') not in (None, 'jira-issues') and isinstance(t.get('id'), str)]
        if github:
            try:
                token = Ctx(settings).read_token()
            except CronError as exc:
                line('WARN', 'the GitHub token file is not usable: %s' % exc)
            else:
                line('PASS' if token else 'WARN', 'GitHub token %s' % ('is set' if token else
                     'is not set, and the catalog holds GitHub prefetch tasks (%s): they run anonymously, 60 calls an hour, and wait '
                     'whenever the limit is hit; `delegate-cron token-set`' % ', '.join(github)))
    try:
        ctx = Ctx(settings)
        state = ctx.load_state(repair=False)
        if ctx.damaged:
            line('WARN', 'state.json %s' % ctx.damaged)
        last = state.get('last_tick')
        if last is None:
            line('WARN', 'no tick has run yet')
        elif now() - last > 600:
            line('WARN', 'the last tick was %d min ago: is the timer running?' % ((now() - last) // 60))
        else:
            line('PASS', 'last tick %d s ago' % (now() - last))
        replay = check_generation(state, cat) if cat is not None else None
        if replay:
            line('WARN', 'catalog refused: %s' % replay)
        if state.get('paused'):
            line('WARN', 'paused: nothing starts (delegate-cron resume)')
        stopped = [t for t, st in state['tasks'].items() if st.get('stopped')]
        if stopped:
            line('WARN', 'stopped tasks: %s (see the log)' % ', '.join(stopped))
        if state['elastic'].get('off'):
            line('WARN', 'elastic is off (no usable delegate pick, or stopped)')
        elif state['elastic'].get('no_account'):
            line('WARN', 'elastic starts nothing: ' + NO_FILLER)
        line('PASS', '%d run(s) going' % running_count(state))
    except (CronError, OSError) as exc:
        line('WARN', 'state: %s' % exc)
    return 1 if bad[0] else 0  # only FAIL lines (a delegate that ignores DELEGATE_SCHEDULED) make it non-zero


def main(argv=None):
    parser = argparse.ArgumentParser(prog='delegate-cron', description='Timer-driven delegate runs from the owner\'s signed '
                                     'catalog (docs/delegate-cron.md). Read-only runs; no LLM session of its own.')
    parser.add_argument('--config', help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest='cmd')
    sub.add_parser('validate', help='check catalog.yml and its prompts')
    sub.add_parser('plan', help='the next fire of each task and what elastic would run')
    p = sub.add_parser('sign', help='sign the catalog with a touch key (owner only)')
    p.add_argument('--key', required=True, help='the touch key (ssh-keygen -f)')
    p.add_argument('--bump', action='store_true', help='raise `generation:` above the catalog\'s and this machine\'s first')
    p.add_argument('--expect-sha256', metavar='HEX', action='append',
                   help='sign only a catalog.yml with this sha256 (as sha256sum prints it): one changed since it was read is '
                        'refused before the touch')
    sub.add_parser('verify', help='exit 0 when the catalog is signed, current and its prompts match; 1 when not')
    sub.add_parser('tick', help='start what is due, collect what finished (the timer runs this every minute)')
    p = sub.add_parser('run', help='start one task now')
    p.add_argument('id')
    p = sub.add_parser('status', help='trust, runs, last outcomes')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('results', help='paths of result folders (never their text)')
    p.add_argument('id', nargs='?')
    for name in ('pause', 'resume'):
        p = sub.add_parser(name, help='%s starting runs' % name)
        p.add_argument('--elastic', action='store_true', help='elastic only')
    sub.add_parser('runtimes', help='how long each task\'s runs took against their limit (to set the budgets)')
    sub.add_parser('accepted', help='JSON: the accepted generation and its catalog digest (read only)')
    sub.add_parser('check', help='PASS/WARN/FAIL health lines; exit 1 on a FAIL')
    sub.add_parser('hashes', help='sha256 of every file under prompts/ (for the catalog)')
    sub.add_parser('token-set', help='save a read-only GitHub token for prefetch (asked for, never shown)')
    sub.add_parser('token-check', help='ask GitHub whether the saved token works')
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_usage(sys.stderr)
        return 2
    os.umask(0o077)
    if args.config and os.path.lexists(CONFIG):
        say('delegate-cron: --config is for tests; the installed copy reads %s' % CONFIG, sys.stderr)
        return 2
    try:
        settings = load_settings(args.config or CONFIG)
        table = {'validate': cmd_validate, 'plan': cmd_plan, 'sign': cmd_sign, 'verify': cmd_verify, 'tick': cmd_tick,
                 'run': cmd_run, 'status': cmd_status, 'results': cmd_results,
                 'runtimes': cmd_runtimes, 'accepted': cmd_accepted, 'check': cmd_check, 'hashes': cmd_hashes,
                 'token-set': cmd_token_set, 'token-check': cmd_token_check,
                 'pause': lambda a, s: cmd_pause(a, s, True), 'resume': lambda a, s: cmd_pause(a, s, False)}
        return table[args.cmd](args, settings)
    except FileNotFoundError as exc:
        message, status = '%s: %s' % (exc.filename, exc.strerror), 1
    except (CronError, OSError) as exc:
        message, status = str(exc), getattr(exc, 'status', 1)
    say('delegate-cron: %s' % message, sys.stderr)
    return status


if __name__ == '__main__':
    sys.exit(main())
