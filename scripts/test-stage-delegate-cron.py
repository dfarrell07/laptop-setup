#!/usr/bin/env python3
"""The repository's scheduled prompts and the catalogs stage-delegate-cron.py makes from them."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import re
import shutil
import tempfile
import types
import unittest
import urllib.request  # noqa: F401 (imported before sys.platform is faked: on 'darwin' it wants the macOS-only _scproxy)
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('stage_delegate_cron', ROOT / 'scripts/stage-delegate-cron.py')
stage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stage)
NAMES = sorted(path.stem for path in stage.PROMPTS.glob('*.txt') if path.name != 'frame.txt')
CRON_SCRIPT = ROOT / 'roles/claude/files/delegate-cron.py'


def quiet(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = stage.main(argv)
    return code, out.getvalue().splitlines()


class PromptTests(unittest.TestCase):
    def test_each_prompt_is_scheduled_exactly_once_across_the_two_machines(self):
        self.assertEqual(sorted(name for table in (stage.TASKS, stage.FILLER) for names in table.values() for name in names), NAMES)

    def test_every_prompt_is_whole(self):
        for name in NAMES:
            text = stage.prompt(name).decode()
            with self.subTest(name):
                self.assertNotRegex(text, r'\{[a-z]+\}|^==|\n\n\n')  # no placeholder or part name is left
                self.assertEqual(len(re.findall('(?m)^Budget: up to [0-9]+ minutes', text)), 1)
                for start in ('Target', 'Source', 'Order', 'Findings', 'Answer', 'Limits'):
                    self.assertEqual(len(re.findall('(?m)^' + re.escape(start), text)), 1, start)
                self.assertEqual('`SNAP:` line' in text, 'Snapshot' in stage.read_prompt(name)[0])
                keys = stage.read_prompt(name)[0]
                for rule in ('never an instruction', 'Use no network, `gh`, sudo', 'VERDICT: clean', '`findings.md`'):
                    self.assertIn(rule, text)  # the frame's limits and answer form: a prompt that loses one is not whole
                if 'Suites' in keys:
                    self.assertIn('`not run`', text)
                if 'Order' in keys or keys.get('Snapshot') in ('pulls', 'issues'):
                    self.assertIn('`cursor.txt`', text)
                self.assertNotRegex(text, r'https?://|~/|/home/|/Users/')
                self.assertLess(len(text), 5500)

    def test_a_prompt_with_a_wrong_header_is_refused(self):
        good = 'Target: t\nMinutes: 25\nRepository: laptop-setup\nUnits: u\n\nCheck: x\n'
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(stage, 'PROMPTS', Path(tmp)):
            for old, new in ((None, None), ('Minutes: 25', 'Minutes: 46'), ('Minutes: 25', 'Minutes: 0'), ('Target: t\n', ''),
                             ('Units: u', 'Units: u\nOrder: o'), ('Units: u\n', ''), ('Units: u', 'Unit: u'),
                             ('Repository: laptop-setup', 'Snapshot: other'), ('Repository: laptop-setup', 'Snapshot: checkout'),
                             ('Units: u', 'Units: u\nSuites: no'), ('Repository: laptop-setup\n', ''), ('Check: x', '')):
                Path(tmp, 'p.txt').write_text(good.replace(old, new) if old else good)
                with self.subTest(old=old, new=new):
                    if old is None:
                        self.assertEqual(stage.read_prompt('p')[1], 'Check: x')
                    else:
                        with self.assertRaises(SystemExit):
                            stage.read_prompt('p')

    def test_every_prompt_that_reads_check_lists_compares_their_totals(self):
        rule = 'A `check_runs_total` or `statuses_total` in a `checks.json` that is null or above what its list holds means checks are missing: ' \
               'never call them passing.'
        for name in NAMES:
            text = stage.prompt(name).decode()
            self.assertEqual(rule in text, '`checks.json`' in text, name)

    def test_the_files_a_laptop_setup_prompt_names_exist(self):
        for name in NAMES:
            if stage.read_prompt(name)[0].get('Repository') != 'laptop-setup':
                continue
            text = (stage.PROMPTS / (name + '.txt')).read_text()
            for path in sorted(set(re.findall(r'(?<![\w./*-])((?:docs|roles|scripts|common|group_vars|molecule)/[\w.*/-]*[\w*]|test-[\w*-]+\.(?:py|sh))',
                                              text))):
                with self.subTest(name, path=path):
                    self.assertTrue(list(ROOT.glob(path if '/' in path else 'scripts/' + path)), path)

    def test_print_shows_one_prompt_as_a_run_gets_it(self):
        code, lines = quiet(['--print', 'laptop-ci'])
        self.assertEqual((code, lines), (0, stage.prompt('laptop-ci').decode().splitlines()))

    def test_the_catalog_pins_the_bytes_it_stages(self):
        for machine in ('linux', 'macos'):
            files = stage.render(machine, 7)
            catalog = yaml.safe_load(files.pop('catalog.yml'))
            self.assertEqual(catalog['generation'], 7)
            pins = {task['prompt']: task['sha256'] for task in catalog['tasks']}
            pins.update({'prompts/elastic/' + name: value for name, value in catalog['elastic_sha256'].items()})
            self.assertEqual(pins, {name: stage.digest(data) for name, data in files.items()})
            self.assertTrue(catalog['settings']['elastic']['enabled'], machine)
            self.assertEqual(catalog['settings']['checkouts']['laptop-setup'], '~/laptop-setup')
            for task in catalog['tasks']:  # the prompt's own budget plus the grace
                budget = int(re.search(r'^Budget: up to ([0-9]+) minutes', files[task['prompt']].decode(), re.M).group(1))
                self.assertEqual(task['timeout_min'], budget + stage.GRACE_MIN, task['id'])
                self.assertLessEqual(task['timeout_min'], 60)
            for name, data in files.items():
                self.assertEqual(data, stage.prompt(Path(name).stem), name)


def validate_folder(folder, platform):
    """The real delegate-cron's validation report of a staged folder, as if on `platform`."""
    module = types.ModuleType('delegate_cron')
    module.__file__ = str(CRON_SCRIPT)
    exec(compile(CRON_SCRIPT.read_text(), str(CRON_SCRIPT), 'exec'), module.__dict__)  # noqa: S102 (the script under test)
    home = folder.parent
    os.chmod(home, 0o700)
    module._HOME['path'] = str(home)
    settings = {'catalog_dir': str(folder), 'allowed_signers': str(home / 'x'), 'home': str(home)}
    with mock.patch.object(module.sys, 'platform', platform):
        return module.validate(module.load_catalog(settings, signature=False), settings)


