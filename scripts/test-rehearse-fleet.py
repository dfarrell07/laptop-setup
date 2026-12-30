#!/usr/bin/env python3
"""scripts/rehearse-fleet.py (make rehearse-fleet): the swarm steps after fleet-sign, run in a throwaway home with fakes.
The rehearsal is the test: every check it makes must pass, and it must leave the real home alone."""
import ast
import base64
import importlib.util
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
import unittest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('rehearse_fleet', ROOT / 'scripts/rehearse-fleet.py')
rf = importlib.util.module_from_spec(_spec)
sys.modules['rehearse_fleet'] = rf
_spec.loader.exec_module(rf)

# what the owner relies on after the touch: each of these claims must appear among the passed checks
CLAIMS = (
    'a signature without the touch is refused',
    'a software key type is refused',
    'a touch key that is not pinned is refused',
    'verify accepts the touch signature',
    'with the switch off a run is only a plan: disabled, exit 0',
    'make fleet-ensure-on succeeds (also from inside an agent session)',
    'the first timer run exits 0 and starts every standing agent once',
    'the next run starts nothing',
    'after the grace it is stopped (--if-dead --if-swarm) and started once',
    'a vanished session is started at once',
    'a session the swarm did not start is blocked, left alone, and the run fails (exit 1)',
    'a failed start exits 1, is not hidden, and the next agent is still started',
    'the third failure in a day gives up: even a working launcher is not asked again, exit 1',
    'a spec edited after signing no longer verifies',
    'the older, validly signed serial is refused (the floor)',
    'make fleet-ensure-off succeeds and turns the one line to false',
    'the timer no longer runs anything',
    'SIGTERM during the apply: exit 1, the machine is as before, a second apply ran',
    'a second fleet-ensure-on changes nothing in config.yml',
)
# files only the rehearsed steps write (folders such as ~/.local/bin change whenever any other session works): a real home that
# gains, loses or rewrites one of these was reached by the rehearsal
WATCHED = ('.config/systemd/user/agent-swarm-ensure.service', '.config/systemd/user/agent-swarm-ensure.timer',
           '.config/laptop-setup/swarm/swarm.sig', '.local/state/agent-swarm/ensure.json', '.local/state/agent-swarm/ensure-starts.json',
           '.local/state/agent-swarm/applied/current', '.local/libexec/agent-swarm/settings.json')


def stamp(path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_ino)
    except OSError:
        return None


class Rehearsal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = Path(os.path.expanduser('~'))
        cls.before = {w: stamp(home / w) for w in WATCHED}
        cls.home = home
        cls.work = Path(tempfile.mkdtemp(prefix='test-rehearse-fleet-', dir=os.environ.get('TMPDIR')))
        cls.lines = []
        cls.sandbox = rf.Sandbox(cls.work / 'sb')
        cls.rehearsal = rf.Rehearsal(cls.sandbox, out=cls.lines.append)
        cls.ok = cls.rehearsal.run_all()
        cls.after = {w: stamp(home / w) for w in WATCHED}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def test_every_check_passes(self):
        self.assertTrue(self.ok, '\n'.join(line for line in self.lines if line.startswith('FAIL')))
        self.assertGreater(len(self.rehearsal.results), 60)

    def test_the_claims_the_owner_relies_on_were_checked(self):
        passed = {name.split(': ', 1)[1] for ok, name, _ in self.rehearsal.results if ok}
        missing = [c for c in CLAIMS if c not in passed]
        self.assertEqual(missing, [])

    def test_every_stage_ran(self):
        stages = {name.split(':', 1)[0] for _, name, _ in self.rehearsal.results}
        self.assertEqual(stages, {'stage', 'sign', 'off', 'on', 'restart', 'tamper', 'rollback', 'again'})

    def test_the_real_home_was_not_touched(self):
        self.assertEqual(self.before, self.after)

    def test_only_the_sandbox_was_started_in(self):
        sb = self.sandbox
        for call in sb.calls():
            self.assertEqual(call['home'], str(sb.home))
        self.assertTrue(str(sb.home).startswith(str(self.work)))

    def test_no_state_is_left_running(self):
        self.assertFalse((self.sandbox.fake / 'timers.json').exists() and self.sandbox.timer_enabled())


