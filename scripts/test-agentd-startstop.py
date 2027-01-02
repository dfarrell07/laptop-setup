#!/usr/bin/env python3
"""`agentd start NAME` and `agentd stop NAME` (docs/agentd.md): the rendered wrapper against a stub agent-start and a
stub agent-swarm. The guards they rely on are tested where they live (test-agent-swarm.py `ensure NAME`,
test-agent-start.py `stop --if-no-typing`). Each guard here is also mutated to prove its test fails without it."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('test_agentd', ROOT / 'scripts/test-agentd.py')
AGENTD = importlib.util.module_from_spec(spec)
spec.loader.exec_module(AGENTD)

SESSION = 'claude-personal-other-chief'
# logs every call; status knows only $KNOWN, stop answers with $STOP_RC
STUB_START = '''#!/bin/bash
if [ "$1" = stop ] && [ "$2" = --if-no-typing ]; then [ "$#" = 6 ] || exit 2; fi
printf 'start %s\\n' "$*" >> "$LOG"
case $1 in
status) [ "$2" = "$KNOWN" ] || { echo "agent-start: no session $2" >&2; exit 1; } ;;
stop) [ "${STOP_RC:-0}" = 0 ] || { echo "agent-start: refused" >&2; exit "$STOP_RC"; } ;;
esac
'''
STUB_SWARM = '''#!/bin/bash
printf 'swarm %s\\n' "$*" >> "$LOG"
[ -z "$SWARM_JSON" ] || printf '%s\\n' "$SWARM_JSON"
exit "${SWARM_RC:-0}"
'''


DIR = '/src/my other'
STOP = f'start stop --if-no-typing --if-swarm claude/personal {DIR} {SESSION}'


def plan(state, session=SESSION, dir=DIR, rows=1):
    row = {'name': 'chief', 'session': session, 'state': state, 'why': '', 'pair': 'claude/personal', 'dir': dir}
    return json.dumps({'agents': [row] * rows})


class StartStopByName(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name).resolve()
        common = {'agentd_home': str(cls.out / '.claude-manager'), 'agentd_dir': str(cls.out / 'manager'),
                  'agentd_roots': [str(cls.out / 'src')], 'agentd_terminal': 'auto', 'dotfiles_github_user': 'someone',
                  'claude_personal2_instance_enabled': False}
        result = AGENTD.play(cls.out, [{'ansible.builtin.template': {
            'src': str(AGENTD.TEMPLATES / 'agentd.j2'), 'dest': str(cls.out / 'agentd'), 'mode': '0755'}}], common)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        cls.script = (cls.out / 'agentd').read_text()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(dir=self.out))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.bin = self.home / '.local/bin'
        self.bin.mkdir(parents=True)
        AGENTD.executable(self.bin / 'agent-start', STUB_START)
        AGENTD.executable(self.bin / 'agent-swarm', STUB_SWARM)
        self.log = self.home / 'calls'

    def agentd(self, *args, mutate=None, **env):
        text = self.script
        if mutate:
            old, new = mutate
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        path = self.home / 'agentd'
        AGENTD.executable(path, text)
        self.log.write_text('')
        full = dict({'HOME': str(self.home), 'PATH': '/usr/local/bin:/usr/bin:/bin', 'LOG': str(self.log)}, **env)
        return subprocess.run(['/bin/bash', str(path), *args], env=full, capture_output=True, text=True, timeout=60,
                              cwd=self.home)

    def calls(self):
        return self.log.read_text().splitlines()

    def test_start_name_is_ensure_name_and_nothing_else(self):
        result = self.agentd('start', 'chief')
        self.assertEqual((result.returncode, self.calls()), (0, ['swarm ensure chief']), result.stderr)
        # the refusals and the exit code are agent-swarm's
        self.assertEqual(self.agentd('start', 'chief', SWARM_RC='1').returncode, 1)
        for extra in (['chief', '--plan'], ['chief', 'other']):
            result = self.agentd('start', *extra)
            self.assertEqual((result.returncode, self.calls()), (2, []), result.stdout)
            self.assertIn('usage: agentd start NAME', result.stderr)

    def test_start_with_options_is_still_the_manager_only_start(self):
        for args in ([], ['--kind', 'interactive']):
            result = self.agentd('start', *args)
            self.assertEqual((result.returncode, self.calls()), (1, []), result.stdout)
            self.assertIn('refused', result.stderr)

    def test_without_agent_swarm_no_name_is_in_a_spec(self):
        (self.bin / 'agent-swarm').unlink()
        result = self.agentd('start', 'chief')
        self.assertEqual((result.returncode, self.calls()), (1, []))
        self.assertIn('agent-swarm is not installed', result.stderr)
        result = self.agentd('stop', 'chief', STOP_RC='1')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls()[-1], 'start stop chief')  # agent-start's own refusal

    def test_a_session_of_that_name_is_stopped_as_before(self):
        result = self.agentd('stop', 'claude-personal-proj-t1', KNOWN='claude-personal-proj-t1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ['start status claude-personal-proj-t1', 'start stop claude-personal-proj-t1'])

    def test_stop_name_stops_that_agents_session_unless_typed_in(self):
        result = self.agentd('stop', 'chief', SWARM_JSON=plan('running'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ['start status chief', 'swarm ensure chief --plan --json',
                                        STOP])
        self.assertIn('may start it again', result.stdout)
        # typed in: agent-start refuses, and nothing is said about a later start
        result = self.agentd('stop', 'chief', SWARM_JSON=plan('running'), STOP_RC='1')
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        # a dead one is stopped too
        self.assertEqual(self.agentd('stop', 'chief', SWARM_JSON=plan('dead')).returncode, 0)
        self.assertEqual(self.calls()[-1], STOP)
        # An unquoted directory splits into two operands and the launcher rejects the extra one.
        result = self.agentd('stop', 'chief', SWARM_JSON=plan('running'),
                             mutate=('--if-swarm "$pair" "$dir"', '--if-swarm "$pair" $dir'))
        self.assertEqual(result.returncode, 2)
        # mutant: the typing guard not asked for
        self.agentd('stop', 'chief', SWARM_JSON=plan('running'),
                    mutate=('stop --if-no-typing --if-swarm', 'stop --if-swarm'))
        self.assertEqual(self.calls()[-1], STOP.replace(' --if-no-typing', ''))

    def test_stop_name_leaves_a_session_the_swarm_did_not_start_and_a_missing_one(self):
        for state, why in (('blocked', 'the swarm did not start'), ('missing', 'is not running')):
            with self.subTest(state=state):
                result = self.agentd('stop', 'chief', SWARM_JSON=plan(state), SWARM_RC='1')
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(why, result.stderr)
                self.assertEqual([c for c in self.calls() if c.startswith('start stop')], [])
        self.agentd('stop', 'chief', SWARM_JSON=plan('blocked'), mutate=('	blocked) die', '	blocked) : ;; unused) die'))
        self.assertIn(STOP, self.calls())

    def test_only_the_named_agent_is_ever_stopped(self):
        # `ensure --plan --plan` would plan every agent, and the first one would be stopped unnamed
        for word in ('--plan', '--json', '-h'):
            with self.subTest(word=word):
                result = self.agentd('stop', word, SWARM_JSON=plan('running'), STOP_RC='1')
                self.assertEqual((result.returncode, self.calls()), (1, [f'start stop {word}']), result.stdout)
        answer = dict(SWARM_JSON=plan('running'), STOP_RC='1')
        self.agentd('stop', 'nobody', **answer)
        self.assertEqual(self.calls()[-1], 'start stop nobody')
        # mutants: the option word let through, and the answer's name not compared
        self.agentd('stop', '--plan', mutate=('case $1 in -*)', 'case $1 in -none-*)'), SWARM_JSON=plan('running'))
        self.assertIn('swarm ensure --plan --plan --json', self.calls())
        self.agentd('stop', 'nobody', mutate=('if agent["name"] != sys.argv[1]:', 'if False:'), SWARM_JSON=plan('running'))
        self.assertEqual(self.calls()[-1], STOP)

    def test_a_plan_that_is_not_one_clean_answer_stops_nothing(self):
        cases = [(plan('running'), '1'), (plan('dead'), '1'), (plan('gave-up'), '0'), (plan('running', rows=2), '0'),
                 (plan('running', session='claude-personal-oth\0er'), '0'), (plan('running', session='-x'), '0'),
                 (plan('running', dir='/src/a\nb'), '0')]
        for answer, code in cases:
            with self.subTest(answer=answer, code=code):
                result = self.agentd('stop', 'chief', SWARM_JSON=answer, SWARM_RC=code, STOP_RC='1')
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual([c for c in self.calls() if '--if-' in c], [])

    def test_an_unknown_name_gets_agent_starts_refusal(self):
        for answer in ('{"agents": []}', '', 'not json'):
            with self.subTest(answer=answer):
                result = self.agentd('stop', 'nobody', SWARM_JSON=answer, SWARM_RC='1', STOP_RC='1')
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.calls()[-1], 'start stop nobody')
                self.assertNotIn('Traceback', result.stderr)


if __name__ == '__main__':
    unittest.main()
