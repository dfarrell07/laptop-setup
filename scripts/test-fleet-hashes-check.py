#!/usr/bin/env python3
"""scripts/fleet-hashes-check.py: match, moved hashes, and "cannot tell" are three different answers, and the check runs the ref's own tree."""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('fleet_hashes_check', ROOT / 'scripts/fleet-hashes-check.py')
fhc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fhc)

CAT, SWARM, OTHER = 'a' * 64, 'b' * 64, 'c' * 64
PREVIEW = f'''fleet-sign-preview: what `make fleet-sign` would show now
NOTE: generation raised from 1 to 2
catalog sha256       {CAT}
swarm signing digest {SWARM}
make fleet-post-sign CATALOG={CAT} SWARM={SWARM}
'''
TODO = f'''dfarrell: other-item  [in person]  Something else
    run: true
    why: no hashes here
dfarrell: fleet-sign-thinkpad  [YubiKey touch]  Sign the fleet
    run: make fleet-sign KEY=k
    why: Screen must show catalog sha256 {CAT} and swarm digest {SWARM} (checked today)
dfarrell: fleet-sign-mac  [YubiKey touch]  Sign the Mac
    run: make fleet-sign KEY=k
    why: Screen must show catalog sha256 {OTHER} and swarm digest {OTHER}
'''


class Parse(unittest.TestCase):
    def test_the_preview_values_are_found(self):
        self.assertEqual(fhc.parse_preview(PREVIEW), (CAT, SWARM))

    def test_a_catalog_with_a_live_proof_placeholder_reads_the_stable_line(self):
        text = (f'catalog sha256 before the live-proof fill (generation bump applied): {CAT}  <- the value to compare\n'
                f'catalog sha256 as filled and signed: {OTHER}  (changes by the minute, do not compare)\nswarm signing digest {SWARM}\n')
        self.assertEqual(fhc.parse_preview(text), (CAT, SWARM))

    def test_a_refusal_is_not_a_hash(self):
        with self.assertRaises(fhc.Unknown):
            fhc.parse_preview('fleet-sign: refused, nothing changed: staging differs\n')

    def test_each_todo_item_gives_its_own_hashes(self):
        self.assertEqual(fhc.parse_todo(TODO, 'fleet-sign-thinkpad'), (CAT, SWARM))
        self.assertEqual(fhc.parse_todo(TODO, 'fleet-sign-mac'), (OTHER, OTHER))

    def test_a_missing_item_is_none_and_one_without_hashes_is_unknown(self):
        self.assertIsNone(fhc.parse_todo(TODO, 'fleet-sign-nothing'))
        with self.assertRaises(fhc.Unknown):
            fhc.parse_todo(TODO, 'other-item')


class Main(unittest.TestCase):
    def check(self, now, pinned=(CAT, SWARM)):
        out = []
        with mock.patch.object(fhc, 'preview_at', return_value=now), mock.patch.object(fhc, 'run'):
            code = fhc.main(['--catalog', pinned[0], '--swarm', pinned[1]], out=out.append)
        return code, '\n'.join(out)

    def test_equal_hashes_exit_zero(self):
        code, text = self.check((CAT, SWARM))
        self.assertEqual(code, 0, text)
        self.assertIn('OK', text)

    def test_a_moved_catalog_exits_one_and_prints_both_new_values(self):
        code, text = self.check((OTHER, SWARM))
        self.assertEqual(code, 1)
        self.assertIn(f'catalog sha256: pinned {CAT}', text)
        self.assertNotIn('MOVED swarm', text)
        self.assertIn(f'catalog sha256 {OTHER} and swarm digest {SWARM}', text)

    def test_a_moved_swarm_digest_exits_one(self):
        code, text = self.check((CAT, OTHER))
        self.assertEqual(code, 1)
        self.assertIn('MOVED swarm digest', text)

    def test_a_preview_that_cannot_run_is_two_not_a_match(self):
        out = []
        with mock.patch.object(fhc, 'preview_at', side_effect=fhc.Unknown('refused')), mock.patch.object(fhc, 'run'):
            code = fhc.main(['--catalog', CAT, '--swarm', SWARM], out=out.append)
        self.assertEqual(code, 2)
        self.assertIn('cannot tell', out[0])

    def test_one_pin_alone_is_refused(self):
        out = []
        self.assertEqual(fhc.main(['--catalog', CAT], out=out.append), 2)

    def test_no_todo_item_and_no_pins_is_two(self):
        out = []
        listed = subprocess.CompletedProcess([], 0, stdout='', stderr='')
        with mock.patch.object(fhc, 'run', return_value=listed):
            self.assertEqual(fhc.main([], out=out.append), 2)
        self.assertIn('no open todo item', out[0])


class RealGit(unittest.TestCase):
    """The ref's own scripts/fleet-sign.py runs, not the checkout's: a change committed there is what is previewed."""

    def git(self, repo, *args):
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false', *args],
                       check=True, capture_output=True)

    def make_repo(self, root, digest):
        (root / 'scripts').mkdir(parents=True, exist_ok=True)
        (root / 'scripts/fleet-sign.py').write_text(
            f'import sys\nprint("catalog sha256       {CAT}")\nprint("swarm signing digest {digest}")\n'
            'print("config:", open("config.yml").read().strip() if __import__("os").path.exists("config.yml") else "none")\n')
        self.git(root, 'add', '-A')
        self.git(root, 'commit', '-qm', 'x')

    def test_the_committed_tree_is_previewed_with_the_checkouts_config(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / 'repo'
            repo.mkdir()
            self.git(repo, 'init', '-q', '-b', 'main')
            self.make_repo(repo, SWARM)
            (repo / 'config.yml').write_text('profile: personal\n')
            self.assertEqual(fhc.preview_at('HEAD', 'python3', repo / 'config.yml', repo), (CAT, SWARM))
            (repo / 'scripts/fleet-sign.py').write_text((repo / 'scripts/fleet-sign.py').read_text().replace(SWARM, OTHER))
            self.assertEqual(fhc.preview_at('HEAD', 'python3', repo / 'config.yml', repo), (CAT, SWARM), 'an uncommitted edit is not main')
            self.git(repo, 'commit', '-qam', 'move')
            self.assertEqual(fhc.preview_at('HEAD', 'python3', repo / 'config.yml', repo), (CAT, OTHER))
            self.assertEqual(subprocess.run(['git', '-C', str(repo), 'worktree', 'list'], capture_output=True, text=True).stdout.count('\n'), 1)

    def test_a_ref_that_does_not_exist_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / 'repo'
            repo.mkdir()
            self.git(repo, 'init', '-q', '-b', 'main')
            self.make_repo(repo, SWARM)
            with self.assertRaises(fhc.Unknown):
                fhc.preview_at('no-such-ref', 'python3', repo / 'config.yml', repo)


if __name__ == '__main__':
    unittest.main()
