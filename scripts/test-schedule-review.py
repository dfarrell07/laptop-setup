#!/usr/bin/env python3
"""scripts/schedule-review.py: the page's automatic checks, escaping, finding staleness and private output."""
import datetime
import hashlib
import importlib.util
import os
from pathlib import Path
import stat
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location('schedule_review', Path(__file__).resolve().parent / 'schedule-review.py')
review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(review)

NOW = datetime.datetime(2026, 1, 5, 12, 0)
GOOD = 'Read $SNAP/repo. Start with VERDICT: clean.\n<script>alert(1)</script>\n'
HOME = 'Find the checkout: ~/laptop-setup. Start with VERDICT: clean.\n'


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cron = self.root / 'staged/delegate-cron'
        (cron / 'prompts/elastic').mkdir(parents=True)
        (cron / 'prompts/good.txt').write_text(GOOD)
        (cron / 'prompts/home.txt').write_text(HOME)
        (cron / 'prompts/elastic/e.txt').write_text('list findings\n')
        (cron / 'catalog.yml').write_text(
            'version: 1\ngeneration: 1\nsettings:\n  max_runs: 2\n  elastic: {enabled: false, prompts: elastic}\ntasks:\n'
            f'  - {{id: good, cron: "30 6 * * 1-5", prompt: prompts/good.txt, sha256: {sha(GOOD)}, kind: review}}\n'
            f'  - {{id: home, cron: "0 3 * * 1", prompt: prompts/home.txt, sha256: {"a" * 64}, kind: review}}\n'
            '  - {id: gone, cron: "bad", prompt: ../../x, sha256: aa}\n'
            f'elastic_sha256:\n  e.txt: {sha("list findings" + chr(10))}\n')
        swarm = self.root / 'staged/swarm'
        swarm.mkdir()
        (swarm / 'swarm.yml').write_text('machines:\n  m1:\n    agents: []\n')

    def build(self, findings=''):
        path = self.root / 'findings.yml'
        path.write_text(findings)
        return review.build([('staged', self.root / 'staged')], path, NOW)

    def section(self, page, name):
        return page.split(f'<h3>{name} ', 1)[1].split('</section>', 1)[0]

    def test_invalid_prompt_never_displays_token(self):
        cron = self.root / 'staged/delegate-cron'
        (cron / 'github-token').write_text('secret-placeholder')
        cat = cron / 'catalog.yml'
        cat.write_text(cat.read_text().replace('prompts/good.txt', 'github-token'))
        self.assertNotIn('secret-placeholder', self.build()[0])

    def test_invalid_elastic_path_is_not_read(self):
        cron = self.root / 'staged/delegate-cron'
        cat = cron / 'catalog.yml'
        cat.write_text(cat.read_text().replace('prompts: elastic', 'prompts: elastic/private'))
        (cron / 'prompts/elastic/private').mkdir()
        (cron / 'prompts/elastic/private/e.txt').write_text('secret-placeholder')
        self.assertNotIn('secret-placeholder', self.build()[0])

    def test_scheduler_prompt_checks(self):
        cron = self.root / 'staged/delegate-cron'
        (cron / 'prompts/good.txt').write_text('CHECKOUT missing:')
        (cron / 'prompts/elastic/e.txt').unlink()
        cat = cron / 'catalog.yml'
        cat.write_text(cat.read_text().replace('enabled: false', 'enabled: true'))
        page, _ = self.build()
        self.assertIn('CHECKOUT missing, which settings.checkouts', self.section(page, 'good'))
        self.assertIn('holds no *.txt or *.md prompt', page)

    def test_stale_blocker_needs_review(self):
        page, lines = self.build('- {job: good, sha256: deadbeef, severity: blocking, text: old}')
        self.assertIn('0 from reviewers', lines[0])
        self.assertIn('1 stale', lines[0])
        self.assertIn('review again', self.section(page, 'good'))

    def test_checks(self):
        page, lines = self.build()
        self.assertIn('>ok</span>', self.section(page, 'good'))
        self.assertIn('about 5 runs a week', self.section(page, 'good'))
        home = self.section(page, 'home')
        self.assertIn('a confined run cannot see the home', home)
        self.assertIn('changed: sha256 is', home)
        gone = self.section(page, 'gone')
        self.assertIn('path leaves the folder', gone)
        self.assertIn('needs 5 fields', gone)
        self.assertIn('elastic/e.txt', page)
        self.assertIn('Filler prompts (1, off)', page)
        self.assertIn('lists no agent', page)
        self.assertIn('not signed', page)
        self.assertEqual(lines[0].split(':')[0], 'staged')

    def test_home_paths(self):
        for text in ('cd ~/x', 'cd /Users/a/x', 'cd $HOME/x', 'cd ${HOME}/x', 'see https://example.com/home/page'):
            (self.root / 'staged/delegate-cron/prompts/good.txt').write_text(text)
            good = self.section(self.build()[0], 'good')
            self.assertEqual('a confined run cannot see the home' in good, text.startswith('cd '), text)

    def test_prompt_is_escaped(self):
        page, _ = self.build()
        self.assertNotIn('<script>', page)
        self.assertIn('&lt;script&gt;', page)

    def test_findings_go_out_of_date(self):
        page, _ = self.build(f'- {{job: good, sha256: {sha(GOOD)[:12]}, severity: minor, text: current one}}\n'
                             '- {job: good, sha256: ffff, severity: minor, text: old one}\n'
                             '- {severity: note, text: about the set}\n')
        good = self.section(page, 'good')
        self.assertIn('<b>minor</b> current one', good)
        self.assertIn('(out of date: the prompt has changed) old one', good)
        self.assertIn('about the set', page)

    def test_broken_inputs_are_reported(self):
        (self.root / 'staged/delegate-cron/catalog.yml').write_text('a: &x 1\n')
        (self.root / 'staged/swarm/swarm.yml').write_text('nonsense: [\n')
        page, _ = self.build('not: a list\n')
        self.assertIn('anchors', page)
        self.assertIn('swarm.yml cannot be read', page)
        self.assertIn('is not a list of findings', page)

    def test_catalog_refusals_and_counts(self):
        page, lines = self.build('- {job: good, severity: Major, text: odd word}\n- {job: typo, severity: minor, text: lost}\n')
        self.assertIn('task gone: content is required', page)
        self.assertNotIn('task home: cron', page)
        self.assertIn('>blocking</span>', self.section(page, 'good'))
        self.assertIn('typo (no such job here): lost', page)
        self.assertIn('1 from reviewers', lines[0])

    def test_odd_catalogs_do_not_crash(self):
        catalog = self.root / 'staged/delegate-cron/catalog.yml'
        catalog.write_text('version: 1\nsettings: {elastic: true}\ntasks: []\n'
                           f'elastic_sha256: {{e.txt: {"0" * 64}}}\n')
        self.assertIn('settings.elastic: must be a mapping', self.build()[0])
        catalog.unlink()
        catalog.mkdir()
        self.assertIn('catalog.yml is not a regular file', self.build()[0])

    def test_linked_prompt_is_not_read(self):
        prompt = self.root / 'staged/delegate-cron/prompts/good.txt'
        secret = self.root / 'secret'
        secret.write_text('do not show')
        prompt.unlink()
        prompt.symlink_to(secret)
        page, _ = self.build()
        self.assertNotIn('do not show', page)
        self.assertIn('is a symbolic link', page)

    def test_output_is_private(self):
        out = self.root / 'state/index.html'
        self.assertEqual(review.main(['--source', f'staged={self.root / "staged"}', '--out', str(out),
                                      '--findings', str(self.root / 'none.yml')]), 0)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)
        self.assertIn('Scheduled runs', out.read_text())


if __name__ == '__main__':
    unittest.main()
