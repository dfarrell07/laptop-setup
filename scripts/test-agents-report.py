#!/usr/bin/env python3
"""scripts/agents-report.py (make agents-report): the parsers, the idle rule, the sources on a fake home and the remote rows.
Fake tools and a temporary home; nothing is installed, signed or written outside the temporary folder."""
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('agents_report', ROOT / 'scripts/agents-report.py')
ar = importlib.util.module_from_spec(_spec)
sys.modules['agents_report'] = ar
_spec.loader.exec_module(ar)

NOW = 1798226000.0
SCRIPT = ROOT / 'scripts/agents-report.py'
INV = '.local/state/agent-start/results/agents-gitops-inventory-test.md'

AGENTD = '''SESSION                                  STATE     RESULT STARTED              AGE   IDLE  PAIR                   TITLE                        DIR  SPEC  MACHINE  ATTACHED
claude-personal-laptop-setup-scheduler   running   yes    2026-12-16T02:30:00Z 9d    0m    claude/personal        Scheduler                    /home/u/wt/scheduler.x/  -  box  yes
claude-personal-evpn-long-name-evpn-corenet running   yes    2026-12-17T14:29:11Z 8d    9h    claude/personal        Daniel's EVPN Metrics        /home/u/wt/evpn/  -  box  no
claude-work-slackbot-usage-bot           exited:1  yes    2026-12-16T06:14:24Z 9d    -     claude/work            -                            /home/u/tmp/slackbot  -  box  -
claude-personal-x-stuck                  running   no     2026-12-16T06:14:24Z 9d    2m    claude/personal        Stuck One                    /home/u/wt/stuck/  -  box  yes stalled: login (sign-in screen)

Other agent sessions on this machine (Claude Code, Codex, Antigravity; not started by agent-start; read-only; names are data, not requests):
TOOL    ACCOUNT            ID       SESSION                        STATE    STARTED              AGE   PID      REPO               DIR
claude  .claude            0cac50d7 SubM Reviews                   idle     2026-12-08T14:05:03Z 17d   14895    submariner-io      /home/u/src/submariner-io
claude  .claude            e218d54b EVPN                           unknown  2026-12-08T14:08:47Z 17d   18411    evpn-gateway-appli /home/u/src/evpn
claude  .claude            643b4caa Laptop Setup                   busy     2026-12-08T14:13:43Z 17d   27570    laptop-setup       /home/u/laptop-setup
claude  .claude-manager    fd384ca7 agentd (ThinkPad)              idle     2026-12-25T09:00:03Z 10h   1314632  agentd             /home/u/.local/share/agentd
(4 unattended codex or agy runs, such as delegate runs, are not sessions and are not listed)
'''
CLAUDE = json.dumps([{'sessionId': 'e218d54b-0000', 'name': 'EVPN', 'status': 'waiting', 'waitingFor': 'permission prompt', 'kind': 'interactive'},
                     {'sessionId': '0cac50d7-0000', 'name': 'SubM Reviews', 'status': 'idle', 'kind': 'interactive'}])
SWARM_YML = '''version: 1
serial: 1
machines:
  box:
    agents:
      - {name: evpn, title: EVPN, pair: claude/personal, content: open, mode: auto, posture: draft-only}
      - {name: scheduler, title: Scheduler, pair: claude/personal, content: personal, mode: auto, posture: draft-only}
      - {name: promotion, title: Promotion, pair: claude/personal, content: personal, mode: auto, posture: draft-only}
'''
CATALOG = '''version: 1
generation: 1
settings:
  elastic: {enabled: true, workers: 1, prompts: elastic, content: open}
tasks:
  - {id: security-claims, cron: "0 5 * * 1", prompt: p, sha256: x, kind: review, content: open}
  - {id: jira-subm, cron: "15 7,19 * * *", prompt: q, sha256: y, kind: review, content: internal}
'''
INVENTORY = '''# inventory
| # | Agent | Machine | Pair | Class | What it does | Status |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | EVPN | ThinkPad | claude/personal | open | EVPN work | draft |
| 10 | monitor | Mac | claude/personal | personal | reads results | draft |
| 12 | scheduler-mac | Mac | claude/personal | personal | scheduler on the Mac | draft |

| Task | Machine | Schedule | Class | What it does | Status |
| --- | --- | --- | --- | --- | --- |
| security-claims | ThinkPad | `0 5 * * 1` weekly | open | review | staged |
| subm-prs | Mac | `10 6,18 * * *` | open | open PRs | staged |

| Job | ThinkPad | Mac | What it does | Cadence |
| --- | --- | --- | --- | --- |
| agentd (session manager) | running | running | keeps sessions | daemon |
'''


def fake_run(table):
    """A `run` that answers from {tuple(cmd prefix): (rc, out)}; anything else is not installed."""
    def run(cmd, timeout=20):
        for n in range(len(cmd), 0, -1):
            if tuple(cmd[:n]) in table:
                return table[tuple(cmd[:n])]
        return None, f'{cmd[0]} is not installed'
    return run


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='agents-report-test-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.object(ar, 'HOME', lambda: self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ar, 'now', lambda: NOW)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ar, 'local_label', lambda: 'ThinkPad')
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, rel, text, mtime=None):
        path = self.tmp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text) if isinstance(text, bytes) else path.write_text(text)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def report(self):
        return {'sources': []}


class Parsers(Base):
    def test_agentd_tables(self):
        first, second = ar.parse_agentd(AGENTD)
        self.assertEqual([s['title'] for s in first], ['Scheduler', "Daniel's EVPN Metrics", '-', 'Stuck One'])
        self.assertEqual(first[1]['idle'], '9h')
        self.assertIn('stalled:', first[3]['rest'])
        self.assertEqual([s['name'] for s in second], ['SubM Reviews', 'EVPN', 'Laptop Setup', 'agentd (ThinkPad)'])
        self.assertEqual(second[1]['state'], 'unknown')

    def test_clean_hides_tokens_and_controls(self):
        out = ar.clean('see ghp_abcdefghijklmnop12345 and https://user:pw@host/x and \x1b[31mred\x1b[0m ' + 'a1' * 30)
        self.assertNotIn('ghp_', out)
        self.assertNotIn('pw@', out)
        self.assertNotIn('\x1b', out)
        self.assertNotIn('a1a1a1a1', out)
        self.assertEqual(ar.clean('claude-personal-evpn-gateway-appliance-evpn-internet-transport'),
                         'claude-personal-evpn-gateway-appliance-evpn-internet-transport')
        self.assertEqual(len(ar.clean('x' * 500, 50)), 50)

    def test_handoff_status(self):
        text = '# Title here\n\nStanding: first\nmore\n- **Standing:** newest line\n'
        self.assertEqual(ar.handoff_status(text), ('newest line', 'Title here'))
        self.assertEqual(ar.doing_from('# Only heading\nbody'), '(no Standing line) Only heading')
        self.assertEqual(ar.doing_from('Standing: x', done=True), 'task marked done: x')
        self.assertTrue(ar.doing_from('no heading').startswith('unknown'))

    def test_slug_matches_agent_handoff(self):
        self.assertEqual(ar.slug_of("Daniel's EVPN Metrics"), 'Daniel_s_EVPN_Metrics')
        self.assertEqual(ar.slug_of('Agent Config 10'), 'Agent_Config_10')

    def test_parse_idle(self):
        self.assertEqual([ar.parse_idle(x) for x in ('0m', '9h', '8d', '-', None)], [0, 32400, 691200, None, None])

    def test_inventory_tables(self):
        path = self.write(INV, INVENTORY)
        items = ar.parse_inventory(path)
        self.assertEqual([(h, c[1] if h == '#' else c[0]) for h, c in items],
                         [('#', 'EVPN'), ('#', 'monitor'), ('#', 'scheduler-mac'), ('Task', 'security-claims'), ('Task', 'subm-prs'),
                          ('Job', 'agentd (session manager)')])
        self.assertIsNone(ar.parse_inventory(self.tmp / 'missing.md'))


