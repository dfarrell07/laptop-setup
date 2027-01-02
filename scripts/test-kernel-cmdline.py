#!/usr/bin/env python3
"""Exercise the production compiler for both persistent boot argument sources."""
import importlib.util
import json
from pathlib import Path
import shlex
import unittest
from unittest.mock import patch

import jinja2
import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('kernel_cmdline', ROOT / 'roles/system/files/kernel-cmdline.py')
compiler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compiler)


class KernelCmdlineTests(unittest.TestCase):
    def settings(self, mode='integrity', processor='amd', free=True, passthrough=False):
        return {'lockdown': mode, 'amd': processor == 'amd', 'intel': processor == 'intel',
                'init_on_free': free, 'passthrough': passthrough, 'remove_luks_key': False,
                'luks_discards': False}

    def test_both_boot_sources_and_repeat(self):
        for mode, processor, free, passthrough in [('integrity', 'amd', True, False),
                                                 ('confidentiality', 'intel', True, True),
                                                 ('none', 'amd', False, False),
                                                 ('', 'intel', False, False)]:
            with self.subTest(mode=mode, processor=processor):
                settings = self.settings(mode, processor, free, passthrough)
                original = 'root=UUID=fixture ro rd.luks.uuid=preserve vsyscall=emulate init_on_free=0 lockdown=none iommu=pt'
                merged = compiler.merge_arguments(original, settings)
                arguments = shlex.split(merged)
                self.assertIn('root=UUID=fixture', arguments)
                self.assertIn('rd.luks.uuid=preserve', arguments)
                self.assertIn('vsyscall=none', arguments)
                self.assertNotIn('vsyscall=emulate', arguments)
                self.assertIn('page_alloc.shuffle=1', arguments)
                self.assertEqual([v for v in arguments if v.startswith('lockdown=')], ['lockdown=' + mode] if mode else [])
                self.assertEqual('intel_iommu=on' in arguments, processor == 'intel')
                self.assertNotIn('amd_iommu=on', arguments)
                self.assertEqual('iommu=pt' in arguments, passthrough)
                self.assertEqual('init_on_free=1' in arguments, free)
                if free:
                    self.assertNotIn('init_on_free=0', arguments)
                self.assertEqual(compiler.merge_arguments(merged, settings), merged)
                grub = '# retain site settings\nGRUB_TIMEOUT=5\nGRUB_CMDLINE_LINUX="' + original + '"\n'
                result = compiler.merge_grub(grub, settings)
                self.assertIn('GRUB_TIMEOUT=5', result)
                self.assertIn('GRUB_CMDLINE_LINUX="' + merged + '"', result)
                self.assertEqual(compiler.merge_grub(result, settings), result)

    def test_preserve_grub_regenerated_argument_order(self):
        text = ('root=UUID=fixture ro rootflags=subvol=root lockdown=integrity '
                'vsyscall=none init_on_free=1 page_alloc.shuffle=1 '
                'no_timer_check console=tty1 console=ttyS0,115200n8 rootflags=subvol=root')
        self.assertEqual(compiler.merge_arguments(text, self.settings()), text)
        changed = text.replace('lockdown=integrity', 'lockdown=none')
        restored = shlex.split(compiler.merge_arguments(changed, self.settings()))
        self.assertIn('lockdown=integrity', restored)
        self.assertNotIn('lockdown=none', restored)
        duplicate = text + ' lockdown=none'
        self.assertNotIn('lockdown=none', compiler.merge_arguments(duplicate, self.settings()))

    def test_drops_invalid_amd_iommu_on_only(self):
        merged = shlex.split(compiler.merge_arguments('root=UUID=fixture amd_iommu=on amd_iommu=force_isolation', self.settings()))
        self.assertNotIn('amd_iommu=on', merged)
        self.assertIn('amd_iommu=force_isolation', merged)

    def test_preserve_quoted_values_and_variables(self):
        text = 'root=UUID=fixture foo="keep these spaces" $tuned_params rd.luks.key=/private/key'
        settings = self.settings()
        merged = compiler.merge_arguments(text, settings)
        self.assertIn('foo="keep these spaces"', merged)
        self.assertIn('$tuned_params', merged)
        self.assertIn('rd.luks.key=/private/key', merged)
        settings['remove_luks_key'] = True
        self.assertNotIn('rd.luks.key=', compiler.merge_arguments(text, settings))
        for malformed in ['foo="unterminated', 'foo=bare\\']:
            with self.assertRaises(ValueError):
                compiler.merge_arguments(malformed, settings)

    def test_luks_discards_follow_policy(self):
        text = 'root=UUID=fixture rd.luks.allow-discards rd.luks.options=discard rd.luks.options=tpm2-device=auto'
        settings = self.settings()
        merged = shlex.split(compiler.merge_arguments(text, settings))
        self.assertNotIn('rd.luks.allow-discards', merged)
        self.assertNotIn('rd.luks.options=discard', merged)
        self.assertIn('rd.luks.options=tpm2-device=auto', merged)
        settings['luks_discards'] = True
        kept = shlex.split(compiler.merge_arguments(text, settings))
        self.assertIn('rd.luks.allow-discards', kept)
        self.assertIn('rd.luks.options=discard', kept)

    def test_luks_discard_removed_from_option_lists(self):
        settings = self.settings()
        merged = shlex.split(compiler.merge_arguments(
            'root=UUID=fixture rd.luks.options=discard,tpm2-device=auto', settings))
        self.assertIn('rd.luks.options=tpm2-device=auto', merged)
        merged = shlex.split(compiler.merge_arguments(
            'root=UUID=fixture rd.luks.options=tpm2-device=auto,discard,x', settings))
        self.assertIn('rd.luks.options=tpm2-device=auto,x', merged)
        merged = shlex.split(compiler.merge_arguments(
            'root=UUID=fixture rd.luks.options=discard,discard', settings))
        self.assertFalse([t for t in merged if t.startswith('rd.luks.options')])
        settings['luks_discards'] = True
        kept = shlex.split(compiler.merge_arguments(
            'root=UUID=fixture rd.luks.options=discard,tpm2-device=auto', settings))
        self.assertIn('rd.luks.options=discard,tpm2-device=auto', kept)

    def test_summary_redacts_key_references(self):
        before = 'root=UUID=fixture rd.luks.key=uuid=/keyfile:UUID=other rd.luks.allow-discards'
        after = compiler.merge_arguments(before, dict(self.settings(), remove_luks_key=True))
        summary = compiler.summarize(before, after)
        self.assertIn('rd.luks.key=<redacted>', summary['removed'])
        self.assertIn('rd.luks.allow-discards', summary['removed'])
        self.assertIn('lockdown=integrity', summary['added'])
        self.assertNotIn('keyfile', ' '.join(summary['added'] + summary['removed']))

    def test_validate_before_every_grubby_update(self):
        with self.assertRaises(ValueError):
            compiler.merge_grub('GRUB_CMDLINE_LINUX="ro \\\nquiet"\n', self.settings())
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/kernel_lockdown.yml').read_text())
        block = next(t for t in tasks if 'block' in t)
        steps = block['block']
        compile_index = next(i for i, t in enumerate(steps) if t.get('register') == 'system_boot_sources')
        updates = [(i, t['ansible.builtin.command']) for i, t in enumerate(steps)
                   if 'grubby ' in str(t.get('ansible.builtin.command', {})) or
                   'grubby' in t.get('ansible.builtin.command', {}).get('argv', [])]
        self.assertTrue(updates)
        for i, args in updates:
            if args.get('cmd') == 'grubby --help':
                continue
            self.assertLess(compile_index, i)
            for help_text in ('--no-etc-grub-update', 'older version'):
                variables = dict(system_kernel_lockdown='integrity', _grubby_help={'stdout': help_text, 'rc': 0})
                env = jinja2.Environment(undefined=jinja2.StrictUndefined)
                variables['_grubby_update'] = env.from_string(block['vars']['_grubby_update']).render(variables)
                command = env.from_string(args['cmd']).render(variables)
                self.assertIn('--update-kernel=ALL', shlex.split(command))
                self.assertEqual('--no-etc-grub-update' in shlex.split(command), help_text.startswith('--no-'))

    def test_secure_boot_probe_and_warning_keep_their_scope(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/kernel_lockdown.yml').read_text())
        block = next(t for t in tasks if 'block' in t)
        self.assertEqual(block['when'], 'not csb_rhel')
        self.assertEqual(block['block'][0]['register'], 'system_sb_state_result')
        self.assertIn('Secure Boot', block['block'][1]['name'])

    def test_kernel_copy_only_reads_grubby_seed_for_missing_file(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/kernel_lockdown.yml').read_text())
        steps = next(t['block'] for t in tasks if 'block' in t)
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters['from_json'] = json.loads
        original = r'root=LABEL=System\x20Root ro'
        for existed in (True, False):
            results = dict(is_dnf=True, system_is_container=False)
            current = original if existed else None
            reads = []
            for step in steps:
                command = step.get('ansible.builtin.command', {})
                if 'kernel-cmdline.py' in str(command):
                    results[step['register']] = {'skipped': True}
                    if env.compile_expression(step['when'])(**results):
                        reads.append(current)
                        with patch.object(compiler, 'Path') as path, patch.object(compiler, 'read_config') as read, \
                                patch.object(compiler.sys, 'argv', ['compiler', json.dumps(self.settings())]), patch('builtins.print') as output:
                            path.return_value.exists.return_value = current is not None
                            path.return_value.is_symlink.return_value = False
                            path.return_value.read_text.return_value = 'root=running'
                            read.side_effect = [(current, '0600' if current == original else '0644'), ('', '0644')]
                            compiler.main()
                            results[step['register']] = dict(stdout=output.call_args.args[0])
                if '_grubby_update' in command.get('cmd', ''):
                    current = original.replace(chr(92), '') if existed else 'root=bls ro'
                copy = step.get('ansible.builtin.copy', {})
                if copy.get('dest') == '/etc/kernel/cmdline':
                    for key, value in step.get('vars', {}).items():
                        results[key] = env.compile_expression(value[2:-2])(**results)
                    break
            expected = original if existed else 'root=bls ro'
            self.assertEqual(env.from_string(copy['content']).render(results), compiler.merge_arguments(expected, self.settings()) + '\n')
            self.assertEqual(env.from_string(copy['mode']).render(results), '0600' if existed else '0644')
            self.assertEqual(reads, [original] if existed else [None, 'root=bls ro'])

    def test_reject_unquoted_or_duplicate_grub_sources(self):
        for value in ['GRUB_CMDLINE_LINUX=bare\n', 'GRUB_CMDLINE_LINUX="a"\nGRUB_CMDLINE_LINUX="b"\n']:
            with self.assertRaises(ValueError):
                compiler.merge_grub(value, self.settings())

    def test_preflight_refuses_grubby_sed_unsafe_arguments_before_first_write(self):
        import tempfile
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/kernel_lockdown.yml').read_text())
        steps = next(t['block'] for t in tasks if 'block' in t)
        compile_index = next(i for i, t in enumerate(steps) if t.get('register') == 'system_boot_sources')
        first_grubby = next(i for i, t in enumerate(steps)
                            if '_grubby_update' in str(t.get('ansible.builtin.command', {}).get('cmd', '')))
        guard = next((i for i, t in enumerate(steps)
                      if 'ansible.builtin.assert' in t and 'grubby_unsafe' in str(t['ansible.builtin.assert'])), None)
        self.assertIsNotNone(guard, 'Missing kernel preflight assertion for grubby_unsafe')
        self.assertLess(compile_index, guard)
        self.assertLess(guard, first_grubby)
        self.assertFalse(steps[guard].get('no_log', False))

        pending_info = 'index=0\nkernel="/boot/vmlinuz-1"\nargs="ro quiet"\nroot="UUID=fixture"\n'
        applied_info = ('index=0\nkernel="/boot/vmlinuz-1"\n'
                        'args="ro quiet lockdown=integrity vsyscall=none init_on_free=1 page_alloc.shuffle=1"\n'
                        'root="UUID=fixture"\n')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cmdline = root / 'cmdline'
            grub = root / 'grub'
            bls = root / 'entries'
            bls.mkdir()
            entry = bls / 'default.conf'
            grubenv = root / 'grubenv'

            def reset_clean():
                cmdline.write_text('root=UUID=fixture ro quiet\n')
                grub.write_text('# comment with & and \\\nGRUB_DISTRIBUTOR="A & B"\nGRUB_CMDLINE_LINUX="ro quiet"\n')
                entry.write_text('title Fedora & Friends\noptions root=UUID=fixture ro quiet\n')
                grubenv.write_text('# GRUB Environment Block\nkernelopts=root=UUID=fixture ro quiet\n')

            def check(info=pending_info, active=True, no_etc_grub=True):
                settings = dict(self.settings(), grubby_active=active, grubby_info=info, grubby_no_etc_grub=no_etc_grub)
                return compiler.grubby_unsafe_sources(
                    settings, kernel_text=cmdline.read_text() if cmdline.exists() else None,
                    grub_cmdline=compiler.extract_grub_cmdline(grub.read_text()) if grub.exists() else None,
                    bls_dir=bls, grubenv=grubenv)

            reset_clean()
            self.assertEqual(check(), [])

            # /etc/kernel/cmdline is read via `read` without -r (mangles '\') and echoed directly (keeps '&').
            with self.subTest(source='cmdline', bad='foo=a&b'):
                reset_clean()
                cmdline.write_text('foo=a&b ro\n')
                self.assertEqual(check(), [])

            with self.subTest(source='cmdline', bad=r'root=LABEL=System\x20Root'):
                reset_clean()
                cmdline.write_text(r'root=LABEL=System\x20Root ro' + '\n')
                self.assertIn('/etc/kernel/cmdline', check())
                self.assertEqual(check(info=applied_info), [])
                self.assertEqual(check(active=False), [])

            for bad in ('foo=a&b', r'root=LABEL=System\x20Root'):
                with self.subTest(source='bls', bad=bad):
                    reset_clean()
                    entry.write_text(f'title Fedora\noptions {bad} ro\n')
                    self.assertIn(str(entry), check())
                    self.assertEqual(check(info=applied_info), [])

                with self.subTest(source='grubenv', bad=bad):
                    reset_clean()
                    grubenv.write_text(f'# GRUB Environment Block\nkernelopts={bad} ro\n')
                    self.assertIn(str(grubenv), check())

                with self.subTest(source='grub_default', bad=bad):
                    reset_clean()
                    grub.write_text(f'GRUB_CMDLINE_LINUX="{bad} ro"\n')
                    self.assertEqual(check(no_etc_grub=True), [])
                    self.assertIn('/etc/default/grub', check(no_etc_grub=False))

                with self.subTest(source='grubby_info', bad=bad):
                    reset_clean()
                    info = f'index=0\nkernel="/boot/vmlinuz-1"\nargs="{bad} ro"\nroot="UUID=fixture"\n'
                    self.assertIn('grubby --info=DEFAULT', check(info=info))

            # Verify the production assert expression fails closed and never leaks boot argument values.
            env = jinja2.Environment(undefined=jinja2.StrictUndefined)
            env.filters['from_json'] = json.loads
            assert_args = steps[guard]['ansible.builtin.assert']
            payload = dict(system_boot_sources=dict(stdout=json.dumps(dict(grubby_unsafe=['/etc/kernel/cmdline']))))
            self.assertFalse(env.compile_expression(assert_args['that'])(**payload))
            rendered_msg = env.from_string(assert_args['fail_msg']).render(payload)
            self.assertIn('/etc/kernel/cmdline', rendered_msg)
            self.assertIn('&', rendered_msg)
            payload_ok = dict(system_boot_sources=dict(stdout=json.dumps(dict(grubby_unsafe=[]))))
            self.assertTrue(env.compile_expression(assert_args['that'])(**payload_ok))


if __name__ == '__main__':
    unittest.main()
