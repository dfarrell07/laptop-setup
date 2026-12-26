#!/usr/bin/env python3
"""Stage one machine's delegate-cron catalog and prompts, or check an installed catalog against the repository.

The only source is roles/claude/files/review-prompts. A prompt is its own file (what to review) put into the parts of
frame.txt (how every review works), and each is scheduled once across the two machines, as a task on a time or as
elastic filler. The staged folder holds the whole text, so that is what the owner reads and signs. Staging signs and
installs nothing (make fleet-sign does).

    python3 scripts/stage-delegate-cron.py                  # write ~/.local/state/fleet-staging/delegate-cron
    python3 scripts/stage-delegate-cron.py --check          # what differs in ~/.config/laptop-setup/delegate-cron
    python3 scripts/stage-delegate-cron.py --print NAME     # one prompt as a run gets it
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = ROOT / 'roles/claude/files/review-prompts'
STAGE = '.local/state/fleet-staging/delegate-cron'
INSTALLED = '.config/laptop-setup/delegate-cron'

# {prompt: cron}, or (cron, prefetch) for one that reads a snapshot: the fetcher and its flat parameters
# (docs/delegate-cron.md § Prefetch) make the tick build it first, and the prompt then starts with the SNAP: lines.
TASKS = {
    'linux': {
        'laptop-security-claims': '0 5 * * 1',
        'laptop-vault-scripts': '0 5 * * 3',
        'laptop-agent-launchers': '0 5 * * 4',
        # Jira text is read through acli, signed in on the ThinkPad only; 3 days cover the 12-hour cadence with room to spare
        'jira-subm': ('15 7,19 * * *', {'fetcher': 'jira-issues', 'projects': ['ACM'], 'component': 'Submariner',
                                        'window_days': 3, 'comments': 1}),
        'jira-evpn': ('45 7,19 * * *', {'fetcher': 'jira-issues', 'projects': ['CORENET'], 'window_days': 3, 'comments': 1}),
    },
    'macos': {
        'merges-laptop-setup': '30 6 * * 1-5',
        'merges-claude-skills': '45 6 * * 1-5',
        'laptop-macos': '0 5 * * 1',  # on the Mac, where plutil and launchd exist
        'subm-prs': ('10 6,18 * * *', {'fetcher': 'subm-open-prs'}),
        'subm-release-health': ('0 9 * * 1-5', {'fetcher': 'subm-release-health'}),
        'subm-release-mgmt': ('20 7,19 * * *', {'fetcher': 'subm-release-mgmt'}),
        'subm-fbc-addon': ('50 7,19 * * *', {'fetcher': 'subm-fbc-addon', 'trigger': 'pr-changed'}),
        'evpn-prs': ('30 8,20 * * *', {'fetcher': 'evpn-open-prs'}),
    },
}
# Run in turn while an account has quota to spare. The suites go to the Mac: CI has few macOS runners.
FILLER = {
    'linux': ('laptop-agent-state', 'laptop-chrome-bookmarks', 'laptop-ci', 'laptop-docs', 'laptop-idempotence',
              'laptop-make-targets', 'laptop-python-scripts', 'laptop-role-claude', 'laptop-role-containers',
              'laptop-role-repos-notes', 'laptop-role-system', 'skills-wiring'),
    'macos': ('laptop-agent-guards', 'laptop-defaults', 'laptop-delegate', 'laptop-molecule', 'laptop-role-desktop-drive',
              'laptop-role-packages', 'laptop-role-redhat-dnf', 'laptop-role-ssh-dotfiles', 'laptop-shell-scripts',
              'laptop-suites', 'laptop-test-gaps', 'skills-accuracy', 'skills-scripts', 'skills-suites'),
}
FILLER_ENABLED = {'linux': True, 'macos': True}
# NAME: the checkout on that machine; a run reads a copy of its origin/main (docs/delegate-cron.md)
CHECKOUTS = {
    'linux': {'laptop-setup': '~/laptop-setup', 'claude-skills': '~/src/dfarrell07/claude-skills'},
    'macos': {'laptop-setup': '~/laptop-setup', 'claude-skills': '~/src/dfarrell07/claude-skills'},
}
FILLER_LIMIT_MIN = 50  # delegate-cron's DEFAULT_TIMEOUT_MIN, the limit every filler run gets
GRACE_MIN = 15  # a timed task's limit is its prompt's own budget plus this; filler runs get delegate-cron's default (50)
# The parts of frame.txt that go before a prompt's own text, by what it reads.
PARTS = {'checkout': ('checkout', 'rotate'), 'branches': ('snapshot', 'rotate'), 'pulls': ('snapshot', 'keyed', 'pulls'),
         'issues': ('snapshot', 'keyed', 'issues')}
KEYS = {'Target', 'Minutes', 'Repository', 'Snapshot', 'Suites', 'Units', 'Order'}


def frame():
    """{part: text} of frame.txt, whose parts start with a line `== name`."""
    parts = re.split(r'(?m)^== ([a-z]+)\n', (PROMPTS / 'frame.txt').read_text())
    return dict(zip(parts[1::2], (text.strip() for text in parts[2::2])))


def read_prompt(name):
    """({key: value}, own text) of a prompt's file: `Key: value` lines, a blank line, then what to check."""
    head, _, body = (PROMPTS / (name + '.txt')).read_text().partition('\n\n')
    keys = dict(line.split(': ', 1) for line in head.splitlines())
    if not {'Target', 'Minutes'} <= set(keys) <= KEYS or ('Repository' in keys) == ('Snapshot' in keys) or \
            ('Units' in keys) == ('Order' in keys) or \
            keys.get('Snapshot', 'branches') not in PARTS or 'checkout' == keys.get('Snapshot') or \
            keys.get('Suites', 'yes') != 'yes' or not body.strip():
        raise SystemExit('%s.txt: want Target, Minutes, Repository or Snapshot, Units or Order, '
                         'maybe Suites, then the text' % name)
    if not 1 <= int(keys['Minutes']) <= 60 - GRACE_MIN:
        raise SystemExit('%s.txt: Minutes must be 1 to %d (the limit is %d more, at most 60)'
                         % (name, 60 - GRACE_MIN, GRACE_MIN))
    return keys, body.strip()


