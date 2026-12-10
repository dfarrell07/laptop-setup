#!/usr/bin/env python3
"""The opt-in unattended apply (roles/dotfiles/files/laptop-auto-apply.sh) skips an unsafe checkout with a reason,
applies only allowlisted DIRTY or PENDING chunks without sudo or the vault key, and records its status."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
TEST_TIMEOUT = int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '0'))
SCRIPT = ROOT / 'roles/dotfiles/files/laptop-auto-apply.sh'
TASKS = ROOT / 'roles/dotfiles/tasks/auto_apply.yml'
DEFAULTS = ROOT / 'roles/dotfiles/defaults/main.yml'
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t',
               GIT_AUTHOR_EMAIL='t@example.invalid', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid')

# make stand-in: records each call; pull fast-forwards for real, state prints FAKE_STATE, apply and verify exit with
# FAKE_APPLY_RC_<chunk> / FAKE_VERIFY_RC
FAKE_MAKE = r'''#!/bin/bash
printf '%s\n' "$*" >> "$FAKE_LOG"
target='' chunk=''
for arg in "$@"; do
  case "$arg" in
    CHUNK=*) chunk=${arg#CHUNK=} ;;
    -*|*=*) ;;
    *) target=$arg ;;
  esac
done
case "$target" in
  pull) [ -z "${FAKE_PULL_RC:-}" ] || { echo "pull broke"; exit "$FAKE_PULL_RC"; }; git pull -q --ff-only ;;
  state) cat "$FAKE_STATE" ;;
  apply) [ -t 0 ] && echo "stdin is a terminal"; rc_var="FAKE_APPLY_RC_$chunk"; exit "${!rc_var:-0}" ;;
  verify) exit "${FAKE_VERIFY_RC:-0}" ;;
  *) exit 2 ;;
esac
'''
FAKE_PS = '#!/bin/sh\ncat "$FAKE_PS_OUT" 2>/dev/null\n'
# parse-config.py --vars-files stand-in: refuses while FAKE_REFUSE names a file
FAKE_PARSE_CONFIG = ('import os, sys\nrefuse = os.environ.get("FAKE_REFUSE")\n'
                     'if refuse:\n    print(refuse)\n    sys.exit(3)\n')


def git(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def chunk(name, state, checks=1):
    return dict(name=name, state=state, checks={f'{name}-check-{i}': {'status': 'FAIL'} for i in range(checks)})


class AutoApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.home = self.dir / 'home'
        self.home.mkdir()
        self.base = self.home / '.config/laptop-setup/auto-apply'
        self.base.mkdir(parents=True)
        self.out = self.dir / 'state/laptop-setup/auto-apply'
        # The checkout: the files the script runs from it, a .venv python, and origin as a file:// remote
        self.src = self.dir / 'src'
        (self.src / 'scripts').mkdir(parents=True)
        (self.src / 'scripts/parse-config.py').write_text(FAKE_PARSE_CONFIG)
        (self.src / '.gitignore').write_text('.venv/\nconfig.yml\n')
        (self.src / 'config.yml').write_text('profile: work\n')
        git('init', '-q', '-b', 'main', cwd=self.src)
        git('add', '-A', cwd=self.src)
        git('commit', '-q', '-m', 'first', cwd=self.src)
        self.origin = self.dir / 'origin.git'
        git('clone', '-q', '--bare', str(self.src), str(self.origin))
        self.checkout = self.dir / 'checkout'
        git('clone', '-q', f'file://{self.origin}', str(self.checkout), cwd=self.dir)
        (self.checkout / '.venv/bin').mkdir(parents=True)
        (self.checkout / '.venv/bin/python3').symlink_to(sys.executable)
        (self.checkout / 'config.yml').write_text('profile: work\n')
        self.bin = self.dir / 'bin'
        self.bin.mkdir()
        for name, body in (('make', FAKE_MAKE), ('ps', FAKE_PS)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.log = self.dir / 'make.log'
        self.state = self.dir / 'state.json'
        self.ps_out = self.dir / 'ps.txt'
        self.write_state([chunk('dotfiles', 'DIRTY'), chunk('agents', 'APPLIED'), chunk('desktop', 'PENDING', 0),
                          chunk('packages', 'DIRTY'), chunk('sys_mounts', 'DIRTY'),
                          chunk('ssh_authorized_keys', 'DIRTY')])
        self.configure()

    def tearDown(self):
        self.tmp.cleanup()

    def configure(self, chunks='dotfiles agents desktop', checkout=None):
        (self.base / 'auto-apply.conf').write_text(
            f'# managed\ncheckout={checkout or self.checkout}\nchunks={chunks}\n')

    def write_state(self, rows):
        self.state.write_text(json.dumps(dict(schema=1, chunks=rows)))

    def run_job(self, **env):
        full = dict(GIT_ENV, HOME=str(self.home), PATH=f'{self.bin}:{os.environ["PATH"]}',
                    LAPTOP_AUTO_APPLY_DIR=str(self.base), XDG_STATE_HOME=str(self.dir / 'state'),
                    FAKE_LOG=str(self.log), FAKE_STATE=str(self.state), FAKE_PS_OUT=str(self.ps_out),
                    NOKEY='0', NOSUDO='0', CHUNK='sys_mounts', **env)
        # /bin/bash as the deployed shebang runs it: bash 3.2 on macOS
        return subprocess.run(['/bin/bash', str(SCRIPT)], env=full, capture_output=True, text=True, timeout=60)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def status(self):
        return (self.base / 'status').read_text()

    def assert_skipped(self, result, reason):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(self.status(), r'^skipped \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \S+ ')
        self.assertIn(reason, self.status())
        self.assertIn(reason, result.stdout)

    def test_applies_only_due_allowlisted_chunks_without_sudo_or_key(self):
        result = self.run_job()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls()
        self.assertEqual(calls[:2], ['--no-print-directory pull', '--no-print-directory state JSON=1'])
        applies = [c for c in calls if ' apply ' in f' {c} ']
        self.assertEqual(applies, ['--no-print-directory apply CHUNK=dotfiles NOKEY=1 NOSUDO=1 QUIET=1',
                                   '--no-print-directory apply CHUNK=desktop NOKEY=1 NOSUDO=1 QUIET=1'])
        # desktop has no check on this host: only dotfiles is verified
        self.assertEqual([c for c in calls if 'verify' in c], ['--no-print-directory verify CHUNK=dotfiles'])
        head = git('rev-parse', 'HEAD', cwd=self.checkout)
        self.assertRegex(self.status(), rf'^ok \S+ {head[:8]} applied: dotfiles desktop\n$')
        self.assertTrue((self.out / 'dotfiles.log').exists())
        self.assertNotIn('stdin is a terminal', (self.out / 'dotfiles.log').read_text())

    def test_pulls_main_before_reading_state(self):
        upstream = self.dir / 'upstream'
        git('clone', '-q', str(self.origin), str(upstream), cwd=self.dir)
        (upstream / 'new').write_text('x\n')
        git('add', 'new', cwd=upstream)
        git('commit', '-q', '-m', 'second', cwd=upstream)
        git('push', '-q', 'origin', 'main', cwd=upstream)
        result = self.run_job()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(git('rev-parse', 'HEAD', cwd=self.checkout), git('rev-parse', 'HEAD', cwd=upstream))
        self.assertIn(git('rev-parse', '--short=8', 'HEAD', cwd=upstream), self.status())

    def test_a_chunk_is_applied_once_per_commit_and_config(self):
        self.run_job()
        first = len(self.calls())
        result = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertFalse([c for c in self.calls()[first:] if 'apply' in c])
        self.assertIn('still due after an apply at this commit: dotfiles desktop', self.status())
        # A config.yml change is a new input: applied again
        (self.checkout / 'config.yml').write_text('profile: personal\n')
        second = len(self.calls())
        self.run_job()
        self.assertEqual(len([c for c in self.calls()[second:] if ' apply ' in f' {c} ']), 2)

    def test_apply_failure_is_recorded_and_not_verified(self):
        result = self.run_job(FAKE_APPLY_RC_dotfiles='2')
        self.assertEqual(result.returncode, 1)
        self.assertFalse([c for c in self.calls() if 'verify' in c])
        self.assertRegex(self.status(), r'^failed .* applied: desktop; apply failed: dotfiles\n$')

    def test_verify_failure_is_recorded(self):
        result = self.run_job(FAKE_VERIFY_RC='1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('verify failed: dotfiles', self.status())

    def test_nothing_due(self):
        self.write_state([chunk('dotfiles', 'APPLIED'), chunk('agents', 'UNKNOWN'), chunk('desktop', 'OFF')])
        result = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertFalse([c for c in self.calls() if 'apply' in c])
        self.assertIn('nothing due on the allowlist', self.status())

    def test_refuses_chunks_outside_the_permitted_set(self):
        for bad in ['sys_mounts', 'ssh_authorized_keys', 'repos', 'ssh_client', 'containers', 'dotfiles;id']:
            with self.subTest(bad=bad):
                self.configure(chunks=f'dotfiles {bad}')
                result = self.run_job()
                self.assertEqual(result.returncode, 1)
                self.assertRegex(self.status(), r'^error .*refusing chunk')
                self.assertEqual(self.calls(), [])

    def test_skips_a_branch_other_than_main(self):
        git('checkout', '-q', '-b', 'feature', cwd=self.checkout)
        self.assert_skipped(self.run_job(), 'checkout is on feature, not main')
        self.assertEqual(self.calls(), [])

    def test_skips_tracked_changes(self):
        (self.checkout / '.gitignore').write_text('changed\n')
        self.assert_skipped(self.run_job(), 'tracked changes: .gitignore')
        self.assertEqual(self.calls(), [])

    def test_skips_untracked_files(self):
        (self.checkout / 'stray.yml').write_text('x: 1\n')
        self.assert_skipped(self.run_job(), 'untracked files: stray.yml')
        self.assertEqual(self.calls(), [])

    def test_skips_files_the_wrapper_refuses(self):
        self.assert_skipped(self.run_job(FAKE_REFUSE='group_vars/all/extra.yml: ignored'),
                            'files the Ansible wrapper refuses: group_vars/all/extra.yml')
        self.assertEqual(self.calls(), [])

    def test_skips_while_another_run_is_active(self):
        self.ps_out.write_text('/bin/zsh\npython3 .venv/bin/ansible-playbook site.yml --tags common,dotfiles\n')
        self.assert_skipped(self.run_job(), 'another run is active: python3 .venv/bin/ansible-playbook')
        self.assertEqual(self.calls(), [])
        # A syntax check (make gate in another worktree) does not block
        self.ps_out.write_text('python3 .venv/bin/ansible-playbook site.yml --syntax-check\n')
        self.assertEqual(self.run_job().returncode, 0)
        self.assertTrue(self.calls())

    def test_skips_a_held_lock(self):
        (self.base / 'lock').mkdir()
        result = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertIn('another run holds', result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.base / 'lock').is_dir())

    def test_releases_its_lock(self):
        self.run_job()
        self.assertFalse((self.base / 'lock').exists())

    def test_skips_an_ssh_remote(self):
        git('remote', 'set-url', 'origin', 'git@github.com:example/laptop-setup.git', cwd=self.checkout)
        self.assert_skipped(self.run_job(), 'origin is not an HTTPS URL')
        self.assertEqual(self.calls(), [])

    def test_skips_a_linked_worktree(self):
        linked = self.dir / 'linked'
        git('worktree', 'add', '-q', '-b', 'other', str(linked), cwd=self.checkout)
        self.configure(checkout=linked)
        self.assert_skipped(self.run_job(), 'is a linked worktree')
        self.assertEqual(self.calls(), [])

    def test_never_applies_local_commits(self):
        (self.checkout / 'local').write_text('x\n')
        git('add', 'local', cwd=self.checkout)
        git('commit', '-q', '-m', 'local', cwd=self.checkout)
        self.assert_skipped(self.run_job(), 'main has local commits not on origin/main')
        self.assertEqual(self.calls(), ['--no-print-directory pull'])

    def test_pull_failure_is_an_error(self):
        result = self.run_job(FAKE_PULL_RC='1')
        self.assertEqual(result.returncode, 1)
        self.assertRegex(self.status(), r'^error .*make pull failed: pull broke')
        self.assertEqual(self.calls(), ['--no-print-directory pull'])

    def test_missing_settings_is_an_error(self):
        (self.base / 'auto-apply.conf').unlink()
        result = self.run_job()
        self.assertEqual(result.returncode, 1)
        self.assertIn('no ', self.status())
        self.assertEqual(self.calls(), [])


class AutoApplyRoleTests(unittest.TestCase):
    """roles/dotfiles/tasks/auto_apply.yml with neither systemd nor launchd (is_linux and is_macos false)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.home = self.dir / 'home'
        self.home.mkdir()
        self.main = self.dir / 'main'
        self.main.mkdir()
        (self.main / 'README').write_text('x\n')
        git('init', '-q', '-b', 'main', cwd=self.main)
        git('add', '-A', cwd=self.main)
        git('commit', '-q', '-m', 'first', cwd=self.main)
        # The apply runs from a linked worktree; the job must still follow the main checkout
        self.linked = self.dir / 'linked'
        git('worktree', 'add', '-q', '-b', 'feature', str(self.linked), cwd=self.main)

    def tearDown(self):
        self.tmp.cleanup()

    def play(self, **settings):
        play = [{'hosts': 'localhost', 'gather_facts': False,
                 'vars': dict({'ansible_facts': {'user_dir': str(self.home), 'user_uid': 'none'}, 'is_linux': False,
                               'is_macos': False, 'ansible_managed': 'Ansible managed',
                               'auto_apply_enabled': False, 'auto_apply_chunks': ['dotfiles', 'agents', 'desktop'],
                               'auto_apply_checkout': ''}, **settings),
                 'tasks': [{'ansible.builtin.include_role': {'name': 'dotfiles', 'tasks_from': 'auto_apply'}}]}]
        path = self.linked / 'play.yml'
        path.write_text(yaml.safe_dump(play))
        ansible = ROOT / '.venv/bin/ansible-playbook'
        env = dict(GIT_ENV, ANSIBLE_NOCOLOR='1', ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'), ANSIBLE_COLLECTIONS_PATH=str(ROOT / 'collections'),
                   ANSIBLE_ROLES_PATH=str(ROOT / 'roles'), ANSIBLE_PYTHON_INTERPRETER=sys.executable)
        return subprocess.run([str(ansible if ansible.exists() else shutil.which('ansible-playbook')),
                               '-i', 'localhost,', '-c', 'local', str(path)], cwd=self.linked, env=env,
                              capture_output=True, text=True, timeout=max(180, TEST_TIMEOUT))

    def test_enable_then_disable(self):
        result = self.play(auto_apply_enabled=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        conf = (self.home / '.config/laptop-setup/auto-apply/auto-apply.conf').read_text()
        self.assertIn(f'\ncheckout={self.main}\n', conf)
        self.assertIn('\nchunks=dotfiles agents desktop\n', conf)
        script = self.home / '.local/bin/laptop-auto-apply'
        self.assertEqual(script.read_bytes(), SCRIPT.read_bytes())
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.home / '.config/laptop-setup').stat().st_mode & 0o777, 0o700)
        result = self.play()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(script.exists())
        self.assertFalse((self.home / '.config/laptop-setup/auto-apply/auto-apply.conf').exists())

    def test_refuses_unsafe_chunks_and_checkouts(self):
        for settings in ({'auto_apply_chunks': ['dotfiles', 'sys_mounts']}, {'auto_apply_chunks': ['repos']},
                         {'auto_apply_chunks': []}, {'auto_apply_chunks': 'dotfiles'},
                         {'auto_apply_checkout': 'relative/path'}, {'auto_apply_enabled': 'yes please'}):
            with self.subTest(settings=settings):
                result = self.play(**dict({'auto_apply_enabled': True}, **settings))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('auto_apply_chunks a non-empty list', result.stdout)
                self.assertFalse((self.home / '.local/bin/laptop-auto-apply').exists())


