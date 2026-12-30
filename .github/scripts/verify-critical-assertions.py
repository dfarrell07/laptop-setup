#!/usr/bin/env python3
"""Check identity guard placement and gating. test-ansible-input-guards.py exercises the assertion."""
import sys

import yaml


def main():
    try:
        with open(sys.argv[1] if len(sys.argv) > 1 else 'site.yml') as stream:
            plays = yaml.safe_load(stream)
        play, = (p for p in plays if p.get('name') == 'User setup')
        task, = (t for t in play.get('pre_tasks', [])
                 if t.get('name') == 'Assert identity vars are not CHANGE_ME placeholder values')
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f'::error::Expected one User setup play with one identity pre-task: {error}')
        return 1
    if ('ansible.builtin.assert' not in task or task.get('tags') not in ('always', ['always'])
            or task.get('when') != 'not _pf_is_molecule'):
        print('::error::The identity assertion must have the always tag and skip only Molecule')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
