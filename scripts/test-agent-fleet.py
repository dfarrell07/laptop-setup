#!/usr/bin/env python3
"""agent-fleet (docs/agent-fleet.md): the spec validator (every refusal, each proven by removing its rule from a copy of
the script), the YAML guards, the digest, signing and verifying with a real ssh-keygen key, the snapshot (modes, links,
size caps, the atomic switch, tampering), plan, status and results, a real agent-start check, and the role's settings
guard and rendered files. The signing tests use a software ed25519 key: a touch key cannot be made without hardware, so
they widen the script's ALLOWED_KEY_TYPES in this process only, and the touch-key-only rule is tested with crafted
allowed-signers lines against the unchanged tuple. Real Ansible engine and ssh-keygen; no host changes."""
import base64
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-fleet.py'
SOURCE = SCRIPT.read_text()
TASKS = ROOT / 'roles/claude/tasks/agent_fleet.yml'
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))
VARS_FILES = ['default.config.yml', 'group_vars/all/vars.yml', 'roles/dotfiles/defaults/main.yml',
              'roles/claude/defaults/main.yml']
SSH_KEYGEN = shutil.which('ssh-keygen')
MARKER = 'PROMPT-TEXT-NEVER-PRINTED-5c1e'
# a well-formed touch-key public key blob (type, 32 key bytes, application), built here: no real key
SK_KEY = base64.b64encode(b''.join(struct.pack('>I', len(part)) + part for part in (
    b'sk-ssh-ed25519@openssh.com', bytes(range(32)), b'ssh:'))).decode()


def load(source=SOURCE, name='agent_fleet'):
    module = types.ModuleType(name)
    module.__file__ = str(SCRIPT)
    exec(compile(source, str(SCRIPT), 'exec'), module.__dict__)  # noqa: S102 (the script under test)
    return module


FLEET = load()
NOOPS = ('report.error(', 'report.warn(', 'raise FleetError(', 'raise (Missing if exc.errno == errno.ENOENT else FleetError)(')


def mutate(*markers):
    """The script with each marker's rule removed. A marker is either (old, new), replaced once, or a unique string whose
    line's report.error / raise FleetError becomes a no-op call, so the run goes on as if the rule were not there."""
    source = SOURCE
    for marker in markers:
        if isinstance(marker, tuple):
            old, new = marker
            assert source.count(old) == 1, f'mutation target not unique: {old!r} ({source.count(old)})'
            source = source.replace(old, new)
            continue
        assert source.count(marker) == 1, f'marker not unique: {marker!r} ({source.count(marker)})'
        at = source.index(marker)
        start = source.rindex('\n', 0, at) + 1
        end = source.index('\n', at)
        line = source[start:end]
        for noop in NOOPS:
            if noop in line:
                line = line.replace(noop, '(lambda *a, **k: None)(', 1)
                break
        else:
            raise AssertionError(f'no rule on the line of {marker!r}: {line!r}')
        source = source[:start] + line + source[end:]
    return load(source, 'agent_fleet_mutant')


def run_cli(module, argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, env or {}):
        code = module.main(argv)
    return code, out.getvalue(), err.getvalue()


def play(out, tasks, extra=None, vars_=None):
    book = [{'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['min'],
             'vars_files': [str(ROOT / p) for p in VARS_FILES], 'vars': vars_ or {}, 'tasks': tasks}]
    path = Path(out) / f'play-{time.monotonic_ns()}.yml'
    path.write_text(yaml.safe_dump(book))
    extra_file = path.with_suffix('.json')
    extra_file.write_text(json.dumps(extra or {}))
    return subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', '-e', f'@{extra_file}', str(path)], cwd=ROOT,
                          env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'),
                                   ANSIBLE_ROLES_PATH=str(ROOT / 'roles')),
                          capture_output=True, text=True, timeout=300)


# a stand-in agent-start: records its arguments, prints $AF_OUT and exits $AF_RC
STUB_AGENT_START = '''#!/bin/bash
printf '%s\\n' "$@" > "$AF_ARGV"
printf '%s\\n' "${AF_OUT:-ok pair=claude/personal group=personal mode=auto trust=trusted unchecked=cap,lock,name,worktree}"
exit "${AF_RC:-0}"
'''


