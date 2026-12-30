"""Regenerate both agent-swarm deny lists and print the SHA256 pins for agent-swarm.py."""
import hashlib
import json
from pathlib import Path

FILES = Path(__file__).resolve().parents[1] / 'roles/claude/files'
WRITES = {
    'pr': 'review comment merge close create edit ready reopen lock update-branch new unlock revert',
    'issue': 'comment create edit close reopen delete lock transfer pin new unlock unpin',
    'gist': 'create edit delete',
    'release': 'create edit delete upload delete-asset',
    'workflow': 'run enable disable',
    'repo': 'create edit delete fork rename archive sync deploy-key',
    'secret': 'set delete remove',
    'variable': 'set delete',
    'run': 'rerun cancel delete',
    'label': 'create edit delete',
    'alias': 'set import',
    'cache': 'delete',
    'discussion': 'create comment edit',
}


def with_args(command):
    # A wildcard before :* would be taken literally. Cover the bare command and the one with arguments.
    return [command, command + ' *']


def postures():
    common = []
    options = []
    for group, verbs in WRITES.items():
        for verb in verbs.split():
            common.append(f'gh {group} {verb}:*')
            options.extend(with_args(f'gh * {group} {verb}'))
            options.extend(with_args(f'gh {group} -* {verb}'))
    for flag in ('-X*', '--method *', '--method=*', '--field *', '--field=*', '--raw-field *', '--raw-field=*',
                 '--input *', '--input=*', '-f*', '-F*'):
        common.extend(['gh api ' + flag, 'gh api * ' + flag])
    common.extend(['gh extension:*', 'git -c alias.*', 'gh ssh-key:*', 'gh gpg-key:*', 'gh project:*',
                   'scripts/pr-land.py*', './scripts/pr-land.py*', 'python3 scripts/pr-land.py*', 'python3 */pr-land.py*',
                   '.venv/bin/python3 scripts/pr-land.py*', 'python scripts/pr-land.py*', '/*/pr-land.py*',
                   'python */pr-land.py*', '.venv/bin/python*/pr-land.py*', './.venv/bin/python*/pr-land.py*'])
    common.extend(options)

    pushes = ['git push:*']
    for prefix in ('-C *', '-c *', '--git-dir=*', '--work-tree=*'):
        pushes.extend(with_args(f'git {prefix} push'))
    pushes.extend(['env git push*', 'env * git push*', 'command git push*'])

    guards = ['git push*--no-verify*', 'git -* push*--no-verify*']
    for key in ('hooksPath', 'hookspath', 'credential.*helper', 'nsteadOf', 'nsteadof'):
        guards.extend([f'git -*{key}=*', f'git config *{key}*', f'git -* config *{key}*'])
    guards.extend(['GIT_CONFIG*', 'export GIT_CONFIG*', 'env *GIT_CONFIG*', 'git send-pack*', 'git -* send-pack*'])

    for name, extra in (('draft-only', pushes), ('no-post', guards)):
        deny = [f'Bash({rule})' for rule in common + extra]
        yield name, (json.dumps({'permissions': {'deny': deny}}, indent=2) + '\n').encode('ascii')


if __name__ == '__main__':
    for name, body in postures():
        (FILES / f'agent-swarm-posture-{name}.json').write_bytes(body)
        print(name, hashlib.sha256(body).hexdigest())
