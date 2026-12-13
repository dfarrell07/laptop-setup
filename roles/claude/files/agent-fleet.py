#!/usr/bin/env python3
"""agent-fleet: the declared agents of this machine, read-only phase (docs/agent-fleet.md in laptop-setup).

The owner keeps a spec (fleet.yml and the prompts it names) in agent_fleet_dir, signs it with a touch key, and applies it:
the signed spec and every prompt are copied into a private snapshot that later phases launch from. This phase never starts,
stops or schedules a session. Runs with Ansible's own python (it has PyYAML); Python 3.9 compatible.

    agent-fleet validate [--spec DIR] [--syntax-only]
    agent-fleet plan [--spec DIR]
    agent-fleet sign --key KEYFILE [--spec DIR]
    agent-fleet verify [--spec DIR]
    agent-fleet apply [--spec DIR]
    agent-fleet status [--json]
    agent-fleet results NAME

Exit codes: 0 done, 1 refused or invalid, 2 bad usage.
"""
import argparse
import errno
import fcntl
import hashlib
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
import time

import yaml

CONFIG = os.path.expanduser('~/.local/libexec/agent-fleet/settings.json')
SPEC_FILE = 'fleet.yml'
SIG_FILE = 'fleet.sig'
META_FILE = 'meta.json'
MAX_FILE = 100000  # bytes per file: agent-start takes at most 100000 bytes of prompt
HEADER_RESERVE = 4096  # bytes of a concatenated prompt kept free for the fleet's header (later phase)
NAMESPACE = 'agent-fleet'  # ssh-keygen -Y namespace and allowed-signers principal
DIGEST_TAG = b'agent-fleet-spec-v1'
# Signers the owner pins must be touch keys. Tests replace this tuple in-process to exercise the plumbing with a software
# key (no hardware key can be made in a test); nothing at run time changes it.
ALLOWED_KEY_TYPES = ('sk-ssh-ed25519@openssh.com',)
KNOWN_PAIRS = ('claude/personal', 'claude/work', 'codex/work', 'codex/personal', 'agy/personal', 'claude/personal2',
               'codex/personal2', 'agy/personal2')  # agent-start's own list (agent-start.j2 pair_setup)
# Modes a fleet session may use per harness, and the ones in which it can write its result file
MODES = {'claude': ('auto', 'plan'), 'codex': ('auto', 'read-only'), 'agy': ('auto', 'plan')}
WRITES_RESULT = ('auto',)
NAME_RE = re.compile(r'[a-z0-9][a-z0-9-]{0,13}\Z')
SCHED_RE = re.compile(r'[a-z0-9][a-z0-9-]*\Z')
MACHINE_RE = re.compile(r'[A-Za-z0-9-]{1,63}\Z')
MODEL_RE = re.compile(r'[A-Za-z0-9._@:\[\]][A-Za-z0-9._@:\[\]-]*\Z')
DURATION_RE = re.compile(r'([1-9][0-9]{0,5})([smh])\Z')
DIGEST_RE = re.compile(r'[0-9a-f]{64}\Z')
LOCK_WAIT = 10  # seconds apply waits for another apply
NAME_BUDGET = 40  # agent-start's --name cap; the fleet passes <agent>-<sched>-<7 base36 characters>

