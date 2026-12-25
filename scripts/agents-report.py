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
KINDS = ('swarm long-lived agent', 'interactive session', 'Remote Control session', 'scheduled cron task', 'elastic filler',
         'machine job', 'declared (inventory)')
# systemd units that belong to the agent fleet (user timers and services).
JOB_UNITS = re.compile(r'^(agent|agentd|delegate|claude|laptop-agent|laptop-auto)[-@.]')
TOKEN = re.compile(r'\b(?:gh[pousr]_|github_pat_|sk-|xox[abprs]-|AKIA|AIza|glpat-)[A-Za-z0-9_\-]{8,}|(?=[A-Za-z0-9+=_]*\d)(?=[A-Za-z0-9+=_]*[A-Za-z])[A-Za-z0-9+=_]{40,}')
FIRST = re.compile(r'^(?P<name>\S+)\s+(?P<state>running|exited:\d+|ended)\s+(?P<result>\S+)\s+(?P<started>\d{4}-\d\d-\d\dT\S+Z)\s+'
                   r'(?P<age>\S+)\s+(?P<idle>\S+)\s+(?P<pair>\S+)\s+(?P<title>.*?)\s+(?P<dir>[/~]\S*)(?P<rest>.*)$')
SECOND = re.compile(r'^(?P<tool>\S+)\s+(?P<acct>\S+)\s+(?P<id>[0-9a-f]{8}|-)\s+(?P<name>.*?)\s+(?P<state>idle|busy|unknown)\s+'
                    r'(?P<started>\d{4}-\d\d-\d\dT\S+Z|-)\s+(?P<age>\S+)\s+(?P<pid>\d+)\s+(?P<repo>\S+)\s+(?P<dir>\S+)\s*$')
STANDING = re.compile(r'^\s*(?:[-*]\s*)?\**Standing:\**\s*(\S.*)$')


# ---- seams the tests replace ----------------------------------------------------------------------------------------------

def now():
    return time.time()


