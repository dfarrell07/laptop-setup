#!/usr/bin/env python3
"""make schedule-review: one local page listing every scheduled job with its prompt, schedule, account rule and findings.

Read-only on the config: it reads the staged files (~/.local/state/fleet-staging) and the installed ones
(~/.config/laptop-setup), checks them, and writes ~/.local/state/schedule-review/index.html (0600). The page holds private
prompt text, so it stays on this machine: nothing is sent anywhere. It is rebuilt from the source files on every run, so it
is never hand-edited. Reviewers' findings are read from findings.yml next to the page: a list of
{job: ID, sha256: HEX (the prompt reviewed; optional), severity: blocking|minor|note, text: ...}, with no `job` for a finding
about the whole set. A finding whose sha256 (8 hex digits or more) no longer matches the job's prompt is shown as out of date.
"""
import argparse
import datetime
import hashlib
import html
import importlib.util
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

try:
    import yaml
except ImportError:
    sys.exit('schedule-review: needs PyYAML: run `make bootstrap` in this checkout first')

ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 100000  # delegate-cron's MAX_FILE: it refuses anything larger
HOME_RE = re.compile(r'(?:(?<![\w./-])(?:/Users/|/home/)|\$HOME\b|\$\{HOME\}|(?<![\w./])~/)[^\s,)`\'"]*')
GH_RE = re.compile(r'`gh |\bgh (?:pr|api|issue|repo|run)\b')
PLACEHOLDER = '@LIVE_PROOF@'  # the only one fleet-sign fills
ACCOUNT_RULE = 'no account is named: delegate picks one at run time from those with room that may see this content'
SEVERITIES = ('blocking', 'minor', 'note')


