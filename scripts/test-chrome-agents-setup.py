#!/usr/bin/env python3
"""make chrome-agents-setup (scripts/chrome-agents-setup.py): the native host install, the profile report and the
clicks and pages it hands the owner. Chrome, claude, chrome-agents and the openers are stubs under a temporary HOME;
tmux is real, on its own socket. Nothing reads the real Chrome profiles."""
from pathlib import Path
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts/chrome-agents-setup.py'
TMUX = shutil.which('tmux')
STORE = 'https://chromewebstore.google.com/detail/fcoeoabgfenejglbffodgkkbkcdhcgfn'
SIGN_IN = 'https://accounts.google.com/'
HOST = 'com.anthropic.claude_code_browser_extension.json'

_spec = importlib.util.spec_from_file_location('profile_tests', ROOT / 'scripts/test-agents-chrome-profile.py')
profile_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(profile_tests)
chrome = profile_tests.chrome
PERSONAL, WORK, LOCAL_PARTS = profile_tests.PERSONAL, profile_tests.WORK, profile_tests.LOCAL_PARTS
DATA = profile_tests.MACOS_DATA if sys.platform == 'darwin' else profile_tests.LINUX_DATA


@unittest.skipUnless(TMUX, 'needs tmux')
class SetupTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.home = self.dir / 'home'
        self.bin = self.dir / 'bin'
        self.bin.mkdir()
        self.log = self.dir / 'opened.log'
        self.data = self.home / DATA
        (self.home / 'Applications/Google Chrome.app').mkdir(parents=True)
        self.settings()
        # Every opener records its arguments, one line per call
        for name in ('chrome-agents', 'open', 'google-chrome'):
            self.stub(name, 'printf "%s %s\\n" "$(basename "$0")" "$*" >> ' + str(self.log))
        self.outputs = []
        self.addCleanup(self.assert_no_address)

    def assert_no_address(self):
        for output in self.outputs:
            self.assertNotIn('@', output)
            for part in LOCAL_PARTS:
                self.assertNotIn(part, output)

    def stub(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)

    def settings(self, **changes):
        data = {'profile_name': 'Agents', 'context': 'personal', 'work_domains': ['example.com'],
                'claude_home': str(self.home / '.claude'), 'launcher': 'cper'}
        data.update(changes)
        path = self.home / '.config/laptop-setup/agents-chrome.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def host(self, home=None):
        """Claude Code's host as Claude Code writes it, for HOME/.claude unless home is given."""
        target = Path(home or self.home / '.claude') / 'chrome/chrome-native-host'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('#!/bin/sh\n')
        target.chmod(0o755)
        manifest = self.data / 'NativeMessagingHosts' / HOST
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({'name': HOST[:-5], 'type': 'stdio', 'path': str(target),
                                        'allowed_origins': ['chrome-extension://fcoeoabgfenejglbffodgkkbkcdhcgfn/']}))

    def run_setup(self, *args, env=None):
        environment = {'HOME': str(self.home), 'PATH': '%s:%s' % (self.bin, os.environ.get('PATH', '')),
                       'DISPLAY': ':0', 'CHROME_AGENTS_SETUP_HOST_WAIT': '10', 'TMUX_TMPDIR': str(self.dir)}
        environment.update(env or {})
        result = subprocess.run([sys.executable, '-I', str(SCRIPT), *args], capture_output=True, text=True,
                                env=environment, timeout=60)
        self.outputs.append(result.stdout + result.stderr)
        return result

    def opened(self, expect=0):
        """The openers' calls; they run detached, so wait up to 5 s for EXPECT of them (and 0.5 s more for strays)."""
        deadline = time.monotonic() + 5
        lines = []
        while time.monotonic() < deadline:
            lines = self.log.read_text().splitlines() if self.log.exists() else []
            if len(lines) >= expect:
                break
            time.sleep(0.1)
        time.sleep(0.5)
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_missing_settings_say_to_apply_the_agents_chunk(self):
        (self.home / '.config/laptop-setup/agents-chrome.json').unlink()
        result = self.run_setup()
        self.assertEqual(result.returncode, 1)
        self.assertIn('make apply CHUNK=agents NOKEY=1 NOSUDO=1', result.stderr)

    def test_no_agents_profile_opens_sign_in_and_store_there_only(self):
        self.host()
        chrome(self.data, {'Default': {'name': 'Person 1', 'emails': [PERSONAL]}})
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('native host for Chrome: installed', result.stdout)
        self.assertIn('"Person 1"', result.stdout)
        self.assertIn('your personal Google account only, never a work account', result.stdout)
        self.assertIn('"Add to Chrome"', result.stdout)
        self.assertEqual(self.opened(1), ['chrome-agents %s %s' % (SIGN_IN, STORE)])

    def test_signed_in_profile_with_claude_elsewhere_gets_a_removal_step(self):
        self.host()
        chrome(self.data, {'Default': {'name': 'Person 1', 'emails': [PERSONAL], 'cic': True},
                           'Agents': {'name': 'Your Chrome', 'emails': [PERSONAL]}})
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"Your Chrome"', result.stdout)
        self.assertIn('<- the agents profile', result.stdout)
        self.assertNotIn('Sign in, in', result.stdout)  # already signed in to a personal account
        # one window at a time: the agents profile first, the removal on the next run
        self.assertIn('it opens the page to remove Claude in Chrome from "Person 1" next', result.stdout)
        self.assertEqual(self.opened(1), ['chrome-agents ' + STORE])
        self.log.unlink()
        chrome(self.data, {'Default': {'name': 'Person 1', 'emails': [PERSONAL], 'cic': True},
                           'Agents': {'name': 'Your Chrome', 'emails': [PERSONAL], 'cic': True}})
        result = self.run_setup()
        self.assertIn('Remove Claude in Chrome from the profile "Person 1", in the Chrome window this command '
                      'opens', result.stdout)
        opened = self.opened(1)
        self.assertEqual(len(opened), 1)
        self.assertIn('--profile-directory=Default ' + STORE, opened[0])

    def test_profiles_showing_the_same_name_are_told_apart_by_folder(self):
        """Signed in to one account, both profiles' buttons show its name: each step names the folder too."""
        self.host()
        chrome(self.data, {'Default': {'name': 'Dana', 'emails': [PERSONAL], 'cic': True},
                           'Agents': {'name': 'Dana', 'emails': [PERSONAL], 'cic': True}})
        result = self.run_setup()
        self.assertIn('"Dana" (folder Default; another profile shows the same name)', result.stdout)
        self.assertIn('Remove Claude in Chrome from the profile "Dana" (folder Default', result.stdout)

    def test_two_other_profiles_with_claude_are_cleared_one_window_per_run(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True},
                           'Default': {'name': 'Person 1', 'emails': [PERSONAL], 'cic': True},
                           'Profile 2': {'name': 'Bots', 'cic': True}})
        result = self.run_setup()
        self.assertIn('Remove Claude in Chrome from the profile "Person 1"', result.stdout)
        self.assertIn('remove Claude in Chrome from "Bots" next', result.stdout)
        opened = self.opened(1)
        self.assertEqual(len(opened), 1)
        self.assertIn('--profile-directory=Default ' + STORE, opened[0])

    def test_a_sign_out_step_does_not_hold_back_the_removal(self):
        """Only a step with its own window defers the removal page; signing out needs none."""
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [WORK], 'cic': True},
                           'Default': {'name': 'Person 1', 'emails': [PERSONAL], 'cic': True}})
        result = self.run_setup()
        self.assertIn('Sign out the work account', result.stdout)
        self.assertIn('Remove Claude in Chrome from the profile "Person 1"', result.stdout)
        self.assertEqual(len(self.opened(1)), 1)
        # the window opened is Default's: the sign-out step must not call the agents window the newest one
        sign_out = next(line for line in result.stdout.splitlines() if 'Sign out the work account' in line)
        self.assertNotIn('newest', sign_out)

    def test_unreadable_settings_open_nothing_while_asking_to_quit_chrome(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True},
                           'Default': {'name': 'Person 1', 'emails': [PERSONAL], 'cic': True},
                           'Profile 2': {'name': 'Bots'}})
        (self.data / 'Profile 2/Secure Preferences').write_text('not json')
        result = self.run_setup()
        self.assertIn('could not be read in "Bots"', result.stdout)
        self.assertNotIn('Remove Claude', result.stdout)
        self.assertEqual(self.opened(), [])

    def test_unreadable_agents_profile_opens_no_sign_in(self):
        """Unreadable settings look like no sign-in and no extension: ask to quit Chrome, never open its pages."""
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        (self.data / 'Agents/Preferences').write_text('not json')
        result = self.run_setup()
        self.assertIn('could not be read in "Agents"', result.stdout)
        self.assertNotIn('Sign in', result.stdout)
        self.assertNotIn('Install Claude', result.stdout)
        self.assertEqual(self.opened(), [])

    def test_internal_profiles_listed_in_local_state_are_ignored_too(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True},
                           'Guest Profile': {'name': 'Guest', 'cic': True},
                           'System Profile': {'name': 'System'}})
        (self.data / 'System Profile/Secure Preferences').write_text('not json')
        result = self.run_setup()
        self.assertIn('Agents profile ready', result.stdout)
        self.assertNotIn('Guest', result.stdout)

    def test_chrome_internal_profiles_are_not_listed(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        profile_tests.write_json(self.data / 'System Profile/Preferences', {})
        profile_tests.write_json(self.data / 'Guest Profile/Preferences', {})
        result = self.run_setup()
        self.assertNotIn('unnamed profile', result.stdout)
        self.assertIn('Agents profile ready', result.stdout)

    def test_ready_profile_prints_the_gmail_check_and_opens_nothing(self):
        self.host()
        chrome(self.data, {'Default': {'name': 'Person 1', 'emails': [PERSONAL]},
                           'Profile 2': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Agents profile ready', result.stdout)
        self.assertIn('cper --chrome "Open https://mail.google.com/', result.stdout)
        self.assertEqual(self.opened(), [])

    def test_work_account_in_a_personal_profile_must_be_signed_out(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [WORK], 'cic': True}})
        result = self.run_setup()
        self.assertIn('Sign out the work account', result.stdout)
        self.assertIn('1 work', result.stdout)

    def test_work_context_without_a_work_account_asks_for_one(self):
        self.host()
        self.settings(context='work')
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        result = self.run_setup()
        self.assertIn('Sign in to your work Google account too', result.stdout)
        self.assertIn('already used in another profile', result.stdout)
        self.assertEqual(self.opened(1), ['chrome-agents ' + SIGN_IN])

    def test_other_profiles_without_an_agents_one_ask_before_making_one(self):
        self.host()
        chrome(self.data, {'Default': {'name': 'Person 1', 'emails': [PERSONAL]},
                           'Profile 3': {'name': 'Bots'}})
        result = self.run_setup()
        self.assertIn('rename it to "Agents"', result.stdout)
        self.assertIn('"Bots"', result.stdout)
        self.assertEqual(self.opened(), [])

    def test_work_domains_with_an_at_sign_count_in_the_table(self):
        self.host()
        self.settings(context='work', work_domains=['@Example.com'])
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [WORK], 'cic': True}})
        result = self.run_setup()
        self.assertIn('1 work', result.stdout)
        self.assertIn('Agents profile ready', result.stdout)

    def test_work_context_without_work_domains_stops_instead_of_looping(self):
        self.settings(context='work', work_domains=[])
        result = self.run_setup()
        self.assertEqual(result.returncode, 1)
        self.assertIn('agents_chrome_work_domains', result.stderr)

    def test_chrome_signed_in_work_account_needs_a_chrome_sign_out_too(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [WORK], 'cic': True}})  # user_name: Chrome sign-in
        self.assertIn('the profile button > "Sign out"', self.run_setup().stdout)

    def test_duplicate_names_stop_at_the_rename(self):
        self.host()
        chrome(self.data, {'Profile 1': {'name': 'Agents'}, 'Profile 2': {'name': 'Agents'}})
        result = self.run_setup()
        self.assertIn('rename all but one', result.stdout)
        self.assertEqual(self.opened(), [])

    def test_no_open_prints_the_pages_instead(self):
        self.host()
        chrome(self.data, {'Default': {'name': 'Person 1', 'emails': [PERSONAL], 'cic': True}})
        result = self.run_setup('--no-open')
        self.assertIn('chrome-agents %s %s' % (SIGN_IN, STORE), result.stdout)
        self.assertIn('remove Claude in Chrome from "Person 1" next', result.stdout)
        self.assertEqual(self.opened(), [])

    def test_missing_host_is_installed_by_a_detached_claude(self):
        """The claude stub writes the host as Claude Code does at start, then waits like an interactive session;
        the script ends it once the manifest is there."""
        target = self.home / '.claude/chrome/chrome-native-host'
        manifest = self.data / 'NativeMessagingHosts' / HOST
        body = {'name': HOST[:-5], 'type': 'stdio', 'path': str(target),
                'allowed_origins': ['chrome-extension://fcoeoabgfenejglbffodgkkbkcdhcgfn/']}
        self.stub('claude', '\n'.join([
            '[ "$1" = --chrome ] || exit 3',
            '[ "$CLAUDE_CONFIG_DIR" = %s ] || exit 4' % (self.home / '.claude'),
            'mkdir -p %s %s' % (shell(target.parent), shell(manifest.parent)),
            "printf '#!/bin/sh\\n' > %s; chmod 755 %s" % (shell(target), shell(target)),
            "printf '%%s' %s > %s" % (shell(json.dumps(body)), shell(manifest)),
            'touch %s; sleep 60' % shell(self.dir / 'claude-started')]))
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.dir / 'claude-started').exists())
        self.assertIn('native host for Chrome: installed now', result.stdout)
        self.assertIn('Agents profile ready', result.stdout)
        alive = subprocess.run([TMUX, '-L', 'chrome-agents-setup', 'has-session'], capture_output=True,
                               env={'TMUX_TMPDIR': str(self.dir), 'PATH': os.environ.get('PATH', '')})
        self.assertNotEqual(alive.returncode, 0, 'the claude session was left running')

    def test_host_for_another_home_is_reinstalled_and_failure_says_what_to_run(self):
        self.host(home=self.home / '.claude-per2')
        self.stub('claude', 'exit 1')
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        result = self.run_setup(env={'CHROME_AGENTS_SETUP_HOST_WAIT': '2'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('NOT installed', result.stdout)
        self.assertIn('run cper --chrome once', result.stdout)
        self.assertNotIn('ready', result.stdout)  # a profile set up right is not ready without the host

    def test_stale_tmux_server_from_a_killed_run_is_ended_first(self):
        env = {'TMUX_TMPDIR': str(self.dir), 'PATH': os.environ.get('PATH', '')}
        subprocess.run([TMUX, '-L', 'chrome-agents-setup', 'new-session', '-d', '-s', 'host', 'sleep 60'],
                       env=env, check=True)
        self.addCleanup(subprocess.run, [TMUX, '-L', 'chrome-agents-setup', 'kill-server'], env=env,
                        capture_output=True)
        self.stub('claude', 'exit 1')
        result = self.run_setup(env={'CHROME_AGENTS_SETUP_HOST_WAIT': '1'})
        self.assertNotIn('tmux could not start', result.stdout)
        self.assertIn('did not write its native host', result.stdout)

    def test_unreadable_other_profile_is_not_ready(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True},
                           'Default': {'name': 'Person 1', 'emails': [PERSONAL]}})
        (self.data / 'Default/Secure Preferences').write_text('not json')
        result = self.run_setup()
        self.assertIn('could not be read in "Person 1"', result.stdout)
        self.assertNotIn('ready', result.stdout)

    def test_folder_missing_from_local_state_still_counts(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        profile_tests.write_json(self.data / 'Profile 7/Preferences',
                                 {'extensions': {'settings': {'fcoeoabgfenejglbffodgkkbkcdhcgfn': {'state': 1, 'location': 1}}}})
        result = self.run_setup()
        self.assertIn('Remove Claude in Chrome from the profile an unnamed profile (folder Profile 7)', result.stdout)

    def test_button_name_is_the_google_name_on_a_default_name_and_never_an_address(self):
        self.host()
        chrome(self.data, {'Agents': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True},
                           'Default': {'name': 'Person 1', 'emails': [PERSONAL], 'cic': True},
                           'Profile 2': {'name': PERSONAL, 'cic': True}})
        state = json.loads((self.data / 'Local State').read_text())
        state['profile']['info_cache']['Default'].update(is_using_default_name=True, gaia_given_name='Carol')
        (self.data / 'Local State').write_text(json.dumps(state))
        result = self.run_setup()
        self.assertIn('Remove Claude in Chrome from the profile "Carol"', result.stdout)
        self.assertIn('an unnamed profile (folder Profile 2)', result.stdout)


def shell(value):
    return "'" + str(value).replace("'", "'\\''") + "'"


if __name__ == '__main__':
    unittest.main()
