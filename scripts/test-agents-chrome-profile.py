#!/usr/bin/env python3
"""The agents' Chrome profile (roles/claude/tasks/chrome_agents.yml, docs/chrome.md): the agents-chrome-profile smoke
check (roles/claude/files/browser-guard.py agents-profile, wired in scripts/smoke-test.sh), the chrome-agents launcher
(templates/chrome-agents.py.j2) and the role defaults per profile. Every Chrome directory here is a fake one under a
temporary HOME; nothing reads the real Chrome profiles."""
from pathlib import Path
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / 'roles/claude/files/browser-guard.py'
SMOKE = ROOT / 'scripts/smoke-test.sh'
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists() and shutil.which('ansible-playbook'):
    ANSIBLE = Path(shutil.which('ansible-playbook'))
BASH = shutil.which('bash')
TIMEOUT = max(180, int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '0')))
CLAUDE = 'fcoeoabgfenejglbffodgkkbkcdhcgfn'
LINUX_DATA = '.config/google-chrome'
MACOS_DATA = 'Library/Application Support/Google/Chrome'
# Account addresses the fake profiles hold: no output may contain any part before the @
WORK = 'alice.worker@example.com'
WORK_SUB = 'bob.builder@corp.example.com'
PERSONAL = 'carol.personal@gmail.com'
LOOKALIKE = 'dave.lookalike@notexample.com'  # not a work domain: example.com matches only itself and its subdomains
LOCAL_PARTS = ['alice.worker', 'bob.builder', 'carol.personal', 'dave.lookalike']


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)


def chrome(data_dir, profiles, local_state=None):
    """A fake Chrome user data dir. profiles: {directory: {'name', 'emails', 'cic', 'secure_cic', 'prefs'}};
    'user_name' (Local State only) and 'accounts' (Preferences only) override where the emails go."""
    cache = {}
    for directory, spec in profiles.items():
        emails = spec.get('emails', [])
        info = {'name': spec.get('name', directory)}
        user_name = spec.get('user_name', emails[0] if emails else None)
        if user_name:
            info.update(user_name=user_name, gaia_id='1')
        cache[directory] = info
        prefs = {'account_info': [{'email': e, 'gaia': '1', 'full_name': 'x'} for e in spec.get('accounts', emails)]}
        if spec.get('cic'):
            prefs['extensions'] = {'settings': {CLAUDE: {'state': 1, 'location': 1}}}
        write_json(data_dir / directory / 'Preferences', spec.get('prefs', prefs))
        if spec.get('secure_cic'):
            write_json(data_dir / directory / 'Secure Preferences',
                       {'extensions': {'settings': {CLAUDE: {'location': 1}}}})
        # files the check must never open
        write_json(data_dir / directory / 'Cookies', 'not json')
        write_json(data_dir / directory / 'Login Data', 'not json')
    write_json(data_dir / 'Local State',
               local_state if local_state is not None else {'profile': {'info_cache': cache}})


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.home = self.dir / 'home'
        self.home.mkdir()
        self.outputs = []
        self.addCleanup(self.assert_no_address)

    def assert_no_address(self):
        for output in self.outputs:
            self.assertNotIn('@', output)
            for part in LOCAL_PARTS:
                self.assertNotIn(part, output)


