#!/usr/bin/env python3
"""scripts/fleet-hashes-check.py: match, moved hashes, and "cannot tell" are three different answers, and the check runs the ref's own tree."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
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
def listing(*ids, why=f'catalog sha256 {CAT} and swarm digest {SWARM}'):
    return json.dumps({'items': [dict(id=i, why=why) for i in ids]})


TODO = json.dumps({'items': [dict(id='other-item', why='none'),
                             dict(id='fleet-sign-thinkpad', why=f'catalog sha256 {CAT} and swarm digest {SWARM}'),
                             dict(id='fleet-sign-mac', why=f'catalog sha256 {OTHER} and swarm digest {OTHER}')]})


class Parse(unittest.TestCase):
    def test_the_preview_values_are_found(self):
        self.assertEqual(fhc.parse_preview(PREVIEW), (CAT, SWARM))

    def test_a_refusal_is_not_a_hash(self):
        with self.assertRaises(fhc.Unknown):
            fhc.parse_preview('fleet-sign: refused, nothing changed: staging differs\n')

    def test_each_todo_item_gives_its_own_hashes(self):
        self.assertEqual(fhc.parse_todo(TODO, 'fleet-sign-thinkpad'), (CAT, SWARM))
        self.assertEqual(fhc.parse_todo(TODO, 'fleet-sign-mac'), (OTHER, OTHER))

    def test_overlong_digest(self):
        with self.assertRaises(fhc.Unknown):
            fhc.parse_preview(PREVIEW.replace(CAT, CAT+'a'))
        with self.assertRaises(fhc.Unknown):
            fhc.parse_todo(TODO.replace(SWARM, SWARM+'b'), 'fleet-sign-thinkpad')

    def test_a_missing_item_is_none_and_one_without_hashes_is_unknown(self):
        self.assertIsNone(fhc.parse_todo(TODO, 'fleet-sign-nothing'))
        with self.assertRaises(fhc.Unknown):
            fhc.parse_todo(TODO, 'other-item')


class Main(unittest.TestCase):
    def test_invalid_pins_are_not_movement(self):
        for pair in (('short', SWARM), (CAT, 'x'*64), ('', '')):
            code, text = self.check((CAT, SWARM), pair)
            self.assertEqual(code, 2, text)
            self.assertIn('64', text)

    def test_fetch_targets_the_requested_remote(self):
        for ref, remote in [('origin/main', 'origin'), ('refs/remotes/other/main', 'other')]:
            with mock.patch.object(fhc, 'preview_at', return_value=(CAT, SWARM)), mock.patch.object(fhc, 'run') as run:
                run.return_value.returncode = 0
                self.assertEqual(fhc.main(['--ref', ref, '--catalog', CAT, '--swarm', SWARM], out=lambda _: None), 0)
                self.assertEqual(run.call_args.args[0][-1], remote)

    def check(self, now, pinned=(CAT, SWARM)):
        out = []
        with mock.patch.object(fhc, 'preview_at', return_value=now), mock.patch.object(fhc, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='', stderr='')):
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
        with mock.patch.object(fhc, 'preview_at', side_effect=fhc.Unknown('refused')), mock.patch.object(fhc, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='', stderr='')):
            code = fhc.main(['--catalog', CAT, '--swarm', SWARM], out=out.append)
        self.assertEqual(code, 2)
        self.assertIn('cannot tell', out[0])

    def test_one_pin_alone_is_refused(self):
        out = []
        self.assertEqual(fhc.main(['--catalog', CAT], out=out.append), 2)

    def test_no_todo_item_and_no_pins_is_two(self):
        out = []
        listed = subprocess.CompletedProcess([], 0, stdout=listing(), stderr='')
        with mock.patch.object(fhc, 'run', return_value=listed):
            self.assertEqual(fhc.main([], out=out.append), 2)
        self.assertIn('no open todo item', out[0])


class RealGit(unittest.TestCase):
    """The ref's own scripts/fleet-sign.py runs, not the checkout's: a change committed there is what is previewed."""

    def git(self, repo, *args):
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null', *args],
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

    def test_only_origin_main_is_previewed_as_a_clean_main(self):
        """Older staging is refused in a detached copy: without --as-main a prompt merged to main read as "cannot tell", never as moved."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / 'repo'
            repo.mkdir()
            self.git(repo, 'init', '-q', '-b', 'main')
            self.make_repo(repo, SWARM)
            script = repo / 'scripts/fleet-sign.py'
            script.write_text('import sys\nif "--as-main" not in sys.argv: sys.exit("refused: older staging")\n' + script.read_text().split('\n', 1)[1])
            self.git(repo, 'commit', '-qam', 'refuses')
            self.git(repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
            self.assertEqual(fhc.preview_at('origin/main', 'python3', repo / 'config.yml', repo), (CAT, SWARM))
            with self.assertRaises(fhc.Unknown):  # his own tree: a refusal there is what fleet-sign would say too
                fhc.preview_at('HEAD', 'python3', repo / 'config.yml', repo)

    def test_a_relative_python_path_is_resolved_before_the_worktree_runs_it(self):
        """`make fleet-hashes-check` passes .venv/bin/python3 when the checkout has a venv; the preview runs in another folder."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / 'repo'
            repo.mkdir()
            self.git(repo, 'init', '-q', '-b', 'main')
            self.make_repo(repo, SWARM)
            (repo / '.venv/bin').mkdir(parents=True)
            (repo / '.venv/bin/python3').symlink_to(sys.executable)
            before = os.getcwd()
            os.chdir(repo)
            try:
                self.assertEqual(fhc.preview_at('HEAD', '.venv/bin/python3', repo / 'config.yml', repo), (CAT, SWARM))
                lines = []
                self.assertEqual(fhc.check(['--ref', 'HEAD', '--repo', str(repo), '--catalog', CAT, '--swarm', SWARM,
                                            '--python', '.venv/bin/python3'], lines.append), 0, lines)
            finally:
                os.chdir(before)

    def test_a_ref_that_does_not_exist_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / 'repo'
            repo.mkdir()
            self.git(repo, 'init', '-q', '-b', 'main')
            self.make_repo(repo, SWARM)
            with self.assertRaises(fhc.Unknown):
                fhc.preview_at('no-such-ref', 'python3', repo / 'config.yml', repo)


class Attacks(unittest.TestCase):
    """Scheduler QA's attacks on the first version: a crash or a stale ref must never read as OK or as 'moved'."""

    def run_main(self, run_side, pins=('--catalog', CAT, '--swarm', SWARM), now=(CAT, SWARM)):
        out = []
        with mock.patch.object(fhc, 'run', side_effect=run_side), mock.patch.object(fhc, 'preview_at', return_value=now):
            code = fhc.main(list(pins), out=out.append)
        return code, '\n'.join(out)

    def test_a_failed_fetch_is_cannot_tell_not_ok(self):
        code, text = self.run_main(lambda cmd, **kw: subprocess.CompletedProcess(cmd, 128, stdout='', stderr='no route'))
        self.assertEqual(code, 2, text)
        self.assertIn('fetch failed', text)

    def test_a_fetch_is_not_needed_for_a_local_ref(self):
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 128, stdout='', stderr='')
        code, _ = self.run_main(fake, pins=('--ref', 'HEAD', '--catalog', CAT, '--swarm', SWARM))
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])

    def test_a_crash_is_two_never_one(self):
        out = []
        with mock.patch.object(fhc, 'pins', side_effect=ValueError('boom')):
            self.assertEqual(fhc.main([], out=out.append), 2)
        self.assertIn('cannot tell', out[0])

    def test_a_missing_program_a_timeout_and_an_os_error_are_unknown(self):
        for exc in (FileNotFoundError('todo-here'), PermissionError('x'), subprocess.TimeoutExpired('x', 1)):
            with mock.patch.object(subprocess, 'run', side_effect=exc), self.assertRaises(fhc.Unknown):
                fhc.run(['todo-here', 'list'])

    def test_an_unwritable_tmpdir_is_unknown(self):
        with mock.patch.object(tempfile, 'mkdtemp', side_effect=PermissionError('tmp')), self.assertRaises(fhc.Unknown):
            fhc.preview_at('HEAD', 'python3', Path('/nonexistent/config.yml'), Path('/nonexistent'))

    def test_a_ref_that_looks_like_an_option_is_unknown(self):
        for ref in ('--orphan', '-f', '-bfoo'):
            with self.assertRaises(fhc.Unknown):
                fhc.preview_at(ref, 'python3', Path('/nonexistent/config.yml'), ROOT)

    def test_only_the_exact_id_and_why_count(self):
        self.assertIsNone(fhc.parse_todo(listing('x-old', why='x'), 'x'))
        with self.assertRaises(fhc.Unknown):
            fhc.parse_todo(listing('x', 'x'), 'x')
        with self.assertRaises(fhc.Unknown):
            fhc.parse_todo(listing('x', why=f'catalog sha256 {CAT} swarm digest {SWARM} swarm digest {OTHER}'), 'x')

    def test_no_prune(self):
        with mock.patch.object(fhc, 'run') as run, self.assertRaises(fhc.Unknown):
            fhc.preview_at('-bad', 'python3', Path('config.yml'), ROOT)
        self.assertFalse(any('prune' in call.args[0] for call in run.call_args_list))

    def test_sigterm_runs_the_cleanup(self):
        with self.assertRaises(SystemExit) as raised:
            fhc._terminate(15, None)
        self.assertEqual(raised.exception.code, 143)


