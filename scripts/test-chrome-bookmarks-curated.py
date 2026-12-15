#!/usr/bin/env python3
"""Tests for chrome-bookmarks-curated.py and the installer's curated mode: throwaway age keys and Chrome profiles."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
CURATED = ROOT / 'scripts/chrome-bookmarks-curated.py'
INSTALL = ROOT / 'scripts/chrome-bookmarks-install.py'
HAVE_AGE = shutil.which('age') and shutil.which('age-keygen')

TEXT = '''chrome_bookmarks:
  shared:
    - folder: Code
      items:
        - {name: Repo, url: "https://github.com/o/r"}
    - {name: Claude, url: "https://claude.ai/new"}
  work:
    - folder: Code
      items:
        - {name: Internal, url: "https://gitlab.example.internal/g/p"}
    - folder: Jira
      items:
        - {name: Board, url: "https://issues.example.com/board"}
  personal:
    - {name: Bank, url: "https://bank.example/"}
'''


def keypair(path):
    subprocess.run(['age-keygen', '-o', str(path)], check=True, capture_output=True)
    return subprocess.run(['age-keygen', '-y', str(path)], check=True, capture_output=True, text=True).stdout.strip()


def bar_links(profile):
    data = json.loads((profile / 'Bookmarks').read_text())
    out = []

    def walk(node, path):
        for child in node.get('children', []):
            if child.get('type') == 'url':
                out.append((path, child['url']))
            else:
                walk(child, path + (child['name'],))
    walk(data['roots']['bookmark_bar'], ())
    return out


@unittest.skipUnless(HAVE_AGE, 'age and age-keygen required')
class CuratedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.key, self.key2 = self.root / 'key.txt', self.root / 'key2.txt'
        self.recipients = self.root / 'recipients'
        self.recipients.write_text(f'# test keys\n{keypair(self.key)}\n{keypair(self.key2)}\n')
        self.store = self.root / 'store'
        self.plain = self.root / 'curated.yml'
        self.plain.write_text(TEXT)
        self.config = self.root / 'config.yml'
        self.config.write_text("profile: !unsafe 'personal'\n")  # a personal machine unless a test says otherwise
        self.chrome = self.root / 'chrome'
        for d in ('Default', 'Profile 1'):
            (self.chrome / d).mkdir(parents=True)
            (self.chrome / d / 'Preferences').write_text('{}')  # Sync never set up
        (self.chrome / 'Local State').write_text(json.dumps({'profile': {'info_cache': {
            'Default': {'user_name': 'me@redhat.com'}, 'Profile 1': {'user_name': 'me@gmail.com'}}}}))

    def tearDown(self):
        self.tmp.cleanup()

    def run_curated(self, *args, env=None):
        return subprocess.run([sys.executable, '-I', str(CURATED), *args, '--recipients', str(self.recipients),
                               '--store', str(self.store)], capture_output=True, text=True,
                              env=dict(os.environ, **(env or {})))

    def run_install(self, *args):
        return subprocess.run([sys.executable, '-I', str(INSTALL), '--recipients', str(self.recipients), '--identity',
                               str(self.key), '--chrome-dir', str(self.chrome), '--store', str(self.store), '--config',
                               str(self.config), *args],
                              capture_output=True, text=True)

    def seal(self):
        result = self.run_curated('seal', str(self.plain))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_check_accepts_the_sets_and_refuses_overlap_unknown_sets_and_bad_links(self):
        result = self.run_curated('check', str(self.plain))
        self.assertEqual((result.returncode, result.stdout.strip()), (0, 'valid: shared 2, work 2, personal 1'))
        bad = {
            'both': TEXT.replace('https://bank.example/', 'https://claude.ai/new'),
            'archive': TEXT + '  archive:\n    - {name: Old, url: "https://old.example/"}\n',
            'javascript': TEXT.replace('https://bank.example/', 'javascript:alert(1)'),
            'credentials': TEXT.replace('https://bank.example/', 'https://me:pw@bank.example/'),
            'other key': TEXT.replace('chrome_bookmarks:', 'bookmarks:'),
        }
        for name, text in bad.items():
            with self.subTest(name):
                self.plain.write_text(text)
                result = self.run_curated('check', str(self.plain))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertNotIn('bank.example', result.stdout)
        self.plain.write_text(bad['both'])
        self.assertIn('both shared and personal', self.run_curated('check', str(self.plain)).stderr)

    def test_seal_encrypts_to_every_recipient_with_counts_only_and_needs_two(self):
        self.assertIn('shared 2, work 2, personal 1', self.seal().stdout)
        archive = self.store / 'curated.yml.age'
        for key in (self.key, self.key2):  # each key alone opens it
            plain = subprocess.run(['age', '-d', '-i', str(key), str(archive)], capture_output=True, text=True)
            self.assertEqual(plain.stdout, TEXT)
        counts = json.loads((self.store / 'curated.counts.json').read_text())
        self.assertEqual(counts['sets'], {'shared': 2, 'work': 2, 'personal': 1})
        self.assertEqual(counts['recipients'], 2)
        self.assertNotIn('example', (self.store / 'curated.counts.json').read_text())
        self.recipients.write_text(self.recipients.read_text().splitlines()[1] + '\n')
        result = self.run_curated('seal', str(self.plain))
        self.assertEqual(result.returncode, 1)
        self.assertIn('at least two', result.stderr)

    def test_verify_and_decrypt_check_the_counts_file_and_never_write_into_the_repo(self):
        self.seal()
        result = self.run_curated('verify', '--identity', str(self.key))
        self.assertEqual(result.returncode, 0, result.stderr)
        out = self.root / 'out.yml'
        self.assertEqual(self.run_curated('decrypt', '--identity', str(self.key), '--out', str(out)).returncode, 0)
        self.assertEqual(out.read_text(), TEXT)
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        unignored = ROOT / 'scripts' / 'curated-test-output.txt'
        self.addCleanup(unignored.unlink, missing_ok=True)  # a broken guard must not leave plaintext in the repo
        result = self.run_curated('decrypt', '--identity', str(self.key), '--out', str(unignored))
        self.assertEqual(result.returncode, 1)
        self.assertIn('not gitignored', result.stderr)
        self.assertFalse(unignored.exists())
        counts = self.store / 'curated.counts.json'
        counts.write_text(counts.read_text().replace('"archive_sha256": "', '"archive_sha256": "0'))
        result = self.run_curated('verify', '--identity', str(self.key))
        self.assertEqual(result.returncode, 1)
        self.assertIn('does not match the SHA-256', result.stdout)

    def test_edit_reseals_a_valid_change_and_leaves_no_plaintext(self):
        self.seal()
        before = (self.store / 'curated.yml.age').read_bytes()
        editor = self.root / 'editor.sh'
        editor.write_text('#!/bin/sh\necho "    - {name: Shop, url: \\"https://shop.example/\\"}" >> "$1"\necho "$1" > '
                          f'{self.root}/edited-path\n')
        editor.chmod(0o755)
        result = self.run_curated('edit', '--identity', str(self.key), env={'VISUAL': str(editor)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('sealed: shared 2, work 2, personal 2', result.stdout)
        self.assertNotEqual((self.store / 'curated.yml.age').read_bytes(), before)
        self.assertFalse(Path((self.root / 'edited-path').read_text().strip()).exists())  # plaintext deleted
        noop = self.root / 'noop.sh'
        noop.write_text('#!/bin/sh\ntrue\n')  # a GUI editor without --wait: returns before the user edits
        noop.chmod(0o755)
        result = self.run_curated('edit', '--identity', str(self.key), env={'VISUAL': str(noop)})
        self.assertEqual(result.returncode, 1)
        self.assertIn('returned at once', result.stderr)
        slow = self.root / 'slow.sh'
        slow.write_text('#!/bin/sh\nsleep 2.2\n')  # looked, closed, changed nothing
        slow.chmod(0o755)
        result = self.run_curated('edit', '--identity', str(self.key), env={'VISUAL': str(slow)})
        self.assertIn('unchanged', result.stdout)

    def test_install_puts_shared_plus_each_kind_into_its_profile_once(self):
        self.seal()
        result = self.run_install()  # no machine or archive named: the curated sets
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('work (curated: shared + work): profile Default: added 4', result.stdout)
        self.assertIn('personal (curated: shared + personal): profile Profile 1: added 3', result.stdout)
        work = bar_links(self.chrome / 'Default')
        self.assertEqual(sorted(work), sorted([(('Code',), 'https://github.com/o/r'), ((), 'https://claude.ai/new'),
                                               (('Code',), 'https://gitlab.example.internal/g/p'),
                                               (('Jira',), 'https://issues.example.com/board')]))
        bar = json.loads((self.chrome / 'Default/Bookmarks').read_text())['roots']['bookmark_bar']['children']
        self.assertEqual([c.get('name') for c in bar if c.get('type') == 'folder'], ['Code', 'Jira'])  # one Code
        personal = [u for _, u in bar_links(self.chrome / 'Profile 1')]
        self.assertIn('https://bank.example/', personal)
        self.assertNotIn('https://gitlab.example.internal/g/p', personal)
        again = self.run_install()
        self.assertIn('added 0, 4 already in place', again.stdout)
        self.assertIn('added 0, 3 already in place', again.stdout)

    def test_plaintext_never_goes_where_git_would_pick_it_up(self):
        self.seal()
        other = self.root / 'other-checkout'  # any git work tree, not only this one
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        for target in (other / 'draft.yml', Path(str(ROOT / 'scripts').swapcase()) / 'draft.yml'
                       if Path(str(ROOT).swapcase()).exists() else other / 'sub' / 'draft.yml'):
            with self.subTest(target=target):
                target.parent.mkdir(exist_ok=True)
                self.addCleanup(target.unlink, missing_ok=True)  # a broken guard must not leave a file in the repo
                result = self.run_curated('decrypt', '--identity', str(self.key), '--out', str(target))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertFalse(target.exists())
        draft = other / 'draft.yml'
        draft.write_text(TEXT)
        result = self.run_curated('seal', str(draft))
        self.assertEqual(result.returncode, 1)
        self.assertIn('not ignored', result.stderr)
        (other / '.gitignore').write_text('draft.yml\n')
        self.assertEqual(self.run_curated('seal', str(draft)).returncode, 0)

    def test_errors_never_quote_a_link(self):
        broken = TEXT.replace('{name: Bank, url: "https://bank.example/"}', '{name: Bank, url: "https://bank.example/"')
        self.plain.write_text(broken)
        result = self.run_curated('check', str(self.plain))
        self.assertEqual(result.returncode, 1)
        self.assertIn('not valid YAML', result.stderr)
        self.assertNotIn('bank.example', result.stderr + result.stdout)
        self.recipients.write_text('not a key\n')
        result = self.run_curated('seal', str(self.plain.with_name('none.yml')))
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('Traceback', result.stderr)

    def test_edit_deletes_the_plaintext_when_the_terminal_closes(self):
        self.seal()
        editor = self.root / 'hang.sh'
        editor.write_text(f'#!/bin/sh\necho "$1" > {self.root}/edited-path\nexec sleep 30\n')
        editor.chmod(0o755)
        proc = subprocess.Popen([sys.executable, '-I', str(CURATED), 'edit', '--identity', str(self.key), '--recipients',
                                 str(self.recipients), '--store', str(self.store)],
                                env=dict(os.environ, VISUAL=str(editor)), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        marker = self.root / 'edited-path'
        for _ in range(100):
            if marker.exists() and marker.read_text().strip():
                break
            time.sleep(0.1)
        proc.send_signal(signal.SIGHUP)
        proc.communicate(timeout=30)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(Path(marker.read_text().strip()).exists())

    def test_replace_makes_each_profile_exactly_its_set_once_and_never_with_sync_on(self):
        self.seal()
        (self.chrome / 'Default/Bookmarks').write_text(json.dumps({'version': 1, 'roots': {
            'bookmark_bar': {'id': '1', 'type': 'folder', 'name': 'Bookmarks bar', 'children': [
                {'id': '10', 'type': 'url', 'name': 'Old', 'url': 'https://old.example/'}]},
            'other': {'id': '2', 'type': 'folder', 'name': 'Other bookmarks', 'children': [
                {'id': '11', 'type': 'url', 'name': 'Repo', 'url': 'https://github.com/o/r'}]},
            'synced': {'id': '3', 'type': 'folder', 'name': 'Mobile bookmarks', 'children': []}}}))
        check = self.run_install('--replace', '--check')
        self.assertIn('work (curated: shared + work): profile Default: would add 4, would remove 2', check.stdout)
        result = self.run_install('--replace')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('matches its set exactly', result.stdout)
        data = json.loads((self.chrome / 'Default/Bookmarks').read_text())
        self.assertEqual(data['roots']['other']['children'], [])
        self.assertNotIn('https://old.example/', [u for _, u in bar_links(self.chrome / 'Default')])
        self.assertEqual(len(bar_links(self.chrome / 'Default')), 4)
        self.assertTrue(list((self.chrome / 'Default').glob('Bookmarks.laptop-setup-bak-*')))  # the old file is kept
        again = self.run_install('--replace')
        self.assertIn('added 0, removed 0, 4 already in place', again.stdout)
        (self.chrome / 'Profile 1/Preferences').write_text(json.dumps({'sync': {'has_setup_completed': True}}))
        refused = self.run_install('--replace')
        self.assertEqual(refused.returncode, 1)
        self.assertIn('Chrome Sync is on', refused.stderr)
        self.assertEqual(self.run_install('--replace', '--machine', 'x').returncode, 2)

    def archive_text(self):
        order = 'chrome_bookmarks_bar_order: [Jira, Code, Gone]\n'
        return TEXT.replace('chrome_bookmarks:\n', order + 'chrome_bookmarks:\n').replace(
            '    - {name: Claude, url: "https://claude.ai/new"}\n',
            '    - {name: Claude, url: "https://claude.ai/new"}\n'
            '    - folder: Archive\n      items:\n        - folder: Reference\n          items:\n'
            '            - {name: Ref, url: "https://ref.example/"}\n').replace(
            '  personal:\n',
            '    - folder: Archive\n      items:\n        - {name: Old work, url: "https://old-work.example/"}\n'
            '  personal:\n')

    def bar(self, profile):
        data = json.loads((self.chrome / profile / 'Bookmarks').read_text())
        return [c['name'] for c in data['roots']['bookmark_bar']['children']]

    def test_add_only_puts_new_items_by_bar_order_and_before_an_existing_archive(self):
        self.plain.write_text(self.archive_text())
        self.seal()
        (self.chrome / 'Default/Bookmarks').write_text(json.dumps({'version': 1, 'roots': {
            'bookmark_bar': {'id': '1', 'type': 'folder', 'name': 'Bookmarks bar', 'children': [
                {'id': '10', 'type': 'url', 'name': 'Mine', 'url': 'https://mine.example/'},
                {'id': '11', 'type': 'folder', 'name': 'Code', 'children': []},
                {'id': '12', 'type': 'folder', 'name': 'Archive', 'children': [
                    {'id': '13', 'type': 'url', 'name': 'Kept', 'url': 'https://kept.example/'}]}]},
            'other': {'id': '2', 'type': 'folder', 'name': 'Other bookmarks', 'children': []},
            'synced': {'id': '3', 'type': 'folder', 'name': 'Mobile bookmarks', 'children': []}}}))
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        # Jira is listed before Code: it goes before it; Claude is unlisted: before Archive; nothing existing moves
        self.assertEqual(self.bar('Default'), ['Mine', 'Jira', 'Code', 'Claude', 'Archive'])
        archive = [(p, u) for p, u in bar_links(self.chrome / 'Default') if p[:1] == ('Archive',)]
        self.assertEqual(archive, [(('Archive',), 'https://kept.example/'),
                                   (('Archive', 'Reference'), 'https://ref.example/'),
                                   (('Archive',), 'https://old-work.example/')])
        replaced = self.run_install('--replace')
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        self.assertEqual(self.bar('Default'), ['Jira', 'Code', 'Claude', 'Archive'])
        self.assertEqual(self.bar('Profile 1'), ['Code', 'Claude', 'Bank', 'Archive'])  # Jira and Gone skipped

    def test_replace_rewrites_an_order_change_alone_and_moves_archive_last(self):
        self.plain.write_text(self.archive_text())
        self.seal()
        self.assertEqual(self.run_install('--replace').returncode, 0)
        self.assertEqual(self.bar('Default'), ['Jira', 'Code', 'Claude', 'Archive'])
        path = self.chrome / 'Default/Bookmarks'
        data = json.loads(path.read_text())
        children = data['roots']['bookmark_bar']['children']
        children.insert(0, children.pop())  # the same links, Archive first
        path.write_text(json.dumps(data))
        result = self.run_install('--replace')
        self.assertIn('added 0, removed 0, 6 already in place (reordered)', result.stdout, result.stderr)
        self.assertEqual(self.bar('Default'), ['Jira', 'Code', 'Claude', 'Archive'])
        self.plain.write_text(self.archive_text().replace('[Jira, Code, Gone]', '[Code, Jira]'))
        self.seal()
        self.assertIn('would reorder', self.run_install('--replace', '--check').stdout)
        result = self.run_install('--replace')
        self.assertIn('(reordered)', result.stdout, result.stderr)
        self.assertEqual(self.bar('Default'), ['Code', 'Jira', 'Claude', 'Archive'])
        before = path.read_text()
        again = self.run_install('--replace')
        self.assertIn('added 0, removed 0, 6 already in place; the profile', again.stdout, again.stderr)
        self.assertEqual(path.read_text(), before)

    @unittest.skipUnless(shutil.which('google-chrome') or shutil.which('google-chrome-stable'), 'google-chrome not installed')
    def test_a_replace_survives_chromes_encrypted_copy(self):
        """Chrome loads EncryptedBookmarks2 in place of an edited Bookmarks and writes it back over it, at the stage a
        server field trial (EncryptBookmarks, seen on Chrome 157 on Linux) sets; the flag forces that stage here."""
        self.seal()
        home = self.root / 'home'
        env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
                   XDG_CACHE_HOME=str(home / '.cache'), XDG_DATA_HOME=str(home / '.local/share'))
        real = self.root / 'real'
        chrome = [shutil.which('google-chrome') or shutil.which('google-chrome-stable'), f'--user-data-dir={real}',
                  '--headless', '--no-first-run', '--disable-gpu', '--password-store=basic', '--use-mock-keychain',
                  '--enable-features=EncryptBookmarks:stage/write_both_read_prefer_encrypted',
                  '--dump-dom', 'data:text/html,<p>x</p>']
        subprocess.run(chrome, env=env, capture_output=True, timeout=120)
        (real / 'Default/Bookmarks').write_text(json.dumps({'version': 1, 'roots': {
            'bookmark_bar': {'id': '1', 'type': 'folder', 'name': 'Bookmarks bar', 'children': [
                {'id': '10', 'type': 'url', 'name': 'Old', 'url': 'https://old.example/'}]},
            'other': {'id': '2', 'type': 'folder', 'name': 'Other bookmarks', 'children': []},
            'synced': {'id': '3', 'type': 'folder', 'name': 'Mobile bookmarks', 'children': []}}}))
        for _ in range(2):  # Chrome loads the file and saves an encrypted copy
            subprocess.run(chrome, env=env, capture_output=True, timeout=120)
        if not (real / 'Default/EncryptedBookmarks2').exists():
            self.skipTest('this Chrome keeps no encrypted copy of Bookmarks')
        state = json.loads((real / 'Local State').read_text())
        state.setdefault('profile', {}).setdefault('info_cache', {}).setdefault('Default', {})['user_name'] = 'a@redhat.com'
        (real / 'Local State').write_text(json.dumps(state))
        result = subprocess.run([sys.executable, '-I', str(INSTALL), '--recipients', str(self.recipients), '--identity',
                                 str(self.key), '--chrome-dir', str(real), '--store', str(self.store), '--config',
                                 str(self.config), '--replace'], capture_output=True, text=True)
        self.assertIn('matches its set exactly', result.stdout, result.stderr)
        subprocess.run(chrome, env=env, capture_output=True, timeout=120)
        data = json.loads((real / 'Default/Bookmarks').read_text())
        self.assertIn('checksum', data)  # Chrome loaded the edited file and saved it
        links = [u for _, u in bar_links(real / 'Default')]
        self.assertNotIn('https://old.example/', links)
        self.assertIn('https://github.com/o/r', links)
        self.assertTrue((real / 'Default/EncryptedBookmarks2').exists())  # a new copy, made from the edit
        self.assertTrue(list((real / 'Default').glob('EncryptedBookmarks2.laptop-setup-bak-*')))  # kept, not deleted
        # A write Chrome has not loaded yet (no checksum) with an encrypted copy back in place, as after an interrupted
        # run or one by an older installer: a rerun that changes nothing still moves the copy aside.
        data.pop('checksum')
        (real / 'Default/Bookmarks').write_text(json.dumps(data))
        (real / 'Default/EncryptedBookmarks2').write_bytes(b'stale')
        state = json.loads((real / 'Local State').read_text())
        state['profile']['info_cache']['Default']['user_name'] = 'a@redhat.com'
        (real / 'Local State').write_text(json.dumps(state))
        again = subprocess.run([sys.executable, '-I', str(INSTALL), '--recipients', str(self.recipients), '--identity',
                                str(self.key), '--chrome-dir', str(real), '--store', str(self.store), '--config',
                                str(self.config), '--replace'], capture_output=True, text=True)
        self.assertIn('added 0, removed 0', again.stdout, again.stderr)
        self.assertFalse((real / 'Default/EncryptedBookmarks2').exists())

    def test_errors_name_places_never_folder_names_or_url_text(self):
        bad = TEXT.replace('    - folder: Code\n      items:\n        - {name: Repo, url: "https://github.com/o/r"}',
                           '    - folder: Secret Project\n      items:\n        - {name: Repo, url: "https://h.example:99999/"}')
        self.plain.write_text(bad)
        result = self.run_curated('check', str(self.plain))
        self.assertEqual(result.returncode, 1)
        self.assertIn('url does not parse', result.stderr)
        self.assertNotIn('Secret Project', result.stderr)
        self.assertNotIn('99999', result.stderr)

    def test_check_writes_nothing_and_chrome_must_be_closed(self):
        self.seal()
        bookmarks = self.chrome / 'Default/Bookmarks'
        bookmarks.write_text(json.dumps({'version': 1, 'roots': {
            k: {'id': str(i), 'type': 'folder', 'name': k, 'children': []}
            for i, k in enumerate(('bookmark_bar', 'other', 'synced'), 1)}}))
        before = bookmarks.read_bytes()
        for args in (('--check',), ('--check', '--replace')):
            with self.subTest(args=args):
                result = self.run_install(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('would add 4', result.stdout)
                self.assertEqual(bookmarks.read_bytes(), before)
                self.assertFalse(list((self.chrome / 'Default').glob('Bookmarks.laptop-setup-bak-*')))
        (self.chrome / 'SingletonLock').symlink_to(f'{socket.gethostname()}-{os.getpid()}')  # Chrome running
        result = self.run_install()
        self.assertEqual(result.returncode, 2)
        self.assertIn('quit Chrome', result.stdout)
        self.assertEqual(bookmarks.read_bytes(), before)

    def test_curated_mode_refuses_verify_and_extract(self):
        self.seal()
        for args in (('--curated', '--verify-only'), ('--curated', '--extract', str(self.root / 'x'))):
            with self.subTest(args=args):
                result = self.run_install(*args)
                self.assertEqual(result.returncode, 1)
                self.assertIn('--curated installs', result.stderr)
        self.assertFalse((self.root / 'x').exists())

    def test_edit_reopens_the_editor_after_an_invalid_edit(self):
        self.seal()
        editor = self.root / 'twice.sh'  # first an invalid link, then a valid one in its place
        editor.write_text('#!/bin/sh\nsleep 2.1\nif [ -f "$0.done" ]; then sed -i.bak "s|javascript:x|https://fixed.example/|" "$1"; '
                          'rm -f "$1.bak"; else echo "    - {name: Bad, url: \\"javascript:x\\"}" >> "$1"; touch "$0.done"; fi\n')
        editor.chmod(0o755)
        result = subprocess.run([sys.executable, '-I', str(CURATED), 'edit', '--identity', str(self.key), '--recipients',
                                 str(self.recipients), '--store', str(self.store)], input='y\n', capture_output=True,
                                text=True, env=dict(os.environ, VISUAL=str(editor)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('url must be http', result.stderr)
        self.assertIn('sealed: shared 2, work 2, personal 2', result.stdout)

    def test_the_backup_name_curated_is_reserved(self):
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/chrome-bookmarks-backup.py'), '--machine',
                                 'curated', '--chrome-dir', str(self.chrome), '--recipients', str(self.recipients),
                                 '--out', str(self.store / 'curated.tar.age')], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('reserved', result.stderr)

    def test_profiles_get_sets_by_machine_kind_or_by_name(self):
        self.seal()
        state = self.chrome / 'Local State'
        state.write_text(json.dumps({'profile': {'info_cache': {
            'Default': {'user_name': 'me@redhat.com', 'name': 'Work'},
            'Profile 1': {'user_name': 'me@gmail.com', 'name': 'Daniel'}}}}))
        self.config.write_text('profile: work\n')  # work machine: the personal profile gets work too
        out = self.run_install('--check').stdout
        self.assertIn('work (curated: shared + work): profile Default: would add 4', out)
        self.assertIn('personal (curated: shared + work + personal): profile Profile 1: would add 5', out)
        self.config.write_text('profile: work\nchrome_bookmarks_profiles:\n  Daniel: [shared, personal]\n  work: []\n')
        out = self.run_install('--check').stdout
        self.assertIn('Daniel (curated: shared + personal): profile Profile 1: would add 3', out)
        self.assertNotIn('Default', out)  # [] skips the work profile
        self.config.write_text('profile: work\nchrome_bookmarks_profiles:\n  Daniel: [shared, personal]\n  Work: [shared, work]\n')
        out = self.run_install('--check').stdout
        self.assertNotIn('skipped', out)  # both kinds are signed in, filled by name: nothing to note
        (self.chrome / 'Profile 2').mkdir()  # a second redhat.com profile: which one is meant?
        state.write_text(json.dumps({'profile': {'info_cache': {
            'Default': {'user_name': 'me@redhat.com', 'name': 'Work'},
            'Profile 2': {'user_name': 'me@redhat.com', 'name': 'Old work'}}}}))
        self.config.write_text('profile: work\n')
        result = self.run_install('--check')
        self.assertEqual(result.returncode, 1)
        self.assertIn('2 Chrome profiles are signed in to redhat.com', result.stderr)
        self.config.write_text('profile: work\nchrome_bookmarks_profiles:\n  work: []\n')  # skips both, no error
        result = self.run_install('--check')
        self.assertEqual(result.returncode, 1)  # nothing left to fill
        self.assertIn('no Chrome profile to fill', result.stderr)
        self.assertNotIn('2 Chrome profiles', result.stderr)
        self.config.write_text("profile: work\nchrome_bookmarks_profiles:\n  'Old work': []\n")
        out = self.run_install('--check').stdout
        self.assertIn('work (curated: shared + work): profile Default: would add 4', out)
        self.assertIn('personal: no Chrome profile signed in to gmail.com', out)  # a note, not a failure
        for bad in ('  Work: [shared, archive]\n', '  Work: shared\n', '  Work: [shared, shared]\n'):
            self.config.write_text('profile: work\nchrome_bookmarks_profiles:\n' + bad)
            result = self.run_install('--check')
            self.assertEqual(result.returncode, 1, bad)
            self.assertIn('chrome_bookmarks_profiles maps', result.stderr)
        self.config.write_text('profile: work\nchrome_bookmarks_profiles:\n  Nobody: [shared]\n')
        self.assertIn('0 Chrome profiles are named', self.run_install('--check').stderr)

    def test_machine_names_the_raw_backup_even_with_curated_sets(self):
        self.seal()
        (self.chrome / 'Default/Bookmarks').write_text(json.dumps({'version': 1, 'roots': {
            'bookmark_bar': {'id': '1', 'type': 'folder', 'name': 'b', 'children': [
                {'id': '9', 'type': 'url', 'name': 'J', 'url': 'https://issues.redhat.com/j'}]},
            'other': {'id': '2', 'type': 'folder', 'name': 'o', 'children': []},
            'synced': {'id': '3', 'type': 'folder', 'name': 's', 'children': []}}}))
        backup = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/chrome-bookmarks-backup.py'), '--machine',
                                 'old', '--chrome-dir', str(self.chrome), '--recipients', str(self.recipients), '--out',
                                 str(self.store / 'old.tar.age'), '--allow-running'], capture_output=True, text=True)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        for args in (('--machine', 'old'), ('--archive', str(self.store / 'old.tar.age'))):
            with self.subTest(args=args):
                result = self.run_install('--check', *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn('curated', result.stdout)
                self.assertIn('work: profile Default: would add 0, 1 already in place', result.stdout)

    def test_opening_rechecks_recipients_and_needs_the_counts_file(self):
        self.seal()
        extra = self.root / 'key3.txt'
        self.recipients.write_text(self.recipients.read_text() + keypair(extra) + '\n')
        result = self.run_curated('verify', '--identity', str(self.key))
        self.assertEqual(result.returncode, 1)
        self.assertIn('recipient stanzas', result.stdout)
        self.recipients.write_text('\n'.join(self.recipients.read_text().splitlines()[:3]) + '\n')
        (self.store / 'curated.counts.json').unlink()
        result = self.run_curated('verify', '--identity', str(self.key))
        self.assertEqual(result.returncode, 1)
        self.assertIn('does not match the SHA-256', result.stdout)

    def test_plaintext_is_private_whatever_the_umask(self):
        self.seal()
        editor = self.root / 'mode.sh'
        editor.write_text(f'#!/bin/sh\nstat -f %Lp "$1" 2>/dev/null > {self.root}/mode || stat -c %a "$1" > {self.root}/mode\n'
                          f'stat -f %Lp "$(dirname "$1")" 2>/dev/null > {self.root}/dirmode || stat -c %a "$(dirname "$1")" > '
                          f'{self.root}/dirmode\nsleep 2.1\n')
        editor.chmod(0o755)
        result = subprocess.run(['/bin/sh', '-c', 'umask 022; exec "$@"', 'sh', sys.executable, '-I', str(CURATED), 'edit',
                                 '--identity', str(self.key), '--recipients', str(self.recipients), '--store',
                                 str(self.store)], capture_output=True, text=True, env=dict(os.environ, VISUAL=str(editor)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'mode').read_text().strip(), '600')
        self.assertEqual((self.root / 'dirmode').read_text().strip(), '700')
        out = self.root / 'umask.yml'
        subprocess.run(['/bin/sh', '-c', 'umask 022; exec "$@"', 'sh', sys.executable, '-I', str(CURATED), 'decrypt',
                        '--identity', str(self.key), '--recipients', str(self.recipients), '--store', str(self.store),
                        '--out', str(out)], check=True, capture_output=True)
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)

    def test_curated_mode_refuses_a_named_archive(self):
        result = self.run_install('--curated', '--machine', 'old-laptop')
        self.assertEqual(result.returncode, 2)
        self.assertIn('leave out --machine', result.stderr)

    def test_gitignore_keeps_the_ciphertext_and_drops_the_plaintext(self):
        def ignored(path):
            return subprocess.run(['git', '-C', str(ROOT), 'check-ignore', '-q', '--no-index', path]).returncode == 0
        self.assertFalse(ignored('chrome-bookmarks/curated.yml.age'))
        self.assertTrue(ignored('curated.yml'))
        self.assertTrue(ignored('chrome-bookmarks/curated.yml'))
        self.assertTrue(ignored('scripts/curated.yml'))



class ArchiveOrderTests(unittest.TestCase):
    """The bar layout: chrome_bookmarks_bar_order first, the rest after, a top-level Archive folder last."""
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('chrome_bookmarks_curated', CURATED)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def names(self, items):
        return [i.get('folder', i.get('name')) for i in items]

    def test_archive_from_shared_and_work_merges_into_one_folder_last_with_shared_first(self):
        sets = self.mod.Sets(shared=[{'folder': 'Archive', 'items': [{'name': 'S', 'url': 'https://s.example/'}]},
                                     {'name': 'A', 'url': 'https://a.example/'}],
                             work=[{'folder': 'Code', 'items': [{'folder': 'Archive', 'items': []}]},
                                   {'folder': 'Archive', 'items': [{'name': 'W', 'url': 'https://w.example/'}]},
                                   {'name': 'B', 'url': 'https://b.example/'}])
        out = self.mod.for_sets(sets, ['shared', 'work'])
        self.assertEqual(self.names(out), ['A', 'Code', 'B', 'Archive'])
        self.assertEqual(self.names(out[-1]['items']), ['S', 'W'])
        self.assertEqual(self.names(out[1]['items']), ['Archive'])  # a nested Archive is not moved

    def test_without_archive_or_order_the_merge_order_is_kept(self):
        items = [{'name': n, 'url': f'https://{n}.example/'} for n in 'cab'] + [{'folder': 'Z', 'items': []}]
        self.assertEqual(self.names(self.mod.arrange(items)), ['c', 'a', 'b', 'Z'])

    def test_bar_order_comes_first_skipping_absent_names(self):
        items = [{'folder': 'Archive', 'items': []}, {'name': 'x', 'url': 'https://x.example/'},
                 {'folder': 'Code', 'items': []}, {'folder': 'AI', 'items': []}]
        self.assertEqual(self.names(self.mod.arrange(items, ('Money', 'AI', 'Code'))), ['AI', 'Code', 'x', 'Archive'])

    def test_bar_order_is_validated(self):
        base = 'chrome_bookmarks:\n  shared:\n    - {name: A, url: "https://a.example/"}\n'
        self.assertEqual(self.mod.parse(base, 't').bar_order, ())
        self.assertEqual(self.mod.parse('chrome_bookmarks_bar_order: [A, Code]\n' + base, 't').bar_order, ('A', 'Code'))
        for bad in ('A', '[A, A]', '[A, ""]', '[A, Archive]', '[1]', '{A: 1}'):
            with self.subTest(bad):
                with self.assertRaisesRegex(self.mod.Failure, 'chrome_bookmarks_bar_order is a list'):
                    self.mod.parse(f'chrome_bookmarks_bar_order: {bad}\n' + base, 't')

    def test_add_only_merge_inserts_by_order_and_before_archive_and_moves_nothing(self):
        bar = {'children': [{'id': '1', 'name': 'Mine', 'type': 'url', 'url': 'https://mine.example/'},
                            {'id': '2', 'name': 'Code', 'type': 'folder', 'children': []},
                            {'id': '3', 'name': 'Archive', 'type': 'folder', 'children': []}]}
        items = [{'folder': 'AI', 'items': []}, {'name': 'New', 'url': 'https://new.example/'},
                 {'folder': 'Archive', 'items': [{'folder': 'Archive', 'items': []}]}]
        counts = {'added': 0, 'present': 0}
        self.mod.install.merge(items, bar, iter(range(10, 99)), counts, '0', bar_order=('AI', 'Code'))
        self.assertEqual([c['name'] for c in bar['children']], ['Mine', 'AI', 'Code', 'New', 'Archive'])
        self.assertEqual([c['name'] for c in bar['children'][-1]['children']], ['Archive'])  # nested: inside
        plain = {'children': [{'id': '1', 'name': 'Mine', 'type': 'url', 'url': 'https://mine.example/'}]}
        self.mod.install.merge(items[:2], plain, iter(range(10, 99)), counts, '0', bar_order=())
        self.assertEqual([c['name'] for c in plain['children']], ['Mine', 'AI', 'New'])


class StoreTests(unittest.TestCase):
    def test_every_tracked_store_file_is_ciphertext_recipients_or_counts(self):
        """The repository is public: chrome-bookmarks/ holds no plaintext bookmarks."""
        files = subprocess.run(['git', '-C', str(ROOT), 'ls-files', 'chrome-bookmarks'], capture_output=True, text=True,
                               check=True).stdout.split()
        self.assertIn('chrome-bookmarks/recipients', files)
        for name in files:
            with self.subTest(name):
                data = (ROOT / name).read_bytes()
                if name.endswith('.age'):
                    self.assertTrue(data.startswith(b'age-encryption.org/v1\n'))
                elif name.endswith('.counts.json'):
                    self.assertNotIn('url', json.loads(data))
                else:
                    self.assertEqual(name, 'chrome-bookmarks/recipients')

if __name__ == '__main__':
    unittest.main()
