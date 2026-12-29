#!/usr/bin/env python3
"""Generate roles/claude/files/delegate-cron-example/catalog.yml.example and catalog.first.yml.example from
roles/claude/files/lapse-prompts. The first one is the owner's first catalog: two weekday reviews of recent merges, no filler.

The example catalog pins each prompt's sha256 (the signed catalog is what makes a prompt trusted), so it is generated, not
typed: edit TASKS or the prompts, run this script, commit both. test-delegate-cron.py fails when the committed example differs.

    python3 scripts/gen-delegate-cron-example.py            # write the example file
    python3 scripts/gen-delegate-cron-example.py --stdout   # print the full example
    python3 scripts/gen-delegate-cron-example.py --first --stdout   # print the first catalog
"""
import argparse
import hashlib
import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = ROOT / 'roles/claude/files/lapse-prompts'
OUT = ROOT / 'roles/claude/files/delegate-cron-example/catalog.yml.example'
OUT_FIRST = ROOT / 'roles/claude/files/delegate-cron-example/catalog.first.yml.example'
_SPEC = importlib.util.spec_from_file_location('stage_delegate_cron', ROOT / 'scripts/stage-delegate-cron.py')
stage = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(stage)
FIRST_TASKS = 2  # the first two TASKS

# (id, cron, prompt file in lapse-prompts, what it checks)
TASKS = (
    ('merges-laptop-setup', '30 6 * * 1-5', '01-laptop-setup-recent-merges.txt', 'Weekday mornings: review the last merges.'),
    ('merges-claude-skills', '45 6 * * 1-5', '02-claude-skills-recent-merges.txt', 'Weekday mornings, after the one above.'),
    ('security-claims', '0 5 * * 1', '18-laptop-setup-security-claims.txt', 'Mondays: check the security claims in the docs.'),
    ('vault-scripts', '0 5 * * 3', '17-laptop-setup-vault-scripts.txt', 'Wednesdays: audit the vault scripts.'),
    ('macos-branches', '0 5 * * 1', '22-laptop-setup-macos-branches.txt', 'Mondays: the macOS-only branches.'),
    ('agent-launchers', '0 5 * * 4', '25-laptop-setup-agent-start-manager.txt', 'Thursdays: the agent launchers.'),
)

HEADER = """\
# delegate-cron catalog (docs/delegate-cron.md). Copy this file as catalog.yml, with the prompts folder, into the catalog
# folder (delegate_cron_dir), edit it, then: delegate-cron validate, delegate-cron plan, delegate-cron sign --key KEYFILE
# --bump (one touch). The signature covers this file; each prompt is pinned by its sha256 below, so a changed prompt runs nothing
# until the catalog is signed again (delegate-cron hashes prints the new values).
# Every run is read-only and goes through `delegate run`, which picks the account. `content` says what the prompt may touch:
# open (public data only), internal (non-public work data: work accounts only) or personal (personal accounts only). A prompt
# with a CHECKOUT line reads a copy of one of your own repositories, which the folder classifier counts as personal data, so
# such a task is personal; an open task that names one never starts (delegate-cron check says so).
# `expect` says what a finished run's answer must look like: verdict (the default: the first line starts with VERDICT:, which
# these prompts ask for) or any (some text). An answer that fails it is recorded no-result, never ok.
version: 1
generation: 1   # raise it with every change you sign (sign --bump does): a machine refuses a catalog older than one it accepted
settings:
  max_runs: 2        # at most this many runs going at once (1 to 4)
  checkouts:         # copies of these repositories origin/main that the runs may read (the prompts name their CHECKOUT lines)
    laptop-setup: ~/laptop-setup
    claude-skills: ~/src/dfarrell07/claude-skills
  elastic:           # filler: while an account has quota to spare, run the prompts in prompts/elastic in turn
    enabled: true
    workers: 1       # 1 or 2; never takes the last free slot
    prompts: elastic
    content: %(elastic_content)s
tasks:
"""


FIRST_HEADER = """\
# delegate-cron first catalog (docs/delegate-cron.md § Setting it up): two weekday-morning read-only reviews of recent merges, no
# prefetch and no elastic filler, so it needs no GitHub token. Copy it as catalog.yml with the prompts folder, then:
# delegate-cron validate, delegate-cron plan, delegate-cron sign --key KEYFILE (one touch). Grow it, signing again, after it has run.
version: 1
generation: 1
settings:
  max_runs: 2
  checkouts:         # copies of these repositories origin/main that the runs may read (the prompts name their CHECKOUT lines)
    laptop-setup: ~/laptop-setup
    claude-skills: ~/src/dfarrell07/claude-skills
tasks:
"""


def digest(name):
    return hashlib.sha256((PROMPTS / name).read_bytes()).hexdigest()


def content_of(name):
    """What the stager marks the task: a prompt with a CHECKOUT line reads a personal folder, so it is personal."""
    return 'personal' if stage.names_checkout((PROMPTS / name).read_bytes()) else 'open'


def filler():
    """The elastic prompts (prompts/elastic/*.txt): those below the prefetch ones, which need the tick's snapshot."""
    return [path.name for path in sorted(PROMPTS.glob('*.txt')) if int(path.name[:2]) < stage.SNAP_FIRST]


def render(first=False):
    elastic_content = 'personal' if any(content_of(name) == 'personal' for name in filler()) else 'open'
    lines = [((FIRST_HEADER if first else HEADER % {'elastic_content': elastic_content})).rstrip('\n')]
    for task_id, cron, name, note in TASKS[:FIRST_TASKS] if first else TASKS:
        lines += [
            '  # %s' % note,
            '  - id: %s' % task_id,
            '    cron: "%s"' % cron,
            '    prompt: prompts/%s' % name,
            '    sha256: %s' % digest(name),
            '    kind: review',
            '    content: %s' % content_of(name),
            '    expect: verdict',
        ]
    if first:
        return '\n'.join(lines) + '\n'
    lines += ['', '# The elastic prompts (prompts/elastic/*.txt), pinned the same way.', 'elastic_sha256:']
    lines += ['  %s: %s' % (name, digest(name)) for name in filler()]
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--stdout', action='store_true', help='print the example instead of writing it')
    parser.add_argument('--first', action='store_true', help='the first catalog (two tasks) instead of the full example')
    args = parser.parse_args(argv)
    text = render(args.first)
    if args.stdout:
        sys.stdout.write(text)
    else:
        out = OUT_FIRST if args.first else OUT
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