class Unpinned(unittest.TestCase):
    """The check as fleet-sign's gate: nothing pinned lets the signing go on, every other doubt still stops it."""

    def run_main(self, argv, listed, platform='linux'):
        out = []
        done = subprocess.CompletedProcess([], 0, stdout=listed or listing(), stderr='')
        with mock.patch.object(fhc, 'run', return_value=done), mock.patch.object(fhc.sys, 'platform', platform), \
                mock.patch.object(fhc, 'preview_at', return_value=(CAT, SWARM)):
            code = fhc.main(argv, out=out.append)
        return code, '\n'.join(out)

    def test_no_open_item_passes_only_when_asked(self):
        code, text = self.run_main(['--ref', 'HEAD', '--unpinned-ok'], '')
        self.assertEqual(code, 0, text)
        self.assertIn('nothing to compare', text)
        self.assertEqual(self.run_main(['--ref', 'HEAD'], '')[0], 2)

    def test_an_item_without_hashes_still_stops(self):
        listed = listing('fleet-sign-thinkpad', why='NOT READY')
        self.assertEqual(self.run_main(['--ref', 'HEAD', '--unpinned-ok'], listed)[0], 2)

    def test_an_incomplete_list_is_not_no_item(self):
        out = []
        done = subprocess.CompletedProcess([], 0, stdout=listing(), stderr='todo-here: skipped 1 item')
        with mock.patch.object(fhc, 'run', return_value=done):
            self.assertEqual(fhc.main(['--unpinned-ok'], out=out.append), 2)
        self.assertIn('incomplete', out[0])

    def test_the_default_item_is_this_machines(self):
        listed = TODO
        self.assertEqual(self.run_main(['--ref', 'HEAD'], listed, platform='darwin')[0], 1)