class Plumbing(unittest.TestCase):
    def test_a_failed_check_is_reported_and_fails_the_run(self):
        work = Path(tempfile.mkdtemp(prefix='test-rehearse-fleet-', dir=os.environ.get('TMPDIR')))
        self.addCleanup(shutil.rmtree, work, True)
        lines = []
        rehearsal = rf.Rehearsal(object(), out=lines.append)
        rehearsal.stage('x')
        self.assertTrue(rehearsal.check('fine', True))
        self.assertFalse(rehearsal.check('broken', False, 'detail'))
        self.assertEqual(len(rehearsal.failed), 1)
        self.assertIn('FAIL x: broken', lines[-1])

    def test_failed_control_stops_rehearsal(self):
        replay = rf.Rehearsal(object(), out=lambda line: None)
        replay.stage_restage = lambda: None
        replay.stage_sign = lambda: replay.check('valid signature control', False)
        replay.stage_ensure_off = lambda: self.fail('continued without a working signature')
        self.assertFalse(replay.run_all())

    def test_a_sandbox_around_the_real_home_is_refused(self):
        with self.assertRaises(SystemExit):
            rf.Sandbox(Path.home())

    def test_a_used_workdir_is_refused(self):
        work = Path(tempfile.mkdtemp(prefix='test-rehearse-fleet-', dir=os.environ.get('TMPDIR')))
        self.addCleanup(shutil.rmtree, work, True)
        (work / 'x').write_text('x')
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(rf.main(['--workdir', str(work)]), 2)
        self.assertIn('not empty', err.getvalue())

    def test_the_touch_signature_has_user_presence_set_and_the_other_does_not(self):
        swarm = rf.load_swarm()
        pub, armored = rf.sk_signature(b'm', flags=1)
        self.assertTrue(pub.startswith(rf.SK_TYPE + ' '))
        self.assertIsNone(swarm.signature_touch_error(armored.encode()))
        _, untouched = rf.sk_signature(b'm', flags=0)
        self.assertTrue(swarm.signature_touch_error(untouched.encode()))
        _, software = rf.sk_signature(b'm', key_type='ssh-ed25519')
        self.assertTrue(swarm.signature_touch_error(software.encode()))



def staging(folder, agents, machines=None):
    """A copy of fleet-staging with a swarm/ folder."""
    import yaml
    swarm = Path(folder) / 'swarm'
    (swarm / 'prompts').mkdir(parents=True)
    data = {'version': 1, 'serial': 1, 'machines': machines or {'rehearsal': {'agents': agents}}}
    (swarm / 'swarm.yml').write_text(yaml.safe_dump(data))
    for a in agents:
        (swarm / a['prompt']).write_text('Hello.\n')
    return Path(folder)


def temp(test, prefix):
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=os.environ.get('TMPDIR')))
    test.addCleanup(shutil.rmtree, work, True)
    return work


