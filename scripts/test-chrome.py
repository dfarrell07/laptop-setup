#!/usr/bin/env python3
"""Tests for roles/desktop/files/chrome.py (docs/chrome.md): profile settings, page zoom, extension audit, policy check."""
import http.server
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / 'roles/desktop/files/chrome.py'
MAC_CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'  # by its real path: a symlink trips its sandbox
CHROME = (shutil.which('google-chrome') or shutil.which('google-chrome-stable')
          or (MAC_CHROME if os.access(MAC_CHROME, os.X_OK) else None))
# macOS Chrome copies its app into a code_sign_clone dir at launch; a Chrome these tests kill would leave it behind
NO_CLONE = '--disable-features=MacAppCodeSignClone'
UBOL = 'ddkjiahejlhfcafbddmgiahcphecmpfh'
BITWARDEN = 'nngceckbapebfimnlniiiahkandclblb'
CLAUDE = 'fcoeoabgfenejglbffodgkkbkcdhcgfn'
LASTPASS = 'hdokiejnpimakedhajhdlcegeplioahd'


def headless_chrome(args, env, timeout=60):
    """Run a real headless Chrome and return its CompletedProcess. On a loaded Mac, Chrome sometimes prints the page
    and then hangs in shutdown for minutes. So it gets its own process group: a timeout kills every helper (killing
    only the parent leaves helpers holding its pipes), and then it is run once more."""
    for attempt in (1, 2):
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            proc = subprocess.Popen([args[0], NO_CLONE, *args[1:]], env=env, stdout=out, stderr=err,
                                    start_new_session=True)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if attempt == 2:
                    raise
                continue
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)  # helpers left behind, if any
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
            out.seek(0)
            err.seek(0)
            return subprocess.CompletedProcess(args, proc.returncode, out.read().decode(errors='replace'),
                                               err.read().decode(errors='replace'))


def level(percent):
    return math.log(percent / 100) / math.log(1.2)


def consumer(user='owner@gmail.com'):
    return {'user_name': user, 'gaia_id': '1', 'hosted_domain': 'NO_HOSTED_DOMAIN', 'is_managed': 0}


WORK = {'user_name': 'owner@example.com', 'gaia_id': '2', 'hosted_domain': 'example.com', 'is_managed': 1}


class ChromeHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'chrome'
        self.data.mkdir()
        self.state = self.root / 'state'
        self.spec_file = self.root / 'chrome.json'
        self.spec = {'user_data_dir': str(self.data), 'state_dir': str(self.state), 'zoom_percent': None,
                     'personal_domains': ['gmail.com', 'googlemail.com'], 'policy_is_ours': False,
                     'policies': {}, 'policies_enforced': {}, 'color_scheme': '', 'site_settings': {},
                     'default_site_settings': {}, 'extensions': []}

    def tearDown(self):
        self.tmp.cleanup()

    def run_helper(self, *args, **spec):
        self.spec.update(spec)
        self.spec_file.write_text(json.dumps(self.spec))
        result = subprocess.run([sys.executable, '-I', str(HELPER), args[0], str(self.spec_file), *args[1:]],
                                capture_output=True, text=True, timeout=15)
        return result.returncode, result.stdout.strip(), result.stderr

    def out(self, *args, **spec):
        code, out, err = self.run_helper(*args, **spec)
        self.assertEqual(code, 0, err)
        return out

    def profile(self, name, prefs, info=None, secure=None):
        (self.data / name).mkdir()
        path = self.data / name / 'Preferences'
        path.write_text(json.dumps(prefs))
        path.chmod(0o600)
        if secure is not None:
            (self.data / name / 'Secure Preferences').write_text(json.dumps(secure))
        state_file = self.data / 'Local State'
        state = json.loads(state_file.read_text()) if state_file.exists() else {'profile': {'info_cache': {}}}
        if info is not None:
            state['profile']['info_cache'][name] = info
        state_file.write_text(json.dumps(state))
        return path

    def prefs(self, name):
        return json.loads((self.data / name / 'Preferences').read_text())

    # --- profile names ---
    def names(self, *args, **spec):
        spec.setdefault('profile_names', {'agents': 'Agents', 'main': 'Personal', 'main_directory': 'Default'})
        return self.out('names', *args, **spec)

    def cache(self, name):
        return json.loads((self.data / 'Local State').read_text())['profile']['info_cache'][name]

    def test_default_names_are_replaced_and_only_agents_is_styled(self):
        default = {'name': 'Person 1', 'is_using_default_name': True, **consumer()}
        agents = {'name': 'Your Chrome', 'is_using_default_name': True, **consumer()}
        self.profile('Default', {'profile': {'name': 'Person 1'}}, default)
        self.profile('Agents', {'profile': {'name': 'Your Chrome'}}, agents)
        family = self.profile('Profile 1', {}, {'name': 'Person 2', 'is_using_default_name': True, **consumer()})
        before = family.read_text()
        self.assertEqual(self.names('--check'), 'changed')
        self.assertEqual(self.cache('Default')['name'], 'Person 1')
        self.assertEqual(self.names(), 'changed')
        for directory, name in (('Default', 'Personal'), ('Agents', 'Agents')):
            self.assertEqual((self.cache(directory)['name'], self.cache(directory)['is_using_default_name']),
                             (name, False))
            self.assertEqual(self.prefs(directory)['profile']['name'], name)
            self.assertIs(self.prefs(directory)['profile']['using_default_name'], False)
        self.assertEqual(self.prefs('Agents')['profile']['avatar_index'], 31)
        self.assertEqual(self.prefs('Agents')['extensions']['theme']['id'], 'user_color_theme_id')
        self.assertLess(self.prefs('Agents')['browser']['theme']['user_color2'], 0)
        self.assertNotIn('extensions', self.prefs('Default'))
        self.assertNotIn('avatar_index', self.prefs('Default')['profile'])
        self.assertEqual((family.read_text(), self.cache('Profile 1')['name']), (before, 'Person 2'))
        self.assertEqual(self.names(), 'unchanged')
        # a configured name replaces the one set before, but never one chosen in Chrome
        other = {'agents': 'Agents', 'main': 'Mine', 'main_directory': 'Default'}
        self.assertEqual(self.names(profile_names=other), 'changed')
        self.assertEqual(self.cache('Default')['name'], 'Mine')
        state = json.loads((self.data / 'Local State').read_text())
        state['profile']['info_cache']['Default']['name'] = 'Chosen'
        (self.data / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.names(), 'unchanged')
        self.assertEqual(self.cache('Default')['name'], 'Chosen')

    def test_a_recreated_agents_profile_is_styled_again(self):
        def make():
            self.profile('Agents', {'profile': {'name': 'Your Chrome'}},
                         {'name': 'Your Chrome', 'is_using_default_name': True, **consumer()})
        make()
        self.assertEqual(self.names(), 'changed')
        shutil.rmtree(self.data / 'Agents')
        state = json.loads((self.data / 'Local State').read_text())
        del state['profile']['info_cache']['Agents']
        (self.data / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.names(), 'unchanged')
        make()
        self.assertEqual(self.names(), 'changed')
        self.assertEqual(self.prefs('Agents')['profile']['avatar_index'], 31)

    def test_chosen_names_looks_and_work_profiles_are_left_alone(self):
        chosen = {'name': 'Me', 'is_using_default_name': False, **consumer()}
        self.profile('Default', {'profile': {'name': 'Me', 'using_default_name': False}}, chosen)
        self.profile('Agents', {'profile': {'using_default_avatar': False, 'avatar_index': 5},
                                'extensions': {'theme': {'id': 'x'}}},
                     {'name': 'Robot', 'is_using_default_name': False})
        self.assertEqual(self.names(), 'unchanged')
        self.assertEqual(self.prefs('Agents')['profile']['avatar_index'], 5)
        shutil.rmtree(self.data / 'Default')
        self.profile('Default', {}, {'name': 'Person 1', 'is_using_default_name': True, **WORK})
        self.assertEqual(self.names(), 'unchanged')
        self.assertEqual(self.cache('Default')['name'], 'Person 1')

    def test_a_taken_name_a_missing_agents_profile_and_a_running_chrome(self):
        default = {'name': 'Person 1', 'is_using_default_name': True, **consumer()}
        self.profile('Default', {}, default)
        self.assertEqual(self.names(profile_names={'agents': 'Agents', 'main': '', 'main_directory': 'Default'}),
                         'unchanged')
        self.profile('Profile 1', {}, {'name': 'Agents', 'is_using_default_name': False})
        self.profile('Agents', {}, {'name': 'Person 2', 'is_using_default_name': True})
        os.symlink(f'{os.uname().nodename}-{os.getpid()}', self.data / 'SingletonLock')
        self.assertEqual(self.names(), 'running')
        self.assertEqual(self.cache('Default')['name'], 'Person 1')
        (self.data / 'SingletonLock').unlink()
        self.assertEqual(self.names(), 'changed')
        self.assertEqual((self.cache('Default')['name'], self.cache('Agents')['name']), ('Personal', 'Person 2'))
        self.assertNotIn('extensions', self.prefs('Agents'))
        code, _, err = self.run_helper('names', profile_names={'agents': 'A', 'main': 'A'})
        self.assertNotEqual(code, 0)
        self.assertIn('same name', err)

    def test_an_interrupted_run_is_finished_by_the_next(self):
        # Preferences were written, Local State and the record were not
        self.profile('Default', {'profile': {'name': 'Personal', 'using_default_name': False}},
                     {'name': 'Person 1', 'is_using_default_name': True, **consumer()})
        self.assertEqual(self.names(), 'changed')
        self.assertEqual(self.cache('Default')['name'], 'Personal')
        self.assertEqual(self.names(), 'unchanged')

    # --- page zoom (every profile) ---
    def test_zoom_in_every_profile_keeps_other_prefs_and_is_idempotent(self):
        default = self.profile('Default', {'browser': {'x': 1}, 'partition': {'per_host_zoom_levels': {'a': 1}}}, WORK)
        other = self.profile('Profile 2', {'partition': {'default_zoom_level': {'x': 0.5, '123': 1.0}}})
        self.profile('System Profile', {})  # not a person's profile
        self.assertEqual(self.out('prefs', '--check', zoom_percent=80), 'changed')
        self.assertNotIn('default_zoom_level', default.read_text())  # check mode writes nothing
        self.assertEqual(self.out('prefs'), 'changed')
        for path in (default, other):
            self.assertAlmostEqual(json.loads(path.read_text())['partition']['default_zoom_level']['x'], level(80))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        prefs = json.loads(default.read_text())
        self.assertEqual(prefs['browser'], {'x': 1})
        self.assertEqual(prefs['partition']['per_host_zoom_levels'], {'a': 1})
        self.assertEqual(json.loads(other.read_text())['partition']['default_zoom_level']['123'], 1.0)
        self.assertNotIn('partition', json.loads((self.data / 'System Profile/Preferences').read_text()))
        self.assertEqual(self.out('prefs'), 'unchanged')
        self.assertEqual(self.out('prefs', zoom_percent=100), 'changed')
        self.assertAlmostEqual(json.loads(default.read_text())['partition']['default_zoom_level']['x'], 0.0)

    def test_never_writes_while_chrome_holds_the_profile(self):
        prefs = self.profile('Default', {})
        os.symlink(f'{socket.gethostname()}-{os.getpid()}', self.data / 'SingletonLock')  # a live pid
        self.assertEqual(self.out('prefs', zoom_percent=80), 'running')
        self.assertEqual(json.loads(prefs.read_text()), {})
        (self.data / 'SingletonLock').unlink()
        os.symlink('otherhost-1', self.data / 'SingletonLock')  # another host's lock (shared home)
        self.assertEqual(self.out('prefs'), 'running')
        (self.data / 'SingletonLock').unlink()
        dead = subprocess.Popen(['true'])
        dead.wait()
        os.symlink(f'{socket.gethostname()}-{dead.pid}', self.data / 'SingletonLock')  # stale, from a crash
        self.assertEqual(self.out('prefs'), 'changed')

    def test_a_profile_already_set_is_unchanged_even_while_chrome_runs(self):
        self.profile('Default', {'partition': {'default_zoom_level': {'x': level(90)}}})
        os.symlink(f'{socket.gethostname()}-{os.getpid()}', self.data / 'SingletonLock')
        self.assertEqual(self.out('prefs', zoom_percent=90), 'unchanged')

    def test_absent_and_bad_input(self):
        self.assertEqual(self.out('prefs', zoom_percent=80), 'absent')
        self.assertEqual(self.out('prefs', user_data_dir=str(self.root / 'nope')), 'absent')
        self.spec['user_data_dir'] = str(self.data)
        self.profile('Default', {})
        (self.data / 'Default/Preferences').write_text('{not json')
        code, _, err = self.run_helper('prefs')
        self.assertEqual(code, 1)
        self.assertIn('cannot read', err)
        self.assertNotIn('Traceback', err)
        for field, bad in (('zoom_percent', 0), ('zoom_percent', 80.5), ('zoom_percent', '80'), ('zoom_percent', 501),
                           ('color_scheme', 'blue'), ('extensions', [{'id': 'not-an-id'}]),
                           ('site_settings', {'file_system_write_guard': {'https://a.example': 'allow'}}),
                           ('site_settings', {'notifications': {'https://a.example': 'maybe'}}),
                           ('site_settings', {'notifications': {'a.example/path': 'allow'}}),
                           ('default_site_settings', {'popups': 'sometimes'})):
            spec = dict(self.spec, **{field: bad})
            self.spec_file.write_text(json.dumps(spec))
            result = subprocess.run([sys.executable, '-I', str(HELPER), 'prefs', str(self.spec_file)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, (field, bad))
            self.assertNotIn('Traceback', result.stderr, (field, bad))

    # --- personal profiles ---
    def test_personal_settings_only_in_consumer_profiles_of_the_listed_domains(self):
        self.profile('Default', {}, WORK)
        self.profile('Profile 1', {}, consumer())
        self.profile('Profile 2', {}, consumer('owner@googlemail.com'))
        self.profile('Profile 3', {}, consumer('owner@xgmail.com'))  # a look-alike domain
        self.profile('Profile 4', {}, dict(consumer(), hosted_domain='gmail.com'))  # a Workspace account
        self.profile('Profile 5', {}, dict(consumer(), gaia_id=''))  # signed out
        self.profile('Profile 6', {}, {'user_name': '', 'gaia_id': ''})  # never signed in
        self.profile('Profile 7', {}, dict(consumer(), is_managed=1))  # accepted management
        self.profile('Profile 8', {}, {'user_name': 'owner@gmail.com'})  # keys missing: not personal
        self.assertEqual(self.out('prefs', color_scheme='dark',
                                  site_settings={'notifications': {'https://app.slack.com': 'allow',
                                                                   'https://www.reddit.com': 'block'},
                                                 'popups': {'[*.]example.org': 'allow'}},
                                  default_site_settings={'geolocation': 'block'}), 'changed')
        for name in ('Profile 1', 'Profile 2'):
            prefs = self.prefs(name)
            self.assertEqual(prefs['browser']['theme']['color_scheme2'], 2)
            exceptions = prefs['profile']['content_settings']['exceptions']
            self.assertEqual(exceptions['notifications'], {'https://app.slack.com:443,*': {'setting': 1},
                                                           'https://www.reddit.com:443,*': {'setting': 2}})
            self.assertEqual(exceptions['popups'], {'[*.]example.org,*': {'setting': 1}})
            self.assertEqual(prefs['profile']['default_content_setting_values'], {'geolocation': 2})
        for name in ('Default', 'Profile 3', 'Profile 4', 'Profile 5', 'Profile 6', 'Profile 7', 'Profile 8'):
            self.assertEqual(self.prefs(name), {}, name)
        self.assertEqual(self.out('prefs'), 'unchanged')

    def test_a_site_dropped_from_the_settings_is_removed_and_others_are_kept(self):
        self.profile('Profile 1', {'profile': {'content_settings': {'exceptions': {'notifications': {
            'https://kept.example:443,*': {'setting': 1, 'last_modified': '1'}}}}}}, consumer())
        sites = {'notifications': {'https://a.example': 'allow', 'https://b.example:8443': 'block'}}
        self.assertEqual(self.out('prefs', site_settings=sites), 'changed')
        self.assertEqual(self.out('prefs', site_settings={'notifications': {'https://a.example': 'allow'}}),
                         'changed')
        notes = self.prefs('Profile 1')['profile']['content_settings']['exceptions']['notifications']
        self.assertEqual(notes, {'https://kept.example:443,*': {'setting': 1, 'last_modified': '1'},
                                 'https://a.example:443,*': {'setting': 1}})
        self.assertEqual(self.out('prefs'), 'unchanged')
        self.assertEqual((self.state / 'chrome-site-settings.json').stat().st_mode & 0o777, 0o600)

    def test_policies_become_preferences_only_where_machine_policy_is_not_ours(self):
        self.profile('Default', {}, WORK)
        self.profile('Profile 1', {'credentials_enable_service': True}, consumer())
        policies = {'PasswordManagerEnabled': False, 'BlockThirdPartyCookies': True, 'SafeBrowsingProtectionLevel': 2,
                    'BookmarkBarEnabled': True, 'HttpsOnlyMode': 'force_balanced_enabled'}
        self.assertEqual(self.out('prefs', policies=policies, policy_is_ours=True), 'unchanged')
        self.assertEqual(self.out('prefs', policy_is_ours=False), 'changed')
        prefs = self.prefs('Profile 1')
        self.assertIs(prefs['credentials_enable_service'], False)
        self.assertEqual(prefs['profile']['cookie_controls_mode'], 1)
        self.assertEqual(prefs['safebrowsing'], {'enabled': True, 'enhanced': True})
        self.assertIs(prefs['bookmark_bar']['show_on_all_tabs'], True)
        self.assertEqual(self.prefs('Default'), {})  # the work profile never gets them

    # --- extensions ---
    def test_extension_audit(self):
        exts = [{'id': UBOL, 'name': 'uBlock Origin Lite'}, {'id': BITWARDEN, 'name': 'Bitwarden'},
                {'id': 'ghbmnnjooekpmoecnnnilnnbdlolhkhi', 'name': 'Docs Offline', 'install': False}]
        self.assertEqual(self.out('extensions', extensions=exts), 'absent')
        self.profile('Default', {'extensions': {'settings': {LASTPASS: {'location': 1, 'from_webstore': True}}}}, WORK)
        self.profile('Profile 1', {'extensions': {'settings': {
            BITWARDEN: {'location': 1, 'from_webstore': True, 'disable_reasons': [1]},
            'ghbmnnjooekpmoecnnnilnnbdlolhkhi': {'location': 1, 'from_webstore': True},
            'gphhapmejobijbbhgpjhcjognlahblep': {'location': 6, 'from_webstore': True}}}},  # external: not ours to judge
            consumer(), secure={'extensions': {'settings': {
                LASTPASS: {'location': 1, 'from_webstore': True, 'manifest': {'name': 'LastPass'}}}}})
        self.assertEqual(self.out('extensions').splitlines(), [
            f'Profile 1: missing {UBOL} uBlock Origin Lite',
            f'Profile 1: disabled {BITWARDEN} Bitwarden',
            f'Profile 1: undeclared {LASTPASS} LastPass'])
        self.profile('Profile 2', {'extensions': {'settings': {
            UBOL: {'location': 1, 'from_webstore': True, 'disable_reasons': []},
            BITWARDEN: {'location': 6, 'state': 1}}}}, consumer('owner@googlemail.com'))
        self.assertNotIn('Profile 2', self.out('extensions'))
        self.profile('Profile 3', {'extensions': {'settings': {
            UBOL: {'location': 1, 'from_webstore': True}, BITWARDEN: {'location': 1, 'from_webstore': True}}}},
            dict(consumer(), is_consented_primary_account=True))
        self.assertIn('Profile 3: sync-on', self.out('extensions'))

    def stub_open(self):
        """A PATH whose `open` (macOS's launcher, which chrome.py runs there) only logs its arguments: a test must never
        start the real Chrome, which would open Web Store tabs in the owner's own profile."""
        bindir = self.root / 'bin'
        bindir.mkdir(exist_ok=True)
        log = self.root / 'open.log'
        # one line per argument, written whole: a temporary file renamed into place
        (bindir / 'open').write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > \'{log}.tmp\' && mv \'{log}.tmp\' \'{log}\'\n')
        (bindir / 'open').chmod(0o755)
        return f'{bindir}:{os.environ["PATH"]}', log

    def test_open_lists_the_store_pages_of_missing_extensions(self):
        self.profile('Profile 1', {}, consumer())
        path, log = self.stub_open()
        env = {k: v for k, v in os.environ.items() if k not in ('DISPLAY', 'WAYLAND_DISPLAY')}
        self.spec_file.write_text(json.dumps(dict(self.spec, extensions=[{'id': UBOL, 'name': 'uBOL'}])))
        out = subprocess.run([sys.executable, '-I', str(HELPER), 'open', str(self.spec_file)],
                             capture_output=True, text=True, env=dict(env, PATH=path)).stdout.strip()
        url = f'https://chromewebstore.google.com/detail/{UBOL}'
        self.assertEqual(out, f'Profile 1: {url}')
        if sys.platform == 'darwin':  # macOS always has a display: Chrome is started through open(1)
            deadline = time.monotonic() + 10  # started, not waited for
            while not log.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(log.read_text().splitlines(), ['-na', 'Google Chrome', '--args', '--profile-directory=Profile 1',
                                                            '--ignore-profile-directory-if-not-exists', url])
        else:  # no display: printed only
            self.assertFalse(log.exists())

    def test_only_what_the_helper_wrote_is_removed_again(self):
        # A site the user had already set in Chrome is never recorded, so dropping it from the settings leaves it.
        self.profile('Profile 1', {'profile': {'content_settings': {'exceptions': {'popups': {
            'https://user.example:443,*': {'setting': 1}, 'https://other.example:443,*': {'setting': 2}}}}}},
            consumer())
        self.assertEqual(self.out('prefs', site_settings={'popups': {'https://user.example': 'allow',
                                                                     'https://other.example': 'allow'}},
                                  default_site_settings={'geolocation': 'block'}), 'changed')
        backup = json.loads((self.data / 'Profile 1' / 'Preferences.laptop-setup-bak').read_text())
        self.assertNotIn('default_content_setting_values', backup.get('profile', {}))  # as it was before
        self.assertEqual(self.out('prefs', site_settings={}, default_site_settings={}), 'changed')
        prefs = self.prefs('Profile 1')
        popups = prefs['profile']['content_settings']['exceptions']['popups']
        self.assertEqual(popups['https://user.example:443,*'], {'setting': 1})
        self.assertEqual(popups['https://other.example:443,*'], {'setting': 1})  # changed, but the user's: kept
        self.assertNotIn('geolocation', prefs['profile']['default_content_setting_values'])  # ours: removed
        self.assertEqual(self.out('prefs'), 'unchanged')

    def test_site_removal_is_scoped_to_the_data_directory_and_account(self):
        self.profile('Default', {}, consumer())
        self.assertEqual(self.out('prefs', default_site_settings={'notifications': 'block'}), 'changed')
        original, prefs = self.data, self.prefs('Default')
        self.data = self.root / 'other'
        self.data.mkdir()
        self.profile('Default', prefs, consumer())
        self.assertEqual(self.out('prefs', user_data_dir=str(self.data), default_site_settings={}), 'unchanged')
        self.assertEqual(self.prefs('Default'), prefs)
        self.data = original
        state = json.loads((original / 'Local State').read_text())
        state['profile']['info_cache']['Default']['gaia_id'] = '2'
        (original / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.out('prefs', user_data_dir=str(original)), 'unchanged')
        self.assertEqual(self.prefs('Default'), prefs)
        state['profile']['info_cache']['Default']['gaia_id'] = '1'
        (original / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.out('prefs'), 'changed')

    def test_bad_profile_list_prevents_a_clean_audit(self):
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        for state in ([], {'profile': []}, {'profile': {'info_cache': []}}, {'profile': {'info_cache': {'Default': 1}}}):
            with self.subTest(state=state):
                (self.data / 'Local State').write_text(json.dumps(state))
                self.assertEqual(self.out('extensions'), 'blocked')
                self.assertEqual(self.out('prefs'), 'unchanged\npersonal-unknown')
                self.assertEqual(self.out('search', search_engines=[self.YT]), 'blocked')

    def load_helper(self):
        loader = importlib.util.spec_from_file_location('chrome_helper', HELPER)
        helper = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(helper)
        return helper

    def test_startup_during_backup_prevents_profile_and_database_writes(self):
        helper = self.load_helper()
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        lock = self.data / 'SingletonLock'
        self.spec.update(zoom_percent=80, search_engines=[self.YT])
        self.spec_file.write_text(json.dumps(self.spec))

        def start(*args):
            original(*args)
            lock.symlink_to(f'{socket.gethostname()}-{os.getpid()}')

        previous = self.data / 'Default' / 'Web Data.laptop-setup-bak'
        previous.write_bytes(b'earlier backup')
        for command, func in [('prefs', 'backup'), ('search', 'backup_sqlite')]:
            original = getattr(helper, func)
            with self.subTest(command=command), patch.object(helper, func, start):
                self.assertEqual(helper.main([command, str(self.spec_file)]), 'running')
                self.assertEqual(self.prefs('Default'), {})
                self.assertEqual(self.engines('Default'), {})
                self.assertEqual(previous.read_bytes(), b'earlier backup')
            lock.unlink(missing_ok=True)

    def test_busy_backup_returns_running_without_a_singleton_lock(self):
        import sqlite3
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        db = sqlite3.connect(self.data / 'Default' / 'Web Data')
        try:
            db.execute('BEGIN EXCLUSIVE')
            self.assertEqual(self.out('search', search_engines=[self.YT]), 'running')
        finally:
            db.close()
        self.assertEqual(self.engines('Default'), {})
        self.assertFalse(list((self.data / 'Default').glob('.Web Data.*')))

    def test_search_busy_commit_keeps_previous_backup(self):
        import sqlite3
        from contextlib import closing
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        path = self.data / 'Default' / 'Web Data'
        previous = path.with_name('Web Data.laptop-setup-bak')
        previous.write_bytes(b'earlier backup')
        with closing(sqlite3.connect(path)) as reader:
            reader.execute('PRAGMA journal_mode=DELETE')
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM keywords').fetchall()  # allow BEGIN IMMEDIATE but block COMMIT
            self.assertEqual(self.out('search', search_engines=[self.YT]), 'running')
        self.assertEqual(self.engines('Default'), {})
        self.assertEqual(previous.read_bytes(), b'earlier backup')

    def test_backup_without_sqlite_result_constants(self):
        import runpy
        import sqlite3
        from contextlib import closing
        from types import SimpleNamespace
        backup = runpy.run_path(str(HELPER))['backup_sqlite']
        # Python 3.9 exposes backup progress codes but not their symbolic names.
        legacy = SimpleNamespace(connect=sqlite3.connect, OperationalError=sqlite3.OperationalError)
        with patch.dict(sys.modules, sqlite3=legacy), closing(sqlite3.connect(':memory:')) as src:
            backup(src, self.root / 'copy')
            self.assertTrue((self.root / 'copy').is_file())

    def test_a_profile_signed_out_for_a_while_keeps_its_record(self):
        self.profile('Profile 1', {}, consumer())
        self.assertEqual(self.out('prefs', site_settings={'popups': {'https://a.example': 'allow'}}), 'changed')
        state = json.loads((self.data / 'Local State').read_text())
        state['profile']['info_cache']['Profile 1']['gaia_id'] = ''  # signed out
        (self.data / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.out('prefs', site_settings={}), 'unchanged')
        state['profile']['info_cache']['Profile 1']['gaia_id'] = '1'  # signed in again
        (self.data / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.out('prefs'), 'changed')
        self.assertEqual(self.prefs('Profile 1')['profile']['content_settings']['exceptions']['popups'], {})

    def test_spellings_of_one_site_and_typed_policy_values(self):
        self.profile('Profile 1', {}, consumer())
        self.assertEqual(self.out('prefs', site_settings={'popups': {'HTTPS://A.Example': 'allow',
                                                                     'https://a.example:443/': 'allow'}}), 'changed')
        for field, bad in (('site_settings', {'popups': {'https://a.example': 'allow',
                                                         'https://a.example:443': 'block'}}),
                           ('site_settings', {'popups': None}),
                           ('site_settings', {'popups': {'https://a.example:0': 'allow'}}),
                           ('extensions', ['uBOL']), ('default_site_settings', {'popups': ['allow']}),
                           ('policies', {'SafeBrowsingProtectionLevel': 'enhanced'}),
                           ('policies', {'BlockThirdPartyCookies': 'false'}),
                           ('policies', {'SafeBrowsingProtectionLevel': True}),
                           ('policies', {'SafeBrowsingProtectionLevel': -7}), ('policies', {'RestoreOnStartup': 99}),
                           ('extensions', [{'id': UBOL, 'install': 'false'}]),
                           ('extensions', [{'id': UBOL + '\n'}]), ('extensions', [{'id': 7}]),
                           ('site_settings', {'popups': {'https://-.-': 'allow'}}),
                           ('site_settings', {'popups': {'https://a-.example': 'allow'}}),
                           ('site_settings', {'popups': {'[*.]-a.example': 'allow'}})):
            code, _, err = self.run_helper('prefs', **{field: bad})
            self.assertEqual(code, 1, (field, bad))
            self.assertIn('chrome.py:', err, (field, bad))
            self.assertNotIn('Traceback', err, (field, bad))
            self.spec.update({'site_settings': {}, 'extensions': [], 'default_site_settings': {}, 'policies': {}})

    def test_a_malformed_record_is_ignored_not_a_traceback(self):
        self.profile('Profile 1', {}, consumer())
        self.profile('Default', {}, consumer('other@gmail.com'))
        self.state.mkdir()
        (self.state / 'chrome-site-settings.json').write_text(json.dumps({'Default': 5, 'Profile 1': [[['x']], 7]}))
        self.assertEqual(self.out('prefs', site_settings={'popups': {'https://a.example': 'allow'}}), 'changed')
        self.assertEqual(self.out('prefs'), 'unchanged')

    @unittest.skipIf(os.geteuid() == 0, 'root reads anything')
    def test_an_unreadable_data_dir_is_blocked_not_a_traceback(self):
        self.profile('Profile 1', {}, consumer())
        prefs = self.data / 'Profile 1' / 'Preferences'
        prefs.chmod(0)
        try:
            self.assertEqual(self.out('prefs', color_scheme='dark'), 'blocked')
            self.assertEqual(self.out('extensions', extensions=[{'id': UBOL}]), 'blocked')
        finally:
            prefs.chmod(0o600)

    def test_the_spec_can_come_on_stdin_as_the_role_passes_it(self):
        self.profile('Default', {})
        self.spec['zoom_percent'] = 90
        result = subprocess.run([sys.executable, '-I', '-c', HELPER.read_text(), 'prefs', '-', '--check'],
                                input=json.dumps(self.spec), capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, 'changed'), result.stderr)

    def test_extensions_that_machine_policy_blocks_are_not_missing(self):
        policies = self.root / 'policies'
        (policies / 'managed').mkdir(parents=True)
        (policies / 'managed' / 'it.json').write_text(json.dumps({
            'ExtensionInstallBlocklist': ['*'], 'ExtensionInstallAllowlist': [BITWARDEN],
            'ExtensionSettings': {f'{LASTPASS},{UBOL}': {'installation_mode': 'blocked'}}}))
        self.profile('Profile 1', {}, consumer())
        exts = [{'id': UBOL}, {'id': BITWARDEN}, {'id': 'fcoeoabgfenejglbffodgkkbkcdhcgfn'}]
        out = self.out('extensions', extensions=exts, policy_dir=str(policies))
        if sys.platform.startswith('linux'):
            self.assertEqual(out, f'Profile 1: missing {BITWARDEN}')  # the others are blocked by the wildcard or by ID

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux policy files')
    def test_policy_check_compares_our_files_only(self):
        policies = self.root / 'policies'
        (policies / 'recommended').mkdir(parents=True)
        want = {'BlockThirdPartyCookies': True}
        self.assertEqual(self.out('policy', policy_dir=str(policies), policies=want, policy_is_ours=False), 'ok')
        self.assertIn('differs', self.out('policy', policy_is_ours=True))
        (policies / 'recommended' / 'laptop-setup.json').write_text(json.dumps(want))
        (policies / 'recommended' / 'it.json').write_text('{"X": 1}')  # another party's: not ours to judge
        self.assertEqual(self.out('policy'), 'ok')
        self.assertIn('differs', self.out('policy', policy_is_ours=False))  # ours must go where policy is not ours

    @unittest.skipUnless(sys.platform.startswith('linux'), 'starts google-chrome on Linux')
    def test_open_does_not_wait_for_chrome(self):
        fake = self.root / 'fake-chrome'
        fake.write_text('#!/bin/sh\nsleep 5\n')
        fake.chmod(0o755)
        self.profile('Profile 1', {}, consumer())
        self.spec_file.write_text(json.dumps(dict(self.spec, chrome_binary=str(fake),
                                                  extensions=[{'id': UBOL}, {'id': BITWARDEN}])))
        import time
        start = time.monotonic()
        out = subprocess.run([sys.executable, '-I', str(HELPER), 'open', str(self.spec_file)], capture_output=True,
                             text=True, env=dict(os.environ, DISPLAY=':99'), timeout=30).stdout
        self.assertLess(time.monotonic() - start, 4)
        self.assertEqual(len(out.splitlines()), 2)

    def test_ask_only_where_chromium_has_it_and_a_bad_local_state_still_zooms(self):
        self.profile('Default', {})
        for field, bad in (('default_site_settings', {'popups': 'ask'}),
                           ('site_settings', {'javascript': {'https://a.example': 'ask'}})):
            code, _, err = self.run_helper('prefs', **{field: bad})
            self.assertEqual(code, 1, field)
            self.assertIn('allow or block only', err)
            self.spec.update({'site_settings': {}, 'default_site_settings': {}})
        self.assertEqual(self.out('prefs', default_site_settings={'notifications': 'ask'}), 'unchanged')  # no personal
        for field, bad in (('default_site_settings', {'cookies': 'ask'}),
                           ('site_settings', {'cookies': {'https://a.example': 'ask'}})):
            code, _, err = self.run_helper('prefs', **{field: bad})
            self.assertEqual(code, 1, field)
            self.assertIn('allow or block only', err)
            self.spec.update({'site_settings': {}, 'default_site_settings': {}})
        (self.data / 'Local State').write_text('{broken')
        code, out, err = self.run_helper('prefs', zoom_percent=80)
        self.assertEqual((code, out), (0, 'changed\npersonal-unknown'), err)
        self.assertIn('cannot read', err)

    def test_an_unreadable_local_state_still_zooms_writes_nothing_personal_and_says_so(self):
        if os.geteuid() == 0:
            self.skipTest('root reads a mode 0 file')
        self.profile('Profile 1', {}, consumer())
        self.profile('Default', {}, {'user_name': 'me@example.com', 'gaia_id': '2', 'hosted_domain': 'example.com'})
        local_state = self.data / 'Local State'
        local_state.chmod(0)
        try:
            code, out, err = self.run_helper('prefs', zoom_percent=80, color_scheme='dark',
                                             site_settings={'javascript': {'https://a.example': 'block'}})
            self.assertEqual((code, out), (0, 'changed\npersonal-unknown'), err)
            self.assertEqual(self.out('extensions', extensions=[{'id': UBOL}]), 'blocked')
        finally:
            local_state.chmod(0o600)
        for name in ('Profile 1', 'Default'):
            prefs = self.prefs(name)
            self.assertIn('default_zoom_level', json.dumps(prefs), name)
            self.assertNotIn('theme', prefs.get('browser', {}), name)
            self.assertNotIn('content_settings', prefs.get('profile', {}), name)
        self.assertEqual(self.out('prefs', zoom_percent=80, color_scheme='dark',
                                  site_settings={'javascript': {'https://a.example': 'block'}}), 'changed')
        self.assertEqual(self.prefs('Profile 1')['browser']['theme']['color_scheme2'], 2)

    def test_a_missing_or_odd_local_state_is_reported_not_a_traceback(self):
        self.profile('Profile 1', {}, consumer())
        local_state = self.data / 'Local State'
        local_state.unlink()
        self.assertEqual(self.out('prefs', zoom_percent=80), 'changed\npersonal-unknown')
        local_state.mkdir()  # IsADirectoryError
        self.assertEqual(self.out('prefs', zoom_percent=90), 'changed\npersonal-unknown')
        self.assertEqual(self.out('extensions', extensions=[{'id': UBOL}]), 'blocked')

    # --- a real Chrome reads what the helper writes ---
    def chrome(self, url):
        home = self.root / 'home'  # Chrome also writes Crash Reports, the NSS db and mimeapps under HOME
        env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
                   XDG_CACHE_HOME=str(home / '.cache'), XDG_DATA_HOME=str(home / '.local/share'))
        return headless_chrome([CHROME, f'--user-data-dir={self.data}', '--headless', '--no-first-run', '--disable-gpu',
                                '--password-store=basic', '--use-mock-keychain', '--dump-dom', url], env)

    @unittest.skipUnless(CHROME, 'google-chrome not installed')
    def test_chrome_renders_at_the_zoom_the_helper_writes(self):
        # page zoom multiplies devicePixelRatio
        url = 'data:text/html,<body><script>document.body.textContent="DPR="+devicePixelRatio</script></body>'

        def dpr():
            out = self.chrome(url)
            match = re.search(r'DPR=([0-9.]+)', out.stdout)
            self.assertTrue(match, out.stderr[-500:])
            return float(match.group(1))

        self.assertAlmostEqual(dpr(), 1.0, places=3)  # also creates Default/Preferences
        self.assertEqual(self.out('prefs', zoom_percent=80), 'changed')
        self.assertAlmostEqual(dpr(), 0.8, places=3)
        self.assertEqual(self.out('prefs'), 'unchanged')  # Chrome kept the value when it rewrote the file

    @unittest.skipUnless(CHROME, 'google-chrome not installed')
    def test_chrome_applies_the_site_settings_the_helper_writes(self):
        # JavaScript blocked by default, allowed for one origin: a script runs only on that origin. The profile is made
        # personal by its Local State entry, as a signed-in consumer account would be.
        class Page(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'<body>static<script>document.body.textContent="JS-RAN"</script></body>'
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        servers = [http.server.ThreadingHTTPServer(('127.0.0.1', 0), Page) for _ in range(2)]
        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        allowed, other = (f'http://127.0.0.1:{s.server_address[1]}' for s in servers)
        def ran(url):  # the script replaces the body's text "static"
            out = self.chrome(url)
            self.assertIn('<body>', out.stdout, out.stderr[-500:])
            return 'static' not in out.stdout

        self.assertTrue(ran(allowed + '/'))  # creates Default
        state = json.loads((self.data / 'Local State').read_text())
        state.setdefault('profile', {}).setdefault('info_cache', {}).setdefault('Default', {}).update(consumer())
        (self.data / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.out('prefs', default_site_settings={'javascript': 'block'},
                                  site_settings={'javascript': {allowed: 'allow'}}, color_scheme='dark'), 'changed')
        self.assertTrue(ran(allowed + '/'))
        self.assertFalse(ran(other + '/'))
        self.assertEqual(self.out('prefs'), 'unchanged')  # Chrome kept every value when it rewrote the file


    # --- search engines (personal profiles' Web Data) ---
    WEB_DATA_SCHEMA = (  # Chrome 157/158's keywords table
        'CREATE TABLE keywords (id INTEGER PRIMARY KEY,short_name VARCHAR NOT NULL,keyword VARCHAR NOT NULL,'
        'favicon_url VARCHAR NOT NULL,url VARCHAR NOT NULL,safe_for_autoreplace INTEGER,originating_url VARCHAR,'
        'date_created INTEGER DEFAULT 0,usage_count INTEGER DEFAULT 0,input_encodings VARCHAR,suggest_url VARCHAR,'
        'prepopulate_id INTEGER DEFAULT 0,created_by_policy INTEGER DEFAULT 0,last_modified INTEGER DEFAULT 0,'
        'sync_guid VARCHAR,alternate_urls VARCHAR,image_url VARCHAR,search_url_post_params VARCHAR,'
        'suggest_url_post_params VARCHAR,image_url_post_params VARCHAR,new_tab_url VARCHAR,last_visited INTEGER DEFAULT 0,'
        ' created_from_play_api INTEGER DEFAULT 0, is_active INTEGER DEFAULT 0, starter_pack_id INTEGER DEFAULT 0,'
        ' enforced_by_policy INTEGER DEFAULT 0, featured_by_policy INTEGER DEFAULT 0, url_hash BLOB)')
    WIKI = {'name': 'Wikipedia', 'keyword': 'wiki', 'url': 'https://en.wikipedia.org/w/index.php?search={searchTerms}'}
    YT = {'name': 'YouTube', 'keyword': 'y', 'url': 'https://www.youtube.com/results?search_query={searchTerms}'}

    def web_data(self, name, rows=()):
        import sqlite3
        con = sqlite3.connect(self.data / name / 'Web Data')
        con.execute(self.WEB_DATA_SCHEMA)
        for row in rows:  # (keyword, name, url, prepopulate_id, guid[, safe_for_autoreplace])
            con.execute("INSERT INTO keywords (keyword, short_name, url, favicon_url, prepopulate_id, sync_guid, "
                        "safe_for_autoreplace, is_active, url_hash) VALUES (?, ?, ?, '', ?, ?, ?, 1, x'01')",
                        (*row, 0) if len(row) == 5 else row)
        con.commit()
        con.close()

    def engines(self, name):
        import sqlite3
        con = sqlite3.connect(self.data / name / 'Web Data')
        try:
            return {kw: (n, u, h) for kw, n, u, h in con.execute('SELECT keyword, short_name, url, url_hash FROM keywords')}
        finally:
            con.close()

    def test_overlapping_search_applies_preserve_ownership(self):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        helper = self.load_helper()
        preview = helper.preview_search

        # Give a second apply a chance to install wiki after the first planned the same addition.
        # With serialization it waits until the first has published the GUID.
        def overlap(*args):
            nonlocal second
            plan = preview(*args)
            second = pool.submit(self.out, 'search', search_engines=[self.WIKI])
            try:
                second.result(timeout=1)
            except TimeoutError:
                pass
            return plan

        second = None
        with ThreadPoolExecutor() as pool, patch.object(helper, 'preview_search', overlap):
            first = helper.cmd_search(dict(self.spec, search_engines=[self.WIKI]), False)
        self.assertCountEqual([first, second.result()], ['changed', 'unchanged'])
        self.assertEqual(self.out('search', search_engines=[]), 'changed')
        self.assertNotIn('wiki', self.engines('Default'))

    def test_search_rechecks_rows_before_writing(self):
        import sqlite3
        from contextlib import closing
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        path = self.data / 'Default' / 'Web Data'
        backup = path.with_name('Web Data.laptop-setup-bak')
        backup.write_bytes(b'earlier backup')
        helper = self.load_helper()
        preview = helper.preview_search

        def recovered(*args):
            plan = preview(*args)
            # A second writer completes the change between preview and BEGIN IMMEDIATE.
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO keywords (keyword,short_name,url,favicon_url,safe_for_autoreplace,sync_guid) "
                           "VALUES ('wiki','Wikipedia',?,'',0,'USER')", (self.WIKI['url'],))
            return plan

        with patch.object(helper, 'preview_search', recovered):
            result = helper.cmd_search(dict(self.spec, search_engines=[self.WIKI]), False)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('SELECT sync_guid FROM keywords').fetchall(), [('USER',)])
        self.assertEqual(result, 'unchanged')
        self.assertEqual(backup.read_bytes(), b'earlier backup')

    def test_search_backup_covers_the_row_overwritten(self):
        import sqlite3
        from contextlib import closing
        self.profile('Default', {}, consumer())
        self.web_data('Default', [('wiki', 'Wiki', 'original', 0, 'USER')])
        path = self.data / 'Default' / 'Web Data'
        helper = self.load_helper()
        backup = helper.backup_sqlite

        def competing_edit(db, dest):
            backup(db, dest)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'), other:
                other.execute("UPDATE keywords SET url = 'late edit'")

        for mode in ('delete', 'wal'):
            with self.subTest(mode=mode), closing(sqlite3.connect(path, timeout=0)) as other:
                self.assertEqual(other.execute('PRAGMA journal_mode=' + mode).fetchone()[0], mode)
                with other:
                    other.execute("UPDATE keywords SET url = 'original'")
                with patch.object(helper, 'backup_sqlite', competing_edit):
                    self.assertEqual(helper.cmd_search(dict(self.spec, search_engines=[self.WIKI]), False), 'changed')
                self.assertEqual(self.engines('Default')['wiki'][1], self.WIKI['url'])
                with closing(sqlite3.connect(path.with_name('Web Data.laptop-setup-bak'))) as saved:
                    self.assertEqual(saved.execute('SELECT url FROM keywords').fetchone(), ('original',))

    def test_search_rejects_a_snapshot_that_changed_during_copy(self):
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        journal = self.data / 'Default' / 'Web Data-journal'
        journal.touch()
        helper = self.load_helper()
        copy = shutil.copyfile

        def concurrent_write(src, dest):
            copy(src, dest)
            journal.unlink(missing_ok=True)

        with patch.object(shutil, 'copyfile', concurrent_write):
            self.assertEqual(helper.cmd_search(dict(self.spec, search_engines=[self.WIKI]), False), 'running')
        self.assertEqual(self.engines('Default'), {})

    def test_search_after_wal_crash(self):
        self.check_search_recovery('WAL')

    def test_search_after_rollback_crash(self):
        self.check_search_recovery('DELETE')

    def check_search_recovery(self, mode):
        import sqlite3
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        path = self.data / 'Default' / 'Web Data'
        # Exit without closing SQLite. In rollback mode spill a deletion to disk without committing it.
        subprocess.run([sys.executable, '-c', """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=' + sys.argv[2])
db.execute('PRAGMA cache_size=2')
db.execute("INSERT INTO keywords (keyword,short_name,url,favicon_url,safe_for_autoreplace,sync_guid) "
           "VALUES ('wiki','Wikipedia',?,'',0,'USER')", (sys.argv[3],))
db.commit()
if sys.argv[2] == 'DELETE':
    db.execute('DELETE FROM keywords')
    db.execute('CREATE TABLE spill (data BLOB)')
    db.execute('INSERT INTO spill VALUES (zeroblob(100000))')
os._exit(0)
""", str(path), mode, self.WIKI['url']], check=True)
        snapshot = {p: p.read_bytes() for p in path.parent.glob('Web Data*')}
        self.assertTrue(path.with_name('Web Data-' + ('wal' if mode == 'WAL' else 'journal')).exists())
        check = self.out('search', '--check', search_engines=[self.WIKI])
        self.assertEqual({p: p.read_bytes() for p in path.parent.glob('Web Data*')}, snapshot)
        self.assertEqual(self.out('search', search_engines=[self.WIKI, self.YT]), 'changed')
        db = sqlite3.connect(path)
        try:
            self.assertEqual(db.execute('SELECT keyword FROM keywords ORDER BY keyword').fetchall(),
                             [('wiki',), ('y',)])
        finally:
            db.close()
        self.assertEqual(check, 'unchanged')

    def test_search_engines_go_into_personal_profiles_only(self):
        self.profile('Default', {}, consumer())
        self.profile('Profile 1', {}, WORK)
        self.web_data('Default', [('google.com', 'Google', 'https://www.google.com/search?q={searchTerms}', 1, 'G')])
        self.web_data('Profile 1')
        self.assertEqual(self.out('search', '--check', search_engines=[self.WIKI, self.YT]), 'changed')
        self.assertFalse(self.state.exists())  # no ownership or lock file for a preview
        self.assertNotIn('wiki', self.engines('Default'))  # check mode writes nothing
        self.assertEqual(self.out('search'), 'changed')
        have = self.engines('Default')
        self.assertEqual(have['wiki'][:2], ('Wikipedia', self.WIKI['url']))
        self.assertEqual(have['y'][:2], ('YouTube', self.YT['url']))
        self.assertEqual(have['google.com'][2], b'\x01')  # other rows untouched
        self.assertEqual(self.engines('Profile 1'), {})  # a work profile is left alone
        bak = self.data / 'Default' / 'Web Data.laptop-setup-bak'
        self.assertEqual(bak.stat().st_mode & 0o777, 0o600)
        import sqlite3
        con = sqlite3.connect(bak)
        self.assertEqual([r[0] for r in con.execute('SELECT keyword FROM keywords')], ['google.com'])  # before the write
        con.close()
        self.assertEqual(self.out('search'), 'unchanged')
        record = json.loads((self.state / 'chrome-search-engines.json').read_text())
        self.assertEqual(sorted(record['Default']), ['wiki', 'y'])

    def test_search_engines_removed_only_when_the_helper_added_them(self):
        self.profile('Default', {}, consumer())
        self.web_data('Default', [('WIKI', 'Old wiki', 'http://en.wikipedia.org/?q={searchTerms}', 0, 'USER')])
        self.assertEqual(self.out('search', search_engines=[self.WIKI, self.YT]), 'changed')
        have = self.engines('Default')
        self.assertEqual(have['WIKI'][:2], ('Wikipedia', self.WIKI['url']))  # the user's row changed, case-insensitively
        self.assertIsNone(have['WIKI'][2])  # its URL hash no longer matched the URL, so it is cleared
        self.assertNotIn('wiki', have)
        self.assertEqual(self.out('search', search_engines=[]), 'changed')
        have = self.engines('Default')
        self.assertIn('WIKI', have)  # the user's engine stays
        self.assertNotIn('y', have)  # the helper's goes
        self.assertEqual(self.out('search'), 'unchanged')

    def test_search_engines_record_waits_while_a_profile_is_not_personal(self):
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        self.assertEqual(self.out('search', search_engines=[self.YT]), 'changed')
        state = json.loads((self.data / 'Local State').read_text())
        state['profile']['info_cache']['Default'] = WORK
        (self.data / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.out('search', search_engines=[]), 'unchanged')
        self.assertIn('y', self.engines('Default'))
        state['profile']['info_cache']['Default'] = consumer()
        (self.data / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.out('search'), 'changed')
        self.assertNotIn('y', self.engines('Default'))

    def test_search_engines_never_written_while_chrome_runs(self):
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        os.symlink(f'{socket.gethostname()}-{os.getpid()}', self.data / 'SingletonLock')
        self.assertEqual(self.out('search', search_engines=[self.YT]), 'running')
        self.assertEqual(self.engines('Default'), {})

    def test_search_engines_unknown_schema_is_reported_not_a_failure(self):
        import sqlite3
        self.profile('Default', {}, consumer())
        con = sqlite3.connect(self.data / 'Default' / 'Web Data')
        con.execute('CREATE TABLE keywords (id INTEGER PRIMARY KEY, keyword VARCHAR)')  # a schema without our columns
        con.commit()
        con.close()
        code, out, err = self.run_helper('search', search_engines=[self.YT])
        self.assertEqual((code, out), (0, 'unsupported'), err)
        self.assertIn('no such column', err)
        os.symlink(f'{socket.gethostname()}-{os.getpid()}', self.data / 'SingletonLock')  # Chrome mid-write: retry later
        self.assertEqual(self.out('search'), 'running')

    def test_search_engines_bad_entries_fail_closed(self):
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        bad = [
            [{**self.YT, 'url': 'http://www.youtube.com/results?search_query={searchTerms}'}],  # not https
            [{**self.YT, 'url': 'https://www.youtube.com/'}],  # no {searchTerms}
            [{**self.YT, 'url': 'https://x.example/s?q={searchTerms}&api_key=abc'}],  # credential parameter
            [self.YT, {**self.WIKI, 'keyword': 'Y'}],  # repeated keyword
            [{**self.YT, 'keyword': '@tabs'}],  # Chrome's starter-pack namespace
            [{**self.YT, 'keyword': 'two words'}],
            [{**self.YT, 'extra': 1}],
            {'y': self.YT},
            [{**self.YT, 'url': 'https://x.example/s?q={searchTerms}&client_secret=abc'}],
            [{**self.YT, 'url': 'https://x.example/s?q={searchTerms}&private_token=abc'}],
            [{**self.YT, 'url': 'https://x.example/s?q={searchTerms}#access_token=abc'}],
            [{**self.YT, 'url': 'https://x.example/token/abc/?q={searchTerms}'}],
            [{**self.YT, 'url': 'https://x.example:99999/?q={searchTerms}'}],
            [{**self.YT, 'url': 'https://-/?q={searchTerms}'}],
            [{**self.YT, 'url': '{google:baseURL}search?q={searchTerms}'}],
            [{**self.YT, 'url': 'https://x.example/{google:baseURL}?q={searchTerms}'}],
            [{**self.YT, 'keyword': 'Y'}],  # Chrome lowercases keywords
            [{**self.YT, 'keyword': 'http://x'}],
            [{**self.YT, 'keyword': 'www.youtube'}],
            [{**self.YT, 'keyword': 'y\u200b'}],  # zero-width space
            [{**self.YT, 'name': 'You\u202eTube'}],  # bidi override
        ]
        for engines in bad:
            code, out, err = self.run_helper('search', search_engines=engines)
            self.assertNotEqual(code, 0, engines)
            self.assertIn('search_engines', err)
        self.assertEqual(self.engines('Default'), {})

    def test_search_engines_unchanged_while_chrome_holds_the_database(self):
        import sqlite3
        self.profile('Default', {}, consumer())
        self.web_data('Default')
        self.assertEqual(self.out('search', search_engines=[self.YT]), 'changed')
        os.symlink(f'{socket.gethostname()}-{os.getpid()}', self.data / 'SingletonLock')
        lock = sqlite3.connect(self.data / 'Default' / 'Web Data')
        lock.execute('BEGIN EXCLUSIVE')  # as a running Chrome holds it
        try:
            self.assertEqual(self.out('search'), 'unchanged')
            self.assertEqual(self.out('search', search_engines=[]), 'running')  # a change is pending
            self.assertEqual(self.out('search', search_engines=[], personal_domains=[]), 'unchanged')
        finally:
            lock.rollback()
            lock.close()

    def test_search_engines_duplicates_builtins_and_replaceable_rows(self):
        self.profile('Default', {'default_search_provider': {'guid': 'DEFAULT'}}, consumer())
        self.web_data('Default', [
            ('y', 'User YouTube', self.YT['url'], 0, 'USER'),   # the user's row comes first
            ('y', 'YouTube', self.YT['url'], 0, 'MINE'),
            ('g', 'Google', 'https://www.google.com/search?q={searchTerms}', 1, 'BUILTIN'),
            ('flickr.com', 'Flickr', 'https://www.flickr.com/search/?text={searchTerms}', 0, 'AUTO', 1),  # same but replaceable
            ('wiki', 'Wikipedia', self.WIKI['url'], 0, 'DEFAULT'),
        ])
        state = self.state / 'chrome-search-engines.json'
        self.state.mkdir()
        state.write_text(json.dumps({'Default': {'y': 'MINE', 'wiki': 'DEFAULT'}}))
        flickr = {'name': 'Flickr', 'keyword': 'flickr.com', 'url': 'https://www.flickr.com/search/?text={searchTerms}'}
        google = {'name': 'Mine', 'keyword': 'g', 'url': 'https://example.com/?q={searchTerms}'}
        code, out, err = self.run_helper('search', search_engines=[self.YT, flickr, google])
        self.assertEqual((code, out), (0, 'changed'), err)
        self.assertIn("'g' is a built-in", err)  # no duplicate of a built-in keyword
        import sqlite3
        con = sqlite3.connect(self.data / 'Default' / 'Web Data')
        rows = sorted(con.execute('SELECT keyword, sync_guid, short_name, url, safe_for_autoreplace FROM keywords'))
        con.close()
        self.assertEqual([r[:2] for r in rows], [('flickr.com', 'AUTO'), ('g', 'BUILTIN'), ('wiki', 'DEFAULT'),
                                                 ('y', 'MINE'), ('y', 'USER')])  # the default engine is never removed
        self.assertEqual(rows[0][3:], (flickr['url'], 0))  # no longer replaceable by Chrome
        record = json.loads(state.read_text())['Default']
        self.assertEqual(record, {'y': 'MINE', 'wiki': 'DEFAULT'})  # the helper's own row stays recorded
        self.assertEqual(self.out('search'), 'unchanged')
        other_wiki = {**self.WIKI, 'name': 'Other', 'url': 'https://other.example/?q={searchTerms}'}
        self.assertEqual(self.out('search', search_engines=[self.YT, flickr, other_wiki]), 'unchanged')
        con = sqlite3.connect(self.data / 'Default' / 'Web Data')
        self.assertEqual(con.execute("SELECT url FROM keywords WHERE keyword = 'wiki'").fetchone()[0], self.WIKI['url'])
        con.close()  # the default engine's row is never changed

    @unittest.skipUnless(CHROME and shutil.which('node'), 'google-chrome or node not installed')
    def test_chrome_lists_the_search_engines_the_helper_writes(self):
        """Chrome 157/158 keep a keyed hash of each engine's URL; a row the helper adds has none. Chrome must still load
        it: its settings backend (getSearchEnginesList, over DevTools) lists it."""
        self.chrome('about:blank')  # creates Default and its Web Data
        state = json.loads((self.data / 'Local State').read_text())
        state.setdefault('profile', {}).setdefault('info_cache', {}).setdefault('Default', {}).update(consumer())
        (self.data / 'Local State').write_text(json.dumps(state))
        self.assertEqual(self.out('search', search_engines=[self.WIKI]), 'changed')
        port = socket.socket()
        port.bind(('127.0.0.1', 0))
        number = port.getsockname()[1]
        port.close()
        home = self.root / 'home'
        env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'), XDG_CACHE_HOME=str(home / '.cache'))
        chrome = subprocess.Popen([CHROME, f'--user-data-dir={self.data}', '--headless', '--no-first-run', '--disable-gpu',
                                   '--password-store=basic', '--use-mock-keychain', f'--remote-debugging-port={number}',
                                   NO_CLONE,
                                   'about:blank'], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        try:
            script = self.root / 'list.mjs'
            script.write_text(NODE_LIST_ENGINES)
            out = subprocess.run(['node', str(script), str(number)], capture_output=True, text=True, timeout=60)
        finally:
            os.killpg(chrome.pid, signal.SIGKILL)
            chrome.wait()
        self.assertEqual(out.returncode, 0, out.stderr[-500:])
        self.assertIn('wiki|Wikipedia', json.loads(out.stdout.strip().splitlines()[-1]))
        self.assertEqual(self.out('search'), 'unchanged')  # Chrome kept the row when it ran
        import sqlite3
        con = sqlite3.connect(self.data / 'Default' / 'Web Data')
        guid = con.execute("SELECT sync_guid FROM keywords WHERE keyword = 'wiki'").fetchone()[0]
        con.close()
        self.assertEqual(json.loads((self.state / 'chrome-search-engines.json').read_text())['Default']['wiki'], guid)


# Lists the keywords Chrome's settings page backend reports, through the DevTools protocol (Node 22+: fetch, WebSocket)
NODE_LIST_ENGINES = r"""
const port = process.argv[2];
const sleep = ms => new Promise(r => setTimeout(r, ms));
let targets;
for (let i = 0; i < 100 && !targets; i++) {
  try { targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json(); } catch { await sleep(200); }
}
const ws = new WebSocket(targets.find(t => t.type === 'page').webSocketDebuggerUrl);
await new Promise(r => { ws.onopen = r; });
let id = 0;
const pending = {};
ws.onmessage = m => { const d = JSON.parse(m.data); if (pending[d.id]) { pending[d.id](d); delete pending[d.id]; } };
const call = (method, params = {}) => new Promise(r => { pending[++id] = r; ws.send(JSON.stringify({ id, method, params })); });
await call('Page.navigate', { url: 'chrome://settings/searchEngines' });
let value;
for (let i = 0; i < 40 && !Array.isArray(value); i++) {
  await sleep(250);
  const r = await call('Runtime.evaluate', { awaitPromise: true, returnByValue: true, expression:
    "import('chrome://resources/js/cr.js').then(m => m.sendWithPromise('getSearchEnginesList')).then(l => " +
    "[...(l.defaults || []), ...(l.others || []), ...(l.actives || []), ...(l.extensions || [])]" +
    ".map(e => e.keyword + '|' + e.name))" });
  value = r.result && r.result.result && r.result.result.value;
}
console.log(JSON.stringify(value || []));
ws.close();
process.exit(0);
"""


class SmokeAloneTests(unittest.TestCase):
    @unittest.skipUnless(os.path.exists('/opt/google/chrome/chrome') or os.path.exists('/Applications/Google Chrome.app'),
                         'Chrome not installed')
    def test_a_copy_of_smoke_test_run_alone_still_reports(self):
        """Molecule's script module runs a copy without the repo beside it: the Chrome checks must not end the run."""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / 'home'
            (home / '.config/laptop-setup').mkdir(parents=True)
            (home / '.config/laptop-setup/chrome.json').write_text(json.dumps({'user_data_dir': str(home / 'none')}))
            shutil.copy(ROOT / 'scripts/smoke-test.sh', Path(tmp) / 'smoke-test.sh')
            out = subprocess.run(['bash', str(Path(tmp) / 'smoke-test.sh'), '--only',
                                  'chrome-profiles,chrome-extensions,chrome-policy'],
                                 capture_output=True, text=True, timeout=300, env=dict(os.environ, HOME=str(home)))
        self.assertIn('chrome-policy', out.stdout, out.stderr[-500:])
        self.assertIn('helper missing', out.stdout)

    @unittest.skipUnless(os.path.exists('/opt/google/chrome/chrome') or os.path.exists('/Applications/Google Chrome.app'),
                         'Chrome not installed')
    def test_search_engine_drift_or_errors_are_not_a_pass(self):
        """chrome-profiles: settings in sync but search engines differ, cannot be read, or the helper fails: WARN."""
        cases = [('print("changed")', 'search engines differ'), ('sys.exit(3)', "cannot check Chrome's search"),
                 ('print("unchanged")', None)]
        for search, want in cases:
            with self.subTest(search=search), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / 'home'
                (home / '.config/laptop-setup').mkdir(parents=True)
                (home / '.config/laptop-setup/chrome.json').write_text('{}')
                (Path(tmp) / 'scripts').mkdir()
                shutil.copy(ROOT / 'scripts/smoke-test.sh', Path(tmp) / 'scripts/smoke-test.sh')
                helper = Path(tmp) / 'roles/desktop/files/chrome.py'
                helper.parent.mkdir(parents=True)
                helper.write_text('import sys\ncmd = sys.argv[1]\nif cmd == "names":\n    print("unchanged")\n'
                                  'elif cmd == "search":\n    ' + search
                                  + '\nelif cmd == "prefs":\n    print("unchanged")\nelse:\n    print("ok")\n')
                out = subprocess.run(['bash', str(Path(tmp) / 'scripts/smoke-test.sh'), '--only', 'chrome-profiles'],
                                     capture_output=True, text=True, timeout=300, env=dict(os.environ, HOME=str(home)))
                line = next((l for l in out.stdout.splitlines() if 'chrome-profiles' in l), '')
                if want:
                    self.assertIn('WARN', line, out.stdout[-800:])
                    self.assertIn(want, line)
                else:
                    self.assertIn('PASS', line, out.stdout[-800:])

    def test_chunk_enabled_reads_rollout_enable(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        helpers = source[source.index('_cfg_read() { # mode key'):source.index('\nprofile="work"\n') + 1]
        start = source.index('_chunk_enabled() {')
        end = source.index('\n}\n', start) + 3
        cases = [(None, 'yes'), ('profile: work\n', 'yes'), ('rollout_enable: all\n', 'yes'),
                 ("rollout_enable: 'all'  # every chunk\n", 'yes'),
                 ('rollout_enable: [packages, chrome]\n', 'yes'), ('rollout_enable: [packages, desktop]\n', 'no'),
                 ('rollout_enable: [packages, chromebook]\n', 'no'),
                 ('rollout_enable:\n  - packages\n  - "chrome"  # yes\nother: 1\n', 'yes'),
                 ('rollout_enable:\n  - packages\n  - desktop\nother: [chrome]\n', 'no'),
                 ('rollout_enable:\n  - packages\n', 'no'),
                 ('rollout_enable: [desktop,\n  chrome]\n', 'yes'),
                 ('rollout_enable: [\n  desktop,  # comment\n  chrome,\n]\nother: 1\n', 'yes'),
                 ('rollout_enable:\n  [desktop, chrome]\n', 'yes'),
                 ('rollout_enable: [\n  desktop,\n]\nother: [chrome]\n', 'no'),
                 ('rollout_enable:\n  [desktop]\nother:\n  - chrome\n', 'no')]
        for config, want in cases:
            with self.subTest(config=config), tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / 'config.yml'
                if config is not None:
                    cfg.write_text(config)
                out = subprocess.run(['bash', '-c', f'_cfg={cfg}\n' + helpers + source[start:end]
                                      + '\nif _chunk_enabled chrome; then echo yes; else echo no; fi'],
                                     capture_output=True, text=True).stdout.strip()
                self.assertEqual(out, want)

class ShippedTaskTests(unittest.TestCase):
    """roles/desktop/tasks/chrome.yml: nothing machine-wide unless this machine's Chrome policy is ours."""

    @classmethod
    def setUpClass(cls):
        import yaml
        cls.tasks = yaml.safe_load((ROOT / 'roles/desktop/tasks/chrome.yml').read_text())
        cls.defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())

    def walk(self, tasks):
        for task in tasks:
            yield task
            yield from self.walk(task.get('block', []))

    def task(self, name):
        return next(t for t in self.walk(self.tasks) if t.get('name') == name)

    def test_policy_is_ours_only_off_csb_and_without_other_policy_files(self):
        decide = self.task("Decide whether this machine's Chrome policy is ours")
        ours = decide['ansible.builtin.set_fact']['_chrome_policy_ours']
        self.assertIn("not (csb_detected | bool)", ours)
        self.assertIn('_chrome_foreign_linux | length == 0', ours)
        self.assertIn("stat.exists", ours)  # a macOS configuration profile for Chrome
        self.assertIn("reject('match', '^/etc/opt/chrome/policies/(managed|recommended)/laptop-setup",
                      decide['vars']['_chrome_foreign_linux'])

    @unittest.skipUnless((ROOT / '.venv/bin/ansible-playbook').exists(), 'no dev venv (make bootstrap)')
    def test_the_ownership_decision_evaluated_by_ansible(self):
        """The shipped Jinja, run by Ansible on found-file lists: our own files only, anything else is foreign."""
        import yaml
        decide = self.task("Decide whether this machine's Chrome policy is ours")
        base = '/etc/opt/chrome/policies'
        cases = [  # (files, csb_detected, skipped, ours, own); profile personal unless the case says work
            ([], False, {}, True, 0),
            ([], 'work', {}, False, 0),  # a work machine nothing else manages (yet): policy would reach its work profile
            ([f'{base}/managed/laptop-setup.json', f'{base}/recommended/laptop-setup.json'], False, {}, True, 2),
            ([f'{base}/managed/laptop-setup.json', f'{base}/managed/it.json'], False, {}, False, 1),
            ([f'{base}/managed/.hidden'], False, {}, False, 0),
            ([f'{base}/enrollment/CloudManagementEnrollmentToken'], False, {}, False, 0),
            ([f'{base}/managed/laptop-setupXjson'], False, {}, False, 0),
            ([], True, {}, False, 0),
            ([], False, {f'{base}/managed': 'Permission denied'}, False, 0),
        ]
        tasks = []
        for i, (files, csb, skipped, _, _) in enumerate(cases):
            tasks.append({'name': f'case {i}', 'ansible.builtin.set_fact': decide['ansible.builtin.set_fact'],
                          'vars': dict(decide['vars'], csb_detected=csb is True, is_linux=True, is_macos=False,
                                       profile='work' if csb == 'work' else 'personal',
                                       _chrome_manage=True, ansible_facts={'user_dir': '/home/x'},
                                       _chrome_policy_files={'files': [{'path': f, 'isdir': False} for f in files],
                                                             'skipped_paths': skipped})})
            tasks.append({'ansible.builtin.debug': {'msg': f'CASE {i} {{{{ _chrome_policy_ours | bool }}}} '
                                                           f'{{{{ _chrome_own_linux | length }}}}'}})
        with tempfile.TemporaryDirectory() as tmp:
            play = Path(tmp) / 'p.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                             'tasks': tasks}]))
            out = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), str(play)], capture_output=True,
                                 text=True, timeout=300,
                                 env=dict(os.environ, ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')))
        self.assertEqual(out.returncode, 0, out.stdout[-2000:])
        for i, (_, _, _, ours, own) in enumerate(cases):
            self.assertIn(f'CASE {i} {ours} {own}', out.stdout, i)

    @unittest.skipUnless((ROOT / '.venv/bin/ansible-playbook').exists(), 'no dev venv (make bootstrap)')
    def test_external_extension_files_skip_package_owned_ones_and_bad_state(self):
        """The shipped Jinja: write the declared IDs, remove only ones recorded before, never a package's file."""
        import base64
        import yaml
        block = self.task('Chrome external extensions')
        removal = self.task('Remove Chrome external extension files no longer declared')
        gnome, old = 'gphhapmejobijbbhgpjhcjognlahblep', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        env = dict(os.environ, ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'))
        before = base64.b64encode(json.dumps([old, gnome, UBOL, '../../etc/x', 7]).encode()).decode()
        variables = dict(block['vars'], is_macos=False, is_linux=True, _chrome_policy_ours=True,
                         _chrome_state_dir='/home/x/.config/laptop-setup',
                         _chrome_extensions=[{'id': UBOL}, {'id': gnome}, {'id': BITWARDEN, 'install': False}],
                         _chrome_ext_before={'content': before},
                         _chrome_ext_owned={'stdout_lines': [f'owned /usr/share/google-chrome/extensions/{gnome}.json',
                                                             f'exists /usr/share/google-chrome/extensions/{BITWARDEN}.json',
                                                             f'managed /usr/share/google-chrome/extensions/{UBOL}.json',
                                                             f'managed /usr/share/google-chrome/extensions/{old}.json']})
        tasks = [{'ansible.builtin.debug': {'msg': 'WANT={{ _chrome_ext_want | join(",") }}='}},
                 {'ansible.builtin.debug': {'msg': 'REMOVE={{ ' + removal['loop'][3:-3] + ' | join(",") }}='}}]
        with tempfile.TemporaryDirectory() as tmp:
            play = Path(tmp) / 'p.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                             'vars': variables, 'tasks': tasks}]))
            out = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), str(play)], capture_output=True,
                                 text=True, timeout=300, env=env).stdout
        self.assertIn(f'WANT={UBOL}=', out)
        self.assertIn(f'REMOVE={old}=', out)
        variables.update(_chrome_policy_ours=False)  # ownership lost: nothing new, nothing declared removed
        with tempfile.TemporaryDirectory() as tmp:
            play = Path(tmp) / 'p.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                             'vars': variables, 'tasks': tasks}]))
            out = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), str(play)], capture_output=True,
                                 text=True, timeout=300, env=env).stdout
        self.assertIn('WANT==', out)
        self.assertIn(f'REMOVE={old}=', out)  # dropped from the list: still removed

    def test_the_settings_check_rejects_quoted_install_and_odd_ids_in_ansible(self):
        import yaml
        check = self.task('Check the declared Chrome settings')
        env = dict(os.environ, ANSIBLE_STDOUT_CALLBACK='default')
        base = {'desktop_chrome_page_zoom': 80, 'desktop_chrome_color_scheme': 'dark', 'role_path': str(ROOT / 'roles/desktop'),
                '_chrome_policies': self.defaults['desktop_chrome_policies_recommended'], '_chrome_policies_enforced': {},
                'desktop_chrome_search_engines': self.defaults['desktop_chrome_search_engines'],
                'desktop_chrome_search_engines_extra': []}
        ok = [{'id': UBOL}, {'id': BITWARDEN, 'install': False}]
        cases = [(ok, {}, 0), ([{'id': UBOL, 'install': 'false'}], {}, 2), ([{'id': UBOL + '\n'}], {}, 2),
                 ([{'id': 7}], {}, 2), ([{'id': 'a' * 32}], {}, 2),  # not in desktop_chrome_extensions_allowed
                 (ok, {'_chrome_policies': {'SafeBrowsingProtectionLevel': 3}}, 2),
                 (ok, {'_chrome_policies_enforced': {'SafeBrowsingProtectionLevel': True}}, 2),
                 (ok, {'_chrome_policies_enforced': {'RestoreOnStartup': 6}}, 2),
                 (ok, {'_chrome_policies': {'PasswordManagerEnabled': 'false'}}, 2),
                 (ok, {'_chrome_policies_enforced': {'RestoreOnStartup': 4, 'BlockThirdPartyCookies': False}}, 0),
                 (ok, {'desktop_chrome_search_engines_extra': 'wiki'}, 2),  # not a list
                 (ok, {'desktop_chrome_search_engines_extra': {'keyword': 'x'}}, 2),
                 (ok, {'desktop_chrome_search_engines_extra': ['https://x.example/?q={searchTerms}']}, 2)]
        for extensions, extra, rc in cases:
            with self.subTest(extensions=extensions, extra=extra), tempfile.TemporaryDirectory() as tmp:
                play = Path(tmp) / 'p.yml'
                play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                                 'vars': dict(base, _chrome_extensions=extensions, **extra),
                                                 'tasks': [check]}]))
                result = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), str(play)], capture_output=True,
                                        text=True, timeout=300, env=env)
                self.assertEqual(result.returncode, rc, result.stdout[-2000:])

    def play(self, tasks, variables, check=False):
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            play = Path(tmp) / 'p.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                             'vars': variables, 'tasks': tasks}]))
            result = subprocess.run([str(ROOT / '.venv/bin/ansible-playbook'), str(play)] + (['--check'] if check else []),
                                    capture_output=True, text=True, timeout=300,
                                    env=dict(os.environ, ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_NOCOLOR='1',
                                             ANSIBLE_CALLBACK_RESULT_FORMAT='json',
                                             ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')))
        self.assertEqual(result.returncode, 0, result.stdout[-2000:])
        return result.stdout

    @unittest.skipUnless((ROOT / '.venv/bin/ansible-playbook').exists(), 'no dev venv (make bootstrap)')
    def test_an_extra_entry_replaces_the_default_with_its_id(self):
        """Claude ships allowed, not installed; desktop_chrome_extensions_extra with its ID installs it again."""
        combine = self.task('Combine the Chrome settings')
        shipped = self.defaults['desktop_chrome_extensions']
        self.assertIn({'id': CLAUDE, 'name': 'Claude', 'install': False}, shipped)
        base = {'desktop_chrome_manage': True, 'desktop_chrome_extensions': shipped,
                'desktop_chrome_policies_recommended': {}, 'desktop_chrome_policies_recommended_extra': {},
                'desktop_chrome_policies_enforced': {}}
        show = {'ansible.builtin.debug': {'msg': 'EXT={{ _chrome_extensions | to_json }}='}}
        for extra, want in [([], {'id': CLAUDE, 'name': 'Claude', 'install': False}),
                            ([{'id': CLAUDE, 'name': 'Claude'}], {'id': CLAUDE, 'name': 'Claude'})]:
            with self.subTest(extra=extra):
                out = self.play([combine, show], dict(base, desktop_chrome_extensions_extra=extra))
                extensions = json.loads(re.search(r'EXT=(.*)=', out).group(1).replace('\\"', '"'))
                self.assertEqual([e for e in extensions if e['id'] == CLAUDE], [want])
                self.assertEqual(len(extensions), len(shipped))

    @unittest.skipUnless((ROOT / '.venv/bin/ansible-playbook').exists(), 'no dev venv (make bootstrap)')
    def test_removing_an_extension_file_warns_once(self):
        import base64
        block = self.task('Chrome external extensions')
        warn = self.task('Warn that Chrome uninstalls the extensions whose files were removed')
        removal = self.task('Remove Chrome external extension files no longer declared')
        shipped = self.defaults['desktop_chrome_extensions']

        def variables(before):
            return dict(block['vars'], is_macos=False, is_linux=True, _chrome_policy_ours=True,
                        _chrome_state_dir='/home/x/.config/laptop-setup', _chrome_extensions=shipped,
                        _chrome_ext_before={'content': base64.b64encode(json.dumps(before).encode()).decode()},
                        _chrome_ext_owned={'stdout_lines': [f'managed /ext/{CLAUDE}.json']})
        # an earlier run wrote Claude's file; now it is install: false, so this run removes it (as the file module
        # reports it, changed per item, check mode included)
        fake = [{'ansible.builtin.set_fact': {'_gone': "{{ _gone | default([]) + [{'item': item, 'changed': true}] }}"},
                 'loop': removal['loop']},
                {'ansible.builtin.set_fact': {'_chrome_ext_removed': {'results': '{{ _gone | default([]) }}'}}}]
        for check, verb in [(False, 'WARNING: removed the Chrome external extension files for'),
                            (True, 'WARNING: would remove the Chrome external extension files for')]:
            with self.subTest(check=check):
                out = self.play(fake + [warn], variables([CLAUDE, UBOL]), check=check)
                self.assertIn(verb, out)
                self.assertIn(CLAUDE, out)
                self.assertIn('install it by hand in the Agents profile only', out)
                self.assertIn('desktop_chrome_extensions_extra', out)
        # the next run: the state file no longer lists Claude, so nothing is removed and nothing is said
        out = self.play(fake + [warn], variables([UBOL]))
        self.assertNotIn('WARNING', out)

    @unittest.skipUnless((ROOT / '.venv/bin/ansible-playbook').exists(), 'no dev venv (make bootstrap)')
    def test_only_root_recorded_matching_extensions_can_be_removed(self):
        import base64
        block = self.task('Chrome external extensions')
        record = self.task('Record the Chrome external extensions written')
        self.assertTrue(record['become'])
        self.assertEqual(record['ansible.builtin.copy']['owner'], 'root')
        self.assertNotIn('_chrome_state_dir', block['vars']['_chrome_ext_state'])
        # Old user records confer no ownership, even for identical files. Forget missing and replaced files.
        before = base64.b64encode(json.dumps([CLAUDE, UBOL, BITWARDEN]).encode()).decode()
        variables = dict(block['vars'], is_macos=True, _chrome_policy_ours=False, _chrome_extensions=[],
                         _chrome_ext_before={'content': before},
                         _chrome_ext_owned={'stdout_lines': [f'exists /ext/{CLAUDE}.json', f'managed /ext/{UBOL}.json',
                                                             f'managed /ext/{LASTPASS}.json']})
        tasks = [{'ansible.builtin.debug': {'msg': 'REMOVE={{ _chrome_ext_remove | join(",") }}='}}]
        self.assertIn(f'REMOVE={UBOL}=', self.play(tasks, variables))
        variables['_chrome_ext_before'] = {}
        self.assertIn('REMOVE==', self.play(tasks, variables))

    def test_package_ownership_probe_fails_closed(self):
        """The shell probe: unowned by rpm and dpkg -> exists; owned by either, or a database error -> owned (never
        touched); a dangling symlink counts as present; with neither tool (macOS) every present file is "exists"."""
        import re as _re
        probe = self.task('Find Chrome external extension files present or a package\'s')
        self.assertNotIn('when', probe)  # macOS too
        self.assertTrue(probe['become'])
        self.assertEqual(probe['tags'], ['become'])
        self.assertEqual(probe['environment'], {'LC_ALL': 'C', 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'})
        command = probe['ansible.builtin.command']
        self.assertEqual(command['argv'][:2], ['/bin/sh', '-c'])
        script = command['argv'][2]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'bin').mkdir()
            (tmp / 'none').mkdir()
            for name in ('mine', 'pkg', 'deb', 'broken', 'debbroken'):
                (tmp / f'{name}.json').write_text('{}')
            (tmp / 'link.json').symlink_to(tmp / 'nowhere')
            # A failed lookup (ELOOP even as root) must stop the probe before it authorizes a write.
            (tmp / 'loop').symlink_to(tmp / 'loop')
            failed = subprocess.run(['/bin/sh', '-c', script, 'sh', 'expected'], input=str(tmp / 'loop/mine.json') + '\n',
                                    text=True, capture_output=True, timeout=5, env=dict(os.environ, LC_ALL='C'))
            self.assertNotEqual(failed.returncode, 0)
            (tmp / 'bin/rpm').write_text('#!/bin/sh\ncase "$2" in\n'
                                         '  *pkg*) echo pkg-1.0; exit 0;;\n'
                                         '  *broken*) echo "error: rpmdb open failed"; exit 1;;\n'
                                         '  *) echo "file $2 is not owned by any package"; exit 1;;\nesac\n')
            (tmp / 'bin/dpkg').write_text('#!/bin/sh\ncase "$2" in\n'
                                          '  *deb*) echo "deb: $2"; exit 0;;\n'
                                          '  *) echo "dpkg-query: no path found matching pattern $2"; exit 1;;\nesac\n')
            for tool in ('rpm', 'dpkg'):
                (tmp / f'bin/{tool}').chmod(0o755)
            (tmp / 'matching.json').write_text('expected\n')
            (tmp / 'same.json').symlink_to(tmp / 'matching.json')
            names = ('mine', 'pkg', 'deb', 'broken', 'link', 'absent', 'matching', 'same')

            def probe_with(path):
                out = subprocess.run(['/bin/sh', '-c', script, 'sh', 'expected'],
                                     input=''.join(f"{tmp / f'{n}.json'}\n" for n in names),
                                     capture_output=True, text=True, check=True, timeout=5,
                                     env=dict(os.environ, PATH=path, LC_ALL='C')).stdout
                return [line.split(' ')[0] + ' ' + Path(line.split(' ', 1)[1]).name for line in out.split('\n') if line]
            self.assertEqual(probe_with(f"{tmp / 'bin'}:/usr/bin:/bin"),
                             ['exists mine.json', 'owned pkg.json', 'owned deb.json', 'owned broken.json',
                              'exists link.json', 'managed matching.json', 'exists same.json'])
            self.assertEqual(probe_with(str(tmp / 'none')),
                             ['exists mine.json', 'exists pkg.json', 'exists deb.json', 'exists broken.json',
                              'exists link.json', 'exists matching.json', 'exists same.json'])

    def test_the_probe_is_given_one_path_to_a_line(self):
        from ansible.parsing.dataloader import DataLoader
        from ansible.template import Templar, trust_as_template
        stdin = self.task("Find Chrome external extension files present or a package's")['ansible.builtin.command']['stdin']
        variables = {'_chrome_ext_dir': '/x', '_chrome_ext_declared': ['a', 'b'], '_chrome_ext_before_ids': ['b', 'c']}
        rendered = Templar(loader=DataLoader(), variables=variables).template(trust_as_template(stdin))
        self.assertEqual([line for line in rendered.split('\n') if line], ['/x/a.json', '/x/b.json', '/x/c.json'])
        self.assertNotIn('\\', rendered)

    def test_every_write_under_etc_or_library_needs_our_policy(self):
        self.assertIn("profile | default('work') == 'personal'",
                      self.task("Decide whether this machine's Chrome policy is ours")['ansible.builtin.set_fact']
                      ['_chrome_policy_ours'])
        for name in ('Create the Chrome policy directories', 'Write the Chrome policy files'):
            self.assertIn('_chrome_policy_ours', self.task(name)['when'], name)
        removal = self.task('Remove Chrome policy files that are no longer wanted')
        self.assertEqual(removal['loop'], '{{ _chrome_own_linux }}')  # only our own file name
        external = self.task('Chrome external extensions')
        self.assertIn('if _chrome_policy_ours | bool else []', external['vars']['_chrome_ext_want_all'])
        mac = self.task('Chrome policies (macOS)')
        self.assertIn('if _chrome_policy_ours | bool else {}', mac['vars']['_chrome_mac_policies'])
        self.assertIn("rejectattr('key', 'equalto', 'RestoreOnStartup')", mac['vars']['_chrome_mac_policies'])

    def test_shipped_extension_ids_are_web_store_ids_and_the_reasons_are_documented(self):
        doc = (ROOT / 'docs/chrome.md').read_text()
        for ext in self.defaults['desktop_chrome_extensions']:
            self.assertRegex(ext['id'], r'^[a-p]{32}$')
            self.assertIn(f"`{ext['id']}`", doc, ext['name'])

    def test_shipped_policies_have_preference_equivalents_or_are_documented_as_policy_only(self):
        loader = importlib.util.spec_from_file_location('chrome_helper', HELPER)
        helper = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(helper)
        doc = (ROOT / 'docs/chrome.md').read_text()
        for name in self.defaults['desktop_chrome_policies_recommended']:
            if name not in helper.POLICY_PREFS:
                self.assertIn(f'others (`{name}`)', doc, name)


if __name__ == '__main__':
    unittest.main()