def prompt(name):
    """The whole text a run gets, as bytes."""
    keys, body = read_prompt(name)
    parts = frame()
    if 'Order' in keys:
        parts['rotate'] = 'Order: ' + keys['Order']
    names = ['start', *PARTS[keys.get('Snapshot', 'checkout')]]
    if 'Suites' in keys:
        names.insert(2, 'suites')
    text = '\n\n'.join([parts[part] for part in names] + [body, parts['end']]) + '\n'
    for key in ('Target', 'Minutes', 'Repository', 'Units'):
        text = text.replace('{%s}' % key.lower(), keys.get(key, ''))
    return text.encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def render(machine, generation=1):
    """{relative path: bytes} of the whole staged folder."""
    out = {}
    content = {name: 'personal' if 'Repository' in read_prompt(name)[0] else 'open'
               for name in [*TASKS[machine], *FILLER[machine]]}
    lines = [
        '# Written by scripts/stage-delegate-cron.py from roles/claude/files/review-prompts: edit those, not this.',
        'version: 1',
        'generation: %d' % generation,
        'settings:',
        '  max_runs: 2',
        '  elastic:',
        '    enabled: %s' % ('true' if FILLER_ENABLED[machine] else 'false'),
        '    workers: 1',
        '    prompts: elastic',
        # The folder classifier reads every checkout here as personal data (the owner's repositories sit under no open org)
        # and delegate-cron check refuses an open task that names one: such a run goes to personal accounts only.
        '    content: %s' % ('personal' if any(content[name] == 'personal' for name in FILLER[machine]) else 'open'),
        '  checkouts:',
        *['    %s: %s' % item for item in sorted(CHECKOUTS[machine].items())],
        'tasks:',
    ]
    for name, when in TASKS[machine].items():
        cron, prefetch = when if isinstance(when, tuple) else (when, None)
        if bool(prefetch) != ('Snapshot' in read_prompt(name)[0]):
            raise SystemExit('%s: a prompt that reads a snapshot needs a prefetch, and no other has one' % name)
        jira = bool(prefetch) and prefetch['fetcher'] == 'jira-issues'
        if jira and machine != 'linux':
            raise SystemExit('%s: jira-issues reads through acli, signed in on the ThinkPad only' % name)
        out['prompts/%s.txt' % name] = prompt(name)
        lines += [
            '  - id: %s' % name,
            '    cron: "%s"' % cron,
            '    prompt: prompts/%s.txt' % name,
            '    sha256: %s' % digest(prompt(name)),
            '    kind: review',
            '    content: %s' % ('internal' if jira else content[name]),  # Jira text is not public
            '    timeout_min: %d' % (int(read_prompt(name)[0]['Minutes']) + GRACE_MIN),
            '    expect: verdict',
        ]
        if prefetch:  # JSON scalars and lists are valid YAML
            lines.append('    prefetch:')
            lines += ['      %s: %s' % (key, json.dumps(value)) for key, value in prefetch.items()]
    lines.append('elastic_sha256:')
    for name in FILLER[machine]:
        if 'Snapshot' in read_prompt(name)[0]:
            raise SystemExit('%s.txt: a filler run has no snapshot' % name)
        if int(read_prompt(name)[0]['Minutes']) + GRACE_MIN > FILLER_LIMIT_MIN:
            raise SystemExit('%s.txt: its minutes plus %d are over the filler limit of %d'
                             % (name, GRACE_MIN, FILLER_LIMIT_MIN))
        out['prompts/elastic/%s.txt' % name] = prompt(name)
        lines.append('  %s.txt: %s' % (name, digest(prompt(name))))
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
    """{relative path: bytes} of the catalog and every *.txt under prompts/ in a staged or installed folder."""
    plain_folders(folder)
    found = {}
    for path in [folder / 'catalog.yml', *sorted((folder / 'prompts').rglob('*.txt'))]:
        if path.is_symlink():
            found[path.relative_to(folder).as_posix()] = b'<a link, never read>'
        elif path.is_file():
            found[path.relative_to(folder).as_posix()] = path.read_bytes()
    return found