class Signature(unittest.TestCase):
    """The installed agent-swarm must refuse every signature that is not a pinned touch key's, made with a touch, over this
    spec's digest, in the agent-swarm namespace."""

    @classmethod
    def setUpClass(cls):
        cls.work = Path(tempfile.mkdtemp(prefix='test-rehearse-fleet-sig-', dir=os.environ.get('TMPDIR')))
        cls.sb = rf.Sandbox(cls.work / 'sb')
        cls.sb.install_spec(cls.sb.staged)
        cls.digest = cls.sb.digest_of(cls.sb.spec_dir)
        cls.msg = cls.sb.swarm.signed_message(cls.digest)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def put(self, text):
        path = self.sb.spec_dir / 'swarm.sig'
        path.write_text(text)
        path.chmod(0o644)

    def verify(self):
        return self.sb.swarm_cmd('verify')

    def setUp(self):
        self.sb.sign(self.sb.spec_dir)
        rc, out, err = self.verify()
        self.assertEqual(rc, 0, out + err)

    def refused(self, reason='pinned key'):
        rc, out, err = self.verify()
        self.assertEqual(rc, 1, out + err)
        self.assertIn(reason, err)
        self.assertFalse((self.sb.state / 'applied/current').exists())

    def test_a_signature_over_other_bytes_fails(self):
        self.put(rf.sk_signature(b'some other spec', key=self.sb.key)[1])
        self.refused()

    def test_the_wrong_namespace_fails(self):
        self.put(rf.sk_signature(self.msg, namespace=b'git', key=self.sb.key)[1])
        self.refused()

    def test_an_empty_signature_fails(self):
        self.put('')
        self.refused()

    def test_a_tampered_signature_fails(self):
        lines = rf.sk_signature(self.msg, key=self.sb.key)[1].strip().splitlines()
        blob = bytearray(base64.b64decode(''.join(lines[1:-1])))
        blob[-20] ^= 0x01  # inside the ed25519 signature bytes
        text = base64.b64encode(bytes(blob)).decode()
        self.put('-----BEGIN SSH SIGNATURE-----\n' + '\n'.join(text[i:i + 70] for i in range(0, len(text), 70)) +
                 '\n-----END SSH SIGNATURE-----\n')
        self.refused()

    def test_user_verified_without_presence_fails(self):
        self.put(rf.sk_signature(self.msg, flags=0x04, key=self.sb.key)[1])
        self.refused('no user presence')

    def test_another_key_fails(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.put(rf.sk_signature(self.msg, key=Ed25519PrivateKey.generate())[1])
        self.refused()

    def test_a_no_touch_required_option_in_allowed_signers_fails_closed(self):
        path = self.sb.libexec / 'allowed_signers'
        saved = path.read_text()
        self.addCleanup(path.write_text, saved)
        path.write_text(saved.replace('namespaces="agent-swarm"', 'namespaces="agent-swarm",no-touch-required'))
        self.refused('not a pinned agent-swarm signer line')

    def test_a_spec_file_changed_after_signing_fails(self):
        path = self.sb.spec_dir / 'prompts/chief.md'
        saved = path.read_bytes()
        self.addCleanup(path.write_bytes, saved)
        path.write_bytes(saved + b'x')
        self.refused()

    def test_validate_and_plan_pass_on_the_unsigned_installed_spec(self):
        """fleet-sign runs both before the touch."""
        (self.sb.spec_dir / 'swarm.sig').unlink(missing_ok=True)
        for argv in (('validate',), ('plan', '--require-apply')):
            rc, out, err = self.sb.swarm_cmd(*argv)
            self.assertEqual(rc, 0, out + err)


class Fakes(unittest.TestCase):
    """A fake that accepts what the real tool refuses hides a failure the owner would meet."""

    @classmethod
    def setUpClass(cls):
        cls.work = Path(tempfile.mkdtemp(prefix='test-rehearse-fleet-fake-', dir=os.environ.get('TMPDIR')))
        cls.sb = rf.Sandbox(cls.work / 'sb')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def start(self, *argv):
        return self.sb.run([str(self.sb.home / '.local/bin/agent-start'), *argv])

    def test_agent_start_check_refuses_an_unknown_pair_content_mode_and_folder(self):
        rc, out, err = self.start('check', '--pair', 'nosuch/tool', '--content', 'bogus', '--dir', '/nonexistent', '--mode', 'yolo')
        self.assertNotEqual(rc, 0, out)
        for word in ('pair', 'content', 'mode', 'folder'):
            self.assertIn(word, err)

    def test_agent_start_check_accepts_a_known_one(self):
        rc, out, err = self.start('check', '--pair', 'claude/opus', '--content', 'open', '--dir', str(self.sb.home), '--mode', 'auto')
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith('ok '))

    def test_systemctl_refuses_enabling_a_unit_that_is_not_installed(self):
        rc, out, err = self.sb.run([str(self.sb.bin / 'systemctl'), '--user', 'enable', '--now', 'agent-swarm-ensure.timer'])
        self.assertNotEqual(rc, 0)
        self.assertFalse((self.sb.fake / 'timers.json').exists() and self.sb.timer_enabled())

    def test_make_refuses_other_arguments(self):
        self.assertEqual(self.sb.run([str(self.sb.bin / 'make'), 'all'])[0], 2)

    def test_agent_start_unknown_command_fails(self):
        self.assertNotEqual(self.start('frobnicate')[0], 0)


