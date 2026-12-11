#!/usr/bin/env python3
"""The global commit-msg hook drops Codex's attribution trailer and nothing else."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / 'roles/dotfiles/files/git-template-commit-msg'
TRAILER = 'Co-authored-by: Codex <noreply@openai.com>'
SIGNOFF = 'Signed-off-by: T <t@example.test>'


class CodexTrailerStrip(unittest.TestCase):
    HOOK = HOOK

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        # As deployed: the hook is the global core.hooksPath one, and the repository has a remote so the
        # sign-off rule applies as it does in a real clone.
        hooks = self.dir / 'hooks'
        hooks.mkdir()
        shutil.copy2(self.HOOK, hooks / 'commit-msg')
        (hooks / 'commit-msg').chmod(0o755)  # deployed with mode 0755 by the dotfiles role
        (self.dir / 'gitconfig').write_text(f'[core]\n\thooksPath = {hooks}\n')
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=str(self.dir / 'gitconfig'), GIT_CONFIG_SYSTEM='/dev/null',
                        GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.test', GIT_COMMITTER_NAME='t',
                        GIT_COMMITTER_EMAIL='t@example.test', PATH='/usr/bin:/bin')
        for name in ('GIT_CONFIG_COUNT', 'GIT_DIR', 'GIT_WORK_TREE'):
            self.env.pop(name, None)
        self.repo = self.dir / 'repo'
        self.git('init', '-q', str(self.repo), cwd=self.dir)
        self.git('remote', 'add', 'origin', 'https://example.invalid/x.git')
        (self.repo / 'f').write_text('1\n')
        self.git('add', 'f')

    def git(self, *args, cwd=None, check=True):
        return subprocess.run(['git', *args], cwd=cwd or self.repo, env=self.env, text=True, capture_output=True,
                              check=check)

    def commit(self, message, *extra, check=True):
        path = self.dir / 'msg'
        path.write_text(message)
        (self.repo / 'f').write_text(f'{len(list(self.repo.glob("*")))}{os.urandom(4).hex()}\n')
        self.git('add', 'f')
        return self.git('commit', '-q', '-F', str(path), *extra, check=check)

    def body(self):
        return self.git('log', '-1', '--format=%B').stdout

    def test_trailer_is_dropped_and_other_lines_stay(self):
        self.commit(f'Docs: note\n\nWhy.\n\n{TRAILER}\n{SIGNOFF}\n')
        self.assertEqual(self.body(), f'Docs: note\n\nWhy.\n\n{SIGNOFF}\n\n')

    def test_trailer_at_the_end_leaves_no_blank_lines(self):
        self.commit(f'Docs: note\n\n{SIGNOFF}\n\n{TRAILER}\n')
        self.assertEqual(self.body(), f'Docs: note\n\n{SIGNOFF}\n\n')

    def test_other_co_authors_stay(self):
        other = 'Co-authored-by: Someone Else <else@example.test>'
        self.commit(f'Docs: note\n\n{other}\n{TRAILER}\n{SIGNOFF}\n')
        text = self.body()
        self.assertIn(other, text)
        self.assertIn(SIGNOFF, text)
        self.assertNotIn('Codex', text)

    def test_other_codex_like_lines_stay(self):
        keep = 'Co-authored-by: Codex Agent <codex-agent@example.test>'
        self.commit(f'Docs: note\n\n{keep}\n{SIGNOFF}\n')
        self.assertIn(keep, self.body())

    def test_case_and_spacing_variants_are_dropped(self):
        self.commit(f'Docs: note\n\nCo-Authored-By:  Codex  <NOREPLY@openai.com>  \n{SIGNOFF}\n')
        self.assertNotIn('Codex', self.body())

    def test_amend_drops_it_too(self):
        self.commit(f'Docs: note\n\n{SIGNOFF}\n')
        path = self.dir / 'amend'
        path.write_text(f'Docs: note again\n\n{TRAILER}\n{SIGNOFF}\n')
        self.git('commit', '-q', '--amend', '-F', str(path))
        text = self.body()
        self.assertIn('Docs: note again', text)
        self.assertNotIn('Codex', text)

    def test_message_from_the_command_line_and_the_editor(self):
        (self.repo / 'f').write_text('2\n')
        self.git('add', 'f')
        self.git('commit', '-q', '-s', '-m', 'Docs: via m', '-m', TRAILER)
        self.assertNotIn('Codex', self.body())
        self.assertIn('Signed-off-by:', self.body())
        # editor: a script that appends the trailer to the message file
        editor = self.dir / 'editor'
        editor.write_text(f'#!/bin/sh\nprintf "\\n%s\\n" "{TRAILER}" >> "$1"\n')
        editor.chmod(0o755)
        (self.repo / 'f').write_text('3\n')
        self.git('add', 'f')
        self.env['GIT_EDITOR'] = str(editor)
        self.git('commit', '-q', '-s', '-m', 'Docs: via editor')
        self.assertNotIn('Codex', self.body())

    def test_a_message_that_is_only_the_trailer_leaves_nothing_of_it(self):
        result = self.commit(f'{TRAILER}\n', '-s', check=False)
        if result.returncode == 0:
            self.assertNotIn('Codex', self.body())
        else:
            self.assertNotIn('Codex', self.git('log', '-1', '--format=%B', check=False).stdout)

    def test_signoff_is_still_required(self):
        result = self.commit(f'Docs: note\n\n{TRAILER}\n', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Missing Signed-off-by', result.stderr)

    def test_unrelated_messages_are_untouched(self):
        self.commit(f'Docs: note\n\nBody line.\n\n{SIGNOFF}\n')
        self.assertEqual(self.body(), f'Docs: note\n\nBody line.\n\n{SIGNOFF}\n\n')


class RepoHookTrailerStrip(CodexTrailerStrip):
    """This repository sets core.hooksPath=.githooks, which replaces the global hook: its own hook strips it too."""

    HOOK = ROOT / '.githooks/commit-msg'

    def setUp(self):
        super().setUp()
        policy = self.repo / 'scripts/gpg-policy.sh'  # the hook asks the repository whether signing is enforced
        policy.parent.mkdir()
        policy.write_text('#!/bin/sh\necho disabled\n')
        policy.chmod(0o755)


if __name__ == '__main__':
    unittest.main()