def scheduler():
    """delegate-cron.py, for its strict YAML loader and its cron arithmetic."""
    spec = importlib.util.spec_from_file_location('delegate_cron', ROOT / 'roles/claude/files/delegate-cron.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_text(base, rel):
    """(text, None) for a regular file under base reached through no symbolic link, else (None, why)."""
    parts = Path(str(rel)).parts
    if not parts or Path(str(rel)).is_absolute() or '..' in parts:
        return None, 'path leaves the folder'
    path = base
    for part in parts:
        path = path / part
        if path.is_symlink():
            return None, 'is a symbolic link'
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            return None, 'not a regular file of a sensible size'
        return path.read_bytes().decode('utf-8', 'surrogateescape'), None
    except FileNotFoundError:
        return None, 'missing'
    except OSError as err:
        return None, err.strerror or 'cannot be read'


def digest(text):
    """The sha256 of a file from the one read of it (surrogateescape keeps every byte)."""
    return hashlib.sha256(text.encode('utf-8', 'surrogateescape')).hexdigest()


def schedule(sched, expr, now):
    """(next fire as text, runs per week or None, problem or None)."""
    if expr == PLACEHOLDER:
        return 'filled in at signing (one-off)', None, None
    try:
        cron = sched.parse_cron(expr)
    except sched.CronError as err:
        return '?', None, str(err)
    first = when = sched.next_after(cron, now)
    count, end = 0, now + datetime.timedelta(days=28)
    while when is not None and when <= end:
        count += 1
        when = sched.next_after(cron, when)
    return first.strftime('%a %Y-%m-%d %H:%M') if first else 'never', count / 4, None


def prompt_issues(text, expect):
    issues = []
    paths = sorted(set(HOME_RE.findall(text)))
    if paths:
        issues.append(('blocking', 'names a path under the home, which a confined run (PR 647) cannot read; '
                       'an unconfined one still can: ' + ', '.join(paths)))
    if GH_RE.search(text):
        issues.append(('note', 'mentions gh: a confined run has no gh and no network in its shell; check the wording only forbids it'))
    if expect == 'verdict' and 'VERDICT:' not in text:
        issues.append(('blocking', 'expects a verdict but never asks for a VERDICT line: every run would count as no-result'))
    return issues


def job(sched, folder, name, meta, rel, pinned, now, runs=True):
    """One row: a catalog task or an elastic prompt."""
    text, why = read_text(folder, rel)
    issues, actual = [], None
    if text is None:
        issues.append(('blocking', f'prompt {rel}: {why}'))
    else:
        actual = digest(text)
        if actual != pinned:
            issues.append(('blocking' if runs else 'minor',
                           f'prompt {rel} does not match its sha256 in the catalog: the run is refused'))
        issues += prompt_issues(text, meta.get('expect', 'verdict'))
    return {'id': name, 'prompt': str(rel), 'text': text, 'sha256': actual, 'meta': meta, 'issues': issues}


def catalog_jobs(sched, folder, now):
    """(jobs, elastic jobs, settings, problems of the catalog as a whole, its sha256 or None)."""
    raw, why = read_text(folder, 'catalog.yml')
    if raw is None:
        return [], [], {}, [] if why == 'missing' else [f'catalog.yml {why}'], None
    try:
        data = sched.parse_yaml(raw.encode('utf-8', 'surrogateescape'))
    except sched.CronError as err:
        return [], [], {}, [str(err)], digest(raw)
    settings = data.get('settings') or {}
    tasks = data.get('tasks') or []
    pins = data.get('elastic_sha256') or {}
    if not isinstance(settings, dict) or not isinstance(tasks, list) or not isinstance(pins, dict):
        return [], [], {}, ['catalog.yml: settings, tasks or elastic_sha256 has the wrong shape'], digest(raw)
    problems, jobs = validate(sched, folder, raw, data), []
    for task in tasks:
        if not isinstance(task, dict) or 'id' not in task or 'prompt' not in task:
            continue  # validate() has said why
        row = job(sched, folder, str(task['id']), task, task['prompt'], task.get('sha256'), now)
        row['next'], row['per_week'], bad = schedule(sched, task.get('cron'), now)
        if bad:
            row['issues'].append(('blocking', bad))
        jobs.append(row)
    elastic = settings.get('elastic') or {}
    sub = str(elastic.get('prompts', 'elastic')) if isinstance(elastic, dict) else 'elastic'
    runs = isinstance(elastic, dict) and elastic.get('enabled') is True
    extra = [job(sched, folder, f'elastic/{name}', {'expect': 'any'}, Path('prompts') / sub / str(name), pinned, now, runs)
             for name, pinned in sorted(pins.items(), key=lambda item: str(item[0]))]
    return jobs, extra, settings, problems, digest(raw)


def validate(sched, folder, raw, data):
    """delegate-cron's own reasons to refuse this catalog, with the signing placeholder filled."""
    tasks = data.get('tasks')
    if isinstance(tasks, list):
        data = dict(data, tasks=[dict(task, cron='0 0 1 1 *') if isinstance(task, dict) and task.get('cron') == PLACEHOLDER
                                 else task for task in tasks])
    report = sched.Report()
    try:
        cat = sched.Catalog(folder, raw.encode('utf-8', 'surrogateescape'), data, None)
        sched.validate_schema(cat, report)
        sub = cat.elastic['prompts']
        if cat.elastic['enabled'] and isinstance(sub, str) and sched.FOLDER_RE.match(sub) \
                and not any((folder / part).is_symlink() for part in ('prompts', cat.elastic_dir())):
            pinned = set(cat.elastic_sha)
            found = {path.name for path in (folder / cat.elastic_dir()).glob('*.txt')}
            report.errors += [f'elastic: {name} has no entry in elastic_sha256' for name in sorted(found - pinned)]
    except (OSError, TypeError, ValueError, AttributeError) as err:
        report.error('catalog', f'cannot be checked: {type(err).__name__}')
    return report.errors


def swarm_agents(sched, folder):
    """([(machine, agent mapping)], problems)."""
    raw, why = read_text(folder, 'swarm.yml')
    if raw is None:
        return [], [] if why == 'missing' else [f'swarm.yml {why}']
    try:
        data = yaml.safe_load(raw)
        agents = [(str(machine), agent) for machine, spec in data['machines'].items() for agent in (spec.get('agents') or [])]
    except (yaml.YAMLError, KeyError, TypeError, AttributeError) as err:
        return [], [f'swarm.yml cannot be read: {type(err).__name__}']
    return agents, []


def load_findings(path):
    try:
        # BaseLoader: every scalar stays a string, so an unquoted digest is not read as a number
        data = yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader) or []
    except FileNotFoundError:
        return [], None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as err:
        return [], f'{path} cannot be read: {type(err).__name__}'
    if not isinstance(data, list) or not all(isinstance(item, dict) and item.get('text') for item in data):
        return [], f'{path} is not a list of findings with a text'
    return data, None