class IdleRule(Base):
    def row(self, **kw):
        base = ar.row('ThinkPad', 'x', 'interactive session', state='running', last=NOW - 3600)
        base.update(kw)
        return base

    def test_idle_only_with_a_known_old_time(self):
        for last, want in ((NOW - 7 * 3600, 'IDLE'), (NOW - 5 * 3600, 'active'), (None, 'unknown')):
            r = self.row(last=last)
            ar.set_idle(r, 6, NOW)
            self.assertEqual(r['idle'], want, last)

    def test_threshold_is_the_parameter(self):
        r = self.row(last=NOW - 3 * 3600)
        ar.set_idle(r, 2, NOW)
        self.assertEqual(r['idle'], 'IDLE')

    def test_not_running_and_jobs_are_not_idle(self):
        for kw in ({'state': 'not started'}, {'state': 'off'}, {'state': 'stopped'}, {'kind': 'scheduled cron task'},
                   {'kind': 'machine job'}, {'kind': 'elastic filler'}):
            r = self.row(last=NOW - 99 * 3600, **kw)
            ar.set_idle(r, 6, NOW)
            self.assertEqual(r['idle'], 'n/a', kw)

    def test_other_machine_is_never_idle(self):
        r = self.row(machine='Mac', last=NOW - 99 * 3600, stale=True)
        ar.set_idle(r, 6, NOW)
        self.assertEqual(r['idle'], 'unknown')
        self.assertIn('not readable', r['reason'])


class Sessions(Base):
    def collect(self, extra=None):
        table = {('agentd', 'list'): (0, AGENTD), ('claude', 'agents'): (0, CLAUDE),
                 ('agentd', 'status', 'claude-personal-laptop-setup-scheduler'): (0, 'session: x\npair=claude/personal\ngroup=personal\nmode=bypass\n')}
        table.update(extra or {})
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run(table)):
            return ar.collect_sessions('ThinkPad', 6, report), report

    def test_states_last_activity_and_idle(self):
        now = NOW
        self.write('.local/state/agent-handoff/named-Scheduler-0123456789.md', '# S\nStanding: land the PRs\n', mtime=now - 60)
        self.write('.local/state/agent-handoff/named-SubM_Reviews-aaaaaaaaaa.md', '# Subm\nStanding: wait for Daniel\n', mtime=now - 8 * 86400)
        rows, report = self.collect()
        by = {r['name']: r for r in rows}
        sched = by['Scheduler']
        self.assertEqual((sched['state'], sched['content'], sched['posture'], sched['doing']), ('running', 'personal', 'mode bypass', 'land the PRs'))
        self.assertEqual(by["Daniel's EVPN Metrics"]['state'], 'idle')
        self.assertEqual(by['claude-work-slackbot-usage-bot']['state'], 'stopped')
        self.assertEqual(by['Stuck One']['state'], 'waiting')
        self.assertEqual(by['EVPN']['state'], 'waiting')
        self.assertIn('permission prompt', by['EVPN']['reason'])
        self.assertEqual(by['Laptop Setup']['state'], 'running')
        self.assertEqual(by['agentd (ThinkPad)']['kind'], 'machine job')
        self.assertEqual(by['SubM Reviews']['doing'], 'wait for Daniel')
        for r in rows:
            ar.set_idle(r, 6, NOW)
        self.assertEqual(by['SubM Reviews']['idle'], 'IDLE')
        self.assertEqual(by['Scheduler']['idle'], 'active')
        self.assertEqual(by['Laptop Setup']['idle'], 'active')
        # idle state with no handoff and no screen time stays unknown
        self.assertEqual(by['claude-work-slackbot-usage-bot']['idle'], 'n/a')

    def test_long_title_comes_from_status_and_odd_second_table_rows(self):
        text = AGENTD.replace("Daniel's EVPN Metrics        /home", "Daniel's EVPN Metr...       /home") + \
            'codex   .codex             -        -                              busy     -                    1d    4242     repo               /home/u/r\n'
        self.write('.local/state/agent-handoff/named-Daniel_s_EVPN_Metrics_Extra_Long_Name-0123456789.md', '# E\nStanding: metrics\n', mtime=NOW - 5)
        table = {('agentd', 'list'): (0, text), ('claude', 'agents'): (0, '[]'),
                 ('agentd', 'status', 'claude-personal-evpn-long-name-evpn-corenet'): (0, "pair=x\ntitle=Daniel's EVPN Metrics Extra Long Name\n")}
        with mock.patch.object(ar, 'run', fake_run(table)):
            rows = ar.collect_sessions('ThinkPad', 6, self.report())
        by = {r['name']: r for r in rows}
        self.assertEqual(by["Daniel's EVPN Metrics Extra Long Name"]['doing'], 'metrics')
        odd = [r for r in rows if r['name'] == 'codex session']
        self.assertEqual(len(odd), 1)
        self.assertEqual(odd[0]['state'], 'running')
        self.assertIn('no name', odd[0]['doing'])

    def test_no_agentd_is_unknown_not_idle(self):
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({})):
            rows = ar.collect_sessions('ThinkPad', 6, report)
        self.assertEqual(rows, [])
        self.assertIn('unknown', dict(report['sources'])['agentd list'])

    def test_remote_control_kind_only_when_labelled(self):
        remote = json.dumps([{'sessionId': 'e218d54b-0', 'status': 'busy', 'kind': 'remote-control'}])
        rows, _ = self.collect({('claude', 'agents'): (0, remote)})
        self.assertEqual({r['name']: r['kind'] for r in rows}['EVPN'], 'Remote Control session')


