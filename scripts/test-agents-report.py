#!/usr/bin/env python3
"""scripts/agents-report.py (make agents-report): the parsers, the idle rule, the sources on a fake home and the remote rows.
Fake tools and a temporary home; nothing is installed, signed or written outside the temporary folder."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('agents_report', ROOT / 'scripts/agents-report.py')
ar = importlib.util.module_from_spec(_spec)
sys.modules['agents_report'] = ar
_spec.loader.exec_module(ar)

NOW = 1798226000.0
SCRIPT = ROOT / 'scripts/agents-report.py'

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
        path.write_text(text)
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
        path = self.write('inv.md', INVENTORY)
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
        sessions = [ar.row('ThinkPad', 'EVPN', 'interactive session', state='running', last=NOW - 60, doing='working'),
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

    def test_swarm_started_session_is_not_called_outside(self):
        self.write('.local/state/fleet-staging/swarm/swarm.yml', SWARM_YML)
        sessions = [ar.row('ThinkPad', 'Scheduler', 'swarm long-lived agent', state='running', last=NOW)]
        status = {'machine': 'box', 'applied': 'abc', 'signature': 'ok', 'verified': True, 'agents': [{'name': 'scheduler'}, {'name': 'evpn'}]}
        with mock.patch.object(ar, 'run', fake_run({('agent-swarm', 'status'): (0, json.dumps(status))})):
            rows = ar.collect_swarm('ThinkPad', 6, self.report(), sessions)
        by = {r['name']: r for r in rows}
        self.assertIn('started by the swarm', by['Scheduler']['reason'])
        self.assertEqual(by['EVPN']['state'], 'stopped')
        self.assertEqual(by['Promotion']['state'], 'not started')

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
        units = [{'unit': 'agentd-upkeep.service', 'active': 'inactive', 'sub': 'dead'},
                 {'unit': 'laptop-auto-apply.service', 'active': 'failed', 'sub': 'failed'},
                 {'unit': 'agent-getty@codex-work.service', 'active': 'active', 'sub': 'running'}]
        table = {('systemctl', '--user', 'list-timers'): (0, json.dumps(timers)), ('systemctl', '--user', 'list-units'): (0, json.dumps(units))}
        with mock.patch.object(ar, 'run', fake_run(table)), mock.patch.object(ar.platform, 'system', lambda: 'Linux'):
            rows = ar.collect_jobs('ThinkPad', self.report())
        by = {r['name']: r for r in rows}
        self.assertEqual(set(by), {'agentd-upkeep', 'laptop-auto-apply', 'agent-getty@codex-work'})
        self.assertEqual(by['agentd-upkeep']['state'], 'running')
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
        path = self.write('inv.md', INVENTORY)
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
        self.write('inv.md', INVENTORY)
        table = {('agentd', 'list'): (0, AGENTD), ('agent-swarm', 'status'): (0, json.dumps({'machine': 'box', 'signature': 'none', 'agents': []})),
                 ('delegate-cron', 'status'): (0, json.dumps({'trust': 'unsigned', 'tasks': {}, 'running': []})),
                 ('todo-here', 'list'): (0, json.dumps({'items': [{'id': 'fleet-sign', 'needs': ['YubiKey touch'], 'what': 'sign', 'age': '5m'}]}))}
        with mock.patch.object(ar, 'run', fake_run(table)), mock.patch.object(ar, 'load_board', side_effect=RuntimeError('no store')):
            return ar.build(6, str(self.tmp / 'inv.md'), True)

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
        self.assertNotIn('|', ar.cell('a | b'))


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

    def test_makefile_target_and_test_list(self):
        make = (ROOT / 'Makefile').read_text()
        self.assertIn('agents-report', ''.join(make.splitlines(True)[:12]))
        self.assertIn('\nagents-report: guard-not-root\n', make)
        self.assertIn("scripts/test-agents-report.py", make)
        self.assertIn('scripts/agents-report.py', make)


if __name__ == '__main__':
    unittest.main()