def esc(value):
    return html.escape(str(value), quote=True)


def finding_items(issues):
    return ''.join(f'<li class="{esc(level)}"><b>{esc(level)}</b> {esc(text)}</li>' for level, text in issues)


def severity(item):
    """An unknown word is shown as blocking rather than lost among the passes."""
    word = str(item.get('severity', 'note')).lower()
    return word if word in SEVERITIES else 'blocking'


def reviewed_items(findings, row):
    out = []
    for item in findings:
        if item.get('job') != row['id']:
            continue
        seen = str(item.get('sha256') or '').lower()
        old = seen and not (len(seen) >= 8 and str(row['sha256']).startswith(seen))
        out.append((severity(item),
                    ('(out of date: the prompt has changed) ' if old else '') + str(item['text'])))
    return out


def render_job(row, findings, scheduled):
    meta = row['meta']
    issues = row['issues'] + row.get('reviewed', [])
    facts = []
    if scheduled:
        per_week = '' if row['per_week'] is None else f", about {row['per_week']:g} runs a week"
        facts.append(f"schedule <code>{esc(meta.get('cron'))}</code>, next {esc(row['next'])}{per_week}")
        facts += [f'{key.replace("_min", " minutes")}: {esc(meta[key])}'
                  for key in ('kind', 'content', 'timeout_min', 'expect', 'prefetch') if key in meta]
        facts.append(f'account: {ACCOUNT_RULE}')
    worst = next((level for level in SEVERITIES if any(found[0] == level for found in issues)), 'ok')
    body = f"<pre>{esc(row['text'])}</pre>" if row['text'] is not None else ''
    return (f'<section><h3>{esc(row["id"])} <span class="{worst}">{worst}</span></h3>'
            f'<p>{" · ".join(facts)}</p><ul>{finding_items(issues)}</ul>'
            f'<details><summary>prompt {esc(row["prompt"])}</summary>{body}</details></section>')