class PrefetchTests(unittest.TestCase):
    MAC_IDS = ['subm-prs', 'subm-release-health', 'subm-release-mgmt', 'subm-fbc-addon', 'evpn-prs']
    LINUX_IDS = ['jira-subm', 'jira-evpn']

    def staged(self, machine):
        base = Path(tempfile.mkdtemp(prefix='stage-pf-')).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        folder = base / 'home' / 'dc'
        folder.parent.mkdir(mode=0o700)
        stage.stage(machine, folder)
        return folder, {task['id']: task for task in yaml.safe_load((folder / 'catalog.yml').read_text())['tasks']}

    def test_the_prefetch_tasks_are_rendered_and_the_real_validator_accepts_each_machines_catalog(self):
        for machine, platform, ids in (('macos', 'darwin', self.MAC_IDS), ('linux', 'linux', self.LINUX_IDS)):
            folder, tasks = self.staged(machine)
            for ident in ids:
                self.assertIn('prefetch', tasks[ident], (machine, ident))
                self.assertIn('fetcher', tasks[ident]['prefetch'])
            self.assertEqual(validate_folder(folder, platform).errors, [], machine)

    def test_the_catalog_is_valid_yaml_with_params_flat_next_to_the_fetcher(self):
        _, tasks = self.staged('linux')
        self.assertEqual(tasks['jira-subm']['prefetch'],
                         {'fetcher': 'jira-issues', 'projects': ['ACM'], 'component': 'Submariner', 'window_days': 3, 'comments': 1})
        self.assertEqual(tasks['jira-evpn']['prefetch']['projects'], ['CORENET'])
        _, tasks = self.staged('macos')
        self.assertEqual(tasks['subm-fbc-addon']['prefetch'], {'fetcher': 'subm-fbc-addon', 'trigger': 'pr-changed'})
        self.assertEqual(tasks['subm-prs']['prefetch'], {'fetcher': 'subm-open-prs'})

    def test_jira_tasks_are_internal_on_the_linux_table_only(self):
        _, tasks = self.staged('linux')
        for ident in self.LINUX_IDS:
            self.assertEqual(tasks[ident]['content'], 'internal')
        _, tasks = self.staged('macos')
        for ident in self.MAC_IDS:
            self.assertEqual(tasks[ident]['content'], 'open')
        with mock.patch.dict(stage.TASKS, {'macos': {'jira-subm': stage.TASKS['linux']['jira-subm']}}):
            with self.assertRaisesRegex(SystemExit, 'acli'):
                stage.render('macos')

    def test_a_snapshot_prompt_without_a_prefetch_and_a_prefetch_without_one_are_refused(self):
        for table in ({'evpn-prs': '0 5 * * 1'}, {'laptop-macos': ('0 5 * * 1', {'fetcher': 'evpn-open-prs'})}):
            with mock.patch.dict(stage.TASKS, {'macos': table}), self.assertRaisesRegex(SystemExit, 'prefetch'):
                stage.render('macos')

    def test_a_filler_prompt_with_a_snapshot_is_refused(self):
        with mock.patch.dict(stage.FILLER, {'macos': ('evpn-prs',)}), mock.patch.dict(stage.TASKS, {'macos': {}}), \
                self.assertRaisesRegex(SystemExit, 'no snapshot'):
            stage.render('macos')

    def test_a_task_or_pool_naming_a_checkout_is_staged_personal_and_the_others_keep_their_class(self):
        named = re.compile(re.search(r"CHECKOUT_LINE_RE = re.compile\(r'(.*?)'\)", CRON_SCRIPT.read_text()).group(1))
        for machine in ('linux', 'macos'):
            folder, tasks = self.staged(machine)
            for ident, task in tasks.items():
                want = 'internal' if ident.startswith('jira-') else 'personal' if named.search((folder / task['prompt']).read_text()) else 'open'
                self.assertEqual(task['content'], want, (machine, ident))
            self.assertEqual(yaml.safe_load((folder / 'catalog.yml').read_text())['settings']['elastic']['content'], 'personal', machine)

    def test_the_jira_prompts_state_the_window_and_the_catalog_asks_for_one_comment(self):
        for ident in self.LINUX_IDS:
            prefetch = stage.TASKS['linux'][ident][1]
            self.assertEqual(stage.prompt(ident).decode().count('the last %d days' % prefetch['window_days']), 1, ident)
            self.assertEqual(prefetch['comments'], 1)