class FleetBase(unittest.TestCase):
    """A spec folder, settings, a root with project folders and a stub agent-start in a temporary directory."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='af-')).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.chmod(self.tmp, 0o700)
        self.home = self.tmp / 'home'
        self.root = self.home / 'src'
        for d in ('proj', 'other', 'partner/notes'):
            (self.root / d).mkdir(parents=True)
        self.spec = self.home / '.config/fleet'
        (self.spec / 'prompts').mkdir(parents=True)
        (self.spec / 'prompts/a.md').write_text(f'Review. {MARKER}\n')
        (self.spec / 'prompts/b.md').write_text('Second part.\n')
        self.stub = self.tmp / 'agent-start'
        self.stub.write_text(STUB_AGENT_START)
        self.stub.chmod(0o755)
        self.argv_file = self.tmp / 'argv'
        self.signers = self.tmp / 'allowed_signers'
        self.signers.write_text(f'agent-fleet namespaces="agent-fleet" sk-ssh-ed25519@openssh.com {SK_KEY} owner\n')
        self.settings = {'spec_dir': str(self.spec), 'roots': [str(self.root)], 'machine': 'm1', 'fleet_slots': 2,
                         'allowed_signers': str(self.signers), 'agent_start': str(self.stub),
                         'state_dir': str(self.home / '.local/state/agent-fleet'),
                         'agent_start_state': str(self.home / '.local/state/agent-start'), 'home': str(self.home)}
        self.config = self.tmp / 'settings.json'
        self.save_settings()
        self.data = {'version': 1, 'machines': {'m1': {
            'partner_dirs': ['~/src/partner'],
            'agents': [{'name': 'rev', 'pair': 'claude/personal', 'group': 'personal', 'dir': '~/src/proj',
                        'schedules': [{'id': 'daily', 'cron': '30 7 * * 1-5', 'prompts': ['prompts/a.md']}]}]}}}
        self.write_spec()
        self.env = {'AF_ARGV': str(self.argv_file)}

    def save_settings(self):
        self.config.write_text(json.dumps(self.settings))

    def write_spec(self, data=None, text=None):
        (self.spec / 'fleet.yml').write_text(text if text is not None else yaml.safe_dump(data or self.data))

    def agent(self, i=0, machine='m1'):
        return self.data['machines'][machine]['agents'][i]

    def sched(self, i=0, j=0):
        return self.agent(i)['schedules'][j]

    def check(self, module=FLEET, level=None, data=None):
        """Errors and warnings of the spec on disk (or data) at level (FILES by default, HOST reads this machine)."""
        level = module.FILES if level is None else level
        if data is not None:
            self.write_spec(data)
        try:
            spec = module.load_spec(str(self.spec))
            with mock.patch.dict(os.environ, self.env):
                report, _ = module.validate(spec.data, spec, self.settings, level, self.settings['machine'])
        except module.FleetError as exc:
            return [str(exc)], []
        except Exception as exc:  # a mutant without its rule may crash further on: that is not the refusal
            if module is FLEET:
                raise
            return ['crashed: %r' % exc], []
        return report.errors, report.warnings

    def cli(self, *argv, module=FLEET, env=None):
        return run_cli(module, ['--config', str(self.config), *argv], dict(self.env, **(env or {})))


# ---- the validator --------------------------------------------------------------------------------------------------

def set_path(data, path, value):
    """Set (or with value DELETE, remove) the key at path, a tuple of keys and list indexes."""
    node = data
    for key in path[:-1]:
        node = node[key]
    if value is DELETE:
        del node[path[-1]]
    else:
        node[path[-1]] = value


DELETE = object()
A = ('machines', 'm1', 'agents', 0)
S = A + ('schedules', 0)
OTHER = {'name': 'rev2', 'pair': 'claude/personal', 'group': 'personal', 'dir': '~/src/other',
         'schedules': [{'id': 'daily', 'cron': '@daily', 'prompts': ['prompts/b.md']}]}

# (case, changes [(path, value)], the error expected, the rule's marker(s) in the script)
CASES = [
    ('version', [(('version',), 2)], 'version must be 1', "report.error('top level', 'version must be 1')"),
    ('version bool', [(('version',), True)], 'version must be 1', "report.error('top level', 'version must be 1')"),
    ('unknown top key', [(('extra',), 1)], 'unknown key extra', "report.error(where, 'unknown key %s"),
    ('unknown agent key', [(A + ('colour',), 'red'),], 'unknown key colour', "report.error(where, 'unknown key %s"),
    ('unknown schedule key', [(S + ('every',), '1h')], 'unknown key every', "report.error(where, 'unknown key %s"),
    ('cut common', [(('common',), {})], 'common is not in version 1', 'is not in version 1: %s'),
    ('cut keepalive', [(A + ('keepalive',), True)], 'keepalive is not in version 1', 'is not in version 1: %s'),
    ('cut restart', [(A + ('restart',), 'always')], 'restart is not in version 1', 'is not in version 1: %s'),
    ('cut history', [(S + ('history',), 5)], 'history is not in version 1', 'is not in version 1: %s'),
    ('cut lifecycle', [(A + ('lifecycle',), 'cron')], 'lifecycle is not in version 1', 'is not in version 1: %s'),
    ('cut role', [(A + ('role',), 'manager')], 'role is not in version 1', 'is not in version 1: %s'),
    ('cut pick rotate', [(S + ('pick',), 'rotate')], 'pick: rotate is not in version 1', 'report.error(where, CUT_VALUES'),
    ('cut pick random', [(S + ('pick',), 'random')], 'pick: random is not in version 1', 'report.error(where, CUT_VALUES'),
    ('cut overlap queue', [(S + ('overlap',), 'queue')], 'overlap: queue is not in version 1',
     'report.error(where, CUT_VALUES'),
    ('pick other', [(S + ('pick',), 'all')], 'pick must be concat', "report.error(where, '%s must be %s'"),
    ('catchup other', [(S + ('catchup',), 'always')], 'catchup must be once or none',
     "report.error(where, '%s must be %s'"),
    ('no machines', [(('machines',), {})], 'machines must be a mapping', "'machines must be a mapping"),
    ('machine id', [(('machines',), {'m_1': {'agents': []}})], 'machine id must be', "'machine id must be"),
    ('machine not mapping', [(('machines', 'm1'), ['x'])], 'must be a mapping with agents:', "'must be a mapping with agents:'"),
    ('agents not list', [(('machines', 'm1', 'agents'), {'a': 1})], 'agents must be a list', "'agents must be a list'"),
    ('agent not mapping', [(A, 'rev')], 'each agent must be a mapping', "'each agent must be a mapping'"),
    ('schedule not mapping', [(S, 'daily')], 'each schedule must be a mapping', "'each schedule must be a mapping'"),
    ('name charset', [(A + ('name',), 'Rev')], 'name must be 1-14', "'name must be 1-14"),
    ('name length', [(A + ('name',), 'a' * 15)], 'name must be 1-14', "'name must be 1-14"),
    ('name twice', [(('machines', 'm1', 'agents', 1), dict(OTHER, name='rev'))], 'name rev is used twice',
     'is used twice on this machine'),
    ('pair unknown', [(A + ('pair',), 'claude/manager')], 'pair must be one agent-start knows',
     "'pair must be one agent-start knows"),
    ('group missing', [(A + ('group',), DELETE)], 'group is required', "'group is required"),
    ('group auto', [(A + ('group',), 'auto')], 'group auto is not allowed', "'group auto is not allowed"),
    ('group other', [(A + ('group',), 'home')], 'group must be work or personal', "'group must be work or personal'"),
    ('work pair personal', [(A + ('pair',), 'claude/work')], 'claude/work takes only group work',
     "takes only group work'"),
    ('personal2 pair work', [(A + ('pair',), 'claude/personal2'), (A + ('group',), 'work'), (A + ('person',), 'partner'),
                             (A + ('dir',), '~/src/partner/notes')], 'claude/personal2 takes only group personal',
     "takes only group personal"),
    ('personal2 owner', [(A + ('pair',), 'codex/personal2')], "set person: partner", 'set person: partner'),
    ('partner elsewhere', [(A + ('person',), 'partner')], 'person: partner runs only on a */personal2 pair',
     "runs only on a */personal2 pair'"),
    ('person other', [(A + ('person',), 'guest')], 'person must be owner or partner', "'person must be owner or partner'"),
    ('dir missing', [(A + ('dir',), DELETE)], 'dir is required', "'dir is required'"),
    ('dir relative', [(A + ('dir',), 'src/proj')], 'dir must be absolute', "report.error(where, 'dir %s' % why)"),
    ('dir dotdot', [(A + ('dir',), '~/src/../src/proj')], 'must be a plain path', "report.error(where, 'dir %s' % why)"),
    ('dir trailing slash', [(A + ('dir',), '~/src/proj/')], 'must be a plain path', "report.error(where, 'dir %s' % why)"),
    ('mode bypass', [(A + ('mode',), 'bypass')], 'mode bypass is never allowed', "'mode bypass is never allowed"),
    ('mode bypassPermissions', [(A + ('mode',), 'bypassPermissions')], 'mode bypass is never allowed',
     "'mode bypass is never allowed"),
    ('mode for harness', [(A + ('pair',), 'codex/personal'), (A + ('mode',), 'plan')], 'mode for codex must be',
     "'mode for %s must be"),
    ('posture other', [(A + ('posture',), 'yolo')], 'posture must be draft-only or normal',
     "'posture must be draft-only or normal'"),
    ('draft-only in plan', [(A + ('mode',), 'plan')], 'posture draft-only needs a mode that can write',
     "'posture draft-only needs a mode"),
    ('draft-only read-only', [(A + ('pair',), 'codex/personal'), (A + ('mode',), 'read-only')],
     'posture draft-only needs a mode that can write', "'posture draft-only needs a mode"),
    ('memory not bool', [(A + ('memory',), 'yes')], 'memory must be true or false', "'%s must be true or false'"),
    ('worktree not bool', [(A + ('worktree',), 0)], 'worktree must be true or false', "'%s must be true or false'"),
    ('model charset', [(A + ('model',), 'opus; rm')], 'model may hold only', "'model may hold only"),
    ('model on codex', [(A + ('pair',), 'codex/personal'), (A + ('model',), 'o3')], 'model is for claude pairs',
     "'model is for claude pairs'"),
    ('no schedules', [(A + ('schedules',), [])], 'schedules must be a non-empty list', "'schedules must be a non-empty"),
    ('schedule id', [(S + ('id',), 'Daily')], 'id must be lower-case', "'id must be lower-case"),
    ('schedule id twice', [(A + ('schedules', 1), {'id': 'daily', 'cron': '@daily', 'prompts': ['prompts/b.md']})],
     'id daily is used twice for this agent', "'id %s is used twice for this agent'"),
    ('name budget', [(A + ('name',), 'a' * 14), (S + ('id',), 'b' * 18)], 'are 32 characters together; at most 31',
     'characters together; at most %d'),
    ('cron fields', [(S + ('cron',), '30 7 * *')], 'cron needs 5 fields', "report.error(where, 'cron %s' % why)"),
    ('cron range', [(S + ('cron',), '61 * * * *')], 'cron minute: 61 is out of range', "report.error(where, 'cron %s' % why)"),
    ('cron name', [(S + ('cron',), '0 9 * * mon-xyz')], "cron day of week: 'xyz' is not a number",
     "report.error(where, 'cron %s' % why)"),
    ('cron step 0', [(S + ('cron',), '*/0 * * * *')], 'cron minute: step 0 is out of range',
     "report.error(where, 'cron %s' % why)"),
    ('cron step base', [(S + ('cron',), '5/2 * * * *')], 'cron minute: a step needs * or a range',
     "report.error(where, 'cron %s' % why)"),
    ('cron backwards', [(S + ('cron',), '10-5 * * * *')], 'cron minute: range 10-5 runs backwards',
     "report.error(where, 'cron %s' % why)"),
    ('cron macro', [(S + ('cron',), '@reboot')], 'cron only @hourly, @daily, @weekly', "report.error(where, 'cron %s' % why)"),
    ('cron not string', [(S + ('cron',), 5)], 'cron must be a string', "report.error(where, 'cron %s' % why)"),
    ('timeout zero', [(S + ('timeout',), '0m')], 'timeout must be a duration', "'%s must be a duration such as"),
    ('timeout long', [(S + ('timeout',), '25h')], 'timeout must be a duration', "'%s must be a duration such as"),
    ('timeout unit', [(S + ('timeout',), '1d')], 'timeout must be a duration', "'%s must be a duration such as"),
    ('timeout short', [(S + ('timeout',), '30s')], 'timeout must be a duration', "'%s must be a duration such as"),
    ('catchup window', [(S + ('catchup_window',), 30)], 'catchup_window must be a duration',
     "'%s must be a duration such as"),
    ('no prompts', [(S + ('prompts',), [])], 'prompts must be a non-empty list', "'prompts must be a non-empty list"),
    ('prompt absolute', [(S + ('prompts',), ['/etc/hosts'])], 'must be relative to the spec folder',
     "report.error('%s.prompts[%d]' % (where, i), why)"),
    ('prompt home', [(S + ('prompts',), ['~/x.md'])], 'must be relative to the spec folder',
     "report.error('%s.prompts[%d]' % (where, i), why)"),
    ('prompt dotdot', [(S + ('prompts',), ['prompts/../prompts/a.md'])], 'must stay inside the spec folder',
     "report.error('%s.prompts[%d]' % (where, i), why)"),
    ('prompt backslash', [(S + ('prompts',), ['prompts\\a.md'])], 'has control characters or a backslash',
     "report.error('%s.prompts[%d]' % (where, i), why)"),
    ('prompt is the spec', [(S + ('prompts',), ['fleet.yml'])], 'names a file of the spec itself',
     "report.error('%s.prompts[%d]' % (where, i), why)"),
    ('partner_dirs not list', [(('machines', 'm1', 'partner_dirs'), '~/src/partner')], 'partner_dirs must be a list',
     "'partner_dirs must be a list of folders'"),
    ('partner_dirs relative', [(('machines', 'm1', 'partner_dirs'), ['src/partner'])], 'must be absolute',
     "report.error('%s.partner_dirs[%d]' % (where, i), why)"),
    ('partner outside', [(A + ('pair',), 'claude/personal2'), (A + ('person',), 'partner')],
     "a partner agent's dir must be one of this machine's partner_dirs", "'a partner agent\\'s dir must be"),
    ('owner in partner', [(A + ('dir',), '~/src/partner/notes')], 'overlaps the partner folder',
     "overlaps the partner folder %s"),
    ('owner above partner', [(A + ('dir',), '~/src')], 'overlaps the partner folder', 'overlaps the partner folder %s'),
    ('shared no-worktree', [(A + ('worktree',), False), (('machines', 'm1', 'agents', 1), dict(OTHER, dir='~/src/proj'))],
     'shares its folder with', "'shares its folder with %s"),
    ('nested no-worktree', [(('machines', 'm1', 'agents', 1), dict(OTHER, dir='~/src/proj/sub', worktree=False))],
     'shares its folder with', "'shares its folder with %s"),
]


class Validator(FleetBase):
    def apply_changes(self, changes):
        data = copy.deepcopy(self.data)
        for path, value in changes:
            node = data
            for key in path[:-1]:
                node = node[key]
            if isinstance(node, list) and path[-1] == len(node):
                node.append(value)
            elif value is DELETE:
                del node[path[-1]]
            else:
                node[path[-1]] = copy.deepcopy(value)
        return data

    def test_the_base_spec_and_the_shipped_example_are_valid(self):
        self.assertEqual(self.check(), ([], []))
        example = ROOT / 'roles/claude/files/agent-fleet-example'
        self.settings['home'] = str(self.home)
        report, result = FLEET.validate(yaml.safe_load((example / 'fleet.yml').read_text()), None, self.settings,
                                        FLEET.SYNTAX)
        self.assertEqual(report.errors, [])
        self.assertEqual(sorted(result), ['example-desktop', 'example-laptop'])
        # with its prompt files too
        spec = FLEET.load_spec(str(self.copy_example()))
        report, _ = FLEET.validate(spec.data, spec, self.settings, FLEET.FILES)
        self.assertEqual(report.errors, [])

    def copy_example(self):
        target = self.tmp / 'example'
        shutil.copytree(ROOT / 'roles/claude/files/agent-fleet-example', target)
        for path in [target, *target.rglob('*')]:
            path.chmod(0o700 if path.is_dir() else 0o600)
        return target

    def test_every_refusal_and_its_rule(self):
        mutants = {}
        for case, changes, expected, markers in CASES:
            with self.subTest(case=case):
                data = self.apply_changes(changes)
                errors, _ = self.check(data=data)
                self.assertTrue(any(expected in e for e in errors), f'{case}: {errors}')
                markers = markers if isinstance(markers, list) else [markers]
                key = repr(markers)
                if key not in mutants:
                    mutants[key] = mutate(*markers)
                errors, _ = self.check(mutants[key], data=data)
                self.assertFalse(any(expected in e for e in errors), f'{case}: still refused without the rule: {errors}')

    def test_cron_syntax_accepts_vixie_forms(self):
        for expr in ('* * * * *', '*/15 * * * *', '0 9-17/2 * * mon-fri', '0 0 1,15 jan,jul *', '30 7 * * 0',
                     '30 7 * * 7', '0 12 * * SUN', '@hourly', '@daily', '@weekly', ' 5 4 * * * '):
            with self.subTest(expr=expr):
                self.assertIsNone(FLEET.cron_error(expr))

    def test_defaults_are_the_safe_ones(self):
        report, result = FLEET.validate(self.data, None, self.settings, FLEET.SYNTAX)
        agent = result['m1'][0]
        self.assertEqual((agent['mode'], agent['posture'], agent['person'], agent['memory'], agent['worktree']),
                         ('auto', 'draft-only', 'owner', False, True))
        self.assertEqual(agent['dir'], str(self.root / 'proj'))

    def test_syntax_level_reads_no_files(self):
        self.sched()['prompts'] = ['prompts/missing.md']
        report, _ = FLEET.validate(self.data, None, self.settings, FLEET.SYNTAX)
        self.assertEqual(report.errors, [])

    def test_joined_prompts_over_the_cap_are_refused(self):
        (self.spec / 'prompts/big.md').write_text('x' * 60000)
        (self.spec / 'prompts/big2.md').write_text('y' * 40000)
        self.sched()['prompts'] = ['prompts/big.md', 'prompts/big2.md']
        errors, _ = self.check(data=self.data)
        self.assertTrue(any('its prompts joined are 100004 bytes, over 95904' in e for e in errors), errors)
        errors, _ = self.check(mutate("report.error(where, 'its prompts joined are"), data=self.data)
        self.assertFalse(any('its prompts joined' in e for e in errors), errors)


class YamlGuards(FleetBase):
    CASES = [
        ('anchor', 'version: &v 1\nmachines: {}\n', 'anchors (&) are not allowed', "anchors (&) are not allowed"),
        ('alias', 'a: &v 1\nversion: *v\n', 'not allowed', ["anchors (&) are not allowed", "aliases (*) are not allowed"]),
        ('tag', 'version: !!int 1\nmachines: {}\n', 'tags (!) are not allowed', "tags (!) are not allowed"),
        ('python tag', 'version: !!python/name:os.system 1\n', 'tags (!) are not allowed', "tags (!) are not allowed"),
        ('directive', '%YAML 1.1\n---\nversion: 1\n', 'directives (%) are not allowed', "directives (%%) are not allowed"),
        ('duplicate key', 'version: 1\nversion: 1\nmachines: {}\n', 'duplicate key version', "duplicate key %s"),
        ('merge key', 'version: 1\nmachines:\n  m1:\n    <<: {agents: []}\n', 'merge keys (<<) are not allowed',
         "merge keys (<<) are not allowed"),
        ('non-string key', 'version: 1\n1: x\nmachines: {}\n', 'every key must be a string', 'every key must be a string'),
        ('two documents', 'version: 1\n---\nversion: 1\n', 'must hold exactly one mapping', 'must hold exactly one mapping'),
        ('not a mapping', '- version\n', 'must hold exactly one mapping', 'must hold exactly one mapping'),
    ]

    def test_yaml_refusals_and_their_rules(self):
        for case, text, expected, markers in self.CASES:
            with self.subTest(case=case):
                self.write_spec(text=text)
                errors, _ = self.check()
                self.assertTrue(errors and expected in errors[0], errors)
                errors, _ = self.check(mutate(*(markers if isinstance(markers, list) else [markers])))
                self.assertFalse(any(expected in e for e in errors), errors)

    def test_not_utf8_is_refused(self):
        (self.spec / 'fleet.yml').write_bytes(b'version: 1\nname: \xff\n')
        self.assertIn('is not UTF-8', self.check()[0][0])
        errors, _ = self.check(mutate(("text = data.decode('utf-8')\n", "text = data.decode('latin-1')\n")))
        self.assertFalse(any('UTF-8' in e for e in errors), errors)

    def test_a_quoted_cron_and_a_comment_are_fine(self):
        self.write_spec(text=yaml.safe_dump(self.data) + '# a comment with * and & and !\n')
        self.assertEqual(self.check(), ([], []))


class Files(FleetBase):
    def test_size_caps(self):
        (self.spec / 'prompts/a.md').write_text('x' * 100001)
        self.assertIn('is 100001 bytes, over the 100000-byte cap', self.check()[0][0])
        # the size check before reading, and the count while reading (a file that grows) each refuse on their own
        first = mutate("raise FleetError('%s is %d bytes, over the")
        self.assertIn('grew over the 100000-byte cap while read', self.check(first)[0][0])
        mutant = mutate("raise FleetError('%s is %d bytes, over the", "raise FleetError('%s grew over the")
        self.assertFalse(any('-byte cap' in e for e in self.check(mutant)[0]))
        (self.spec / 'prompts/a.md').write_text('ok\n')
        self.write_spec(text=yaml.safe_dump(self.data) + '#' * 100001 + '\n')
        self.assertIn('over the 100000-byte cap', self.check()[0][0])
        self.assertFalse(any('-byte cap' in e for e in self.check(mutant)[0]))

    def test_symbolic_links_are_refused_everywhere(self):
        outside = self.tmp / 'outside.md'
        outside.write_text('planted\n')
        # a prompt that is a link
        (self.spec / 'prompts/a.md').unlink()
        (self.spec / 'prompts/a.md').symlink_to(outside)
        self.assertIn('is a symbolic link', self.check()[0][0])
        nofollow = mutate(("            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur)",
                           "            fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK, dir_fd=cur)"))
        self.assertEqual(self.check(nofollow)[0], [])
        (self.spec / 'prompts/a.md').unlink()
        (self.spec / 'prompts/a.md').write_text('real\n')
        # a folder on the prompt's path that is a link
        (self.tmp / 'elsewhere').mkdir()
        (self.tmp / 'elsewhere/a.md').write_text('planted\n')
        self.sched()['prompts'] = ['linked/a.md']
        (self.spec / 'linked').symlink_to(self.tmp / 'elsewhere')
        self.assertIn('is a symbolic link or not a folder', self.check(data=self.data)[0][0])
        self.assertEqual(self.check(mutate((
            "cur = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)\n            except",
            "cur = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=cur)\n            except")), data=self.data)[0], [])
        # fleet.yml that is a link, and the spec folder that is one
        self.sched()['prompts'] = ['prompts/a.md']
        self.write_spec()
        real = self.tmp / 'real.yml'
        real.write_text(yaml.safe_dump(self.data))
        (self.spec / 'fleet.yml').unlink()
        (self.spec / 'fleet.yml').symlink_to(real)
        self.assertIn('is a symbolic link', self.check()[0][0])
        self.assertEqual(self.check(nofollow)[0], [])
        (self.spec / 'fleet.yml').unlink()
        self.write_spec()
        moved = self.tmp / 'moved-spec'
        self.spec.rename(moved)
        self.spec.symlink_to(moved)
        self.assertIn('is a symbolic link', self.check()[0][0])
        self.assertEqual(self.check(mutate(
            "raise FleetError('%s is a symbolic link' % path)\n    if not stat.S_ISDIR",
            ("        info = os.lstat(path)\n    except OSError as exc:\n        raise (Missing",
             "        info = os.stat(path)\n    except OSError as exc:\n        raise (Missing"),
            ("return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)",
             "return os.open(path, os.O_RDONLY | os.O_DIRECTORY)")))[0], [])

    def test_non_regular_and_writable_files_are_refused(self):
        (self.spec / 'prompts/a.md').unlink()
        os.mkfifo(self.spec / 'prompts/a.md')
        self.assertIn('is not a regular file', self.check()[0][0])
        self.assertEqual(self.check(mutate("raise FleetError('%s is not a regular file' % label)"))[0], [])
        (self.spec / 'prompts/a.md').unlink()
        (self.spec / 'prompts/a.md').write_text('x\n')
        (self.spec / 'prompts/a.md').chmod(0o664)
        self.assertIn('is writable by group or others', self.check()[0][0])
        self.assertEqual(self.check(mutate("raise FleetError('%s is writable by group or others (chmod go-w it)' % label)"))[0],
                         [])
        (self.spec / 'prompts/a.md').chmod(0o644)
        self.spec.chmod(0o777)
        self.assertIn('is writable by group or others', self.check()[0][0])
        self.assertEqual(self.check(mutate("raise FleetError('%s is writable by group or others (chmod go-w it)' % path)"))[0],
                         [])

    def test_a_missing_prompt_is_refused(self):
        self.sched()['prompts'] = ['prompts/none.md']
        self.assertIn('No such file', self.check(data=self.data)[0][0])

    def test_the_digest_covers_names_lengths_and_every_referenced_prompt(self):
        base = FLEET.load_spec(str(self.spec)).digest
        self.assertEqual(sorted(FLEET.load_spec(str(self.spec)).files), ['fleet.yml', 'prompts/a.md'])
        (self.spec / 'prompts/a.md').write_text('changed\n')
        changed = FLEET.load_spec(str(self.spec)).digest
        self.assertNotEqual(base, changed)
        # a prompt another machine names is covered too; a file no machine names is not
        self.data['machines']['m2'] = {'agents': [dict(OTHER, schedules=[{'id': 'x', 'cron': '@daily',
                                                                         'prompts': ['prompts/b.md']}])]}
        self.write_spec()
        spec = FLEET.load_spec(str(self.spec))
        self.assertIn('prompts/b.md', spec.files)
        (self.spec / 'unrelated.md').write_text('x\n')
        self.assertEqual(FLEET.load_spec(str(self.spec)).digest, spec.digest)
        # names and lengths are framed: moving a byte from a name into the content changes the digest
        self.assertNotEqual(FLEET.digest({'ab': b'c'}), FLEET.digest({'a': b'bc'}))
        self.assertNotEqual(FLEET.digest({'a': b'1', 'b': b'2'}), FLEET.digest({'a': b'2', 'b': b'1'}))


# ---- this machine -----------------------------------------------------------------------------------------------------

class Host(FleetBase):
    def host(self, module=FLEET, **env):
        old = dict(self.env)
        self.env.update(env)
        try:
            return self.check(module, FLEET.HOST)
        finally:
            self.env = old

    def test_a_valid_spec_passes_and_agent_start_check_gets_the_fire_arguments(self):
        self.agent()['model'] = 'opus'
        self.agent()['worktree'] = False
        self.agent()['schedules'].append({'id': 'weekly-long', 'cron': '@weekly', 'prompts': ['prompts/b.md']})
        self.write_spec()
        self.assertEqual(self.host(), ([], []))
        argv = self.argv_file.read_text().splitlines()
        self.assertEqual(argv, ['check', '--pair', 'claude/personal', '--group', 'personal', '--dir', str(self.root / 'proj'),
                                '--name', 'rev-weekly-long-zzzzzzz', '--prompt-file', str(self.spec / 'prompts/b.md'),
                                '--mode', 'auto', '--via', 'fleet', '--no-worktree', '--model', 'opus'])

    HOST_CASES = [
        ('machine missing', lambda t: t.settings.update(machine='m9'), 'this machine (m9, agent_fleet_machine) is not',
         "report.error('machines', 'this machine (%s, agent_fleet_machine) is not in the spec' % machine)"),
        ('no slots', lambda t: t.settings.update(fleet_slots=0), 'agent_start_fleet_slots is 0',
         "'agent_start_fleet_slots is 0"),
        ('too few slots', lambda t: (t.settings.update(fleet_slots=1),
                                     t.agent()['schedules'].append({'id': 'b', 'cron': '@daily', 'prompts': ['prompts/b.md']}),
                                     t.write_spec()),
         'up to 2 fires can run at once', "'up to %d fires can run at once"),
        ('dir missing', lambda t: shutil.rmtree(t.root / 'proj'), 'does not exist', "report.error(where, 'dir %s does not exist' % d)"),
        ('dir is a file', lambda t: (shutil.rmtree(t.root / 'proj'), (t.root / 'proj').write_text('x')), 'is not a folder',
         "report.error(where, 'dir %s is not a folder' % d)"),
        ('dir is a link', lambda t: (shutil.rmtree(t.root / 'proj'), (t.root / 'proj').symlink_to(t.root / 'other')),
         'is or passes through a symbolic link', "'dir %s is or passes through a symbolic link'"),
        ('dir under a link', lambda t: (t.agent().update(dir='~/src/link/x'), (t.root / 'other/x').mkdir(),
                                        (t.root / 'link').symlink_to(t.root / 'other'), t.write_spec()),
         'is or passes through a symbolic link', "'dir %s is or passes through a symbolic link'"),
        ('dir is the root', lambda t: (t.data['machines']['m1'].update(partner_dirs=[]), t.agent().update(dir='~/src'),
                                       t.write_spec()),
         'is not strictly below a root', "'dir %s is not strictly below a root"),
        ('dir outside the roots', lambda t: (t.agent().update(dir='~/.config'), t.write_spec()),
         'is not strictly below a root', "'dir %s is not strictly below a root"),
        ('root is a link', lambda t: ((t.home / 'srclink').symlink_to(t.root), t.settings.update(roots=[str(t.home / 'srclink')]),
                                      t.agent().update(dir='~/srclink/proj'), t.write_spec()),
         'srclink is a symbolic link (agent_fleet_roots)', "is a symbolic link (agent_fleet_roots)' % root)"),
        ('root under a link', lambda t: ((t.home / 'hl').symlink_to(t.home), t.settings.update(roots=[str(t.home / 'hl/src')]),
                                         t.agent().update(dir='~/hl/src/proj'), t.write_spec()),
         'passes through a symbolic link (agent_fleet_roots)', "passes through a symbolic link (agent_fleet_roots)' % root)"),
        ('dir holds the spec', lambda t: (t.settings.update(spec_dir=str(t.root / 'proj/fleet')),),
         "overlaps the fleet's own spec or state folder", "overlaps the fleet\\'s own spec or state folder'"),
        ('dir holds the state', lambda t: (t.settings.update(state_dir=str(t.root / 'proj/.state')),),
         "overlaps the fleet's own spec or state folder", "overlaps the fleet\\'s own spec or state folder'"),
    ]

    def test_host_refusals_and_their_rules(self):
        for case, setup, expected, marker in self.HOST_CASES:
            with self.subTest(case=case):
                self.setUp()
                setup(self)
                errors, _ = self.host()
                self.assertTrue(any(expected in e for e in errors), errors)
                errors, _ = self.host(mutate(marker))
                self.assertFalse(any(expected in e for e in errors), errors)

    def test_agent_start_checks_answers(self):
        cases = [
            ({'AF_RC': '1', 'AF_OUT': 'agent-start: --dir is not a folder'}, 'agent-start check refused (exit 1)',
             "'agent-start check refused (exit %d)", 'error'),
            ({'AF_OUT': 'nothing'}, 'printed no ok line', "'agent-start check printed no ok line'", 'error'),
            ({'AF_OUT': 'ok pair=claude/work group=personal mode=auto trust=trusted'}, 'resolved pair=claude/work',
             "'agent-start check resolved %s=%s", 'error'),
            ({'AF_OUT': 'ok pair=claude/personal group=work mode=auto trust=trusted'}, 'resolved group=work',
             "'agent-start check resolved %s=%s", 'error'),
            ({'AF_OUT': 'ok pair=claude/personal group=personal mode=plan trust=trusted'}, 'resolved mode=plan',
             "'agent-start check resolved %s=%s", 'error'),
            ({'AF_OUT': 'ok pair=claude/personal group=personal mode=auto trust=trusted guessed=1'},
             "only the machine's profile says", "report.warn(where, 'only the machine", 'warning'),
            ({'AF_OUT': 'ok pair=claude/personal group=personal mode=auto trust=untrusted'}, 'folder trust is untrusted',
             "report.warn(where, 'folder trust is %s", 'warning'),
            ({'AF_OUT': 'ok pair=claude/personal group=personal mode=auto trust=unknown'}, 'folder trust is unknown',
             "report.warn(where, 'folder trust is %s", 'warning'),
        ]
        for env, expected, marker, kind in cases:
            with self.subTest(expected=expected):
                errors, warnings = self.host(**env)
                found = errors if kind == 'error' else warnings
                self.assertTrue(any(expected in e for e in found), (errors, warnings))
                if kind == 'warning':
                    self.assertEqual(errors, [])
                errors, warnings = self.host(mutate(marker), **env)
                self.assertFalse(any(expected in e for e in errors + warnings), (errors, warnings))

    def test_a_guessed_group_fails_a_partner_agent(self):
        self.agent().update(pair='claude/personal2', person='partner', dir='~/src/partner/notes')
        self.write_spec()
        out = 'ok pair=claude/personal2 group=personal mode=auto trust=trusted guessed=1'
        errors, _ = self.host(AF_OUT=out)
        self.assertTrue(any('could not confirm the folder as personal data (guessed=1)' in e for e in errors), errors)
        errors, _ = self.host(mutate("report.error(where, 'agent-start check could not confirm"), AF_OUT=out)
        self.assertEqual(errors, [])

    def test_a_missing_root_only_warns_and_an_agent_start_that_cannot_run_is_an_error(self):
        self.settings['roots'].append(str(self.home / 'nowhere'))
        errors, warnings = self.host()
        self.assertEqual(errors, [])
        self.assertTrue(any('nowhere does not exist' in w for w in warnings), warnings)
        self.settings['agent_start'] = str(self.tmp / 'no-such-agent-start')
        self.assertTrue(any('agent-start check could not run' in e for e in self.host()[0]))


# ---- signatures -------------------------------------------------------------------------------------------------------

@unittest.skipUnless(SSH_KEYGEN, 'ssh-keygen not installed')
class Signatures(FleetBase):
    def setUp(self):
        super().setUp()
        self.key = self.make_key('owner')
        self.pin(self.key)
        patcher = mock.patch.object(FLEET, 'ALLOWED_KEY_TYPES', ('sk-ssh-ed25519@openssh.com', 'ssh-ed25519'))
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_key(self, name):
        key = self.tmp / f'key-{name}'
        subprocess.run([SSH_KEYGEN, '-q', '-t', 'ed25519', '-N', '', '-C', name, '-f', str(key)], check=True)
        return key

    def pin(self, *keys):
        lines = [f'agent-fleet namespaces="agent-fleet" {Path(str(k) + ".pub").read_text().strip()}\n' for k in keys]
        self.signers.write_text('# pinned\n' + ''.join(lines))

    def sign(self, module=FLEET):
        code, out, err = self.cli('sign', '--key', str(self.key), module=module)
        self.assertEqual(code, 0, out + err)
        return out

    def test_sign_then_verify_and_any_change_breaks_it(self):
        out = self.sign()
        self.assertIn('wrote', out)
        sig = (self.spec / 'fleet.sig').read_text()
        self.assertTrue(sig.startswith('-----BEGIN SSH SIGNATURE-----'))
        code, out, err = self.cli('verify')
        self.assertEqual(code, 0, err)
        self.assertIn('ok signature digest=' + FLEET.load_spec(str(self.spec)).digest, out)
        # editing a prompt, or the spec, after signing breaks it; the mutant that ignores ssh-keygen's answer does not see it
        (self.spec / 'prompts/a.md').write_text('a different task\n')
        code, _, err = self.cli('verify')
        self.assertEqual(code, 1)
        self.assertIn('the signature does not match this spec by a pinned key', err)
        mutant = mutate("raise FleetError('the signature does not match this spec by a pinned key")
        with mock.patch.object(mutant, 'ALLOWED_KEY_TYPES', FLEET.ALLOWED_KEY_TYPES):
            self.assertEqual(self.cli('verify', module=mutant)[0], 0)

    def test_a_key_that_is_not_pinned_and_another_namespace_are_refused(self):
        self.sign()
        self.pin(self.make_key('stranger'))
        code, _, err = self.cli('verify')
        self.assertEqual(code, 1)
        self.assertIn('does not match', err)
        # a signature by the pinned key for another purpose (namespace) does not count
        self.pin(self.key)
        spec = FLEET.load_spec(str(self.spec))
        other = subprocess.run([SSH_KEYGEN, '-Y', 'sign', '-f', str(self.key), '-n', 'git'],
                               input=FLEET.signed_message(spec.digest), capture_output=True, check=True)
        (self.spec / 'fleet.sig').write_bytes(other.stdout)
        self.assertIn('does not match', self.cli('verify')[2])
        # both the -n namespace and the namespaces= option of the pinned line hold it: without both it would verify
        mutant = mutate(("'-I', NAMESPACE, '-n', NAMESPACE,", "'-I', NAMESPACE, '-n', 'git',"),
                        ("(signers, ('\\n'.join(lines) + '\\n')",
                         "(signers, ('\\n'.join(x.replace(' namespaces=\"agent-fleet\"', '') for x in lines) + '\\n')"))
        with mock.patch.object(mutant, 'ALLOWED_KEY_TYPES', FLEET.ALLOWED_KEY_TYPES):
            self.assertEqual(self.cli('verify', module=mutant)[0], 0)
        # a signature over a bare digest (no versioned message) does not count either
        bare = subprocess.run([SSH_KEYGEN, '-Y', 'sign', '-f', str(self.key), '-n', 'agent-fleet'],
                              input=spec.digest.encode(), capture_output=True, check=True)
        (self.spec / 'fleet.sig').write_bytes(bare.stdout)
        self.assertIn('does not match', self.cli('verify')[2])

    def test_unsigned_specs_are_refused(self):
        code, _, err = self.cli('verify')
        self.assertEqual(code, 1)
        self.assertIn('has no fleet.sig', err)
        code, _, err = self.cli('apply')
        self.assertEqual(code, 1)
        self.assertIn('has no fleet.sig', err)
        self.assertFalse((self.home / '.local/state/agent-fleet/applied/current').exists())

    def test_sign_refuses_an_invalid_spec(self):
        self.agent()['group'] = 'auto'
        self.write_spec()
        code, _, err = self.cli('sign', '--key', str(self.key))
        self.assertEqual(code, 1)
        self.assertIn('group auto is not allowed', err)
        self.assertFalse((self.spec / 'fleet.sig').exists())

    def test_only_touch_keys_may_be_pinned(self):
        # the real tuple: a software key line is refused before ssh-keygen runs; a touch key line is accepted
        with mock.patch.object(FLEET, 'ALLOWED_KEY_TYPES', ('sk-ssh-ed25519@openssh.com',)):
            self.sign()
            code, _, err = self.cli('verify')
            self.assertEqual(code, 1)
            self.assertIn('is not a touch key', err)
            sk = f'agent-fleet namespaces="agent-fleet" sk-ssh-ed25519@openssh.com {SK_KEY} owner\n'
            self.signers.write_text(sk)
            self.assertEqual(FLEET.allowed_signers_lines(str(self.signers)), [sk.strip()])
            for line, expected in [
                    (f'agent-fleet namespaces="agent-fleet",no-touch-required sk-ssh-ed25519@openssh.com {SK_KEY}',
                     'not a pinned agent-fleet signer line'),
                    (f'agent-fleet no-touch-required namespaces="agent-fleet" sk-ssh-ed25519@openssh.com {SK_KEY}',
                     'not a pinned agent-fleet signer line'),
                    (f'* namespaces="agent-fleet" sk-ssh-ed25519@openssh.com {SK_KEY}', 'not a pinned agent-fleet signer line'),
                    (f'agent-fleet namespaces="git" sk-ssh-ed25519@openssh.com {SK_KEY}', 'not a pinned agent-fleet signer line'),
                    ('agent-fleet namespaces="agent-fleet" sk-ssh-ed25519@openssh.com not-base64!', 'the key is not base64'),
                    (f'agent-fleet namespaces="agent-fleet" ssh-rsa {SK_KEY}', 'is not a touch key'),
                    ('# nothing pinned', 'no signer is pinned')]:
                with self.subTest(line=line):
                    self.signers.write_text(line + '\n')
                    with self.assertRaises(FLEET.FleetError) as caught:
                        FLEET.allowed_signers_lines(str(self.signers))
                    self.assertIn(expected, str(caught.exception))
        # each rule proven by removing it (the mutant keeps the real touch-key-only tuple)
        for line, marker in [
                (f'agent-fleet namespaces="agent-fleet",no-touch-required sk-ssh-ed25519@openssh.com {SK_KEY}',
                 "raise FleetError('%s line %d: not a pinned agent-fleet signer line'"),
                (f'agent-fleet namespaces="agent-fleet" ssh-ed25519 {SK_KEY}', "raise FleetError('%s line %d: key type %s"),
                ('agent-fleet namespaces="agent-fleet" sk-ssh-ed25519@openssh.com not-base64!',
                 "raise FleetError('%s line %d: the key is not base64'"),
                ('# nothing pinned', "raise FleetError('no signer is pinned")]:
            with self.subTest(mutant=marker):
                self.signers.write_text(line + '\n')
                mutate(marker).allowed_signers_lines(str(self.signers))

    def test_the_role_pins_only_touch_keys(self):
        guard = yaml.safe_load(TASKS.read_text())[0]['vars']['_fleet_signer_re']
        self.assertTrue(guard.startswith('^sk-ssh-ed25519@openssh\\.com AAAA'))


# ---- apply, the snapshot, plan, status, results -----------------------------------------------------------------------

@unittest.skipUnless(SSH_KEYGEN, 'ssh-keygen not installed')
class Snapshot(Signatures):
    def applied(self):
        return self.home / '.local/state/agent-fleet/applied'

    def apply(self, module=FLEET, expect=0):
        code, out, err = self.cli('apply', module=module)
        self.assertEqual(code, expect, out + err)
        return out, err

    def test_apply_snapshots_spec_and_prompts_privately_and_switches_current(self):
        self.sign()
        out, _ = self.apply()
        digest = FLEET.load_spec(str(self.spec)).digest
        self.assertIn(f'applied {digest} for m1', out)
        snap = self.applied() / digest
        self.assertEqual((self.applied() / 'current').read_text(), digest + '\n')
        self.assertEqual(sorted(str(p.relative_to(snap)) for p in snap.rglob('*')),
                         ['fleet.sig', 'fleet.yml', 'meta.json', 'prompts', 'prompts/a.md'])
        for path in [self.home / '.local/state/agent-fleet', self.applied(), snap, snap / 'prompts']:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700, path)
        for path in [snap / 'fleet.yml', snap / 'prompts/a.md', snap / 'fleet.sig', snap / 'meta.json',
                     self.applied() / 'current']:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertEqual((snap / 'prompts/a.md').read_text(), (self.spec / 'prompts/a.md').read_text())
        # agent-start check read the staged copy of the prompt, not the spec folder's
        self.assertIn('--prompt-file', self.argv_file.read_text())
        self.assertIn('/.stage-', self.argv_file.read_text())
        self.assertEqual([p.name for p in self.applied().iterdir() if p.name.startswith('.')], [])
        # a later edit of the spec folder changes nothing applied
        (self.spec / 'prompts/a.md').write_text('edited\n')
        self.assertEqual((snap / 'prompts/a.md').read_text(), f'Review. {MARKER}\n')
        status = json.loads(self.cli('status', '--json')[1])
        self.assertEqual((status['applied'], status['signature'], status['spec'], status['spec_signature']),
                         (digest, 'ok', 'changed', 'bad'))

    def test_apply_refuses_a_spec_this_machine_cannot_run_and_keeps_the_last_one(self):
        self.sign()
        self.apply()
        first = (self.applied() / 'current').read_text()
        self.settings['fleet_slots'] = 0
        self.save_settings()
        _, err = self.apply(expect=1)
        self.assertIn('agent_start_fleet_slots is 0', err)
        self.assertEqual((self.applied() / 'current').read_text(), first)
        self.assertEqual([p.name for p in self.applied().iterdir() if p.name.startswith('.')], [])

    def test_a_tampered_snapshot_is_detected_and_never_reused(self):
        self.sign()
        self.apply()
        digest = (self.applied() / 'current').read_text().strip()
        (self.applied() / digest / 'prompts/a.md').write_text('rm -rf everything\n')
        code, out, _ = self.cli('status')
        self.assertEqual(code, 1)
        self.assertIn('no longer matches its digest', out)
        # mutant without the digest check: tampering goes unseen
        mutant = mutate("raise FleetError('the applied snapshot %s no longer matches its digest")
        with mock.patch.object(mutant, 'ALLOWED_KEY_TYPES', FLEET.ALLOWED_KEY_TYPES):
            self.assertNotIn('no longer matches', self.cli('status', module=mutant)[1])
        # apply again: the tampered copy is moved aside, a fresh one takes its place
        self.apply()
        self.assertEqual((self.applied() / digest / 'prompts/a.md').read_text(), f'Review. {MARKER}\n')
        self.assertEqual(len([p for p in self.applied().iterdir() if '.bad-' in p.name]), 1)
        self.assertEqual(self.cli('status')[0], 0)

    def test_a_snapshot_that_still_verifies_is_reused(self):
        self.sign()
        self.apply()
        digest = (self.applied() / 'current').read_text().strip()
        inode = (self.applied() / digest / 'fleet.yml').stat().st_ino
        self.apply()
        self.assertEqual((self.applied() / digest / 'fleet.yml').stat().st_ino, inode)

    def test_a_link_in_the_state_folder_is_refused(self):
        self.sign()
        state = self.home / '.local/state/agent-fleet'
        state.parent.mkdir(parents=True, exist_ok=True)
        (self.tmp / 'elsewhere').mkdir()
        state.symlink_to(self.tmp / 'elsewhere')
        _, err = self.apply(expect=1)
        self.assertIn('is not a folder (or is a symbolic link)', err)
        self.assertEqual(list((self.tmp / 'elsewhere').iterdir()), [])
        mutant = mutate("raise FleetError('%s is not a folder (or is a symbolic link)' % path)")
        with mock.patch.object(mutant, 'ALLOWED_KEY_TYPES', FLEET.ALLOWED_KEY_TYPES):
            self.assertEqual(self.cli('apply', module=mutant)[0], 0)

    def test_the_switch_is_one_rename(self):
        applied = self.tmp / 'applied'
        applied.mkdir()
        FLEET.switch_current(str(applied), 'a' * 64)
        # a failure while the new pointer is written leaves the old one whole
        for module in (FLEET, mutate(("    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)\n"
                                      "    try:\n        os.write(fd, (hexdigest",
                                      "    tmp = os.path.join(applied, 'current')\n"
                                      "    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
                                      "    try:\n        os.write(fd, (hexdigest"))):
            with self.subTest(mutant=module is not FLEET):
                with mock.patch.object(module.os, 'fsync', side_effect=OSError('disk full')):
                    with self.assertRaises(OSError):
                        module.switch_current(str(applied), 'b' * 64)
                if module is FLEET:
                    self.assertEqual((applied / 'current').read_text(), 'a' * 64 + '\n')
                else:
                    self.assertNotEqual((applied / 'current').read_text(), 'a' * 64 + '\n')
        # readers racing many switches always see a whole digest
        seen, stop = set(), threading.Event()

        def reader():
            while not stop.is_set():
                seen.add((applied / 'current').read_text())
        for f in applied.iterdir():
            if f.name.startswith('.current-'):
                f.unlink()
        FLEET.switch_current(str(applied), 'a' * 64)
        thread = threading.Thread(target=reader)
        thread.start()
        for i in range(300):
            FLEET.switch_current(str(applied), ('a' if i % 2 else 'b') * 64)
        stop.set()
        thread.join()
        self.assertEqual(seen - {'a' * 64 + '\n', 'b' * 64 + '\n'}, set())
        self.assertEqual(sorted(p.name for p in applied.iterdir()), ['current'])

    def test_a_second_apply_waits_for_the_lock(self):
        self.sign()
        state = self.home / '.local/state/agent-fleet'
        state.mkdir(parents=True)
        import fcntl
        fd = os.open(state / 'lock', os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            with mock.patch.object(FLEET, 'LOCK_WAIT', 0.3):
                _, err = self.apply(expect=1)
            self.assertIn('another agent-fleet apply holds', err)
        finally:
            os.close(fd)
        self.apply()

    def test_plan_shows_changes_against_the_applied_snapshot(self):
        code, out, err = self.cli('plan')
        self.assertEqual(code, 0, err)
        self.assertIn('nothing applied yet', out)
        self.assertIn('+ agent rev (claude/personal, group personal', out)
        self.assertIn('+   schedule rev/daily cron "30 7 * * 1-5" prompts prompts/a.md', out)
        self.assertIn('signature missing', out)
        self.assertIn('apply needs a signature', out)
        self.assertNotIn(MARKER, out + err)
        self.sign()
        self.apply()
        self.assertIn('no changes', self.cli('plan')[1])
        self.sched()['cron'] = '0 8 * * *'
        self.agent()['schedules'].append({'id': 'two', 'cron': '@daily', 'prompts': ['prompts/b.md']})
        self.agent()['posture'] = 'normal'
        self.data['machines']['m1']['agents'].append(OTHER)
        self.write_spec()
        (self.spec / 'prompts/a.md').write_text('new words\n')
        out = self.cli('plan')[1]
        for line in ('~   schedule rev/daily cron: 30 7 * * 1-5 -> 0 8 * * *', '+   schedule rev/two cron "@daily"',
                     '~ agent rev posture: draft-only -> normal', '+ agent rev2', '~   schedule rev/daily prompts changed'):
            self.assertIn(line, out)
        self.data['machines']['m1']['agents'] = []
        self.write_spec()
        self.assertIn('- agent rev', self.cli('plan')[1])
        # plan never writes
        self.assertEqual((self.applied() / 'current').read_text().strip(), json.loads(self.cli('status', '--json')[1])['applied'])

    def test_plan_refuses_a_spec_without_this_machine(self):
        self.settings['machine'] = 'm9'
        self.save_settings()
        code, _, err = self.cli('plan')
        self.assertEqual(code, 1)
        self.assertIn('no agents for this machine (m9)', err)

    def test_results_prints_paths_only_for_that_agent(self):
        self.sign()
        self.apply()
        results = self.home / '.local/state/agent-start/results'
        results.mkdir(parents=True)
        mine = ['claude-personal-proj-rev-daily-0abc123.md', 'claude-personal-proj-rev-daily-0abc123.failed',
                'claude-personal-proj-rev-daily-0abc123-20261213-1.md']
        others = ['claude-personal-proj-rev2-daily-0abc123.md', 'claude-personal-other-rev-daily-1.md',
                  'codex-personal-proj-rev-daily-1.md']
        for name in mine + others:
            (results / name).write_text(f'{MARKER}\n')
        (results / 'claude-personal-proj-rev-daily-dir.md').mkdir()
        code, out, err = self.cli('results', 'rev')
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(out.splitlines()), sorted(str(results / n) for n in mine))
        self.assertNotIn(MARKER, out + err)
        self.assertEqual(self.cli('results', 'nobody')[0], 1)
        self.assertEqual(self.cli('results', '../x')[0], 1)

    def test_status_without_anything_applied(self):
        code, out, _ = self.cli('status', '--json')
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual((data['applied'], data['signature'], data['spec'], data['errors']), (None, 'none', 'changed', []))
        shutil.rmtree(self.spec)
        self.assertEqual(json.loads(self.cli('status', '--json')[1])['spec'], 'missing')

    def test_settings_are_checked(self):
        for change, expected in [({'roots': []}, 'roots must be'), ({'roots': ['/']}, 'roots must be'),
                                 ({'spec_dir': 'rel'}, 'must be an absolute path'), ({'fleet_slots': '2'}, 'fleet_slots'),
                                 ({'fleet_slots': True}, 'fleet_slots'), ({'fleet_slots': -1}, 'must not be negative')]:
            with self.subTest(change=change):
                self.config.write_text(json.dumps(dict(self.settings, **change)))
                code, _, err = self.cli('status')
                self.assertEqual(code, 1)
                self.assertIn(expected, err)
        self.config.unlink()
        self.config.symlink_to(self.tmp / 'nowhere.json')
        self.assertIn('cannot read the settings', self.cli('status')[2])


# ---- the real agent-start check ---------------------------------------------------------------------------------------

class RealAgentStart(FleetBase):
    """validate against the rendered agent-start with stub harnesses: its check is what the fleet relies on."""

    @classmethod
    def setUpClass(cls):
        cls.out = Path(tempfile.mkdtemp(prefix='af-as-')).resolve()
        cls.homes = cls.out / 'homes'
        result = play(cls.out, [{'name': 'render agent-start', 'ansible.builtin.template': {
            'src': str(ROOT / 'roles/claude/templates/agent-start.j2'), 'dest': str(cls.out / 'agent-start'),
            'mode': '0755'}}], {
            'claude_personal2_instance_enabled': True, 'codex_personal2_enabled': True,
            'antigravity_personal2_enabled': True, 'agent_start_fleet_slots': 2, 'agent_start_max_sessions': 4,
            'claude_default_config_dir': str(cls.homes / 'claude'), 'claude_work_config_dir': str(cls.homes / 'claude-work'),
            'claude_runtime_config_dir': str(cls.homes / 'runtime'), 'codex_work_config_dir': str(cls.homes / 'codex'),
            'codex_personal_config_dir': str(cls.homes / 'codex-personal'),
            'claude_personal2_config_dir': str(cls.homes / 'claude-per2'),
            'codex_personal2_config_dir': str(cls.homes / 'codex-personal2'),
            '_claude_no_browser_dir': str(cls.out / 'no-browser'), '_claude_agent_tmpdir': str(cls.out / 'agent-tmp')})
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.out, ignore_errors=True)

    def setUp(self):
        super().setUp()
        for d in ('claude', 'claude-work', 'runtime', 'codex', 'codex-personal', 'claude-per2', 'codex-personal2'):
            (self.homes / d).mkdir(parents=True, exist_ok=True)
        (self.home / '.gemini').mkdir(parents=True, exist_ok=True)
        nobrowser = self.out / 'no-browser'
        nobrowser.mkdir(exist_ok=True)
        bin_ = self.tmp / 'bin'
        bin_.mkdir()
        for name in ('claude', 'codex', 'agy'):
            (bin_ / name).write_text('#!/bin/sh\nexit 0\n')
        (bin_ / 'delegate').write_text('#!/bin/sh\necho "${DELEGATE_SAYS:-personal}"\n')
        for f in bin_.iterdir():
            f.chmod(0o755)
        self.settings['agent_start'] = str(self.out / 'agent-start')
        self.machine('personal')
        self.env = {'HOME': str(self.home), 'PATH': f'{bin_}:/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
                    'TMPDIR': str(self.tmp)}

    def machine(self, profile):
        facts = self.home / '.local/share/laptop-setup'
        facts.mkdir(parents=True, exist_ok=True)
        (facts / 'machine.json').write_text(json.dumps({'profile': profile, 'work_orgs': []}) + '\n')

    def test_a_valid_agent_passes_the_real_check(self):
        errors, warnings = self.check(level=FLEET.HOST)
        self.assertEqual(errors, [])
        self.assertTrue(any('folder trust is unknown' in w for w in warnings), warnings)

    def test_the_real_check_refusals_reach_the_validator(self):
        # a work machine refuses the second person's account
        self.agent().update(pair='claude/personal2', person='partner', dir='~/src/partner/notes')
        self.write_spec()
        self.machine('work')
        errors, _ = self.check(level=FLEET.HOST)
        self.assertTrue(any('agent-start check refused' in e for e in errors), errors)
        # where delegate says the folder holds work data, a personal agent is refused
        self.machine('personal')
        self.agent().update(pair='claude/personal', person='owner', dir='~/src/proj')
        self.write_spec()
        self.env['DELEGATE_SAYS'] = 'work'
        errors, _ = self.check(level=FLEET.HOST)
        self.assertTrue(any('agent-start check refused' in e for e in errors), errors)


# ---- the role ---------------------------------------------------------------------------------------------------------

class Role(unittest.TestCase):
    """The settings guard (each condition proven by removing it), the link check, and the files the role writes."""

    @classmethod
    def setUpClass(cls):
        cls.out = Path(tempfile.mkdtemp(prefix='af-role-')).resolve()
        cls.tasks = yaml.safe_load(TASKS.read_text())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.out, ignore_errors=True)

    GOOD = {'agent_fleet_enabled': True, 'agent_fleet_dir': '~/.config/laptop-setup/fleet', 'agent_fleet_roots': ['~/src'],
            'agent_fleet_machine': 'example-laptop',
            'agent_fleet_allowed_signers': [f'sk-ssh-ed25519@openssh.com {SK_KEY} owner@example']}
    BAD = [
        ('dir root', {'agent_fleet_dir': '/'}, ["agent_fleet_dir is string and", "_fleet_dir not in ['', '/'"]),
        ('dir home', {'agent_fleet_dir': '~'}, ["agent_fleet_dir is string and", "_fleet_dir not in ['', '/'"]),
        ('dir home absolute', {'agent_fleet_dir': str(Path.home())}, "_fleet_dir not in ['', '/'"),
        ('dir home absolute slash', {'agent_fleet_dir': str(Path.home()) + '/'}, "_fleet_dir not in ['', '/'"),
        ('dir relative', {'agent_fleet_dir': 'fleet'}, "agent_fleet_dir is string and"),
        ('dir dotdot', {'agent_fleet_dir': '~/a/../b'}, "'/../' not in"),
        ('dir double slash', {'agent_fleet_dir': '/a//b'}, "'/../' not in"),
        ('roots string', {'agent_fleet_roots': '~/src'}, ['agent_fleet_roots is sequence', "agent_fleet_roots | reject('match'",
                                                         "_fleet_roots | select('in'"]),
        ('roots empty', {'agent_fleet_roots': []}, 'agent_fleet_roots is sequence'),
        ('roots slash', {'agent_fleet_roots': ['/']}, "_fleet_roots | select('in'"),
        ('roots home', {'agent_fleet_roots': ['~/']}, "_fleet_roots | select('in'"),
        ('roots relative', {'agent_fleet_roots': ['src']}, "agent_fleet_roots | reject('match'"),
        ('roots dotdot', {'agent_fleet_roots': ['~/src/..']}, "agent_fleet_roots | select('search'"),
        ('roots not strings', {'agent_fleet_roots': [['~/src']]},
         ["agent_fleet_roots | reject('string')", "agent_fleet_roots | reject('match'", "agent_fleet_roots | select('search'"]),
        ('machine', {'agent_fleet_machine': 'my_laptop'}, 'agent_fleet_machine is string'),
        ('signer software key', {'agent_fleet_allowed_signers': [f'ssh-ed25519 {SK_KEY}']}, "reject('match', _fleet_signer_re)"),
        ('signer option', {'agent_fleet_allowed_signers': [f'no-touch-required sk-ssh-ed25519@openssh.com {SK_KEY}']},
         "reject('match', _fleet_signer_re)"),
        ('signer newline', {'agent_fleet_allowed_signers': [f'sk-ssh-ed25519@openssh.com {SK_KEY} a\nagent-fleet x']},
         "reject('match', _fleet_signer_re)"),
        ('signers string', {'agent_fleet_allowed_signers': f'sk-ssh-ed25519@openssh.com {SK_KEY}'},
         ['agent_fleet_allowed_signers is sequence', "reject('match', _fleet_signer_re)"]),
        ('enabled', {'agent_fleet_enabled': 'maybe'}, 'agent_fleet_enabled | string'),
    ]

    def guard(self, drop=None):
        task = copy.deepcopy(self.tasks[0])
        for one in ([drop] if isinstance(drop, str) else drop or []):
            hits = [c for c in task['ansible.builtin.assert']['that'] if one in c]
            self.assertEqual(len(hits), 1, (one, hits))
            task['ansible.builtin.assert']['that'].remove(hits[0])
        return task

    def test_the_guard_refuses_each_bad_setting_and_each_condition_matters(self):
        blocks = []
        for i, (case, change, condition) in enumerate(self.BAD):
            for mutant in (False, True):
                task = self.guard(condition if mutant else None)
                task['vars'] = dict(task['vars'], **{k: v for k, v in dict(self.GOOD, **change).items()})
                blocks.append({'name': f'case {i} {mutant}', 'block': [task, {'ansible.builtin.set_fact': {
                    'passed': f"{{{{ passed + ['{i} {mutant}'] }}}}"}}],
                    'rescue': [{'ansible.builtin.meta': 'clear_host_errors'}]})
        good = self.guard()
        good['vars'] = dict(good['vars'], **self.GOOD)
        blocks.append({'name': 'good', 'block': [good, {'ansible.builtin.set_fact': {'passed': "{{ passed + ['good'] }}"}}],
                       'rescue': [{'ansible.builtin.meta': 'clear_host_errors'}]})
        blocks.append({'ansible.builtin.copy': {'content': '{{ passed | to_json }}', 'dest': str(self.out / 'passed.json'),
                                                'mode': '0600'}})
        result = play(self.out, blocks, vars_={'passed': []})
        self.assertEqual(result.returncode, 0, result.stdout[-3000:] + result.stderr[-3000:])
        passed = set(json.loads((self.out / 'passed.json').read_text()))
        self.assertIn('good', passed)
        for i, (case, _, condition) in enumerate(self.BAD):
            with self.subTest(case=case):
                self.assertNotIn(f'{i} False', passed, f'{case} was not refused')
                self.assertIn(f'{i} True', passed, f'{case} still refused without {condition!r}')

    def test_links_are_refused_and_the_settings_and_signers_render(self):
        target = self.out / 'real'
        target.mkdir()
        link = self.out / 'link'
        link.symlink_to(target)
        dest = self.out / 'rendered'
        dest.mkdir()
        tasks = copy.deepcopy(self.tasks)
        names = [t.get('name', '') for t in tasks]
        stat_task, link_assert = tasks[names.index('Check agent-fleet\'s folders for symbolic links')], \
            tasks[names.index('Assert agent-fleet\'s folders are not symbolic links')]
        block = tasks[names.index('Agent-fleet files')]['block']
        written = [t for t in block if t['name'] in ("Write agent-fleet's allowed signers", "Write agent-fleet's settings")]
        for t in written:
            t['ansible.builtin.copy']['dest'] = str(dest / Path(t['ansible.builtin.copy']['dest'].split('/')[-1]))
        good = dict(self.GOOD, agent_fleet_dir=str(target), agent_fleet_roots=[str(target), '~/src'])
        refused = dict(good, agent_fleet_dir=str(link))
        steps = [tasks[0], tasks[1], stat_task, link_assert, *written]
        book = [{'name': 'links', 'block': [dict(t, vars=dict(t.get('vars', {}), **refused)) for t in steps[:4]] +
                 [{'ansible.builtin.copy': {'content': 'no', 'dest': str(self.out / 'link-passed'), 'mode': '0600'}}],
                 'rescue': [{'ansible.builtin.meta': 'clear_host_errors'}]},
                {'name': 'links mutant', 'block': [dict(t, vars=dict(t.get('vars', {}), **refused)) for t in steps[:3]] +
                 [{'ansible.builtin.copy': {'content': 'yes', 'dest': str(self.out / 'mutant-passed'), 'mode': '0600'}}],
                 'rescue': [{'ansible.builtin.meta': 'clear_host_errors'}]},
                *[dict(t, vars=dict(t.get('vars', {}), **good, agent_start_fleet_slots=2)) for t in steps]]
        result = play(self.out, book)
        self.assertEqual(result.returncode, 0, result.stdout[-3000:] + result.stderr[-3000:])
        self.assertFalse((self.out / 'link-passed').exists())
        self.assertTrue((self.out / 'mutant-passed').exists())
        settings = FLEET.load_settings(str(dest / 'settings.json'))
        self.assertEqual(settings['fleet_slots'], 2)
        self.assertEqual(settings['machine'], 'example-laptop')
        self.assertEqual(settings['spec_dir'], str(target))
        self.assertTrue(settings['roots'][1].startswith('/') and settings['roots'][1].endswith('/src'), settings['roots'])
        self.assertEqual(stat.S_IMODE((dest / 'settings.json').stat().st_mode), 0o600)
        with mock.patch.object(FLEET, 'ALLOWED_KEY_TYPES', ('sk-ssh-ed25519@openssh.com',)):
            self.assertEqual(FLEET.allowed_signers_lines(str(dest / 'allowed_signers')),
                             [f'agent-fleet namespaces="agent-fleet" sk-ssh-ed25519@openssh.com {SK_KEY} owner@example'])

    def test_the_wrapper_renders_and_passes_shellcheck(self):
        result = play(self.out, [{'ansible.builtin.template': {
            'src': str(ROOT / 'roles/claude/templates/agent-fleet.j2'), 'dest': str(self.out / 'agent-fleet'), 'mode': '0755'}}])
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        text = (self.out / 'agent-fleet').read_text()
        self.assertIn('exec "$PY" -I "$LIBEXEC/agent-fleet.py" --config "$LIBEXEC/settings.json" "$@"', text)
        if shutil.which('shellcheck'):
            check = subprocess.run(['shellcheck', '-s', 'bash', str(self.out / 'agent-fleet')], capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stdout)

    def test_the_script_runs_on_its_own_and_reports_usage(self):
        run = subprocess.run([shutil.which('python3'), '-I', str(SCRIPT), '--help'], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        for word in ('validate', 'plan', 'sign', 'verify', 'apply', 'status', 'results'):
            self.assertIn(word, run.stdout)
        for word in ('reconcile', 'accept', ' run ', ' stop '):
            self.assertNotIn(word, run.stdout)
        self.assertEqual(subprocess.run([shutil.which('python3'), '-I', str(SCRIPT)], capture_output=True).returncode, 2)


if __name__ == '__main__':
    unittest.main()