def render_source(sched, label, base, findings, now):
    cron_dir, swarm_dir = base / 'delegate-cron', base / 'swarm'
    jobs, elastic, settings, problems, catalog_sha = catalog_jobs(sched, cron_dir, now)
    agents, swarm_problems = swarm_agents(sched, swarm_dir)
    problems += swarm_problems
    out = [f'<h2>{esc(label)}</h2><p><code>{esc(base)}</code></p>']
    if catalog_sha is None:
        out.append('<p>No catalog read here.</p>')
    else:
        signed = 'signature file present (not verified)' if (cron_dir / 'catalog.yml.sig').exists() else 'not signed'
        out.append(f'<p>catalog sha256 <code>{catalog_sha[:12]}</code>, {signed}; '
                   f'at most {esc(settings.get("max_runs", "?"))} runs at once</p>')
    if problems:
        out.append('<ul>' + finding_items(('blocking', text) for text in problems) + '</ul>')
    for row in jobs + elastic:
        row['reviewed'] = reviewed_items(findings, row)
    out += [render_job(row, findings, True) for row in jobs]
    if elastic:
        filler = settings.get('elastic') if isinstance(settings.get('elastic'), dict) else {}
        state = 'on' if filler.get('enabled') else 'off'
        out.append(f'<h3>Filler prompts ({len(elastic)}, {state})</h3>')
        out += [render_job(row, findings, False) for row in elastic]
    out.append(f'<h3>Standing agents ({len(agents)})</h3>')
    for machine, agent in agents:
        out.append(f'<section><h4>{esc(machine)}</h4><pre>{esc(yaml.safe_dump(agent, sort_keys=False))}</pre></section>')
    if not agents:
        read = read_text(swarm_dir, 'swarm.yml')[0] is not None
        out.append('<p>The swarm spec lists no agent.</p>' if read else '<p>No swarm spec read here.</p>')
    rows = jobs + elastic
    automatic = len(problems) + sum(level == 'blocking' for row in rows for level, _ in row['issues'])
    reviewed = sum(level == 'blocking' for row in rows for level, _ in row['reviewed'])
    return ''.join(out), len(jobs), len(elastic), (automatic, reviewed), {row['id'] for row in rows}


STYLE = ('body{font:15px/1.45 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem}'
         'pre{white-space:pre-wrap;background:#8881;padding:.7rem}section{border-top:1px solid #8884}'
         '.blocking{color:#c0392b}.minor{color:#b9770e}.note{color:#2471a3}.ok{color:#1e8449}'
         'span{font-size:.8em}@media(prefers-color-scheme:dark){body{background:#16181c;color:#ddd}}')


def build(sources, findings_file, now):
    sched = scheduler()
    findings, bad = load_findings(findings_file)
    parts, lines, names = [], [], set()
    for label, base in sources:
        body, tasks, filler, counts, ids = render_source(sched, label, base, findings, now)
        names |= ids
        parts.append(body)
        lines.append(f'{label}: {tasks} scheduled jobs, {filler} filler prompts, blocking: {counts[0]} from automatic checks, {counts[1]} from reviewers')
    general = [(severity(item), str(item['text'])) for item in findings if not item.get('job')]
    general += [(severity(item), f"{item['job']} (no such job here): {item['text']}")
                for item in findings if item.get('job') and item['job'] not in names]
    if bad:
        general.insert(0, ('blocking', bad))
    head = ('<!doctype html><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            f'<title>Scheduled runs</title><style>{STYLE}</style><h1>Scheduled runs</h1>'
            f'<p>Built {now:%Y-%m-%d %H:%M} by <code>make schedule-review</code> from the files below. Private: keep it here.</p>'
            '<ul>' + ''.join(f'<li>{esc(line)}</li>' for line in lines) + '</ul>')
    if general:
        head += '<h2>Findings about the whole set</h2><ul>' + finding_items(general) + '</ul>'
    return head + ''.join(parts), lines


def write_private(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.schedule-review.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', errors='replace') as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main(argv=None):
    home = Path.home()
    state = home / '.local/state/schedule-review'
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--source', action='append', metavar='LABEL=DIR',
                        help='a folder holding delegate-cron/ and swarm/ (repeat); default: this machine staged and installed')
    parser.add_argument('--findings', type=Path, default=state / 'findings.yml')
    parser.add_argument('--out', type=Path, default=state / 'index.html')
    args = parser.parse_args(argv)
    if args.source:
        if not all('=' in item for item in args.source):
            parser.error('--source takes LABEL=DIR')
        sources = [(label, Path(path).expanduser()) for label, _, path in (item.partition('=') for item in args.source)]
    else:
        sources = [('staged (not yet signed)', home / '.local/state/fleet-staging'),
                   ('installed', home / '.config/laptop-setup')]
    page, lines = build(sources, args.findings, datetime.datetime.now())
    write_private(args.out, page)
    print('\n'.join(lines))
    print(f'page: {args.out}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
