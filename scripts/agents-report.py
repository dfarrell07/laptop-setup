#!/usr/bin/env python3
"""agents-report: one read-only report of every agent on the owner's machines, what each is doing and which are idle.

The machine it runs on is read live: agentd's session tables, agent-swarm and delegate-cron (their status and the staged and
installed specs), the agent-handoff files, the user's systemd timers and `claude agents --json` of its own account. The other
machine is read only from what it published to the shared notes store (docs/agent-machines.md): its fleet state line and its
mirrored handoffs, shown with the time of the record and the word stale, never as live. Anything that cannot be read is
`unknown`, never `idle`. Nothing is written except the optional --html file (mode 0600); the output is for the owner only.
See docs/agent-swarm.md, section "Agents report"."""
import argparse
import html
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import time

try:
    import yaml
except ImportError:  # the callers run the venv's python3; without PyYAML the spec and catalog rows are unknown
    yaml = None

HOME = Path.home
IDLE_HOURS = 6
# A record of the other machine older than this is shown stale.
STALE_SECONDS = 3600
# agentd calls a session idle after this long without a screen change; ours is the same word for the state column.
SCREEN_IDLE = 600
NOTES_DAYS = 14
TOOL_TIMEOUT = 20
MAX_FILE = 1 << 20  # a state file larger than this is not read
STANDING_MAX = 160
RUN_LIMIT = 90  # seconds for the whole run: every tool call is cut to what is left of it
DEADLINE = None  # time.monotonic() value set by main; None = no overall limit (tests, imports)
DECODE_ISSUES = set()  # tools whose output was not valid UTF-8 (shown with replacement characters, named in the gaps)
EPOCH_MIN, EPOCH_MAX = 946684800.0, 4102444800.0  # year 2000 to 2100: a plausible time in seconds
KINDS = ('swarm long-lived agent', 'interactive session', 'Remote Control session', 'scheduled cron task', 'elastic filler',
         'machine job', 'declared (inventory)')
# systemd units that belong to the agent fleet (user timers and services).
JOB_UNITS = re.compile(r'^(agent|agentd|delegate|claude|laptop-agent|laptop-auto)[-@.]')
TOKEN = re.compile(r'\b(?:gh[pousr]_|github_pat_|sk-|xox[abprs]-|AKIA|AIza|glpat-)[A-Za-z0-9_\-]{8,}'  # known token prefixes
                   r'|\b[0-9A-Fa-f]{20,200}\b'  # long hex (hashes, keys)
                   r'|(?=[A-Za-z0-9+=_.\-]{0,200}\d)(?=[A-Za-z0-9+=_.\-]{0,200}[A-Za-z])[A-Za-z0-9+=_]{24,200}'  # long base64-like runs
                   r'|\b[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b')  # JWT-shaped
# `password: x`, `token=x`, `secret is x`, `api key x`, `Authorization: Bearer x`: the value after the word goes
SECRET_WORD = re.compile(r'(?i)([A-Za-z0-9_.-]*(?:pass(?:word|wd|phrase)?|token|secret|credential|api[ _-]?key|private[ _-]?key|key|'
                         r'authorization)[A-Za-z0-9_.-]*)(\s*[:=]\s*|\s+is\s+)(?:bearer\s+)?[^\s,;]+')
BEARER = re.compile(r'(?i)\bbearer\s+\S+')
FIRST = re.compile(r'^(?P<name>\S+)\s+(?P<state>running|exited:\d+|ended)\s+(?P<result>\S+)\s+(?P<started>\d{4}-\d\d-\d\dT\S+Z)\s+'
                   r'(?P<age>\S+)\s+(?P<idle>\S+)\s+(?P<pair>\S+)\s+(?P<title>.*?)\s+(?P<dir>[/~]\S*)(?P<rest>.*)$')
SECOND = re.compile(r'^(?P<tool>\S+)\s+(?P<acct>\S+)\s+(?P<id>[0-9A-Za-z-]{1,36}|-)\s+(?P<name>.*?)\s+(?P<state>idle|busy|unknown)\s+'
                    r'(?P<started>\d{4}-\d\d-\d\dT\S+Z|-)\s+(?P<age>\S+)\s+(?P<pid>\d+)\s+(?P<repo>\S+)\s+(?P<dir>\S.*?)\s*$')
STANDING = re.compile(r'^\s*(?:[-*]\s*)?\**Standing:\**\s*(\S.*)$')


# ---- seams the tests replace ----------------------------------------------------------------------------------------------

def now():
    return time.time()


