#!/usr/bin/env python3
"""todo-here: the per-machine list of what only the owner can do, safe to write from any account."""
import importlib.util
import json
import os
import pwd
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/todo-here.py'
UID = os.geteuid()

_spec = importlib.util.spec_from_file_location('todo_here', SCRIPT)
todo_here = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(todo_here)


class TodoHereTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.spool = self.base / 'spool'
        self.spool.mkdir()
        os.chmod(self.spool, 0o1777)
        self.env = {'PATH': os.environ['PATH'], 'TODO_HERE_DIR': str(self.spool)}

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self, *args, env=None):
        return subprocess.run(['python3', '-I', str(SCRIPT), *args], env=env or self.env, capture_output=True,
                              text=True, timeout=30)

    def add(self, ident='restore-slot', *extra):
        return self.run_it('add', ident, '--needs', 'YubiKey touch', '--what', 'Restore the backup slot', *extra)

    def listed(self):
        out = self.run_it('list', '--json')
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def write_item(self, name, **over):
        data = {'id': 'x', 'needs': ['reboot'], 'what': 'w', 'command': '', 'why': '', 'by': '',
                'added': '2026-01-01T00:00:00Z', 'host': 'h'}
        data.update(over)
        path = self.spool / name
        path.write_text(json.dumps(data))
        return path

    # add, replace, list, done
    def test_add_list_done_round_trip(self):
        out = self.add('restore-slot', '--command', 'make setup-yubikeys', '--why', 'Slot 2 is empty', '--by', 'health')
        self.assertEqual(out.returncode, 0, out.stderr)
        path = self.spool / f'{UID}-restore-slot.json'
        self.assertTrue(path.is_file())
        self.assertEqual(oct(path.stat().st_mode & 0o777), '0o644')
        self.assertEqual([p.name for p in self.spool.iterdir()], [path.name])  # no temp file left
        data = self.listed()
        self.assertEqual(data['ignored'], 0)
        item = data['items'][0]
        self.assertEqual((item['id'], item['needs'], item['what'], item['command'], item['why'], item['by']),
                         ('restore-slot', ['YubiKey touch'], 'Restore the backup slot', 'make setup-yubikeys',
                          'Slot 2 is empty', 'health'))
        self.assertEqual(item['account'], pwd.getpwuid(UID).pw_name)
        self.assertEqual(item['uid'], UID)
        for key in ('added', 'host', 'age', 'file'):
            self.assertIn(key, item)
        text = self.run_it('list').stdout
        self.assertIn('restore-slot  [YubiKey touch]  Restore the backup slot', text)
        self.assertIn('run: make setup-yubikeys', text)
        self.assertEqual(self.run_it('done', 'restore-slot').returncode, 0)
        self.assertFalse(path.exists())
        self.assertEqual(self.listed()['items'], [])
        self.assertEqual(self.run_it('list').stdout, '')

    def test_readd_replaces(self):
        self.add('one')
        self.run_it('add', 'one', '--needs', 'reboot,in person', '--what', 'Changed')
        items = self.listed()['items']
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]['what'], items[0]['needs']), ('Changed', ['reboot', 'in person']))

    def test_needs_repeatable_and_deduplicated(self):
        self.run_it('add', 'multi', '--needs', 'reboot', '--needs', 'root password,reboot', '--what', 'w')
        self.assertEqual(self.listed()['items'][0]['needs'], ['reboot', 'root password'])

    def test_clear_alias_and_missing_item_is_ok(self):
        self.add('gone')
        self.assertEqual(self.run_it('clear', 'gone').returncode, 0)
        out = self.run_it('done', 'gone')
        self.assertEqual(out.returncode, 0)
        self.assertIn('nothing to clear', out.stdout)

    def test_oldest_first_and_mine(self):
        self.write_item(f'{UID}-new.json', id='new', added='2026-02-01T00:00:00Z')
        self.write_item(f'{UID}-old.json', id='old', added='2026-01-01T00:00:00Z')
        self.assertEqual([i['id'] for i in self.listed()['items']], ['old', 'new'])
        out = self.run_it('list', '--mine', '--json')
        self.assertEqual(len(json.loads(out.stdout)['items']), 2)

    def test_path_and_help(self):
        self.assertEqual(self.run_it('path').stdout.strip(), str(self.spool))
        out = self.run_it('--help')
        self.assertEqual(out.returncode, 0)
        for word in ('Example', 'root password', 'YubiKey touch', 'Exit codes'):
            self.assertIn(word, out.stdout)

    def test_no_command_and_unknown_option_exit_one(self):
        self.assertEqual(self.run_it().returncode, 1)
        self.assertEqual(self.run_it('add', 'x', '--bogus').returncode, 1)
        self.assertEqual(self.run_it('add', 'x', '--what', 'w').returncode, 1)  # --needs missing

    # limits and validation
    def test_per_uid_limit_blocks_new_ids_but_not_replacement(self):
        for i in range(20):
            self.assertEqual(self.add(f'item-{i}').returncode, 0)
        out = self.add('item-20')
        self.assertEqual(out.returncode, 1)
        self.assertIn('20 items', out.stderr)
        self.assertEqual(self.add('item-3').returncode, 0)
        self.assertEqual(len(self.listed()['items']), 20)

    def test_rejected_inputs(self):
        cases = {
            'upper-case id': ('Bad', 'YubiKey touch', 'w', 'what'),
            'long id': ('a' * 49, 'YubiKey touch', 'w', 'what'),
            'leading dash id': ('-a', 'YubiKey touch', 'w', 'what'),
            'bad needs': ('ok', 'sudo', 'w', 'what'),
            'newline': ('ok', 'reboot', 'a\nb', 'what'),
            'tab': ('ok', 'reboot', 'a\tb', 'what'),
            'escape': ('ok', 'reboot', 'a\x1b[31mb', 'what'),
            'bidi override': ('ok', 'reboot', 'a‮b', 'what'),
            'bidi isolate': ('ok', 'reboot', 'a⁦b', 'what'),
            'zero width': ('ok', 'reboot', 'a​b', 'what'),
            'bom': ('ok', 'reboot', 'a﻿b', 'what'),
            'empty what': ('ok', 'reboot', '  ', 'what'),
            'long what': ('ok', 'reboot', 'x' * 201, 'what'),
            'long command': ('ok', 'reboot', 'w', 'command', 'x' * 401),
            'long why': ('ok', 'reboot', 'w', 'why', 'x' * 401),
            'long by': ('ok', 'reboot', 'w', 'by', 'x' * 61),
            'github token': ('ok', 'reboot', 'use ghp_' + 'a' * 36, 'what'),
            'sk key': ('ok', 'reboot', 'w', 'command', 'export K=sk-' + 'a' * 30),
            'base64 run': ('ok', 'reboot', 'w', 'why', 'key ' + 'Ab3' * 15),
            'private key': ('ok', 'reboot', 'w', 'why', '-----BEGIN OPENSSH PRIVATE KEY-----'),
        }
        for label, case in cases.items():
            with self.subTest(label):
                ident, needs, what, field, *value = case
                args = ['add', ident, '--needs', needs, '--what', what if field == 'what' else 'w']
                if field != 'what':
                    args += ['--' + field, value[0]]
                out = self.run_it(*args)
                self.assertEqual(out.returncode, 1, out.stderr)
                self.assertEqual(list(self.spool.iterdir()), [])

    def test_legitimate_text_is_not_mistaken_for_a_secret(self):
        sha = 'a' * 40
        out = self.run_it('add', 'ok', '--needs', 'in person', '--what', 'Check commit ' + sha, '--command',
                          'ssh-keygen -t ed25519-sk; sk-ssh-ed25519@openssh.com /Users/someone/laptop-setup/scripts/x',
                          '--why', 'Unicode is fine: éè — ok')
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_file_size_limit(self):
        # 4-byte characters: 200 + 400 + 400 characters cannot fit in 4 KiB
        out = self.run_it('add', 'big', '--needs', 'reboot', '--what', '\U0001F600' * 200, '--command', '\U0001F600' * 400,
                          '--why', '\U0001F600' * 400)
        self.assertEqual(out.returncode, 1)
        self.assertIn('4096', out.stderr)

    # safety of the spool and of what is read
    def test_account_comes_from_file_owner_not_json(self):
        self.write_item(f'{UID}-x.json', id='x', account='root', uid=0)
        # extra keys make the item invalid rather than trusted
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 1))
        self.write_item(f'{UID}-y.json', id='y')
        self.assertEqual(self.listed()['items'][0]['account'], pwd.getpwuid(UID).pw_name)

    def test_symlink_item_is_ignored(self):
        target = self.base / 'target.json'
        target.write_text(json.dumps({'id': 'link'}))
        os.symlink(target, self.spool / f'{UID}-link.json')
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 1))

    def test_item_named_for_another_uid_is_ignored(self):
        other = UID + 1 if UID != 0 else 1
        self.write_item(f'{other}-forged.json', id='forged')
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 1))
        self.assertIn('ignored 1', self.run_it('list').stderr)

    def test_oversize_file_is_ignored(self):
        self.write_item(f'{UID}-big.json', id='big', what='x' * 5000)
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 1))

    def test_invalid_content_is_ignored(self):
        (self.spool / f'{UID}-junk.json').write_text('not json')
        self.write_item(f'{UID}-esc.json', id='esc', what='red \x1b[31m')
        self.write_item(f'{UID}-bad-needs.json', id='bad-needs', needs=['sudo'])
        self.write_item(f'{UID}-other-id.json', id='someone-else')
        self.write_item(f'{UID}-date.json', id='date', added='yesterday')
        self.write_item('README.json', id='readme')
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 6))

    def test_fifo_entry_does_not_hang(self):
        os.mkfifo(self.spool / f'{UID}-pipe.json')
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 1))

    def test_entry_limit(self):
        for i in range(210):
            (self.spool / f'{UID}-n{i:03d}.json').write_text('{}')
        self.assertEqual(todo_here.load_items(str(self.spool)), ([], 210))

    def test_temp_files_are_not_counted(self):
        (self.spool / '.tmp-abc').write_text('half')
        self.assertEqual(self.listed()['ignored'], 0)

    def test_non_sticky_world_writable_spool_refused(self):
        os.chmod(self.spool, 0o777)
        for args in (('list',), ('add', 'x', '--needs', 'reboot', '--what', 'w')):
            out = self.run_it(*args)
            self.assertEqual(out.returncode, 2, out.stderr)
            self.assertIn('sticky', out.stderr)
        with self.assertRaises(todo_here.SpoolError):
            todo_here.load_items(str(self.spool))

    def test_private_spool_without_sticky_is_accepted(self):
        os.chmod(self.spool, 0o755)
        self.assertEqual(self.add().returncode, 0)

    def test_symlinked_spool_refused(self):
        link = self.base / 'link'
        os.symlink(self.spool, link)
        env = dict(self.env, TODO_HERE_DIR=str(link))
        for args in (('list',), ('add', 'x', '--needs', 'reboot', '--what', 'w'), ('done', 'x')):
            out = self.run_it(*args, env=env)
            self.assertEqual(out.returncode, 2, out.stderr)
            self.assertIn('symlink', out.stderr)

    def test_missing_and_non_directory_spool(self):
        env = dict(self.env, TODO_HERE_DIR=str(self.base / 'none'))
        out = self.run_it('list', env=env)
        self.assertEqual(out.returncode, 2)
        self.assertIn('does not exist', out.stderr)
        self.assertEqual(todo_here.load_items(str(self.base / 'none')), ([], 0))
        plain = self.base / 'plain'
        plain.write_text('x')
        out = self.run_it('list', env=dict(self.env, TODO_HERE_DIR=str(plain)))
        self.assertEqual(out.returncode, 2)
        self.assertIn('not a directory', out.stderr)

    def test_spool_owned_by_an_unexpected_uid(self):
        env = dict(self.env, TODO_HERE_TRUSTED_UID='4242')
        out = self.run_it('list', env=env)
        self.assertEqual(out.returncode, 0)
        self.assertIn('warning', out.stderr)
        out = self.run_it('add', 'x', '--needs', 'reboot', '--what', 'w', env=env)
        self.assertEqual(out.returncode, 2)
        self.assertIn('refusing to add', out.stderr)
        self.assertEqual(list(self.spool.iterdir()), [])

    # done --account
    def test_done_account(self):
        me = pwd.getpwuid(UID).pw_name
        self.add('mine')
        out = self.run_it('done', 'mine', '--account', me)  # the spool's owner (this user) may name an account
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.listed()['items'], [])
        out = self.run_it('done', 'mine', '--account', 'no-such-account-xyz')
        self.assertEqual(out.returncode, 1)

    def test_bad_id_for_done(self):
        self.assertEqual(self.run_it('done', '../etc').returncode, 1)

    # the importable hook
    def test_load_items_import(self):
        self.add('hook', '--by', 'bot')
        items, ignored = todo_here.load_items(str(self.spool))
        self.assertEqual(ignored, 0)
        self.assertEqual(items[0]['id'], 'hook')
        for key in ('id', 'needs', 'what', 'command', 'why', 'by', 'added', 'host', 'account', 'uid'):
            self.assertIn(key, items[0])


if __name__ == '__main__':
    unittest.main()