def run(cmd, timeout=TOOL_TIMEOUT):
    """(exit code, stdout) of a command, or (None, reason) when it is not installed, did not run or took too long."""
    tool = shutil.which(cmd[0], path=f'{HOME()}/.local/bin:{os.environ.get("PATH", "")}')
    if tool is None:
        return None, f'{cmd[0]} is not installed'
    try:
        done = subprocess.run([tool, *cmd[1:]], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f'{cmd[0]} did not run: {type(e).__name__}'
    return done.returncode, done.stdout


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
    """One printable line: control characters (terminal escapes) dropped, token-like strings and URL credentials hidden."""
    text = ''.join(c if c.isprintable() else ' ' for c in str(text))
    text = re.sub(r'(https?://)[^/\s@]+@', r'\1', text)
    text = TOKEN.sub('[hidden]', text)
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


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
    elif r['state'] in ('stopped', 'not started', 'off'):
        r['idle'], r['reason'] = 'n/a', r['reason'] or r['state']
    elif r['kind'] in ('scheduled cron task', 'elastic filler', 'machine job'):
        r['idle'], r['reason'] = 'n/a', r['reason'] or 'scheduled, not a session'
    elif r['last'] is None:
        r['idle'], r['reason'] = 'unknown', r['reason'] or 'no activity time readable'
    elif at - r['last'] >= hours * 3600:
        r['idle'], r['reason'] = 'IDLE', f'no activity for {ago(at - r["last"])}' + basis(r) + (f'; {r["reason"]}' if r['reason'] else '')
    else:
        r['idle'] = 'active'
        r['reason'] = f'last activity {ago(at - r["last"])} ago' + basis(r) + (f'; {r["reason"]}' if r['reason'] else '')


# ---- the local machine ----------------------------------------------------------------------------------------------------

def parse_agentd(text):
    """([agent-start rows], [other session rows]) from `agentd list`."""
    first, second, mode = [], [], None
    for line in text.splitlines():
        if line.startswith('SESSION '):
            mode = 1
        elif line.startswith('TOOL '):
            mode = 2
        elif not line.strip():
            mode = None if mode == 2 else mode
        elif mode == 1 and (m := FIRST.match(line)):
            first.append(m.groupdict())
        elif mode == 2 and (m := SECOND.match(line)):
            second.append(m.groupdict())
    return first, second


def handoff_index():
    """{slug: [(md path, mtime, done mtime or None)]} of the named handoffs of this machine."""
    out = {}
    try:
        names = os.listdir(HOME() / '.local/state/agent-handoff')
    except OSError:
        return None
    for name in names:
        m = re.fullmatch(r'named-(.+)-([0-9a-f]{10})\.md', name)
        if not m:
            continue
        path = HOME() / '.local/state/agent-handoff' / name
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        try:
            done = path.with_suffix('.done').stat().st_mtime
        except OSError:
            done = None
        out.setdefault(m.group(1), []).append((path, mtime, done))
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
        out = clean(standing)
    elif heading:
        out = '(no Standing line) ' + clean(heading, 120)
    else:
        return 'unknown (handoff has no Standing line)'
    return ('task marked done: ' + out) if done else out


def attach_handoff(r, index, title):
    """Fill `doing` and the last activity from the named handoff of a session, when one exists."""
    if index is None:
        r['doing'] = 'unknown (handoff folder unreadable)'
        return
    found = index.get(slug_of(title))
    if not found:
        r['doing'] = 'unknown (no handoff for this name)'
        return
    path, mtime, done = max(found, key=lambda f: f[1])
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        r['doing'] = 'unknown (handoff unreadable)'
        return
    r['doing'] = doing_from(text, done=done is not None and done >= mtime)
    if r['last'] is None or mtime > r['last']:
        r['last'], r['basis'] = mtime, 'last handoff save'


def agentd_mode(name):
    rc, out = run(['agentd', 'status', name], timeout=10)
    info = {}
    if rc == 0:
        for line in out.splitlines():
            if '=' in line and not line.startswith(' '):
                key, _, value = line.partition('=')
                info[key.strip()] = value.strip()
    return info


def claude_sessions():
    """{first 8 characters of a session id: its entry} from `claude agents --json` (this account only), or None."""
    rc, out = run(['claude', 'agents', '--json'], timeout=30)
    if rc != 0:
        return None
    try:
        return {e['sessionId'][:8]: e for e in json.loads(out) if isinstance(e, dict) and isinstance(e.get('sessionId'), str)}
    except ValueError:
        return None


def collect_sessions(label, hours, report):
    rc, out = run(['agentd', 'list'])
    if rc != 0:
        report['sources'].append(('agentd list', f'unknown: {clean(out, 100)}'))
        return []
    first, second = parse_agentd(out)
    index = handoff_index()
    claude = claude_sessions()
    report['sources'].append(('agentd list', f'ok: {len(first)} agent-start session(s), {len(second)} other session(s)'))
    report['sources'].append(('claude agents --json', 'ok' if claude is not None else 'unknown (not readable); waiting prompts not shown'))
    report['sources'].append(('agent-handoff files', 'ok' if index is not None else 'unknown (folder unreadable)'))
    rows = []
    for s in first:
        title = '' if s['title'] == '-' else s['title']
        r = row(label, title or s['name'], 'swarm long-lived agent' if s['rest'].split()[:1] == ['swarm'] else 'interactive session',
                account=s['pair'], source='agentd list', title=clean(title or s['name'], 80), session=clean(s['name'], 120))
        info = agentd_mode(s['name'])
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
            r['last'], r['basis'] = now() - idle, 'screen last changed'
        attach_handoff(r, index, title or s['name'])
        if r['state'] == 'stopped':
            r['last'] = r['last'] if r['last'] else None
        rows.append(r)
    for s in second:
        manager = s['acct'].endswith('-manager')
        unnamed = s['name'] in ('', '-')
        r = row(label, s['id'] if unnamed and s['id'] != '-' else s['tool'] + ' session' if unnamed else s['name'], 'machine job' if manager else 'interactive session', account=clean(s['tool'] if s['acct'].lstrip('.') == s['tool'] else s['tool'] + '/' + s['acct'].lstrip('.'), 40),
                source='agentd list', session=s['id'], title=clean(s['name'], 80))
        entry = (claude or {}).get(s['id'])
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


def read_yaml(path):
    if yaml is None:
        return None, 'PyYAML is not installed'
    try:
        data = yaml.safe_load(Path(path).read_text(encoding='utf-8'))
    except (OSError, yaml.YAMLError) as e:
        return None, type(e).__name__
    return (data, '') if isinstance(data, dict) else (None, 'not a mapping')


def spec_agents(path, machine):
    """{name: entry} of the declared agents for `machine` (or the only machine in the file) in a swarm.yml."""
    data, why = read_yaml(path)
    if data is None:
        return None, why
    machines = data.get('machines')
    if not isinstance(machines, dict) or not machines:
        return {}, ''
    block = machines.get(machine) if machine in machines else (next(iter(machines.values())) if len(machines) == 1 else None)
    out = {}
    for entry in (block or {}).get('agents') or []:
        if isinstance(entry, dict) and isinstance(entry.get('name'), str):
            out[entry['name']] = entry
    return out, ''


def collect_swarm(label, hours, report, sessions):
    """Rows for the declared agents; a running session with the declared title is merged into its declared row."""
    rc, out = run(['agent-swarm', 'status', '--json'])
    status = {}
    if rc == 0:
        try:
            status = json.loads(out)
        except ValueError:
            pass
    if not status:
        report['sources'].append(('agent-swarm status', f'unknown: {clean(out, 100)}'))
    else:
        report['sources'].append(('agent-swarm status', 'ok: applied %s, signature %s, spec %s' % (
            status.get('applied') or 'none', status.get('signature'), status.get('spec'))))
    machine = status.get('machine') or ''
    applied = {a.get('name') for a in status.get('agents') or [] if isinstance(a, dict)}
    sources = (('staged', HOME() / '.local/state/fleet-staging/swarm/swarm.yml'), ('installed', HOME() / '.config/laptop-setup/swarm/swarm.yml'))
    declared, where = {}, {}
    for tag, path in sources:
        if not path.is_file():
            report['sources'].append((f'swarm spec ({tag})', 'absent'))
            continue
        found, why = spec_agents(path, machine)
        if found is None:
            report['sources'].append((f'swarm spec ({tag})', f'unknown: {why}'))
            continue
        report['sources'].append((f'swarm spec ({tag})', f'ok: {len(found)} agent(s)'))
        for name, entry in found.items():
            declared.setdefault(name, entry)
            where.setdefault(name, []).append(tag)
    unsigned = status.get('signature') in (None, 'none') or not status.get('verified')
    rows, merged = [], set()
    for name, entry in declared.items():
        title = entry.get('title') or name
        live = next((s for s in sessions if s['kind'] != 'machine job' and id(s) not in merged and norm(s['title']) == norm(title)), None)
        r = live or row(label, title, 'swarm long-lived agent', source='swarm spec')
        by_swarm = live is not None and live['kind'] == 'swarm long-lived agent'
        if live is not None:
            merged.add(id(live))
        r['kind'] = 'swarm long-lived agent'
        r['title'] = r['name'] = clean(title, 80)
        r['account'] = clean(entry.get('pair', r['account']), 40)
        r['content'] = clean(entry.get('content', r['content']), 20)
        r['posture'] = clean(f'{entry.get("posture", "?")}, mode {entry.get("mode", "?")}', 40)
        r['spec'] = '+'.join(where[name])
        if live is None:
            r['state'], r['doing'] = ('stopped', 'not running') if name in applied else ('not started', 'not started')
            r['reason'] = ('applied in the swarm snapshot but no session of that title' if name in applied else
                           'declared in the %s spec, ' % '+'.join(where[name]) +
                           ('signature missing: nothing runs it' if unsigned else 'not in the applied snapshot'))
        else:
            r['reason'] = (r['reason'] + '; ' if r['reason'] else '') + 'declared in the %s spec; %s' % (
                '+'.join(where[name]), 'started by the swarm' if by_swarm else 'running outside it')
        rows.append(r)
    return rows + [s for s in sessions if id(s) not in merged]


def task_rows(label, path, tag):
    data, why = read_yaml(path)
    if data is None:
        return None, why
    tasks = [t for t in data.get('tasks') or [] if isinstance(t, dict) and isinstance(t.get('id'), str)]
    return {'tasks': tasks, 'elastic': ((data.get('settings') or {}).get('elastic') or {}), 'tag': tag}, ''


def collect_cron(label, hours, report):
    rc, out = run(['delegate-cron', 'status', '--json'])
    status = None
    if rc == 0:
        try:
            status = json.loads(out)
        except ValueError:
            pass
    trusted = bool(status) and status.get('trust') == 'ok'
    if status is None:
        report['sources'].append(('delegate-cron status', f'unknown: {clean(out, 100)}'))
    else:
        tick = status.get('last_tick')
        report['sources'].append(('delegate-cron status', 'ok: catalog %s, last tick %s' % (
            'trusted' if trusted else 'NOT trusted (' + clean(status.get('trust'), 90) + ')',
            f'{ago(now() - tick)} ago' if isinstance(tick, (int, float)) else 'never')))
    found, where, elastic = {}, {}, {}
    for tag, path in (('staged', HOME() / '.local/state/fleet-staging/delegate-cron/catalog.yml'),
                      ('installed', HOME() / '.config/laptop-setup/delegate-cron/catalog.yml')):
        if not path.is_file():
            report['sources'].append((f'cron catalog ({tag})', 'absent'))
            continue
        got, why = task_rows(label, path, tag)
        if got is None:
            report['sources'].append((f'cron catalog ({tag})', f'unknown: {why}'))
            continue
        report['sources'].append((f'cron catalog ({tag})', f'ok: {len(got["tasks"])} task(s)'))
        for t in got['tasks']:
            found.setdefault(t['id'], t)
            where.setdefault(t['id'], []).append(tag)
        elastic = elastic or got['elastic']
    views = (status or {}).get('tasks') or {}
    running = {r.get('id') for r in (status or {}).get('running') or [] if isinstance(r, dict)}
    rows = []
    for tid, t in found.items():
        r = row(label, tid, 'scheduled cron task', account='delegate pick', content=clean(t.get('content', 'unknown'), 20),
                posture='read-only review', source='cron catalog', spec='+'.join(where[tid]))
        view = views.get(tid) or {}
        last = view.get('last') if isinstance(view.get('last'), dict) else {}
        if isinstance(last.get('at'), (int, float)):
            r['last'] = last['at']
        cron = clean(t.get('cron', '?'), 30)
        if status is None:
            r['state'], r['doing'] = 'unknown', f'cron {cron}'
        elif not trusted:
            r['state'], r['reason'] = 'not started', 'catalog unsigned or untrusted: no run starts'
            r['doing'] = f'cron {cron}; not scheduled until signed'
        elif tid in running:
            r['state'], r['doing'] = 'running', f'cron {cron}; a run is in progress'
        else:
            r['state'] = 'stopped' if view.get('stopped') else 'waiting'
            r['reason'] = clean(view.get('stopped') or '', 60)
            r['doing'] = f'cron {cron}; next {clean(view.get("next") or "?", 24)}; last {clean(last.get("outcome", "none"), 20)}'
        rows.append(r)
    if elastic:
        r = row(label, 'elastic filler', 'elastic filler', account='delegate pick', content=clean(elastic.get('content', 'unknown'), 20),
                posture='read-only review', source='cron catalog')
        r['state'] = 'unknown' if status is None else 'off' if not trusted else 'off' if (status.get('elastic') or {}).get('off') else 'waiting'
        r['reason'] = 'catalog unsigned or untrusted: no filler starts' if status is not None and not trusted else ''
        r['doing'] = f'spare-quota rotation, {elastic.get("workers", "?")} worker(s), prompts {clean(elastic.get("prompts", "?"), 30)}'
        rows.append(r)
    return rows


def collect_jobs(label, report):
    """Machine jobs: the user's systemd timers and agent services (Linux), or launchd labels (macOS)."""
    if platform.system() == 'Darwin':
        return jobs_launchd(label, report)
    rc, out = run(['systemctl', '--user', 'list-timers', '--all', '--output=json', '--no-pager'])
    rc2, out2 = run(['systemctl', '--user', 'list-units', '--all', '--output=json', '--no-pager'])
    try:
        timers, units = json.loads(out), json.loads(out2)
    except ValueError:
        report['sources'].append(('systemd user units', 'unknown: not readable'))
        return []
    state = {u.get('unit'): u for u in units if isinstance(u, dict)}
    rows = []
    for t in timers:
        name = str(t.get('unit', ''))
        if not JOB_UNITS.match(name):
            continue
        svc = state.get(t.get('activates'), {})
        r = row(label, name.removesuffix('.timer'), 'machine job', source='systemd', content='n/a', posture='n/a', account='n/a')
        last, nxt = t.get('last'), t.get('next')
        failed = svc.get('active') == 'failed'
        r['state'] = 'stopped' if failed else 'running'
        r['reason'] = 'last run failed' if failed else ''
        r['last'] = last / 1e6 if isinstance(last, (int, float)) and last > 0 else None
        r['doing'] = 'timer armed; last fired %s; next %s' % (f'{ago(now() - r["last"])} ago' if r['last'] else 'never',
                                                               f'in {ago(nxt / 1e6 - now())}' if isinstance(nxt, (int, float)) and nxt > 0 else 'none')
        rows.append(r)
    for name, u in sorted(state.items()):
        if name.endswith('.service') and JOB_UNITS.match(name) and u.get('active') == 'active' and u.get('sub') == 'running' and '@' in name:
            r = row(label, name.removesuffix('.service'), 'machine job', source='systemd', content='n/a', posture='n/a', account='n/a',
                    state='running', doing='daemon running')
            rows.append(r)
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
    try:
        items = json.loads(out)['items'] if rc == 0 else None
    except (ValueError, KeyError, TypeError):
        items = None
    if items is None:
        report['sources'].append(('todo-here list', 'unknown (not readable)'))
        return []
    report['sources'].append(('todo-here list', f'ok: {len(items)} item(s)'))
    return [{'id': clean(i.get('id'), 60), 'needs': clean(', '.join(i.get('needs') or []), 60), 'what': clean(i.get('what'), 100),
             'age': clean(i.get('age'), 10), 'by': clean(i.get('by'), 30)} for i in items if isinstance(i, dict)]


# ---- the other machine: shared notes and the inventory --------------------------------------------------------------------

def collect_remote(label, hours, report):
    """Rows for the other machine(s) from the shared notes store: handoffs and the fleet-state note. Stale by construction."""
    try:
        board = load_board()
        found = board.machines()
        here = board.this_machine()
    except Exception as e:  # the board raises its own BoardError; any failure here is only "unknown"
        report['sources'].append(('shared notes: machine records', f'unknown: {clean(type(e).__name__ + " " + str(e), 100)}'))
        return []
    if found is None or here is None:
        report['sources'].append(('shared notes: machine records', 'unknown: the shared notes store is not set up on this machine '
                                                                   '(make agent-notes-init); the other machine cannot be read'))
        return []
    others = {mid: v for mid, v in found.items() if mid != here}
    report['sources'].append(('shared notes: machine records', f'ok: {len(others)} other machine(s) published'))
    rows = []
    since = int(now()) - NOTES_DAYS * 86400
    rc, out = run(['agent-notes', 'read', '--area', 'handoff', '--latest', '--json', '--since', str(since)], timeout=90)
    notes = []
    if rc == 0:
        for line in out.splitlines():
            try:
                n = json.loads(line)
            except ValueError:
                continue
            if isinstance(n, dict) and n.get('author') in others and isinstance(n.get('id'), str) and isinstance(n.get('payload'), dict):
                notes.append(n)
        report['sources'].append(('shared notes: handoffs', f'ok: {len(notes)} handoff note(s) of other machines in {NOTES_DAYS} days'))
    else:
        report['sources'].append(('shared notes: handoffs', f'unknown: {clean(out, 100)}'))
    for mid, (stamp, body) in sorted(others.items()):
        mlabel = label_of(body.get('os'))
        seen = body.get('fleet') or {}
        board_line = board.fleet_line(seen) if seen else 'no fleet state published'
        r = row(mlabel, 'fleet state', 'machine job', source='shared notes', content='n/a', posture='n/a', account='n/a', stale=True,
                asof=stamp, last=stamp, state='unknown', doing=clean(board_line.strip(), 220),
                reason=f'last published {ago(now() - stamp)} ago: a record, not live')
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
            ts = n.get('ts') if isinstance(n.get('ts'), (int, float)) else None
            r = row(mlabel, name, 'interactive session', source='shared notes (handoff)', stale=True, asof=ts, last=ts,
                    doing=clean(standing) if standing else ('(no Standing line) ' + clean(heading or '', 100)).strip(),
                    state='unknown', reason='')
            rows.append(r)
    return rows


def parse_inventory(path):
    """[(section, columns)] rows of the agent, task and job tables of the gitops inventory (a markdown file the owner keeps)."""
    try:
        lines = Path(path).read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return None
    out, header = [], None
    for line in lines:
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


def inventory_rows(path, local, report, existing):
    """Rows for inventory entries that nothing else produced, and the checklist of which entries were matched."""
    items = parse_inventory(path)
    if items is None:
        report['sources'].append(('inventory checklist', f'absent or unreadable: {clean(path, 100)}'))
        return [], []
    try:
        stamp = Path(path).stat().st_mtime
    except OSError:
        stamp = None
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
        checklist.append({'machine': machine, 'name': clean(name, 60), 'kind': kind, 'matched': matched})
        if not matched:
            have.add(key)
            rows.append(row(machine, name, kind, source='inventory', stale=True, asof=stamp, last=stamp, account=clean(pair, 30),
                            content=clean(cls, 20), posture='draft-only (inventory)' if kind.startswith('swarm') else 'unknown',
                            state='unknown', doing=clean(f'{what}; inventory status: {status}', 200),
                            reason='declared in the inventory file; no live or shared-notes record found'))
    report['sources'].append(('inventory checklist', f'ok: {len(checklist)} entries, {sum(1 for x in checklist if x["matched"])} matched '
                                                       f'by a live or shared-notes row'))
    return rows, checklist


# ---- build and render -----------------------------------------------------------------------------------------------------

def default_inventory():
    folder = HOME() / '.local/state/agent-start/results'
    names = sorted(p for p in folder.glob('agents-gitops-inventory-*.md')) if folder.is_dir() else []
    return names[-1] if names else None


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
    report['owner_todo'] = collect_owner_todo(report)
    for r in rows:
        if r['asof'] is not None:
            r['stale'] = r['stale'] or now() - r['asof'] > STALE_SECONDS
        set_idle(r, hours, now())
    order = {k: i for i, k in enumerate(KINDS)}
    rows.sort(key=lambda r: (r['machine'] != label, r['machine'], order.get(r['kind'], 9), r['name'].lower()))
    report['rows'] = rows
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
    out.append('A named session without a Standing line in its handoff shows its heading, not its task.')
    return out


def cell(text):
    return clean(text, 200).replace('|', '/')


def render_md(report):
    rows, hours = report['rows'], report['idle_hours']
    lines = [f'# Agents report, {when(report["generated"])}', '',
             f'IDLE means no activity for {hours} hours. unknown means the source could not say; it is never shown as idle. '
             f'Rows marked stale are records of another machine or file, with the time they are from.', '']
    states = {}
    for r in rows:
        states[r['state']] = states.get(r['state'], 0) + 1
    idle = [r for r in rows if r['idle'] == 'IDLE']
    lines.append('Summary: %d rows; %s; IDLE: %d; unknown idle state: %d.' % (
        len(rows), ', '.join(f'{v} {k}' for k, v in sorted(states.items())), len(idle), sum(1 for r in rows if r['idle'] == 'unknown')))
    lines.append('')
    for machine in dict.fromkeys(r['machine'] for r in rows):
        mine = [r for r in rows if r['machine'] == machine]
        here = ' (this machine, read live)' if machine == report['local'] else ' (from shared notes and files, stale)'
        lines += [f'## {machine}{here}', '',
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
        lines += ['## Idle agents', ''] + [f'- {r["machine"]}: {r["name"]}: {r["reason"]}' for r in idle] + ['']
    lines += ['## Waiting for the owner (todo-here, read only)', '']
    lines += [f'- {t["id"]} [{t["needs"]}] {t["what"]} ({t["age"]})' for t in report['owner_todo']] or ['- none read']
    miss = [c for c in report['checklist'] if not c['matched']]
    if report['checklist']:
        lines += ['', '## Inventory checklist', '',
                  f'{len(report["checklist"]) - len(miss)} of {len(report["checklist"])} inventory entries have a live or shared-notes row; '
                  f'{len(miss)} appear only as declared (state unknown): ' + (', '.join(f'{c["machine"]} {c["name"]}' for c in miss) or 'none') + '.']
    lines += ['', '## Sources', ''] + [f'- {n}: {s}' for n, s in report['sources']] + ['', '## Gaps', ''] + [f'- {g}' for g in report['gaps']]
    return '\n'.join(lines) + '\n'


def render_html(report):
    head = ('Agent', 'Machine', 'Kind', 'Account', 'Class', 'Mode', 'State', 'Last activity', 'Doing now', 'IDLE')
    body = []
    for r in report['rows']:
        last = 'unknown' if r['last'] is None else when(r['last'])
        cells = (r['name'], r['machine'], r['kind'], r['account'], r['content'], r['posture'], r['state'] + (' (stale)' if r['stale'] else ''),
                 last, r['doing'], r['idle'] + (': ' + r['reason'] if r['reason'] else ''))
        body.append('<tr class="%s">%s</tr>' % ('idle' if r['idle'] == 'IDLE' else '', ''.join(f'<td>{html.escape(str(c))}</td>' for c in cells)))
    sources = ''.join(f'<li>{html.escape(n)}: {html.escape(s)}</li>' for n, s in report['sources'])
    return ('<!doctype html><meta charset="utf-8"><title>Agents report</title><style>body{font:14px sans-serif;margin:1em}'
            'table{border-collapse:collapse}td,th{border:1px solid #888;padding:2px 6px;vertical-align:top}tr.idle{background:#fde}</style>'
            f'<h1>Agents report, {when(report["generated"])}</h1><table><tr>' + ''.join(f'<th>{h}</th>' for h in head) + '</tr>'
            + ''.join(body) + f'</table><h2>Sources</h2><ul>{sources}</ul>'
            + '<h2>Gaps</h2><ul>' + ''.join(f'<li>{html.escape(g)}</li>' for g in report['gaps']) + '</ul>')


def main(argv=None):
    p = argparse.ArgumentParser(prog='agents-report', description=__doc__.split('\n')[0])
    p.add_argument('--json', action='store_true', help='print JSON instead of markdown')
    p.add_argument('--html', metavar='FILE', help='also write an HTML page (mode 0600)')
    p.add_argument('--idle-hours', type=float, default=IDLE_HOURS, help='hours without activity that make an agent IDLE (default 6)')
    p.add_argument('--inventory', default='auto', help='the gitops inventory markdown used as a checklist (default: the newest '
                                                       'agents-gitops-inventory-*.md in ~/.local/state/agent-start/results; "" for none)')
    p.add_argument('--no-remote', action='store_true', help="do not read the other machine's records from the shared notes store")
    args = p.parse_args(argv)
    if not 0 < args.idle_hours <= 24 * 365:
        p.error('--idle-hours must be between 0 and 8760')
    report = build(args.idle_hours, args.inventory, not args.no_remote)
    if args.html:
        fd = os.open(args.html, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(render_html(report))
    sys.stdout.write(json.dumps(report, indent=1, sort_keys=True) + '\n' if args.json else render_md(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