@unittest.skipIf(os.geteuid() == 0, 'guard-not-root stops the target first')
class MakeFleetSign(unittest.TestCase):
    """`make fleet-sign` with the real Makefile over stand-in scripts: what runs, in what order, with which key."""

    def make(self, *args, env=None, failing=()):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            (tree / 'scripts').mkdir()
            shutil.copyfile(ROOT / 'Makefile', tree / 'Makefile')
            log = tree / 'log'
            for name in ('pull.sh', 'vault-shared.sh'):
                script = tree / 'scripts' / name
                script.write_text(f'#!/bin/sh\necho {name} >> "{log}"\nexit {int(name in failing)}\n')
                script.chmod(0o755)
            for name in ('fleet-hashes-check.py', 'fleet-sign.py'):
                (tree / 'scripts' / name).write_text(
                    f'import sys\nopen({str(log)!r}, "a").write(" ".join([{name!r}, *sys.argv[1:]]) + "\\n")\n'
                    f'sys.exit({int(name in failing)})\n')
            clean = {k: v for k, v in os.environ.items() if k not in ('KEY', 'MAKEFLAGS', 'MFLAGS', 'MAKELEVEL')}
            done = subprocess.run(['make', '-C', tmp, 'fleet-sign', *args], env={**clean, 'HOME': '/h', **(env or {})},
                                  capture_output=True, text=True, check=False)
            return done, log.read_text().splitlines() if log.exists() else []

    def test_it_pulls_then_checks_the_checkout_then_signs_with_the_usual_key(self):
        done, ran = self.make(env={'KEY': '/elsewhere.pub'})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([line.split()[0] for line in ran], ['pull.sh', 'vault-shared.sh', 'fleet-sign.py'])
        self.assertEqual(ran[2], 'fleet-sign.py --key /h/.ssh/id_ed25519_sk.pub')

    def test_a_key_on_the_command_line_is_used(self):
        done, ran = self.make('KEY=/k.pub')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(ran[-1], 'fleet-sign.py --key /k.pub')

    def test_a_failed_pull_signs_nothing(self):
        done, ran = self.make(failing=('pull.sh',))
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(ran[-1], 'pull.sh')


if __name__ == '__main__':
    unittest.main()
