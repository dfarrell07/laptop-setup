#!/usr/bin/env python3
"""scripts/fleet-sign.py (make fleet-sign): the owner's one command that installs and signs the staged scheduler catalog and
agent-swarm spec. A temporary home, a fake `make`, `delegate-cron` and `agent-swarm` (they log their arguments); no key, no touch."""
from datetime import datetime
import importlib.util
import io
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('fleet_sign', ROOT / 'scripts/fleet-sign.py')
fs = importlib.util.module_from_spec(_spec)
sys.modules['fleet_sign'] = fs
_spec.loader.exec_module(fs)

PUB = 'sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAIFAKEBLOBFAKEBLOBFAKEBLOBFAKEBLOBFAKEBLOBFAKE test-key'
FAKE_TOOL = '#!/bin/sh\necho "$(basename "$0") $*" >> "$FLEET_LOG"\n[ "$(basename "$0") $1" = "${FLEET_FAIL:-none}" ] && exit 3\nexit 0\n'


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='fleet-sign-test.'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / 'home'
        self.root = self.tmp / 'repo'
        self.root.mkdir()
        self.config = self.root / 'config.yml'
        self.config.write_text('profile: work\ndelegate_cron_enabled: false\n')
        bin_dir = self.home / '.local/bin'
        bin_dir.mkdir(parents=True)
        for name in ('delegate-cron', 'agent-swarm', 'make'):
            (bin_dir / name).write_text(FAKE_TOOL)
            (bin_dir / name).chmod(0o755)
        self.log = self.tmp / 'calls.log'
        self.log.write_text('')
        os.environ['FLEET_LOG'] = str(self.log)
        os.environ.pop('FLEET_FAIL', None)
        self.addCleanup(os.environ.pop, 'FLEET_LOG', None)
        self.addCleanup(os.environ.pop, 'FLEET_FAIL', None)
        ssh = self.home / '.ssh'
        ssh.mkdir()
        (ssh / 'id_ed25519_sk').write_text('handle\n')
        (ssh / 'id_ed25519_sk.pub').write_text(PUB + '\n')
        stage = self.home / '.local/state/fleet-staging'
        (stage / 'delegate-cron/prompts').mkdir(parents=True)
        (stage / 'swarm/prompts').mkdir(parents=True)
        (stage / 'delegate-cron/catalog.yml').write_text('tasks:\n  - cron: "@LIVE_PROOF@"\n')
        (stage / 'delegate-cron/prompts/review.md').write_text('review\n')
        (stage / 'swarm/swarm.yml').write_text('agents: []\n')
        (stage / 'swarm/prompts/a.md').write_text('a\n')
        self.stage = stage
        self.out = []

    def go(self, *extra, answer='yes', tty=True, now=None):
        return fs.main(['--key', str(self.home / '.ssh/id_ed25519_sk.pub'), *extra], tty=tty, ask=lambda _prompt: answer,
                       out=self.out.append, home=self.home, root=self.root, make=str(self.home / '.local/bin/make'),
                       now=now or datetime(2026, 12, 15, 23, 50))

    def calls(self):
        return self.log.read_text().splitlines()

    def text(self):
        return '\n'.join(self.out)


