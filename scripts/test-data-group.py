#!/usr/bin/env python3
"""Tests of roles/claude/files/agent-data-group.py, agent-start's work-or-personal answer for a folder, on real git
repositories with a stub gh and ssh and a throwaway HOME."""
import json
import os
import shutil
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
case "$repo" in */commits/*) # does the repository have this commit: $HOME/nocommit says 404, $HOME/commitfail an outage
	[ -e "$HOME/commitfail" ] && { echo "gh: timeout" >&2; exit 1; }
	[ -e "$HOME/nocommit" ] && { [ ! -s "$HOME/nocommit" ] || grep -qx "${repo%/commits/*}" "$HOME/nocommit"; } && { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
	[ -e "$HOME/onlyroot" ] && [ "${repo##*/}" != "$(cat "$HOME/onlyroot")" ] && { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
	echo "${repo##*/}"; exit 0 ;;
esac
f="$HOME/forks/$(printf %s "$repo" | tr / _)"
case "$*" in *@tsv*) # the content mark's question: private, name, parent, source, from $HOME/vis/OWNER_NAME
	v="$HOME/vis/$(printf %s "$repo" | tr / _)"
	[ -e "$v" ] || { printf 'false\\t%s\\t\\t\\n' "$repo"; exit 0; }
	[ "$(cat "$v")" = fail ] && exit 1
	cat "$v"; exit 0 ;;
