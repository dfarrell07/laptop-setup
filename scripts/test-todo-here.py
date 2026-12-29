#!/usr/bin/env python3
"""todo-here: the per-machine list of what only the owner can do, safe to write from any account."""
import argparse
import ast
import contextlib
import importlib.util
import io
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import types
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / 'roles/claude/tasks/todo_here.yml'
SCRIPT = ROOT / 'roles/claude/files/todo-here.py'
ANSIBLE = Path(sys.executable).parent / 'ansible-playbook'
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
        return subprocess.run([sys.executable, '-I', str(SCRIPT), *args], env=env or self.env, capture_output=True,
                              text=True, timeout=30)

    def add(self, ident='restore-slot', *extra):
        return self.run_it('add', ident, '--needs', 'YubiKey touch', '--what', 'Restore the backup slot', *extra)

    def listed(self):
        out = self.run_it('list', '--json')
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    @staticmethod
    def valid(**over):
        data = {'id': 'x', 'needs': ['reboot'], 'what': 'w', 'command': '', 'why': '', 'by': '',
                'added': '2026-01-01T00:00:00Z', 'host': 'h'}
        data.update(over)
        return data

    def sub(self, uid=UID):
        """The account's subdirectory of the spool, created 0755 if missing."""
        path = self.spool / str(uid)
        if not path.exists():
            path.mkdir()
            os.chmod(path, 0o755)
        return path

    def read_order(self):
        """What the program reads from this account's `.order`: (change time, IDs) or None."""
        dfd = os.open(self.sub(), os.O_RDONLY | os.O_DIRECTORY)
        try:
            return todo_here.read_order(dfd, UID)
        finally:
            os.close(dfd)

    def write_item(self, name, **over):
        data = self.valid(**over)
        if '/' in name:
            self.sub(name.split('/')[0])
        path = self.spool / name
        path.write_text(json.dumps(data))
        return path

    # add, replace, list, done
    def test_add_list_done_round_trip(self):
        out = self.add('restore-slot', '--command', 'make setup-yubikeys', '--why', 'Slot 2 is empty', '--by', 'health')
        self.assertEqual(out.returncode, 0, out.stderr)
        path = self.sub() / f'restore-slot.json'
        self.assertTrue(path.is_file())
        self.assertEqual(oct(path.stat().st_mode & 0o777), '0o644')
        self.assertEqual([p.name for p in self.spool.iterdir()], [str(UID)])
        self.assertEqual(oct(path.parent.stat().st_mode & 0o777), '0o755')
        self.assertEqual([p.name for p in path.parent.iterdir() if p.name != '.lock'], [path.name])  # no temp file left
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

    def test_readd_keeps_the_place_and_the_first_added_time(self):
        self.write_item(f'{UID}/first.json', id='first', added='2026-01-01T00:00:00Z')
        self.write_item(f'{UID}/second.json', id='second', added='2026-02-01T00:00:00Z')
        out = self.run_it('add', 'first', '--needs', 'reboot', '--what', 'Changed')
        self.assertEqual(out.returncode, 0, out.stderr)
        items = self.listed()['items']
        self.assertEqual([(i['id'], i['added'], i['what']) for i in items],
                         [('first', '2026-01-01T00:00:00Z', 'Changed'), ('second', '2026-02-01T00:00:00Z', 'w')])
        # an item that cannot be read as an item of this account does not lend its time
        (self.sub() / 'junk.json').write_text('not json')
        self.assertEqual(self.run_it('add', 'junk', '--needs', 'reboot', '--what', 'New').returncode, 0)
        added = {i['id']: i['added'] for i in self.listed()['items']}
        self.assertNotEqual(added['junk'], '2026-01-01T00:00:00Z')
        self.assertGreater(added['junk'], '2026-02-01T00:00:00Z')

    def test_order_sets_the_order_of_the_whole_list(self):
        for n, ident in enumerate(('a', 'b', 'c', 'd')):
            self.write_item(f'{UID}/{ident}.json', id=ident, added=f'2026-01-0{n + 1}T00:00:00Z')
        out = self.run_it('order', 'c', 'a')
        self.assertEqual((out.returncode, out.stderr), (0, ''))
        listed = self.listed()
        self.assertEqual([i['id'] for i in listed['items']], ['c', 'a', 'b', 'd'])  # the rest keep their oldest-first place
        self.assertEqual(listed['ignored'], 0)
        self.assertEqual(self.run_it('add', 'a', '--needs', 'reboot', '--what', 'Again').returncode, 0)  # an edit keeps the order
        self.assertEqual([i['id'] for i in self.listed()['items']], ['c', 'a', 'b', 'd'])
        self.assertEqual(self.run_it('done', 'c').returncode, 0)
        self.assertEqual([i['id'] for i in self.listed()['items']], ['a', 'b', 'd'])
        out = self.run_it('order', 'd', 'gone', 'b')  # an ID with no item is said, not an error: it may have just been cleared
        self.assertEqual(out.returncode, 0)
        self.assertIn('gone', out.stderr)
        self.assertEqual([i['id'] for i in self.listed()['items']], ['d', 'b', 'a'])

    def test_order_refuses_bad_input_and_a_bad_order_file_is_ignored(self):
        self.write_item(f'{UID}/a.json', id='a', added='2026-01-01T00:00:00Z')
        self.write_item(f'{UID}/b.json', id='b', added='2026-01-02T00:00:00Z')
        for args in ((), ('a', 'a'), ('Bad Id',), ('a', '')):
            with self.subTest(args=args):
                self.assertEqual(self.run_it('order', *args).returncode, 1)
        self.assertFalse((self.sub() / '.order').exists())
        big = ''.join(f'id{n:05d}\n' for n in range(todo_here.ORDER_MAX // 8 + 2))  # distinct, valid, and over the cap
        self.assertGreater(len(big), todo_here.ORDER_MAX)
        for junk in ('b\na\nnot a slug!\n', 'b\na\nb\n', big, '', '\n', 'b\x00a\n'):  # junk, a repeat, too big, empty
            with self.subTest(junk=junk[:12]):
                (self.sub() / '.order').write_text(junk)
                listed = self.listed()
                self.assertEqual(([i['id'] for i in listed['items']], listed['ignored']), (['a', 'b'], 0))
                self.assertIsNone(self.read_order())  # with one account, a wrongly accepted file would not show in the list
        (self.sub() / '.order').write_text(big)  # a file that grew after its size was read is refused by the length read
        real = os.fstat
        def small(fd):
            st = real(fd)
            return types.SimpleNamespace(st_mode=st.st_mode, st_uid=st.st_uid, st_size=0, st_ctime_ns=st.st_ctime_ns)
        with mock.patch.object(os, 'fstat', small):
            self.assertIsNone(self.read_order())
        (self.sub() / '.order').unlink()
        (self.sub() / '.order').symlink_to(self.base / 'elsewhere')
        (self.base / 'elsewhere').write_text('b\na\n')
        self.assertEqual([i['id'] for i in self.listed()['items']], ['a', 'b'])

    def test_the_order_is_dated_by_its_change_time_which_no_one_can_set(self):
        self.write_item(f'{UID}/a.json', id='a')
        self.assertEqual(self.run_it('order', 'a').returncode, 0)
        path = self.sub() / '.order'
        future = 4102444800  # 2100-01-01: the owner of the file may set its modification time to this
        os.utime(path, (future, future))
        self.assertEqual(path.stat().st_mtime, future)
        changed, ids = self.read_order()
        self.assertEqual((ids, changed), (['a'], path.stat().st_ctime_ns))
        self.assertLess(changed, future * 10 ** 9)

    def test_needs_repeatable_and_deduplicated(self):
        self.run_it('add', 'multi', '--needs', 'reboot', '--needs', 'root password,reboot', '--what', 'w')
        self.assertEqual(self.listed()['items'][0]['needs'], ['reboot', 'root password'])

    def test_a_missing_item_is_ok(self):
        self.add('gone')
        self.assertEqual(self.run_it('done', 'gone').returncode, 0)
        out = self.run_it('done', 'gone')
        self.assertEqual(out.returncode, 0)
        self.assertIn('nothing to clear', out.stdout)

    def test_done_logs_who_cleared(self):
        env = dict(self.env, AGENT_START_SESSION='my-session', CLAUDE_CODE_SESSION_ID='365945dd-7770-4781-9e6e')
        self.add('logged', '--by', 'health')
        self.assertEqual(self.run_it('done', 'logged', env=env).returncode, 0)
        log = self.sub() / '.done-log'
        self.assertEqual(oct(log.stat().st_mode & 0o777), '0o644')
        self.assertRegex(log.read_text(), r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ cleared logged by="health" '
                                          r'agent=my-session session=365945dd\n\Z')
        out = self.run_it('list', '--json')  # the log is neither an item nor an ignored entry, and draws no warning
        self.assertEqual((json.loads(out.stdout)['items'], json.loads(out.stdout)['ignored'], out.stderr), ([], 0, ''))
        self.add('second')
        self.assertEqual(self.run_it('done', 'second').returncode, 0)  # no session variables
        self.assertTrue(log.read_text().endswith(' cleared second by="" caller=unknown\n'))
        self.assertEqual(self.run_it('done', 'second').returncode, 0)  # a missing item adds no line
        self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_done_log_keeps_a_label_on_one_ascii_line(self):
        self.add('uni', '--by', 'Zoë')
        self.run_it('done', 'uni')
        self.assertIn(' cleared uni by="Zo\\u00eb" ', (self.sub() / '.done-log').read_text())

    def test_done_log_rotates_and_never_blocks_done(self):
        log = self.sub() / '.done-log'
        log.write_text('x' * (todo_here.DONE_LOG_MAX + 1))
        self.add('big')
        self.assertEqual(self.run_it('done', 'big').returncode, 0)
        self.assertEqual(len(log.read_text().splitlines()), 1)
        self.assertEqual((self.sub() / '.done-log.1').stat().st_size, todo_here.DONE_LOG_MAX + 1)
        log.unlink()
        os.mkfifo(log)  # a FIFO would block the write: done must still return at once
        self.add('piped')
        self.assertEqual(self.run_it('done', 'piped').returncode, 0)
        log.unlink()
        log.symlink_to(self.base / 'elsewhere')  # O_NOFOLLOW refuses it; done still clears the item
        self.add('linked')
        self.assertEqual(self.run_it('done', 'linked').returncode, 0)
        self.assertFalse((self.sub() / 'linked.json').exists())
        self.assertFalse((self.base / 'elsewhere').exists())

    def test_oldest_first_and_mine(self):
        self.write_item(f'{UID}/new.json', id='new', added='2026-02-01T00:00:00Z')
        self.write_item(f'{UID}/old.json', id='old', added='2026-01-01T00:00:00Z')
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
        for i in range(100):
            self.assertEqual(self.add(f'item-{i}').returncode, 0)
        out = self.add('item-100')
        self.assertEqual(out.returncode, 1)
        self.assertIn('100 items', out.stderr)
        self.assertEqual(self.add('item-3').returncode, 0)
        self.assertEqual(len(self.listed()['items']), 100)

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
            'long why': ('ok', 'reboot', 'w', 'why', 'x' * 1601),
            'long by': ('ok', 'reboot', 'w', 'by', 'x' * 61),
            'github token': ('ok', 'reboot', 'use ghp_' + 'a' * 36, 'what'),
            'sk key': ('ok', 'reboot', 'w', 'command', 'export K=sk-' + 'a' * 30),
            'base64 run': ('ok', 'reboot', 'w', 'why', 'key ' + 'Ab3' * 15),
            'private key': ('ok', 'reboot', 'w', 'why', '-----BEGIN OPENSSH PRIVATE KEY-----'),
            'gitlab token': ('ok', 'reboot', 'w', 'why', 'glpat-' + 'a' * 20),
            'google key': ('ok', 'reboot', 'w', 'why', 'AIza' + 'a' * 35),
            'aws session key': ('ok', 'reboot', 'w', 'why', 'ASIA' + 'A' * 16),
            'jwt': ('ok', 'reboot', 'w', 'why', 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln'),
            'dashed run': ('ok', 'reboot', 'w', 'why', 'key ' + 'Ab3-' * 12),
            'underscored run': ('ok', 'reboot', 'w', 'why', 'key ' + 'Ab3_' * 12),
            'hangul filler': ('ok', 'reboot', 'aㅤb', 'what'),
            'halfwidth hangul filler': ('ok', 'reboot', 'aﾠb', 'what'),
            'hangul choseong filler': ('ok', 'reboot', 'aᅟb', 'what'),
            'hangul jungseong filler': ('ok', 'reboot', 'aᅠb', 'what'),
            'braille blank': ('ok', 'reboot', 'a⠀b', 'what'),
            'no-break space': ('ok', 'reboot', 'a b', 'what'),
            'zalgo marks': ('ok', 'reboot', 'x\u0301\u0302\u0303b', 'what'),
            'zero-width joiner': ('ok', 'reboot', 'a\u200db', 'what'),
            'private use': ('ok', 'reboot', 'ab', 'what'),
            'tag character': ('ok', 'reboot', 'a\U000e0041b', 'what'),
            'unassigned': ('ok', 'reboot', 'a͸b', 'what'),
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

    def test_text_allowlist(self):
        for text in ('plain words', 'éè — ok', 'emoji \U0001F600', '日本語 テキスト', 'x=1; y->2 (z) $HOME ~/a.b'):
            self.assertIsNone(todo_here.text_problem('what', text), text)
        for text in ('a\ud800b', 'a\udcffb', 'a\u3164b', 'a\u2800b', 'a\u00a0b', 'a\tb', 'a\x7fb', 'a\x85b',
                     'a\u2028b', 'a\u200bb', 'a\u202eb', 'a\ue000b', 'a\u0378b', 'a\ufffeb'):
            self.assertIsNotNone(todo_here.text_problem('what', text), repr(text))

    def test_normal_text_with_marks_is_accepted(self):
        for text in ('caf\u00e9', '\u2764\ufe0f heart', '\u0928\u092e\u0938\u094d\u0924\u0947',
                     '\u0939\u093f\u0928\u094d\u0926\u0940', 'x\u0301\u0302 two marks', '\U0001F44D\U0001F3FD thumbs'):
            self.assertEqual(unicodedata.normalize('NFC', text), text, text)
            self.assertIsNone(todo_here.text_problem('what', text), text)

    def test_marks_and_format_characters_are_refused(self):
        zalgo = 'x' + '\u0301\u0302\u0303' + 'b'
        for text in (zalgo, 'a \u0301b', '\u0301a', '\u200dx', 'a\u200db', '\U0001F468\u200d\U0001F469', 'a\u200eb',
                     'a\u2060b', 'a\ufeffb', 'x\u20e3'):
            self.assertIsNotNone(todo_here.text_problem('what', unicodedata.normalize('NFC', text)), repr(text))

    def test_add_normalizes_to_nfc_and_strips_variation_selector(self):
        out = self.run_it('add', 'nfc', '--needs', 'reboot', '--what', 'cafe\u0301 \u2764\ufe0f ok')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.listed()['items'][0]['what'], 'caf\u00e9 \u2764 ok')
        out = self.run_it('add', 'zalgo', '--needs', 'reboot', '--what', 'x\u0301\u0302\u0303b')
        self.assertEqual(out.returncode, 1)
        out = self.run_it('add', 'zwj', '--needs', 'reboot', '--what', '\U0001F468\u200d\U0001F469')
        self.assertEqual(out.returncode, 1)

    def test_item_that_is_not_nfc_is_ignored_on_read(self):
        self.write_item(f'{UID}/nfd.json', id='nfd', what='cafe\u0301')
        self.write_item(f'{UID}/ok.json', id='ok')
        data = self.listed()
        self.assertEqual(([i['id'] for i in data['items']], data['ignored']), (['ok'], 1))

    def test_surrogate_in_argument_is_rejected_on_write(self):
        out = subprocess.run([sys.executable, '-I', str(SCRIPT), 'add', 'ok', '--needs', 'reboot', '--what', b'a\xffb'],
                             env=self.env, capture_output=True, timeout=30)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_surrogate_in_item_is_ignored_and_list_does_not_crash(self):
        # json.dumps escapes a lone surrogate as \ud800; json.loads turns it back into one
        self.write_item(f'{UID}/sur.json', id='sur', what='a\ud800b')
        self.write_item(f'{UID}/sur2.json', id='sur2', by='\udcff')
        self.write_item(f'{UID}/good.json', id='good')
        for args in (('list',), ('list', '--json')):
            out = self.run_it(*args)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn('ignored 2', out.stderr)
        self.assertEqual([i['id'] for i in self.listed()['items']], ['good'])

    def test_printer_never_raises_on_bad_text(self):
        item = self.valid(id='bad', what='a\ud800b é', by='\udcff', command='c', why='y', uid=UID, account='me\ud800',
                          age='1s')
        for as_json in (False, True):
            out = io.TextIOWrapper(io.BytesIO(), encoding='utf-8', errors='strict')
            with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), \
                    mock.patch.object(todo_here, 'load_items', lambda directory, notes=None: ([dict(item)], 0)), \
                    mock.patch.object(sys, 'stdout', out):
                self.assertEqual(todo_here.cmd_list(argparse.Namespace(json=as_json, mine=False)), 0)
            out.flush()
            text = out.buffer.getvalue().decode('utf-8')
            self.assertIn('ud800', text)

    def test_listing_puts_the_account_first_and_collapses_spaces(self):
        self.write_item(f'{UID}/sp.json', id='sp', what='a          b' + ' ' * 20 + 'c', by='bot')
        line = self.run_it('list').stdout.splitlines()[0]
        me = pwd.getpwuid(UID).pw_name
        self.assertTrue(line.startswith(f'{me}: sp  [reboot]  a b c'), line)
        self.assertNotIn('  c', line.replace('  [reboot]  ', ''))
        self.assertIn('bot', line)

    def test_file_size_limit(self):
        # 4-byte characters: 200 + 400 + 1600 characters cannot fit in 8 KiB
        out = self.run_it('add', 'big', '--needs', 'reboot', '--what', '\U0001F600' * 200, '--command', '\U0001F600' * 400,
                          '--why', '\U0001F600' * 1600)
        self.assertEqual(out.returncode, 1)
        self.assertIn('8192', out.stderr)

    def spawn(self, ident, *extra):
        return subprocess.Popen([sys.executable, '-I', str(SCRIPT), 'add', ident, '--needs', 'review', '--what', 'Review it', *extra],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_many_agents_adding_at_once_lose_and_duplicate_nothing(self):
        procs = [self.spawn(f'agent-{i:02d}', '--why', f'reason {i}', '--by', f'session {i}') for i in range(40)]
        readers = [subprocess.Popen([sys.executable, '-I', str(SCRIPT), 'list', '--json'], env=self.env, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True) for _ in range(5)]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
        for reader in readers:  # a reader running beside the writers never fails and never sees a half-written item
            out, err = reader.communicate(timeout=60)
            self.assertEqual(reader.returncode, 0, err)
            data = json.loads(out)
            self.assertEqual(data['ignored'], 0)
            for item in data['items']:
                self.assertEqual(item['why'], 'reason ' + str(int(item['id'].split('-')[1])))
        data = self.listed()
        self.assertEqual(sorted(i['id'] for i in data['items']), [f'agent-{i:02d}' for i in range(40)])
        self.assertEqual(data['ignored'], 0)
        self.assertEqual([p.name for p in self.sub().iterdir() if not p.name.endswith('.json') and p.name != '.lock'], [])

    def test_two_adders_cannot_both_take_the_last_slot(self):
        for i in range(todo_here.MAX_PER_ACCOUNT - 1):
            self.write_item(f'{UID}/fill-{i:03d}.json', id=f'fill-{i:03d}')
        for _round in range(3):
            procs = [self.spawn(f'race-{_round}-{i}') for i in range(6)]
            results = [proc.communicate(timeout=60) + (proc.returncode,) for proc in procs]
            done = sum(1 for r in results if r[2] == 0)
            self.assertEqual(done, 1 if _round == 0 else 0, results)
            self.assertEqual(len(list(self.sub().glob('*.json'))), todo_here.MAX_PER_ACCOUNT)
            self.assertEqual(self.listed()['ignored'], 0)

    def test_a_lock_held_by_someone_else_makes_add_give_up_with_a_message_and_exit_75(self):
        import fcntl
        self.assertEqual(self.add('first').returncode, 0)
        fd = os.open(self.sub() / '.lock', os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        err = io.StringIO()
        argv = ['add', 'blocked', '--needs', 'reboot', '--what', 'w']
        with mock.patch.object(todo_here, 'LOCK_SECONDS', 0.2), mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), \
                contextlib.redirect_stderr(err):
            self.assertEqual(todo_here.main(argv), 75, 'a busy lock is a temporary failure, not a missing or unsafe spool (exit 2)')
        self.assertIn('holds the lock', err.getvalue())
        self.assertFalse((self.sub() / 'blocked.json').exists())
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.add('blocked').returncode, 0)
        self.assertEqual(self.listed()['ignored'], 0, 'the lock file is not an ignored entry')
        self.assertEqual(oct((self.sub() / '.lock').stat().st_mode & 0o777), '0o600')

    def test_an_item_between_four_and_eight_kib_round_trips(self):
        out = self.run_it('add', 'fat', '--needs', 'reboot', '--what', '\u20ac' * 200, '--command', '\u20ac' * 400,
                          '--why', '\u20ac' * 1500)
        self.assertEqual(out.returncode, 0, out.stderr)
        size = (self.sub() / 'fat.json').stat().st_size
        self.assertTrue(4096 < size <= 8192, size)
        (item,) = self.listed()['items']
        self.assertEqual((item['what'], item['why']), ('\u20ac' * 200, '\u20ac' * 1500))

    def test_several_agents_re_adding_one_id_leave_exactly_one_whole_item(self):
        procs = [self.spawn('held-step', '--why', f'version {i} ' + 'y' * 800) for i in range(12)]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
        items = self.listed()['items']
        self.assertEqual(len(items), 1)
        self.assertRegex(items[0]['why'], r'^version \d+ y{800}$')
        self.assertEqual(self.listed()['ignored'], 0)
        self.assertEqual([p.name for p in self.sub().iterdir() if p.name != '.lock'], ['held-step.json'])

    def test_a_long_reason_with_options_is_kept_whole_and_wraps_in_the_listing(self):
        why = ' '.join(f'Option {n}: do the thing number {n} which costs a little and changes the setup;' for n in range(1, 20))
        self.assertGreater(len(why), 1000)
        self.assertLessEqual(len(why), 1600)
        self.assertEqual(self.add('long-why', '--why', why).returncode, 0)
        self.assertEqual(self.listed()['items'][0]['why'], why)
        out = self.run_it('list')
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = [ln for ln in out.stdout.splitlines() if ln.startswith('    why: ') or ln.startswith('         ')]
        self.assertGreater(len(lines), 5)
        self.assertTrue(all(len(ln) <= 110 for ln in lines))
        self.assertEqual(' '.join(ln.strip() for ln in lines).replace('why: ', '', 1), why)

    # safety of the spool and of what is read
    def test_account_comes_from_file_owner_not_json(self):
        self.write_item(f'{UID}/x.json', id='x', account='root', uid=0)
        # extra keys make the item invalid rather than trusted
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 1))
        self.write_item(f'{UID}/y.json', id='y')
        self.assertEqual(self.listed()['items'][0]['account'], pwd.getpwuid(UID).pw_name)

    def test_symlink_item_is_ignored(self):
        target = self.base / 'target.json'
        target.write_text(json.dumps(self.valid(id='link')))
        os.symlink(target, self.sub() / f'link.json')
        # the same content as a regular file is accepted, so only the symlink is why it is ignored
        self.write_item(f'{UID}/plain.json', id='plain')
        data = self.listed()
        self.assertEqual(([i['id'] for i in data['items']], data['ignored']), (['plain'], 1))

    def test_hardlink_cannot_hide_an_item(self):
        path = self.write_item(f'{UID}/real.json', id='real')
        os.link(path, self.base / 'elsewhere.json')
        os.link(path, self.sub() / f'aaa-alias.json')  # sorts first, same inode, content id does not match the name
        self.assertGreater(path.stat().st_nlink, 2)
        data = self.listed()
        self.assertEqual(([i['id'] for i in data['items']], data['ignored']), (['real'], 1))
        self.assertEqual(data['items'][0]['file'], f'{UID}/real.json')

    def test_many_hardlinks_of_one_item_cannot_crowd_out_others(self):
        path = self.write_item(f'{UID}/zzz-real.json', id='zzz-real')
        for i in range(150):
            os.link(path, self.sub() / f'a{i:03d}.json')
        self.write_item(f'{UID}/zzz-other.json', id='zzz-other')
        items, ignored = todo_here.load_items(str(self.spool))
        self.assertEqual(sorted(i['id'] for i in items), ['zzz-other', 'zzz-real'])
        self.assertEqual(ignored, 150)

    def test_junk_owner_files_cannot_crowd_out_valid_items(self):
        for i in range(190):  # owned by this uid, named right, invalid, and sorted before the real items
            (self.sub() / f'a{i:03d}.json').write_text('not json')
        for i in range(25):
            self.write_item(f'{UID}/z{i:02d}.json', id=f'z{i:02d}')
        items, ignored = todo_here.load_items(str(self.spool))
        self.assertEqual((len(items), ignored), (10, 205))  # 190 junk opens, then the 10 that fit in the 200-open cap

    def test_junk_cannot_block_add(self):
        for i in range(45):
            (self.sub() / f'j{i:02d}.json').write_text('not json')
        out = self.add('fresh')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual([i['id'] for i in self.listed()['items']], ['fresh'])

    def test_add_limit_counts_only_valid_items(self):
        for i in range(100):
            self.write_item(f'{UID}/v{i:03d}.json', id=f'v{i:03d}')
        out = self.add('one-too-many')
        self.assertEqual(out.returncode, 1)
        self.assertIn('already 100', out.stderr)
        self.assertEqual(self.add('v003').returncode, 0)  # replacing an existing one is fine

    def test_a_directory_set_aside_as_the_docs_say_is_not_an_ignored_entry(self):
        # `mv <spool>/501 <spool>/.removed-501` is the recovery the message prints: it must not leave "ignored" behind for good
        (self.spool / '.removed-501').mkdir()
        self.write_item(f'{UID}/z.json', id='z')
        (self.spool / 'stray.txt').write_text('x')
        (self.spool / '.removed-evil').mkdir()
        data = self.listed()
        self.assertEqual(([i['id'] for i in data['items']], data['ignored']), (['z'], 2), 'only a .removed-<uid> name is set aside')

    def test_names_with_leading_zeros_are_ignored(self):
        for name in (f'0{UID}', '00'):
            (self.spool / name).mkdir()
            os.chmod(self.spool / name, 0o755)
            self.write_item(f'{name}/x.json', id='x')
        self.write_item(f'{UID}/z.json', id='z')
        data = self.listed()
        self.assertEqual(([i['id'] for i in data['items']], data['ignored']), (['z'], 2))
        self.assertIsNone(todo_here.UIDNAME.match('007'))
        self.assertTrue(todo_here.UIDNAME.match('0'))
        self.assertTrue(todo_here.UIDNAME.match('502'))
        self.assertTrue(todo_here.NAME.match('a.json'))

    def test_subdir_owned_by_the_wrong_uid_is_ignored_and_reported(self):
        other = UID + 1 if UID != 0 else 1
        self.write_item(f'{other}/forged.json', id='forged')  # really owned by this uid, so the directory is not the other's
        self.write_item(f'{UID}/real.json', id='real')
        data = self.listed()
        self.assertEqual(([i['id'] for i in data['items']], data['ignored']), (['real'], 1))
        self.assertEqual(data['notes'], [f'ignored: spool/{other} is not owned by that account (owner uid {UID})'])
        self.assertIn(f'ignored: spool/{other} is not owned by that account', self.run_it('list').stderr)

    def test_subdir_with_mocked_owner_is_ignored(self):
        real_fstat = os.fstat

        def fake(path, *args, **kwargs):  # the opened subdirectory looks owned by someone else
            st = real_fstat(path, *args, **kwargs)
            if stat.S_ISDIR(st.st_mode):
                fields = list(st)
                fields[4] = UID + 7
                return os.stat_result(fields)
            return st

        self.write_item(f'{UID}/real.json', id='real')
        notes = []
        with mock.patch.object(os, 'fstat', fake):
            items, ignored = todo_here.load_items(str(self.spool), notes)
        self.assertEqual((items, ignored), ([], 1))
        self.assertIn('is not owned by that account', notes[0])

    def test_group_or_other_writable_subdir_is_ignored(self):
        self.write_item(f'{UID}/real.json', id='real')
        for mode in (0o775, 0o757):
            os.chmod(self.sub(), mode)
            data = self.listed()
            self.assertEqual((data['items'], data['ignored']), ([], 1))
            self.assertIn('writable by group or others', data['notes'][0])
        os.chmod(self.sub(), 0o755)
        self.assertEqual(len(self.listed()['items']), 1)

    def test_symlinked_subdir_is_ignored(self):
        real = self.base / 'elsewhere'
        real.mkdir()
        os.chmod(real, 0o755)
        (real / 'x.json').write_text(json.dumps(self.valid(id='x')))
        os.symlink(real, self.spool / str(UID))
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 1))
        self.assertIn('is a symlink', data['notes'][0])

    def test_precreated_wrong_owner_subdir_makes_add_refuse(self):
        real_fstat = os.fstat

        def fake(path, *args, **kwargs):
            st = real_fstat(path, *args, **kwargs)
            if stat.S_ISDIR(st.st_mode):
                fields = list(st)
                fields[4] = UID + 7
                return os.stat_result(fields)
            return st

        self.sub()
        args = argparse.Namespace(id='mine', needs=['reboot'], what='w', command='', why='', by='')
        with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), mock.patch.object(os, 'fstat', fake):
            with self.assertRaises(todo_here.SpoolError) as ctx:
                todo_here.cmd_add(args)
        self.assertIn(f'spool/{UID} is not owned by that account', str(ctx.exception))
        self.assertIn('refusing to add', str(ctx.exception))
        self.assertIn(f'mv {self.spool}/{UID} {self.spool}/.removed-{UID}', str(ctx.exception))
        self.assertEqual([p for p in self.sub().iterdir() if p.name != '.lock'], [])
        os.chmod(self.sub(), 0o777)  # a writable one is refused too, from a real run
        out = self.add()
        self.assertEqual(out.returncode, 2)
        self.assertIn('writable by group or others', out.stderr)

    def test_done_does_not_follow_a_swapped_in_symlink(self):
        victim = self.base / 'victim'
        victim.mkdir()
        os.chmod(victim, 0o755)
        (victim / 'x.json').write_text('keep')
        self.write_item(f'{UID}/x.json', id='x')
        real_open = todo_here.open_account_dir

        def swap_after_check(sfd, uid):
            result = real_open(sfd, uid)  # the account swaps its directory right after the check
            os.rename(self.spool / str(UID), self.base / 'moved')
            os.symlink(victim, self.spool / str(UID))
            return result

        args = argparse.Namespace(id='x', account=None)
        with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), \
                mock.patch.object(todo_here, 'open_account_dir', swap_after_check), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(todo_here.cmd_done(args), 0)
        self.assertEqual((victim / 'x.json').read_text(), 'keep')  # the symlink target is untouched
        self.assertFalse((self.base / 'moved' / 'x.json').exists())  # the verified directory lost its item
        os.unlink(self.spool / str(UID))
        os.symlink(victim, self.spool / str(UID))  # and a symlink that is already there is refused outright
        with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}):
            with self.assertRaises(todo_here.InputError):
                todo_here.cmd_done(args)
        self.assertEqual((victim / 'x.json').read_text(), 'keep')

    def swapper(self):
        """A stand-in for open_account_dir that swaps the account's directory for a decoy right after the real check."""
        decoy = self.base / 'decoy'
        decoy.mkdir(exist_ok=True)
        os.chmod(decoy, 0o755)
        (decoy / 'decoy.json').write_text(json.dumps(self.valid(id='decoy')))
        real_open = todo_here.open_account_dir

        def swap_after_check(sfd, uid):
            result = real_open(sfd, uid)
            if not (self.base / 'moved').exists():
                os.rename(self.spool / str(UID), self.base / 'moved')
                os.symlink(decoy, self.spool / str(UID))
            return result

        return decoy, swap_after_check

    def test_load_items_reads_the_verified_directory_not_a_swapped_one(self):
        self.write_item(f'{UID}/real.json', id='real')
        decoy, swap = self.swapper()
        with mock.patch.object(todo_here, 'open_account_dir', swap):
            items, ignored = todo_here.load_items(str(self.spool))
        self.assertEqual([i['id'] for i in items], ['real'])  # not 'decoy'

    def test_add_writes_to_the_verified_directory_not_a_swapped_one(self):
        self.sub()
        decoy, swap = self.swapper()
        args = argparse.Namespace(id='mine', needs=['reboot'], what='w', command='', why='', by='')
        with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), \
                mock.patch.object(todo_here, 'open_account_dir', swap), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(todo_here.cmd_add(args), 0)
        self.assertEqual([p.name for p in decoy.iterdir()], ['decoy.json'])  # nothing written there
        self.assertTrue((self.base / 'moved' / 'mine.json').exists())

    def test_fchmod_failure_is_a_spool_error_and_closes_the_descriptor(self):
        sfd, _ = todo_here.open_spool(str(self.spool))
        closed = []
        real_close = os.close
        try:
            with mock.patch.object(os, 'fchmod', side_effect=OSError(1, 'Operation not permitted')), \
                    mock.patch.object(os, 'close', lambda fd: (closed.append(fd), real_close(fd))[1]):
                with self.assertRaises(todo_here.SpoolError) as ctx:
                    todo_here.ensure_account_dir(sfd, str(self.spool), UID)
        finally:
            real_close(sfd)
        self.assertIn('cannot set the mode', str(ctx.exception))
        self.assertEqual(len(closed), 1)

    def test_role_creates_account_subdirs_as_the_user_without_chown(self):
        yml = TASKS.read_text()
        for label in ('(macOS)', '(Linux)'):
            start = yml.index('- name: Create the todo-here subdirectory of the provisioning user ' + label)
            task = yml[start:yml.index('\n\n', start)]
            self.assertNotIn('owner:', task, label)
            self.assertEqual('become: false' in task, label == '(Linux)', label)

    def test_done_for_a_missing_account_directory_clears_nothing(self):
        out = self.run_it('done', 'x')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('nothing to clear', out.stdout)

    def test_spool_is_opened_once_and_symlinked_spool_is_refused(self):
        link = self.base / 'spoollink'
        os.symlink(self.spool, link)
        with self.assertRaises(todo_here.SpoolError):
            todo_here.open_spool(str(link))

    def test_done_account_requires_a_trusted_spool_owner(self):
        me = pwd.getpwuid(UID).pw_name
        self.add('mine')
        args = argparse.Namespace(id='mine', account=me)
        other = UID + 1 if UID != 0 else 1
        fake_st = os.stat_result((0o41777, 1, 1, 2, other, 0, 0, 0, 0, 0))  # the spool is owned by a non-trusted uid
        with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), mock.patch.object(os, 'geteuid', lambda: other), \
                mock.patch.object(todo_here, 'trusted_uids', lambda: {0}), \
                mock.patch.object(todo_here, 'check_spool', lambda d: fake_st):
            with self.assertRaises(todo_here.InputError):
                todo_here.cmd_done(args)
        self.assertTrue((self.sub() / 'mine.json').exists())

    def test_add_creates_the_subdir_0755_under_a_strict_umask(self):
        old = os.umask(0o077)
        try:
            out = subprocess.run([sys.executable, '-I', str(SCRIPT), 'add', 'x', '--needs', 'reboot', '--what', 'w'],
                                 env=self.env, capture_output=True, text=True, timeout=30,
                                 preexec_fn=lambda: os.umask(0o077))
        finally:
            os.umask(old)
        self.assertEqual(out.returncode, 0, out.stderr)
        sub = self.spool / str(UID)
        self.assertEqual((oct(sub.stat().st_mode & 0o777), sub.stat().st_uid), ('0o755', UID))

    def test_oversize_file_is_ignored(self):
        # every field is valid; only the JSON whitespace pushes the file past 8192 bytes
        path = self.sub() / f'big.json'
        path.write_text(json.dumps(self.valid(id='big')) + ' ' * 9000)
        self.assertGreater(path.stat().st_size, 8192)
        self.write_item(f'{UID}/small.json', id='small')
        data = self.listed()
        self.assertEqual(([i['id'] for i in data['items']], data['ignored']), (['small'], 1))

    def test_invalid_content_is_ignored(self):
        (self.sub() / f'junk.json').write_text('not json')
        self.write_item(f'{UID}/esc.json', id='esc', what='red \x1b[31m')
        self.write_item(f'{UID}/bad-needs.json', id='bad-needs', needs=['sudo'])
        self.write_item(f'{UID}/other-id.json', id='someone-else')
        self.write_item(f'{UID}/date.json', id='date', added='yesterday')
        self.write_item('README.json', id='readme')
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 6))

    def test_fifo_entry_does_not_hang(self):
        os.mkfifo(self.sub() / f'pipe.json')
        data = self.listed()
        self.assertEqual((data['items'], data['ignored']), ([], 1))

    def test_entry_limit(self):
        # 105 valid items of one account: the per-account cap, not validity, drops the last five
        for i in range(105):
            self.write_item(f'{UID}/n{i:03d}.json', id=f'n{i:03d}')
        items, ignored = todo_here.load_items(str(self.spool))
        self.assertEqual((len(items), ignored), (100, 5))
        self.assertEqual(items[0]['id'], 'n000')

    def test_planted_top_level_files_are_ignored(self):
        real = self.write_item(f'{UID}/zzz-real.json', id='zzz-real')
        for i in range(250):
            (self.spool / f'0-junk-{i:03d}.txt').write_text('x')
            os.link(real, self.spool / f'{UID}-a{i:03d}.json')  # hardlinks of the real item, named for the account
            (self.spool / f'{UID}-b{i:03d}.json').write_text(json.dumps(self.valid(id=f'b{i:03d}')))  # valid-looking
        items, ignored = todo_here.load_items(str(self.spool))
        self.assertEqual(([i['id'] for i in items], ignored), (['zzz-real'], 750))
        self.assertEqual(items[0]['file'], f'{UID}/zzz-real.json')

    def test_planted_files_do_not_count_against_another_account(self):
        real_lstat = os.lstat

        def planted_lstat(path, *args, **kwargs):  # files named for this uid but owned by someone else
            st = real_lstat(path, *args, **kwargs)
            if os.path.basename(str(path)).startswith('planted'):
                fields = list(st)
                fields[4] = UID + 7
                return os.stat_result(fields)
            return st

        for i in range(45):
            (self.sub() / f'planted-{i}.json').write_text('{}')
        args = argparse.Namespace(id='mine', needs=['reboot'], what='w', command='', why='', by='')
        with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), mock.patch.object(os, 'lstat', planted_lstat):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(todo_here.cmd_add(args), 0)
            items, ignored = todo_here.load_items(str(self.spool))
        self.assertEqual(([i['id'] for i in items], ignored), (['mine'], 45))

    def test_temp_files_are_not_counted(self):
        (self.sub() / '.tmp-abc').write_text('half')
        self.assertEqual(self.listed()['ignored'], 0)
        (self.spool / '.tmp-top').write_text('half')  # at the top level every file is ignored
        self.assertEqual(self.listed()['ignored'], 1)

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

    def test_done_account_refused_for_a_non_owner(self):
        me = pwd.getpwuid(UID).pw_name
        self.add('mine')
        stranger = UID + 12345
        args = argparse.Namespace(id='mine', account=me)
        with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), mock.patch.object(os, 'geteuid', lambda: stranger):
            with self.assertRaises(todo_here.InputError):
                todo_here.cmd_done(args)
        self.assertTrue((self.sub() / f'mine.json').exists())

    def test_bad_id_for_done(self):
        self.assertEqual(self.run_it('done', '../etc').returncode, 1)

    # the trusted owner uid and the deploy-time substitution
    def test_trusted_uid_from_the_baked_value(self):
        env = {k: v for k, v in os.environ.items() if k not in ('TODO_HERE_DIR', 'TODO_HERE_TRUSTED_UID')}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(todo_here, 'BAKED_OWNER_UID', '4242'):
            self.assertEqual(todo_here.trusted_uids(), {0, 4242})
            st = os.stat_result((0o41777, 1, 1, 2, 777, 0, 0, 0, 0, 0))
            self.assertIn('uid 777', todo_here.owner_warning(st))
            self.assertIsNone(todo_here.owner_warning(os.stat_result((0o41777, 1, 1, 2, 4242, 0, 0, 0, 0, 0))))
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(todo_here, 'BAKED_OWNER_UID', ''):
            self.assertEqual(todo_here.trusted_uids(), {0, SCRIPT.stat().st_uid})

    @staticmethod
    def bake(directory, uid):
        """Apply the two regex_replace calls of todo_here.yml to the source and load the result as a module."""
        yml = TASKS.read_text()
        patterns = re.findall(r"regex_replace\('(\^BAKED_[A-Z_]+ = \"\")'", yml)
        assert sorted(patterns) == ['^BAKED_DIR = ""', '^BAKED_OWNER_UID = ""'], patterns
        assert "'BAKED_DIR = ' ~ (todo_here_dir | to_json)" in yml
        assert "'BAKED_OWNER_UID = \"' ~ (ansible_facts['user_uid'] | int) ~ '\"'" in yml
        source = SCRIPT.read_text()
        source = re.sub(r'^BAKED_DIR = ""', 'BAKED_DIR = ' + json.dumps(directory), source, flags=re.M)
        source = re.sub(r'^BAKED_OWNER_UID = ""', 'BAKED_OWNER_UID = "%d"' % uid, source, flags=re.M)
        module = types.ModuleType('baked_todo_here')
        module.__file__ = str(SCRIPT)
        exec(compile(source, 'baked', 'exec'), module.__dict__)
        return source, module

    def test_baking_substitution(self):
        source, baked = self.bake('/Users/Shared/todo-here', 501)
        self.assertNotIn('BAKED_OWNER_UID = ""', source)
        self.assertNotIn('BAKED_DIR = ""', source)
        env = {k: v for k, v in os.environ.items() if k not in ('TODO_HERE_DIR', 'TODO_HERE_TRUSTED_UID')}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(baked.trusted_uids(), {0, 501})
            self.assertEqual(baked.spool_dir(), '/Users/Shared/todo-here')
        # the unrendered file must keep the lines the role looks for
        self.assertEqual(len(re.findall(r'^BAKED_OWNER_UID = ""', SCRIPT.read_text(), flags=re.M)), 1)
        self.assertEqual(len(re.findall(r'^BAKED_DIR = ""', SCRIPT.read_text(), flags=re.M)), 1)

    @unittest.skipUnless(ANSIBLE.exists(), 'needs ansible-playbook beside this Python')
    def test_real_ansible_rendering_is_runnable_python(self):
        """Run the role's own render task through Ansible and execute what it would deploy."""
        import yaml
        render = [t for t in yaml.safe_load(TASKS.read_text()) if 'ansible.builtin.set_fact' in t
                  and '_todo_here_content' in t['ansible.builtin.set_fact']]
        self.assertEqual(len(render), 1)
        # the copy tasks' content, exactly as the role writes it (YAML decodes its escapes)
        nested = re.findall(r'content: ("\{\{ _todo_here_content \}\}[^"]*")', TASKS.read_text())
        self.assertEqual(len(set(nested)), 1, nested)
        self.assertEqual(len(nested), 3, nested)
        content = yaml.safe_load(nested[0])
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            out = home / 'todo-here'
            play = [{'hosts': 'localhost', 'gather_facts': False,
                     'vars': {'role_path': str(ROOT / 'roles/claude'), 'todo_here_dir': str(home / 'spool'),
                              'ansible_facts': {'user_uid': os.getuid()}},
                     'tasks': render + [{'ansible.builtin.copy': {'content': content,
                                                                  'dest': str(out), 'mode': '0700'}}]}]
            (home / 'play.yml').write_text(yaml.safe_dump(play))
            run = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local',
                                  str(home / 'play.yml')], capture_output=True, text=True, timeout=300, cwd=home,
                                 env={**os.environ, 'HOME': str(home), 'ANSIBLE_LOCAL_TEMP': str(home / 'tmp'),
                                      'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            text = out.read_text()
            self.assertTrue(text.endswith(')\n'), repr(text[-40:]))
            compile(text, str(out), 'exec')
            self.assertIn('BAKED_DIR = ' + json.dumps(str(home / 'spool')), text)

    def test_role_asserts_the_rendering_and_the_spool_owner(self):
        yml = TASKS.read_text()
        self.assertIn("'BAKED_OWNER_UID = \"\"' not in _todo_here_content", yml)
        self.assertGreaterEqual(yml.count('Verify the todo-here'), 2)  # macOS and Linux owner checks after creation

    def test_source_parses_as_python_39(self):
        ast.parse(SCRIPT.read_text(), feature_version=(3, 9))
        ast.parse(Path(__file__).read_text(), feature_version=(3, 9))

    # the write path
    def add_in_process(self, ident='w1'):
        args = argparse.Namespace(id=ident, needs=['reboot'], what='w', command='', why='', by='')
        with mock.patch.dict(os.environ, {'TODO_HERE_DIR': str(self.spool)}), contextlib.redirect_stdout(io.StringIO()):
            return todo_here.cmd_add(args)

    def test_short_writes_are_completed(self):
        real_write = os.write
        with mock.patch.object(os, 'write', lambda fd, data: real_write(fd, bytes(data)[:7])):
            self.assertEqual(self.add_in_process(), 0)
        item = self.listed()['items'][0]
        self.assertEqual(item['id'], 'w1')

    def test_temp_file_is_removed_on_any_exception(self):
        for exc in (KeyboardInterrupt, ValueError):
            with mock.patch.object(os, 'fsync', side_effect=exc):
                with self.assertRaises(exc):
                    self.add_in_process()
            self.assertEqual([p for p in self.sub().iterdir() if p.name != '.lock'], [])

    def test_directory_is_fsynced_and_unsupported_is_ignored(self):
        real_fsync = os.fsync
        synced = []

        def fsync(fd):
            synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            real_fsync(fd)

        with mock.patch.object(os, 'fsync', fsync):
            self.assertEqual(self.add_in_process('w1'), 0)
        self.assertEqual(synced, [False, True])

        def refuse_dirs(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(22, 'not supported')
            real_fsync(fd)

        with mock.patch.object(os, 'fsync', refuse_dirs):
            self.assertEqual(self.add_in_process('w2'), 0)
        self.assertEqual(sorted(i['id'] for i in self.listed()['items']), ['w1', 'w2'])

    def test_added_is_exactly_twenty_characters(self):
        self.add('stamp')
        self.assertEqual(len(self.listed()['items'][0]['added']), 20)
        for added in ('2026-1-1T00:00:00Z', '2026-01-01T00:00:00Z ', '2026-01-01T00:00:00', '٢026-01-01T00:00:00Z'):
            self.write_item(f'{UID}/late.json', id='late', added=added)
            self.assertEqual([i['id'] for i in self.listed()['items']], ['stamp'], added)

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