def run(cmd, timeout=TOOL_TIMEOUT):
    """(exit code, stdout) of a command, or (None, reason) when it is not installed, did not run or took too long. The call is
    cut to what is left of the overall deadline; a hung tool and its children are killed as a group."""
    tool = shutil.which(cmd[0], path=f'{HOME()}/.local/bin:{os.environ.get("PATH", "")}')
    if tool is None:
        return None, f'{cmd[0]} is not installed'
    if DEADLINE is not None:
        left = DEADLINE - time.monotonic()
        if left <= 0:
            return None, f'{cmd[0]} not run: the overall time limit of the report was reached'
        timeout = min(timeout, left)
    try:
        proc = subprocess.Popen([tool, *cmd[1:]], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except OSError as e:
        return None, f'{cmd[0]} did not run: {type(e).__name__}'
    try:
        raw, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            proc.kill()
        proc.stdout.close()  # a detached descendant may still hold the write end
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        return None, f'{cmd[0]} did not run: it took longer than {int(timeout)}s'
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        DECODE_ISSUES.add(cmd[0])
        text = raw.decode('utf-8', errors='replace')
    return proc.returncode, text


def load_board():
    """scripts/machine-board.py as a module (its file name has a dash), or None."""
    path = Path(__file__).resolve().parent / 'machine-board.py'
    spec = importlib.util.spec_from_file_location('machine_board', path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules['machine_board'] = mod
    spec.loader.exec_module(mod)
    return mod


# ---- small helpers --------------------------------------------------------------------------------------------------------

def clean(text, limit=160):
    """One printable line: control characters (terminal escapes) dropped, secret-looking strings and URL credentials hidden.
    The text is cut to a few times the limit first, so a huge value costs little."""
    text = str(text)[:max(limit, 1) * 4 + 64]
    text = ''.join(c if c.isprintable() else ' ' for c in text)
    text = re.sub(r'(\w+://)[^/\s@]+@', r'\1', text)
    text = re.sub(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*', '[hidden]', text)
    text = SECRET_WORD.sub(lambda m: m.group(1) + m.group(2).rstrip() + ' [hidden]', text)
    text = BEARER.sub('bearer [hidden]', text)
    text = TOKEN.sub('[hidden]', text)
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


def md(text):
    """Untrusted text for markdown: no raw HTML, no link, image, emphasis, heading or table syntax."""
    text = str(text).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    text = re.sub(r'(?i)\b(https?|ftp)://', lambda m: m.group(1) + ':&#47;&#47;', text)
    return re.sub(r'([\\`*_\[\]()|!#~])', r'\\\1', text)


def epoch(value, at=None):
    """A plausible time in seconds (year 2000 to 2100) as a float, or None: NaN, infinity, text, a bool and a millisecond epoch
    are not times."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if value == value and EPOCH_MIN <= value <= EPOCH_MAX else None


def text_of(value, limit=40):
    """clean() of a value that must be a string; anything else is `unknown`."""
    return clean(value, limit) if isinstance(value, str) and value else 'unknown'


def parse_json(text, want):
    """The JSON value in `text` when it is a `want` (dict or list); None for anything else, including null."""
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, want) else None


def open_dir(base, parts):
    """A descriptor of the folder base/parts..., opened one component at a time without following a symlink below base."""
    fd = os.open(str(base), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def is_own_regular(st):
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()


def read_regular(base, parts, with_mtime=False):
    """The bytes of the file base/parts..., which must be a regular file of this user of at most MAX_FILE bytes. No symlink is
    followed, and a FIFO or device is refused before it is read. Raises OSError."""
    dfd = open_dir(base, parts[:-1])
    try:
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    finally:
        os.close(dfd)
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        if not is_own_regular(st):
            raise OSError('not a regular file of this user')
        data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise OSError('file is larger than the limit')
    return (data, st.st_mtime) if with_mtime else data


def read_home_text(*parts):
    """Strict UTF-8 text of a file below the home folder (see read_regular); raises OSError or UnicodeDecodeError."""
    return read_regular(HOME(), parts).decode('utf-8')


TITLE_PUNCT = " .,&():'-_"


def title_key(title):
    """What agent-start's title_taken compares titles by (agent-swarm.py has the same)."""
    return ' '.join(str(title).casefold().split()).rstrip(TITLE_PUNCT)


def norm(text):
    return re.sub(r'[^a-z0-9]', '', str(text).lower())


def ago(seconds):
    seconds = max(0, int(seconds))
    return f'{seconds // 86400}d' if seconds >= 86400 else f'{seconds // 3600}h' if seconds >= 3600 else f'{seconds // 60}m'


def when(epoch):
    return time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(epoch))


def parse_idle(text):
    m = re.fullmatch(r'(\d+)([smhd])', text or '')
    return int(m.group(1)) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[m.group(2)] if m else None


def local_label():
    return 'Mac' if platform.system() == 'Darwin' else 'ThinkPad'


def label_of(system):
    return {'Darwin': 'Mac', 'Linux': 'ThinkPad'}.get(system, 'other machine')


def row(machine, name, kind, **extra):
    base = {'name': clean(name, 80), 'machine': machine, 'kind': kind, 'account': 'unknown', 'content': 'unknown',
            'posture': 'unknown', 'state': 'unknown', 'last': None, 'doing': 'unknown', 'idle': 'unknown', 'reason': '',
            'stale': False, 'source': '', 'asof': None, 'title': clean(name, 80)}
    base.update(extra)
    return base


def basis(r):
    return f' ({r["basis"]})' if r.get('basis') else ''


def set_idle(r, hours, at=None):
    """The IDLE flag: IDLE only on a known last activity older than `hours`; unknown stays unknown."""
    at = now() if at is None else at
    if r.get('stale') or r['machine'] != local_label():
        r['idle'] = 'unknown'
        r['reason'] = (f'record of {ago(at - r["last"])} ago; ' if r['last'] else '') + 'its live state is not readable from here'
    elif r['state'] == 'unknown':
        r['idle'], r['reason'] = 'unknown', r['reason'] or 'state not readable'
    elif r['state'] in ('stopped', 'not started', 'off'):
        r['idle'], r['reason'] = 'n/a', r['reason'] or r['state']
    elif r['kind'] in ('scheduled cron task', 'elastic filler', 'machine job'):
        r['idle'], r['reason'] = 'n/a', r['reason'] or 'scheduled, not a session'
    elif epoch(r['last'], at) is None:
        r['idle'], r['reason'] = 'unknown', r['reason'] or 'no activity time readable'
    elif r['last'] > at + 300:
        r['idle'], r['reason'] = 'unknown', 'activity time is in the future: not trusted'
    elif at - r['last'] > hours * 3600:
        r['idle'], r['reason'] = 'IDLE', f'no activity for {ago(at - r["last"])}' + basis(r) + (f'; {r["reason"]}' if r['reason'] else '')
    else:
        r['idle'] = 'active'
        r['reason'] = f'last activity {ago(at - r["last"])} ago' + basis(r) + (f'; {r["reason"]}' if r['reason'] else '')


# ---- the local machine ----------------------------------------------------------------------------------------------------

def parse_agentd(text, stats=None):
    """([agent-start rows], [other session rows]) from `agentd list`. `stats` (a dict) is filled with: header (a session table or
    the heading of the second one was seen), dropped (table lines that did not parse), partial (a Claude home could not be
    listed) and runs (rows of the headless runs table, which are not read)."""
    stats = {} if stats is None else stats
    stats.update(header=False, dropped=0, partial=False, runs=0)
    first, second, mode = [], [], None
    for line in text.splitlines():
        if line.startswith('SESSION '):
            mode = 1
            stats['header'] = True
        elif line.startswith('TOOL '):
            mode = 2
            stats['header'] = True
        elif line.startswith('Other agent sessions on this machine'):
            mode = None
            stats['header'] = True
        elif line.startswith('Runs (agentd run)'):
            mode = 3
        elif not line.strip():
            mode = None if mode in (2, 3) else mode
        elif line.startswith('(could not list'):
            stats['partial'] = True
        elif line.startswith('('):
            continue  # a footer or `(none)`
        elif mode == 1:
            m = FIRST.match(line)
            if m:
                first.append(m.groupdict())
            else:
                stats['dropped'] += 1
        elif mode == 2:
            m = SECOND.match(line)
            if m:
                second.append(m.groupdict())
            else:
                stats['dropped'] += 1
        elif mode == 3 and not line.startswith('ID '):
            stats['runs'] += 1
    return first, second


HANDOFF_DIR = ('.local', 'state', 'agent-handoff')


def handoff_index():
    """{slug: [(file name, mtime, done mtime or None)]} of the named handoffs of this machine; only regular files of this user
    (a symlink, FIFO or other file is skipped); None when the folder cannot be read."""
    out = {}
    try:
        dfd = open_dir(HOME(), HANDOFF_DIR)
    except OSError:
        return None
    try:
        for name in os.listdir(dfd):
            m = re.fullmatch(r'named-(.+)-([0-9a-f]{10})\.md', name)
            if not m:
                continue
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except OSError:
                continue
            if not is_own_regular(st) or epoch(st.st_mtime) is None:
                continue
            try:
                done = os.stat(name[:-3] + '.done', dir_fd=dfd, follow_symlinks=False)
                done = done.st_mtime if is_own_regular(done) else None
            except OSError:
                done = None
            out.setdefault(m.group(1), []).append((name, st.st_mtime, done))
    except OSError:
        return None
    finally:
        os.close(dfd)
    return out


def slug_of(title):
    """The file-name part agent-handoff makes of a session name."""
    return re.sub(r'[^A-Za-z0-9._-]+', '_', title)[:60]


def handoff_status(text):
    """(the newest `Standing:` line or None, the first `# ` heading or None) of a handoff."""
    standing = heading = None
    for line in text.splitlines():
        if heading is None and line.startswith('# '):
            heading = line[2:]
        m = STANDING.match(line)
        if m:
            standing = m.group(1)
    return standing, heading


def doing_from(text, done=False):
    standing, heading = handoff_status(text)
    if standing:
        out = clean(standing, STANDING_MAX)
    elif heading:
        out = '(no Standing line) ' + clean(heading, 120)
    else:
        return 'unknown (handoff has no Standing line)'
    return ('task marked done: ' + out) if done else out


def attach_handoff(r, index, title):
    """Fill `doing` and the last activity from the named handoff of a session, when one exists. Files are matched by the slug of
    the session name only, so two checkouts of one name can be confused (documented limit)."""
    if index is None:
        r['doing'] = 'unknown (handoff folder unreadable)'
        return
    found = index.get(slug_of(title))
    if not found:
        r['doing'] = 'unknown (no handoff for this name)'
        return
    name, mtime, done = max(found, key=lambda f: f[1])
    try:
        text = read_regular(HOME(), HANDOFF_DIR + (name,)).decode('utf-8', errors='replace')
    except OSError:
        r['doing'] = 'unknown (handoff unreadable)'
        return
    r['doing'] = doing_from(text, done=done is not None and done >= mtime)
    if r['last'] is None or mtime > r['last']:
        r['last'], r['basis'] = mtime, 'last handoff save'


def agentd_mode(name, timeout=10):
    """The group, mode, title and pair `agentd status` gives for a session. Parsing stops at the `last screen:` line: what follows
    is terminal text of the session, which is not trusted."""
    rc, out = run(['agentd', 'status', name], timeout=timeout)
    info = {}
    if rc == 0:
        for line in out.splitlines():
            if line.startswith('last screen:'):
                break
            key, eq, value = line.partition('=')
            if eq and not line.startswith(' ') and key.strip() in ('group', 'mode', 'title', 'pair'):
                info.setdefault(key.strip(), value.strip())
    return info


def claude_sessions():
    """{first 8 characters of a session id: its entry} from `claude agents --json` (this account only), or None."""
    rc, out = run(['claude', 'agents', '--json'], timeout=30)
    data = parse_json(out, list) if rc == 0 else None
    if data is None:
        return None
    return {e['sessionId'][:8]: e for e in data if isinstance(e, dict) and isinstance(e.get('sessionId'), str)}


def collect_sessions(label, hours, report):
    report['sessions_ok'] = False  # true only when the whole session list was read and understood
    rc, out = run(['agentd', 'list'])
    if rc != 0:
        report['sources'].append(('agentd list', f'unknown: {clean(out, 100)}'))
        return []
    stats = {}
    first, second = parse_agentd(out, stats)
    if not stats['header']:
        report['sources'].append(('agentd list', 'unknown: the output has no session table (the format changed or the tool failed)'))
        return []
    index = handoff_index()
    claude = claude_sessions()
    notes = [f'{n} {what}' for n, what in ((stats['dropped'], 'line(s) not understood, so sessions may be missing'),
                                           (1 if stats['partial'] else 0, 'Claude home(s) could not be listed'),
                                           (stats['runs'], 'headless run(s) listed by agentd and not shown'))
             if n]
    report['sessions_ok'] = not (stats['dropped'] or stats['partial'])
    report['sources'].append(('agentd list', f'ok: {len(first)} agent-start session(s), {len(second)} other session(s)'
                              + ('; ' + '; '.join(notes) if notes else '')))
    report['sources'].append(('claude agents --json', 'ok' if claude is not None else 'unknown (not readable); waiting prompts not shown'))
    report['sources'].append(('agent-handoff files', 'ok' if index is not None else 'unknown (folder unreadable)'))
    rows = []
    budget = max(1, min(10, 40 // max(1, len(first))))  # seconds per `agentd status`, so many sessions cannot add up to minutes
    for s in first:
        title = '' if s['title'] == '-' else s['title']
        pair = s['pair'].split('+')
        swarm = s['rest'].split()[:1] == ['swarm'] or 'swarm' in pair[1:]
        r = row(label, title or s['name'], 'swarm long-lived agent' if swarm else 'interactive session',
                account=clean('+'.join(x for x in pair if x not in ('swarm', 'keep')), 40), source='agentd list',
                title=clean(title or s['name'], 80), session=clean(s['name'], 120))
        info = agentd_mode(s['name'], budget) if not s['name'].startswith('-') else {}
        if info.get('title') and info['title'] != '-':  # the list cuts a title over 28 characters
            title = info['title']
            r['name'] = r['title'] = clean(title, 80)
        r['content'] = clean(info.get('group', 'unknown'), 20)
        r['posture'] = clean('mode ' + info['mode'], 30) if info.get('mode') else 'unknown'
        idle = parse_idle(s['idle'])
        if s['state'] != 'running':
            r['state'], r['reason'] = 'stopped', clean(s['state'], 20)
        elif 'stalled:' in s['rest']:
            r['state'], r['reason'] = 'waiting', clean(s['rest'][s['rest'].index('stalled:'):], 80)
        else:
            r['state'] = 'idle' if idle is not None and idle >= SCREEN_IDLE else 'running'
        if idle is not None and s['state'] == 'running':
            r['last'], r['basis'] = epoch(now() - idle), 'screen last changed'
        attach_handoff(r, index, title or s['name'])
        rows.append(r)
    for s in second:
        manager = s['acct'].endswith('-manager')
        unnamed = s['name'] in ('', '-')
        r = row(label, s['id'] if unnamed and s['id'] != '-' else s['tool'] + ' session' if unnamed else s['name'],
                'machine job' if manager else 'interactive session',
                account=clean(s['tool'] if s['acct'].lstrip('.') == s['tool'] else s['tool'] + '/' + s['acct'].lstrip('.'), 40),
                source='agentd list', session=clean(s['id'], 40), title=clean(s['name'], 80))
        entry = (claude or {}).get(s['id'][:8])
        status = s['state']
        if entry and entry.get('status') in ('idle', 'busy', 'waiting'):
            status = entry['status']
            if entry.get('waitingFor'):
                r['reason'] = 'waiting for ' + clean(entry['waitingFor'], 40)
            if isinstance(entry.get('kind'), str) and entry['kind'] != 'interactive':
                r['kind'] = 'Remote Control session' if 'remote' in entry['kind'].lower() else f'session ({clean(entry["kind"], 20)})'
        r['state'] = {'busy': 'running', 'idle': 'idle', 'waiting': 'waiting'}.get(status, 'unknown')
        if status == 'busy':
            r['last'], r['basis'] = now(), 'busy now'
        if unnamed:
            r['doing'] = 'unknown (session has no name, so no handoff)'
        else:
            attach_handoff(r, index, s['name'])
        rows.append(r)
    return rows


def read_yaml(parts):
    """(mapping, '') of a YAML file below the home folder; (None, 'absent') when it is not there, (None, reason) otherwise."""
    if yaml is None:
        return None, 'PyYAML is not installed'
    try:
        data = yaml.safe_load(read_home_text(*parts))
    except FileNotFoundError:
        return None, 'absent'
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as e:
        return None, type(e).__name__
    return (data, '') if isinstance(data, dict) else (None, 'not a mapping')


def spec_agents(parts, machine):
    """{name: entry} of the declared agents for `machine` (or the only machine in the file) in a swarm.yml."""
    data, why = read_yaml(parts)
    if data is None:
        return None, why
    machines = data.get('machines')
    if not isinstance(machines, dict) or not machines:
        return {}, ''
    block = machines.get(machine) if isinstance(machine, str) and machine in machines else (
        next(iter(machines.values())) if len(machines) == 1 else None)
    out = {}
    agents = block.get('agents') if isinstance(block, dict) else None
    for entry in agents if isinstance(agents, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get('name'), str) and entry['name']:
            out[entry['name']] = entry
    return out, ''


def collect_swarm(label, hours, report, sessions):
    """Rows for the declared agents; a running session with the declared title is merged into its declared row."""
    rc, out = run(['agent-swarm', 'status', '--json'])
    # agent-swarm prints valid JSON and exits 1 when its status has errors (an unsigned spec): the JSON counts whatever the code
    status = parse_json(out, dict) if rc is not None else None
    if status is None:
        report['sources'].append(('agent-swarm status', f'unknown: {clean(out, 100)}'))
        status = {}
    else:
        errors = status.get('errors')
        report['sources'].append(('agent-swarm status', 'ok: applied %s, signature %s, spec %s%s' % (
            text_of(status.get('applied'), 12) if status.get('applied') else 'none', text_of(status.get('signature'), 20),
            text_of(status.get('spec'), 30), f'; exit {rc}, {len(errors)} error(s) reported' if isinstance(errors, list) and errors else '')))
    status_ok = bool(status)
    machine = status.get('machine') if isinstance(status.get('machine'), str) else ''
    applied = {a.get('name') for a in status.get('agents') or [] if isinstance(a, dict)} if isinstance(status.get('agents'), list) else set()
    sources = (('staged', ('.local', 'state', 'fleet-staging', 'swarm', 'swarm.yml')),
               ('installed', ('.config', 'laptop-setup', 'swarm', 'swarm.yml')))
    declared, where = {}, {}
    for tag, parts in sources:
        found, why = spec_agents(parts, machine)
        if found is None:
            report['sources'].append((f'swarm spec ({tag})', 'absent' if why == 'absent' else f'unknown: {why}'))
            continue
        report['sources'].append((f'swarm spec ({tag})', f'ok: {len(found)} agent(s)'))
        for name, entry in found.items():
            declared[name] = entry  # the installed spec is read last: what runs wins over what is staged
            where.setdefault(name, []).append(tag)
    unsigned = status.get('signature') in (None, 'none') or not status.get('verified')
    known = status_ok and report.get('sessions_ok', True)
    # Reserve named sessions before any earlier declaration can claim them by a stale title.
    rows, merged, named = [], set(), {}
    for name, entry in declared.items():
        # the swarm names its session <harness>-<account>-<folder>-<name> (agent-swarm session_prefix), whatever title an earlier spec
        # gave it: that is the agent's own session; any other session counts only by the exact launch title
        pair = entry.get('pair') if isinstance(entry.get('pair'), str) and '/' in entry['pair'] else None
        folder = os.path.basename(entry['dir'].rstrip('/')) + '-' if isinstance(entry.get('dir'), str) and entry['dir'].strip('/') else ''
        prefix = re.sub(r'[^A-Za-z0-9_-]', '_', '%s-%s-' % tuple(pair.split('/', 1)) + folder) if pair else None
        tail = re.sub(r'[^A-Za-z0-9_-]', '_', str(name))
        # with the folder known the session name is exact; without it a shorter name must not take the session of a longer declared name
        longer = ['-' + re.sub(r'[^A-Za-z0-9_-]', '_', str(o)) for o in declared if len(str(o)) > len(str(name))]
        own = (lambda n: n == prefix + tail) if folder else (
            lambda n: n.startswith(prefix) and n.endswith('-' + tail) and not any(n.endswith(x) for x in longer))
        live = next((s for s in sessions if prefix and s['kind'] == 'swarm long-lived agent'
                     and id(s) not in merged and own(str(s.get('session', '')))), None)
        if live is not None:
            named[name] = live
            merged.add(id(live))
    for name, entry in declared.items():
        title = entry['title'] if isinstance(entry.get('title'), str) and entry['title'] else name
        # ensure starts an open or personal agent as `<title>-<content>`, an internal one under its title (agent-swarm launch_title), and
        # agent-start compares titles by title_key: a session with only the declared title of an open agent is another session
        content = entry.get('content')
        launch = title if content in (None, 'internal') else '%s-%s' % (title.rstrip(TITLE_PUNCT), content)
        live = named.get(name) or next((s for s in sessions if s['kind'] != 'machine job'
                                        and id(s) not in merged and title_key(s['title']) == title_key(launch)), None)
        r = live or row(label, title, 'swarm long-lived agent', source='swarm spec')
        by_swarm = live is not None and live['kind'] == 'swarm long-lived agent'
        if live is not None:
            merged.add(id(live))
        r['kind'] = 'swarm long-lived agent'
        r['title'] = r['name'] = clean(title, 80)
        for key, field in (('pair', 'account'), ('content', 'content')):
            if isinstance(entry.get(key), str) and entry[key]:
                r[field] = clean(entry[key], 40 if field == 'account' else 20)
        if isinstance(entry.get('posture'), str) and isinstance(entry.get('mode'), str):
            r['posture'] = clean(f'{entry["posture"]}, mode {entry["mode"]}', 40)
        r['spec'] = '+'.join(where[name])
        if live is None:
            if not known:
                r['state'], r['doing'] = 'unknown', 'unknown'
                r['reason'] = ('the session list could not be read completely' if status_ok else 'agent-swarm status could not be read') + \
                    ': cannot say whether it runs'
            else:
                r['state'], r['doing'] = ('stopped', 'not running') if name in applied else ('not started', 'not started')
                r['reason'] = ('applied in the swarm snapshot but no session of that title' if name in applied else
                               'declared in the %s spec, ' % '+'.join(where[name]) +
                               ('signature missing: nothing runs it' if unsigned else 'not in the applied snapshot'))
        else:
            r['reason'] = (r['reason'] + '; ' if r['reason'] else '') + 'declared in the %s spec; %s' % (
                '+'.join(where[name]), 'started by the swarm' if by_swarm else 'running outside it')
        rows.append(r)
    return rows + [s for s in sessions if id(s) not in merged]


def task_rows(label, parts, tag):
    data, why = read_yaml(parts)
    if data is None:
        return None, why
    listed = data.get('tasks')
    tasks = [t for t in listed if isinstance(t, dict) and isinstance(t.get('id'), str)] if isinstance(listed, list) else []
    settings = data.get('settings') if isinstance(data.get('settings'), dict) else {}
    elastic = settings.get('elastic') if isinstance(settings.get('elastic'), dict) else {}
    return {'tasks': tasks, 'elastic': elastic, 'tag': tag}, ''


def collect_cron(label, hours, report):
    rc, out = run(['delegate-cron', 'status', '--json'])
    status = parse_json(out, dict) if rc is not None else None  # the JSON counts whatever the exit code
    trusted = status is not None and status.get('trust') == 'ok'
    if status is None:
        report['sources'].append(('delegate-cron status', f'unknown: {clean(out, 100)}'))
    else:
        tick = epoch(status.get('last_tick'))
        report['sources'].append(('delegate-cron status', 'ok: catalog %s, last tick %s' % (
            'trusted' if trusted else 'NOT trusted (' + text_of(status.get('trust'), 90) + ')',
            f'{ago(now() - tick)} ago' if tick else 'never')))
    found, where, elastic, elastic_tag = {}, {}, {}, ''
    for tag, parts in (('staged', ('.local', 'state', 'fleet-staging', 'delegate-cron', 'catalog.yml')),
                       ('installed', ('.config', 'laptop-setup', 'delegate-cron', 'catalog.yml'))):
        got, why = task_rows(label, parts, tag)
        if got is None:
            report['sources'].append((f'cron catalog ({tag})', 'absent' if why == 'absent' else f'unknown: {why}'))
            continue
        report['sources'].append((f'cron catalog ({tag})', f'ok: {len(got["tasks"])} task(s)'))
        for t in got['tasks']:
            found[t['id']] = t  # the installed catalog is read last: what runs wins over what is staged
            where.setdefault(t['id'], []).append(tag)
        if got['elastic']:
            elastic, elastic_tag = got['elastic'], tag
    views = (status or {}).get('tasks')
    views = views if isinstance(views, dict) else {}
    listed = (status or {}).get('running')
    running = {r.get('id') for r in listed if isinstance(r, dict)} if isinstance(listed, list) else set()
    rows = []
    for tid, t in found.items():
        r = row(label, tid, 'scheduled cron task', account='delegate pick', content=text_of(t.get('content'), 20),
                posture='read-only review', source='cron catalog', spec='+'.join(where[tid]))
        view = views.get(tid) if isinstance(views.get(tid), dict) else {}
        last = view.get('last') if isinstance(view.get('last'), dict) else {}
        r['last'] = epoch(last.get('at'))
        cron = text_of(t.get('cron'), 30)
        if status is None:
            r['state'], r['doing'] = 'unknown', f'cron {cron}'
        elif not trusted:
            r['state'], r['reason'] = 'not started', 'catalog unsigned or untrusted: no run starts'
            r['doing'] = f'cron {cron}; not scheduled until signed'
        elif 'installed' not in where[tid]:
            r['state'], r['reason'] = 'not started', 'in the staged catalog only: not installed, so not scheduled'
            r['doing'] = f'cron {cron}; not scheduled until installed'
        elif tid in running:
            r['state'], r['doing'] = 'running', f'cron {cron}; a run is in progress'
        elif status.get('paused'):
            r['state'], r['reason'] = 'stopped', 'delegate-cron is paused'
            r['doing'] = f'cron {cron}; nothing starts while it is paused'
        else:
            r['state'] = 'stopped' if view.get('stopped') else 'waiting'
            r['reason'] = clean(view.get('stopped') or '', 60)
            r['doing'] = f'cron {cron}; next {clean(view.get("next") or "?", 24)}; last {clean(last.get("outcome", "none"), 20)}'
        rows.append(r)
    if elastic:
        r = row(label, 'elastic filler', 'elastic filler', account='delegate pick', content=text_of(elastic.get('content'), 20),
                posture='read-only review', source='cron catalog')
        flag = status.get('elastic') if status is not None and isinstance(status.get('elastic'), dict) else {}
        paused = status is not None and (status.get('paused') or status.get('paused_elastic'))
        disabled = status is not None and status.get('elastic_enabled') is False
        staged_only = elastic_tag != 'installed'
        r['state'] = 'unknown' if status is None else 'off' if not trusted or staged_only or flag.get('off') or paused or disabled else 'waiting'
        r['reason'] = ('catalog unsigned or untrusted: no filler starts' if status is not None and not trusted
                       else 'in the staged catalog only: not installed, so no filler starts' if staged_only
                       else 'paused: no filler starts' if paused else 'disabled in the catalog: no filler starts' if disabled else '')
        r['doing'] = f'spare-quota rotation, {clean(elastic.get("workers", "?"), 6)} worker(s), prompts {clean(elastic.get("prompts", "?"), 30)}'
        rows.append(r)
    return rows


def running(unit):
    """A service that is doing its work: running, or a oneshot between its start and its exit (activating/start)."""
    return (unit.get('active'), unit.get('sub')) in (('active', 'running'), ('activating', 'start'))


def collect_jobs(label, report):
    """Machine jobs: the user's systemd timers and agent services (Linux), or launchd labels (macOS)."""
    if platform.system() == 'Darwin':
        return jobs_launchd(label, report)
    rc, out = run(['systemctl', '--user', 'list-timers', '--all', '--output=json', '--no-pager'])
    rc2, out2 = run(['systemctl', '--user', 'list-units', '--all', '--output=json', '--no-pager'])
    timers = parse_json(out, list) if rc == 0 else None
    units = parse_json(out2, list) if rc2 == 0 else None
    if timers is None or units is None:
        report['sources'].append(('systemd user units', 'unknown: not readable'))
        return []
    state = {u.get('unit'): u for u in units if isinstance(u, dict) and isinstance(u.get('unit'), str)}
    rows, armed = [], set()
    for t in timers:
        name = t.get('unit') if isinstance(t, dict) else None
        if not isinstance(name, str) or not JOB_UNITS.match(name):
            continue
        activates = t.get('activates') if isinstance(t.get('activates'), str) else ''
        armed.add(activates)
        svc, own = state.get(activates, {}), state.get(name)
        r = row(label, name.removesuffix('.timer'), 'machine job', source='systemd', content='n/a', posture='n/a', account='n/a')
        last = t.get('last')
        nxt = t.get('next')
        last = epoch(last / 1e6) if isinstance(last, (int, float)) and not isinstance(last, bool) and last > 0 else None
        nxt = epoch(nxt / 1e6) if isinstance(nxt, (int, float)) and not isinstance(nxt, bool) and nxt > 0 else None
        # the state comes from the timer unit itself and from the service it starts
        if own is None:
            r['state'], r['reason'] = 'unknown', 'the timer unit is not in the unit list'
        elif own.get('active') != 'active':
            r['state'], r['reason'] = 'stopped', 'timer is ' + text_of(own.get('active'), 20)
        elif svc.get('active') == 'failed':
            r['state'], r['reason'] = 'stopped', 'last run failed'
        elif running(svc):
            r['state'] = 'running'
        else:
            r['state'] = 'waiting'
        r['last'] = last
        r['doing'] = 'timer; last fired %s; next %s' % (f'{ago(now() - last)} ago' if last else 'never',
                                                         f'in {ago(nxt - now())}' if nxt else 'none')
        rows.append(r)
    for name, u in sorted(state.items()):
        if name.endswith('.service') and JOB_UNITS.match(name) and name not in armed and running(u):
            rows.append(row(label, name.removesuffix('.service'), 'machine job', source='systemd', content='n/a', posture='n/a',
                            account='n/a', state='running', doing='service running'))
    report['sources'].append(('systemd user units', f'ok: {len(rows)} fleet job(s)'))
    return rows


def jobs_launchd(label, report):
    rc, out = run(['launchctl', 'list'])
    if rc != 0:
        report['sources'].append(('launchd', f'unknown: {clean(out, 80)}'))
        return []
    rows = []
    for line in out.splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) == 3 and re.search(r'(agent|delegate|claude)', parts[2]):
            pid, code, name = parts
            r = row(label, name, 'machine job', source='launchd', content='n/a', posture='n/a', account='n/a')
            r['state'] = 'running' if pid.isdigit() else ('stopped' if code not in ('0', '-') else 'waiting')
            r['doing'] = 'launch agent loaded' + ('' if r['state'] != 'stopped' else f'; last exit {clean(code, 8)}')
            rows.append(r)
    report['sources'].append(('launchd', f'ok: {len(rows)} fleet job(s)'))
    return rows


def collect_owner_todo(report):
    rc, out = run(['todo-here', 'list', '--json'])
    data = parse_json(out, dict) if rc == 0 else None
    items = data.get('items') if data is not None else None
    if not isinstance(items, list):
        report['sources'].append(('todo-here list', 'unknown (not readable)'))
        return []
    report['sources'].append(('todo-here list', f'ok: {len(items)} item(s)'))
    rows = []
    for i in items:
        if not isinstance(i, dict):
            continue
        needs = i.get('needs')
        needs = [needs] if isinstance(needs, str) else needs if isinstance(needs, list) else []
        rows.append({'id': clean(i.get('id'), 60), 'needs': clean(', '.join(str(n) for n in needs), 60), 'what': clean(i.get('what'), 100),
                     'age': clean(i.get('age'), 10), 'by': clean(i.get('by'), 30)})
    return rows


# ---- the other machine: shared notes and the inventory --------------------------------------------------------------------

def remote_label(mid, system, local):
    """The name of another machine: its OS label when that differs from this machine's, else a label made from its machine id."""
    name = label_of(system)
    return name if name not in (local, 'other machine') else f'other machine {clean(mid, 20)}'


def collect_remote(label, hours, report):
    """Rows for the other machine(s) from the shared notes store: handoffs and the fleet-state note. Stale by construction."""
    try:
        board = load_board()
        found = board.machines()
        here = board.this_machine()
    except Exception as e:  # the board raises its own BoardError; any failure here is only "unknown"
        report['sources'].append(('shared notes: machine records', f'unknown: {clean(type(e).__name__ + " " + str(e), 100)}'))
        return []
    if found is None or here is None or not isinstance(found, dict):
        report['sources'].append(('shared notes: machine records', 'unknown: the shared notes store is not set up on this machine '
                                                                   '(make agent-notes-init); the other machine cannot be read'))
        return []
    others = {mid: v for mid, v in found.items() if mid != here and isinstance(v, (tuple, list)) and len(v) == 2 and isinstance(v[1], dict)}
    report['sources'].append(('shared notes: machine records', f'ok: {len(others)} other machine(s) published'))
    rows = []
    since = int(now()) - NOTES_DAYS * 86400
    rc, out = run(['agent-notes', 'read', '--area', 'handoff', '--latest', '--json', '--since', str(since)], timeout=90)
    notes = []
    if rc == 0:
        for line in out.splitlines():
            n = parse_json(line, dict)
            if n is not None and n.get('author') in others and isinstance(n.get('id'), str) and isinstance(n.get('payload'), dict):
                notes.append(n)
        report['sources'].append(('shared notes: handoffs', f'ok: {len(notes)} handoff note(s) of other machines in {NOTES_DAYS} days'))
    else:
        report['sources'].append(('shared notes: handoffs', f'unknown: {clean(out, 100)}'))
    for mid, (stamp, body) in sorted(others.items(), key=lambda kv: str(kv[0])):
        mlabel = remote_label(mid, body.get('os'), label)
        stamp = epoch(stamp)
        seen = body.get('fleet') if isinstance(body.get('fleet'), dict) else {}
        try:
            board_line = board.fleet_line(seen) if seen else 'no fleet state published'
        except Exception:
            board_line = 'fleet state not readable'
        r = row(mlabel, 'fleet state', 'machine job', source='shared notes', content='n/a', posture='n/a', account='n/a', stale=True,
                asof=stamp, last=stamp, state='unknown', doing=clean(str(board_line).strip(), 220),
                reason=f'last published {ago(now() - stamp)} ago: a record, not live' if stamp else 'publish time unknown: a record, not live')
        rows.append(r)
        for n in notes:
            if n['author'] != mid or n['id'].endswith(':ack') or ':stop-failure:' in n['id']:
                continue
            text = n['payload'].get('text')
            if not isinstance(text, str):
                continue
            standing, heading = handoff_status(text)
            stem = n['id'].split(':', 1)[-1]
            m = re.fullmatch(r'named-(.+)-[0-9a-f]{10}', stem)
            name = clean((m.group(1).replace('_', ' ') if m else (heading or stem)), 80)
            ts = epoch(n.get('ts'))
            r = row(mlabel, name, 'interactive session', source='shared notes (handoff)', stale=True, asof=ts, last=ts,
                    doing=clean(standing, STANDING_MAX) if standing else ('(no Standing line) ' + clean(heading or '', 100)).strip(),
                    state='unknown', reason='')
            rows.append(r)
    return rows


INVENTORY_DIR = ('.local', 'state', 'agent-start', 'results')


def read_inventory(path):
    """(text, mtime, '') of the inventory file, or (None, None, why). Only a regular file of this user inside
    ~/.local/state/agent-start/results or this repository is read, and no symlink is followed."""
    given = Path(os.path.abspath(path))
    here = Path(__file__)
    for root in (HOME().joinpath(*INVENTORY_DIR), here.resolve().parent.parent, here.absolute().parent.parent):
        root = Path(os.path.abspath(root))
        try:
            parts = given.relative_to(root).parts
        except ValueError:
            continue
        if not parts:
            continue
        try:
            data, mtime = read_regular(root, parts, with_mtime=True)
        except FileNotFoundError:
            return None, None, 'absent'
        except OSError as e:
            return None, None, 'unreadable: ' + clean(e.strerror or type(e).__name__, 60)
        return data.decode('utf-8', errors='replace'), mtime, ''
    return None, None, 'refused: the inventory must be a file inside ~/.local/state/agent-start/results or the repository'


def parse_inventory_text(text):
    """[(section, columns)] rows of the agent, task, job and rotation tables of the gitops inventory (a markdown file)."""
    out, header = [], None
    for line in text.splitlines():
        if not line.startswith('|'):
            header = None
            continue
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if set(''.join(cells)) <= set('-: '):
            continue
        if cells[0] in ('#', 'Task', 'Job', 'Rotation'):
            header = cells[0]
            continue
        if header:
            out.append((header, cells))
    return out


def parse_inventory(path):
    text, _, _ = read_inventory(path)
    return None if text is None else parse_inventory_text(text)


def inventory_rows(path, local, report, existing):
    """Rows for inventory entries that nothing else produced, and the checklist of which entries were matched."""
    text, stamp, why = read_inventory(path)
    if text is None:
        report['sources'].append(('inventory checklist', f'{"absent" if why == "absent" else "unknown"}: {why} ({clean(path, 100)})'))
        return [], []
    items = parse_inventory_text(text)
    stamp = epoch(stamp)
    have = {(r['machine'], norm(r['name'])) for r in existing} | {(r['machine'], norm(r['title'])) for r in existing}
    rows, checklist = [], []
    for header, c in items:
        if header == '#' and len(c) >= 7:
            name, machine, pair, cls, what, status, kind = c[1], c[2], c[3], c[4], c[5], c[6], 'swarm long-lived agent'
        elif header == 'Task' and len(c) >= 6:
            name, machine, cls, what, status, kind = c[0], c[1], c[3], c[4], c[5], 'scheduled cron task'
            pair = 'delegate pick'
        elif header == 'Job' and len(c) >= 3:
            name, kind, what, status, cls, pair = c[0], 'machine job', c[3] if len(c) > 3 else '', '', 'n/a', 'n/a'
            for machine, cell in (('ThinkPad', c[1]), ('Mac', c[2])):
                if machine == local:
                    continue
                key = (machine, norm(name))
                checklist.append({'machine': machine, 'name': clean(name, 60), 'kind': kind, 'matched': key in have})
                if key not in have:
                    have.add(key)
                    rows.append(row(machine, name, 'machine job', source='inventory', stale=True, asof=stamp, last=stamp,
                                    content='n/a', posture='n/a', account='n/a', state='unknown',
                                    doing=clean(f'inventory says "{cell}"; {what}', 160),
                                    reason='inventory file, not a live read'))
            continue
        else:
            continue
        machine = {'ThinkPad': 'ThinkPad', 'Mac': 'Mac'}.get(machine, machine)
        key = (machine, norm(name))
        matched = key in have
        checklist.append({'machine': clean(machine, 20), 'name': clean(name, 60), 'kind': kind, 'matched': matched})
        if not matched:
            have.add(key)
            rows.append(row(clean(machine, 20), name, kind, source='inventory', stale=True, asof=stamp, last=stamp, account=clean(pair, 30),
                            content=clean(cls, 20), posture='draft-only (inventory)' if kind.startswith('swarm') else 'unknown',
                            state='unknown', doing=clean(f'{what}; inventory status: {status}', 200),
                            reason='declared in the inventory file; no live or shared-notes record found'))
    skipped = sum(1 for h, _ in items if h == 'Rotation')
    report['sources'].append(('inventory checklist', f'ok: {len(checklist)} entries, {sum(1 for x in checklist if x["matched"])} matched '
                                                       f'by a live or shared-notes row'
                              + (f'; {skipped} Rotation row(s) are not agents and not shown' if skipped else '')))
    return rows, checklist


# ---- build and render -----------------------------------------------------------------------------------------------------

def default_inventory():
    """The newest agents-gitops-inventory-*.md in ~/.local/state/agent-start/results, or None."""
    try:
        dfd = open_dir(HOME(), INVENTORY_DIR)
    except OSError:
        return None
    try:
        names = sorted(n for n in os.listdir(dfd) if re.fullmatch(r'agents-gitops-inventory-[A-Za-z0-9._-]*\.md', n))
    except OSError:
        names = []
    finally:
        os.close(dfd)
    return HOME().joinpath(*INVENTORY_DIR, names[-1]) if names else None


def build(hours=IDLE_HOURS, inventory='auto', remote=True):
    label = local_label()
    report = {'generated': int(now()), 'idle_hours': hours, 'local': label, 'sources': [], 'rows': [], 'checklist': [], 'owner_todo': []}
    sessions = collect_sessions(label, hours, report)
    rows = collect_swarm(label, hours, report, sessions)
    rows += collect_cron(label, hours, report)
    rows += collect_jobs(label, report)
    if remote:
        rows += collect_remote(label, hours, report)
    path = default_inventory() if inventory == 'auto' else (Path(inventory) if inventory else None)
    if path:
        extra, report['checklist'] = inventory_rows(path, label, report, rows)
        rows += extra
    elif inventory == 'auto':
        report['sources'].append(('inventory checklist', 'absent: no agents-gitops-inventory-*.md in ~/.local/state/agent-start/results; '
                                                         'the other machine has only what shared notes give'))
    report['owner_todo'] = collect_owner_todo(report)
    for r in rows:
        if r['asof'] is not None:
            r['stale'] = r['stale'] or now() - r['asof'] > STALE_SECONDS
        set_idle(r, hours, now())
    order = {k: i for i, k in enumerate(KINDS)}
    rows.sort(key=lambda r: (r['machine'] != label, r['machine'], order.get(r['kind'], 9), r['name'].lower()))
    report['rows'] = rows
    report.pop('sessions_ok', None)
    report['gaps'] = gaps(report)
    return report


def gaps(report):
    out = []
    local = report['local']
    other = 'Mac' if local == 'ThinkPad' else 'ThinkPad'
    if not any(r['source'].startswith('shared notes') for r in report['rows']):
        out.append(f'The {other} is not readable from here: the shared notes store gave no record of it (see the sources). '
                   f'Its rows, if any, come from the inventory file and show state unknown.')
    out.append(f'Only handoffs, the fleet-state line and the inventory reach this machine from the {other}: no session list, '
               'tmux, agentd or launchd state is published (docs/agent-machines.md, "Running agents and claims: not built").')
    out.append('Remote Control sessions are shown only when `claude agents --json` of this account labels them; other accounts '
               'are not read.')
    out.append('A named session without a Standing line in its handoff shows its heading, not its task. A handoff is matched to a '
               'session by the session name only, so two checkouts with the same name can show each other\'s Standing line.')
    out.append('The headless runs table of agentd (delegate runs and other one-offs) is not read, and a first-table row whose '
               'directory has a space may not parse (it is counted in the agentd list source line).')
    bad = sorted(n for n, s in report['sources'] if s.startswith('unknown'))
    if bad:
        out.append('Unreadable sources, whose rows are unknown: ' + ', '.join(bad) + '.')
    if DECODE_ISSUES:
        out.append('Output that was not valid UTF-8 (shown with replacement characters): ' + ', '.join(sorted(DECODE_ISSUES)) + '.')
    return out


def cell(text, limit=200):
    """Untrusted text as one markdown table cell: cleaned, then escaped (no raw HTML, link, emphasis or table syntax)."""
    return md(clean(text, limit))


def render_md(report):
    rows, hours = report['rows'], report['idle_hours']
    lines = [f'# Agents report, {when(report["generated"])}', '',
             f'IDLE means no activity for more than {hours} hours. unknown means the source could not say; it is never shown as idle. '
             f'Rows marked stale are records of another machine or file, with the time they are from.', '']
    states = {}
    for r in rows:
        states[r['state']] = states.get(r['state'], 0) + 1
    idle = [r for r in rows if r['idle'] == 'IDLE']
    lines.append('Summary: %d rows; %s; IDLE: %d; unknown idle state: %d.' % (
        len(rows), md(', '.join(f'{v} {clean(k, 20)}' for k, v in sorted(states.items()))), len(idle),
        sum(1 for r in rows if r['idle'] == 'unknown')))
    lines.append('')
    for machine in dict.fromkeys(r['machine'] for r in rows):
        mine = [r for r in rows if r['machine'] == machine]
        here = ' (this machine, read live)' if machine == report['local'] else ' (from shared notes and files, stale)'
        lines += [f'## {cell(machine)}{here}', '',
                  '| Agent | Kind | Account | Class | Mode | State | Last activity | Doing now | IDLE |',
                  '| --- | --- | --- | --- | --- | --- | --- | --- | --- |']
        for r in mine:
            last = 'unknown' if r['last'] is None else f'{when(r["last"])} ({ago(report["generated"] - r["last"])} ago)'
            if r['stale'] and r['asof'] is not None:
                last = f'as of {when(r["asof"])}, stale'
            state = r['state'] + (' (stale)' if r['stale'] else '')
            flag = r['idle'] + (f': {r["reason"]}' if r['reason'] else '')
            lines.append('| ' + ' | '.join(cell(x) for x in (r['name'], r['kind'], r['account'], r['content'], r['posture'], state, last,
                                                              r['doing'], flag)) + ' |')
        lines.append('')
    if idle:
        lines += ['## Idle agents', ''] + [f'- {cell(r["machine"])}: {cell(r["name"])}: {cell(r["reason"])}' for r in idle] + ['']
    lines += ['## Waiting for the owner (todo-here, read only)', '']
    lines += [f'- {cell(t["id"])} \\[{cell(t["needs"])}\\] {cell(t["what"])} ({cell(t["age"])})' for t in report['owner_todo']] or ['- none read']
    miss = [c for c in report['checklist'] if not c['matched']]
    if report['checklist']:
        lines += ['', '## Inventory checklist', '',
                  f'{len(report["checklist"]) - len(miss)} of {len(report["checklist"])} inventory entries have a live or shared-notes row; '
                  f'{len(miss)} appear only as declared (state unknown): '
                  + (', '.join(cell(f'{c["machine"]} {c["name"]}') for c in miss) or 'none') + '.']
    lines += ['', '## Sources', ''] + [f'- {cell(n)}: {cell(s, 400)}' for n, s in report['sources']]
    lines += ['', '## Gaps', ''] + [f'- {cell(g, 500)}' for g in report['gaps']]
    return '\n'.join(lines) + '\n'


def render_html(report):
    head = ('Agent', 'Machine', 'Kind', 'Account', 'Class', 'Mode', 'State', 'Last activity', 'Doing now', 'IDLE')
    esc = lambda x: html.escape(clean(x, 300), quote=True)  # noqa: E731
    body = []
    for r in report['rows']:
        last = 'unknown' if r['last'] is None else when(r['last'])
        cells = (r['name'], r['machine'], r['kind'], r['account'], r['content'], r['posture'], r['state'] + (' (stale)' if r['stale'] else ''),
                 last, r['doing'], r['idle'] + (': ' + r['reason'] if r['reason'] else ''))
        body.append('<tr class="%s">%s</tr>' % ('idle' if r['idle'] == 'IDLE' else '', ''.join(f'<td>{esc(c)}</td>' for c in cells)))
    sources = ''.join(f'<li>{esc(n)}: {esc(s)}</li>' for n, s in report['sources'])
    return ('<!doctype html><meta charset="utf-8"><title>Agents report</title><style>body{font:14px sans-serif;margin:1em}'
            'table{border-collapse:collapse}td,th{border:1px solid #888;padding:2px 6px;vertical-align:top}tr.idle{background:#fde}</style>'
            f'<h1>Agents report, {when(report["generated"])}</h1><table><tr>' + ''.join(f'<th>{h}</th>' for h in head) + '</tr>'
            + ''.join(body) + f'</table><h2>Sources</h2><ul>{sources}</ul>'
            + '<h2>Gaps</h2><ul>' + ''.join(f'<li>{esc(g)}</li>' for g in report['gaps']) + '</ul>')


def write_private(path, text):
    """Write `text` to a new 0600 file next to `path` (O_EXCL, no symlink followed) and rename it over `path`: an existing file of
    any mode ends 0600, a symlink at `path` is replaced and not followed, and a failed write leaves the old file."""
    folder, base = os.path.split(os.path.abspath(path))
    tmp = os.path.join(folder, f'.{base}.{os.getpid()}.{os.urandom(4).hex()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(folder, base))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv=None):
    global DEADLINE
    p = argparse.ArgumentParser(prog='agents-report', description=__doc__.split('\n')[0])
    p.add_argument('--json', action='store_true', help='print JSON instead of markdown')
    p.add_argument('--html', metavar='FILE', help='also write an HTML page (mode 0600)')
    p.add_argument('--idle-hours', type=float, default=IDLE_HOURS, help='hours without activity that make an agent IDLE (default 6)')
    p.add_argument('--inventory', default='auto', help='the gitops inventory markdown used as a checklist (default: the newest '
                                                       'agents-gitops-inventory-*.md in ~/.local/state/agent-start/results; "" for none; '
                                                       'a file must be inside that folder or the repository)')
    p.add_argument('--no-remote', action='store_true', help="do not read the other machine's records from the shared notes store")
    args = p.parse_args(argv)
    if not 0 < args.idle_hours <= 24 * 365:
        p.error('--idle-hours must be between 0 and 8760')
    DEADLINE = time.monotonic() + RUN_LIMIT
    try:
        report = build(args.idle_hours, args.inventory, not args.no_remote)
    finally:
        DEADLINE = None
    failed = False
    if args.html:
        page = render_html(report)  # rendered before anything is written
        try:
            write_private(args.html, page)
        except OSError as e:
            print(f'agents-report: cannot write {clean(args.html, 100)}: {e.strerror or type(e).__name__}', file=sys.stderr)
            failed = True
    sys.stdout.write(json.dumps(report, indent=1, sort_keys=True) + '\n' if args.json else render_md(report))
    if not any(s.startswith('ok') for _, s in report['sources']):
        print('agents-report: every source was unreadable; nothing here is known', file=sys.stderr)
        failed = True
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