def generation_of(files):
    match = re.search(rb'(?m)^generation: (\d+)', files.get('catalog.yml', b''))
    return int(match.group(1)) if match else 1


def differences(machine, folder):
    """One line per file of `folder` that is not what staging would write now; signing raises the generation alone."""
    have = present(folder)
    want = render(machine, generation_of(have))
    lines = ['differs: ' + name for name in sorted(want.keys() & have.keys()) if want[name] != have[name]]
    lines += ['missing: ' + name for name in sorted(want.keys() - have.keys())]
    lines += ['not in the repository: ' + name for name in sorted(have.keys() - want.keys())]
    return lines


def stage(machine, folder):
    have = present(folder)
    want = render(machine, generation_of(have))
    for name in sorted(have.keys() - want.keys()):
        (folder / name).unlink()
    for name, data in want.items():
        target = folder / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.parent.chmod(0o700)
        plain_folders(folder)
        if target.is_symlink() or target.exists():
            target.unlink()  # a staged file may be read-only; a link is removed, never followed
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
    return want


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--machine', choices=sorted(TASKS), default='macos' if sys.platform == 'darwin' else 'linux')
    parser.add_argument('--check', action='store_true', help='report how a folder differs from the repository')
    parser.add_argument('--print', metavar='NAME', dest='name', help='print one prompt as a run gets it')
    parser.add_argument('--dir', type=Path, help='the folder (default: the staging folder, with --check the installed one)')
    args = parser.parse_args(argv)
    if args.name:
        sys.stdout.write(prompt(args.name).decode())
        return 0
    folder = args.dir or Path.home() / (INSTALLED if args.check else STAGE)
    if args.check:
        found = differences(args.machine, folder)
        for line in found:
            print(line)
        return 1 if found else 0
    files = stage(args.machine, folder)
    print('staged %d prompts in %s' % (len(files) - 1, folder))
    print('catalog sha256: ' + digest(files['catalog.yml']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
