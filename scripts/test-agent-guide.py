#!/usr/bin/env python3
"""agent-guide: the command, and the guides the repository ships."""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-guide.py'
GUIDES = ROOT / 'roles/claude/files/agent-guides'
BASELINE = ROOT / 'roles/common/files/agent-baseline.md'


class AgentGuideCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dir = self.root / 'guides'
        self.dir.mkdir()
        self.stale = (self.root.parent / 'secret.md').exists()  # left by an older run of this test: not a leak of this one
        self.env = {'AGENT_GUIDES_DIR': str(self.dir), 'PATH': os.environ['PATH']}

    def tearDown(self):
        leaked = not self.stale and (self.root.parent / 'secret.md').exists()
        self.tmp.cleanup()
        self.assertFalse(leaked, 'a test wrote beside its temporary folder, into the shared temp root')

    def run_it(self, *args):
        return subprocess.run(['python3', '-I', str(SCRIPT), *args], env=self.env, capture_output=True, text=True, timeout=30)

    def test_show_prints_the_body_without_the_front_matter(self):
        (self.dir / 'job-x.md').write_text('---\njob: job-x\npurpose: p\n---\n\n# Title\nRule one.\n')
        out = self.run_it('show', 'job-x')
        self.assertEqual((out.returncode, out.stdout), (0, '# Title\nRule one.\n'))

    def test_list_gives_name_and_purpose_of_each_guide_sorted(self):
        (self.dir / 'b.md').write_text('---\npurpose: second\n---\nx\n')
        (self.dir / 'a.md').write_text('---\npurpose: first\n---\nx\n')
        (self.dir / 'notes.txt').write_text('ignored')
        out = self.run_it('list')
        self.assertEqual((out.returncode, out.stdout), (0, 'a\tfirst\nb\tsecond\n'))

    def test_a_missing_guide_and_a_missing_folder_exit_1_with_a_hint(self):
        out = self.run_it('show', 'nope')
        self.assertEqual(out.returncode, 1)
        self.assertIn('agent-guide list', out.stderr)
        self.env['AGENT_GUIDES_DIR'] = str(self.dir / 'absent')
        out = self.run_it('list')
        self.assertEqual(out.returncode, 1)
        self.assertIn('make apply CHUNK=agents', out.stderr)

    def test_front_matter_closed_at_the_end_of_the_file_is_not_printed(self):
        (self.dir / 'job-y.md').write_text('---\njob: job-y\npurpose: p\n---')
        out = self.run_it('show', 'job-y')
        self.assertEqual((out.returncode, out.stdout.strip()), (0, ''), out)

    def test_a_name_that_could_leave_the_folder_is_refused(self):
        (self.root / 'secret.md').write_text('x')
        for name in ('../secret', 'a/b', '.hidden', 'A', ''):
            self.assertEqual(self.run_it('show', name).returncode, 2, name)

    def test_an_oversize_guide_is_refused_not_printed(self):
        (self.dir / 'big.md').write_text('x' * 13_000)
        out = self.run_it('show', 'big')
        self.assertEqual((out.returncode, out.stdout), (1, ''))
        self.assertIn('over', out.stderr)

    def test_bad_usage_exits_2(self):
        self.assertEqual(self.run_it().returncode, 2)
        self.assertEqual(self.run_it('show').returncode, 2)
        self.assertEqual(self.run_it('list', 'extra').returncode, 2)


class ShippedGuideTests(unittest.TestCase):
    def guides(self):
        found = sorted(GUIDES.glob('*.md'))
        self.assertTrue(found, 'no guides shipped')
        return found

    def test_every_guide_has_a_matching_job_a_purpose_a_date_and_stays_short(self):
        for path in self.guides():
            text = path.read_text()
            head = re.match(r'---\n(.*?)\n---\n', text, re.S)
            self.assertTrue(head, path.name)
            meta = dict(line.split(': ', 1) for line in head.group(1).splitlines())
            self.assertEqual(meta.get('job'), path.stem, path.name)
            self.assertTrue(meta.get('purpose'), path.name)
            self.assertRegex(meta.get('updated', ''), r'^\d{4}-\d{2}-\d{2}$', path.name)
            self.assertLess(len(text.encode()), 6000, '%s is read at the start of every run: keep it short' % path.name)

    def test_the_review_guide_keeps_its_approval_rule_and_the_finding_form(self):
        text = (GUIDES / 'review-comments.md').read_text()  # wording and order are the owner's to edit; these two are not
        self.assertIn('Post nothing without approval', text)
        self.assertIn('## Writing any finding', text)
        form = text.split('## Writing any finding', 1)[1].lower()  # reviewers are sent here for the form: the section must still give it
        for part in ('impact', 'verify', 'proposal'):
            self.assertIn(part, form, 'the finding-form section no longer gives the %s of a finding' % part)

    def test_the_baseline_points_every_agent_at_the_command_and_the_feedback_rule(self):
        text = ' '.join(BASELINE.read_text().split())
        self.assertIn('`agent-guide show NAME`', text)
        self.assertIn("into its guide by pull request", text)
        self.assertIn("or writing any review finding", text)
        self.assertIn("A panel prompt you write states the finding form", text)


if __name__ == '__main__':
    unittest.main()
