#!/usr/bin/env python3
"""Stage one machine's delegate-cron catalog and prompts from roles/claude/files/lapse-prompts, or check an installed
catalog against them.

Timed prompts come from the repository. delegate_prompts_dir in config.yml can replace the elastic pool
and the lapse burner prompts. Staging signs and installs nothing (make fleet-sign does).

    python3 scripts/stage-delegate-cron.py                  # write ~/.local/state/fleet-staging/delegate-cron
    python3 scripts/stage-delegate-cron.py --check          # what differs in ~/.config/laptop-setup/delegate-cron
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / 'config.yml'
PROMPTS = ROOT / 'roles/claude/files/lapse-prompts'
STAGE = '.local/state/fleet-staging/delegate-cron'
INSTALLED = '.config/laptop-setup/delegate-cron'

SNAP_FIRST = 40  # prompts from this number on start at the tick's SNAP: lines: timed tasks with a prefetch, never filler

# (id, cron, prompt number[, prefetch]): on a time, on one machine. A prefetch mapping (fetcher and its flat parameters,
# docs/delegate-cron.md § Prefetch) makes the tick build a snapshot first; the prompt then starts with the SNAP: lines.
TASKS = {
    'linux': (
        ('security-claims', '0 5 * * 1', 18),
        ('vault-scripts', '0 5 * * 3', 17),
        ('agent-launchers', '0 5 * * 4', 25),
        # Jira text is read through acli, signed in on the ThinkPad only; 3 days cover the 12-hour cadence with room to spare
        ('jira-subm', '15 7,19 * * *', 45, {'fetcher': 'jira-issues', 'projects': ['ACM'], 'component': 'Submariner',
                                            'window_days': 3, 'comments': 1}),
        ('jira-evpn', '45 7,19 * * *', 46, {'fetcher': 'jira-issues', 'projects': ['CORENET'], 'window_days': 3, 'comments': 1}),
    ),
    'macos': (
        ('merges-laptop-setup', '30 6 * * 1-5', 1),
        ('merges-claude-skills', '45 6 * * 1-5', 2),
        ('macos-branches', '0 5 * * 1', 22),  # on the Mac, where plutil and launchd exist
        ('subm-prs', '10 6,18 * * *', 40, {'fetcher': 'subm-open-prs'}),
        ('subm-release-health', '0 9 * * 1-5', 41, {'fetcher': 'subm-release-health'}),
        ('subm-release-mgmt', '20 7,19 * * *', 42, {'fetcher': 'subm-release-mgmt'}),
        ('subm-fbc-addon', '50 7,19 * * *', 43, {'fetcher': 'subm-fbc-addon', 'trigger': 'pr-changed'}),
        ('evpn-prs', '30 8,20 * * *', 44, {'fetcher': 'evpn-open-prs'}),
    ),
}
FILLER_ENABLED = {'linux': True, 'macos': True}  # the Mac's filler replaces its lapse burner once the catalog verifies
# NAME: the checkout on that machine; a run reads a copy of its origin/main (docs/delegate-cron.md)
CHECKOUTS = {
    'linux': {'laptop-setup': '~/laptop-setup', 'claude-skills': '~/src/dfarrell07/claude-skills'},
    'macos': {'laptop-setup': '~/laptop-setup', 'claude-skills': '~/src/dfarrell07/claude-skills'},
}
FILLER_LIMIT_MIN = 50  # delegate-cron's DEFAULT_TIMEOUT_MIN, the limit every filler run gets
GRACE_MIN = 15  # a timed task's limit is its prompt's own budget plus this; filler runs get delegate-cron's default (50)
BUDGET_RE = re.compile(r'^Budget: up to ([0-9]+) minutes(?=[,.;:]? |[,.;:]?$)', re.M)
CHECKOUT_LINE_RE = re.compile(r'CHECKOUT ([A-Za-z0-9._-]+):')  # delegate-cron's own pattern for a prompt that names a checkout
BUDGET_WORD_RE = re.compile(r'^\s*Budget', re.M | re.I)  # every line that tries to be one


def timeout_min(path, data):
    """The prompt's budget plus the grace: the prompt is the one place a task's time estimate is written."""
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise SystemExit('%s: not UTF-8' % path.name)
    found = BUDGET_RE.findall(text)
    if len(found) != 1 or len(BUDGET_WORD_RE.findall(text)) != 1 or not 1 <= int(found[0]) <= 60 - GRACE_MIN:
        raise SystemExit('%s: want one line "Budget: up to N minutes" with N from 1 to %d (the limit is N + %d, at most 60)'
                         % (path.name, 60 - GRACE_MIN, GRACE_MIN))
    return int(found[0]) + GRACE_MIN


def names_checkout(data):
    """True when the prompt names a `CHECKOUT name:` line. The folder classifier reads every checkout here as personal data
    (the owner's repositories sit under no open org), and delegate-cron check refuses an open task that names one, so such a
    task is staged personal: it runs on personal accounts only."""
    return bool(CHECKOUT_LINE_RE.search(data.decode('utf-8', 'replace')))


def filler_machine(number):
    """The odd prompts up to 31 are the ThinkPad's filler; the even ones and the test-running set are the Mac's."""
    return 'linux' if number % 2 and number <= 31 else 'macos'


def configured_directory():
    """Read the same local option when called by fleet-sign, --check or staging."""
    try:
        data = CONFIG.read_bytes()
    except FileNotFoundError:
        return ''
    try:
        import yaml
    except ImportError:
        # The system Python used by post-sign checks may lack PyYAML.
        venv = ROOT / '.venv'
        if __name__ == '__main__' and Path(sys.prefix) != venv and (venv / 'bin/python3').is_file():
            python = str(venv / 'bin/python3')
            os.execv(python, [python, '-I', str(Path(__file__).resolve()), *sys.argv[1:]])
        raise SystemExit('reading config.yml requires PyYAML') from None
    try:
        settings = yaml.safe_load(data)
    except yaml.YAMLError:
        raise SystemExit('cannot parse config.yml') from None
    if settings is not None and not isinstance(settings, dict):
        raise SystemExit('config.yml must contain a mapping')
    return (settings or {}).get('delegate_prompts_dir', '')


def private_prompts(directory=None):
    """None selects the public defaults. Never silently switch pools on an unsafe or empty source."""
    if directory is None:
        directory = configured_directory()
    if directory == '':
        return None
    if not isinstance(directory, str):
        raise SystemExit('delegate_prompts_dir must be a path')
    if directory.startswith('~') and not directory.startswith('~/'):
        raise SystemExit('delegate_prompts_dir must be absolute or start with ~/')
    folder = Path(directory).expanduser()
    if not folder.is_absolute() or '..' in folder.parts:
        raise SystemExit('delegate_prompts_dir must be absolute or start with ~/')
    try:
        for parent in reversed(folder.parents):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
                raise SystemExit('unsafe parent of delegate_prompts_dir')
        info = folder.lstat()
    except FileNotFoundError:
        print(f'no folder {ascii(str(folder))}: using the public prompts', file=sys.stderr)
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise SystemExit('delegate_prompts_dir must be a plain folder you own, writable only by you')
    paths = []
    for path in sorted(folder.iterdir()):
        if path.suffix not in ('.txt', '.md') or not re.match(r'[0-9]{2}-', path.name):
            continue
        if not re.fullmatch(r'[0-9]{2}-[A-Za-z0-9._-]{1,58}\.(txt|md)', path.name):
            raise SystemExit('invalid delegate prompt filename')
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise SystemExit(f'delegate prompts must be plain files you own, writable only by you: {path.name}')
        paths.append(path)
    if not paths:
        raise SystemExit('no NN-*.txt or NN-*.md prompts in delegate_prompts_dir')
    return paths


def plan(machine):
    """([(id, cron, path, prefetch or None)], [filler path]) for one machine."""
    files = {}
    for path in sorted(PROMPTS.glob('*.txt')):
        match = re.match(r'[0-9]+', path.name)
        if not match:
            raise SystemExit('%s: missing prompt number' % path.name)
        number = int(match.group())
        if number in files:
            raise SystemExit('%s and %s share prompt number %d' % (files[number].name, path.name, number))
        files[number] = path
    timed = {task[2] for tasks in TASKS.values() for task in tasks}
    tasks = [(ident, cron, files[number], (rest or [None])[0]) for ident, cron, number, *rest in TASKS[machine]]
    filler = [path for number, path in sorted(files.items())
              if number not in timed and filler_machine(number) == machine]
    return tasks, filler


def digest(data):
    return hashlib.sha256(data).hexdigest()


def render(machine, generation=1, directory=None):
    """{relative path: bytes} of the whole staged folder."""
    tasks, filler = plan(machine)
    private = private_prompts(directory)
    if private is not None:
        filler = [path for path in private if filler_machine(int(path.name[:2])) == machine]
        if not filler:
            raise SystemExit('no private filler for ' + machine)
    out = {}
    lines = [
        '# Written by scripts/stage-delegate-cron.py with private filler.' if private else
        '# Written by scripts/stage-delegate-cron.py from roles/claude/files/lapse-prompts: edit those, not this.',
        'version: 1',
        'generation: %d' % generation,
        'settings:',
        '  max_runs: 2',
        '  elastic:',
        '    enabled: %s' % ('true' if FILLER_ENABLED[machine] else 'false'),
        '    workers: 1',
        '    prompts: elastic',
        '    content: %s' % ('personal' if private or any(names_checkout(path.read_bytes()) for path in filler) else 'open'),
        '  checkouts:',
        *['    %s: %s' % item for item in sorted(CHECKOUTS[machine].items())],
        'tasks:',
    ]
    for ident, cron, path, prefetch in tasks:
        data = path.read_bytes()
        out['prompts/' + path.name] = data
        jira = bool(prefetch) and prefetch['fetcher'] == 'jira-issues'
        if jira and machine != 'linux':
            raise SystemExit('%s: jira-issues reads through acli, signed in on the ThinkPad only' % ident)
        if jira and names_checkout(data):  # internal content is refused a personal checkout: such a task would never start
            raise SystemExit('%s: a Jira task (internal content) may not name a CHECKOUT line' % ident)
        lines += [
            '  - id: %s' % ident,
            '    cron: "%s"' % cron,
            '    prompt: prompts/%s' % path.name,
            '    sha256: %s' % digest(data),
            '    kind: review',
            '    content: %s' % ('internal' if jira else 'personal' if names_checkout(data) else 'open'),  # Jira text is not public
            '    timeout_min: %d' % timeout_min(path, data),
            '    expect: verdict',
        ]
        if prefetch:  # JSON scalars and lists are valid YAML
            lines.append('    prefetch:')
            lines += ['      %s: %s' % (key, json.dumps(value)) for key, value in prefetch.items()]
    lines.append('elastic_sha256:')
    for path in filler:
        data = path.read_bytes()
        if timeout_min(path, data) > FILLER_LIMIT_MIN:  # a filler run gets delegate-cron's default limit, not its own
            raise SystemExit('%s: its budget plus %d minutes is over the filler limit of %d' % (path.name, GRACE_MIN,
                                                                                               FILLER_LIMIT_MIN))
        out['prompts/elastic/' + path.name] = data
        lines.append('  %s: %s' % (path.name, digest(data)))
    out['catalog.yml'] = ('\n'.join(lines) + '\n').encode()
    return out


def plain_folders(folder):
    """Refuse a folder, its prompts/ or its prompts/elastic/ that is a link: reads, deletions and writes would leave it."""
    if os.path.realpath(folder) != os.path.abspath(folder):
        raise SystemExit('refusing %s: it, or a folder above it, is a link' % folder)
    for path in (folder, folder / 'prompts', folder / 'prompts' / 'elastic'):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise SystemExit('refusing %s: not a plain folder' % path)


def present(folder):
    """{relative path: bytes} of the catalog and every file under prompts/ (not only *.txt: a stray file must show) in a staged
    or installed folder."""
    plain_folders(folder)
    found = {}

    def collect(path):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode) and path != folder / 'catalog.yml':
            for child in path.iterdir():
                collect(child)
        else:
            found[path.relative_to(folder).as_posix()] = path.read_bytes() if stat.S_ISREG(mode) else b'<not a regular file>'

    for path in (folder / 'catalog.yml', folder / 'prompts'):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        try:
            collect(path)
        except OSError as exc:
            raise SystemExit('cannot read %s: %s' % (exc.filename, exc.strerror)) from exc
    return found


def generation_of(files):
    catalog = files.get('catalog.yml', b'')
    if re.search(rb'(?m)^generation:[ \t]*\d{10}', catalog):
        raise SystemExit('catalog generation exceeds nine digits')
    match = re.search(rb'(?m)^generation: (\d{1,9})(?!\d)', catalog)
    return int(match.group(1)) if match else 1


def differences(machine, folder, directory=None):
    """One line per file of `folder` that is not what staging would write now; signing raises the generation alone."""
    have = present(folder)
    want = render(machine, generation_of(have), directory)
    lines = ['differs: ' + name for name in sorted(want.keys() & have.keys()) if want[name] != have[name]]
    lines += ['missing: ' + name for name in sorted(want.keys() - have.keys())]
    lines += ['not in the repository: ' + name for name in sorted(have.keys() - want.keys())]
    return lines


def stage(machine, folder, directory=None):
    have = present(folder)
    want = render(machine, generation_of(have), directory)
    for name in sorted(want, key=lambda rel: rel == 'catalog.yml'):
        target = folder / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.parent.chmod(0o700)
        plain_folders(folder)
        if have.get(name) == want[name] and stat.S_IMODE(target.stat().st_mode) == 0o600:
            continue
        fd, tmp = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(want[name])
            os.replace(tmp, target)
        finally:
            Path(tmp).unlink(missing_ok=True)
    for name in sorted(have.keys() - want.keys()):
        (folder / name).unlink()
    return want


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--machine', choices=sorted(TASKS), default='macos' if sys.platform == 'darwin' else 'linux')
    parser.add_argument('--check', action='store_true', help='report how a folder differs from the repository')
    parser.add_argument('--dir', type=Path, help='the folder (default: the staging folder, with --check the installed one)')
    parser.add_argument('--prompts-dir', help='override delegate_prompts_dir in config.yml for this invocation')
    parser.add_argument('--burner-prompts', type=int, metavar='BELOW', help='list burner sources, excluding public snapshot prompts')
    args = parser.parse_args(argv)
    if args.burner_prompts is not None:
        paths = private_prompts(args.prompts_dir)
        if paths is None:
            paths = [p for p in sorted(PROMPTS.glob('*.txt')) if int(p.name.split('-')[0]) < args.burner_prompts]
        print(json.dumps([str(path) for path in paths]))
        return 0
    folder = args.dir or Path.home() / (INSTALLED if args.check else STAGE)
    if args.check:
        found = differences(args.machine, folder, args.prompts_dir)
        for line in found:
            print(line)
        return 1 if found else 0
    files = stage(args.machine, folder, args.prompts_dir)
    print('staged %d prompts in %s' % (len(files) - 1, folder))
    print('catalog sha256: ' + digest(files['catalog.yml']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
