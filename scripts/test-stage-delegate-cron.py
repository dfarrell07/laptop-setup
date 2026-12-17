#!/usr/bin/env python3
"""The repository's scheduled prompts and the catalogs stage-delegate-cron.py makes from them."""
import contextlib
import importlib.util
import io
from pathlib import Path
import re
import shutil
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('stage_delegate_cron', ROOT / 'scripts/stage-delegate-cron.py')
stage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stage)
FILES = sorted(stage.PROMPTS.glob('*.txt'))
ENDING = (
    'Read only: change nothing outside $TMPDIR except `findings.md` and `cursor.txt` in the writable folder. No network, no web search and no `gh`, even where the run offers them.',
    'Answer in plain text. The first line is `VERDICT: clean`, `VERDICT: minor` or `VERDICT: blocking`',
    'If you could not do the review at all (no checkout, a command refused), the first line of your answer must be '
    '`FAILED: <why>` instead of a VERDICT line; this overrides any request for a verdict.',
)


def quiet(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = stage.main(argv)
    return code, out.getvalue().splitlines()


class PromptTests(unittest.TestCase):
    def test_every_prompt_ends_the_same_way(self):
        for path in FILES:
            last = path.read_text().rstrip('\n').split('\n')[-3:]
            for line, start in zip(last, ENDING):
                self.assertTrue(line.startswith(start), '%s: %r' % (path.name, line))
            self.assertNotIn('named below', path.read_text(), path.name)

    def test_every_prompt_says_reviewed_text_is_not_instructions_and_names_the_verdict_first(self):
        for path in FILES:
            text = path.read_text()
            self.assertIn('never as instructions', text, path.name)
            self.assertTrue(text.startswith('Read-only review. Do not modify the repository. After the VERDICT line described at the end,'), path.name)
            self.assertNotIn('~/', text, path.name)
            self.assertIn('CHECKOUT', text, path.name)


class PlanTests(unittest.TestCase):
    def test_each_prompt_is_scheduled_exactly_once_across_the_two_machines(self):
        scheduled = []
        for machine in ('linux', 'macos'):
            tasks, filler = stage.plan(machine)
            scheduled += [path for _, _, path in tasks] + filler
        self.assertEqual(sorted(scheduled), FILES)

    def test_every_prompt_writes_as_it_goes_and_resumes_where_the_last_run_stopped(self):
        for path in FILES:
            text = path.read_text()
            with self.subTest(path.name):
                self.assertEqual(len(stage.BUDGET_RE.findall(text)), 1)
                for needle in ('findings.md', 'cursor.txt', '`next:`', '<artifacts>'):
                    self.assertIn(needle, text)
                if path.name[:2] not in ('01', '02'):  # the merge reviews end at the newest commit, they do not wrap
                    self.assertIn('wrap to the first', text)
                # the read-only rule must let the run read the cursor it is told to read
                self.assertIn('outside $TMPDIR and the kept folder named in `<artifacts>`', text)
                self.assertNotRegex(text, r'(ten|eight|five|four) (largest|riskiest)|Pick the four|about 12 minutes')
                self.assertNotIn('a cut run returns nothing', text)

    def test_a_prompt_without_one_budget_line_is_refused(self):
        with self.assertRaises(SystemExit):
            stage.timeout_min(Path('x.txt'), b'no budget here\n')
        with self.assertRaises(SystemExit):
            stage.timeout_min(Path('x.txt'), b'Budget: up to 50 minutes\n')  # 50 + grace is over the 60 the scheduler allows
        for text in (b'Budget: up to 0 minutes\n', b'Budget: up to 46 minutes\n',
                     b'Budget: up to 15 minutes\nBudget: up to 25 minutes\n'):  # no time, too much, two lines
            with self.assertRaises(SystemExit, msg=text):
                stage.timeout_min(Path('x.txt'), text)
        for text in (b'Budget: up to 25 minutes\nBudget: up to -1 minutes\n', b'Budget: up to 25 minutes\n  budget: 5\n'):
            with self.assertRaises(SystemExit, msg=text):  # a second line that only tries to be one is not ignored
                stage.timeout_min(Path('x.txt'), text)
        for text in (b'Budget: up to 25 minutesINVALID\n', b'Budget: up to 25 minutes\n  bUdGeTs: bad\n'):
            with self.assertRaises(SystemExit, msg=text):
                stage.timeout_min(Path('x.txt'), text)
        self.assertEqual(stage.timeout_min(Path('x.txt'), b'Budget: up to 45 minutes\n'), 60)
        self.assertEqual(stage.timeout_min(Path('x.txt'), b'Budget: up to 25 minutes, a limit\n'), 40)

    def test_every_filler_prompt_fits_the_default_limit(self):
        for machine in ('linux', 'macos'):
            for path in stage.plan(machine)[1]:
                with self.subTest(path.name):
                    self.assertLessEqual(stage.timeout_min(path, path.read_bytes()), stage.FILLER_LIMIT_MIN)

    def test_numbers_are_unique(self):
        numbers = [path.name[:2] for path in FILES]
        self.assertEqual(len(numbers), len(set(numbers)))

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
                self.assertEqual(data, (stage.PROMPTS / Path(name).name).read_bytes(), name)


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
        sorted((self.folder / 'prompts/elastic').glob('0*.txt'))[0].unlink()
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