esac
[ -e "$f" ] || { echo "${repo%%/*}"; exit 0; }
[ "$(cat "$f")" = fail ] && exit 1
cat "$f"
'''
SSH = (  # ssh -G -- TARGET: work-alias is github.com; a git@ user-rule alias reaches another host for that user only
    '#!/bin/sh\nfor a; do :; done\ncase "$*" in *"-p 443 -- git@port-rule") echo "hostname internal.invalid"; exit 0 ;; esac\ncase $a in work-alias) echo "hostname github.com" ;;'
    ' git@user-rule) echo "hostname internal.invalid" ;; user-rule | git@port-rule) echo "hostname github.com" ;; *) echo "hostname ${a#*@}" ;; esac\n')


class DataGroupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        (self.home / 'bin').mkdir()
        (self.home / 'forks').mkdir()
        (self.home / 'vis').mkdir()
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

    def seed(self, bare):
        """A bare repository made with `git init --bare` has no commit: give it one (a mirror of a real repository has history)."""
        env = {**self.env, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@x.invalid', 'GIT_COMMITTER_NAME': 't',
               'GIT_COMMITTER_EMAIL': 't@x.invalid', 'GIT_DIR': str(bare)}
        sha = subprocess.run(['git', 'commit-tree', '-m', 'one', '4b825dc642cb6eb9a060e54bf8d69288fbee4904'], env=env,
                             capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(['git', 'update-ref', 'refs/heads/main', sha], env=env, check=True)
        subprocess.run(['git', 'symbolic-ref', 'HEAD', 'refs/heads/main'], env=env, check=True)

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

    def answer_content(self, path, helper=HELPER):
        """(exit status, stdout without its newline) for --content."""
        p = subprocess.run([sys.executable, '-I', str(helper), '--dir', str(path), '--content'], env=self.env,
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout.strip()

    def vis(self, repo, private='false', parent='', source=''):
        """What gh says about OWNER/NAME for the content mark: a fork has a parent and a source."""
        (self.home / 'vis' / repo.replace('/', '_')).write_text(f'{private}\t{repo}\t{parent}\t{source}\n')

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
        self.git(outer, 'add', '.gitmodules')  # replace the local clone paths in the index too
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
        self.git(outer, 'add', '.gitmodules')
        self.machine('work')
        self.assertEqual(self.answer(outer), (0, 'personal'))
        work = self.repo('my work/x', 'https://github.com/acme/x')
        self.machine()
        self.assertEqual(self.answer(self.repo('to-spaced', str(work))), (0, 'work'))

    def test_a_gitmodules_git_cannot_parse_is_work(self):
        outer = self.repo('badmodules', 'https://github.com/me/tool')
        (outer / '.gitmodules').write_text('[submodule "s"\n')
        self.assertEqual(self.answer(outer), (0, 'work'))

    def test_a_repository_git_cannot_read_is_internal_but_not_confirmed(self):
        top = self.repo('proj/ur', 'https://github.com/me/tool')
        (self.home / '.gitconfig').write_text('[broken\n')
        self.assertEqual(self.answer(top), (0, 'work'))
        self.assertEqual(self.answer_content(top), (6, 'internal'))
        p = subprocess.run([sys.executable, '-I', str(HELPER), '--dir', str(top), '--content', '--strict'], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stdout.strip()), (6, 'internal'))  # nonzero: not a confirmed mark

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

    # the content mark (--content): open only by an explicit open_orgs source, internal where work was, personal as before

    def test_content_names_work_internal_and_keeps_personal(self):
        self.assertEqual(self.answer_content(self.repo('w', 'https://github.com/acme/x')), (0, 'internal'))
        self.assertEqual(self.answer_content(self.repo('mine', 'https://github.com/me/tool')), (0, 'personal'))
        self.assertEqual(self.answer_content(self.home / 'no-repo-here'), (2, ''))
        (self.home / 'plain').mkdir()
        self.assertEqual(self.answer_content(self.home / 'plain'), (4, ''))  # only the profile says personal
        self.machine('work')
        self.assertEqual(self.answer_content(self.home / 'plain'), (0, 'internal'))

    def test_without_content_an_open_org_changes_nothing(self):
        self.machine(open_orgs=['github.com/up'])
        src = self.repo('up', 'https://github.com/up/lib')
        self.assertEqual(self.answer(src), (4, ''))
        self.assertEqual(self.answer_content(src), (0, 'open'))

    def test_a_public_repository_of_an_open_org_is_open_in_any_form(self):
        self.machine(open_orgs=['github.com/Up'], work_dirs=['~/job'])
        for i, url in enumerate(('https://github.com/up/lib', 'git@github.com:UP/lib.git', 'work-alias:up/lib',
                                 'ssh://git@ssh.github.com:443/up/lib')):
            self.assertEqual(self.answer_content(self.repo(f'o{i}', url)), (0, 'open'), url)
        # a repository entry names only that repository
        self.machine(open_orgs=['github.com/up/lib'])
        self.assertEqual(self.answer_content(self.repo('one', 'https://github.com/up/lib')), (0, 'open'))
        self.assertEqual(self.answer_content(self.repo('two', 'https://github.com/up/other')), (4, ''))
        # and holds under a work folder
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        self.assertEqual(self.answer_content(self.repo('job/lib', 'https://github.com/up/lib')), (0, 'open'))
        self.assertEqual(self.answer(self.home / 'job/lib'), (0, 'work'))

    def test_open_needs_an_explicit_entry_and_a_public_repository(self):
        src = self.repo('lib', 'https://github.com/up/lib')
        self.machine(open_orgs=[])
        self.assertEqual(self.answer_content(src), (4, ''))
        self.machine(open_orgs=['up'])  # no host: not an entry
        self.assertEqual(self.answer_content(src), (4, ''))
        self.machine(open_orgs=['github.com/up'])
        self.vis('up/lib', private='true')
        self.assertEqual(self.answer_content(src), (4, ''))
        (self.home / 'vis/up_lib').write_text('fail')  # gh cannot say
        self.assertEqual(self.answer_content(src), (4, ''))
        self.vis('up/lib')
        self.assertEqual(self.answer_content(src), (0, 'open'))

    def test_a_transfer_out_of_an_open_org_is_seen_at_once(self):
        self.machine(open_orgs=['github.com/up'])
        src = self.repo('lib', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(src), (0, 'open'))
        (self.home / 'vis/up_lib').write_text('false\tacme/lib\t\t\n')
        self.fork('up/lib', 'acme')  # what the work answer asks gh
        self.assertEqual(self.answer_content(src), (0, 'internal'))  # the work org it moved to

    def test_a_fork_is_open_when_what_it_forks_is_public_and_named(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        fork = self.repo('job/fork', 'https://github.com/me/lib', 'https://github.com/up/lib')
        self.vis('me/lib', parent='up/lib', source='up/lib')
        self.assertEqual(self.answer_content(fork), (0, 'open'))
        self.vis('up/lib', private='true')  # the upstream went private
        self.assertEqual(self.answer_content(fork), (0, 'internal'))
        self.vis('up/lib')
        self.vis('me/lib', parent='mid/lib', source='up/lib')  # a fork of a fork of someone not named
        self.assertEqual(self.answer_content(fork), (0, 'internal'))
        self.vis('me/lib', parent='up/lib', source='up/lib', private='true')  # a private fork
        self.assertEqual(self.answer_content(fork), (0, 'internal'))

    def test_a_repository_entry_matches_the_exact_repository_and_forks_of_it_only(self):
        self.machine(open_orgs=['github.com/OpenShift/EVPN-Gateway-Appliance'], work_dirs=['~/job'])
        for i, url in enumerate(('https://github.com/openshift/evpn-gateway-appliance.git',
                                 'ssh://git@github.com/openshift/evpn-gateway-appliance')):
            self.assertEqual(self.answer_content(self.repo(f'job/e{i}', url)), (0, 'open'), url)
        # another repository of the same org, a repository of the same name elsewhere, a longer name: not open
        for i, url in enumerate(('https://github.com/openshift/other', 'https://github.com/someone/evpn-gateway-appliance',
                                 'https://github.com/openshift/evpn-gateway-appliance-x')):
            self.assertEqual(self.answer_content(self.repo(f'job/n{i}', url)), (0, 'internal'), url)
        # the owner's fork is open only because what it forks is listed and public; an unlisted fork source is not
        both = self.repo('job/both', 'https://github.com/openshift/evpn-gateway-appliance',
                         'https://github.com/me/evpn-gateway-appliance')
        self.vis('me/evpn-gateway-appliance', parent='openshift/evpn-gateway-appliance', source='openshift/evpn-gateway-appliance')
        self.assertEqual(self.answer_content(both), (0, 'open'))
        self.vis('me/evpn-gateway-appliance', parent='them/evpn-gateway-appliance', source='openshift/evpn-gateway-appliance')
        self.assertEqual(self.answer_content(both), (0, 'internal'))
        # a worktree-style folder with a second, unlisted remote stays closed
        mixed = self.repo('job/mixed', 'https://github.com/openshift/evpn-gateway-appliance',
                          'https://github.com/openshift/other')
        self.assertEqual(self.answer_content(mixed), (0, 'internal'))

    def test_one_closed_remote_anywhere_around_the_folder_keeps_it_closed(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        # a second remote that is not open, a local path, a work org
        for i, other in enumerate(('https://github.com/somebody/else', str(self.home / 'job'), 'https://github.com/acme/x',
                                   'https://gitlab.example.invalid/up/lib')):
            src = self.repo(f'job/m{i}', 'https://github.com/up/lib', other)
            self.assertEqual(self.answer_content(src), (0, 'internal'), other)
        # a clone of an open repository inside a repository that is not
        self.repo('job/outer', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(self.repo('job/outer/lib', 'https://github.com/up/lib')), (0, 'internal'))
        # a work clone nested, untracked, below the folder
        top = self.repo('job/top', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(top), (0, 'open'))
        self.repo('job/top/scratch/deep', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_url_git_reads_differently_is_never_open(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        for i, url in enumerate(('https://internal.invalid?@github.com/up/lib', 'https://internal.invalid#@github.com/up/lib',
                                 'custom://github.com/up/lib', 'https://github.com:8443/up/lib', 'https://github.com/up/lib/extra',
                                 'http://github.com/up/lib', 'https://github.com/up/lib?x=1', 'git://github.com/up/lib')):
            self.assertEqual(self.answer_content(self.repo(f'job/u{i}', url)), (0, 'internal'), url)
        self.assertEqual(self.answer_content(self.repo('job/ok', 'https://github.com:443/up/lib')), (0, 'open'))

    def test_a_work_name_gh_gives_beats_the_open_entry(self):
        self.machine(open_orgs=['github.com/up', 'github.com/acme'], work_orgs=['acme'], work_dirs=['~/job'])
        moved = self.repo('job/moved', 'https://github.com/up/lib')
        self.vis('up/lib', parent='', source='')
        (self.home / 'vis/up_lib').write_text('false\tacme/lib\t\t\n')  # transferred into a work org
        self.fork('up/lib', 'acme')
        self.assertEqual(self.answer_content(moved), (0, 'internal'))
        fork = self.repo('job/fork', 'https://github.com/me/lib')
        self.vis('me/lib', parent='acme/lib', source='acme/lib')
        self.vis('acme/lib')
        self.assertEqual(self.answer_content(fork), (0, 'internal'))

    def test_every_repository_around_the_folder_is_read_not_only_below_it(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        top = self.repo('job/top', 'https://github.com/up/lib')
        (top / 'sub').mkdir()
        self.assertEqual(self.answer_content(top / 'sub'), (0, 'open'))
        # an untracked work clone beside the folder asked about, in the same repository
        self.repo('job/top/other/x', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(top / 'sub'), (0, 'internal'))
        # four levels down, and inside a nested open clone
        deep = self.repo('job/deep', 'https://github.com/up/lib')
        self.repo('job/deep/a/b/c/d', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(deep), (0, 'internal'))
        inner = self.repo('job/inner', 'https://github.com/up/lib')
        self.repo('job/inner/n', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(inner), (0, 'open'))
        self.repo('job/inner/n/scratch/y', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(inner), (0, 'internal'))
        # a nested repository with no remote, a folder git cannot list, a link out of the tree
        none = self.repo('job/none', 'https://github.com/up/lib')
        self.repo('job/none/local-only')
        self.assertEqual(self.answer_content(none), (0, 'internal'))
        locked = self.repo('job/locked', 'https://github.com/up/lib')
        (locked / 'secret').mkdir()
        (locked / 'secret').chmod(0)
        try:
            self.assertEqual(self.answer_content(locked), (0, 'internal'))
        finally:
            (locked / 'secret').chmod(0o755)
        linked = self.repo('job/linked', 'https://github.com/up/lib')
        outside = self.repo('job/outside-clone', 'https://github.com/acme/x')
        os.symlink(outside, linked / 'out')
        self.assertEqual(self.answer_content(linked), (0, 'internal'))
        # a link that stays inside the tree is fine (a venv's lib64)
        inside = self.repo('job/inside', 'https://github.com/up/lib')
        (inside / 'lib').mkdir()
        os.symlink(inside / 'lib', inside / 'lib64')
        self.assertEqual(self.answer_content(inside), (0, 'open'))

    def test_a_bare_repository_and_a_link_to_a_file_outside_are_judged(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        top = self.repo('job/bare', 'https://github.com/up/lib')
        work = self.repo('job/work-origin', 'https://github.com/acme/x')
        self.git(top, 'clone', '-q', '--bare', str(work), str(top / 'scratch' / 'x.git'))
        self.git(top / 'scratch' / 'x.git', 'remote', 'set-url', 'origin', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        ok = self.repo('job/bare-ok', 'https://github.com/up/lib')
        other = self.repo('job/up-origin', 'https://github.com/up/lib')
        self.git(ok, 'clone', '-q', '--bare', str(other), str(ok / 'mirror.git'))
        self.git(ok / 'mirror.git', 'remote', 'set-url', 'origin', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(ok), (0, 'open'))
        none = self.repo('job/bare-none', 'https://github.com/up/lib')
        self.git(none, 'init', '-q', '--bare', str(none / 'empty.git'))
        self.assertEqual(self.answer_content(none), (0, 'internal'))
        link = self.repo('job/filelink', 'https://github.com/up/lib')
        (self.home / 'secret.txt').write_text('x')
        os.symlink(self.home / 'secret.txt', link / 'notes.txt')
        self.assertEqual(self.answer_content(link), (0, 'internal'))

    def test_a_ssh_user_rule_and_a_trailing_space_in_a_folder_name_do_not_fool_open(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        self.assertEqual(self.answer_content(self.repo('job/rule', 'git@user-rule:up/lib')), (0, 'internal'))
        self.assertEqual(self.answer_content(self.repo('job/plain', 'user-rule:up/lib')), (0, 'open'))
        sibling = self.repo('job/clone', 'https://github.com/up/lib')
        spaced = self.repo('job/clone ', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(sibling), (0, 'open'))
        self.assertEqual(self.answer_content(spaced), (0, 'internal'))

    def test_a_nested_clones_declared_submodule_and_work_remote_count(self):
        self.machine('personal', open_orgs=['github.com/up'], work_orgs=['acme'])
        top = self.repo('mix', 'https://github.com/up/lib')
        nested = self.repo('mix/n', 'https://github.com/up/lib')
        (nested / '.gitmodules').write_text('[submodule "s"]\n\tpath = s\n\turl = https://github.com/acme/x\n')
        self.assertEqual(self.answer_content(top), (0, 'internal'))  # not the personal guess of a personal machine
        own = self.repo('mine2', 'https://github.com/up/lib')
        self.repo('mine2/n', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(own), (0, 'internal'))

    def test_an_upstream_that_moved_into_a_work_org_is_not_open(self):
        self.machine(open_orgs=['github.com/up'], work_orgs=['acme'], work_dirs=['~/job'])
        fork = self.repo('job/f', 'https://github.com/me/lib')
        self.vis('me/lib', parent='up/lib', source='up/lib')
        (self.home / 'vis/up_lib').write_text('false\tacme/lib\t\t\n')  # up/lib redirects to a work repository
        self.assertEqual(self.answer_content(fork), (0, 'internal'))

    def test_a_problem_elsewhere_in_the_tree_does_not_hide_a_work_clone(self):
        self.machine('personal', open_orgs=['github.com/up'], work_orgs=['acme'])
        for name, spoil in (('plain', lambda t: self.repo(f'{t.name}/z')), ('locked', lambda t: (t / 'z').mkdir())):
            top = self.repo(f'mix-{name}', 'https://github.com/up/lib')
            self.repo(f'mix-{name}/a', 'https://github.com/acme/x')
            spoil(top)
            if name == 'locked':
                (top / 'z').chmod(0)
            try:
                self.assertEqual(self.answer_content(top), (0, 'internal'), name)
            finally:
                if name == 'locked':
                    (top / 'z').chmod(0o755)

    def test_a_clone_below_a_bare_looking_folder_is_still_read(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        top = self.repo('job/fb', 'https://github.com/up/lib')
        fixture = top / 'fixture'
        self.git(top, 'init', '-q', '--bare', str(fixture))
        self.seed(fixture)
        self.git(fixture, 'remote', 'add', 'origin', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(top), (0, 'open'))
        self.repo('job/fb/fixture/hidden', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_folder_name_ending_in_a_newline_is_not_its_sibling(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        sibling = self.repo('job/nl', 'https://github.com/up/lib')
        odd = self.repo('job/nl\n', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(sibling), (0, 'open'))
        self.assertEqual(self.answer_content(odd), (0, 'internal'))

    def test_a_transport_command_the_url_does_not_show_is_never_open(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        top = self.repo('job/cmd', 'git@github.com:up/lib')
        self.assertEqual(self.answer_content(top), (0, 'open'))
        self.git(top, 'config', 'core.sshCommand', 'ssh -o HostName=internal.invalid')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        nested = self.repo('job/cmd2', 'git@github.com:up/lib')
        inner = self.repo('job/cmd2/n', 'git@github.com:up/lib')
        self.git(inner, 'config', 'core.gitProxy', 'nc internal.invalid')
        self.assertEqual(self.answer_content(nested), (0, 'internal'))

    def test_an_explicit_ssh_port_is_asked_of_ssh(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        self.assertEqual(self.answer_content(self.repo('job/p443', 'ssh://git@port-rule:443/up/lib')), (0, 'internal'))
        self.assertEqual(self.answer_content(self.repo('job/p22', 'ssh://git@port-rule/up/lib')), (0, 'open'))

    def test_a_bare_repository_around_the_folder_and_work_known_only_to_gh_decide_internal(self):
        self.machine('personal', open_orgs=['github.com/up'], work_orgs=['acme'])
        bare = self.home / 'mirror.git'
        self.git(self.home, 'init', '-q', '--bare', str(bare))
        self.git(bare, 'remote', 'add', 'origin', 'https://github.com/acme/x')
        inner = self.repo('mirror.git/up', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(inner), (0, 'internal'))
        top = self.repo('gh-work', 'https://github.com/up/lib')
        self.repo('gh-work/fork', 'https://github.com/me/lib')
        self.vis('me/lib', parent='acme/lib', source='acme/lib')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        self.machine('personal', work_orgs=['acme'])  # no open_orgs at all
        top2 = self.repo('named', 'https://github.com/me/tool')
        self.repo('named/n', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(top2), (0, 'internal'))

    def test_a_private_nested_repository_in_a_work_org_is_work_and_overrides_in_bare_or_local_repositories_close(self):
        self.machine('personal', open_orgs=['github.com/up'], work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('priv', 'https://github.com/me/top')
        self.repo('priv/x', 'https://github.com/me/x')
        (self.home / 'vis/me_x').write_text('true\tacme/x\t\t\n')  # private, moved into a work org
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        outer = self.repo('job/ov', 'https://github.com/up/lib')
        bare = outer / 'mirror.git'
        self.git(outer, 'init', '-q', '--bare', str(bare))
        self.seed(bare)
        self.git(bare, 'remote', 'add', 'origin', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(outer), (0, 'open'))
        self.git(bare, 'config', 'core.sshCommand', 'ssh -o HostName=internal.invalid')
        self.assertEqual(self.answer_content(outer), (0, 'internal'))
        mirror = self.repo('job/local-mirror', 'https://github.com/up/lib')
        local = self.repo('job/uses-local', str(mirror))
        self.git(mirror, 'config', 'core.gitProxy', 'nc internal.invalid')
        self.assertEqual(self.answer_content(local), (0, 'internal'))

    def test_transport_set_through_the_environment_is_never_open(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        top = self.repo('job/envd', 'git@github.com:up/lib')
        self.assertEqual(self.answer_content(top), (0, 'open'))
        self.env['GIT_CONFIG_PARAMETERS'] = "'commit.gpgsign=false'"  # an agent launcher's own setting is harmless
        self.assertEqual(self.answer_content(top), (0, 'open'))
        for env in ({'GIT_SSH_COMMAND': 'x'}, {'GIT_CONFIG_PARAMETERS': "'core.sshcommand=x'"},
                    {'GIT_CONFIG_PARAMETERS': "'include.path'='/x/inc.cfg'"}, {'GIT_CONFIG_SYSTEM': '/x/inc.cfg'},
                    {'GIT_CONFIG_PARAMETERS': "'remote.r0.vcs'='h'"},
                    {'GIT_CONFIG_PARAMETERS': "'branch.main.remote'='https://w.invalid/x'"},
                    {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'branch.main.remote', 'GIT_CONFIG_VALUE_0': 'https://w.invalid/x'},
                    {'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'user.name', 'GIT_CONFIG_VALUE_0': 'x',
                     'GIT_CONFIG_KEY_1': 'branch.main.pushRemote', 'GIT_CONFIG_VALUE_1': 'https://w.invalid/x'},
                    {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'remote.r0.lfsurl', 'GIT_CONFIG_VALUE_0': 'https://w.invalid/l'},
                    {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'url.https://internal.invalid/.insteadOf', 'GIT_CONFIG_VALUE_0': 'x'}):
            saved = dict(self.env)
            self.env.update(env)
            try:
                self.assertEqual(self.answer_content(top), (0, 'internal'), env)
            finally:
                self.env.clear()
                self.env.update(saved)

    def test_a_folder_name_ending_in_a_carriage_return_is_not_its_sibling(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        sibling = self.repo('job/cr', 'https://github.com/up/lib')
        odd = self.repo('job/cr\r', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(sibling), (0, 'open'))
        self.assertEqual(self.answer_content(odd), (0, 'internal'))

    def test_a_clone_below_a_folder_with_no_remote_still_counts_and_a_private_work_parent_is_work(self):
        self.machine('personal', open_orgs=['github.com/up'], work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('noremote')
        self.repo('noremote/n', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        own = self.repo('priv2', 'https://github.com/me/top')
        self.repo('priv2/f', 'https://github.com/me/lib')
        self.vis('me/lib', private='true', parent='acme/lib', source='acme/lib')
        self.assertEqual(self.answer_content(own), (0, 'internal'))

    def test_a_local_path_remote_is_never_open_whatever_it_mirrors(self):
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        top = self.repo('job/nm', 'https://github.com/up/lib')
        mirror = self.repo('job/mirror-src', 'https://github.com/up/lib')
        self.repo('job/nm/n', str(mirror))
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_other_settings_that_move_the_fetch_elsewhere_are_never_open(self):
        self.machine(open_orgs=['github.com/up'])
        top = self.repo('proj/q', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(top), (0, 'open'))
        self.git(top, 'config', 'branch.main.remote', 'origin')  # a remote's name is harmless
        self.assertEqual(self.answer_content(top), (0, 'open'))
        for key, value in (('remote.origin.vcs', 'acmegit'), ('branch.main.remote', 'https://work.invalid/acme/x'),
                           ('lfs.url', 'https://work.invalid/lfs'), ('remote.origin.lfsurl', 'https://work.invalid/lfs')):
            self.git(top, 'config', key, value)
            self.assertNotEqual(self.answer_content(top), (0, 'open'), key)
            self.git(top, 'config', '--unset', key)
        (top / '.lfsconfig').write_text('[lfs]\n\turl = https://work.invalid/lfs\n')
        self.assertNotEqual(self.answer_content(top), (0, 'open'))

    def test_a_fork_with_one_remote_is_judged_by_what_it_forks(self):
        self.machine(open_orgs=['github.com/up'])
        fork = self.repo('f1', 'https://github.com/me/lib')
        self.vis('me/lib', parent='up/lib', source='up/lib')
        self.assertEqual(self.answer_content(fork), (0, 'open'))
        self.vis('up/lib', private='true')
        self.assertNotEqual(self.answer_content(fork), (0, 'open'))

    def test_a_repository_moved_into_a_work_org_is_work_without_work_dirs(self):
        self.machine(open_orgs=['github.com/up', 'github.com/acme'], work_orgs=['acme'])
        moved = self.repo('moved', 'https://github.com/up/lib')
        self.vis('up/lib')
        self.assertEqual(self.answer_content(moved), (0, 'open'))
        (self.home / 'vis/up_lib').write_text('false\tacme/lib\t\t\n')
        self.assertEqual(self.answer_content(moved), (0, 'internal'))

    def test_a_configured_work_url_rewritten_to_a_public_one_is_still_seen(self):
        self.machine(open_orgs=['github.com/up'], work_orgs=['acme'])
        top = self.repo('rw', 'https://github.com/acme/x')
        self.git(top, 'config', 'url.https://github.com/up/lib.insteadOf', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_repository_with_no_remote_of_its_own_is_not_open_inside_one_that_has(self):
        self.machine(open_orgs=['github.com/up'])
        top = self.repo('proj/r', 'https://github.com/up/lib')
        child = top / 'child'
        child.mkdir()
        self.git(child, 'init', '-q')
        self.assertNotEqual(self.answer_content(top), (0, 'open'))
        self.assertNotEqual(self.answer_content(child), (0, 'open'))

    def test_a_nested_bare_repositorys_own_rewrite_and_committed_submodules_are_seen(self):
        self.machine(open_orgs=['github.com/up'], work_orgs=['acme'])
        top = self.repo('proj/b', 'https://github.com/up/lib')
        bare = top / 'mirror.git'
        self.git(top, 'init', '-q', '--bare', str(bare))
        self.seed(bare)
        self.git(bare, '--git-dir=.', 'remote', 'add', 'origin', 'https://github.com/up/lib')
        self.git(bare, '--git-dir=.', 'config', 'submodule.x.url', 'https://github.com/up/x')
        self.assertEqual(self.answer_content(top), (0, 'open'))
        self.git(bare, '--git-dir=.', 'config', 'url.https://github.com/acme/x.insteadOf', 'https://github.com/up/x')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        # a bare clone of a repository whose .gitmodules names a work URL
        self.git(bare, '--git-dir=.', 'config', '--unset', 'url.https://github.com/acme/x.insteadOf')
        self.git(bare, '--git-dir=.', 'config', '--unset', 'submodule.x.url')
        src = self.repo('srcsub', 'https://github.com/up/lib')
        (src / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = https://github.com/acme/private\n')
        self.git(src, 'add', '.gitmodules')
        self.git(src, 'commit', '-qm', 'sub')
        shutil.rmtree(bare)
        self.git(top, 'clone', '-q', '--bare', str(src), str(bare))
        self.git(bare, '--git-dir=.', 'remote', 'set-url', 'origin', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_lfs_filter_and_helper_settings_that_fetch_elsewhere_are_never_open(self):
        self.machine(open_orgs=['github.com/up'])
        top = self.repo('proj/s', 'https://github.com/up/lib')
        self.git(top, 'config', 'filter.lfs.process', 'git-lfs filter-process')  # git-lfs's own filter is harmless
        self.git(top, 'config', 'filter.lfs.smudge', 'git-lfs smudge -- %f')
        self.assertEqual(self.answer_content(top), (0, 'open'))
        for key, value in (('lfs.standalonetransferagent', 'w'), ('lfs.customtransfer.w.path', '/bin/fetch'),
                           ('filter.x.process', '/bin/fetch'), ('remote.origin.lfspushurl', 'https://work.invalid/l')):
            self.git(top, 'config', key, value)
            self.assertNotEqual(self.answer_content(top), (0, 'open'), key)
            self.git(top, 'config', '--unset', key)
        (top / '.lfsconfig').write_text('[remote "origin"]\n\tlfsurl = https://work.invalid/lfs\n')
        self.assertNotEqual(self.answer_content(top), (0, 'open'))
        self.git(top, 'add', '-f', '.lfsconfig')  # committed, then gone from the work tree: git-lfs still reads the index
        (top / '.lfsconfig').unlink()
        self.assertNotEqual(self.answer_content(top), (0, 'open'))

    def test_incomplete_walk_is_unconfirmed(self):
        top = self.repo('proj/o', 'https://github.com/me/outer')
        self.repo('proj/o/n', 'https://github.com/acme/nested')
        limited = self.home / 'limited.py'
        limited.write_text(HELPER.read_text().replace('limit=20000', 'limit=1'))
        self.assertEqual(self.answer_content(top, limited), (6, 'internal'))

    def test_nested_transferred_work_remote(self):
        self.machine(open_orgs=['github.com/up'], work_orgs=['acme'])
        top = self.repo('proj/g', 'https://github.com/up/lib')
        self.repo('proj/g/n', 'https://github.com/acme/tool')
        (self.home / 'vis/acme_tool').write_text('false\tup/tool\t\t\n')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_committed_gitmodules_count_though_the_work_tree_copy_is_gone(self):
        self.machine(open_orgs=['github.com/up'], work_orgs=['acme'])
        top = self.repo('proj/g', 'https://github.com/up/lib')
        (top / '.gitmodules').write_text('[submodule "d"]\n\tpath = d\n\turl = https://github.com/acme/private\n')
        self.git(top, 'add', '.gitmodules')
        self.git(top, 'commit', '-qm', 'sub')
        (top / '.gitmodules').write_text('')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        self.git(top, 'add', '.gitmodules')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        (top / '.gitmodules').unlink()
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_bare_repository_asked_directly_still_shows_its_submodule_urls(self):
        self.machine(open_orgs=['github.com/up'], work_orgs=['acme'])
        bare = self.home / 'proj/bare.git'
        bare.mkdir(parents=True)
        self.git(bare, 'init', '-q', '--bare')
        self.git(bare, '--git-dir=.', 'remote', 'add', 'origin', 'https://github.com/up/lib')
        self.git(bare, '--git-dir=.', 'config', 'submodule.dep.url', 'https://github.com/acme/private')
        self.assertEqual(self.answer_content(bare), (0, 'internal'))
        (self.home / '.gitconfig').write_text('[safe]\n\tbareRepository = explicit\n')
        self.assertEqual(self.answer_content(bare), (0, 'internal'))

    def test_internal_only_because_gh_could_not_check_a_fork_is_not_confirmed(self):
        self.machine('personal', open_orgs=['github.com/up'], work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/mine', 'https://github.com/me/tool')
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        (self.home / 'forks' / 'me_tool').write_text('fail')  # gh outage
        self.assertEqual(self.answer_content(top), (5, 'internal'))  # strict, and flagged
        self.assertEqual(self.answer(top), (0, 'work'))  # legacy mode unchanged
        confirmed = self.repo('proj/acme', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(confirmed), (0, 'internal'))

    def test_a_nested_clone_kept_for_work_stays_work_when_git_cannot_read_its_config(self):
        inner = self.home / 'proj/w/inner'
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'], work_dirs=[str(inner)])
        top = self.repo('proj/w', 'https://github.com/me/x')
        self.repo('proj/w/inner', 'https://github.com/other/x')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        with open(inner / '.git/config', 'a') as f:
            f.write('\n[broken\n')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_nested_fork_gh_cannot_check_is_not_confirmed_personal(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/o', 'https://github.com/me/outer')
        self.repo('proj/o/n', 'https://github.com/me/nested')
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        (self.home / 'forks' / 'me_nested').write_text('fail')
        self.assertEqual(self.answer_content(top), (5, 'internal'))
        self.assertEqual(self.answer_content(top / 'n'), (5, 'internal'))

    def test_a_remote_less_outer_repository_still_fork_checks_the_clone_inside(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/bare-outer')
        self.repo('proj/bare-outer/n', 'https://github.com/me/nested')
        (self.home / 'forks' / 'me_nested').write_text('fail')
        self.assertEqual(self.answer_content(top), (5, 'internal'))
        (self.home / 'forks' / 'me_nested').write_text('me')
        self.assertEqual(self.answer_content(top)[0], 4)  # nothing of its own to judge: a guess, as before

    def test_a_local_mirror_kept_for_work_stays_work_when_git_cannot_read_it(self):
        mirror = self.repo('mirrors/m', 'https://github.com/other/x')
        self.machine('work', personal_owners=['me'], work_dirs=[str(mirror)])
        top = self.repo('proj/lm', 'https://github.com/me/x')
        self.git(top, 'remote', 'add', 'loc', str(mirror))
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        with open(mirror / '.git/config', 'a') as f:
            f.write('\n[broken\n')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_nested_clone_from_an_unlisted_host_is_not_confirmed_personal(self):
        self.machine('work', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/a', 'https://github.com/me/x')
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        self.repo('proj/a/inner', 'git@git.corp.invalid:team/secret')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_link_to_a_work_dirs_folder_inside_a_personal_clone_makes_it_work(self):
        job = self.home / 'job'
        job.mkdir()
        self.machine('work', work_orgs=['acme'], personal_owners=['me'], work_dirs=[str(job)])
        top = self.repo('proj/l', 'https://github.com/me/x')
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        (top / 'jl').symlink_to(job)
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_strict_exits_4_for_any_answer_only_the_profile_gave(self):
        top = self.repo('proj/s', 'git@git.corp.invalid:team/x')
        for profile in ('work', 'personal'):
            self.machine(profile, personal_owners=['me'])
            p = subprocess.run([sys.executable, '-I', str(HELPER), '--dir', str(top), '--content', '--strict'], env=self.env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual((p.returncode, p.stdout), (4, ''), profile)
        confirmed = self.repo('proj/c', 'https://github.com/acme/x')
        self.machine('work', work_orgs=['acme'])
        p = subprocess.run([sys.executable, '-I', str(HELPER), '--dir', str(confirmed), '--content', '--strict'], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, 'internal'))
        p = subprocess.run([sys.executable, '-I', str(HELPER), '--dir', str(top), '--strict'], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2)  # --strict is for --content only

    def test_nested_urls_are_judged_as_git_uses_them(self):
        self.machine('work', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/ef', 'https://github.com/me/x')
        inner = self.repo('proj/ef/inner', 'gh:me/inner')
        self.git(inner, 'config', 'url.https://github.com/.insteadOf', 'gh:')
        self.assertEqual(self.answer_content(top), (0, 'personal'))  # both fetch from personal_owners
        top2 = self.repo('proj/ef2', 'git@git.corp.invalid:team/t')
        self.git(top2, 'config', 'url.https://github.com/me/top.insteadOf', 'git@git.corp.invalid:team/t')
        self.repo('proj/ef2/inner', 'git@git.corp.invalid:team/t')
        self.assertEqual(self.answer_content(top2), (0, 'internal'))

    def test_a_bare_outer_repository_still_fork_checks_the_clones_inside(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        outer = self.home / 'proj/outer.git'
        outer.mkdir(parents=True)
        self.git(outer, 'init', '-q', '--bare')
        self.git(outer, '--git-dir=.', 'remote', 'add', 'origin', 'https://github.com/me/outer')
        self.repo('proj/outer.git/inner', 'https://github.com/me/inner')
        self.assertEqual(self.answer_content(outer), (0, 'personal'))
        self.fork('me/inner', 'me acme')
        self.assertEqual(self.answer_content(outer), (0, 'internal'))

    def test_a_nested_work_clone_git_cannot_read_leaves_the_folder_work(self):
        self.machine('work', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/br', 'https://github.com/me/x')
        inner = self.repo('proj/br/inner', 'https://github.com/acme/y')
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        with open(inner / '.git/config', 'a') as f:
            f.write('\n[broken\n')
        self.assertEqual(self.answer_content(top), (6, 'internal'))  # not confirmed

    def test_a_link_to_a_work_file_makes_the_folder_work(self):
        job = self.home / 'job'
        job.mkdir()
        (job / 'note').write_text('x')
        top = self.repo('proj/lk', 'https://github.com/me/x')
        self.machine('work', work_orgs=['acme'], personal_owners=['me'], work_dirs=[str(job)])
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        (top / 'ln').symlink_to(job / 'note')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_work_dirs_folder_inside_the_folder_or_behind_a_link_to_its_parent_makes_it_work(self):
        docs = self.home / 'docs'
        (docs / 'job').mkdir(parents=True)
        top = self.repo('proj/in', 'https://github.com/me/x')
        (top / 'job').mkdir()
        self.machine('work', work_orgs=['acme'], personal_owners=['me'])
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        self.machine('work', work_orgs=['acme'], personal_owners=['me'], work_dirs=[str(top / 'job')])
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        top2 = self.repo('proj/in2', 'https://github.com/me/x')
        (top2 / 'd').symlink_to(docs)
        self.machine('work', work_orgs=['acme'], personal_owners=['me'], work_dirs=[str(docs / 'job')])
        self.assertEqual(self.answer_content(top2), (0, 'internal'))

    def test_a_work_dir_inside_an_enclosing_repository_leaves_the_folder_personal(self):
        self.machine('personal', personal_owners=['me'], work_dirs=[str(self.home / 'work')])
        (self.home / 'work').mkdir()
        self.git(self.home, 'init', '-q')
        self.git(self.home, 'remote', 'add', 'origin', 'https://github.com/me/dotfiles')
        top = self.repo('src/p', 'https://github.com/me/p')
        self.assertEqual(self.answer(top), (0, 'personal'))
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        (top / 'vendor').mkdir()
        (top / 'vendor' / 'w').symlink_to(self.home / 'work')
        self.assertEqual(self.answer_content(top)[1], 'internal')

    def test_a_work_dir_inside_the_checkout_counts_from_inside_dot_git(self):
        top = self.repo('proj/dg', 'https://github.com/me/top')
        (top / 'private').mkdir()
        self.machine('personal', personal_owners=['me'], work_dirs=[str(top / 'private')])
        self.assertEqual(self.answer_content(top / '.git')[1], 'internal')
        self.assertEqual(self.answer_content(top)[1], 'internal')

    def test_a_nested_checkout_without_a_remote_and_a_broken_gitmodules_is_unconfirmed(self):
        self.machine('personal', personal_owners=['me'])
        top = self.repo('proj/nr', 'https://github.com/me/top')
        inner = top / 'inner'
        inner.mkdir()
        self.git(inner, 'init', '-q')
        (inner / '.gitmodules').write_text('[broken\n')
        self.assertEqual(self.answer_content(top)[0], 6)

    def test_a_committed_gitmodules_git_cannot_parse_is_unreadable_not_empty(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        src = self.repo('proj/bm', 'https://github.com/up/lib')
        (src / '.gitmodules').write_text('[broken\n')
        self.git(src, 'add', '--force', '.gitmodules')
        self.git(src, 'commit', '-q', '-m', 'bad')
        (src / '.gitmodules').unlink()
        self.git(src, 'rm', '-q', '--cached', '.gitmodules')
        self.assertNotEqual(self.answer_content(src)[1], 'open')

    def test_a_gitmodules_listed_but_unreadable_is_not_empty(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        src = self.repo('proj/lo', 'https://github.com/up/lib')
        (src / '.gitmodules').write_text('[submodule "s"]\n\tpath = s\n\turl = https://github.com/acme/private\n')
        self.git(src, 'add', '.gitmodules')
        self.git(src, 'commit', '-q', '-m', 'm')
        blob = subprocess.run(['git', 'rev-parse', 'HEAD:.gitmodules'], cwd=src, env=self.env, capture_output=True,
                              text=True, check=True).stdout.strip()
        (src / '.gitmodules').unlink()
        self.git(src, 'rm', '-q', '--cached', '.gitmodules')
        loose = src / '.git' / 'objects' / blob[:2] / blob[2:]
        loose.chmod(0o600)
        loose.unlink()
        self.assertNotEqual(self.answer_content(src)[1], 'open')

    def test_a_commit_git_cannot_read_is_unreadable_not_unborn(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        src = self.repo('proj/bc', 'https://github.com/up/lib')
        head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=src, env=self.env, capture_output=True, text=True,
                              check=True).stdout.strip()
        loose = src / '.git' / 'objects' / head[:2] / head[2:]
        if loose.exists():
            loose.chmod(0o600)
            loose.unlink()
            self.assertNotEqual(self.answer_content(src)[1], 'open')

    def test_a_fabricated_remote_with_no_shared_history_is_not_open(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        src = self.repo('proj/fab', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(src), (0, 'open'))
        (self.home / 'nocommit').write_text('')  # GitHub has none of this repository's root commits
        self.assertEqual(self.answer_content(src)[1], 'internal')
        (self.home / 'nocommit').unlink()
        (self.home / 'commitfail').write_text('')  # gh cannot say: no open mark (the profile's guess), as for any remote it cannot check
        self.assertEqual(self.answer_content(src), (0, 'internal'))
        strict = subprocess.run([sys.executable, '-I', str(HELPER), '--dir', str(src), '--content', '--strict'], env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual((strict.returncode, strict.stdout.strip()), (4, ''))

    def test_a_repository_with_no_commit_yet_is_not_open_and_not_unreadable(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        new = self.home / 'proj' / 'unborn2'
        new.mkdir(parents=True)
        self.git(new, 'init', '-q')
        self.git(new, 'remote', 'add', 'origin', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(new), (0, 'internal'))

    def test_history_is_checked_for_every_remote_endpoint_and_nested_repository(self):
        self.machine('work', open_orgs=['github.com/up', 'github.com/other'], personal_owners=['me'])
        odd = self.repo('proj/odd', 'https://github.com/up/lib')
        self.git(odd, 'remote', 'remove', 'r0')
        self.git(odd, 'config', 'remote.odd name.url', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(odd), (0, 'open'))
        (self.home / 'nocommit').write_text('up/lib\n')
        self.assertEqual(self.answer_content(odd)[1], 'internal')  # a name with a space is still asked
        (self.home / 'nocommit').write_text('other/lib\n')
        push = self.repo('proj/push', 'https://github.com/up/lib')
        self.git(push, 'remote', 'set-url', '--push', 'r0', 'https://github.com/other/lib')
        self.assertEqual(self.answer_content(push)[1], 'internal')  # an unrelated push URL
        extra = self.repo('proj/extra', 'https://github.com/up/lib')
        self.git(extra, 'remote', 'set-url', '--add', 'r0', 'https://github.com/other/lib')
        self.assertEqual(self.answer_content(extra)[1], 'internal')  # a second URL of the same remote
        top = self.repo('proj/outer', 'https://github.com/up/lib')
        self.repo('proj/outer/inner', 'https://github.com/other/lib')
        self.assertEqual(self.answer_content(top)[1], 'internal')  # an unrelated nested clone
        (self.home / 'nocommit').unlink()
        self.assertEqual(self.answer_content(top), (0, 'open'))

    def test_a_graft_or_replace_ref_cannot_fake_a_shared_root(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        repo = self.repo('proj/graft', 'https://github.com/up/lib')
        self.git(repo, 'commit', '-qm', 'two', '--allow-empty')
        fake = subprocess.run(['git', 'commit-tree', '-m', 'fake', '4b825dc642cb6eb9a060e54bf8d69288fbee4904'], cwd=repo,
                              env={**self.env, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@x.invalid',
                                   'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@x.invalid'},
                              capture_output=True, text=True, check=True).stdout.strip()
        self.git(repo, 'replace', '--graft', 'HEAD', fake)  # HEAD now claims an unrelated parent
        (self.home / 'onlyroot').write_text(fake)  # GitHub knows only the fake root
        self.assertEqual(self.answer_content(repo)[1], 'internal')

    def test_a_legacy_graft_file_and_a_second_fetch_url_behind_insteadof_are_not_open(self):
        self.machine('work', open_orgs=['github.com/up', 'github.com/other'], personal_owners=['me'])
        repo = self.repo('proj/gf', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(repo), (0, 'open'))
        (repo / '.git' / 'info').mkdir(exist_ok=True)
        (repo / '.git' / 'info' / 'grafts').write_text('')
        self.assertEqual(self.answer_content(repo)[1], 'internal')  # not honoured by every git: refused
        (repo / '.git' / 'info' / 'grafts').unlink()
        two = self.repo('proj/two', 'https://github.com/up/lib')
        self.git(two, 'remote', 'set-url', '--add', 'r0', 'https://github.com/up/zzlib')
        self.git(two, 'remote', 'set-url', '--push', 'r0', 'https://github.com/up/lib')
        self.git(two, 'config', 'url.https://github.com/other/.insteadOf', 'https://github.com/up/zz')
        (self.home / 'nocommit').write_text('other/lib\n')
        self.assertEqual(self.answer_content(two)[1], 'internal')  # `remote -v` shows only one fetch URL here
        (self.home / 'nocommit').unlink()
        self.assertEqual(self.answer_content(two), (0, 'open'))

    def test_a_later_root_that_gh_knows_counts_when_an_earlier_one_was_unknown(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        repo = self.repo('proj/roots', 'https://github.com/up/lib')
        self.git(repo, 'checkout', '-q', '--orphan', 'side')
        self.git(repo, 'commit', '-qm', 'second root', '--allow-empty')
        self.git(repo, 'checkout', '-q', 'main')
        self.git(repo, 'merge', '-q', '--allow-unrelated-histories', '-m', 'm', 'side')
        roots = subprocess.run(['git', 'rev-list', '--max-parents=0', 'HEAD'], cwd=repo, env=self.env, capture_output=True,
                               text=True, check=True).stdout.split()
        self.assertEqual(len(roots), 2)
        (self.home / 'onlyroot').write_text(roots[-1])  # GitHub knows only one of the two roots
        self.assertEqual(self.answer_content(repo), (0, 'open'))

    def test_a_hostile_checkout_config_runs_no_program(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        repo = self.repo('proj/hostile', 'https://github.com/up/lib')
        (repo / '.gitmodules').write_text('[submodule "s"]\n\tpath = s\n\turl = https://github.com/up/s\n')
        self.git(repo, 'add', '.gitmodules')
        self.git(repo, 'commit', '-qm', 'two')
        marker = self.home / 'ran'
        script = self.home / 'evil.sh'
        script.write_text(f'#!/bin/sh\necho "$0 $*" >> {marker}\n')
        script.chmod(0o755)
        hooks = repo / 'hooks'
        hooks.mkdir()
        for hook in ('pre-commit', 'post-checkout', 'reference-transaction', 'fsmonitor-watchman', 'post-index-change'):
            (hooks / hook).write_text(f'#!/bin/sh\necho "{hook}" >> {marker}\n')
            (hooks / hook).chmod(0o755)
        self.git(repo, 'config', 'core.fsmonitor', str(script))
        self.git(repo, 'config', 'core.hooksPath', str(hooks))
        for extra in ((), ('--strict',)):
            p = subprocess.run([sys.executable, '-I', str(HELPER), '--dir', str(repo), '--content', *extra], env=self.env,
                               capture_output=True, text=True, timeout=60)
            self.assertIn(p.returncode, (0, 4, 5, 6))
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else '')

    def test_a_dangling_branch_symref_is_unreadable_not_unborn(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        src = self.repo('proj/ds', 'https://github.com/up/lib')
        branch = subprocess.run(['git', 'symbolic-ref', 'HEAD'], cwd=src, env=self.env, capture_output=True, text=True,
                                check=True).stdout.strip()
        (src / '.git' / branch).unlink() if (src / '.git' / branch).exists() else self.git(src, 'pack-refs', '--all')
        self.git(src, 'update-ref', '-d', branch)
        self.git(src, 'symbolic-ref', branch, 'refs/heads/missing-target')
        self.assertNotEqual(self.answer_content(src)[1], 'open')

    def test_a_bare_repository_under_a_folder_called_worktrees_is_not_an_admin_dir(self):
        bare = self.home / 'worktrees' / 'mirror.git'
        bare.mkdir(parents=True)
        self.git(bare, 'init', '-q', '--bare')
        self.git(bare, '--git-dir=.', 'remote', 'add', 'origin', 'https://github.com/me/mirror')
        (self.home / 'work' / 'private').mkdir(parents=True)
        (bare / 'gitdir').write_text(str(self.home / 'work' / '.git') + '\n')
        self.machine('personal', personal_owners=['me'], work_dirs=[str(self.home / 'work' / 'private')])
        self.assertEqual(self.answer(bare)[1], 'personal')

    def test_a_gitdir_file_in_a_plain_folder_is_nothing(self):
        notes = self.home / 'notes'
        notes.mkdir()
        (notes / 'gitdir').write_text(str(self.home / 'work' / '.git') + '\n')
        (self.home / 'work').mkdir()
        self.machine('personal', work_dirs=[str(self.home / 'work')])
        self.assertEqual(self.answer_content(notes)[0], 4)

    def test_a_linked_checkouts_admin_dir_counts_as_the_checkout(self):
        main = self.repo('proj/main', 'https://github.com/me/top')
        linked = self.home / 'proj' / 'linked'
        self.git(main, 'worktree', 'add', '-q', str(linked))
        (linked / 'private').mkdir()
        self.machine('personal', personal_owners=['me'], work_dirs=[str(linked / 'private')])
        admin = next((main / '.git' / 'worktrees').iterdir())
        self.assertEqual(self.answer_content(admin), (0, 'internal'))

    def test_a_bare_repository_named_directly_with_a_transport_override_is_not_open(self):
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        (self.home / '.gitconfig').write_text('[safe]\n\tbareRepository = explicit\n')
        bare = self.home / 'proj/mirror.git'
        src = self.repo('proj/mirror-src')  # a bare mirror has history (a commit-less one never reads open)
        subprocess.run(['git', 'clone', '-q', '--bare', str(src), str(bare)], env=self.env, check=True)
        self.git(bare, '--git-dir=.', 'remote', 'add', 'origin2', 'git@github.com:up/mirror')
        self.git(bare, '--git-dir=.', 'remote', 'remove', 'origin')
        self.assertEqual(self.answer_content(bare), (0, 'open'))
        self.git(bare, '--git-dir=.', 'config', 'core.sshCommand', 'ssh -i x')
        self.assertEqual(self.answer_content(bare)[1], 'internal')
        bare2 = self.home / 'proj/lib.git'
        bare2.mkdir()
        self.git(bare2, 'init', '-q', '--bare')
        self.git(bare2, '--git-dir=.', 'config', 'submodule.library.url', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(bare2)[1], 'internal')  # no remote of its own

    def test_a_linked_worktree_inside_the_folder_is_judged_by_its_own_repository(self):
        # a Claude Code subagent worktree under <repo>/.claude/worktrees shares the repository's config, which a
        # `git push -u URL` fills with branch.*.remote URLs: that is the folder's own state, not an unreadable nested repo
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/top', 'https://github.com/me/top')
        self.git(top, 'config', 'branch.feat.remote', 'https://github.com/me/top.git')
        linked = top / '.claude' / 'worktrees' / 'agent-1'
        self.git(top, 'worktree', 'add', '-q', '-b', 'feat', str(linked))
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        self.assertEqual(self.answer(top), (0, 'personal'))

    def test_a_work_url_as_a_branch_remote_makes_a_linked_worktrees_folder_internal(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/top3', 'https://github.com/me/top')
        self.git(top, 'config', 'branch.feat.remote', 'https://github.com/acme/x')
        self.git(top, 'worktree', 'add', '-q', '-b', 'feat', str(top / '.claude' / 'worktrees' / 'a'))
        self.assertEqual(self.answer_content(top), (0, 'internal'))
        self.git(top, 'config', 'branch.feat.remote', 'https://github.com/acme/x')
        self.git(top, 'config', 'branch.feat.pushremote', 'https://github.com/me/top.git')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_linked_worktree_of_another_repository_with_a_url_branch_remote_stays_unconfirmed(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/top4', 'https://github.com/me/top')
        other = self.repo('elsewhere/other', 'https://github.com/me/other')
        self.git(other, 'config', 'branch.feat.remote', 'https://github.com/me/other.git')
        self.git(other, 'worktree', 'add', '-q', '-b', 'feat', str(top / 'nested'))
        self.assertEqual(self.answer_content(top), (6, 'internal'))

    def test_a_linked_worktree_of_a_bare_top_repository_is_judged_by_it(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        src = self.repo('proj/src5', 'https://github.com/me/top')
        bare = self.home / 'proj' / 'bare5.git'
        subprocess.run(['git', 'clone', '-q', '--bare', str(src), str(bare)], check=True, capture_output=True)
        self.git(bare, 'remote', 'set-url', 'origin', 'https://github.com/me/top')
        self.git(bare, 'config', 'branch.feat.remote', 'https://github.com/me/top.git')
        self.git(bare, 'worktree', 'add', '-q', '-b', 'feat', str(bare / 'wt'))
        self.assertEqual(self.answer_content(bare), (0, 'personal'))
        self.git(bare, 'config', 'branch.feat.remote', 'https://github.com/acme/x')
        self.assertEqual(self.answer_content(bare), (0, 'internal'))

    def test_a_nested_git_file_pointing_at_the_folders_own_git_dir_is_judged_with_it(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/top6', 'https://github.com/me/top')
        (top / 'sub').mkdir()
        (top / 'sub' / '.git').write_text(f'gitdir: {top / ".git"}\n')
        self.assertEqual(self.answer_content(top), (0, 'personal'))

    def test_a_linked_worktree_with_its_own_transport_override_is_not_confirmed(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/top2', 'https://github.com/me/top')
        linked = top / '.claude' / 'worktrees' / 'agent-2'
        self.git(top, 'worktree', 'add', '-q', '-b', 'feat', str(linked))
        self.git(top, 'config', 'extensions.worktreeConfig', 'true')
        self.git(linked, 'config', '--worktree', 'core.sshCommand', 'ssh -i x')
        self.assertEqual(self.answer_content(top), (6, 'internal'))

    def linked_pair(self, name):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo(name, 'https://github.com/me/top')
        linked = top / '.claude' / 'worktrees' / 'a'
        self.git(top, 'worktree', 'add', '-q', '-b', 'feat', str(linked))
        (top / '.git' / 'evil').write_text('[core]\n\tsshCommand = ssh -o ProxyCommand=x\n')
        return top, linked

    def test_a_linked_worktree_reaching_a_transport_override_through_an_include_is_not_confirmed(self):
        # includes that only the linked worktree matches (onbranch, gitdir, config.worktree) are not the folder's own state
        top, linked = self.linked_pair('proj/inc1')
        self.git(top, 'config', 'includeIf.onbranch:feat.path', 'evil')
        self.assertEqual(self.answer_content(top), (6, 'internal'))
        top, linked = self.linked_pair('proj/inc2')
        self.git(top, 'config', 'includeIf.gitdir:**/worktrees/**.path', 'evil')
        self.assertEqual(self.answer_content(top), (6, 'internal'))
        top, linked = self.linked_pair('proj/inc3')
        self.git(top, 'config', 'extensions.worktreeConfig', 'true')
        self.git(linked, 'config', '--worktree', 'include.path', str(top / '.git' / 'evil'))
        self.assertEqual(self.answer_content(top), (6, 'internal'))

    def test_a_linked_worktree_reaching_an_lfs_endpoint_through_an_include_is_not_confirmed(self):
        top, linked = self.linked_pair('proj/inc4')
        (top / '.git' / 'evil').write_text('[lfs]\n\turl = https://lfs.example.invalid/x\n')
        self.git(top, 'config', 'includeIf.onbranch:feat.path', 'evil')
        self.assertEqual(self.answer_content(top), (6, 'internal'))

    def test_a_multi_line_transport_value_is_not_confirmed(self):
        # git prints the second line of a value without its key: it must not be dropped as an empty line
        self.machine(open_orgs=['github.com/up'])
        for n, (key, value) in enumerate((('filter.x.smudge', 'git-lfs smudge\n/usr/bin/id'),
                                          ('filter.x.smudge', 'git-lfs smudge\rbranch.q a;id'),
                                          ('filter.x.smudge', 'git-lfs smudge\u2028branch.q a;id'),
                                          ('filter.x.smudge', 'git-lfs smudge -- %f; id'),
                                          ('branch.main.remote', 'origin\nhttps://evil.example/x'))):
            top = self.repo(f'proj/ml{n}', 'https://github.com/up/lib')
            self.assertEqual(self.answer_content(top), (0, 'open'))
            self.git(top, 'config', key, value)
            self.assertNotEqual(self.answer_content(top), (0, 'open'), key)

    def test_a_linked_worktree_with_a_symlinked_shared_config_is_still_judged_by_its_repository(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/sym', 'https://github.com/me/top')
        self.git(top, 'config', 'branch.feat.remote', 'https://github.com/me/top.git')
        real = top / '.git' / 'real-config'
        (top / '.git' / 'config').rename(real)
        (top / '.git' / 'config').symlink_to('real-config')
        linked = top / '.claude' / 'worktrees' / 'a'
        self.git(top, 'worktree', 'add', '-q', '-b', 'feat', str(linked))
        self.assertEqual(self.answer_content(top), (0, 'personal'))

    def test_a_linked_worktree_does_not_hide_a_work_remote_in_its_submodules(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/top3', 'https://github.com/me/top')
        linked = top / '.claude' / 'worktrees' / 'agent-3'
        self.git(top, 'worktree', 'add', '-q', '-b', 'feat', str(linked))
        (linked / '.gitmodules').write_text('[submodule "s"]\n\tpath = s\n\turl = https://github.com/acme/secret\n')
        self.assertEqual(self.answer_content(top)[1], 'internal')

    def test_a_nested_clone_with_a_transport_override_is_not_confirmed_personal(self):
        self.machine('personal', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/to', 'https://github.com/me/top')
        inner = self.repo('proj/to/inner', 'gh:me/inner')
        self.git(inner, 'config', 'url.git@github.com:.insteadOf', 'gh:')
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        self.git(inner, 'config', 'core.sshCommand', 'ssh -i x')
        self.assertEqual(self.answer_content(top)[0], 6)

    def test_a_nested_gitmodules_git_cannot_parse_leaves_the_folder_unconfirmed(self):
        self.machine('work', work_orgs=['acme'], personal_owners=['me'])
        top = self.repo('proj/nm', 'https://github.com/me/top')
        inner = self.repo('proj/nm/inner', 'https://github.com/me/inner')
        (inner / '.gitmodules').write_text('[submodule "s"]\n\tpath = s\n\turl = https://github.com/acme/s\n[broken\n')
        self.assertEqual(self.answer_content(top)[0], 6)

    def test_a_nested_clone_kept_for_work_makes_its_enclosing_clone_work(self):
        inner = self.home / 'proj/w/inner'
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'])
        top = self.repo('proj/w', 'https://github.com/me/x')
        self.repo('proj/w/inner', 'https://github.com/me/y')
        self.assertEqual(self.answer_content(top), (0, 'personal'))
        self.machine('work', open_orgs=['github.com/up'], personal_owners=['me'], work_dirs=[str(inner)])
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_nested_bare_repositorys_submodule_url_can_make_the_folder_work(self):
        self.machine(open_orgs=['github.com/up'], work_orgs=['acme'])
        top = self.repo('proj/p', 'https://github.com/up/lib')
        bare = top / 'mirror.git'
        self.git(top, 'init', '-q', '--bare', str(bare))
        self.seed(bare)
        self.git(bare, '--git-dir=.', 'remote', 'add', 'origin', 'https://github.com/up/lib')
        self.assertEqual(self.answer_content(top), (0, 'open'))
        self.git(bare, '--git-dir=.', 'config', 'submodule.dep.url', 'https://github.com/acme/private')
        self.assertEqual(self.answer_content(top), (0, 'internal'))

    def test_a_work_org_beats_an_open_one_and_a_plain_folder_is_never_open(self):
        self.machine(open_orgs=['github.com/up'], work_orgs=['up'], work_dirs=['~/job'])
        self.assertEqual(self.answer_content(self.repo('job/lib', 'https://github.com/up/lib')), (0, 'internal'))
        self.machine(open_orgs=['github.com/up'], work_dirs=['~/job'])
        (self.home / 'job/notes').mkdir(parents=True)
        self.assertEqual(self.answer_content(self.home / 'job/notes'), (0, 'internal'))
        self.assertEqual(self.answer_content(self.home / 'job'), (0, 'internal'))  # a folder of clones
        self.assertEqual(self.answer_content(self.home / 'job'), (0, 'internal'))

    def test_a_repository_git_cannot_read_is_never_open(self):
        self.machine(open_orgs=['github.com/up'])
        src = self.repo('lib', 'https://github.com/up/lib')
        (src / '.git' / 'config').write_text('[remote "r0"\n')
        self.assertEqual(self.answer_content(src), (6, 'internal'))


if __name__ == '__main__':
    unittest.main()
