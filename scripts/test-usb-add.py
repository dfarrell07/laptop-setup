#!/usr/bin/env python3
"""Unit tests for scripts/usb-add.py (make usb-add)."""
import io
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('usb_add', ROOT / 'scripts/usb-add.py')
usb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(usb)

LINE = ('7: block id 3297:1969 serial "" name "Moonlander Mark I" hash "abc=" parent-hash "def=" '
        'via-port "3-1" with-interface { 03:01:01 03:00:00 } with-connect-type "hotplug"')


class UsbAddTests(unittest.TestCase):
    def test_blocked_line_becomes_id_name_interface_rule(self):
        device = usb.parse_device_line(LINE)
        self.assertEqual(device['number'], 7)
        self.assertEqual(usb.build_rule(device),
                         'allow id 3297:1969 name "Moonlander Mark I" with-interface { 03:01:01 03:00:00 }')

    def test_unsafe_or_empty_names_are_dropped(self):
        for name in ('', 'a"b', 'x{{y', 'tab\there', 'café', 'pct%', 'a*b'):
            self.assertEqual(usb.safe_name(name), '')
        device = usb.parse_device_line('2: block id 10ab:9309 serial "" name "" with-interface e0:01:01')
        self.assertEqual(usb.build_rule(device), 'allow id 10ab:9309 with-interface e0:01:01')
        self.assertIsNone(usb.parse_device_line('garbage'))

    def test_live_saved_check_matches_exact_or_id_only_rules_not_constrained_ones(self):
        device = usb.parse_device_line(LINE)
        self.assertTrue(usb.saved_for_live(device, ['allow id %s' % device['id'].upper()]))
        self.assertTrue(usb.saved_for_live(device, [usb.build_rule(device)]))
        self.assertTrue(usb.saved_for_live(device, [usb.build_rule(device).replace(device['id'], device['id'].upper())]))
        self.assertFalse(usb.saved_for_live(device, ['allow id %s with-interface 08:06:50' % device['id']]))
        self.assertFalse(usb.saved_for_live(device, [usb.build_rule(device).replace('Moonlander', 'MOONLANDER')]))

    def test_live_lines_with_wildcard_or_malformed_ids_are_ignored(self):
        for bad in ('*:*', '10ab', '10ab:*'):
            self.assertIsNone(usb.parse_device_line('5: block id %s name "Evil" with-interface 03:00:00' % bad))

    def test_rules_match_the_way_usbguard_does(self):
        board = {'id': '3297:1969', 'name': 'Moonlander Mark I', 'interfaces': '{ 03:00:00 03:01:01 03:01:02 }',
                 'serial': 'abc', 'connect_type': 'hotplug'}
        for rule, expected in (
                ('allow id 3297:1969', True),
                ('allow 3297:* name "Moonlander Mark I" serial "abc" with-connect-type "hotplug"', True),
                ('allow id 3297:1969 name "Moonlander"', False),
                ('allow id 3297:1969 with-interface match-all { 03:*:* }', True),
                ('allow id 3297:1969 with-interface one-of { 08:*:* }', False),
                ('allow id 3297:1969 with-interface { 03:*:* }', False),  # equals: as many entries as the device
                ('allow with-interface all-of { 03:01:01 03:00:* }', True),
                ('allow with-interface none-of { 08:*:* }', True),
                ('allow with-connect-type "hardwired" with-interface one-of { 03:*:* }', False),
                ('allow id 3297:1969 via-port "1-1"', None),
                ('allow id 1234:5678 via-port "1-1"', False),
                ('block id 3297:1969 if allowed-matches(id 1050:*)', None),
                ('allow id 3297:19*', False),  # the rest here USBGuard would not load
                ('allow id 3297:1969 with-interface match-all { 03:* }', False),
                ('allow id 3297:1969 name "Moonlander Mark I', False),
                ('allow id 3297:1969 with-interface match-all 03:*:*', False),
                ('allow id 3297:1969 with-interface none-of { }', False),
                ('allow id 1d6b:0002 name "Hub id 3297:1969 x"', False)):
            self.assertIs(usb.rule_matches(rule, board), expected, rule)
        composite = dict(board, interfaces='{ 03:00:00 08:06:50 }')
        self.assertIs(usb.rule_matches('allow id 3297:1969 with-interface match-all { 03:*:* }', composite), False)

    def test_an_unchecked_earlier_rule_is_not_skipped(self):
        device = {'id': '3297:1969'}
        port = 'id 3297:1969 via-port "3-1"'
        self.assertEqual(usb.deciding_rule(device, ['block ' + port, 'allow id 3297:1969']), (0, None))
        self.assertEqual(usb.deciding_rule(device, ['allow ' + port, 'allow id 3297:1969']), (1, True))
        self.assertFalse(usb.saved_for_live(device, ['block ' + port, 'allow id 3297:1969']))

    def test_check_exits_0_when_every_device_is_allowed_1_when_one_is_not_and_2_while_usbguard_runs(self):
        devices = [
            {'number': None, 'target': 'present', 'id': '3297:1969', 'name': 'Moonlander Mark I', 'interfaces': '03:00:00'},
            {'number': None, 'target': 'present', 'id': '1d6b:0002', 'name': 'xHCI', 'interfaces': '09:00:00'},
        ]
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.yml'
            config.write_text('system_usbguard_whitelist: []\n' + usb.KEY + ':\n  - "allow id 3297:1969"\n')
            with mock.patch.object(usb, 'usbguard_active', return_value=False), mock.patch.object(usb, 'sysfs_devices', return_value=2), \
                    mock.patch.object(usb, 'read_sysfs', return_value=devices), mock.patch('sys.stdout', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as raised:
                    usb.main(['--config', str(config), '--check'])
                self.assertEqual(raised.exception.code, 1)
                config.write_text(config.read_text() + '  - "allow id 1d6b:0002"\n')
                with self.assertRaises(SystemExit) as raised:
                    usb.main(['--config', str(config), '--check'])
                self.assertEqual(raised.exception.code, 0)
            edited = config.read_text()
            with mock.patch.object(usb, 'usbguard_active', return_value=True), mock.patch('sys.stdout', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as raised:
                    usb.main(['--config', str(config), '--check'])
                self.assertEqual(raised.exception.code, 2)
            self.assertEqual(config.read_text(), edited)  # --check wrote nothing
            with self.assertRaises(SystemExit) as raised:
                usb.main(['--config', str(Path(directory) / 'missing.yml'), '--check'])
            self.assertEqual(raised.exception.code, 2)
            config.write_text('system_usbguard_whitelist: "allow id 1d6b:0002"\n')
            with self.assertRaises(SystemExit) as raised:
                usb.main(['--config', str(config), '--check'])
            self.assertEqual(raised.exception.code, 2)
            config.write_text('system_usbguard_whitelist: []\n' + usb.KEY + ':\n  - "allow id 3297:1969"\n  - "block id 1d6b:0002"\n')
            with mock.patch.object(usb, 'usbguard_active', return_value=False), mock.patch.object(usb, 'sysfs_devices', return_value=2), \
                    mock.patch.object(usb, 'read_sysfs', return_value=devices), mock.patch('sys.stdout', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as raised:
                    usb.main(['--config', str(config), '--check'])
                self.assertEqual(raised.exception.code, 2)  # a block rule decides one: not this step's to fix
                with mock.patch.object(usb, 'sysfs_devices', return_value=3), self.assertRaises(SystemExit) as raised:
                    config.write_text('system_usbguard_whitelist: []\n' + usb.KEY + ':\n  - "allow id 3297:1969"\n  - "allow id 1d6b:0002"\n')
                    usb.main(['--config', str(config), '--check'])
                self.assertEqual(raised.exception.code, 2)  # a device whose descriptor could not be read


    def test_not_installed_says_which_rule_covers_each_device_and_what_to_run(self):
        devices = [
            {'number': None, 'target': 'present', 'id': '3297:1969', 'name': 'Moonlander Mark I',
             'interfaces': '03:00:00'},
            {'number': None, 'target': 'present', 'id': '1d6b:0002', 'name': 'xHCI', 'interfaces': '09:00:00'},
        ]
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.yml'
            config.write_text(usb.KEY + ':\n  - "allow id 3297:1969 with-interface match-all { 03:*:* }"\n')
            before = config.read_text()
            with mock.patch.object(usb, 'usbguard_active', return_value=False), \
                    mock.patch.object(usb.shutil, 'which', return_value=None), \
                    mock.patch.object(usb, 'read_sysfs', return_value=devices), \
                    mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(usb.main(['--config', str(config), '--yes']), 0)
            self.assertEqual(config.read_text(), before)
        output = out.getvalue()
        self.assertIn('USBGuard is not installed yet', output)
        self.assertRegex(output, r'3297:1969 +Moonlander Mark I +allowed by config.yml: allow id 3297:1969')
        self.assertRegex(output, r'1d6b:0002 +xHCI +allowed by default rule: ')
        self.assertIn('every connected device already has a rule', output)
        self.assertIn('make apply CHUNK=sys_usbguard', output)

    def test_a_rule_that_does_not_match_does_not_count_as_covering(self):
        device = {'number': None, 'target': 'present', 'id': '0483:df11', 'name': 'STM32 BOOTLOADER',
                  'interfaces': 'fe:01:02'}
        stale = 'allow id 0483:df11 name "DFU in FS Mode" with-interface one-of { FE:01:* }'
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.yml'
            config.write_text(usb.KEY + ":\n  - '%s'\n" % stale)
            with mock.patch.object(usb, 'usbguard_active', return_value=False), \
                    mock.patch.object(usb, 'read_sysfs', return_value=[device]), \
                    mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(usb.main(['--config', str(config), '--yes']), 0)
            self.assertEqual(len(usb.load_yaml(config.read_text())[usb.KEY]), 2)
        self.assertIn('no rule (this one does not match it: %s)' % stale, out.getvalue())

    def test_sysfs_devices_read_with_interfaces(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dev = root / '3-1'
            dev.mkdir()
            (dev / 'idVendor').write_text('3297\n')
            (dev / 'idProduct').write_text('1969\n')
            (dev / 'product').write_text('Moonlander Mark I \n')  # USBGuard keeps the trailing space
            device_desc = bytes([18, 1]) + bytes(16)
            config_desc = bytes([9, 2]) + bytes(7)
            # interface 0, interface 1, and an alternate setting of interface 1 (USBGuard lists all three)
            ifaces = b''.join(bytes([9, 4, n, alt, 1, 3, sub, 1, 0]) for n, alt, sub in ((0, 0, 1), (1, 0, 0), (1, 1, 0)))
            endpoint = bytes([7, 5]) + bytes(5)
            (dev / 'descriptors').write_bytes(device_desc + config_desc + ifaces + endpoint)
            bad = root / '3-2'
            bad.mkdir()
            (bad / 'idVendor').write_text('1234\n')
            (bad / 'idProduct').write_text('5678\n')
            (bad / 'descriptors').write_bytes(device_desc + bytes([9, 4, 0]))  # truncated
            nodesc = root / '3-3'
            nodesc.mkdir()
            (nodesc / 'idVendor').write_text('1234\n')
            (nodesc / 'idProduct').write_text('9abc\n')
            bare = root / '3-4'
            bare.mkdir()
            (bare / 'idVendor').write_text('1234\n')
            (bare / 'idProduct').write_text('def0\n')
            (bare / 'descriptors').write_bytes(device_desc)  # no configuration: no interfaces
            with mock.patch('sys.stderr', new_callable=io.StringIO) as err:
                devices = usb.read_sysfs(root)
        self.assertIn('skipping 1234:def0: unreadable or malformed USB descriptors', err.getvalue())
        self.assertEqual([usb.build_rule(d) for d in devices],
                         ['allow id 3297:1969 name "Moonlander Mark I " with-interface { 03:00:01 03:00:01 03:01:01 }'])

    def test_config_edits_keep_comments_and_order(self):
        entries = [('allow id 1234:5678 name "It\'s"', 'It, added')]
        block = ('a: 1\n' + usb.KEY + ':\n  - "allow id 1:2"  # first\n  # note\n\nb: 2\n')
        out = usb.add_rules_to_config(block, entries)
        self.assertIn('  # note\n  - \'allow id 1234:5678 name "It\'\'s"\'  # It, added\n\nb: 2\n', out)
        self.assertEqual(usb.load_yaml(out)[usb.KEY], ['allow id 1:2', 'allow id 1234:5678 name "It\'s"'])
        self.assertEqual(usb.load_yaml(out)['b'], 2)
        empty = usb.add_rules_to_config('a: 1\n' + usb.KEY + ': []  # none\nb: 2', entries)
        self.assertEqual(usb.load_yaml(empty)[usb.KEY], ['allow id 1234:5678 name "It\'s"'])
        null = usb.add_rules_to_config('a: 1\n' + usb.KEY + ': null\nb: 2', entries)
        self.assertEqual(usb.load_yaml(null)[usb.KEY], ['allow id 1234:5678 name "It\'s"'])
        spaced = usb.add_rules_to_config(usb.KEY + ': [ ]\n', entries)
        self.assertEqual(usb.load_yaml(spaced)[usb.KEY], ['allow id 1234:5678 name "It\'s"'])
        gap = usb.add_rules_to_config(usb.KEY + ":\n  - 'allow id 1:1'\n# keep\n  - 'allow id 2:2'\nb: 2\n", entries)
        self.assertEqual(usb.load_yaml(gap)[usb.KEY], ['allow id 1:1', 'allow id 2:2', 'allow id 1234:5678 name "It\'s"'])
        missing = usb.add_rules_to_config('a: 1', entries)
        self.assertEqual(usb.load_yaml(missing), {'a': 1, usb.KEY: ['allow id 1234:5678 name "It\'s"']})
        with self.assertRaises(ValueError):
            usb.add_rules_to_config(usb.KEY + ': ["x"]\n', entries)

    def test_unsafe_tag_config_still_parses(self):
        text = 'dotfiles_goprivate: !unsafe "a,b"\n' + usb.KEY + ':\n  - "allow id 1:2"\n'
        out = usb.add_rules_to_config(text, [('allow id 3:4', 'x')])
        self.assertEqual(usb.load_yaml(out)[usb.KEY], ['allow id 1:2', 'allow id 3:4'])

    def test_main_without_usbguard_saves_uncovered_devices_only(self):
        devices = [
            {'number': None, 'target': 'present', 'id': '1d6b:0002', 'name': 'xHCI Host Controller', 'interfaces': '09:00:00'},
            {'number': None, 'target': 'present', 'id': '10ab:9309', 'name': '', 'interfaces': 'e0:01:01'},
            {'number': None, 'target': 'present', 'id': '2109:0817', 'name': 'USB3.0 Hub', 'interfaces': '09:00:00'},
        ]
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.yml'
            config.write_text(usb.KEY + ':\n  - "allow id 10ab:9309"\n')
            config.chmod(0o600)
            with mock.patch.object(usb, 'usbguard_active', return_value=False), \
                    mock.patch.object(usb, 'read_sysfs', return_value=devices), \
                    mock.patch('builtins.print'):
                self.assertEqual(usb.main(['--config', str(config), '--yes']), 0)
            rules = usb.load_yaml(config.read_text())[usb.KEY]
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(rules, ['allow id 10ab:9309',
                                 'allow id 2109:0817 name "USB3.0 Hub" with-interface 09:00:00'])

    def test_main_with_usbguard_allows_blocked_devices_and_hubs_children(self):
        rounds = [[usb.parse_device_line('3: block id 2109:0817 name "USB3.0 Hub" with-interface 09:00:00')],
                  [usb.parse_device_line(LINE)], []]
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.yml'
            config.write_text('a: 1\n')
            with mock.patch.object(usb, 'usbguard_active', return_value=True), \
                    mock.patch.object(usb, 'blocked_devices', side_effect=rounds), \
                    mock.patch.object(usb.subprocess, 'run') as run, \
                    mock.patch.object(usb.time, 'sleep'), \
                    mock.patch('builtins.print'):
                self.assertEqual(usb.main(['--config', str(config), '--yes']), 0)
            rules = usb.load_yaml(config.read_text())[usb.KEY]
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [['sudo', 'usbguard', 'allow-device', '3'], ['sudo', 'usbguard', 'allow-device', '7']])
        self.assertEqual(len(rules), 2)

    def test_column_zero_block_list_gets_column_zero_item(self):
        text = usb.KEY + ':\n- \'allow id 1:2\'\nb: 2\n'
        out = usb.add_rules_to_config(text, [('allow id 3:4', 'x')])
        self.assertEqual(usb.load_yaml(out)[usb.KEY], ['allow id 1:2', 'allow id 3:4'])
        self.assertEqual(usb.load_yaml(out)['b'], 2)
        self.assertIn('\n- \'allow id 3:4\'', out)

    def test_allow_failure_saves_rules_for_already_allowed_devices(self):
        rounds = [[usb.parse_device_line('3: block id 2109:0817 name "Hub" with-interface 09:00:00'),
                   usb.parse_device_line(LINE)]]
        err = usb.subprocess.CalledProcessError(1, 'usbguard')
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.yml'
            config.write_text('a: 1\n')
            with mock.patch.object(usb, 'usbguard_active', return_value=True), \
                    mock.patch.object(usb, 'blocked_devices', side_effect=rounds), \
                    mock.patch.object(usb.subprocess, 'run', side_effect=[mock.Mock(), err]), \
                    mock.patch.object(usb.sys, 'argv', ['usb-add.py', '--config', str(config), '--yes']), \
                    mock.patch('builtins.print'):
                with self.assertRaises(SystemExit) as ctx:
                    usb.run()
            rules = usb.load_yaml(config.read_text())[usb.KEY]
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertEqual(len(rules), 1)
        self.assertIn('2109:0817', rules[0])

    def test_config_edited_during_the_prompt_is_never_overwritten(self):
        device = {'number': None, 'target': 'present', 'id': '2109:0817', 'name': '', 'interfaces': ''}
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.yml'
            config.write_text('a: 1\n')

            def edit_then_accept(_prompt):
                config.write_text('a: 1\nedited: true\n')  # the owner saves config.yml in an editor meanwhile
                return 'y'
            with mock.patch.object(usb, 'usbguard_active', return_value=False), \
                    mock.patch.object(usb, 'read_sysfs', return_value=[device]), \
                    mock.patch('builtins.input', side_effect=edit_then_accept), \
                    mock.patch.object(usb.sys, 'argv', ['usb-add.py', '--config', str(config)]), \
                    mock.patch('builtins.print') as shown:
                with self.assertRaises(SystemExit) as ctx:
                    usb.run()
            self.assertEqual(config.read_text(), 'a: 1\nedited: true\n')
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ['config.yml'])  # no temp file left
        self.assertIn('changed while make usb-add ran', str(ctx.exception.code))
        printed = ' '.join(str(a) for c in shown.call_args_list for a in c.args)
        self.assertIn("'allow id 2109:0817'", printed)  # the rule to add by hand

    def test_declining_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.yml'
            config.write_text('a: 1\n')
            device = {'number': None, 'target': 'present', 'id': '2109:0817', 'name': '', 'interfaces': ''}
            with mock.patch.object(usb, 'usbguard_active', return_value=False), \
                    mock.patch.object(usb, 'read_sysfs', return_value=[device]), \
                    mock.patch('builtins.input', return_value='n'), \
                    mock.patch('builtins.print'):
                usb.main(['--config', str(config)])
            self.assertEqual(config.read_text(), 'a: 1\n')


if __name__ == '__main__':
    unittest.main()