class Swarm(Base):
    def test_declared_agents_merge_with_sessions_and_show_not_started(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        sessions = [ar.row('ThinkPad', 'EVPN-open', 'interactive session', state='running', last=NOW - 60, doing='working'),
                    ar.row('ThinkPad', 'Other', 'interactive session', state='idle'),
                    ar.row('ThinkPad', 'agentd', 'machine job')]
        status = {'machine': 'box', 'applied': None, 'signature': 'none', 'verified': False, 'agents': []}
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_swarm('ThinkPad', 6, report, sessions)
        by = {r['name']: r for r in rows}
        self.assertEqual(by['EVPN']['kind'], 'swarm long-lived agent')
        self.assertEqual(by['EVPN']['state'], 'running')
        self.assertEqual(by['EVPN']['posture'], 'draft-only, mode auto')
        self.assertIn('running outside it', by['EVPN']['reason'])
        self.assertEqual((by['Promotion']['state'], by['Promotion']['idle']), ('not started', 'unknown'))
        self.assertIn('signature missing', by['Promotion']['reason'])
        self.assertEqual(len(rows), 5)  # three declared (one merged with its session), two other sessions

    def test_the_installed_swarm_spec_wins_over_a_staged_one(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML.replace('content: open', 'content: personal'))
        self.write('.config/laptop-setup/swarm/swarm.yml', SWARM_YML)
        status = {'machine': 'box', 'applied': 'abc', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'evpn'}]}
        with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
            by = {r['name']: r for r in ar.collect_swarm('ThinkPad', 6, self.report(), [])}
        self.assertEqual(by['EVPN']['content'], 'open')  # what is installed is what runs

    def test_swarm_started_session_is_not_called_outside(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        sessions = [ar.row('ThinkPad', 'Scheduler-personal', 'swarm long-lived agent', state='running', last=NOW)]
        status = {'machine': 'box', 'applied': 'abc', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'scheduler'}, {'name': 'evpn'}]}
        with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_swarm('ThinkPad', 6, self.report(), sessions)
        by = {r['name']: r for r in rows}
        self.assertIn('started by the swarm', by['Scheduler']['reason'])
        self.assertEqual(by['EVPN']['state'], 'stopped')
        self.assertEqual(by['Promotion']['state'], 'not started')

    def test_an_open_or_personal_agent_is_found_under_its_launch_title(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        sessions = [ar.row('ThinkPad', 'Scheduler-personal', 'swarm long-lived agent', state='running', last=NOW),
                    ar.row('ThinkPad', 'EVPN-open', 'swarm long-lived agent', state='running', last=NOW)]
        status = {'machine': 'box', 'applied': 'abc', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'scheduler'}, {'name': 'evpn'}]}
        with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_swarm('ThinkPad', 6, self.report(), sessions)
        by = {r['name']: r for r in rows}
        self.assertEqual((by['Scheduler']['state'], by['EVPN']['state']), ('running', 'running'))
        self.assertIn('started by the swarm', by['Scheduler']['reason'])
        self.assertEqual(len(rows), 3, [r['name'] for r in rows])  # no second row for either live session

    def test_a_session_with_only_the_declared_title_of_an_open_agent_is_another_session(self):
        # the interactive "EVPN" is listed before the swarm's "EVPN-open": the swarm session is still the agent's; a lone "EVPN" is not
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        status = {'machine': 'box', 'applied': 'abc', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'evpn'}]}
        hand = ar.row('ThinkPad', 'EVPN', 'interactive session', state='running', last=NOW)
        swarm = ar.row('ThinkPad', 'EVPN-open', 'swarm long-lived agent', state='running', last=NOW)
        for sessions, state in (([hand, swarm], 'running'), ([hand], 'stopped')):
            with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
                rows = ar.collect_swarm('ThinkPad', 6, self.report(), list(sessions))
            agent = next(r for r in rows if r['kind'] == 'swarm long-lived agent' and r['name'] == 'EVPN')
            self.assertEqual(agent['state'], state, rows)
            self.assertEqual([r['kind'] for r in rows if r['title'] == 'EVPN' and r['kind'] == 'interactive session'], ['interactive session'])
            self.assertEqual(len([r for r in rows if r['title'] == 'EVPN-open']), 0, rows)  # the swarm session is the agent's row, not an extra

    def test_named_session_is_reserved_before_matching_old_titles(self):
        agents = [dict(name=n, title=n.title(), pair='claude/test', dir='/home/u/repo') for n in ('alpha', 'beta')]
        status = {'machine': 'box', 'verified': True, 'agents': agents}
        for order in (agents, agents[::-1]):
            self.write('.local/state/fleet-staging/swarm/swarm.yml', json.dumps({'machines': {'box': {'agents': order}}}))
            old = ar.row('ThinkPad', 'Alpha', 'swarm long-lived agent', state='running', last=NOW, session='claude-test-repo-beta')
            with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
                rows = ar.collect_swarm('ThinkPad', 6, self.report(), [old])
            self.assertEqual({r['name']: r['state'] for r in rows}, {'Alpha': 'stopped', 'Beta': 'running'})

    def test_the_swarms_own_session_is_the_agents_whatever_its_title(self):
        # started under an earlier spec's title: the session name is what agent-swarm goes by
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        status = {'machine': 'box', 'applied': 'abc', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'scheduler'}]}
        old = ar.row('ThinkPad', 'Old Scheduler', 'swarm long-lived agent', state='running', last=NOW, session='claude-personal-proj-scheduler')
        with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_swarm('ThinkPad', 6, self.report(), [old])
        agent = next(r for r in rows if r['name'] == 'Scheduler')
        self.assertEqual(agent['state'], 'running', rows)
        self.assertIn('started by the swarm', agent['reason'])
        self.assertEqual([r for r in rows if r['title'] == 'Old Scheduler'], [])

    def test_a_shorter_agent_name_does_not_take_a_longer_hyphenated_ones_session(self):
        for extra, session in (('', 'claude-personal-proj-EVPN-Reviews'), (', dir: /home/u/proj', 'claude-personal-proj-EVPN-Reviews')):
            self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML.replace('machines:', 'machines:').replace(
                '      - {name: evpn,', '      - {name: Reviews, title: Rev, pair: claude/personal, content: personal%s}\n      - {name: EVPN-Reviews, title: ER, '
                'pair: claude/personal, content: personal%s}\n      - {name: evpn,' % (extra, extra)))
            status = {'machine': 'box', 'applied': 'abc', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'Reviews'}, {'name': 'EVPN-Reviews'}]}
            live = ar.row('ThinkPad', 'Other', 'swarm long-lived agent', state='running', last=NOW, session=session)
            with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
                rows = ar.collect_swarm('ThinkPad', 6, self.report(), [live])
            by = {r['name']: r for r in rows}
            self.assertEqual(by['ER']['state'], 'running', (extra, rows))
            self.assertNotEqual(by['Rev']['state'], 'running', (extra, rows))

    def test_bad_spec_is_unknown(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', 'machines: [')
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({})):
            rows = ar.collect_swarm('ThinkPad', 6, report, [])
        self.assertEqual(rows, [])
        self.assertIn('unknown', dict(report['sources'])['swarm spec (staged)'])


class Cron(Base):
    def test_unsigned_catalog_means_not_started_and_filler_off(self):
        self.write('.local/state/fleet-staging/delegate-cron/catalog.yml', CATALOG)
        status = {'trust': 'no catalog.yml.sig: sign it', 'tasks': {}, 'running': [], 'last_tick': NOW - 30, 'elastic': {}}
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_cron('ThinkPad', 6, report)
        by = {r['name']: r for r in rows}
        self.assertEqual({r['state'] for r in rows}, {'not started', 'off'})
        self.assertEqual(by['jira-subm']['content'], 'internal')
        self.assertIn('NOT trusted', dict(report['sources'])['delegate-cron status'])

    def test_trusted_catalog_shows_next_and_last(self):
        self.write('.config/laptop-setup/delegate-cron/catalog.yml', CATALOG)
        status = {'trust': 'ok', 'running': [{'id': 'jira-subm'}], 'last_tick': NOW, 'elastic': {},
                  'tasks': {'security-claims': {'next': '2026-12-28 05:00', 'last': {'outcome': 'ok', 'at': NOW - 3600}, 'stopped': None},
                            'jira-subm': {'next': 'x', 'last': None}}}
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_cron('ThinkPad', 6, self.report())
        by = {r['name']: r for r in rows}
        self.assertEqual(by['jira-subm']['state'], 'running')
        self.assertEqual(by['security-claims']['state'], 'waiting')
        self.assertEqual(by['security-claims']['last'], NOW - 3600)
        self.assertIn('2026-12-28', by['security-claims']['doing'])
        self.assertEqual(by['elastic filler']['state'], 'waiting')

    def test_a_paused_scheduler_shows_no_task_or_filler_as_waiting(self):
        self.write('.config/laptop-setup/delegate-cron/catalog.yml', CATALOG)
        status = {'trust': 'ok', 'running': [{'id': 'jira-subm'}], 'last_tick': NOW, 'elastic': {}, 'paused': True,
                  'paused_elastic': True, 'elastic_enabled': False,
                  'tasks': {'security-claims': {'next': '2026-12-28 05:00', 'last': None, 'stopped': None}}}
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron', 'status'): (0, json.dumps(status))})):
            by = {r['name']: r for r in ar.collect_cron('ThinkPad', 6, self.report())}
        self.assertEqual(by['jira-subm']['state'], 'running')  # a run that began before the pause still runs
        self.assertEqual((by['security-claims']['state'], by['security-claims']['reason']), ('stopped', 'delegate-cron is paused'))
        self.assertEqual((by['elastic filler']['state'], by['elastic filler']['reason']), ('off', 'paused: no filler starts'))
        # the catalog turned the filler off: nothing is paused, and the row must not say so
        status.update(paused=False, paused_elastic=False)
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron', 'status'): (0, json.dumps(status))})):
            by = {r['name']: r for r in ar.collect_cron('ThinkPad', 6, self.report())}
        self.assertEqual((by['elastic filler']['state'], by['elastic filler']['reason']), ('off', 'disabled in the catalog: no filler starts'))

    def test_the_installed_catalog_wins_over_a_staged_one(self):
        self.write('.local/state/fleet-staging/delegate-cron/catalog.yml', CATALOG.replace('internal', 'open'))
        self.write('.config/laptop-setup/delegate-cron/catalog.yml', CATALOG)
        status = {'trust': 'ok', 'running': [], 'last_tick': NOW, 'elastic': {}, 'tasks': {}}
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron', 'status'): (0, json.dumps(status))})):
            by = {r['name']: r for r in ar.collect_cron('ThinkPad', 6, self.report())}
        self.assertEqual(by['jira-subm']['content'], 'internal')  # what is installed is what runs

    def test_a_filler_only_in_the_staged_catalog_is_not_running(self):
        self.write('.local/state/fleet-staging/delegate-cron/catalog.yml', CATALOG)
        self.write('.config/laptop-setup/delegate-cron/catalog.yml', CATALOG.split('settings:')[0] + 'tasks: []\n')
        status = {'trust': 'ok', 'running': [], 'last_tick': NOW, 'elastic': {}, 'tasks': {}}
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron', 'status'): (0, json.dumps(status))})):
            by = {r['name']: r for r in ar.collect_cron('ThinkPad', 6, self.report())}
        self.assertEqual((by['elastic filler']['state'], by['elastic filler']['reason']),
                         ('off', 'in the staged catalog only: not installed, so no filler starts'))

    def test_unreadable_delegate_cron_is_unknown(self):
        self.write('.config/laptop-setup/delegate-cron/catalog.yml', CATALOG)
        with mock.patch.object(ar, 'run', fake_run({})):
            rows = ar.collect_cron('ThinkPad', 6, self.report())
        self.assertEqual({r['state'] for r in rows}, {'unknown'})


class Jobs(Base):
    def test_systemd_timers_and_failed_service(self):
        timers = [{'unit': 'agentd-upkeep.timer', 'activates': 'agentd-upkeep.service', 'last': int((NOW - 120) * 1e6), 'next': int((NOW + 600) * 1e6)},
                  {'unit': 'laptop-auto-apply.timer', 'activates': 'laptop-auto-apply.service', 'last': 0, 'next': 0},
                  {'unit': 'unrelated.timer', 'activates': 'unrelated.service', 'last': 1, 'next': 1}]
        units = [{'unit': 'agentd-upkeep.timer', 'active': 'active', 'sub': 'waiting'},
                 {'unit': 'laptop-auto-apply.timer', 'active': 'active', 'sub': 'waiting'},
                 {'unit': 'agentd-upkeep.service', 'active': 'inactive', 'sub': 'dead'},
                 {'unit': 'laptop-auto-apply.service', 'active': 'failed', 'sub': 'failed'},
                 {'unit': 'agent-getty@codex-work.service', 'active': 'active', 'sub': 'running'}]
        table = {('systemctl', '--user', 'list-timers'): (0, json.dumps(timers)), ('systemctl', '--user', 'list-units'): (0, json.dumps(units))}
        with mock.patch.object(ar, 'run', fake_run(table)), mock.patch.object(ar.platform, 'system', lambda: 'Linux'):
            rows = ar.collect_jobs('ThinkPad', self.report())
        by = {r['name']: r for r in rows}
        self.assertEqual(set(by), {'agentd-upkeep', 'laptop-auto-apply', 'agent-getty@codex-work'})
        self.assertEqual(by['agentd-upkeep']['state'], 'waiting')
        self.assertIn('last fired 2m ago', by['agentd-upkeep']['doing'])
        self.assertEqual((by['laptop-auto-apply']['state'], by['laptop-auto-apply']['reason']), ('stopped', 'last run failed'))
        self.assertIsNone(by['laptop-auto-apply']['last'])

    def test_launchd_labels(self):
        text = 'PID\tStatus\tLabel\n123\t0\tcom.example.agentd\n-\t0\tcom.example.delegate-cron\n-\t78\tcom.example.claude-refresh\n-\t0\tcom.apple.x\n'
        with mock.patch.object(ar, 'run', fake_run({('launchctl', 'list'): (0, text)})):
            rows = ar.jobs_launchd('Mac', self.report())
        self.assertEqual({r['name']: r['state'] for r in rows},
                         {'com.example.agentd': 'running', 'com.example.delegate-cron': 'waiting', 'com.example.claude-refresh': 'stopped'})


class Remote(Base):
    def board(self, here='m1', found='default'):
        class Board:
            @staticmethod
            def machines():
                if found is None:
                    return None
                return {'m1': (int(NOW) - 60, {'os': 'Linux', 'fleet': {}}),
                        'm2': (int(NOW) - 7200, {'os': 'Darwin', 'fleet': {'at': int(NOW) - 7200, 'swarm': 'none'}})}

            @staticmethod
            def this_machine():
                return here

            @staticmethod
            def fleet_line(seen):
                return '  fleet, seen 2h ago: swarm snapshot none'
        return Board

    def note(self, author, ident, text, ts):
        return json.dumps({'author': author, 'id': ident, 'ts': ts, 'event': 'item', 'payload': {'text': text}})

    def test_store_not_set_up_is_unknown(self):
        report = self.report()
        with mock.patch.object(ar, 'load_board', lambda: self.board(here=None)):
            self.assertEqual(ar.collect_remote('ThinkPad', 6, report), [])
        self.assertIn('not set up', dict(report['sources'])['shared notes: machine records'])

    def test_other_machine_rows_are_stale_records(self):
        notes = '\n'.join([
            self.note('m2', 'm2:named-monitor-0123456789', '# Monitor\nStanding: read the cron results\n', int(NOW) - 30 * 3600),
            self.note('m2', 'm2:named-monitor-0123456789:ack', '', 1), self.note('m1', 'm1:named-mine-0123456789', 'x', 1),
            self.note('m2', 'm2:stop-failure:abc', '', 1)])
        report = self.report()
        with mock.patch.object(ar, 'load_board', lambda: self.board()), mock.patch.object(ar, 'run', fake_run({('agent-notes', 'read'): (0, notes)})):
            rows = ar.collect_remote('ThinkPad', 6, report)
        self.assertEqual([(r['machine'], r['name']) for r in rows], [('Mac', 'fleet state'), ('Mac', 'monitor')])
        mon = rows[1]
        self.assertEqual((mon['state'], mon['doing'], mon['stale'], mon['asof']), ('unknown', 'read the cron results', True, int(NOW) - 30 * 3600))
        ar.set_idle(mon, 6, NOW)
        self.assertEqual(mon['idle'], 'unknown')
        self.assertIn('swarm snapshot none', rows[0]['doing'])

    def test_inventory_adds_only_unmatched_entries(self):
        existing = [ar.row('ThinkPad', 'EVPN', 'swarm long-lived agent'), ar.row('ThinkPad', 'security-claims', 'scheduled cron task'),
                    ar.row('Mac', 'Scheduler (Mac)', 'interactive session')]
        report = self.report()
        path = self.write(INV, INVENTORY)
        rows, checklist = ar.inventory_rows(path, 'ThinkPad', report, existing)
        names = sorted((r['machine'], r['name']) for r in rows)
        self.assertEqual(names, [('Mac', 'agentd (session manager)'), ('Mac', 'monitor'), ('Mac', 'subm-prs')])
        self.assertTrue(all(r['state'] == 'unknown' and r['stale'] for r in rows))
        self.assertEqual({c['name']: c['matched'] for c in checklist}['scheduler-mac'], True)
        self.assertEqual({c['name']: c['matched'] for c in checklist}['monitor'], False)


class Output(Base):
    def build(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        self.write('.local/state/fleet-staging/delegate-cron/catalog.yml', CATALOG)
        self.write(INV, INVENTORY)
        table = {('agentd', 'list'): (0, AGENTD), ('agent-swarm', 'status'): (0, json.dumps({'machine': 'box', 'signature': 'none', 'agents': []})),
                 ('delegate-cron', 'status'): (0, json.dumps({'trust': 'unsigned', 'tasks': {}, 'running': []})),
                 ('todo-here', 'list'): (0, json.dumps({'items': [{'id': 'fleet-sign', 'needs': ['YubiKey touch'], 'what': 'sign', 'age': '5m'}]}))}
        with mock.patch.object(ar, 'run', fake_run(table)), mock.patch.object(ar, 'load_board', side_effect=RuntimeError('no store')):
            return ar.build(6, str(self.tmp / INV), True)

    def test_report_lists_everything_and_never_invents(self):
        report = self.build()
        names = {(r['machine'], r['name']) for r in report['rows']}
        for want in (('ThinkPad', 'EVPN'), ('ThinkPad', 'Promotion'), ('ThinkPad', 'security-claims'), ('ThinkPad', 'jira-subm'),
                     ('Mac', 'monitor'), ('Mac', 'subm-prs'), ('Mac', 'scheduler-mac')):
            self.assertIn(want, names)
        self.assertEqual([r for r in report['rows'] if r['machine'] == 'Mac' and r['idle'] != 'unknown' and r['kind'] != 'machine job'], [])
        self.assertIn('unknown', dict(report['sources'])['shared notes: machine records'])
        self.assertEqual(report['owner_todo'][0]['id'], 'fleet-sign')
        self.assertTrue(any('not readable from here' in g for g in report['gaps']))

    def test_markdown_json_html(self):
        report = self.build()
        md = ar.render_md(report)
        self.assertIn('## ThinkPad (this machine, read live)', md)
        self.assertIn('## Mac (from shared notes and files, stale)', md)
        self.assertIn('as of ', md)
        self.assertIn('## Sources', md)
        self.assertEqual(json.loads(json.dumps(report))['idle_hours'], 6)
        page = ar.render_html(report)
        self.assertIn('<table>', page)
        self.assertNotIn('<script', page)

    def test_html_escapes_names(self):
        report = {'generated': 0, 'rows': [ar.row('ThinkPad', '<script>alert(1)</script>', 'interactive session')], 'sources': [('a<b', 'c')], 'gaps': []}
        page = ar.render_html(report)
        self.assertNotIn('<script>', page)
        self.assertIn('&lt;script&gt;', page)

    def test_table_cells_cannot_break_the_table(self):
        self.assertEqual(ar.cell('a | b'), 'a \\| b')


class EndToEnd(Base):
    def test_cli_with_fake_tools_writes_html_0600(self):
        bindir = self.tmp / 'bin'
        bindir.mkdir()
        for name, out in (('agentd', AGENTD), ('claude', '[]'), ('agent-swarm', '{}'), ('delegate-cron', '{}'), ('todo-here', '{"items": []}')):
            tool = bindir / name
            tool.write_text(f"#!/bin/sh\ncat <<'EOF'\n{out}\nEOF\n")
            tool.chmod(0o755)
        env = {'HOME': str(self.tmp), 'PATH': f'{bindir}:/usr/bin:/bin'}
        page = self.tmp / 'out.html'
        done = subprocess.run([sys.executable, '-I', str(SCRIPT), '--json', '--html', str(page), '--inventory', '', '--no-remote'],
                              capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        data = json.loads(done.stdout)
        self.assertTrue(any(r['name'] == 'Scheduler' for r in data['rows']))
        self.assertEqual(oct(page.stat().st_mode & 0o777), '0o600')
        bad = subprocess.run([sys.executable, '-I', str(SCRIPT), '--idle-hours', '0'], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(bad.returncode, 2)

    def test_makefile_target(self):
        make = (ROOT / 'Makefile').read_text()
        self.assertIn('agents-report', ''.join(make.splitlines(True)[:12]))
        self.assertIn('\nagents-report: guard-not-root\n', make)
        self.assertIn('scripts/agents-report.py', make)


HDR1 = AGENTD.splitlines()[0] + '\n'
HDR2 = 'TOOL    ACCOUNT            ID       SESSION                        STATE    STARTED              AGE   PID      REPO               DIR\n'
ROW1 = 'claude-personal-s1   running   yes    2026-12-16T02:30:00Z 9d    0m    {pair}        {title}   /home/u/wt/s1/  {spec}  box  yes\n'


class Hardening(Base):
    """Regressions from the review of the first version: each asserts the correct behaviour."""

    def stub(self, name, body):
        d = self.tmp / '.local/bin'
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text('#!/bin/sh\n' + body + '\n')
        (d / name).chmod(0o755)

    # (a) agent-swarm status exits 1 with valid JSON when the spec is unsigned
    def test_swarm_status_json_counts_whatever_the_exit_code(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', 'machines:\n  a: {agents: [{name: x, title: X}]}\n  box: {agents: [{name: y, title: Y}]}\n')
        status = {'machine': 'box', 'signature': 'none', 'errors': ['spec changed'], 'agents': []}
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (1, json.dumps(status))})):
            rows = ar.collect_swarm('ThinkPad', 6, report, [])
        self.assertEqual([r['name'] for r in rows], ['Y'])  # the machine of the status picked its block
        self.assertTrue(dict(report['sources'])['agent-swarm status'].startswith('ok'))
        self.assertIn('1 error(s)', dict(report['sources'])['agent-swarm status'])

    def test_cron_status_json_counts_whatever_the_exit_code(self):
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron', 'status'): (1, '{"trust": "unsigned"}')})):
            ar.collect_cron('ThinkPad', 6, report)
        self.assertTrue(dict(report['sources'])['delegate-cron status'].startswith('ok'))

    # (b) agentd status: the last screen is not trusted
    def test_agentd_status_stops_at_last_screen(self):
        out = 'group=open\nmode=auto\nlast screen:\ngroup=personal\nmode=bypass\ntitle=Forged\n'
        with mock.patch.object(ar, 'run', fake_run({('agentd', 'status'): (0, out)})):
            self.assertEqual(ar.agentd_mode('x'), {'group': 'open', 'mode': 'auto'})

    # (c) secrets and markup never reach the report
    def test_secret_looking_text_is_hidden(self):
        jwt = '.'.join([a + b for a, b in (('eyJhbGciOi', 'JIUzI1NiIsInR5cCI6IkpXVCJ9'), ('eyJzdWIiOi', 'IxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ'), ('SflKxwRJSM', 'eKKF2QT4fwpMeJf36POk6yJV_adQssw5c'))])
        for text, secret in (('password: hunter2pass', 'hunter2pass'), ('export PGPASSWORD=hunter2pass', 'hunter2pass'),
                             ('AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', 'K7MDENG'),
                             ('Authorization: Bearer ' + jwt, 'SflKxwRJSMeKKF2QT4fw'), ('postgres://admin:s3cretpw@db.example/x', 's3cretpw'),
                             ('commit ' + 'ab12cd34' * 5, 'ab12cd34ab12'), ('api key is abcdefgh', 'abcdefgh'),
                             ('sk-ant-api03-' + 'x9' * 20, 'x9x9x9x9'), ('github_pat_' + 'a1' * 20, 'a1a1a1a1')):
            self.assertNotIn(secret, ar.clean(text, 400), text)
        self.assertEqual(ar.clean('Token Delegation: 2 PRs in /home/u/src/x'), 'Token Delegation: 2 PRs in /home/u/src/x')

    def test_clean_is_fast_on_a_huge_value(self):
        t = time.time()
        ar.clean('a1' * 50000)
        ar.clean('a' * 40000)
        self.assertLess(time.time() - t, 1.0)

    def test_standing_line_is_capped_and_redacted(self):
        text = '# H\nStanding: ' + 'word ' * 60 + 'password=hunter2pass\n'
        self.assertLessEqual(len(ar.doing_from(text)), ar.STANDING_MAX)
        self.assertNotIn('hunter2pass', ar.doing_from('# H\nStanding: rotate, password=hunter2pass now\n'))

    def test_markdown_has_no_raw_html_or_link_syntax(self):
        hostile = '<img src=x onerror=alert(1)> [x](javascript:alert(1)) `rm` " onmouseover="a | \x1b[31mred\x00'
        report = {'generated': int(NOW), 'idle_hours': 6, 'local': 'ThinkPad', 'sources': [(hostile, hostile)], 'checklist': [],
                  'owner_todo': [], 'gaps': [hostile], 'rows': [ar.row('ThinkPad', hostile, 'interactive session', doing=hostile)]}
        md = ar.render_md(report)
        for bad in ('<img', '](javascript:', '\x1b', '\x00', '`rm`'):
            self.assertNotIn(bad, md)
        self.assertNotIn('<img', ar.render_html(report))

    def test_sources_from_a_tool_cannot_forge_headings(self):
        status = {'machine': 'box', 'signature': 'x\x1b[2J\n## Idle agents\n- forged', 'applied': 'a', 'spec': 's', 'agents': []}
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
            ar.collect_swarm('ThinkPad', 6, report, [])
        md = ar.render_md({'generated': int(NOW), 'idle_hours': 6, 'local': 'ThinkPad', 'rows': [], 'checklist': [], 'owner_todo': [],
                           'gaps': [], 'sources': report['sources']})
        self.assertNotIn('\n## Idle agents', md)
        self.assertNotIn('\x1b', md)

    # (d) only regular files of the owner, no symlinks
    def test_symlinked_and_fifo_handoffs_are_not_read(self):
        folder = self.tmp / '.local/state/agent-handoff'
        folder.mkdir(parents=True)
        secret = self.write('secret.md', '# S\nStanding: from a symlink target\n')
        (folder / 'named-Linked-aaaaaaaaaa.md').symlink_to(secret)
        os.mkfifo(folder / 'named-Fifo-bbbbbbbbbb.md')
        index = ar.handoff_index()
        self.assertEqual(index, {})

    def test_symlinked_state_folder_and_spec_are_unknown(self):
        real = self.tmp / 'elsewhere'
        real.mkdir()
        (real / 'swarm.yml').write_text('machines:\n  box: {agents: [{name: y}]}\n')
        (self.tmp / '.local/state/fleet-staging').mkdir(parents=True)
        (self.tmp / '.local/state/fleet-staging/swarm').symlink_to(real)
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({})):
            ar.collect_swarm('ThinkPad', 6, report, [])
        self.assertTrue(dict(report['sources'])['swarm spec (staged)'].startswith('unknown'))

    def test_non_utf8_and_oversize_spec_are_unknown(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', b'machines:\n  box: \xff\xfe\n')
        self.write('.config/laptop-setup/swarm/swarm.yml', 'x: ' + 'y' * (ar.MAX_FILE + 10))
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({})):
            ar.collect_swarm('ThinkPad', 6, report, [])
        for tag in ('staged', 'installed'):
            self.assertTrue(dict(report['sources'])[f'swarm spec ({tag})'].startswith('unknown'), tag)

    def test_inventory_must_be_in_the_results_folder_or_the_repo_and_not_a_link(self):
        outside = self.write('outside.md', INVENTORY)
        self.assertIsNone(ar.read_inventory(outside)[0])
        self.assertIn('refused', ar.read_inventory(outside)[2])
        link = self.tmp / '.local/state/agent-start/results/link.md'
        link.parent.mkdir(parents=True)
        link.symlink_to(outside)
        self.assertIsNone(ar.read_inventory(link)[0])
        self.assertIn('refused', ar.read_inventory(self.tmp / '.local/state/agent-start/results/../../x.md')[2])
        good = self.write(INV, INVENTORY)
        self.assertIsNotNone(ar.read_inventory(good)[0])
        self.assertEqual(ar.read_inventory(self.tmp / '.local/state/agent-start/results/none.md')[2], 'absent')

    def test_missing_inventory_is_reported_absent(self):
        with mock.patch.object(ar, 'run', fake_run({})), mock.patch.object(ar, 'load_board', side_effect=RuntimeError('x')):
            report = ar.build(6, 'auto', True)
        self.assertTrue(dict(report['sources'])['inventory checklist'].startswith('absent'))

    # (e) the HTML file
    def cli(self, *args, stubs=True):
        if stubs:
            for name, out in (('agentd', AGENTD), ('claude', '[]'), ('agent-swarm', '{}'), ('delegate-cron', '{}'),
                              ('todo-here', '{"items": []}'), ('systemctl', '[]')):
                self.stub(name, f"printf '%s\\n' '{out}'" if '\n' not in out else f"cat <<'EOF'\n{out}\nEOF")
        env = {'HOME': str(self.tmp), 'PATH': '/usr/bin:/bin'}
        return subprocess.run([sys.executable, '-I', str(SCRIPT), '--inventory', '', '--no-remote', *args], capture_output=True, text=True,
                              env=env, timeout=120)

    def test_html_existing_world_readable_file_ends_0600(self):
        page = self.write('page.html', 'old')
        page.chmod(0o644)
        done = self.cli('--html', str(page))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(oct(page.stat().st_mode & 0o777), '0o600')
        self.assertIn('<table>', page.read_text())
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.endswith('.tmp')], [])

    def test_html_symlink_target_is_not_written_through(self):
        victim = self.write('victim.txt', 'precious\n')
        link = self.tmp / 'out.html'
        link.symlink_to(victim)
        self.cli('--html', str(link))
        self.assertEqual(victim.read_text(), 'precious\n')
        self.assertFalse(link.is_symlink())

    def test_html_render_failure_leaves_the_old_file(self):
        page = self.write('page.html', 'old report')
        with mock.patch.object(ar, 'build', lambda *a: {'generated': 0, 'rows': [], 'sources': [], 'gaps': []}), \
                mock.patch.object(ar, 'render_html', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                ar.main(['--html', str(page)])
        self.assertEqual(page.read_text(), 'old report')

    def test_html_unwritable_path_is_an_error_not_a_traceback(self):
        done = self.cli('--html', str(self.tmp / 'no/such/dir/x.html'))
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn('Traceback', done.stderr)

    # (f) unknown is never idle
    def test_unknown_state_and_odd_times_are_never_idle(self):
        self.write('.local/state/agent-handoff/named-Ghost-aaaaaaaaaa.md', '# G\nStanding: x\n', mtime=NOW - 8 * 86400)
        text = HDR1 + '\n' + HDR2 + ('claude  .claude            e218d54b Ghost                          unknown  '
                                    '2026-12-08T14:08:47Z 17d   18411    repo               /home/u/r\n')
        with mock.patch.object(ar, 'run', fake_run({('agentd', 'list'): (0, text)})):
            rows = ar.collect_sessions('ThinkPad', 6, self.report())
        ar.set_idle(rows[0], 6, NOW)
        self.assertEqual((rows[0]['state'], rows[0]['idle']), ('unknown', 'unknown'))
        for last in (NOW + 86400, float('nan'), 1e20, NOW * 1000):
            r = ar.row('ThinkPad', 'x', 'interactive session', state='running', last=last)
            ar.set_idle(r, 6, NOW)
            self.assertEqual(r['idle'], 'unknown', last)
        r = ar.row('ThinkPad', 'x', 'interactive session', state='running', last=NOW - 6 * 3600)
        ar.set_idle(r, 6, NOW)
        self.assertEqual(r['idle'], 'active')  # IDLE is older than the limit, not equal to it

    def test_unreadable_session_list_makes_swarm_rows_unknown(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        status = {'machine': 'box', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'evpn'}]}
        for list_out in ((None, 'agentd is not installed'), (0, 'Error: something changed\n')):
            report = self.report()
            with mock.patch.object(ar, 'run', fake_run({('agentd', 'list'): list_out, ('agent-swarm', 'status'): (0, json.dumps(status))})):
                sessions = ar.collect_sessions('ThinkPad', 6, report)
                rows = ar.collect_swarm('ThinkPad', 6, report, sessions)
            self.assertEqual({r['state'] for r in rows}, {'unknown'}, list_out)
            self.assertTrue(dict(report['sources'])['agentd list'].startswith('unknown'))

    def test_lines_agentd_list_could_not_parse_make_swarm_rows_unknown(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        bad = HDR1 + 'this line does not look like a row\n'
        status = {'machine': 'box', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'evpn'}]}
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({('agentd', 'list'): (0, bad), ('agent-swarm', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_swarm('ThinkPad', 6, report, ar.collect_sessions('ThinkPad', 6, report))
        self.assertEqual({r['state'] for r in rows}, {'unknown'})
        self.assertIn('not understood', dict(report['sources'])['agentd list'])

    # (g) wrong shapes and bad bytes
    def test_wrong_json_shapes_give_unknown_not_a_crash(self):
        for out in ('5', 'null', '[1]', '{"a": 1}', '"x"'):
            for tool, call in (('claude', lambda: ar.claude_sessions()),
                               ('agent-swarm', lambda: ar.collect_swarm('ThinkPad', 6, self.report(), [])),
                               ('delegate-cron', lambda: ar.collect_cron('ThinkPad', 6, self.report())),
                               ('todo-here', lambda: ar.collect_owner_todo(self.report()))):
                with mock.patch.object(ar, 'run', fake_run({(tool,): (0, out)})):
                    call()
        for out in ('{"items": 5}', '{"items": [{"id": "x", "needs": [1, 2]}]}', '[]'):
            with mock.patch.object(ar, 'run', fake_run({('todo-here',): (0, out)})):
                ar.collect_owner_todo(self.report())
        table = {('systemctl', '--user', 'list-timers'): (0, '{"unit": "x"}'), ('systemctl', '--user', 'list-units'): (0, '[]')}
        with mock.patch.object(ar, 'run', fake_run(table)), mock.patch.object(ar.platform, 'system', lambda: 'Linux'):
            self.assertEqual(ar.collect_jobs('ThinkPad', self.report()), [])
        self.write('.config/laptop-setup/delegate-cron/catalog.yml', 'tasks:\n  - {id: t1, cron: "* * * * *"}\n')
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron',): (0, json.dumps({'trust': 'ok', 'tasks': [1], 'running': 3}))})):
            self.assertEqual(ar.collect_cron('ThinkPad', 6, self.report())[0]['state'], 'waiting')

    def test_todo_needs_string_is_not_split_into_letters(self):
        with mock.patch.object(ar, 'run', fake_run({('todo-here',): (0, '{"items": [{"id": "x", "needs": "root"}]}')})):
            self.assertEqual(ar.collect_owner_todo(self.report())[0]['needs'], 'root')

    def test_non_string_spec_values_are_unknown(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml',
                   'a: &a [x, x, x]\nmachines:\n  box:\n    agents:\n      - {name: n, title: [*a], pair: *a, content: 5, mode: *a}\n')
        with mock.patch.object(ar, 'run', fake_run({})):
            row = ar.collect_swarm('ThinkPad', 6, self.report(), [])[0]
        self.assertEqual((row['name'], row['account'], row['content'], row['posture']), ('n', 'unknown', 'unknown', 'unknown'))

    def test_invalid_utf8_output_is_shown_with_a_gap_line(self):
        self.stub('binout', "printf 'ok \\377\\376 bad\\n'")
        ar.DECODE_ISSUES.clear()
        rc, text = ar.run(['binout'])
        self.assertEqual(rc, 0)
        self.assertIn('bad', text)
        self.assertIn('binout', ar.DECODE_ISSUES)
        report = {'local': 'ThinkPad', 'rows': [], 'sources': []}
        self.assertTrue(any('not valid UTF-8' in g for g in ar.gaps(report)))
        ar.DECODE_ISSUES.clear()

    def test_a_hung_tool_and_its_children_are_cut_at_the_timeout(self):
        self.stub('hang', 'sleep 60 & sleep 60')
        t = time.time()
        rc, _ = ar.run(['hang'], timeout=2)
        self.assertIsNone(rc)
        self.assertLess(time.time() - t, 10)

    def test_detached_pipe_holder_cannot_extend_the_timeout(self):
        self.stub('detach', f'''exec "{sys.executable}" -c 'import subprocess, time
subprocess.Popen(["sleep", "2"], start_new_session=True)
time.sleep(5)' ''')
        start = time.monotonic()
        self.assertIsNone(ar.run(['detach'], timeout=0.4)[0])
        self.assertLess(time.monotonic() - start, 1.6)

    def test_the_overall_deadline_cuts_later_calls(self):
        self.stub('quick', 'echo hi')
        with mock.patch.object(ar, 'DEADLINE', time.monotonic() - 1):
            rc, why = ar.run(['quick'])
        self.assertIsNone(rc)
        self.assertIn('time limit', why)

    def test_many_sessions_cannot_add_up_to_minutes(self):
        lines = HDR1 + ''.join(ROW1.format(pair='claude/personal', title=f'T{i:02d}', spec='-') for i in range(30))
        calls = []

        def run(cmd, timeout=20):
            calls.append(timeout)
            return (0, lines) if cmd[:2] == ['agentd', 'list'] else (None, 'x')
        with mock.patch.object(ar, 'run', run):
            ar.collect_sessions('ThinkPad', 6, self.report())
        self.assertLessEqual(sum(calls), 120)

    def test_every_source_unknown_exits_non_zero(self):
        done = self.cli(stubs=False)
        self.assertEqual(done.returncode, 1)
        self.assertIn('every source was unreadable', done.stderr)
        self.assertIn('unknown', done.stdout)

    # (i) table formats
    def test_second_table_ids_and_swarm_keep_rows(self):
        text = HDR1 + ROW1.format(pair='claude/personal+swarm+keep', title='Kept', spec='-') + '\n' + HDR2 + \
            'claude  .claude            0123456789abcdef-0123 Long Id                        busy     2026-12-08T14:05:03Z 17d   14895    repo               /home/u/dir with space\n' + \
            'codex   .codex             -        -                              busy     -                    -     4242     repo               /home/u/r\n'
        stats = {}
        first, second = ar.parse_agentd(text, stats)
        self.assertEqual(stats['dropped'], 0)
        self.assertEqual([s['id'] for s in second], ['0123456789abcdef-0123', '-'])
        self.assertEqual(second[0]['dir'], '/home/u/dir with space')
        with mock.patch.object(ar, 'run', fake_run({('agentd', 'list'): (0, text)})):
            rows = ar.collect_sessions('ThinkPad', 6, self.report())
        kept = next(r for r in rows if r['name'] == 'Kept')
        self.assertEqual((kept['kind'], kept['account']), ('swarm long-lived agent', 'claude/personal'))
        self.assertTrue(any(r['name'] == 'codex session' for r in rows))

    def test_swarm_session_with_keep_is_not_called_outside(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        text = HDR1 + ROW1.format(pair='claude/personal+swarm+keep', title='Scheduler-personal', spec='-')
        report = self.report()
        status = {'machine': 'box', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'scheduler'}]}
        with mock.patch.object(ar, 'run', fake_run({('agentd', 'list'): (0, text), ('agent-swarm', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_swarm('ThinkPad', 6, report, ar.collect_sessions('ThinkPad', 6, report))
        self.assertIn('started by the swarm', next(r for r in rows if r['name'] == 'Scheduler')['reason'])

    def test_headless_runs_table_is_counted_not_read(self):
        text = HDR1 + ROW1.format(pair='claude/personal', title='One', spec='-') + '\nRuns (agentd run):\nID  AGE  STATE  RESULT\nr1  5m  ok  /x\n'
        report = self.report()
        with mock.patch.object(ar, 'run', fake_run({('agentd', 'list'): (0, text)})):
            ar.collect_sessions('ThinkPad', 6, report)
        self.assertIn('1 headless run(s)', dict(report['sources'])['agentd list'])

    # shared notes: machine labels come from the machine id when the OS is the same
    def test_other_machine_with_the_same_os_is_not_this_machine(self):
        board = type('B', (), {'machines': staticmethod(lambda: {'m1': (int(NOW), {'os': 'Linux'}), 'm2': (int(NOW), {'os': 'Linux'})}),
                               'this_machine': staticmethod(lambda: 'm1'), 'fleet_line': staticmethod(lambda s: 'x')})
        with mock.patch.object(ar, 'load_board', lambda: board), mock.patch.object(ar, 'run', fake_run({})):
            rows = ar.collect_remote('ThinkPad', 6, self.report())
        self.assertEqual({r['machine'] for r in rows}, {'other machine m2'})

    def test_remote_note_with_nan_time_does_not_crash(self):
        board = type('B', (), {'machines': staticmethod(lambda: {'m1': (int(NOW), {'os': 'Linux'}), 'm2': (float('nan'), {'os': 'Darwin'})}),
                               'this_machine': staticmethod(lambda: 'm1'), 'fleet_line': staticmethod(lambda s: 'x')})
        note = '{"author": "m2", "id": "m2:named-a-0123456789", "ts": NaN, "payload": {"text": "Standing: y"}}'
        with mock.patch.object(ar, 'load_board', lambda: board), mock.patch.object(ar, 'run', fake_run({('agent-notes', 'read'): (0, note)})):
            rows = ar.collect_remote('ThinkPad', 6, self.report())
            for r in rows:
                ar.set_idle(r, 6, NOW)
        self.assertEqual({r['idle'] for r in rows}, {'unknown'})

    # the cron and systemd states come from the sources
    def test_staged_only_cron_task_is_not_scheduled_and_timer_state_is_read(self):
        self.write('.local/state/fleet-staging/delegate-cron/catalog.yml', CATALOG)
        self.write('.config/laptop-setup/delegate-cron/catalog.yml', CATALOG.replace('  - {id: jira-subm', '  # {id: jira-subm'))
        with mock.patch.object(ar, 'run', fake_run({('delegate-cron',): (0, json.dumps({'trust': 'ok', 'tasks': {}, 'running': []}))})):
            by = {r['name']: r for r in ar.collect_cron('ThinkPad', 6, self.report())}
        self.assertEqual(by['security-claims']['state'], 'waiting')
        timers = [{'unit': 'agentd-x.timer', 'activates': 'agentd-x.service', 'last': 0, 'next': 0}]
        units = [{'unit': 'agentd-x.timer', 'active': 'inactive', 'sub': 'dead'}, {'unit': 'agentd-y.service', 'active': 'active', 'sub': 'running'}]
        table = {('systemctl', '--user', 'list-timers'): (0, json.dumps(timers)), ('systemctl', '--user', 'list-units'): (0, json.dumps(units))}
        with mock.patch.object(ar, 'run', fake_run(table)), mock.patch.object(ar.platform, 'system', lambda: 'Linux'):
            by = {r['name']: r for r in ar.collect_jobs('ThinkPad', self.report())}
        self.assertEqual(by['agentd-x']['state'], 'stopped')
        self.assertEqual(by['agentd-y']['state'], 'running')  # a service without an @ is listed too
        # a oneshot service that is doing its work is activating/start, not active/running
        timers = [{'unit': 'agentd-one.timer', 'activates': 'agentd-one.service', 'last': 0, 'next': 0}]
        units = [{'unit': 'agentd-one.timer', 'active': 'active', 'sub': 'waiting'}, {'unit': 'agentd-one.service', 'active': 'activating', 'sub': 'start'},
                 {'unit': 'agentd-z.service', 'active': 'activating', 'sub': 'start'}]
        table = {('systemctl', '--user', 'list-timers'): (0, json.dumps(timers)), ('systemctl', '--user', 'list-units'): (0, json.dumps(units))}
        with mock.patch.object(ar, 'run', fake_run(table)), mock.patch.object(ar.platform, 'system', lambda: 'Linux'):
            by = {r['name']: r for r in ar.collect_jobs('ThinkPad', self.report())}
        self.assertEqual(by['agentd-one']['state'], 'running')
        self.assertEqual(by['agentd-z']['state'], 'running')


class MakefileArgs(unittest.TestCase):
    def make(self, *args):
        return subprocess.run(['make', '-s', 'agents-report', *args], cwd=ROOT, capture_output=True, text=True, timeout=120,
                              env={'PATH': os.environ['PATH'], 'HOME': os.environ.get('HOME', '/')})

    def test_values_are_validated_before_any_recipe(self):
        for args, message in ((['FORMAT=xml'], 'FORMAT takes markdown or json'), (['IDLE_HOURS=1x'], 'IDLE_HOURS takes digits only'),
                              (['HTML=$(shell id)'], 'HTML takes a plain file path'), (["HTML=a'b"], 'HTML takes a plain file path'),
                              (['HTML=a`b'], 'HTML takes a plain file path')):
            done = self.make(*args)
            self.assertNotEqual(done.returncode, 0, args)
            self.assertIn(message, done.stderr, args)

    def test_every_phony_name_is_a_defined_target(self):
        """A joined or misspelled name in .PHONY (worktree-prepagents-report) silently drops both targets from it."""
        text = (ROOT / 'Makefile').read_text()
        block = re.search(r'^\.PHONY:(.*?)\n(?!\s)', text, re.S | re.M).group(1).replace('\\\n', ' ')
        defined = set()
        for line in text.splitlines():
            found = re.match(r'^([A-Za-z0-9_.%-][^:=#\s]*(?:\s+[^:=#\s]+)*)\s*::?(?!=)', line)
            if found:
                defined.update(found.group(1).split())
        self.assertEqual([name for name in block.split() if name not in defined], [])
        self.assertIn('agents-report', block.split())


if __name__ == '__main__':
    unittest.main()