class Isolation(unittest.TestCase):
    def test_env_holds_nothing_of_the_real_home(self):
        sb = rf.Sandbox(temp(self, 'test-rehearse-fleet-env-') / 'sb')
        env = sb.env()
        self.assertFalse([k for k in env if k.startswith('XDG_') or k in ('SSH_AUTH_SOCK', 'GNUPGHOME', 'CLAUDE_CONFIG_DIR')])
        self.assertTrue(env['PATH'].startswith(str(sb.bin) + ':'))
        self.assertEqual(env['HOME'], str(sb.home))

    def test_every_subprocess_call_has_an_explicit_env(self):
        """A child that inherits the caller's HOME (git init --bare reads ~/.gitconfig) breaks 'nothing under the real home'."""
        bare = []
        for node in ast.walk(ast.parse((ROOT / 'scripts/rehearse-fleet.py').read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ('run', 'Popen') and \
                    getattr(node.func.value, 'id', '') == 'subprocess' and not any(k.arg == 'env' for k in node.keywords):
                bare.append(node.lineno)
        self.assertEqual(bare, [])

    def test_system_make_is_not_whatever_path_finds_first(self):
        shim = temp(self, 'test-rehearse-fleet-shim-')
        (shim / 'make').write_text('#!/bin/sh\nexit 0\n')
        (shim / 'make').chmod(0o755)
        code = ('import importlib.util,sys;s=importlib.util.spec_from_file_location("r",sys.argv[1]);m=importlib.util.module_from_spec(s);'
                's.loader.exec_module(m);print(m.SYSTEM_MAKE)')
        out = subprocess.run([sys.executable, '-I', '-c', code, str(ROOT / 'scripts/rehearse-fleet.py')], capture_output=True,
                             text=True, env={**os.environ, 'PATH': f'{shim}:/usr/bin:/bin'}).stdout.strip()
        self.assertNotEqual(out, str(shim / 'make'))
        self.assertTrue(out)


class StagingRuns(unittest.TestCase):
    """--staging rehearses a copy of the owner's staging: a spec it cannot rehearse exits 2 and creates nothing outside the
    sandbox; a skipped part is not counted as a pass."""

    def test_unreferenced_link_is_refused(self):
        work = temp(self, 'test-link-')
        stage = staging(work / 'staging', [rf.STANDING[0]])
        (stage / 'swarm/prompts/link').symlink_to(work / 'outside')
        with self.assertRaises(SystemExit):
            rf.Sandbox(work / 'sb', stage)

    def test_real_prompt_posture_and_serial(self):
        work = temp(self, 'test-real-')
        stage = staging(work / 'staging', [dict(rf.STANDING[0], prompt='prompts/custom.md', posture='no-post')])
        spec = stage / 'swarm/swarm.yml'
        spec.write_text(spec.read_text().replace('serial: 1', 'serial: 7'))
        lines = []
        self.assertTrue(rf.Rehearsal(rf.Sandbox(work / 'sb', stage), out=lines.append).run_all(), '\n'.join(lines))

    def test_a_folder_outside_the_sandbox_is_refused_and_not_created(self):
        work = temp(self, 'test-rehearse-fleet-out-')
        for raw in (str(work / 'outside' / 'victim'), '~/../../' + str(work).lstrip('/') + '/escape'):
            agents = [dict(rf.STANDING[0], dir=raw)]
            with self.assertRaises(SystemExit):
                rf.Sandbox(work / ('sb' + str(abs(hash(raw)))), staging(work / ('st' + str(abs(hash(raw)))), agents))
        self.assertFalse((work / 'outside').exists())
        self.assertFalse((work / 'escape').exists())

    def test_two_machines_in_staging_exit_2(self):
        work = temp(self, 'test-rehearse-fleet-two-')
        agents = [rf.STANDING[0]]
        stage = staging(work / 'staging', agents, machines={'a': {'agents': agents}, 'b': {'agents': agents}})
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = rf.main(['--workdir', str(work / 'sb'), '--staging', str(stage)])
        self.assertEqual(rc, 2, err.getvalue())

    def test_a_broken_yaml_staging_exits_2(self):
        work = temp(self, 'test-rehearse-fleet-yaml-')
        stage = staging(work / 'staging', [rf.STANDING[0]])
        (stage / 'swarm/swarm.yml').write_text('machines: [unclosed\n')
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(rf.main(['--workdir', str(work / 'sb'), '--staging', str(stage)]), 2)

    def test_a_staging_without_machines_exits_2(self):
        work = temp(self, 'test-rehearse-fleet-nokey-')
        stage = staging(work / 'staging', [rf.STANDING[0]])
        (stage / 'swarm/swarm.yml').write_text('version: 1\n')
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(rf.main(['--workdir', str(work / 'sb'), '--staging', str(stage)]), 2)

    def test_a_skipped_restage_is_not_a_pass(self):
        work = temp(self, 'test-rehearse-fleet-skip-')
        lines = []
        sb = rf.Sandbox(work / 'sb', staging(work / 'staging', rf.STANDING))
        rehearsal = rf.Rehearsal(sb, out=lines.append)
        rehearsal.stage('restage')
        rehearsal.stage_restage()
        self.assertEqual([n for ok, n, _ in rehearsal.results if ok], [])
        self.assertTrue([line for line in lines if line.startswith('SKIP')])

    def test_a_staging_with_one_standing_agent_completes_and_skips_restart(self):
        work = temp(self, 'test-rehearse-fleet-one-')
        lines = []
        sb = rf.Sandbox(work / 'sb', staging(work / 'staging', [rf.STANDING[0]]))
        rehearsal = rf.Rehearsal(sb, out=lines.append)
        ok = rehearsal.run_all()
        self.assertTrue(ok, '\n'.join(line for line in lines if line.startswith('FAIL')))
        self.assertTrue([line for line in lines if line.startswith('SKIP restart')])


class Doc(unittest.TestCase):
    DOC = (ROOT / 'docs/fleet-rehearsal.md').read_text()
    MAKEFILE = (ROOT / 'Makefile').read_text()

    def test_replacement_and_emergency_instructions(self):
        fleet = (ROOT / 'docs/agent-fleet.md').read_text()
        self.assertIn('spec `content`', fleet)
        self.assertIn('blocks', fleet)
        self.assertNotIn('its first run is `--plan', fleet)
        self.assertLess(self.DOC.index('make fleet-ensure-off'), self.DOC.index('make fleet-sign`', self.DOC.index('1. ')))
        self.assertIn('GNU Make', self.DOC)
        self.assertIn('emergency', self.DOC)

    def test_every_make_target_the_doc_names_exists(self):
        names = set(re.findall(r'`make ([a-z][a-z0-9-]*)', self.DOC))
        self.assertTrue(names)
        self.assertEqual([n for n in sorted(names) if not re.search(rf'^{re.escape(n)}:', self.MAKEFILE, re.M)], [])

    def test_the_variables_the_doc_passes_are_the_targets_own(self):
        for target, var in (('fleet-agents', 'CHOICE'), ('fleet-agents', 'MACHINE'), ('fleet-sign', 'KEY'),
                            ('fleet-post-sign', 'CATALOG'), ('fleet-post-sign', 'SWARM'), ('rehearse-fleet', 'KEEP')):
            body = re.search(rf'^{target}:.*?(?=^\S)', self.MAKEFILE, re.M | re.S).group(0)
            self.assertIn(f'$({var})' if var == 'KEEP' else f'origin {var}', body, (target, var))

    def test_two_touches_as_fleet_sign_prints(self):
        self.assertIn('two YubiKey touches', self.DOC)
        self.assertIn('TOUCH NEEDED ({touches} of 2)', (ROOT / 'scripts/fleet-sign.py').read_text())

    def test_a_copied_staging_is_said_not_to_be_checked_against_the_real_launcher(self):
        self.assertIn('not checked against the real `agent-start`', self.DOC)

    def test_the_risk_constants_match_the_code(self):
        swarm = (ROOT / 'roles/claude/files/agent-swarm.py').read_text()
        for text in ('ENSURE_MAX_STARTS = 3', 'ENSURE_WINDOW = 86400', 'DEAD_GRACE = 600', 'timeout=600'):
            self.assertIn(text, swarm)
        self.assertIn('Environment=PATH=%h/.local/bin:%h/.npm-global/bin:/usr/local/bin:/usr/bin:/bin',
                      (ROOT / 'roles/claude/templates/agent-swarm-ensure.service.j2').read_text())
        timer = (ROOT / 'roles/claude/templates/agent-swarm-ensure.timer.j2').read_text()
        self.assertIn('OnStartupSec=2min', timer)
        self.assertIn('OnUnitInactiveSec=5min', timer)
        self.assertIn('ignore_errors: true', (ROOT / 'roles/claude/tasks/agent_swarm.yml').read_text())


if __name__ == '__main__':
    unittest.main()
