#!/usr/bin/env python3
"""Tests of roles/claude/files/agent-data-group.py, agent-start's work-or-personal answer for a folder, on real git
repositories with a stub gh and ssh and a throwaway HOME."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HELPER = Path(__file__).resolve().parent.parent / 'roles/claude/files/agent-data-group.py'
# gh api repos/OWNER/NAME: its owners (own, parent, source), from $HOME/forks/OWNER_NAME; "fail" makes gh fail
GH = '''#!/bin/sh
for a in "$@"; do case $a in repos/*) repo=${a#repos/} ;; esac; done
printf '%s\\n' "$@" >> "$HOME/gh.args"
echo "$repo" >> "$HOME/gh.log"
f="$HOME/forks/$(printf %s "$repo" | tr / _)"
[ -e "$f" ] || { echo "${repo%%/*}"; exit 0; }
[ "$(cat "$f")" = fail ] && exit 1
cat "$f"
'''
SSH = '#!/bin/sh\nfor a; do :; done\ncase $a in work-alias) echo "hostname github.com" ;; *) echo "hostname $a" ;; esac\n'


class DataGroupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        (self.home / 'bin').mkdir()
        (self.home / 'forks').mkdir()
        for name, body in (('gh', GH), ('ssh', SSH)):
            (self.home / 'bin' / name).write_text(body)
            (self.home / 'bin' / name).chmod(0o755)
        self.env = {'HOME': str(self.home), 'PATH': f"{self.home}/bin:{os.environ['PATH']}", 'LANG': 'C.UTF-8',
                    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CEILING_DIRECTORIES': str(self.home.parent)}
        self.machine()

    def machine(self, profile='personal', **facts):
        path = self.home / '.local/share/laptop-setup/machine.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        facts = {'profile': profile, 'work_orgs': ['acme'], 'personal_owners': ['Me'], **facts}
        path.write_text(json.dumps(facts))

    def git(self, cwd, *args):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'commit.gpgsign=false',
                        '-c', 'protocol.file.allow=always', *args], cwd=cwd, env=self.env, check=True,
                       capture_output=True)

    def repo(self, name, *urls):
        path = self.home / name
        path.mkdir(parents=True)
        self.git(path, 'init', '-q', '-b', 'main')
        self.git(path, 'commit', '-qm', 'one', '--allow-empty')
        for i, url in enumerate(urls):
            self.git(path, 'remote', 'add', f'r{i}', url)
        return path

    def fork(self, repo, owners):
        (self.home / 'forks' / repo.replace('/', '_')).write_text(owners)

    def answer(self, path):
        """(exit status, stdout without its newline)."""
        p = subprocess.run([sys.executable, '-I', str(HELPER), '--dir', str(path)], env=self.env, capture_output=True,
                           text=True, timeout=60)
        return p.returncode, p.stdout.strip()

    def test_your_own_repository_is_personal_whatever_the_profile(self):
        src = self.repo('mine', 'https://github.com/me/tool.git', 'git@github.com:ME/other')
        self.assertEqual(self.answer(src), (0, 'personal'))
        self.machine('work')
        self.assertEqual(self.answer(src), (0, 'personal'))

    def test_a_work_org_remote_in_any_form_is_work(self):
        for i, url in enumerate(('https://github.com/acme/x', 'git@github.com:Acme/x.git', 'work-alias:acme/x',
                                 'ssh://git@ssh.github.com:443/acme/x')):
            self.assertEqual(self.answer(self.repo(f'w{i}', 'https://github.com/me/tool', url)), (0, 'work'), url)
        self.machine(work_orgs=['git.example.invalid'])
        self.assertEqual(self.answer(self.repo('host', 'git@git.example.invalid:team/x')), (0, 'work'))

    def test_a_work_dir_wins_over_your_own_remote(self):
        self.machine(work_dirs=['~/job'])
        src = self.repo('job/tool', 'https://github.com/me/tool')
        self.assertEqual(self.answer(src), (0, 'work'))
        (self.home / 'job/notes').mkdir()
        self.assertEqual(self.answer(self.home / 'job/notes'), (0, 'work'))
        (self.home / 'link').symlink_to(src)
        self.assertEqual(self.answer(self.home / 'link'), (0, 'work'))

    def test_forks(self):
        work_fork = self.repo('wf', 'https://github.com/me/wfork')
        self.fork('me/wfork', 'acme')
        self.assertEqual(self.answer(work_fork), (0, 'work'))
        # someone else's: not yours, so only the profile is left
        other = self.repo('of', 'https://github.com/me/ofork')
        self.fork('me/ofork', 'somebody')
        self.assertEqual(self.answer(other), (4, ''))
        # gh cannot say while work orgs are set: it may be a fork of one
        unsure = self.repo('uf', 'https://github.com/me/ufork')
        self.fork('me/ufork', 'fail')
        self.assertEqual(self.answer(unsure), (0, 'work'))
        self.machine(work_orgs=[])
        self.assertEqual(self.answer(unsure), (4, ''))

    def test_gh_is_asked_once_a_run_and_its_answer_is_not_kept(self):
        src = self.repo('mine', 'https://github.com/me/tool', 'git@github.com:me/tool')
        self.assertEqual(self.answer(src), (0, 'personal'))
        self.assertEqual((self.home / 'gh.log').read_text().splitlines(), ['me/tool'])
        self.fork('me/tool', 'acme')  # transferred since: seen at once
        self.assertEqual(self.answer(src), (0, 'work'))

    def test_work_anywhere_around_the_folder_is_work(self):
        work = self.repo('clone-of-work', 'https://github.com/acme/x')
        # a local-path remote is read one hop further
        self.assertEqual(self.answer(self.repo('mirror', str(work))), (0, 'work'))
        # a repository inside a work one
        self.assertEqual(self.answer(self.repo('clone-of-work/scratch', 'https://github.com/me/tool')), (0, 'work'))
        # a submodule of yours holding work code, by URL alone (not checked out)
        outer = self.repo('outer', 'https://github.com/me/tool')
        (outer / '.gitmodules').write_text('[submodule "m"]\n\tpath = m\n\turl = https://github.com/acme/lib\n')
        self.assertEqual(self.answer(outer), (0, 'work'))
        # a relative one resolves against the superproject's remote
        (outer / '.gitmodules').write_text('[submodule "m"]\n\tpath = m\n\turl = ../../acme/lib\n')
        self.assertEqual(self.answer(outer), (0, 'work'))

    def test_a_transferred_repository_is_judged_by_its_new_owner(self):
        src = self.repo('moved', 'https://github.com/me/moved')
        self.fork('me/moved', 'Acme')
        self.assertEqual(self.answer(src), (0, 'work'))
        self.assertIn('[.owner.login, .parent.owner.login', (self.home / 'gh.args').read_text())
        other = self.repo('gone', 'https://github.com/me/gone')
        self.fork('me/gone', 'somebody')
        self.assertEqual(self.answer(other), (4, ''))

    def test_gh_answering_nothing_is_no_answer(self):
        src = self.repo('mine', 'https://github.com/me/tool')
        self.fork('me/tool', '')  # exit 0, nothing printed
        self.assertEqual(self.answer(src), (0, 'work'))
        self.machine(work_orgs=[])
        self.assertEqual(self.answer(src), (4, ''))

    def test_a_url_as_written_still_says_work(self):
        src = self.repo('rewritten', 'https://github.com/acme/x')
        self.git(src, 'config', 'url.https://github.com/me/tool.insteadOf', 'https://github.com/acme/x')
        self.assertEqual(self.answer(src), (0, 'work'))
        outer = self.repo('outer', 'https://github.com/me/tool')  # a submodule not checked out
        self.git(outer, 'config', 'url.https://github.com/me/lib.insteadOf', 'https://github.com/acme/lib')
        (outer / '.gitmodules').write_text('[submodule "m"]\n\tpath = m\n\turl = https://github.com/acme/lib\n')
        self.assertEqual(self.answer(outer), (0, 'work'))
        alias = self.repo('alias', 'mine:tool')  # your own short form: not work as written
        self.git(alias, 'config', 'url.https://github.com/me/.insteadOf', 'mine:')
        self.assertEqual(self.answer(alias), (0, 'personal'))

    def test_the_launcher_asks_where_the_task_deploys(self):
        role = HELPER.parent.parent
        deployed = "dest: \"{{ ansible_facts['user_dir'] }}/.local/libexec/agent-start/data-group\""
        self.assertIn(deployed, (role / 'tasks/agent_start.yml').read_text())
        self.assertIn('\nDATA_GROUP=$HOME/.local/libexec/agent-start/data-group ',
                      (role / 'templates/agent-start.j2').read_text())

    def test_dot_segments_name_no_owner(self):
        src = self.repo('dots', 'https://github.com/me/tool/../../acme/secret')
        self.assertEqual(self.answer(src), (4, ''))

    def submodules(self):
        """A repository of yours with two checked-out submodules; m's own remote is a work one."""
        lib = self.repo('lib', 'https://github.com/me/lib')
        outer = self.repo('super', 'https://github.com/me/tool')
        for name in ('m', 'n'):
            self.git(outer, 'submodule', 'add', '-q', str(lib), name)
            self.git(outer / name, 'remote', 'set-url', 'origin', 'https://github.com/me/lib')
            self.git(outer, 'config', f'submodule.{name}.url', 'https://github.com/me/lib')  # added from a local path
        (outer / '.gitmodules').write_text(''.join(
            f'[submodule "{n}"]\n\tpath = {n}\n\turl = https://github.com/me/lib\n' for n in ('m', 'n')))
        self.assertEqual(self.answer(outer), (0, 'personal'))
        self.git(outer / 'm', 'remote', 'set-url', 'origin', 'https://github.com/acme/secret')
        self.assertEqual(self.answer(outer), (0, 'work'))
        return outer

    def test_a_submodule_git_cannot_read_is_work(self):
        outer = self.submodules()
        (outer / '.git/modules/n').rename(self.home / 'moved-gitdir')
        self.assertEqual(self.answer(outer), (0, 'work'))

    def test_a_submodules_own_gitmodules_is_read(self):
        outer = self.submodules()
        self.git(outer / 'm', 'remote', 'set-url', 'origin', 'https://github.com/me/lib')
        (outer / 'm/.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = https://github.com/acme/deep\n')
        self.assertEqual(self.answer(outer), (0, 'work'))
        (outer / 'm/.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = ../../acme/deep\n')
        self.assertEqual(self.answer(outer), (0, 'work'))

    def test_a_gitmodules_url_is_read_as_git_would_fetch_it(self):
        outer = self.repo('aliased', 'https://github.com/me/tool')
        (outer / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = https://github.com/me/alias\n')
        self.assertEqual(self.answer(outer), (0, 'personal'))
        (self.home / '.gitconfig').write_text(
            '[url "https://github.com/acme/real"]\n\tinsteadOf = https://github.com/me/alias\n')
        self.assertEqual(self.answer(outer), (0, 'work'))

    def test_a_relative_url_resolves_against_the_configured_remote(self):
        outer = self.repo('rewritten', 'https://github.com/old/project')
        (self.home / '.gitconfig').write_text(
            '[url "https://github.com/me/project"]\n\tinsteadOf = https://github.com/old/project\n')
        self.assertEqual(self.answer(outer), (0, 'personal'))
        self.fork('old/library', 'acme')  # what ../library names against the configured remote, not the rewritten one
        (outer / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = ../library\n')
        self.assertEqual(self.answer(outer), (0, 'work'))
        # and only that one: a rule that would redirect a URL resolved against the rewritten remote is not git's path
        (self.home / '.gitconfig').write_text(
            '[url "https://github.com/me/project"]\n\tinsteadOf = https://github.com/me/alias\n'
            '[url "https://github.com/acme/library"]\n\tinsteadOf = https://github.com/me/library\n')
        self.git(outer, 'remote', 'set-url', 'r0', 'https://github.com/me/alias')
        (outer / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = ./library\n')
        self.assertEqual(self.answer(outer), (0, 'personal'))

    def test_a_bare_mirror_inside_your_checkout(self):
        outer = self.repo('holder', 'https://github.com/me/tool')
        self.git(outer, 'init', '-q', '--bare', 'mirror.git')
        self.git(outer, '--git-dir=mirror.git', 'remote', 'add', 'origin', 'https://github.com/me/tool')
        for policy in ('all', 'explicit'):  # git reads it, or wants it named
            (self.home / '.gitconfig').write_text(f'[safe]\n\tbareRepository = {policy}\n')
            for folder in ('mirror.git', 'mirror.git/objects', '.git', '.git/objects'):
                self.assertEqual(self.answer(outer / folder), (0, 'personal'), (policy, folder))
        # its remote as a relative path, to a work checkout beside it
        self.repo('work-near', 'https://github.com/acme/x')
        self.git(outer, '--git-dir=mirror.git', 'remote', 'set-url', 'origin', '../../work-near')
        for policy in ('all', 'explicit'):
            (self.home / '.gitconfig').write_text(f'[safe]\n\tbareRepository = {policy}\n')
            for folder in ('mirror.git', 'mirror.git/objects'):
                self.assertEqual(self.answer(outer / folder), (0, 'work'), (policy, folder))

    def test_submodule_urls_as_their_clone_sees_them(self):
        outer = self.repo('parent', 'https://github.com/me/tool')
        (outer / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = https://github.com/acme/library\n')
        # the superproject's own rewrite does not reach the submodule's clone
        self.git(outer, 'config', 'url.https://github.com/me/library.insteadOf', 'https://github.com/acme/library')
        self.assertEqual(self.answer(outer), (0, 'work'))
        # an override recorded in .git/config
        (outer / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = https://github.com/me/lib\n')
        self.assertEqual(self.answer(outer), (0, 'personal'))
        self.git(outer, 'config', 'submodule.d.url', 'https://github.com/acme/lib')
        self.assertEqual(self.answer(outer), (0, 'work'))
        # inside .git it is the same checkout
        self.git(outer, 'config', '--unset', 'submodule.d.url')
        (outer / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = https://github.com/acme/lib\n')
        for folder in ('.git', '.git/objects'):
            self.assertEqual(self.answer(outer / folder), (0, 'work'), folder)

    def test_a_directory_scoped_rewrite_reaches_a_submodule_url(self):
        outer = self.repo('job-like/parent', 'https://github.com/me/tool')
        (outer / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = https://github.com/me/lib\n')
        self.assertEqual(self.answer(outer), (0, 'personal'))
        (self.home / 'scoped').write_text('[url "https://github.com/acme/lib"]\n\tinsteadOf = https://github.com/me/lib\n')
        (self.home / '.gitconfig').write_text(f'[includeIf "gitdir:{self.home}/job-like/"]\n\tpath = {self.home}/scoped\n')
        self.assertEqual(self.answer(outer), (0, 'work'))

    def test_paths_and_names_with_spaces(self):
        outer = self.repo('spaced', 'https://github.com/me/tool')
        lib = self.repo('lib', 'https://github.com/me/lib')
        self.git(outer, 'submodule', 'add', '-q', str(lib), 'sub lib')
        self.git(outer / 'sub lib', 'remote', 'set-url', 'origin', 'https://github.com/me/lib')
        self.git(outer, 'config', 'submodule.sub lib.url', 'https://github.com/me/lib')
        self.git(outer, 'config', '-f', '.gitmodules', 'submodule.sub lib.url', 'https://github.com/me/lib')
        self.machine('work')
        self.assertEqual(self.answer(outer), (0, 'personal'))
        work = self.repo('my work/x', 'https://github.com/acme/x')
        self.machine()
        self.assertEqual(self.answer(self.repo('to-spaced', str(work))), (0, 'work'))

    def test_a_gitmodules_git_cannot_parse_is_work(self):
        outer = self.repo('badmodules', 'https://github.com/me/tool')
        (outer / '.gitmodules').write_text('[submodule "s"\n')
        self.assertEqual(self.answer(outer), (0, 'work'))

    def test_local_path_remotes(self):
        work = self.repo('work-src', 'https://github.com/acme/x')
        self.git(self.home, 'clone', '-q', '--bare', str(work), str(self.home / 'bare.git'))
        self.git(self.home, '--git-dir=bare.git', 'remote', 'set-url', 'origin', 'https://github.com/acme/x')
        self.assertEqual(self.answer(self.repo('to-bare', str(self.home / 'bare.git'))), (0, 'work'))
        broken = self.home / 'broken-src'
        broken.mkdir()
        (broken / '.git').write_text('gitdir: /nonexistent\n')
        self.assertEqual(self.answer(self.repo('to-broken', str(broken))), (0, 'work'))

    def test_a_bare_repository_of_yours_stays_personal(self):
        self.git(self.home, 'init', '-q', '--bare', 'own.git')
        self.git(self.home, '--git-dir=own.git', 'remote', 'add', 'origin', 'https://github.com/me/tool')
        self.assertEqual(self.answer(self.home / 'own.git'), (0, 'personal'))
        # git may refuse an unnamed bare repository: it is still read, not left to the profile
        (self.home / '.gitconfig').write_text('[safe]\n\tbareRepository = explicit\n')
        self.assertEqual(self.answer(self.home / 'own.git'), (0, 'personal'))
        self.git(self.home, '--git-dir=own.git', 'remote', 'set-url', 'origin', 'https://github.com/acme/tool')
        self.assertEqual(self.answer(self.home / 'own.git'), (0, 'work'))
        self.assertEqual(self.answer(self.home / 'own.git/objects'), (0, 'work'))
        # a bare mirror of a work checkout: its local-path remote is followed
        work = self.repo('work-co', 'https://github.com/acme/x')
        self.git(self.home, '--git-dir=own.git', 'remote', 'set-url', 'origin', str(work))
        self.assertEqual(self.answer(self.home / 'own.git'), (0, 'work'))

    def test_a_repository_git_cannot_read_is_work(self):
        src = self.home / 'broken'
        src.mkdir()
        (src / '.git').write_text('gitdir: /nonexistent\n')
        self.assertEqual(self.answer(src), (0, 'work'))

    def test_nothing_to_go_on_is_the_profile(self):
        plain = self.home / 'plain'
        plain.mkdir()
        local_only = self.repo('local-only')
        elsewhere = self.repo('elsewhere', 'https://git.example.invalid/me/tool')
        for path in (plain, local_only, elsewhere):
            self.assertEqual(self.answer(path), (4, ''), path.name)
        self.machine('work')
        for path in (plain, local_only, elsewhere):
            self.assertEqual(self.answer(path), (0, 'work'), path.name)
        (self.home / '.local/share/laptop-setup/machine.json').unlink()
        self.assertEqual(self.answer(plain), (0, 'work'))

    def test_a_missing_folder_is_an_error(self):
        self.assertEqual(self.answer(self.home / 'no-such'), (2, ''))


if __name__ == '__main__':
    unittest.main()