class AutoApplySettingsTests(unittest.TestCase):
    def test_role_assert_script_and_defaults_agree_on_the_permitted_chunks(self):
        script = set(re.search(r'^permitted=" ([a-z_ ]+) "$', SCRIPT.read_text(), re.M)[1].split())
        tasks = yaml.safe_load(TASKS.read_text())
        that = ' '.join(tasks[0]['ansible.builtin.assert']['that'])
        role = set(re.search(r"reject\('in', \[([^\]]+)\]\)", that)[1].replace("'", '').replace(',', ' ').split())
        self.assertEqual(script, role)
        catalog = yaml.safe_load((ROOT / 'group_vars/all/rollout.yml').read_text())['rollout_catalog']
        for name in script:
            self.assertEqual(catalog[name]['risk'], 'low', name)
            self.assertFalse(name.startswith(('sys_', 'ssh_')), name)
        defaults = yaml.safe_load(DEFAULTS.read_text())
        self.assertIs(defaults['auto_apply_enabled'], False)
        self.assertLessEqual(set(defaults['auto_apply_chunks']), script)

    def test_scheduled_without_a_run_at_load(self):
        plist = (ROOT / 'roles/dotfiles/templates/laptop-auto-apply.plist.j2').read_text()
        self.assertRegex(plist, r'<key>RunAtLoad</key>\s*<false/>')
        self.assertRegex(plist, r'<key>StartInterval</key>\s*<integer>14400</integer>')
        timer = (ROOT / 'roles/dotfiles/templates/laptop-auto-apply.timer.j2').read_text()
        self.assertIn('OnCalendar=*-*-* 00/4:30:00', timer)
        self.assertIn('RandomizedDelaySec=', timer)


if __name__ == '__main__':
    if shutil.which('git') is None:
        sys.exit('git is required')
    unittest.main()