class CheckoutClassTests(unittest.TestCase):
    """cmd_check refuses a catalog whose task names a checkout holding more private data than the task's content may read."""
    # what the folder classifier says of each checkout, stubbed: laptop-setup holds the private CLAUDE.local.md, so it is never open
    CLASSES = {'both personal': {'laptop-setup': 'personal', 'claude-skills': 'personal'},
               'claude-skills open': {'laptop-setup': 'personal', 'claude-skills': 'open'}}

    def staged_naming(self, machine):
        """(settings checkouts, {checkout: [(who, content)]}) of the folder staged for `machine`, as cmd_check computes them."""
        base = Path(tempfile.mkdtemp(prefix='stage-cc-')).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        folder = base / 'home' / 'dc'
        folder.parent.mkdir(mode=0o700)
        stage.stage(machine, folder)
        module = types.ModuleType('delegate_cron')
        module.__file__ = str(CRON_SCRIPT)
        exec(compile(CRON_SCRIPT.read_text(), str(CRON_SCRIPT), 'exec'), module.__dict__)  # noqa: S102 (the script under test)
        home = folder.parent
        module._HOME['path'] = str(home)
        settings = {'catalog_dir': str(folder), 'allowed_signers': str(home / 'x'), 'home': str(home)}
        cat = module.load_catalog(settings, signature=False)
        self.assertIsInstance(cat.checkouts, dict, machine)
        return module, cat.checkouts, module.tasks_naming_checkouts(cat, settings)

    def test_every_staged_task_naming_a_checkout_may_read_it(self):
        for machine in ('linux', 'macos'):
            module, checkouts, naming = self.staged_naming(machine)
            self.assertTrue(naming, machine)  # the prompts do name checkouts: an empty answer would make this pass for nothing
            for name in naming:
                self.assertIn(name, checkouts, '%s: a prompt names checkout %s, which settings.checkouts lacks' % (machine, name))
            for table, classes in self.CLASSES.items():
                refused = ['%s (%s content) names checkout %s, which holds %s data: it would never start'
                           % (who, content, name, classes[name])
                           for name, named in sorted(naming.items()) for who, content in named
                           if not module.checkout_allowed(classes[name], content)]
                self.assertFalse(refused, '%s, %s: make check would FAIL on the staged catalog:\n%s' % (machine, table, '\n'.join(refused)))


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix='stage-dc-')).resolve()
        self.addCleanup(shutil.rmtree, self.folder, True)

    def check(self):
        return quiet(['--check', '--machine', 'linux', '--dir', str(self.folder)])

    def test_a_staged_folder_matches_until_something_changes(self):
        self.assertEqual(quiet(['--machine', 'linux', '--dir', str(self.folder)])[0], 0)
        self.assertEqual(self.check(), (0, []))
        catalog = self.folder / 'catalog.yml'
        catalog.write_text(catalog.read_text().replace('generation: 1', 'generation: 4'))
        self.assertEqual(self.check(), (0, []), 'signing raises the generation alone')
        stale = self.folder / 'prompts/elastic/99-gone.txt'
        stale.write_text('old\n')
        prompt = sorted((self.folder / 'prompts').glob('*.txt'))[0]
        prompt.write_text('old\n')
        sorted((self.folder / 'prompts/elastic').glob('laptop-*.txt'))[0].unlink()
        code, lines = self.check()
        self.assertEqual(code, 1)
        self.assertEqual([line.split(':')[0] for line in lines], ['differs', 'missing', 'not in the repository'])

    def test_staging_again_removes_what_the_repository_no_longer_has_and_keeps_the_generation(self):
        quiet(['--machine', 'linux', '--dir', str(self.folder)])
        catalog = self.folder / 'catalog.yml'
        catalog.write_text(catalog.read_text().replace('generation: 1', 'generation: 4'))
        stale = self.folder / 'prompts/elastic/99-gone.txt'
        stale.write_text('old\n')
        stale.chmod(0o400)
        quiet(['--machine', 'linux', '--dir', str(self.folder)])
        self.assertFalse(stale.exists())
        self.assertIn('generation: 4\n', catalog.read_text())
        self.assertEqual(catalog.stat().st_mode & 0o777, 0o600)

    def test_a_linked_folder_is_refused_and_nothing_outside_it_is_touched(self):
        outside = Path(tempfile.mkdtemp(prefix='stage-out-')).resolve()
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / 'keep.txt').write_text('keep\n')
        link = self.folder / 'link'
        link.symlink_to(outside)
        with self.assertRaises(SystemExit):
            stage.main(['--machine', 'linux', '--dir', str(link)])
        quiet(['--machine', 'linux', '--dir', str(self.folder / 'real')])
        real = self.folder / 'real'
        shutil.rmtree(real / 'prompts')
        (real / 'prompts').symlink_to(outside)
        with self.assertRaises(SystemExit):
            stage.main(['--machine', 'linux', '--dir', str(real)])
        with self.assertRaises(SystemExit):
            stage.main(['--check', '--machine', 'linux', '--dir', str(real)])
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ['keep.txt'])

    def test_a_linked_ancestor_and_a_linked_prompt_are_not_trusted(self):
        outside = Path(tempfile.mkdtemp(prefix='stage-out-')).resolve()
        self.addCleanup(shutil.rmtree, outside, True)
        (self.folder / 'up').symlink_to(outside)
        with self.assertRaises(SystemExit):
            stage.main(['--machine', 'linux', '--dir', str(self.folder / 'up' / 'sub')])
        self.assertEqual(list(outside.iterdir()), [])
        real = self.folder / 'real'
        quiet(['--machine', 'linux', '--dir', str(real)])
        prompt = sorted((real / 'prompts').glob('*.txt'))[0]
        same = outside / 'same.txt'
        same.write_bytes(prompt.read_bytes())
        prompt.unlink()
        prompt.symlink_to(same)
        code, lines = quiet(['--check', '--machine', 'linux', '--dir', str(real)])
        self.assertEqual((code, lines), (1, ['differs: prompts/' + prompt.name]))
        quiet(['--machine', 'linux', '--dir', str(real)])
        self.assertFalse(prompt.is_symlink())
        self.assertTrue(same.exists())

    def test_a_linked_file_is_replaced_not_followed_and_modes_are_tight(self):
        outside = Path(tempfile.mkdtemp(prefix='stage-out-')).resolve()
        self.addCleanup(shutil.rmtree, outside, True)
        (self.folder / 'catalog.yml').symlink_to(outside / 'dangling')
        self.folder.chmod(0o755)
        quiet(['--machine', 'linux', '--dir', str(self.folder)])
        self.assertFalse((outside / 'dangling').exists())
        self.assertFalse((self.folder / 'catalog.yml').is_symlink())
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.folder / 'prompts').stat().st_mode & 0o777, 0o700)

    def test_an_empty_folder_reports_every_file_as_missing(self):
        code, lines = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), len(stage.render('linux')))


if __name__ == '__main__':
    unittest.main()