class HelperTests(Base):
    """browser-guard.py agents-profile, run as the smoke check runs it."""

    def check(self, context='work', domains='example.com', name='Agents', data=LINUX_DATA):
        result = subprocess.run([sys.executable, '-I', str(GUARD), 'agents-profile', str(self.home / data), name,
                                 context, domains], capture_output=True, text=True, env={'HOME': str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.outputs.append(result.stdout + result.stderr)
        status, _, detail = result.stdout.strip().partition('|')
        self.assertIn(status, ['PASS', 'WARN'])  # never FAIL
        return status, detail

    def test_missing_profile_says_how_to_make_it(self):
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('run chrome-agents and sign in', detail)
        chrome(self.home / LINUX_DATA, {'Default': {'name': 'Person 1', 'emails': [PERSONAL]}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn("no Chrome profile named 'Agents'", detail)

    def test_work_profile_found_by_display_name_passes(self):
        chrome(self.home / LINUX_DATA, {'Default': {'name': 'Me', 'emails': [PERSONAL]},
                                        'Profile 3': {'name': 'Agents', 'emails': [WORK, PERSONAL], 'cic': True}})
        status, detail = self.check()
        self.assertEqual(status, 'PASS', detail)
        self.assertIn('Profile 3', detail)
        self.assertIn('2 signed-in account(s), work 1 [example.com], other 1 [gmail.com]', detail)

    def test_subdomain_counts_as_work(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK_SUB], 'cic': True}})
        self.assertEqual(self.check()[0], 'PASS')

    def test_fallback_directory_counts_when_no_profile_has_the_name(self):
        chrome(self.home / LINUX_DATA, {'Agents': {'name': 'Person 2', 'emails': [WORK], 'cic': True}})
        self.assertEqual(self.check()[0], 'PASS')

    def test_custom_name(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Bots', 'emails': [WORK], 'cic': True}})
        self.assertEqual(self.check(name='Bots')[0], 'PASS')
        self.assertEqual(self.check()[0], 'WARN')

    def test_duplicate_names_warn(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True},
                                        'Profile 2': {'name': 'Agents'}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('2 Chrome profiles are named', detail)
        self.assertIn('Profile 1, Profile 2', detail)

    def test_work_context_needs_domains_and_a_work_account(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        status, detail = self.check(domains='')
        self.assertEqual(status, 'WARN')
        self.assertIn('set agents_chrome_work_domains in config.yml', detail)
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('no signed-in account in agents_chrome_work_domains', detail)
        self.assertIn('other 1 [gmail.com]', detail)

    def test_personal_context_rejects_work_accounts(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        self.assertEqual(self.check(context='personal')[0], 'PASS')
        self.assertEqual(self.check(context='personal', domains='')[0], 'PASS')  # no domains: nothing is work
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [PERSONAL, WORK], 'cic': True}})
        status, detail = self.check(context='personal')
        self.assertEqual(status, 'WARN')
        self.assertIn('a personal-only profile has 1 account(s) in agents_chrome_work_domains', detail)
        self.assertIn('[example.com]', detail)

    def test_signed_out_personal_profile_passes(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'cic': True}})
        status, detail = self.check(context='personal')
        self.assertEqual(status, 'PASS', detail)
        self.assertIn('0 signed-in account(s)', detail)

    def test_claude_extension_only_in_the_agents_profile(self):
        chrome(self.home / LINUX_DATA, {'Default': {'name': 'Me', 'emails': [PERSONAL]},
                                        'Profile 1': {'name': 'Agents', 'emails': [WORK]}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('Claude in Chrome is not installed in it', detail)
        chrome(self.home / LINUX_DATA, {'Default': {'name': 'Me', 'emails': [PERSONAL], 'cic': True},
                                        'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('Claude in Chrome is also installed in Default', detail)

    def test_secure_preferences_count_and_uninstalled_external_does_not(self):
        chrome(self.home / MACOS_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'secure_cic': True}})
        self.assertEqual(self.check(data=MACOS_DATA)[0], 'PASS')
        prefs = {'account_info': [{'email': WORK}],
                 # an external extension the user removed keeps its location
                 'extensions': {'settings': {CLAUDE: {'state': 2, 'location': 1, 'path': 'x'}}}}
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'prefs': prefs}})
        self.assertIn('not installed in it', self.check()[1])

    def test_empty_entry_left_after_an_uninstall_does_not_count(self):
        """Chrome on macOS keeps an empty Secure Preferences entry for an extension the user removed."""
        chrome(self.home / MACOS_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'secure_cic': True},
                                        'Default': {'name': 'Me', 'emails': [PERSONAL]}})
        write_json(self.home / MACOS_DATA / 'Default/Secure Preferences', {'extensions': {'settings': {CLAUDE: {}}}})
        self.assertEqual(self.check(data=MACOS_DATA)[0], 'PASS')
        write_json(self.home / MACOS_DATA / 'Profile 1/Secure Preferences', {'extensions': {'settings': {CLAUDE: {}}}})
        self.assertIn('not installed in it', self.check(data=MACOS_DATA)[1])

    def test_disabled_or_path_only_entry_still_counts(self):
        """Removing it is what matters: a disabled copy, or one recorded by path only, is still installed."""
        for entry in ({'location': 1, 'disable_reasons': [1]}, {'path': 'fcoe/1.0_0'}, {'state': 0, 'location': 1}):
            with self.subTest(entry=entry):
                chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True},
                                                'Default': {'name': 'Me', 'emails': [PERSONAL]}})
                write_json(self.home / LINUX_DATA / 'Default/Preferences', {'extensions': {'settings': {CLAUDE: entry}}})
                self.assertIn('also installed in Default', self.check()[1])

    def test_chrome_internal_profiles_are_left_out(self):
        """System Profile and Guest Profile are Chrome's own, even when listed in Local State or unreadable."""
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True},
                                        'Guest Profile': {'name': 'Guest', 'cic': True}})
        write_json(self.home / LINUX_DATA / 'System Profile/Preferences', 'not json')
        self.assertEqual(self.check()[0], 'PASS')

    def test_unreadable_files_warn(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents'}}, local_state='{broken')
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn("cannot read Chrome's Local State", detail)
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'prefs': '{broken'}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('cannot read its Preferences', detail)
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True},
                                        'Profile 2': {'name': 'Other', 'prefs': '[]'}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('cannot read the preferences of Profile 2', detail)

    def test_bad_context_warns(self):
        status, detail = self.check(context='Work')
        self.assertEqual(status, 'WARN')
        self.assertIn('set work or personal', detail)

    def test_unsafe_profile_directory_is_ignored(self):
        state = {'profile': {'info_cache': {'../escape': {'name': 'Agents'}}}}
        chrome(self.home / LINUX_DATA, {}, local_state=state)
        self.assertIn('no Chrome profile named', self.check()[1])

    def test_each_account_source_counts_alone(self):
        # the work account only in Local State's user_name, then only in Preferences' account_info
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'user_name': WORK, 'accounts': [PERSONAL],
                                                      'cic': True}})
        status, detail = self.check()
        self.assertEqual(status, 'PASS', detail)
        self.assertIn('work 1 [example.com], other 1 [gmail.com]', detail)
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'user_name': PERSONAL, 'accounts': [WORK],
                                                      'cic': True}})
        self.assertEqual(self.check()[0], 'PASS')
        status, detail = self.check(context='personal')
        self.assertEqual(status, 'WARN')
        self.assertIn('personal-only profile has 1 account(s)', detail)

    def test_a_lookalike_domain_is_not_work(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [LOOKALIKE], 'cic': True}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('work 0, other 1 [notexample.com]', detail)
        self.assertEqual(self.check(context='personal')[0], 'PASS')

    def test_claude_extension_only_in_another_profiles_secure_preferences(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True},
                                        'Profile 2': {'name': 'Me', 'secure_cic': True}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertIn('Claude in Chrome is also installed in Profile 2', detail)

    def test_only_chrome_style_directory_names_are_printed(self):
        odd = 'Work <b>x'
        chrome(self.home / LINUX_DATA, {odd: {'name': 'Agents', 'emails': [WORK], 'cic': True},
                                        'Profile 2': {'name': 'Agents'}})
        status, detail = self.check()
        self.assertIn('Profile 2, 1 other profile(s)', detail)
        self.assertNotIn(odd, detail)
        chrome(self.home / LINUX_DATA, {odd: {'name': 'Agents', 'emails': [WORK]},
                                        'Other dir': {'name': 'Me', 'cic': True},
                                        'Third': {'name': 'You', 'prefs': '{broken'}})
        status, detail = self.check()
        self.assertEqual(status, 'WARN')
        self.assertTrue(detail.startswith("The agents profile ('Agents', work context)"), detail)
        self.assertIn('also installed in 1 other profile(s)', detail)
        self.assertIn('cannot read the preferences of 1 other profile(s)', detail)
        for name in (odd, 'Other dir', 'Third'):
            self.assertNotIn(name, detail)

    def test_huge_or_deeply_nested_files_are_unreadable(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True}})
        prefs = self.home / LINUX_DATA / 'Profile 1/Preferences'
        prefs.write_text('[' * 200000 + ']' * 200000)
        self.assertIn('cannot read its Preferences', self.check()[1])
        prefs.unlink()
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True}})
        self.assertEqual(self.check()[0], 'PASS')
        state = self.home / LINUX_DATA / 'Local State'
        with open(state, 'a') as handle:  # still valid JSON, but over the 64 MiB cap
            handle.write(' ' * (64 * 1024 * 1024))
        self.assertIn("cannot read Chrome's Local State", self.check()[1])


