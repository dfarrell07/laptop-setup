#!/usr/bin/env python3
"""The repository's scheduled prompts and the catalogs stage-delegate-cron.py makes from them."""
import contextlib
import importlib.util
import io
from pathlib import Path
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
    'Read only: change nothing outside $TMPDIR. No network, no web search and no `gh`, even where the run offers them.',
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


class PlanTests(unittest.TestCase):
    def test_each_prompt_is_scheduled_exactly_once_across_the_two_machines(self):
        scheduled = []
        for machine in ('linux', 'macos'):
            tasks, filler = stage.plan(machine)
            scheduled += [path for _, _, path in tasks] + filler
        self.assertEqual(sorted(scheduled), FILES)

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
            self.assertEqual(catalog['settings']['elastic']['enabled'], machine == 'linux')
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

    def test_an_empty_folder_reports_every_file_as_missing(self):
        code, lines = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), len(stage.render('linux')))


if __name__ == '__main__':
    unittest.main()