TOP_KEYS = ('version', 'machines')
MACHINE_KEYS = ('agents', 'partner_dirs')
AGENT_KEYS = ('name', 'pair', 'group', 'dir', 'mode', 'posture', 'memory', 'person', 'worktree', 'model', 'schedules')
SCHED_KEYS = ('id', 'cron', 'prompts', 'pick', 'overlap', 'catchup', 'catchup_window', 'timeout')
# Keys and values the design names but version 1 does not have: say so instead of "unknown key"
CUT_KEYS = {
    'common': 'a shared common: section comes with repo sync (a later phase); declare each machine in full',
    'keepalive': 'keepalive agents are not in version 1: a chat session from the phone is an agent-getty pair',
    'restart': 'restart policies belong to keepalive, which is not in version 1',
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


class FleetError(Exception):
    pass


class Missing(FleetError):
    """A file or folder that does not exist (a missing fleet.sig is a state, not an error)."""


def say(message, stream=None):
    print(message, file=stream or sys.stdout)


# ---- settings ---------------------------------------------------------------------------------------------------------

def load_settings(path):
    try:
        data = json.loads(read_file_nofollow(path, MAX_FILE).decode('utf-8'))
    except (OSError, ValueError, FleetError) as exc:
        raise FleetError('cannot read the settings %s (%s): make apply CHUNK=agents_fleet NOSUDO=1' % (path, exc))
    want = {'spec_dir': str, 'roots': list, 'machine': str, 'fleet_slots': int, 'allowed_signers': str,
            'agent_start': str, 'state_dir': str, 'agent_start_state': str, 'home': str}
    for key, kind in want.items():
        if not isinstance(data.get(key), kind) or isinstance(data.get(key), bool):
            raise FleetError('settings %s: %s is missing or not a %s' % (path, key, kind.__name__))
    for key in ('spec_dir', 'allowed_signers', 'agent_start', 'state_dir', 'agent_start_state', 'home'):
        if not data[key].startswith('/'):
            raise FleetError('settings %s: %s must be an absolute path' % (path, key))
    if not data['roots'] or not all(isinstance(r, str) and r.startswith('/') and r.rstrip('/') for r in data['roots']):
        raise FleetError('settings %s: roots must be a non-empty list of absolute paths other than /' % path)
    if data['fleet_slots'] < 0:
        raise FleetError('settings %s: fleet_slots must not be negative' % path)
    return data


# ---- safe file reading ------------------------------------------------------------------------------------------------

def _read_fd(fd, cap, label):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise FleetError('%s is not a regular file' % label)
    if info.st_size > cap:
        raise FleetError('%s is %d bytes, over the %d-byte cap' % (label, info.st_size, cap))
    chunks, total = [], 0
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > cap:
            raise FleetError('%s grew over the %d-byte cap while read' % (label, cap))
    return b''.join(chunks), info


def read_file_nofollow(path, cap):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FleetError('%s is a symbolic link' % path)
        raise
    try:
        return _read_fd(fd, cap, path)[0]
    finally:
        os.close(fd)


def open_dir_nofollow(path):
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise (Missing if exc.errno == errno.ENOENT else FleetError)('%s: %s' % (path, exc.strerror))
    if stat.S_ISLNK(info.st_mode):
        raise FleetError('%s is a symbolic link' % path)
    if not stat.S_ISDIR(info.st_mode):
        raise FleetError('%s is not a folder' % path)
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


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
                    raise FleetError('%s: %s is a symbolic link or not a folder' % (label, part))
                raise FleetError('%s: %s' % (label, exc.strerror))
            fds.append(cur)
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise FleetError('%s is a symbolic link' % label)
            raise (Missing if exc.errno == errno.ENOENT else FleetError)('%s: %s' % (label, exc.strerror))
        fds.append(fd)
        data, info = _read_fd(fd, cap, label)
        if info.st_uid != os.geteuid():
            raise FleetError('%s is not yours' % label)
        if info.st_mode & 0o022:
            raise FleetError('%s is writable by group or others (chmod go-w it)' % label)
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
            raise FleetError('line %d: merge keys (<<) are not allowed' % (key_node.start_mark.line + 1))
        key = loader.construct_object(key_node, deep=True)
        if not isinstance(key, str):
            raise FleetError('line %d: every key must be a string' % (key_node.start_mark.line + 1))
        if key in result:
            raise FleetError('line %d: duplicate key %s' % (key_node.start_mark.line + 1, key))
        result[key] = loader.construct_object(value_node, deep=True)
    return result


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def parse_yaml(data):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise FleetError('%s is not UTF-8' % SPEC_FILE)
    try:
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            line = token.start_mark.line + 1
            if isinstance(token, yaml.AnchorToken):
                raise FleetError('%s line %d: anchors (&) are not allowed' % (SPEC_FILE, line))
            if isinstance(token, yaml.AliasToken):
                raise FleetError('%s line %d: aliases (*) are not allowed (quote a cron expression that starts with *)'
                                 % (SPEC_FILE, line))
            if isinstance(token, yaml.TagToken):
                raise FleetError('%s line %d: tags (!) are not allowed' % (SPEC_FILE, line))
            if isinstance(token, yaml.DirectiveToken):
                raise FleetError('%s line %d: directives (%%) are not allowed' % (SPEC_FILE, line))
        docs = list(yaml.load_all(text, Loader=_Loader))  # noqa: S506 (a SafeLoader subclass)
    except yaml.YAMLError as exc:
        raise FleetError('%s does not parse: %s' % (SPEC_FILE, str(exc).replace('\n', ' ')))
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise FleetError('%s must hold exactly one mapping' % SPEC_FILE)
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
    if not isinstance(expr, str) or not expr.strip():
        return 'must be a string'
    expr = expr.strip()
    if expr.startswith('@'):
        return None if expr in CRON_MACROS else 'only %s are supported' % ', '.join(CRON_MACROS)
    fields = expr.split()
    if len(fields) != 5:
        return 'needs 5 fields (minute hour day-of-month month day-of-week), got %d' % len(fields)
    for text, (label, low, high, names) in zip(fields, CRON_FIELDS):
        for item in text.split(','):
            match = re.match(r'(\*|[0-9A-Za-z]+(?:-[0-9A-Za-z]+)?)(?:/([0-9]+))?\Z', item)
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


def prompt_path_error(rel):
    if not isinstance(rel, str) or not rel:
        return 'must be a relative path'
    if rel.startswith('/') or rel.startswith('~'):
        return 'must be relative to the spec folder'
    if any(ord(c) < 32 or ord(c) == 127 for c in rel) or '\\' in rel:
        return 'has control characters or a backslash'
    parts = rel.split('/')
    if any(part in ('', '.', '..') for part in parts):
        return 'must stay inside the spec folder (no empty, . or .. parts)'
    if rel in (SPEC_FILE, SIG_FILE, META_FILE):
        return 'names a file of the spec itself'
    return None


def expand(path, home):
    if path == '~' or path.startswith('~/'):
        return home.rstrip('/') + path[1:]
    return path


def plain_dir_error(path):
    if not path.startswith('/'):
        return 'must be absolute or start with ~/'
    if posixpath.normpath(path) != path or path.startswith('//'):
        return 'must be a plain path (no ., .., // or trailing /)'
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        return 'has control characters'
    return None


def overlap(a, b):
    return a == b or a.startswith(b.rstrip('/') + '/') or b.startswith(a.rstrip('/') + '/')


def session_prefix(pair, directory):
    """agent-start's session name before --name: <harness>-<account>-<basename of --dir>-, other characters as _."""
    raw = '%s-%s-%s-' % (pair.split('/')[0], pair.split('/')[1], posixpath.basename(directory))
    return re.sub(r'[^A-Za-z0-9_-]', '_', raw)


# ---- the spec ---------------------------------------------------------------------------------------------------------

class Spec(object):
    """A spec folder read once: fleet.yml and every prompt it names, as bytes, with the digest over them all."""

    def __init__(self, path, data, files, signature):
        self.path = path
        self.data = data
        self.files = files
        self.signature = signature
        self.digest = digest(files)


def digest(files):
    """sha256 over every file (fleet.yml and each referenced prompt), sorted by name, each as name, length and bytes."""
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
            schedules = agent.get('schedules') if isinstance(agent, dict) else None
            for sched in (schedules if isinstance(schedules, list) else ()):
                prompts = sched.get('prompts') if isinstance(sched, dict) else None
                for rel in (prompts if isinstance(prompts, list) else ()):
                    if prompt_path_error(rel) is None:
                        refs.add(rel)
    return sorted(refs)


def load_spec(path, read_prompts=True):
    """Read the spec folder: fleet.yml (parsed), every referenced prompt and fleet.sig if present. Refuses links,
    non-regular files and files over the cap. Raises FleetError for anything that stops reading."""
    dirfd = open_dir_nofollow(path)
    try:
        info = os.fstat(dirfd)
        if info.st_uid != os.geteuid():
            raise FleetError('%s is not yours' % path)
        if info.st_mode & 0o022:
            raise FleetError('%s is writable by group or others (chmod go-w it)' % path)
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
        if (key, value) in CUT_VALUES:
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
    group = agent.get('group')
    if group is None:
        report.error(where, 'group is required (work or personal)')
    elif group == 'auto':
        report.error(where, 'group auto is not allowed: declare work or personal')
    elif group not in ('work', 'personal'):
        report.error(where, 'group must be work or personal')
    elif pair and pair.endswith('/work') and group != 'work':
        report.error(where, '%s takes only group work' % pair)
    elif pair and pair.endswith('/personal2') and group != 'personal':
        report.error(where, '%s takes only group personal (the second person\'s own data)' % pair)
    out['group'] = group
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
    if mode == 'bypass' or (isinstance(mode, str) and 'bypass' in mode.lower()):
        report.error(where, 'mode bypass is never allowed for a fleet agent')
    elif harness and mode not in MODES[harness]:
        report.error(where, 'mode for %s must be %s' % (harness, ' or '.join(MODES[harness])))
    out['mode'] = mode
    posture = agent.get('posture', 'draft-only')
    if posture not in ('draft-only', 'normal'):
        report.error(where, 'posture must be draft-only or normal')
    elif posture == 'draft-only' and harness and mode in MODES[harness] and mode not in WRITES_RESULT:
        report.error(where, 'posture draft-only needs a mode that can write the result file (%s); %s cannot'
                     % (' or '.join(WRITES_RESULT), mode))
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
    return out


def validate(spec_data, spec, settings, level, machine=None):
    """Check the spec. level SYNTAX: the YAML alone (every machine); FILES: and the prompt files read into spec; HOST: and
    this machine (its entry, roots, folders, fleet slots, agent-start check). Returns (report, {machine: [agents]})."""
    report = Report()
    home = settings['home']
    data = spec_data
    unknown_keys(report, 'top level', data, TOP_KEYS)
    if data.get('version') != 1 or isinstance(data.get('version'), bool):
        report.error('top level', 'version must be 1')
    machines = data.get('machines')
    if not isinstance(machines, dict) or not machines:
        report.error('top level', 'machines must be a mapping of machine ids (agent_fleet_machine) to their agents')
        machines = {}
    result = {}
    for mid, entry in machines.items():
        where = 'machines.%s' % mid
        if not MACHINE_RE.match(mid):
            report.error(where, 'machine id must be letters, digits and - (agent_fleet_machine)')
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
        seen, checked = set(), []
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
            if not isinstance(schedules, list) or not schedules:
                report.error(awhere, 'schedules must be a non-empty list (version 1 runs agents only on a schedule)')
                schedules = []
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
        result[mid] = [out for _, out in checked]
    if level >= HOST:
        if machine not in machines:
            report.error('machines', 'this machine (%s, agent_fleet_machine) is not in the spec' % machine)
        else:
            host_checks(report, result.get(machine, []), spec, settings)
    return report, result


def host_checks(report, agents, spec, settings):
    """This machine's facts: roots, folders on disk, the fleet's slots and agent-start's own check of each agent."""
    roots = []
    for root in settings['roots']:
        try:
            if stat.S_ISLNK(os.lstat(root).st_mode):
                report.error('roots', '%s is a symbolic link (agent_fleet_roots)' % root)
                continue
        except OSError:
            report.warn('roots', '%s does not exist' % root)
            continue
        real = os.path.realpath(root)
        if real != root.rstrip('/'):
            report.error('roots', '%s passes through a symbolic link (agent_fleet_roots)' % root)
            continue
        roots.append(real)
    total = sum(len(a['schedules']) for a in agents)
    slots = settings['fleet_slots']
    if total and slots == 0:
        report.error('machine', 'agent_start_fleet_slots is 0: give the fleet its own slots before declaring agents')
    elif total > slots:
        report.error('machine', 'up to %d fires can run at once (one per schedule), more than agent_start_fleet_slots (%d)'
                     % (total, slots))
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
            report.error(where, 'dir %s is not strictly below a root (agent_fleet_roots: %s)'
                         % (d, ', '.join(settings['roots'])))
            continue
        if any(overlap(d, g) for g in guarded):
            report.error(where, 'dir %s overlaps the fleet\'s own spec or state folder' % d)
            continue
        agent_start_check(report, where, agent, spec, settings)


def agent_start_check(report, where, agent, spec, settings):
    """agent-start check with the arguments a fire would pass: pair, group, folder, mode, name budget, worktree, model."""
    sched = max(agent['schedules'], key=lambda s: len(s.get('id') or ''), default=None)
    if sched is None or not agent['pair'] or agent['group'] not in ('work', 'personal'):
        return
    prompts = [p for p in sched.get('prompts') or [] if isinstance(p, str) and prompt_path_error(p) is None]
    if not prompts:
        return
    argv = [settings['agent_start'], 'check', '--pair', agent['pair'], '--group', agent['group'], '--dir', agent['dir'],
            '--name', '%s-%s-%s' % (agent['name'], sched.get('id'), 'z' * 7),
            '--prompt-file', posixpath.join(spec.path, prompts[0]), '--mode', agent['mode'], '--via', 'fleet']
    if agent['worktree'] is False:
        argv.append('--no-worktree')
    if agent['model']:
        argv += ['--model', agent['model']]
    try:
        run = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        report.error(where, 'agent-start check could not run: %s' % exc)
        return
    if run.returncode != 0:
        why = (run.stderr.strip().splitlines() or run.stdout.strip().splitlines() or ['no message'])[-1][:300]
        report.error(where, 'agent-start check refused (exit %d): %s' % (run.returncode, why))
        return
    lines = [line for line in run.stdout.splitlines() if line.startswith('ok ')]
    if len(lines) != 1:
        report.error(where, 'agent-start check printed no ok line')
        return
    facts = dict(tok.split('=', 1) for tok in lines[0].split()[1:] if '=' in tok)
    for key in ('pair', 'group', 'mode'):
        if facts.get(key) != agent[key]:
            report.error(where, 'agent-start check resolved %s=%s, the spec says %s' % (key, facts.get(key), agent[key]))
    if facts.get('guessed') == '1':
        if agent['person'] == 'partner':
            report.error(where, 'agent-start check could not confirm the folder as personal data (guessed=1): a partner '
                         'agent needs a folder delegate group confirms')
        else:
            report.warn(where, 'only the machine\'s profile says this folder is personal (guessed=1)')
    if facts.get('trust') != 'trusted':
        report.warn(where, 'folder trust is %s: a fire may be refused until the folder is trusted' % facts.get('trust'))


# ---- signatures -------------------------------------------------------------------------------------------------------

def allowed_signers_lines(path):
    """The pinned signer lines, each `agent-fleet namespaces="agent-fleet" TYPE KEY [comment]` with TYPE a touch key type
    and no other option (no-touch-required in particular). Anything else fails closed."""
    try:
        text = read_file_nofollow(path, 65536).decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise FleetError('cannot read the allowed signers %s (%s)' % (path, exc))
    lines = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        parts = line.split()
        if len(parts) < 4 or parts[0] != NAMESPACE or parts[1] != 'namespaces="%s"' % NAMESPACE:
            raise FleetError('%s line %d: not a pinned agent-fleet signer line' % (path, number))
        if parts[2] not in ALLOWED_KEY_TYPES:
            raise FleetError('%s line %d: key type %s is not a touch key (%s)'
                             % (path, number, parts[2], ', '.join(ALLOWED_KEY_TYPES)))
        if not re.match(r'AAAA[A-Za-z0-9+/]+={0,3}\Z', parts[3]):
            raise FleetError('%s line %d: the key is not base64' % (path, number))
        lines.append(line)
    if not lines:
        raise FleetError('no signer is pinned (agent_fleet_allowed_signers is empty)')
    return lines


def verify_signature(spec, settings):
    """'ok', or raises FleetError: the spec's fleet.sig must be a signature by a pinned touch key over its digest."""
    if spec.signature is None:
        raise FleetError('%s has no %s: sign it (agent-fleet sign --key KEY)' % (spec.path, SIG_FILE))
    lines = allowed_signers_lines(settings['allowed_signers'])
    with tempfile.TemporaryDirectory(prefix='agent-fleet-') as tmp:
        signers = os.path.join(tmp, 'allowed_signers')
        sig = os.path.join(tmp, 'fleet.sig')
        for target, body in ((signers, ('\n'.join(lines) + '\n').encode('utf-8')), (sig, spec.signature)):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(body)
        try:
            run = subprocess.run(['ssh-keygen', '-Y', 'verify', '-f', signers, '-I', NAMESPACE, '-n', NAMESPACE,
                                  '-s', sig], input=signed_message(spec.digest), capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise FleetError('ssh-keygen -Y verify could not run: %s' % exc)
    if run.returncode != 0:
        why = (run.stderr.decode('utf-8', 'replace').strip().splitlines() or ['no reason given'])[-1][:200]
        raise FleetError('the signature does not match this spec by a pinned key: %s' % why)
    return 'ok'


def signature_state(spec, settings):
    if spec.signature is None:
        return 'missing', None
    try:
        verify_signature(spec, settings)
        return 'ok', None
    except FleetError as exc:
        return 'bad', str(exc)


# ---- applied snapshots ------------------------------------------------------------------------------------------------

def private_dir(path):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise FleetError('%s is not a folder (or is a symbolic link)' % path)
    if info.st_uid != os.geteuid():
        raise FleetError('%s is not yours' % path)
    os.chmod(path, 0o700)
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
    _, applied, current = state_paths(settings)
    try:
        text = read_file_nofollow(current, 128).decode('ascii').strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise FleetError('cannot read %s (%s)' % (current, exc))
    if not DIGEST_RE.match(text):
        raise FleetError('%s does not hold a digest' % current)
    return text


def switch_current(applied, hexdigest):
    """Point applied/current at the snapshot: a new file renamed over the old one, so a reader sees one or the other."""
    tmp = os.path.join(applied, '.current-%d-%d' % (os.getpid(), time.monotonic_ns()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (hexdigest + '\n').encode('ascii'))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, os.path.join(applied, 'current'))
    dirfd = os.open(applied, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


class Lock(object):
    def __init__(self, path):
        self.path = path
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        end = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() > end:
                    os.close(self.fd)
                    raise FleetError('another agent-fleet apply holds %s' % self.path)
                time.sleep(0.1)

    def __exit__(self, *exc):
        os.close(self.fd)


def load_applied(settings, hexdigest):
    _, applied, _ = state_paths(settings)
    spec = load_spec(os.path.join(applied, hexdigest))
    if spec.digest != hexdigest:
        raise FleetError('the applied snapshot %s no longer matches its digest (changed on disk)' % hexdigest[:12])
    return spec


def remove_tree(path):
    """Remove a staging folder this run made (no links followed: the walk never descends through one)."""
    for top, dirs, files in os.walk(path, topdown=False):
        for name in files + [d for d in dirs if os.path.islink(os.path.join(top, d))]:
            os.unlink(os.path.join(top, name))
        for name in dirs:
            if not os.path.islink(os.path.join(top, name)):
                os.rmdir(os.path.join(top, name))
    os.rmdir(path)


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
    keys = ('pair', 'group', 'dir', 'mode', 'posture', 'memory', 'person', 'worktree', 'model')
    return dict((k, agent.get(k)) for k in keys)


def sched_view(sched, spec):
    view = dict((k, sched.get(k)) for k in SCHED_KEYS if k != 'prompts')
    view['prompts'] = [(p, hashlib.sha256(spec.files.get(p, b'')).hexdigest()[:12]) for p in sched.get('prompts') or []]
    return view


def plan_lines(new, new_spec, old, old_spec):
    """What applying new over old changes for this machine: one line per agent and schedule, no prompt text."""
    lines = []
    old_by = dict((a['name'], a) for a in old)
    new_by = dict((a['name'], a) for a in new)
    for name in sorted(set(old_by) | set(new_by)):
        a, b = old_by.get(name), new_by.get(name)
        if a is None:
            lines.append('+ agent %s (%s, group %s, %s, posture %s, %d schedule(s))'
                         % (name, b['pair'], b['group'], b['dir'], b['posture'], len(b['schedules'])))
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
    old, old_spec, applied_note = [], None, 'nothing applied yet'
    current = read_current(settings)
    if current:
        try:
            old_spec = load_applied(settings, current)
            _, old_result = validate(old_spec.data, old_spec, settings, FILES)
            old = old_result.get(machine, [])
            applied_note = 'applied %s' % current[:12]
        except FleetError as exc:
            applied_note = 'applied snapshot unreadable (%s): showing everything as new' % exc
    sig, _ = signature_state(spec, settings)
    say('spec %s digest %s, signature %s; %s' % (path, spec.digest, sig, applied_note))
    if current == spec.digest:
        say('no changes')
        return 0
    lines = plan_lines(result[machine], spec, old, old_spec)
    for line in lines or ['no agent changes for %s (other machines or files changed)' % machine]:
        say(line)
    if sig != 'ok':
        say('apply needs a signature: agent-fleet sign --key KEY (one touch)')
    return 0


def cmd_sign(args, settings):
    path = args.spec or settings['spec_dir']
    spec = load_spec(path)
    report, _ = validate(spec.data, spec, settings, FILES)
    if report.errors:
        return print_report(report, '')
    if not os.path.isfile(args.key):
        raise FleetError('--key %s is not a key file' % args.key)
    say('signing digest %s of %s (touch the key when it blinks)' % (spec.digest, path))
    try:
        run = subprocess.run(['ssh-keygen', '-Y', 'sign', '-f', args.key, '-n', NAMESPACE],
                             input=signed_message(spec.digest), stdout=subprocess.PIPE, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FleetError('ssh-keygen -Y sign could not run: %s' % exc)
    if run.returncode != 0 or not run.stdout.startswith(b'-----BEGIN SSH SIGNATURE-----'):
        raise FleetError('ssh-keygen -Y sign failed (exit %d)' % run.returncode)
    # the spec must not have changed while the key waited for its touch
    if load_spec(path).digest != spec.digest:
        raise FleetError('the spec changed while it was being signed: sign again')
    tmp = os.path.join(path, '.%s.%d' % (SIG_FILE, os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        os.write(fd, run.stdout)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, os.path.join(path, SIG_FILE))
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
        stage = tempfile.mkdtemp(prefix='.stage-', dir=applied)
        try:
            write_snapshot(stage, spec, {'digest': spec.digest, 'machine': settings['machine'],
                                         'applied_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                         'source': path})
            staged = load_spec(stage)
            if staged.digest != spec.digest:
                raise FleetError('the staged snapshot does not match the spec it was copied from')
            # agent-start check reads the staged prompts, the copy the fleet would launch from
            report, _ = validate(staged.data, staged, settings, HOST, settings['machine'])
            if report.errors:
                return print_report(report, '')
            for line in report.warnings:
                say('warning: ' + line, sys.stderr)
            final = os.path.join(applied, spec.digest)
            if os.path.lexists(final):
                try:
                    load_applied(settings, spec.digest)
                    remove_tree(stage)
                except FleetError:
                    os.rename(final, os.path.join(applied, '.%s.bad-%d' % (spec.digest, time.time_ns())))
                    os.rename(stage, final)
            else:
                os.rename(stage, final)
            stage = None
            switch_current(applied, spec.digest)
        finally:
            if stage and os.path.isdir(stage):
                remove_tree(stage)
    say('applied %s for %s' % (spec.digest, settings['machine']))
    return 0


def status_data(settings):
    data = {'machine': settings['machine'], 'applied': None, 'applied_at': None, 'signature': 'none', 'spec': None,
            'spec_signature': None, 'errors': []}
    try:
        current = read_current(settings)
    except FleetError as exc:
        data['errors'].append(str(exc))
        current = None
    if current:
        data['applied'] = current
        try:
            spec = load_applied(settings, current)
            state, why = signature_state(spec, settings)
            data['signature'] = state
            if why:
                data['errors'].append('applied snapshot: ' + why)
            try:
                meta = json.loads(read_file_nofollow(os.path.join(state_paths(settings)[1], current, META_FILE),
                                                     MAX_FILE).decode('utf-8'))
                data['applied_at'] = meta.get('applied_at') if isinstance(meta, dict) else None
            except (OSError, ValueError, FleetError):
                pass
        except (OSError, FleetError) as exc:
            data['signature'] = 'bad'
            data['errors'].append('applied snapshot: %s' % exc)
    try:
        spec = load_spec(settings['spec_dir'])
        data['spec'] = 'same' if spec.digest == current else 'changed'
        data['spec_signature'], _ = signature_state(spec, settings)
    except Missing:
        data['spec'] = 'missing'
    except (OSError, FleetError) as exc:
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
        say('signature: %s' % data['signature'])
        say('spec: %s (signature %s)' % (data['spec'], data['spec_signature'] or '-'))
        for line in data['errors']:
            say('error: %s' % line)
    return 1 if data['errors'] else 0


def cmd_results(args, settings):
    if not NAME_RE.match(args.name):
        raise FleetError('NAME must be an agent name from the spec')
    current = read_current(settings)
    if not current:
        raise FleetError('nothing applied yet')
    spec = load_applied(settings, current)
    _, result = validate(spec.data, spec, settings, FILES)
    agent = next((a for a in result.get(settings['machine'], []) if a['name'] == args.name), None)
    if agent is None:
        raise FleetError('no agent %s in the applied spec for %s' % (args.name, settings['machine']))
    folder = os.path.join(settings['agent_start_state'], 'results')
    prefixes = tuple('%s%s-%s-' % (session_prefix(agent['pair'], agent['dir']), agent['name'], s.get('id'))
                     for s in agent['schedules'])
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    paths = []
    for name in names:
        if name.startswith(prefixes):
            full = os.path.join(folder, name)
            info = os.lstat(full)
            if stat.S_ISREG(info.st_mode):
                paths.append((info.st_mtime, full))
    for _, full in sorted(paths):
        say(full)  # paths only: the fleet never reads result text back
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-fleet', description='The declared agents of this machine '
                                     '(docs/agent-fleet.md). Read-only phase: nothing is started or scheduled.')
    parser.add_argument('--config', default=CONFIG, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest='cmd')
    p = sub.add_parser('validate', help='check the spec (and, without --syntax-only, this machine\'s facts)')
    p.add_argument('--spec')
    p.add_argument('--syntax-only', action='store_true', help='fleet.yml alone: no prompt files, no host checks')
    p = sub.add_parser('plan', help='what applying the spec would change, compared with the applied snapshot')
    p.add_argument('--spec')
    p = sub.add_parser('sign', help='sign the spec digest with a touch key (owner only)')
    p.add_argument('--spec')
    p.add_argument('--key', required=True, help='the touch key (ssh-keygen -f)')
    p = sub.add_parser('verify', help='check the spec\'s signature against agent_fleet_allowed_signers')
    p.add_argument('--spec')
    p = sub.add_parser('apply', help='verify, validate and snapshot the spec')
    p.add_argument('--spec')
    p = sub.add_parser('status', help='the applied snapshot, its signature and the spec folder\'s state')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('results', help='paths of an agent\'s result files (never their text)')
    p.add_argument('name')
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_usage(sys.stderr)
        return 2
    os.umask(0o077)
    try:
        settings = load_settings(args.config)
        return {'validate': cmd_validate, 'plan': cmd_plan, 'sign': cmd_sign, 'verify': cmd_verify, 'apply': cmd_apply,
                'status': cmd_status, 'results': cmd_results}[args.cmd](args, settings)
    except FileNotFoundError as exc:
        say('agent-fleet: %s: %s' % (exc.filename, exc.strerror), sys.stderr)
        return 1
    except (FleetError, OSError) as exc:
        say('agent-fleet: %s' % exc, sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