class SmokeBlockTests(Base):
    """The agents-chrome-profile check inside smoke-test.sh's browser block, on both platforms' paths."""

    def setUp(self):
        super().setUp()
        source = SMOKE.read_text()
        start = source.index('# Browser control by agents')
        self.block = source[start:source.index('unset _browser_cli _browser_cli_dl', start)]
        self.stubs = self.dir / 'stubs'
        self.stubs.mkdir()
        for name, body in [('ss', ''), ('lsof', ''), ('ps', ''), ('timeout', 'shift; exec "$@"')]:
            (self.stubs / name).write_text('#!/bin/sh\n' + body + '\n')
            (self.stubs / name).chmod(0o755)
        self.tools = self.dir / 'tools'
        self.tools.mkdir()
        for name in ['mktemp', 'rm', 'head', 'tail', 'tr', 'grep', 'awk', 'mkdir', 'cat']:
            (self.tools / name).symlink_to(shutil.which(name))
        (self.tools / 'python3').symlink_to(sys.executable)
        self.chrome_bin = self.dir / 'chrome'
        self.chrome_bin.write_text('')

    def run_block(self, linux=True, context='work', domains='example.com', name='Agents', job=False,
                  check='agents-chrome-profile'):
        prelude = ('record() { printf "%s|%s|%s\\n" "$1" "$2" "${3:-}"; }\n'
                   f'CONTAINER="" SYSTEM_ONLY=false IS_LINUX={"true" if linux else "false"} '
                   f'SCRIPT_DIR={shlex.quote(str(ROOT / "scripts"))}\n'
                   '_browser_cli=yes _browser_cli_dl=yes _bc_home2="$HOME/.claude-per2" _bc_home2_off=false '
                   '_bc_home1="$HOME/.claude"\n'
                   f'_bc_chrome={shlex.quote(str(self.chrome_bin))} _bc_agents_name={shlex.quote(name)} '
                   f'_bc_agents_context={shlex.quote(context)} _bc_agents_domains={shlex.quote(domains)}\n')
        env = {'HOME': str(self.home), 'LC_ALL': 'C', 'PATH': f'{self.stubs}:{self.tools}'}
        if job:
            env['LAPTOP_AUTO_APPLY_RUNNING'] = '1'
        result = subprocess.run([BASH, '-c', prelude + self.block], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.outputs.append(result.stdout + result.stderr)
        lines = {line.split('|')[0]: line.split('|', 2)[1:] for line in result.stdout.splitlines()}
        return lines[check]

    def test_chrome_not_installed_is_not_applicable(self):
        self.chrome_bin.unlink()
        self.assertEqual(self.run_block(), ['PASS', 'not applicable (Chrome not installed)'])

    def test_linux_and_macos_paths(self):
        profiles = {'Profile 3': {'name': 'Agents', 'emails': [WORK, PERSONAL], 'cic': True}}
        chrome(self.home / MACOS_DATA, profiles)
        self.assertEqual(self.run_block()[0], 'WARN')  # Linux reads only ~/.config/google-chrome
        status, detail = self.run_block(linux=False)
        self.assertEqual(status, 'PASS', detail)
        chrome(self.home / LINUX_DATA, profiles)
        self.assertEqual(self.run_block()[0], 'PASS')

    @unittest.skipIf(os.geteuid() == 0, 'root reads a mode 000 file')
    def test_unreadable_chrome_data_in_the_macos_auto_apply_job_is_not_a_failure(self):
        # A launchd job cannot read another app's data on macOS: only there, and only a permission error, passes with
        # a note; a corrupt Local State still warns
        local_state = self.home / MACOS_DATA / 'Local State'
        local_state.parent.mkdir(parents=True)
        local_state.write_text('{}')
        local_state.chmod(0)
        self.addCleanup(local_state.chmod, 0o600)
        status, detail = self.run_block(linux=False, job=True)
        self.assertEqual(status, 'PASS', detail)
        self.assertIn('not checked from the auto-apply job', detail)
        self.assertEqual(self.run_block(linux=False), ['WARN', "cannot read Chrome's Local State: permission denied"])
        local_state.chmod(0o600)
        local_state.write_text('{')
        self.assertEqual(self.run_block(linux=False, job=True),
                         ['WARN', "cannot read Chrome's Local State; quit Chrome and re-run"])
        (self.home / LINUX_DATA).mkdir(parents=True)
        (self.home / LINUX_DATA / 'Local State').write_text('{}')
        (self.home / LINUX_DATA / 'Local State').chmod(0)
        self.addCleanup((self.home / LINUX_DATA / 'Local State').chmod, 0o600)
        self.assertEqual(self.run_block(job=True), ['WARN', "cannot read Chrome's Local State: permission denied"])
        chrome(self.home / MACOS_DATA, {'Profile 1': {'name': 'Agents', 'emails': [PERSONAL], 'cic': True}})
        self.assertEqual(self.run_block(linux=False, job=True)[0], 'WARN')  # a readable profile's warning stays

    @unittest.skipIf(os.geteuid() == 0, 'root lists a mode 000 folder')
    def test_unlistable_browser_folder_is_not_a_clean_playwright_check(self):
        # The helper picks its folders by the platform it runs on, so use this host's
        mac = sys.platform == 'darwin'
        chrome_root = self.home / (MACOS_DATA if mac else LINUX_DATA)
        chromium = self.home / ('Library/Application Support/Chromium' if mac else '.config/chromium')
        chrome_root.mkdir(parents=True)
        chrome_root.chmod(0)
        self.addCleanup(chrome_root.chmod, 0o700)
        check = 'playwright-extension'
        status, detail = self.run_block(linux=False, job=True, check=check)
        self.assertEqual(status, 'PASS', detail)
        self.assertIn('not checked from the auto-apply job', detail)
        self.assertEqual(self.run_block(linux=False, check=check), ['WARN', f'cannot list {chrome_root} to look for the Playwright extension'])
        self.assertEqual(self.run_block(job=True, check=check)[0], 'WARN')
        (chromium / 'Default/Extensions/mmlmfjhmonkocbjadbfplnigmagldckm').mkdir(parents=True)
        status, detail = self.run_block(linux=False, job=True, check=check)
        self.assertEqual(status, 'WARN')
        self.assertIn(f'is in: {chromium}/Default', detail)
        chrome_root.chmod(0o700)
        (chromium / 'Default/Extensions/mmlmfjhmonkocbjadbfplnigmagldckm').rmdir()
        self.assertEqual(self.run_block(check=check), ['PASS', ''])
        (self.tools / 'python3').unlink()
        (self.tools / 'python3').write_text('#!/bin/sh\nexit 1\n')
        (self.tools / 'python3').chmod(0o755)
        self.assertEqual(self.run_block(check=check), ['WARN', 'the extension check did not run (browser-guard.py extension)'])

    def test_only_a_lone_missing_extension_is_the_owner_step(self):
        data = self.home / LINUX_DATA
        chrome(data, {'Profile 1': {'name': 'Agents', 'emails': [WORK]}})
        status, detail = self.run_block()
        self.assertEqual(status, 'WARN')
        self.assertTrue(detail.endswith('(docs/chrome.md) (owner step)'), detail)
        chrome(data, {'Profile 1': {'name': 'Agents', 'emails': [WORK]}, 'Default': {'name': 'Me', 'cic': True}})
        status, detail = self.run_block()
        self.assertEqual(status, 'WARN')
        self.assertNotIn('(owner step)', detail)

    @unittest.skipIf(os.geteuid() == 0, 'root lists a mode 000 folder')
    def test_an_unlistable_data_directory_is_not_the_owner_step(self):
        data = self.home / LINUX_DATA
        chrome(data, {'Profile 1': {'name': 'Agents', 'emails': [WORK]}})
        data.chmod(0o300)  # traversable, not listable
        self.addCleanup(data.chmod, 0o700)
        status, detail = self.run_block()
        self.assertEqual(status, 'WARN')
        self.assertIn('cannot list its data directory', detail)
        self.assertNotIn('(owner step)', detail)

    def test_every_warning_reaches_the_record(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [PERSONAL, WORK]},
                                        'Default': {'name': 'Me', 'cic': True}})
        status, detail = self.run_block(context='personal')
        self.assertEqual(status, 'WARN')
        for text in ['personal-only profile has 1 account(s)', 'not installed in it', 'also installed in Default']:
            self.assertIn(text, detail)
        self.assertIn('set agents_chrome_work_domains', self.run_block(domains='')[1])

    def test_newline_separated_domains_from_config(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True}})
        self.assertEqual(self.run_block(domains='other.test\nexample.com')[0], 'PASS')
        self.assertEqual(self.run_block(domains='other.test')[0], 'WARN')

    def test_missing_helper_output_warns(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Agents', 'emails': [WORK], 'cic': True}})
        (self.tools / 'python3').unlink()
        (self.tools / 'python3').write_text('#!/bin/sh\nexit 1\n')
        (self.tools / 'python3').chmod(0o755)
        self.assertEqual(self.run_block(), ['WARN', 'the profile check did not run (browser-guard.py agents-profile)'])

    def test_config_values_and_context_default_per_profile(self):
        source = SMOKE.read_text()
        readers = source[source.index('_cfg_read() { # mode key'):source.index('profile="work"\n')]
        start = source.index("# The agents' Chrome profile (agents-chrome-profile)")
        lines = source[start:source.index('\n', source.index('_bc_agents_domains=$(', start)) + 1]
        config = self.dir / 'config.yml'

        def read(text, profile):
            config.write_text(text)
            script = (readers + f'_cfg={shlex.quote(str(config))} profile={profile}\n' + lines
                      + 'printf "%s|%s|%s" "$_bc_agents_name" "$_bc_agents_context" "${_bc_agents_domains//$\'\\n\'/,}"')
            result = subprocess.run([BASH, '-c', script], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        self.assertEqual(read('profile: work\n', 'work'), '|work|')
        self.assertEqual(read('profile: personal\n', 'personal'), '|personal|')
        self.assertEqual(read('agents_chrome_context: personal\n', 'work'), '|personal|')
        self.assertEqual(read("agents_chrome_profile_name: 'Agent Work'\nagents_chrome_work_domains: [example.com, "
                              'example.org]\n', 'work'), 'Agent Work|work|example.com,example.org')
        self.assertEqual(read('agents_chrome_work_domains:\n  - example.com\n', 'work'), '|work|example.com')


def play(home, workdir, **variables):
    """Run tasks/chrome_agents.yml through the claude role (so its defaults apply) for a fake home; returns the
    result and the three variables as the role saw them (None when the play failed)."""
    tasks = [{'ansible.builtin.include_role': {'name': 'claude', 'tasks_from': 'chrome_agents', 'public': True}},
             {'ansible.builtin.copy': {
                 'dest': str(workdir / 'vars.json'), 'mode': '0600',
                 'content': '{{ {"name": agents_chrome_profile_name, "context": agents_chrome_context, '
                            '"domains": agents_chrome_work_domains, '
                            '"ask_first": agents_chrome_ask_first | bool} | to_json }}'}}]
    playbook = workdir / 'play.yml'
    playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'tasks': tasks,
                                         'vars': {'ansible_facts': {'user_dir': str(home)}, **variables}}]))
    (workdir / 'vars.json').unlink(missing_ok=True)
    result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
                            capture_output=True, text=True, timeout=TIMEOUT, cwd=workdir,
                            env={**os.environ, 'HOME': str(home), 'ANSIBLE_NOCOLOR': '1',
                                 'ANSIBLE_LOCAL_TEMP': str(workdir / 'tmp'),
                                 'ANSIBLE_ROLES_PATH': str(ROOT / 'roles'),
                                 'ANSIBLE_COLLECTIONS_PATH': str(ROOT / 'collections'),
                                 'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})
    seen = json.loads((workdir / 'vars.json').read_text()) if result.returncode == 0 else None
    return result, seen


class RoleTests(Base):
    """tasks/chrome_agents.yml through the claude role (its defaults), and the launcher it deploys."""

    def run_play(self, ok=True, **variables):
        result, seen = play(self.home, self.dir, **variables)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return seen if ok else result.stdout

    def policy(self):
        result = subprocess.run([sys.executable, '-I', str(self.home / '.local/bin/chrome-agents'), '--policy'],
                                capture_output=True, text=True, env={'HOME': str(self.home), 'PATH': str(self.home)})  # no real opener
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_defaults_per_profile_and_validation(self):
        self.assertEqual(self.run_play(profile='work'),
                         {'name': 'Agents', 'context': 'work', 'domains': [], 'ask_first': False})
        self.assertEqual(self.policy(), 'work profile: use without asking; confirm sends, payments, terms and '
                                        'signatures with the owner first; only work accounts for work content. Have '
                                        'claude-in-chrome tools: run `chrome-agents` (opens Chrome), then use them. '
                                        'None: `chrome-agents`, then per worker `agent-start run --pair claude/personal '
                                        '--group work --chrome --no-worktree --dir D --name N --prompt-file F` (it '
                                        'writes in D). A signed-out work app may be signed in by SSO button or account '
                                        "email (never a sign-up); a password, code or consent is the owner's\n")
        usage = subprocess.run([sys.executable, '-I', str(self.home / '.local/bin/chrome-agents'), '--help'],
                               capture_output=True, text=True, env={'HOME': str(self.home), 'PATH': str(self.home)})
        self.assertEqual((usage.returncode, usage.stderr), (0, ''))
        self.assertIn('chrome-agents [URL...]', usage.stdout)
        self.assertIn(self.policy(), usage.stdout)
        self.assertEqual(self.run_play(profile='personal'),
                         {'name': 'Agents', 'context': 'personal', 'domains': [], 'ask_first': True})
        self.assertEqual(self.policy(), 'personal profile: ask the owner before using it\n')
        self.assertEqual(self.run_play()['context'], 'work')  # no profile: the role's fallback, work
        self.assertEqual(self.run_play(profile='personal', agents_chrome_context='work'),
                         {'name': 'Agents', 'context': 'work', 'domains': [], 'ask_first': False})
        # the owner can make a work machine ask first, or (his call) a personal one not
        self.assertTrue(self.run_play(profile='work', agents_chrome_ask_first=True)['ask_first'])
        self.assertEqual(self.policy(), 'work profile: ask the owner before using it\n')
        self.assertFalse(self.run_play(profile='personal', agents_chrome_ask_first='no')['ask_first'])
        self.assertIn('personal profile: use without asking', self.policy())
        self.assertEqual(self.run_play(agents_chrome_work_domains=['Example.COM', 'corp.example.org'])['domains'],
                         ['Example.COM', 'corp.example.org'])
        launcher = self.home / '.local/bin/chrome-agents'
        self.assertEqual(launcher.stat().st_mode & 0o777, 0o755)
        # make chrome-agents-setup's settings: the same values, domains lowercased, the personal claude.ai home
        settings = self.home / '.config/laptop-setup/agents-chrome.json'
        self.assertEqual(json.loads(settings.read_text()),
                         {'profile_name': 'Agents', 'context': 'work', 'work_domains': ['example.com',
                                                                                        'corp.example.org'],
                          'claude_home': str(self.home / '.claude'), 'launcher': 'cper'})
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        for bad in [{'agents_chrome_context': 'both'}, {'agents_chrome_work_domains': 'example.com'},
                    {'agents_chrome_work_domains': ['alice@example.com']}, {'agents_chrome_work_domains': ['']},
                    {'agents_chrome_work_domains': [{'d': 'example.com'}]},
                    {'agents_chrome_profile_name': ''}, {'agents_chrome_profile_name': 'A\nB'},
                    {'agents_chrome_ask_first': 'sometimes'}, {'agents_chrome_ask_first': ''}]:
            with self.subTest(bad=bad):
                self.assertIn('agents_chrome_context work or personal', self.run_play(ok=False, **bad))


class LauncherTests(Base):
    """The deployed chrome-agents, with stub google-chrome and open that record their arguments."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp()).resolve()
        home = cls.tmp / 'home'
        result, _ = play(home, cls.tmp, agents_chrome_profile_name="Agents \"q\" 'x'")
        if result.returncode != 0:
            shutil.rmtree(cls.tmp)
            raise AssertionError(result.stdout + result.stderr)
        cls.source = (home / '.local/bin/chrome-agents').read_text()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def setUp(self):
        super().setUp()
        self.launcher = self.dir / 'chrome-agents'
        self.launcher.write_text(self.source)
        self.bin = self.dir / 'bin'
        self.bin.mkdir()
        self.log = self.dir / 'calls'
        for name in ['google-chrome', 'open']:
            self.stub(name, f'printf "%s\\n" "$0" "$@" > {shlex.quote(str(self.log))}')
        # the real systemd-run and systemctl would reach the owner's session
        self.scopes = self.dir / 'scopes'
        self.stub('systemd-run', f'echo "$*" >> {shlex.quote(str(self.scopes))}\n'
                                 'while [ "$1" != -- ]; do shift; done; shift; exec "$@"')
        self.stub('systemctl', 'printf "LANG=C\\nWAYLAND_DISPLAY=wayland-9\\nXDG_CURRENT_DESKTOP=GNOME\\n"')

    def stub(self, name, body):
        (self.bin / name).write_text(f'#!/bin/sh\n{body}\n')
        (self.bin / name).chmod(0o755)

    def launch(self, *args, platform='linux', env=()):
        code = ('import importlib.machinery, sys\n'
                'm = importlib.machinery.SourceFileLoader("chrome_agents", sys.argv[1]).load_module()\n'
                'm.main(sys.argv[3:], sys.argv[2])\n')
        result = subprocess.run([sys.executable, '-I', '-c', code, str(self.launcher), platform, *args],
                                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                                env={'HOME': str(self.home), 'PATH': f'{self.bin}:/usr/bin:/bin', **dict(env)})
        self.outputs.append(result.stdout + result.stderr)
        calls = self.log.read_text().splitlines() if self.log.exists() else None
        if self.log.exists():
            self.log.unlink()
        return result, calls

    def test_name_is_embedded_safely(self):
        self.assertIn('PROFILE_NAME = "Agents \\"q\\" \'x\'"', self.source)
        self.assertTrue(self.source.startswith('#!/usr/bin/env python3\n'))

    def test_fallback_without_chrome_data(self):
        result, calls = self.launch('https://example.com/')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [str(self.bin / 'google-chrome'), '--profile-directory=Agents', 'https://example.com/'])

    def test_blocked_chrome_data_names_the_fix_for_each_platform(self):
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': 'Me'}})
        chrome(self.home / MACOS_DATA, {'Profile 1': {'name': 'Me'}})
        for platform, data, remedy in [('darwin', MACOS_DATA, 'Full Disk Access'),
                                       ('linux', LINUX_DATA, 'quit Chrome and retry')]:
            state = self.home / data / 'Local State'
            state.chmod(0)
            try:
                result, calls = self.launch(platform=platform)
            finally:
                state.chmod(0o600)
            self.assertNotEqual(result.returncode, 0)
            self.assertIsNone(calls)
            self.assertIn('(PermissionError)', result.stderr)
            self.assertIn(remedy, result.stderr)

    def test_display_name_and_fallback_on_both_platforms(self):
        name = "Agents \"q\" 'x'"
        chrome(self.home / LINUX_DATA, {'Default': {'name': 'Me'}, 'Profile 3': {'name': name}})
        chrome(self.home / MACOS_DATA, {'Profile 7': {'name': name}})
        self.assertEqual(self.launch()[1][1:], ['--profile-directory=Profile 3'])
        result, calls = self.launch('https://example.com/', platform='darwin')
        self.assertEqual(calls, [str(self.bin / 'open'), '-na', 'Google Chrome', '--args',
                                 '--profile-directory=Profile 7', 'https://example.com/'])
        chrome(self.home / LINUX_DATA, {'Default': {'name': 'Me'}, 'Profile 3': {'name': 'Agents'}})
        self.assertEqual(self.launch()[1][1:], ['--profile-directory=Agents'])  # another name: the fallback

    def test_linux_starts_chrome_in_its_own_scope_and_returns(self):
        # a Chrome that keeps running must not hold the caller
        self.stub('google-chrome', f'echo "$WAYLAND_DISPLAY" > {shlex.quote(str(self.log))}\nexec sleep 20')
        started = time.monotonic()
        result, calls = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(calls, ['wayland-9'])  # no display in the caller: the user manager's
        self.assertTrue(self.scopes.read_text().startswith('--user --scope --quiet --collect -- '))
        self.assertEqual(self.launch(env={'DISPLAY': ':7'})[1], [''])  # the caller's display is kept as it is

    def test_chrome_gets_no_agent_environment_but_the_whole_desktop_one(self):
        self.stub('google-chrome', f'env > {shlex.quote(str(self.log))}')
        result, lines = self.launch(env={'DISPLAY': ':7', 'TMPDIR': '/agent/tmp', 'CLAUDE_CODE_MESSAGING_TOKEN': 'x',
                                         'CLAUDECODE': '1', 'AGENT_RESULT_FILE': '/r', 'XDG_SESSION_ID': '3'})
        self.assertEqual(result.returncode, 0, result.stderr)
        names = {line.partition('=')[0] for line in lines}
        self.assertFalse(names & {'TMPDIR', 'CLAUDE_CODE_MESSAGING_TOKEN', 'CLAUDECODE', 'AGENT_RESULT_FILE',
                                  'WAYLAND_DISPLAY'})
        self.assertIn('XDG_CURRENT_DESKTOP=GNOME', lines)  # a caller with a display still lacks the desktop's name
        self.assertIn('XDG_SESSION_ID=3', lines)

    def test_without_a_working_scope_chrome_still_starts(self):
        self.stub('systemd-run', 'exit 1')
        result, calls = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[1:], ['--profile-directory=Agents'])

    def test_a_chrome_that_fails_or_has_no_display_is_reported(self):
        self.stub('google-chrome', 'exit 7')
        result, _ = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Chrome did not start (exit 7)', result.stderr)
        self.stub('systemctl', 'exit 1')
        result, calls = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(calls)
        self.assertIn('no graphical session', result.stderr)

    @unittest.skipUnless(sys.platform == 'linux', '/proc')
    def test_an_open_profile_gets_no_second_window(self):
        profile = self.home / LINUX_DATA / 'Agents'
        profile.mkdir(parents=True)
        # a process called chrome holding a file of the profile
        holder = self.dir / 'chrome'
        shutil.copy(shutil.which('sleep'), holder)
        with open(profile / 'History', 'w') as handle:
            process = subprocess.Popen([str(holder), '60'], stdout=handle)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        result, calls = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(calls)
        self.assertIn('already open', result.stdout)
        self.assertEqual(self.launch('https://example.com/')[1][2:], ['https://example.com/'])

    def test_duplicates_and_unreadable_state_refuse(self):
        name = "Agents \"q\" 'x'"
        chrome(self.home / LINUX_DATA, {'Profile 1': {'name': name}, 'Profile 2': {'name': name}})
        result, calls = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(calls)
        self.assertIn('2 Chrome profiles are named', result.stderr)
        (self.home / LINUX_DATA / 'Local State').write_text('{broken')
        result, calls = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(calls)
        self.assertIn('cannot read', result.stderr)

    def test_flags_are_refused(self):
        for args in [['--remote-debugging-port=9222'], ['https://example.com/', '--enable-automation'],
                     ['-incognito'], ['--profile-directory=Default'], ['--policy', 'https://example.com/'],
                     ['https://example.com/', '--policy'], [' --remote-debugging-port=9222'],
                     ['\t-incognito'], [''], ['https://example.com/', '  ']]:
            for platform in ['linux', 'darwin']:
                with self.subTest(args=args, platform=platform):
                    result, calls = self.launch(*args, platform=platform)
                    self.assertEqual(result.returncode, 2)
                    self.assertIsNone(calls)

    def test_a_profile_key_that_is_not_a_plain_directory_name_is_refused(self):
        name = "Agents \"q\" 'x'"
        for key in ['../escape', 'a/b', '..', '.']:
            with self.subTest(key=key):
                state = {'profile': {'info_cache': {key: {'name': name}}}}
                write_json(self.home / LINUX_DATA / 'Local State', state)
                result, calls = self.launch()
                self.assertEqual(result.returncode, 1)
                self.assertIsNone(calls)
                self.assertIn('is not a plain name', result.stderr)

    def test_missing_chrome_or_open(self):
        # the platform is explicit and PATH holds only the stubs: on a Mac the real `open` would start the owner's
        # real Chrome (LaunchServices ignores the test's HOME)
        for platform, missing, text in [('linux', 'google-chrome', 'google-chrome is not installed'),
                                        ('darwin', 'open', 'open is not on PATH')]:
            with self.subTest(platform=platform):
                (self.bin / missing).unlink()
                code = ('import importlib.machinery, sys\n'
                        'm = importlib.machinery.SourceFileLoader("chrome_agents", sys.argv[1]).load_module()\n'
                        'm.main([], sys.argv[2])\n')
                result = subprocess.run([sys.executable, '-I', '-c', code, str(self.launcher), platform],
                                        capture_output=True, text=True,
                                        env={'HOME': str(self.home), 'PATH': str(self.bin)})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(text, result.stderr)
                self.assertFalse(self.log.exists())


class BaselineTests(unittest.TestCase):
    """The shared agent baseline's line on real accounts: machine-independent, short, and pointing at --policy."""

    def test_real_accounts_line(self):
        text = (ROOT / 'roles/common/files/agent-baseline.md').read_text()
        start = text.index('Real accounts:')
        end = text.index('signatures with the user.', start) + len('signatures with the user.')
        line_start = text.rindex('\n', 0, start) + 1
        lines = text[line_start:end].splitlines()
        self.assertTrue(all(len(line) <= 93 for line in lines), [len(line) for line in lines])
        self.assertEqual(len(lines), 3)
        rule = ' '.join(line.strip() for line in text[start:end].splitlines())
        self.assertEqual(rule, 'Real accounts: only Claude in Chrome in the agents Chrome profile; '
                               '`chrome-agents --policy` says whether to ask first (no chrome-agents here: ask). '
                               'Always confirm sends, payments, terms and signatures with the user.')
        self.assertNotIn('cper --chrome', text)  # the machine's rule comes from --policy, not the baseline


if __name__ == '__main__':
    unittest.main()
