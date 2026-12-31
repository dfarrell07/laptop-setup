#!/usr/bin/env python3
"""scripts/fleet-agents.py (make fleet-agents, fleet-ensure-on, fleet-ensure-off): restage a swarm choice, and the ensure switch.
A temporary home, a fake `agent-swarm` and a fake `make` that log their arguments; no key, no touch, no network."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('fleet_agents', ROOT / 'scripts/fleet-agents.py')
fa = importlib.util.module_from_spec(_spec)
sys.modules['fleet_agents'] = fa
_spec.loader.exec_module(fa)
REAL_TIMER_ACTIVE = fa.timer_active

DIGEST = 'ab' * 32
# validate: ok unless the spec file says "bad"; ensure --plan --json: prints $FAKE_PLAN (a json line), exit $FAKE_PLAN_EXIT
SWARM = '''#!/bin/sh
echo "agent-swarm $*" >> "$FLEET_LOG"
[ -n "$AGENT_START_DEPTH" ] && echo "depth was set" >> "$FLEET_LOG"
case "$1" in
  validate)
    spec="$3"
    if grep -q bad "$spec/swarm.yml"; then echo "error: bad spec"; exit 1; fi
    echo "ok machine=${FAKE_MACHINE:-macos} digest=%s"; exit 0;;
  status)
    [ -n "$FAKE_STATUS" ] && { echo "${FAKE_STATUS}"; exit 0; }
    echo '{"applied": "%s", "verified": true}'; exit 0;;
  ensure)
    prev=; for a in "$@"; do
      if [ "$prev" = --expect-applied ] && [ "$a" != "${FAKE_APPLIED:-%s}" ]; then echo '{"result": "unverified", "agents": []}'; exit 1; fi
      prev=$a; done
    if [ -f "$FLEET_LOG.applied" ] && [ -n "$FAKE_HANG" ]; then touch "$FLEET_LOG.hung"; exec sleep 30; fi
    if [ -f "$FLEET_LOG.applied" ] && [ -n "$FAKE_PLAN_AFTER" ]; then echo "${FAKE_PLAN_AFTER}"; exit ${FAKE_PLAN_EXIT:-0}; fi
    [ -n "$FAKE_PLAN_ERR" ] && echo "$FAKE_PLAN_ERR" >&2
    echo "${FAKE_PLAN}"; exit ${FAKE_PLAN_EXIT:-0};;
esac
exit 0
''' % (DIGEST, DIGEST, DIGEST)
# the nth `make apply`: FAKE_STOP_n=SIGNAL sends that signal to the python process that started it and then hangs (FAKE_ORPHAN: with a
# child that ignores the signals and writes to the log a second later); FAKE_MAKE_EXIT_2 is the exit status of the second apply
MAKE = '''#!/bin/sh
echo "make $*" >> "$FLEET_LOG"
touch "$FLEET_LOG.applied"
[ -n "$FAKE_MAKE_STDIN" ] && cat > "$FLEET_LOG.stdin"
n=$(cat "$FLEET_LOG.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$FLEET_LOG.n"
eval "stop=\\${FAKE_STOP_$n:-}"
if [ -n "$stop" ]; then
  if [ -n "$FAKE_ORPHAN" ]; then
    ( trap '' TERM HUP INT; touch "$FLEET_LOG.ready$n"; sleep ${FAKE_ORPHAN_SLEEP:-1}; echo "late write of apply $n" >> "$FLEET_LOG" ) &
    i=0; while [ ! -e "$FLEET_LOG.ready$n" ] && [ $i -lt 200 ]; do sleep 0.1; i=$((i+1)); done
  fi
  kill -$stop $PPID
  sleep 30
fi
[ "$n" = 2 ] && [ -n "$FAKE_MAKE_EXIT_2" ] && exit $FAKE_MAKE_EXIT_2
exit ${FAKE_MAKE_EXIT:-0}
'''
PLAN_OK = json.dumps({'result': 'ok', 'spec': 1, 'running': 0, 'missing': 1, 'start_possible': True,
                      'agents': [{'name': 'mon', 'state': 'missing'}]})
PLAN_ON = json.dumps({**json.loads(PLAN_OK), 'enabled': True, 'start_possible': True})  # what a plan after `ensure on` must say


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='fleet-agents-test.')).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        timer = mock.patch.object(fa, 'timer_active', return_value=True)  # no service manager in a test
        timer.start()
        self.addCleanup(timer.stop)
        self.home = self.tmp / 'home'
        self.root = self.tmp / 'repo'
        self.root.mkdir()
        self.config = self.root / 'config.yml'
        self.config.write_text('profile: work\n')
        self.git_repo()
        bin_dir = self.home / '.local/bin'
        bin_dir.mkdir(parents=True)
        (bin_dir / 'agent-swarm').write_text(SWARM)
        (bin_dir / 'agent-swarm').chmod(0o755)
        (self.tmp / 'make').write_text(MAKE)
        (self.tmp / 'make').chmod(0o755)
        self.log = self.tmp / 'log'
        self.staging = self.home / '.local/state/fleet-staging'
        (self.staging / 'swarm/prompts').mkdir(parents=True)
        (self.staging / 'swarm/swarm.yml').write_text('old: spec\n')
        self.choices = self.staging / 'swarm-choices'
        self.choice('none', 'agents: []\n')
        self.choice('monitor', 'agents: [monitor]\n', {'prompts/m.md': 'monitor prompt\n'})
        self.choice('broken', 'bad spec\n')
        patch = mock.patch.dict(os.environ, {'FLEET_LOG': str(self.log), 'AGENT_START_DEPTH': '2'})
        patch.start()
        self.addCleanup(patch.stop)
        more = mock.patch.object(fa, 'CHOICES', fa.CHOICES + ('broken', 'linked'))
        more.start()
        self.addCleanup(more.stop)
        self.out = []

    def git(self, *argv, cwd=None):
        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', '-c', 'user.name=t',
                        '-c', 'user.email=t@example.invalid', *argv], cwd=cwd or self.root, check=True, capture_output=True,
                       env={**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null'})

    def git_repo(self):
        """A clean checkout with an upstream: config.yml is ignored, as in the real one."""
        remote = self.tmp / 'remote.git'
        self.git('init', '-q', '--bare', str(remote), cwd=self.tmp)
        self.git('init', '-q', '-b', 'main')
        (self.root / '.gitignore').write_text('config.yml\n')
        self.git('add', '.gitignore')
        self.git('commit', '-q', '-m', 'first')
        self.git('remote', 'add', 'origin', str(remote))
        self.git('push', '-q', '-u', 'origin', 'main')

    def choice(self, name, spec, files=None):
        folder = self.choices / name
        (folder / 'prompts').mkdir(parents=True)
        (folder / 'swarm.yml').write_text(spec)
        for rel, text in (files or {}).items():
            (folder / rel).write_text(text)

    def logged(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def agents(self, choice, machine=''):
        args = mock.Mock(choice=choice, machine=machine)
        return fa.agents(args, out=self.out.append, home=self.home)

    def ensure(self, state, plan=PLAN_OK, plan_exit=0, make_exit=0, after=None):
        env = {'FAKE_PLAN': plan, 'FAKE_PLAN_EXIT': str(plan_exit), 'FAKE_MAKE_EXIT': str(make_exit),
               'FAKE_PLAN_AFTER': (PLAN_ON if plan == PLAN_OK else plan) if after is None else after}
        with mock.patch.dict(os.environ, env):
            return fa.ensure(mock.Mock(state=state), out=self.out.append, home=self.home, root=self.root,
                             make=str(self.tmp / 'make'))

    @contextlib.contextmanager
    def raises_unedited(self, state):
        """A config.yml that cannot be edited: `on` refuses; `off` stops the timer all the same, then fails and says so."""
        with mock.patch.object(fa, 'stop_timer', return_value=True) as stopped, \
                self.assertRaises(fa.Refusal if state == 'on' else fa.StepFailed) as caught:
            yield caught
        self.assertEqual(stopped.call_count, 0 if state == 'on' else 1)
        self.assertEqual('config.yml not changed' in str(caught.exception), state == 'off')


class AgentsTests(Case):
    def test_install_required(self):
        (self.home / '.local/bin/agent-swarm').unlink()
        with self.assertRaisesRegex(fa.Refusal, 'CHUNK=agents_swarm'):
            fa.swarm_tool(self.home)

    def test_validate_copy_once_and_show_warnings(self):
        result = subprocess.CompletedProcess([], 0, 'ok machine=macos digest=' + DIGEST, 'warning: nothing starts a scheduled agent yet')
        with mock.patch.object(subprocess, 'run', return_value=result) as run, mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.agents('monitor')
            self.assertEqual(run.call_count, 1)
            self.assertIn('nothing starts', err.getvalue())


    def test_a_valid_choice_replaces_the_staged_spec_and_prints_the_digest(self):
        self.assertEqual(self.agents('monitor', 'macos'), 0)
        staged = self.staging / 'swarm'
        self.assertEqual((staged / 'swarm.yml').read_text(), 'agents: [monitor]\n')
        self.assertEqual((staged / 'prompts/m.md').read_text(), 'monitor prompt\n')
        self.assertIn(DIGEST, self.out[0])
        self.assertIn('make fleet-sign', self.out[1])
        self.assertEqual(sorted(p.name for p in self.staging.iterdir()), ['swarm', 'swarm-choices'])
        self.assertNotIn('depth was set', self.logged())  # validate runs without AGENT_START_DEPTH

    def test_the_next_step_for_none_is_ensure_off_and_for_a_choice_with_agents_is_ensure_on(self):
        self.assertEqual(self.agents('none', 'macos'), 0)
        self.assertIn('make fleet-ensure-off', self.out[1])
        self.assertNotIn('then make fleet-ensure-on', self.out[1])
        self.out.clear()
        self.assertEqual(self.agents('monitor', 'macos'), 0)
        self.assertIn('then make fleet-ensure-on', self.out[1])
        self.assertNotIn('fleet-ensure-off', self.out[1])

    def test_a_choice_that_does_not_validate_is_refused_and_staging_is_untouched(self):
        with self.assertRaises(fa.Refusal) as caught:
            self.agents('broken')
        self.assertIn('bad spec', str(caught.exception))
        self.assertEqual((self.staging / 'swarm/swarm.yml').read_text(), 'old: spec\n')

    def test_a_choice_for_another_machine_is_refused(self):
        with mock.patch.dict(os.environ, {'FAKE_MACHINE': 'thinkpad'}), self.assertRaises(fa.Refusal) as caught:
            self.agents('none', 'macos')
        self.assertIn('not macos', str(caught.exception))
        self.assertEqual((self.staging / 'swarm/swarm.yml').read_text(), 'old: spec\n')

    def test_a_missing_choice_a_bad_name_and_a_linked_folder_are_refused(self):
        for name in ('nothing', '../x', 'A B'):
            with self.assertRaises(fa.Refusal):
                self.agents(name)
        (self.choices / 'linked').symlink_to(self.choices / 'none')
        with self.assertRaises(fa.Refusal):
            self.agents('linked')

    def test_the_copy_is_what_gets_validated_and_a_cut_swap_is_recovered(self):
        seen = []
        real = fa.validate_choice

        def spy(home, folder, machine):
            seen.append(Path(folder).name)
            return real(home, folder, machine)
        with mock.patch.object(fa, 'validate_choice', spy):
            self.agents('monitor')
        self.assertTrue(seen[-1].startswith('swarm.new.'), seen)  # the staged copy, not the choice folder
        # a swap cut between its two renames: swarm/ is gone, the old spec sits in swarm.old.N
        staged = self.staging / 'swarm'
        staged.rename(self.staging / 'swarm.old.1')
        (self.staging / 'swarm.new.zzz').mkdir()
        self.agents('none')
        self.assertEqual((staged / 'swarm.yml').read_text(), 'agents: []\n')
        self.assertEqual(sorted(p.name for p in self.staging.iterdir()), ['swarm', 'swarm-choices'])

    def test_a_link_at_swarm_is_replaced_not_followed(self):
        other = self.tmp / 'other'
        other.mkdir()
        (other / 'keep').write_text('x')
        shutil.rmtree(self.staging / 'swarm')
        (self.staging / 'swarm').symlink_to(other)
        self.agents('none')
        self.assertFalse((self.staging / 'swarm').is_symlink())
        self.assertEqual((other / 'keep').read_text(), 'x')

    def test_a_link_inside_a_choice_is_refused(self):
        (self.choices / 'monitor/prompts/evil.md').symlink_to('/etc/passwd')
        with self.assertRaises(fa.Refusal):
            self.agents('monitor')
        self.assertEqual((self.staging / 'swarm/swarm.yml').read_text(), 'old: spec\n')


class EnsureTests(Case):
    def test_unreadable_config_preserves_off_fallback(self):
        for data in (b'profile: \xff', b'expires: 2026-13-45', b'x: !!timestamp hello', b'x: &a [*a]'):
            self.config.write_bytes(data)
            for state in ('on', 'off'):
                with self.subTest(data=data, state=state), self.raises_unedited(state):
                    self.ensure(state)
                self.assertEqual(self.config.read_bytes(), data)
        self.assertFalse(any(line.startswith('make ') for line in self.logged()))

    def test_emergency_off_survives_timeout_and_bad_bytes(self):
        self.config.write_bytes(b'#\xff')
        with mock.patch.object(fa, 'checkout_state', side_effect=subprocess.TimeoutExpired('git', 1)), \
                mock.patch.object(fa, 'settings_off') as settings, mock.patch.object(fa, 'stop_timer') as timer:
            with self.assertRaisesRegex(fa.StepFailed, 'config.yml'):
                self.ensure('off')
            settings.assert_called_once()
            timer.assert_called_once()

    def test_plan_requires_handover(self):
        plan = dict(json.loads(PLAN_OK), agents=[dict(name='a', state='running', why='runs an older definition than the applied one')],
                    dropped=[dict(name='old', session='former')])
        with self.assertRaises(fa.Refusal) as error:
            self.ensure('on', json.dumps(plan))
        for command in ('agentd stop a', 'agent-start stop former'):
            self.assertIn(command, str(error.exception))


    def test_on_needs_a_clean_plan_writes_one_line_applies_and_shows_the_plan(self):
        self.assertEqual(self.ensure('on'), 0)
        self.assertEqual(self.config.read_text(), 'profile: work\nagent_swarm_ensure_enabled: true\n')
        lines = self.logged()
        self.assertIn('make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1', lines)
        self.assertEqual(lines[-1], f'agent-swarm ensure --plan --json --expect-applied {DIGEST}')

    def test_on_twice_keeps_one_line(self):
        self.ensure('on')
        self.ensure('on')
        self.assertEqual(self.config.read_text().count('agent_swarm_ensure_enabled'), 1)

    def test_on_is_refused_without_a_clean_plan_and_changes_nothing(self):
        cases = [(json.dumps({'result': 'unverified', 'agents': []}), 1),
                 (json.dumps({'result': 'ok', 'agents': []}), 0),  # no standing agent
                 (json.dumps({'result': 'ok', 'start_possible': True, 'agents': [{'name': 'a', 'state': 'blocked'}]}), 0),
                 (json.dumps({'result': 'ok', 'start_possible': True, 'agents': [{'name': 'a', 'state': 'missing'}]}), 1),  # exit 1 whatever it says
                 (json.dumps({'result': 'ok', 'start_possible': True, 'agents': [{'name': 'a', 'state': 'missing'}, {'name': 'b', 'state': 'new'}]}), 0),
                 ('not json', 0)]
        for plan, code in cases:
            with self.assertRaises(fa.Refusal, msg=plan):
                self.ensure('on', plan, code)
        self.assertEqual(self.config.read_text(), 'profile: work\n')
        self.assertFalse([l for l in self.logged() if l.startswith('make')])

    def test_on_fails_and_takes_the_line_back_when_the_timer_is_not_running(self):
        with mock.patch.object(fa, 'timer_active', return_value=False), self.assertRaises(fa.StepFailed) as caught:
            self.ensure('on')
        self.assertIn('the ensure timer is not running', str(caught.exception))
        self.assertEqual(self.config.read_text(), 'profile: work\n')

    def test_the_timer_is_asked_for_by_the_name_of_each_system(self):
        calls = []

        def fake(argv, **_kwargs):
            calls.append(' '.join(argv))
            return fa.subprocess.CompletedProcess(argv, 0)
        plist = self.home / '.local/share/laptop-setup/launchd/com.x.claude-agent-swarm-ensure.plist'
        with mock.patch.object(fa.subprocess, 'run', fake):
            with mock.patch.object(fa.sys, 'platform', 'linux'):
                self.assertTrue(REAL_TIMER_ACTIVE(self.home))
            with mock.patch.object(fa.sys, 'platform', 'darwin'):
                self.assertFalse(REAL_TIMER_ACTIVE(self.home))  # no LaunchAgent at all
                plist.parent.mkdir(parents=True)
                plist.write_text('x')
                self.assertTrue(REAL_TIMER_ACTIVE(self.home))
        self.assertEqual(calls, ['systemctl --user is-active agent-swarm-ensure.timer',
                                 'launchctl print gui/%d/com.x.claude-agent-swarm-ensure' % os.getuid()])

    def test_off_sets_the_line_to_false_and_applies_without_a_plan_check(self):
        self.config.write_text('profile: work\nagent_swarm_ensure_enabled: true\n')
        self.assertEqual(self.ensure('off', 'not json', 1), 0)
        self.assertEqual(self.config.read_text(), 'profile: work\nagent_swarm_ensure_enabled: false\n')
        self.assertIn('make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1', self.logged())

    def test_the_key_may_be_quoted_keep_its_comment_and_its_line_endings(self):
        cases = [('"agent_swarm_ensure_enabled": true\n', '"agent_swarm_ensure_enabled": false\n'),
                 ("'agent_swarm_ensure_enabled':   true   # note\n", "'agent_swarm_ensure_enabled': false   # note\n"),
                 ('a: 1\r\nagent_swarm_ensure_enabled: true\r\nb: 2\r\n', 'a: 1\r\nagent_swarm_ensure_enabled: false\r\nb: 2\r\n')]
        for before, after in cases:
            with open(self.config, 'w', newline='') as handle:
                handle.write(before)
            self.assertEqual(self.ensure('off'), 0)
            with open(self.config, newline='') as handle:
                self.assertEqual(handle.read(), after)
        with open(self.config, 'w', newline='') as handle:
            handle.write('agent_swarm_ensure_enabled: true\n"agent_swarm_ensure_enabled": true\n')
        with self.raises_unedited('off'):
            self.ensure('off')

    def test_on_is_refused_while_the_account_of_an_agent_to_start_is_signed_out(self):
        rows = [{'name': 'mon', 'state': 'missing', 'pair': 'claude/personal'}, {'name': 'up', 'state': 'running', 'pair': 'codex/personal'}]
        plan = json.dumps({**json.loads(PLAN_OK), 'agents': rows})
        tool = self.home / '.local/bin/logins'

        def answer(text):
            tool.write_text("#!/bin/sh\n[ \"$*\" = --json ] || exit 9\ncat <<'E'\n%s\nE\nexit 1\n" % text)
            tool.chmod(0o755)

        def states(**logins):
            answer(json.dumps({'logins': [{'name': name, 'state': state} for name, state in logins.items()]}))
        before = self.config.read_text()
        states(claude='missing')
        with self.assertRaises(fa.Refusal) as caught:
            self.ensure('on', plan=plan)
        self.assertIn('relogin claude)', str(caught.exception))
        self.assertEqual(self.config.read_text(), before)
        self.assertFalse(any(line.startswith('make') for line in self.logged()))
        after = json.dumps({**json.loads(PLAN_ON), 'agents': rows})
        states(claude='expiring', **{'codex-personal': 'missing'})  # still good, and an agent that already runs
        self.assertEqual(self.ensure('on', plan=plan, after=after), 0)
        for odd in ('not json', '[]', '{"logins": [3]}'):  # no verdict refuses nothing
            answer(odd)
            self.assertEqual(self.ensure('on', plan=plan, after=after), 0, odd)

    def test_every_pair_an_agent_can_have_names_a_login_of_the_catalog(self):
        swarm = (ROOT / 'roles/claude/files/agent-swarm.py').read_text()
        pairs = re.findall(r"'([a-z]+/[a-z0-9]+)'", re.search(r'^KNOWN_PAIRS = \((.*?)\)', swarm, re.M | re.S).group(1))
        self.assertGreater(len(pairs), 5)
        self.assertEqual(sorted(fa.LOGIN_OF_PAIR), sorted(pairs))
        known = re.findall(r'^  - name: (\S+)$', (ROOT / 'group_vars/all/logins.yml').read_text(), re.M)
        self.assertEqual(set(fa.LOGIN_OF_PAIR.values()) - set(known), set())

    def test_a_disabled_plan_is_clean_a_strange_shape_and_a_failing_after_plan_are_not(self):
        disabled = json.dumps({'result': 'disabled', 'spec': 1, 'start_possible': True, 'agents': [{'name': 'a', 'state': 'missing'}]})
        self.assertEqual(self.ensure('on', disabled, after=PLAN_ON), 0)
        for plan in ('[]', json.dumps({'result': 'ok', 'agents': [{}]}), json.dumps({'result': 'ok', 'agents': 3})):
            with self.assertRaises(fa.Refusal, msg=plan):
                self.ensure('on', plan)
        calls = []
        real = fa.subprocess.run

        def run(argv, *a, **k):
            if 'ensure' in argv and '--json' in argv:
                calls.append(argv)
                if len(calls) > 1:  # the plan after the apply
                    return mock.Mock(returncode=1, stdout='', stderr='boom')
            return real(argv, *a, **k)
        with mock.patch.object(fa.subprocess, 'run', run), self.assertRaises(fa.StepFailed):
            self.ensure('on')

    def test_the_plan_after_the_apply_must_show_ensure_on_and_able_to_start(self):
        pre = json.dumps({'result': 'disabled', 'spec': 1, 'start_possible': True, 'agents': [{'name': 'a', 'state': 'missing'}]})
        still_off = json.dumps({'result': 'disabled', 'spec': 1, 'start_possible': True, 'agents': [{'name': 'a', 'state': 'missing'}]})
        no_agents = json.dumps({'result': 'ok', 'spec': 1, 'agents': [], 'enabled': True, 'start_possible': True})
        for after, why in ((still_off, 'not ok'), (no_agents, 'no standing agent'),
                           (json.dumps({**json.loads(PLAN_OK), 'enabled': False}), 'enabled is False'),
                           (json.dumps({**json.loads(PLAN_OK), 'enabled': True, 'start_possible': False}), 'start_possible is False')):
            self.out.clear()
            Path(str(self.log) + '.applied').unlink(missing_ok=True)
            with self.assertRaises(fa.StepFailed, msg=after) as caught:
                self.ensure('on', pre, after=after)
            self.assertIn(why, str(caught.exception))
            self.assertIn('so the timer follows the switch put back', str(caught.exception))
            self.assertEqual(self.config.read_text(), 'profile: work\n', 'the switch is taken back')
            self.assertEqual([l for l in self.logged() if l.startswith('make apply')].count('make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1'), 2)
            Path(self.log).unlink()
        self.out.clear()
        Path(str(self.log) + '.applied').unlink(missing_ok=True)
        good = json.dumps({**json.loads(PLAN_OK), 'enabled': True, 'start_possible': True})
        self.assertEqual(self.ensure('on', pre, after=good), 0)
        self.assertIn('the ensure timer starts missing standing agents', self.out[-1])

    def test_a_plan_after_the_apply_without_the_start_fields_is_not_a_pass(self):
        for dropped in ('enabled', 'start_possible'):
            plan = {**json.loads(PLAN_ON)}
            del plan[dropped]
            Path(str(self.log) + '.applied').unlink(missing_ok=True)
            with self.assertRaises(fa.StepFailed, msg=dropped) as caught:
                self.ensure('on', PLAN_OK, after=json.dumps(plan))
            self.assertIn(f'{dropped} is None', str(caught.exception))
            self.assertEqual(self.config.read_text(), 'profile: work\n')

    def test_the_plan_after_the_apply_is_pinned_to_the_spec_applied_before(self):
        self.assertEqual(self.ensure('on'), 0)
        self.assertIn(f'agent-swarm ensure --plan --json --expect-applied {DIGEST}', self.logged())
        self.assertIn(f'applied spec {DIGEST[:12]}', ' '.join(self.out))
        self.assertIn('mon missing', self.out[-2])  # the plan that was checked is the one shown
        self.out.clear()
        Path(str(self.log) + '.applied').unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {'FAKE_APPLIED': 'cd' * 32}), self.assertRaises(fa.StepFailed) as caught:
            self.ensure('on')  # the applied spec changed between the check and the apply
        self.assertIn('unverified', str(caught.exception))

    def test_a_failing_plan_after_the_apply_puts_the_switch_back_and_applies_again(self):
        with self.assertRaises(fa.StepFailed) as caught:
            self.ensure('on', PLAN_OK, after=json.dumps({**json.loads(PLAN_ON), 'start_possible': False}))
        self.assertIn('put back', str(caught.exception))
        self.assertEqual(self.config.read_text(), 'profile: work\n')
        applies = [l for l in self.logged() if l.startswith('make apply')]
        self.assertEqual(len(applies), 2, applies)  # the second apply is what takes the timer back off
        # a switch that was already on is not this run's to take back
        self.config.write_text('agent_swarm_ensure_enabled: true\n')
        Path(self.log).unlink()
        Path(str(self.log) + '.applied').unlink(missing_ok=True)
        with self.assertRaises(fa.StepFailed) as caught:
            self.ensure('on', PLAN_OK, after=json.dumps({**json.loads(PLAN_ON), 'start_possible': False}))
        self.assertIn('already on', str(caught.exception))
        self.assertEqual(self.config.read_text(), 'agent_swarm_ensure_enabled: true\n')

    def test_an_agent_that_cannot_start_is_named_before_any_edit(self):
        # with the switch off the plan has start_possible false for every spec: the row alone tells
        for state, why in (('missing', 'cannot start: agent lost: dir /x does not exist'),
                           ('running', 'cannot start again: started 3 times in the last day: fix the cause')):
            plan = json.dumps({'result': 'disabled', 'spec': 2, 'start_possible': False, 'agents': [
                {'name': 'mon', 'state': 'running', 'why': ''}, {'name': 'lost', 'state': state, 'why': why}]})
            with self.assertRaises(fa.Refusal) as caught:
                self.ensure('on', plan)
            self.assertEqual(str(caught.exception), f'lost {why}: config.yml is not changed')
            self.assertEqual(self.config.read_text(), 'profile: work\n')
            self.assertFalse([l for l in self.logged() if l.startswith('make')])
        # another note on a row (an account that is asked later) is no reason to refuse
        waits = {'agents': [{'name': 'mon', 'state': 'missing', 'why': 'logged out: asked again in 9 min'}]}
        self.assertEqual(self.ensure('on', json.dumps({**json.loads(PLAN_ON), **waits})), 0)

    def test_every_session_in_the_way_is_named_at_once(self):
        """agent-swarm exits 1 for a blocked agent: the refusal said to apply a signed spec, which was applied, and named no session."""
        plan = json.dumps({'result': 'failed', 'spec': 3, 'start_possible': False, 'agents': [
            {'name': 'a', 'state': 'blocked', 'session': 's-a', 'why': 'a session of that name that the swarm did not start is there: left alone'},
            {'name': 'b', 'state': 'missing', 'why': 'cannot start: s-b has the title of B'},
            {'name': 'c', 'state': 'missing', 'why': 'cannot start: s-c has the title of C'}]})
        with self.assertRaises(fa.Refusal) as caught:
            self.ensure('on', plan, 1)
        for part in ('a is blocked (s-a): ', 'b cannot start: s-b', 'c cannot start: s-c', 'config.yml is not changed'):
            self.assertIn(part, str(caught.exception))
        self.assertNotIn('apply a signed spec', str(caught.exception))

    def test_a_plan_without_start_possible_is_refused_before_any_edit_and_says_what_it_waits_for(self):
        plan = {**json.loads(PLAN_OK)}
        del plan['start_possible']
        with self.assertRaises(fa.Refusal) as caught:
            self.ensure('on', json.dumps(plan))
        self.assertIn('cannot succeed until', str(caught.exception))
        self.assertIn('config.yml is not changed', str(caught.exception))
        self.assertEqual(self.config.read_text(), 'profile: work\n')
        self.assertFalse([l for l in self.logged() if l.startswith('make')])  # the timer is never turned on, not even briefly

    def test_a_plan_that_cannot_be_read_after_the_apply_takes_the_switch_and_the_timer_back(self):
        real = fa.plan_is_clean
        for error in (subprocess.TimeoutExpired('agent-swarm', 120), FileNotFoundError('agent-swarm'), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                self.config.write_text('profile: work\n')
                self.log.unlink(missing_ok=True)
                Path(str(self.log) + '.applied').unlink(missing_ok=True)

                def plan(*args, _calls=[0], **kwargs):
                    _calls[0] += 1
                    if kwargs.get('on'):
                        raise error
                    return real(*args, **kwargs)
                with mock.patch.object(fa, 'plan_is_clean', plan), self.assertRaises(fa.StepFailed) as caught:
                    self.ensure('on')
                self.assertIn('stopped' if isinstance(error, KeyboardInterrupt) else 'could not be read', str(caught.exception))
                self.assertIn('put back', str(caught.exception))
                self.assertEqual(self.config.read_text(), 'profile: work\n')
                self.assertEqual(len([l for l in self.logged() if l.startswith('make apply')]), 2)
        # the second apply failing too: the owner is told the way out
        self.config.write_text('profile: work\n')
        Path(str(self.log) + '.n').unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {'FAKE_MAKE_EXIT_2': '1'}), \
                mock.patch.object(fa, 'plan_is_clean', side_effect=[(True, 'ok'), subprocess.TimeoutExpired('x', 1)]), \
                mock.patch.object(fa, 'applied_digest', return_value=DIGEST), mock.patch.object(fa, 'checkout_state'), \
                self.assertRaises(fa.StepFailed) as caught:
            fa.ensure(mock.Mock(state='on'), out=self.out.append, home=self.home, root=self.root, make=str(self.tmp / 'make'))
        self.assertIn('make fleet-ensure-off', str(caught.exception))

    def test_the_apply_gets_no_terminal_input(self):
        """The apply runs in its own process group, which holds no terminal: a read of stdin (the wrapper's `Type yes`) would stop it for ever."""
        reader, writer = os.pipe()
        os.write(writer, b'yes\n')
        os.close(writer)
        saved = os.dup(0)
        os.dup2(reader, 0)
        try:
            with mock.patch.dict(os.environ, {'FAKE_MAKE_STDIN': '1'}):
                self.ensure('on')
        finally:
            os.dup2(saved, 0)
            os.close(saved)
            os.close(reader)
        self.assertEqual(Path(str(self.log) + '.stdin').read_text(), '', 'the apply read the parent stdin')

    def stopped_run(self, make_exit=0, **env):
        self.config.write_text('profile: work\n')
        for name in ('', '.applied', '.n'):
            Path(str(self.log) + name).unlink(missing_ok=True)
        with mock.patch.dict(os.environ, env), self.assertRaises(fa.StepFailed) as caught:
            self.ensure('on', make_exit=make_exit)
        return str(caught.exception)

    def test_a_signal_in_the_first_apply_takes_the_switch_back_and_applies_again(self):
        for sig in ('TERM', 'HUP') + (('INT',) if signal.getsignal(signal.SIGINT) is signal.default_int_handler else ()):
            with self.subTest(signal=sig):
                message = self.stopped_run(FAKE_STOP_1=sig)
                self.assertIn('stopped', message)
                self.assertIn('so the timer follows the switch put back', message)
                self.assertEqual(self.config.read_text(), 'profile: work\n')
                self.assertEqual(len([l for l in self.logged() if l.startswith('make apply')]), 2)

    def test_a_stopped_first_apply_is_gone_with_its_children_before_the_second_starts(self):
        with mock.patch.object(fa, 'GROUP_WAIT', 20):
            message = self.stopped_run(FAKE_STOP_1='TERM', FAKE_ORPHAN='1')
        lines = self.logged()
        self.assertIn('late write of apply 1', lines, 'the child that ignores SIGTERM was waited for, then ended or finished')
        applies = [n for n, l in enumerate(lines) if l.startswith('make apply')]
        self.assertEqual(len(applies), 2, lines)
        self.assertLess(lines.index('late write of apply 1'), applies[1], lines)
        self.assertIn('so the timer follows the switch put back', message)

    def test_a_child_that_never_ends_is_killed_after_the_wait(self):
        started = time.monotonic()
        real, left = fa.stop_group, []

        def stop(proc):
            real(proc)
            left.append(not fa.group_gone(proc.pid))  # looked at here: the child would write long after this test is over
        with mock.patch.object(fa, 'GROUP_WAIT', 1), mock.patch.object(fa, 'stop_group', stop):
            message = self.stopped_run(FAKE_STOP_1='TERM', FAKE_ORPHAN='1', FAKE_ORPHAN_SLEEP='30')
        self.assertLess(time.monotonic() - started, 25)
        self.assertEqual(left, [False])
        self.assertNotIn('late write of apply 1', self.logged())  # killed before it wrote
        self.assertIn('so the timer follows the switch put back', message)

    def test_a_signal_in_the_second_apply_still_leaves_the_switch_back_and_says_fleet_ensure_off(self):
        message = self.stopped_run(make_exit=2, FAKE_STOP_2='TERM')  # apply 1 fails, the put back's apply is stopped
        self.assertEqual(self.config.read_text(), 'profile: work\n')
        self.assertIn('the second apply failed or was stopped', message)
        self.assertTrue(message.rstrip().endswith('so the switch and the timer are both off'), message)

    def test_a_signal_that_was_ignored_on_entry_stays_ignored(self):
        old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            restore = fa.stop_signals()
            try:
                self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
                self.assertNotEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
            finally:
                for sig, handler in restore:
                    signal.signal(sig, handler)
        finally:
            signal.signal(signal.SIGHUP, old)

    def test_a_stop_while_config_is_put_back_counts_as_not_put_back(self):
        real = fa.save_config
        saves = []

        def save(config, text):
            saves.append(text)
            if len(saves) > 1:
                raise KeyboardInterrupt('signal 15')
            return real(config, text)
        with mock.patch.object(fa, 'save_config', save):
            message = self.stopped_run(make_exit=2)
        self.assertIn('stopped while config.yml was put back', message)
        self.assertNotIn('timer follows', message)
        self.assertTrue(message.rstrip().endswith('so the switch and the timer are both off'), message)
        self.assertEqual(len([l for l in self.logged() if l.startswith('make apply')]), 1)

    def test_a_put_back_that_cannot_save_runs_no_second_apply_and_says_fleet_ensure_off(self):
        real = fa.save_config
        saves = []

        def save(config, text):
            saves.append(text)
            if len(saves) > 1:  # the put back
                raise OSError('read-only')
            return real(config, text)
        for make_exit, plan_after in ((2, None), (0, json.dumps({**json.loads(PLAN_ON), 'start_possible': False}))):
            with self.subTest(make_exit=make_exit):
                self.config.write_text('profile: work\n')
                self.log.unlink(missing_ok=True)
                saves.clear()
                Path(str(self.log) + '.applied').unlink(missing_ok=True)
                with mock.patch.object(fa, 'save_config', save), self.assertRaises(fa.StepFailed) as caught:
                    self.ensure('on', make_exit=make_exit, after=plan_after)
                message = str(caught.exception)
                self.assertNotIn('timer follows', message)
                self.assertNotIn('applied again', message)
                self.assertTrue(message.rstrip().endswith('so the switch and the timer are both off'), message)
                self.assertIn('make fleet-ensure-off', message)
                self.assertEqual(len([l for l in self.logged() if l.startswith('make apply')]), 1)

    def test_sigterm_while_the_plan_is_read_after_the_apply_takes_the_switch_back(self):
        code = ('import importlib.util, sys, types\n'
                'from pathlib import Path\n'
                'spec = importlib.util.spec_from_file_location("fa", sys.argv[1])\n'
                'fa = importlib.util.module_from_spec(spec); sys.modules["fa"] = fa; spec.loader.exec_module(fa)\n'
                'fa.timer_active = lambda home: True\n'
                'try:\n'
                '    fa.ensure(types.SimpleNamespace(state="on"), home=Path(sys.argv[2]), root=Path(sys.argv[3]), make=sys.argv[4])\n'
                'except fa.StepFailed as err:\n'
                '    print("FAILED:", err)\n')
        env = {**os.environ, 'FAKE_PLAN': PLAN_OK, 'FAKE_PLAN_AFTER': PLAN_ON, 'FAKE_HANG': '1'}
        child = subprocess.Popen([sys.executable, '-I', '-c', code, str(ROOT / 'scripts/fleet-agents.py'), str(self.home), str(self.root),
                                  str(self.tmp / 'make')], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            for _ in range(200):
                if Path(str(self.log) + '.hung').exists() or child.poll() is not None:
                    break
                time.sleep(0.1)
            self.assertTrue(Path(str(self.log) + '.hung').exists(), 'the plan after the apply never started')
            child.send_signal(signal.SIGTERM)
            out, err = child.communicate(timeout=60)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()
        self.assertEqual(child.returncode, 0, err)
        self.assertIn('FAILED:', out)
        self.assertIn('stopped', out)
        self.assertIn('so the timer follows the switch put back', out)
        self.assertEqual(self.config.read_text(), 'profile: work\n')
        self.assertEqual(len([l for l in self.logged() if l.startswith('make apply')]), 2)

    def test_no_verified_applied_spec_refuses_before_config_is_touched(self):
        for status in ('{"applied": null, "verified": false}', '{"applied": "%s", "verified": false}' % DIGEST, 'not json', 'null', '[]', '1',
                       '{"applied": "short", "verified": true}'):
            with mock.patch.dict(os.environ, {'FAKE_STATUS': status}), self.assertRaises(fa.Refusal, msg=status) as caught:
                self.ensure('on')
            self.assertIn('config.yml is not changed', str(caught.exception))
        self.assertEqual(self.config.read_text(), 'profile: work\n')

    def test_off_with_no_line_writes_nothing(self):
        self.ensure('off')
        self.assertEqual(self.config.read_text(), 'profile: work\n')

    def test_a_repeated_key_a_linked_config_and_a_failed_apply(self):
        self.config.write_text('agent_swarm_ensure_enabled: false\nagent_swarm_ensure_enabled: false\n')
        with self.assertRaises(fa.Refusal):
            self.ensure('on')
        self.config.write_text('x: 1\n')
        with self.assertRaises(fa.StepFailed) as caught:
            self.ensure('on', make_exit=2)
        self.assertEqual(self.config.read_text(), 'x: 1\n')  # a failed apply never leaves the switch on
        self.assertIn('put back', str(caught.exception))
        self.config.unlink()
        self.config.symlink_to(self.tmp / 'elsewhere')
        with self.assertRaises(fa.Refusal):
            self.ensure('on')

    def test_a_config_is_on_the_disk_before_it_takes_the_name(self):
        steps, sync, swap = [], os.fsync, os.replace
        with mock.patch.object(fa.os, 'fsync', side_effect=lambda fd: (steps.append('fsync'), sync(fd))), \
                mock.patch.object(fa.os, 'replace', side_effect=lambda *a: (steps.append('replace'), swap(*a))):
            fa.save_config(self.config, 'profile: work\n')
        self.assertEqual(steps, ['fsync', 'replace'])

    def test_off_whose_apply_fails_still_stops_what_is_deployed(self):
        self.config.write_text('agent_swarm_ensure_enabled: true\n')
        deployed = self.home / '.local/libexec/agent-swarm/settings.json'
        deployed.parent.mkdir(parents=True)
        deployed.write_text('{"ensure_enabled": true}')
        with mock.patch.object(fa, 'stop_timer', return_value=True) as stopped:
            self.assertEqual(self.ensure('off', make_exit=1), 0)
        stopped.assert_called_once_with(self.home)
        self.assertEqual(json.loads(deployed.read_text()), {'ensure_enabled': False})
        self.assertEqual(self.config.read_text(), 'agent_swarm_ensure_enabled: false\n')
        with mock.patch.object(fa, 'stop_timer', return_value=False), self.assertRaisesRegex(fa.StepFailed, 'could not stop'):
            self.ensure('off', make_exit=1)

    def test_off_on_a_dirty_checkout_applies_nothing_and_stops_the_timer(self):
        (self.root / 'new.txt').write_text('x')
        self.config.write_text('agent_swarm_ensure_enabled: true\n')
        stubs = self.tmp / 'timer-bin'
        stubs.mkdir()
        log = self.tmp / 'timer.log'
        for tool in ('systemctl', 'launchctl'):  # launchctl print of a job that is gone exits 113
            (stubs / tool).write_text('#!/bin/sh\necho "%s $*" >>"%s"\n[ "$1" = print ] && exit "${PRINT_RC:-113}"\n'
                                      '[ "$1" = list ] && exit 0\nexit "${TIMER_RC:-0}"\n' % (tool, log))
            (stubs / tool).chmod(0o755)
        unit = self.home / '.config/systemd/user/agent-swarm-ensure.timer'
        plist = self.home / '.local/share/laptop-setup/launchd/com.x.claude-agent-swarm-ensure.plist'
        for path in (unit, plist):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('x')
        deployed = self.home / '.local/libexec/agent-swarm/settings.json'
        deployed.parent.mkdir(parents=True)
        deployed.write_text('{"ensure_enabled": true, "state_dir": "s"}')
        path = {'PATH': '%s:%s' % (stubs, os.environ['PATH'])}
        with mock.patch.dict(os.environ, path), mock.patch.object(fa.sys, 'platform', 'linux'):
            self.assertEqual(self.ensure('off'), 0)
            self.assertIn('systemctl --user disable --now agent-swarm-ensure.timer', log.read_text())
            self.assertEqual(json.loads(deployed.read_text()), {'ensure_enabled': False, 'state_dir': 's'})
            self.config.write_text('agent_swarm_ensure_enabled: true\n')
            with mock.patch.dict(os.environ, TIMER_RC='1'), self.assertRaises(fa.StepFailed) as caught:
                self.ensure('off')
            self.assertIn('could not stop', str(caught.exception))
            self.assertEqual(self.config.read_text(), 'agent_swarm_ensure_enabled: false\n', 'a later apply keeps it off')
            unit.unlink()
            for code in ('0', '1'):  # the file is gone: active, or no user manager to ask
                with mock.patch.dict(os.environ, TIMER_RC=code), self.assertRaises(fa.StepFailed):
                    self.ensure('off')
            with mock.patch.dict(os.environ, TIMER_RC='4'):
                self.assertEqual(self.ensure('off'), 0)
            unit.write_text('x')
            for bad, text in ((self.config, 'agent_swarm_ensure_enabled: true\nagent_swarm_ensure_enabled: true\n'),
                              (deployed, 'not json')):
                kept = bad.read_text()
                bad.write_text(text)
                log.write_text('')
                with self.assertRaises(fa.StepFailed, msg=text):
                    self.ensure('off')
                self.assertIn('disable --now', log.read_text(), text)
                bad.write_text(kept)
        with mock.patch.dict(os.environ, path), mock.patch.object(fa.sys, 'platform', 'darwin'):
            with mock.patch.dict(os.environ, TIMER_RC='1', PRINT_RC='0'), self.assertRaises(fa.StepFailed):
                self.ensure('off')
            with mock.patch.dict(os.environ, TIMER_RC='1', PRINT_RC='5'), self.assertRaises(fa.StepFailed):
                self.ensure('off')
            self.assertTrue(plist.exists())
            answers = iter([36, 0, 0, 112])  # still ending the job: bootout, then print until it is gone
            with mock.patch.object(fa, 'call', lambda *argv: next(answers)), mock.patch.object(fa.time, 'sleep'):
                self.assertTrue(fa.unloaded('gui/1/job'))
            with mock.patch.object(fa, 'unloaded', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                fa.stop_timer(self.home)
            self.assertTrue(plist.exists())
            self.assertFalse(Path(f'{plist}.off').exists())
            self.assertEqual(self.ensure('off'), 0)
        self.assertIn('launchctl bootout gui/%d/com.x.claude-agent-swarm-ensure' % os.getuid(), log.read_text())
        self.assertFalse(plist.exists())
        self.assertEqual(self.config.read_text(), 'agent_swarm_ensure_enabled: false\n')
        self.assertFalse([l for l in self.logged() if l.startswith('make')])

    def test_the_checkout_must_be_clean_pushed_and_have_an_upstream_for_on(self):
        (self.root / 'new.txt').write_text('x')
        for state in ('on',):
            with self.assertRaises(fa.Refusal, msg=state) as caught:
                self.ensure(state)
            self.assertIn('uncommitted', str(caught.exception))
        self.git('add', 'new.txt')
        self.git('commit', '-q', '-m', 'second')
        for state in ('on',):
            with self.assertRaises(fa.Refusal, msg=state) as caught:
                self.ensure(state)
            self.assertIn('ahead of its upstream', str(caught.exception))
        self.git('branch', '--unset-upstream')
        for state in ('on',):
            with self.assertRaises(fa.Refusal, msg=state) as caught:
                self.ensure(state)
            self.assertIn('no upstream', str(caught.exception))
        self.assertEqual(self.config.read_text(), 'profile: work\n')
        self.assertFalse([l for l in self.logged() if l.startswith('make')])

    def test_a_key_in_a_form_this_cannot_edit_is_refused_not_misreported(self):
        for text in ('  agent_swarm_ensure_enabled: true\n', 'x: {agent_swarm_ensure_enabled: true}\n',
                     'agent_swarm_ensure_enabled: # keep\n  true\n', 'agent_swarm_ensure_enabled: maybe\n',
                     'agent_swarm_ensure_enabled:\n'):
            self.config.write_text(text)
            with self.assertRaises(fa.Refusal, msg=text):
                self.ensure('on')
            deployed = self.home / '.local/libexec/agent-swarm/settings.json'
            deployed.parent.mkdir(parents=True, exist_ok=True)
            deployed.write_text('{"ensure_enabled": true}')
            with self.raises_unedited('off'):
                self.ensure('off')
            self.assertEqual(json.loads(deployed.read_text()), {'ensure_enabled': False}, text)
            self.assertEqual(self.config.read_text(), text)
        self.config.write_text('# agent_swarm_ensure_enabled: true is the example\nx: 1\n')  # a comment is no key
        self.assertEqual(self.ensure('on'), 0)

    def test_every_yaml_word_for_true_or_false_is_edited(self):
        for word in ('yes', 'On', 'no', 'OFF', "'yes'"):
            for value in (True, False):
                self.config.write_text(f'agent_swarm_ensure_enabled: {word}  # mine\n')
                fa.write_config(self.config, value)
                self.assertEqual(self.config.read_text(), f'agent_swarm_ensure_enabled: {str(value).lower()}  # mine\n', word)

    def test_adding_the_line_to_a_crlf_file_uses_crlf(self):
        with open(self.config, 'w', newline='') as handle:
            handle.write('a: 1\r\n')
        self.ensure('on')
        with open(self.config, newline='') as handle:
            self.assertEqual(handle.read(), 'a: 1\r\nagent_swarm_ensure_enabled: true\r\n')

    def test_a_state_the_plan_gate_does_not_know_is_refused_and_dead_is_known(self):
        with self.assertRaises(fa.Refusal):
            self.ensure('on', json.dumps({'result': 'ok', 'agents': [{'name': 'mon', 'state': 'unrecognized'}]}))
        self.assertEqual(self.ensure('on', json.dumps({'result': 'ok', 'agents': [{'name': 'mon', 'state': 'dead'}], 'enabled': True,
                                                      'start_possible': True})), 0)

    def test_off_with_no_config_still_applies_so_the_timer_goes(self):
        self.config.unlink()
        self.assertEqual(self.ensure('off'), 0)
        self.assertIn('make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1', self.logged())
        self.assertFalse(self.config.exists())

    def test_an_escaped_quoted_key_is_refused_and_pyyaml_vouches_for_the_result(self):
        self.config.write_text('"agent_swarm_ensure_ena\\u0062led": true\n')
        with self.raises_unedited('off'):  # off cannot reach a key the text edit does not see
            self.ensure('off')
        self.config.write_text('profile: work\n')
        with mock.patch.object(fa, 'parsed_config', return_value={fa.SWITCH: False}), self.assertRaises(fa.Refusal) as caught:
            self.ensure('on')  # the parser still reads off after the edit
        self.assertIn('still read', str(caught.exception))
        self.assertEqual(self.config.read_text(), 'profile: work\n')
        self.assertEqual(fa.parsed_switch('agent_swarm_ensure_enabled: true\n'), True)
        self.assertEqual(fa.parsed_switch('x: 1\n'), None)
        self.config.write_text('"agent_swarm_ensure_ena\\u0062led": true\n')
        with self.assertRaises(fa.Refusal):  # off with nothing to rewrite still checks what the parser reads
            fa.write_config(self.config, False)
        for key in ("'x\\y'", '"x\\\\y"'):  # unrelated keys with a backslash are no reason to refuse
            self.config.write_text("agent_swarm_ensure_enabled: true\n%s: 1\n" % key)
            self.assertEqual(fa.write_config(self.config, False)[1], "agent_swarm_ensure_enabled: false\n%s: 1\n" % key)
        # an unrelated value holding a switch-looking line is not rewritten, and a 0 or 'unknown' is not the switch off
        self.config.write_text('message: "hello\nagent_swarm_ensure_enabled: true\nworld"\n')
        with self.assertRaises(fa.Refusal):
            fa.write_config(self.config, False)
        for hidden in ('0', "'unknown'", 'null'):  # a hidden key after the visible one wins in the parser
            self.config.write_text('agent_swarm_ensure_enabled: false\n? "agent_swarm_ensure_ena\\u0062led"\n: %s\n' % hidden)
            for value in (True, False):
                with self.assertRaises(fa.Refusal, msg=(hidden, value)):
                    fa.write_config(self.config, value)
        with mock.patch.dict(sys.modules, {'yaml': None}), self.assertRaises(fa.Refusal) as caught:
            fa.write_config(self.config, False)
        self.assertIn('PyYAML', str(caught.exception))
        self.assertEqual(fa.parsed_switch("a: !unsafe {b: 1}\nagent_swarm_ensure_enabled: true\n"), True)
        self.config.write_text("agent_swarm_ensure_enabled: true\n\"agent_swarm_ensure_ena\\u0062led\": 'false'\n")
        with self.assertRaises(fa.Refusal):  # a string 'false' is not the switch turned on
            fa.write_config(self.config, True)
        self.assertEqual(fa.parsed_switch("goprivate: !unsafe 'git.example.internal'\nagent_swarm_ensure_enabled: true\n"), True)  # as in config.yml
        with self.assertRaises(fa.Refusal):
            fa.parsed_switch('a: [1\n')
        self.config.write_text("goprivate: !unsafe 'git.example.internal'\n")
        self.assertEqual(self.ensure('on'), 0)

    def test_a_failed_apply_takes_back_only_its_own_edit_and_a_missing_make_counts_as_failed(self):
        self.config.write_text('x: 1\n')
        with mock.patch.dict(os.environ, {'FAKE_PLAN': PLAN_OK, 'FAKE_PLAN_EXIT': '0'}):
            with self.assertRaises(fa.StepFailed):
                fa.ensure(mock.Mock(state='on'), out=self.out.append, home=self.home, root=self.root,
                          make=str(self.tmp / 'no-such-make'))
            self.assertEqual(self.config.read_text(), 'x: 1\n')
            self.config.write_text('agent_swarm_ensure_enabled: true\n')  # already on: the failed apply changes nothing of it
            with self.assertRaises(fa.StepFailed) as caught:
                self.ensure('on', make_exit=2)
            self.assertIn('fleet-ensure-off', str(caught.exception))
            self.assertEqual(self.config.read_text(), 'agent_swarm_ensure_enabled: true\n')
            # an owner edit during the apply is not erased
            self.config.write_text('x: 1\n')
            real = fa.subprocess.Popen

            def popen(argv, *a, **k):
                if argv[0] == str(self.tmp / 'make'):
                    self.config.write_text(self.config.read_text() + 'owner: edit\n')
                return real(argv, *a, **k)
            with mock.patch.object(fa.subprocess, 'Popen', popen), self.assertRaises(fa.StepFailed) as caught:
                self.ensure('on', make_exit=2)
        self.assertIn('left alone', str(caught.exception))
        self.assertIn('owner: edit', self.config.read_text())

    def test_the_empty_toolbox_lock_is_no_uncommitted_change_but_anything_more_is(self):
        lock = self.root / 'toolbox' / 'migrate.lock'
        lock.parent.mkdir()
        lock.write_bytes(b'')
        fa.checkout_state(self.root)
        lock.write_text('x')
        with self.assertRaises(fa.Refusal) as caught:
            fa.checkout_state(self.root)
        self.assertIn('uncommitted', str(caught.exception))
        lock.unlink()
        (lock.parent / 'other').write_text('')
        with self.assertRaises(fa.Refusal):
            fa.checkout_state(self.root)

    def test_the_git_check_ignores_git_variables_and_fsmonitor(self):
        other = self.tmp / 'clean-copy'
        subprocess.run(['git', 'clone', '-q', str(self.tmp / 'remote.git'), str(other)], check=True, capture_output=True)
        (self.root / 'dirty.txt').write_text('x')
        with mock.patch.dict(os.environ, {'GIT_WORK_TREE': str(other), 'GIT_DIR': str(other / '.git')}), \
                self.assertRaises(fa.Refusal) as caught:
            self.ensure('on')
        self.assertIn('uncommitted', str(caught.exception))
        seen = []
        real = fa.subprocess.run

        def spy(argv, *a, **k):
            if argv[0] == 'git':
                seen.append(argv)
            return real(argv, *a, **k)
        (self.root / 'dirty.txt').unlink()
        with mock.patch.object(fa.subprocess, 'run', spy):
            self.ensure('on')
        self.assertTrue(seen and all('core.fsmonitor=false' in a for a in seen), seen)

    def test_main_exit_codes(self):
        out = mock.Mock()
        with mock.patch.object(sys, 'stderr', out):
            self.assertEqual(fa.main(['agents', '--choice', 'nothing-here']), 2)
            self.assertEqual(fa.main(['agents', '--choice', 'none', '--machine', 'bad name!']), 2)
            with mock.patch.object(fa, 'agents', side_effect=fa.StepFailed('x')):
                self.assertEqual(fa.main(['agents', '--choice', 'none']), 1)
            with mock.patch.object(fa, 'ensure', side_effect=OSError('x')):
                self.assertEqual(fa.main(['ensure', 'on']), 1)


class EnsureFailureCaseTests(Case):
    """The failure matrix for ensure on/off: the exact words the owner reads, and what stays untouched."""
    SUFFIX = ': config.yml is not changed; apply a signed spec with standing agents first'
    NO_AGENT = 'the applied spec has no standing agent (keepalive: true) for this machine: nothing to ensure'

    def applies(self):
        return [l for l in self.logged() if l.startswith('make')]

    def refused_untouched(self, state, plan, code, message, stderr=''):
        before = self.config.read_bytes()
        with mock.patch.dict(os.environ, {'FAKE_PLAN_ERR': stderr}), self.assertRaises(fa.Refusal, msg=plan) as caught:
            self.ensure(state, plan, code)
        self.assertEqual(str(caught.exception), message)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.applies(), [])
        self.assertEqual(self.out, [])  # not even "plan is clean" was said

    def test_an_applied_spec_with_no_agents_is_refused_with_the_reason(self):
        for result in ('ok', 'disabled'):
            plan = json.dumps({'result': result, 'spec': 0, 'running': 0, 'missing': 0, 'started': 0, 'agents': []})
            self.refused_untouched('on', plan, 0, self.NO_AGENT + self.SUFFIX)

    def test_a_plan_that_is_not_clean_is_refused_by_name_and_exit_and_stderr_is_not_shown(self):
        row = [{'name': 'mon', 'state': 'missing'}]
        stderr = 'agent-swarm: the signature does not match this spec by a pinned key'
        self.refused_untouched('on', json.dumps({'result': 'no-snapshot', 'agents': []}), 0,
                               'agent-swarm ensure --plan: no-snapshot (exit 0)' + self.SUFFIX)
        # real shapes: the child's stderr explains an unverified or failed plan, but the wrapper drops it when it got valid JSON
        self.refused_untouched('on', json.dumps({'result': 'unverified', 'spec': 0, 'agents': []}), 1,
                               'agent-swarm ensure --plan: unverified (exit 1)' + self.SUFFIX, stderr)
        self.refused_untouched('on', json.dumps({'result': 'failed', 'spec': 1, 'running': 0, 'missing': 1, 'agents': row}), 1,
                               'agent-swarm ensure --plan: failed (exit 1)' + self.SUFFIX, stderr)
        # no JSON at all: the stderr tail is the message
        self.refused_untouched('on', 'not json', 1, 'agent-swarm ensure --plan printed no result: ' + stderr + self.SUFFIX, stderr)
        self.refused_untouched('on', '', 1, 'agent-swarm ensure --plan printed no result: nothing' + self.SUFFIX)

    def test_already_on_or_explicitly_off_leaves_the_bytes_and_applies_once(self):
        for state, text, line in (('on', 'a: 1\nagent_swarm_ensure_enabled: true  # keep\n', 'true'),
                                  ('off', 'a: 1\nagent_swarm_ensure_enabled: false\n', 'false')):
            self.config.write_text(text)
            self.out.clear()
            Path(str(self.log) + '.applied').unlink(missing_ok=True)
            self.log.unlink(missing_ok=True)
            with mock.patch.object(fa, 'save_config') as save:
                self.assertEqual(self.ensure(state), 0)
            save.assert_not_called()
            self.assertEqual(self.config.read_bytes(), text.encode())
            self.assertIn(f'agent_swarm_ensure_enabled: {line} in config.yml (already so)', self.out)
            self.assertEqual(self.applies(), ['make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1'])

    def test_on_with_no_config_is_refused_naming_the_path_and_creates_nothing(self):
        self.config.unlink()
        with self.assertRaises(fa.Refusal) as caught:
            self.ensure('on')
        self.assertEqual(str(caught.exception), f'{self.config} is missing or is a symbolic link')
        self.assertFalse(self.config.exists())
        self.assertEqual(self.applies(), [])

    def test_a_literal_repeated_key_is_refused_for_on_and_off_with_the_bytes_kept(self):
        for state in ('on', 'off'):
            for text in ('agent_swarm_ensure_enabled: true\nagent_swarm_ensure_enabled: false\n',
                         'agent_swarm_ensure_enabled: false\nx: 1\n"agent_swarm_ensure_enabled": false\n'):
                self.config.write_text(text)
                with self.raises_unedited(state) as caught:
                    self.ensure(state)
                self.assertIn('agent_swarm_ensure_enabled appears 2 times in config.yml: keep one and run this again', str(caught.exception))
                self.assertEqual(self.config.read_text(), text)
        self.assertEqual(self.applies(), [])

    def test_an_escaped_duplicate_that_reads_as_the_wanted_value_goes_through_and_one_that_does_not_is_refused(self):
        # the text edit cannot see the escaped spelling; the parser is the judge: the last key wins in PyYAML
        for state, text, value in (('on', 'agent_swarm_ensure_enabled: true\n"agent_swarm_ensure_ena\\u0062led": true\n', 'true'),
                                   ('off', 'agent_swarm_ensure_enabled: false\n"agent_swarm_ensure_ena\\u0062led": false\n', 'false')):
            self.config.write_text(text)
            self.out.clear()
            self.log.unlink(missing_ok=True)
            self.assertEqual(self.ensure(state), 0)
            self.assertEqual(self.config.read_text(), text)
            self.assertIn(f'agent_swarm_ensure_enabled: {value} in config.yml (already so)', self.out)
            self.assertEqual(self.applies(), ['make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1'])
        for state, text in (('on', 'agent_swarm_ensure_enabled: true\n"agent_swarm_ensure_ena\\u0062led": false\n'),
                            ('off', 'agent_swarm_ensure_enabled: false\n"agent_swarm_ensure_ena\\u0062led": true\n')):
            self.config.write_text(text)
            self.log.unlink(missing_ok=True)
            with self.raises_unedited(state) as caught:
                self.ensure(state)
            self.assertIn('still read', str(caught.exception))
            self.assertEqual(self.config.read_text(), text)
            self.assertEqual(self.applies(), [])


class RestageSafetyTests(Case):
    def test_a_newer_dangling_link_never_costs_the_only_old_copy(self):
        staged = self.staging / 'swarm'
        staged.rename(self.staging / 'swarm.old.1')
        (self.staging / 'swarm.old.2').symlink_to(self.tmp / 'nowhere')
        os.utime(self.staging / 'swarm.old.2', (4102444800, 4102444800), follow_symlinks=False)
        with mock.patch.object(fa, 'validate_choice', side_effect=fa.Refusal('no')), self.assertRaises(fa.Refusal):
            self.agents('none')
        self.assertEqual((staged / 'swarm.yml').read_text(), 'old: spec\n')  # the copy came back and stays

    def test_two_restages_at_once_are_refused_not_interleaved(self):
        lock = fa.lock_staging(self.staging)
        self.addCleanup(lock.close)
        with self.assertRaises(fa.Refusal) as caught:
            self.agents('none')
        self.assertIn('another make fleet-agents', str(caught.exception))
        self.assertEqual((self.staging / 'swarm/swarm.yml').read_text(), 'old: spec\n')

    def test_a_swap_that_fails_between_its_two_renames_puts_the_old_spec_back(self):
        self.agents('monitor')
        before = (self.staging / 'swarm/swarm.yml').read_text()
        real = os.rename

        def rename(src, dst):
            if '.new.' in str(src):
                raise OSError(28, 'No space left on device')
            real(src, dst)
        with mock.patch.object(fa.os, 'rename', rename), self.assertRaises(OSError):
            self.agents('none')
        self.assertEqual((self.staging / 'swarm/swarm.yml').read_text(), before)
        self.assertEqual([p.name for p in self.staging.glob('swarm.*')], [])

    def test_the_staged_copy_is_private_and_a_nested_link_is_refused(self):
        self.agents('monitor')
        staged = self.staging / 'swarm'
        self.assertEqual(staged.stat().st_mode & 0o777, 0o700)
        self.assertEqual((staged / 'prompts').stat().st_mode & 0o777, 0o700)
        self.assertEqual((staged / 'swarm.yml').stat().st_mode & 0o777, 0o600)
        (self.choices / 'monitor/prompts/evil.md').symlink_to('/etc/passwd')
        with mock.patch.object(fa, 'choice_folder', return_value=self.choices / 'monitor'), self.assertRaises(fa.Refusal):
            self.agents('monitor')  # the copy is checked again, in case a link appeared after the first look
        self.assertEqual((staged / 'swarm.yml').read_text(), 'agents: [monitor]\n')


if __name__ == '__main__':
    unittest.main()