class FleetSign(Case):
    def test_happy_path_installs_signs_and_reports_one_line(self):
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('tasks: []\n')
        self.assertEqual(self.go(), 0, self.text())
        base = self.home / '.config/laptop-setup'
        self.assertEqual((base / 'swarm/swarm.yml').read_text(), 'agents: []\n')
        self.assertEqual((base / 'delegate-cron/prompts/review.md').read_text(), 'review\n')
        self.assertEqual(stat.S_IMODE((base / 'delegate-cron/catalog.yml').stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((base / 'swarm').stat().st_mode), 0o700)
        key = str(self.home / '.ssh/id_ed25519_sk')
        self.assertEqual([c.split(' ', 1)[0] + ' ' + c.split(' ')[1] for c in self.calls()],
                         ['make apply', 'make apply', 'make apply', 'delegate-cron validate', 'delegate-cron sign',
                          'delegate-cron verify', 'make apply', 'delegate-cron check', 'agent-swarm validate', 'agent-swarm sign',
                          'agent-swarm apply'])
        self.assertIn(f'delegate-cron sign --key {key}', self.calls())
        self.assertIn(f'agent-swarm sign --key {key}', self.calls())
        self.assertIn('make apply CHUNK=agents_swarm NOKEY=1 NOSUDO=1', self.calls())
        self.assertEqual(self.calls().count('make apply CHUNK=delegate_cron NOKEY=1 NOSUDO=1'), 2, 'again after the signature')
        config = self.config.read_text()
        self.assertIn('delegate_cron_enabled: true', config)
        self.assertIn('agent_swarm_enabled: true', config)
        self.assertIn(f'  - "{PUB}"', config)
        self.assertEqual(self.out[-1].startswith('fleet-sign: OK'), True, self.text())

    def test_a_nested_prompts_folder_such_as_elastic_is_installed_whole(self):
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('tasks: []\nsettings: {elastic: true}\n')
        elastic = self.stage / 'delegate-cron/prompts/elastic'
        elastic.mkdir()
        for i in range(39):
            (elastic / f'{i:02d}-task.txt').write_text(f'elastic {i}\n')
        self.assertEqual(self.go(), 0, self.text())
        installed = self.home / '.config/laptop-setup/delegate-cron/prompts/elastic'
        self.assertEqual(sorted(p.name for p in installed.iterdir()), sorted(p.name for p in elastic.iterdir()))
        self.assertEqual((installed / '07-task.txt').read_text(), 'elastic 7\n')
        self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((installed / '07-task.txt').stat().st_mode), 0o600)

    def test_an_elastic_folder_outside_prompts_is_refused(self):
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('tasks: []\n')
        (self.stage / 'delegate-cron/elastic').mkdir()
        (self.stage / 'delegate-cron/elastic/a.txt').write_text('x')
        self.assertEqual(self.go(), 2)

    def test_the_shown_bytes_are_the_installed_bytes(self):
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('tasks: []\n')
        shown = fs.sha(b'tasks: []\n')[:16]
        self.go()
        self.assertIn(shown, self.text())

    def test_a_refusal_or_no_changes_nothing(self):
        before = self.config.read_text()
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('tasks: []\n')
        self.assertEqual(self.go(answer='no'), 2)
        self.assertEqual(self.go(tty=False), 2)
        (self.home / '.ssh/id_ed25519_sk.pub').write_text('ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI test\n')
        self.assertEqual(self.go(), 2)
        self.assertEqual(self.config.read_text(), before)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.home / '.config').exists())

    def test_a_staged_symlink_or_stray_file_is_refused(self):
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('tasks: []\n')
        (self.stage / 'swarm/evil.yml').symlink_to('/etc/passwd')
        self.assertEqual(self.go(), 2)
        (self.stage / 'swarm/evil.yml').unlink()
        (self.stage / 'swarm/extra.sh').write_text('x')
        self.assertEqual(self.go(), 2)
        self.assertEqual(self.calls(), [])

    def test_live_proof_fills_the_cron_time_forty_minutes_ahead(self):
        self.assertEqual(self.go(now=datetime(2026, 12, 15, 23, 50)), 0, self.text())
        catalog = (self.home / '.config/laptop-setup/delegate-cron/catalog.yml').read_text()
        self.assertEqual(catalog, 'tasks:\n  - cron: "30 0 16 12 *"\n')
        self.assertIn('"30 0 16 12 *"', self.text())
        self.assertIn('@LIVE_PROOF@', (self.stage / 'delegate-cron/catalog.yml').read_text(), 'staging is not rewritten')

    def test_another_placeholder_stays_refused_even_beside_live_proof(self):
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('a: "@LIVE_PROOF@"\nb: "@OTHER_THING@"\n')
        self.assertEqual(self.go(), 2)
        self.assertIn('@OTHER_THING@', self.text())
        self.assertEqual(self.calls(), [])

    def test_a_failed_step_stops_and_names_it(self):
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('tasks: []\n')
        os.environ['FLEET_FAIL'] = 'delegate-cron validate'
        self.assertEqual(self.go(), 1)
        self.assertIn('FAILED at delegate-cron validate', self.text())
        self.assertFalse(any(c.startswith('agent-swarm') for c in self.calls()))
        self.assertFalse(any('sign' in c for c in self.calls()))

    def test_ssh_askpass_is_never_used(self):
        self.stage.joinpath('delegate-cron/catalog.yml').write_text('tasks: []\n')
        (self.home / '.local/bin/delegate-cron').write_text(
            '#!/bin/sh\necho "$(basename "$0") $1 askpass=$SSH_ASKPASS_REQUIRE" >> "$FLEET_LOG"\n')
        self.go()
        self.assertIn('delegate-cron sign askpass=never', self.calls())


class ConfigEdits(unittest.TestCase):
    def test_add_signer_to_an_empty_list_a_missing_key_and_an_existing_list(self):
        sk = PUB
        self.assertIn(f'agent_swarm_allowed_signers:\n  - "{sk}"\n', fs.add_signer('profile: work\n', sk))
        self.assertIn(f'agent_swarm_allowed_signers:\n  - "{sk}"\n', fs.add_signer('agent_swarm_allowed_signers: []\n', sk))
        other = 'agent_swarm_allowed_signers:\n  - "sk-ssh-ed25519@openssh.com AAAAother x"\nprofile: work\n'
        added = fs.add_signer(other, sk)
        self.assertEqual(added.count(sk), 1)
        self.assertEqual(added.count('AAAAother'), 1)
        self.assertEqual(fs.add_signer(added, sk), added, 'idempotent')

    def test_an_inline_list_is_refused_rather_than_guessed(self):
        with self.assertRaises(fs.Refusal):
            fs.add_signer('agent_swarm_allowed_signers: ["a"]\n', PUB)

    def test_set_bool_replaces_or_appends(self):
        self.assertEqual(fs.set_bool('a: 1\nx: false\n', 'x'), 'a: 1\nx: true\n')
        self.assertEqual(fs.set_bool('a: 1\n', 'x'), 'a: 1\nx: true\n')


if __name__ == '__main__':
    unittest.main()
