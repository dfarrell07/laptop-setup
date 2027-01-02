#!/usr/bin/env python3
"""roles/git_repos skips repos on hosts it cannot use this run (unreachable, or internal with no Red Hat git key)
instead of failing them, and leaves the other repos alone (real Ansible engine, temporary HOME)."""
from pathlib import Path
import os
import re
import shutil
import socket
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
if not ANSIBLE.exists() and shutil.which('ansible-playbook'):
    ANSIBLE = Path(shutil.which('ansible-playbook'))
TIMEOUT = int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '120'))
UNREACHABLE = '192.0.2.1'  # TEST-NET-1: never answers


def git(*args, cwd=None):
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
                        'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'})


class GitReposSkipTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()  # macOS temp dirs sit under /var, a link to /private/var
        self.addCleanup(shutil.rmtree, self.home)
        (self.home / '.ssh').mkdir(mode=0o700)
        key = self.home / 'hostkey'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
        hostkey = ' '.join((self.home / 'hostkey.pub').read_text().split()[:2])
        # seeded hosts, so only the probe (or the key check) can keep their repos out
        (self.home / '.ssh/known_hosts').write_text(f'{UNREACHABLE} {hostkey}\n127.0.0.1 {hostkey}\n')
        # a reachable repo the skips must not touch: a local bare repo with one commit
        self.bare = self.home / 'upstream.git'
        work = self.home / 'work'
        git('init', '-q', '--bare', str(self.bare))
        git('init', '-q', str(work))
        (work / 'f').write_text('x')
        git('add', 'f', cwd=work)
        git('commit', '-q', '-m', 'c', cwd=work)
        git('push', '-q', str(self.bare), 'HEAD:refs/heads/main', cwd=work)
        git('--git-dir', str(self.bare), 'symbolic-ref', 'HEAD', 'refs/heads/main')

    def run_role(self, repos, **extra):
        variables = {
            'ansible_facts': {'user_dir': str(self.home)}, 'common_project_root': str(ROOT), 'profile': 'work',
            'git_repos_base_dir': str(self.home / 'src'), 'git_repos_list': repos, 'git_repos_pull': True,
            'git_repos_clone_timeout': 300, 'git_repos_category_filter': '', 'git_repos_work_categories': ['t'],
            'git_repos_personal_categories': ['t'],
            'dotfiles_github_user': 'me', 'dotfiles_ssh_redhat_key_basename': 'id_rh',
            'is_dnf': True, 'is_apt': False, 'is_macos': False, 'is_linux': True, **extra}
        play = [{'hosts': 'localhost', 'gather_facts': False, 'vars': variables,
                 'tasks': [{'ansible.builtin.include_tasks': str(ROOT / 'roles/git_repos/tasks/main.yml')}]}]
        playbook = self.home / 'play.yml'
        playbook.write_text(yaml.safe_dump(play))
        return subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)],
                              capture_output=True, text=True, timeout=TIMEOUT, cwd=self.home,
                              env={**os.environ, 'HOME': str(self.home), 'ANSIBLE_LOCAL_TEMP': str(self.home / 'tmp'),
                                   'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh')})

    def local_repo(self):
        return {'url': f'file://{self.bare}', 'dest': 'local/repo', 'category': 't'}

    def run_update(self, path, register='git_repos_pull_results'):
        tasks = yaml.safe_load((ROOT / 'roles/git_repos/tasks/main.yml').read_text())
        task = next(t for t in tasks if t.get('register') == register)
        command = task.get('ansible.builtin.shell') or task['ansible.builtin.command']
        return subprocess.run(command['cmd'], shell=True, cwd=path, text=True, capture_output=True,
                              env=dict(os.environ, HOME=str(self.home), GIT_CONFIG_NOSYSTEM='1'))

    def advance_upstream(self, name):
        work = self.home / 'work'
        (work / name).write_text('upstream')
        git('add', '-f', name, cwd=work)
        git('commit', '-qm', 'update', cwd=work)
        git('push', '-q', str(self.bare), 'HEAD:refs/heads/main', cwd=work)

    def test_pull_preserves_ignored_files_and_updates_clean_clones(self):
        local = self.home / 'src/local/repo'
        clean = self.home / 'src/clean'
        for path in (local, clean):
            git('clone', '-q', str(self.bare), str(path))
        (local / '.git/info/exclude').write_text('.env.local\n')
        (local / '.env.local').write_text('local')
        self.advance_upstream('.env.local')
        result = self.run_update(local)
        self.assertEqual((local / '.env.local').read_text(), 'local')
        self.assertNotEqual(result.returncode, 0)  # Report failed pulls includes stderr
        self.assertIn('.env.local', result.stderr)
        result = self.run_update(clean)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((clean / '.env.local').read_text(), 'upstream')

    def test_pull_fails_where_there_is_no_upstream(self):
        local = self.home / 'src/local/repo'
        git('clone', '-q', str(self.bare), str(local))
        self.advance_upstream('other')
        for name, command in (('detached', ['checkout', '-q', '--detach']), ('untracked', ['checkout', '-q', '-b', 'topic'])):
            with self.subTest(name):
                git(*command, cwd=local)
                result = self.run_update(local)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertFalse((local / 'other').exists())

    def test_pull_reports_and_preserves_staged_and_unstaged_work(self):
        local = self.home / 'src/local/repo'
        git('clone', '-q', str(self.bare), str(local))
        for setting in ('pull.rebase', 'rebase.autoStash', 'merge.autoStash'):
            git('config', setting, 'true', cwd=local)
        original = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=local, text=True).strip()
        self.advance_upstream('other')
        for staged in (True, False):
            with self.subTest(staged=staged):
                git('reset', '--hard', original, cwd=local)
                (local / 'f').write_text('draft')
                if staged:
                    git('add', 'f', cwd=local)
                    (local / 'f').write_text('x')
                result = self.run_update(local)
                self.assertEqual(subprocess.check_output(['git', 'show', ':f'], cwd=local), b'draft' if staged else b'x')
                self.assertEqual((local / 'f').read_text(), 'x' if staged else 'draft')
                self.assertFalse((local / 'other').exists())
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), 'dirty')

    def test_dirty_skip_names_the_checkout_and_allows_clean_updates(self):
        local = self.home / 'src/local/repo'
        clean = self.home / 'src/clean'
        for path in (local, clean):
            git('clone', '-q', self.bare.as_uri(), str(path))
        (local / 'f').write_text('draft')
        self.advance_upstream('other')
        result = self.run_role([self.local_repo(), dict(self.local_repo(), dest='clean')])
        self.assertIn('Skipping local/repo', result.stdout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((local / 'other').exists())
        self.assertEqual((clean / 'other').read_text(), 'upstream')

    def test_repo_recovery_checks_detached_head_ignored_files_and_worktrees(self):
        undo = (ROOT / 'docs/rollout-recovery.md').read_text().split('## repos\n')[1].split('## containers\n')[0]
        commands = dict(re.findall(r'`git -C <dir> (log|status|worktree) ([a-zA-Z =-]+)`', undo))
        clone = self.home / 'clone'
        git('clone', '-q', str(self.bare), str(clone))

        def check(command):
            return subprocess.check_output(['git', command, *commands[command].split()], text=True, cwd=clone,
                                           env={**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'})

        self.assertFalse(check('log'))
        git('checkout', '-q', '--detach', cwd=clone)
        git('commit', '--allow-empty', '-qm', 'only here', cwd=clone)
        self.assertTrue(check('log'))
        (clone / '.git/info/exclude').write_text('private\n')
        (clone / 'private').touch()
        self.assertIn('private', check('status'))
        git('worktree', 'add', '--detach', str(self.home / 'extra'), cwd=clone)
        self.assertIn('extra', check('worktree'))

    def assert_skipped_cleanly(self, result, warning):
        out = ' '.join(result.stdout.split())  # either stdout callback, wrapped or not
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(out.count(warning), 1, out)
        self.assertNotIn('FAILED', out)
        self.assertNotIn('fatal:', out)
        self.assertTrue((self.home / 'src/local/repo/f').exists(), out)  # the reachable repo cloned as usual

    def test_unreachable_host_is_skipped_with_one_warning_even_when_pulling(self):
        # an existing clone of the internal repo: make update's pull must not fail the run off the VPN
        existing = self.home / 'src/internal/repo'
        git('init', '-q', str(existing))
        git('remote', 'add', 'origin', f'git@{UNREACHABLE}:group/repo.git', cwd=existing)
        repos = [{'url': f'git@{UNREACHABLE}:group/repo.git', 'dest': 'internal/repo', 'category': 't'},
                 {'url': f'ssh://me@{UNREACHABLE}:2222/other.git', 'dest': 'internal/other', 'category': 't'},
                 self.local_repo()]
        result = self.run_role(repos)
        self.assert_skipped_cleanly(result, f'Skipping repos on {UNREACHABLE} this run: unreachable (VPN down?)')
        self.assertFalse((self.home / 'src/internal/other').exists())
        self.assertNotIn('no known_hosts entry', result.stdout)

    def test_a_dest_with_no_commit_is_reported_not_passed(self):
        # what a clone killed mid-way, or still running after an earlier timeout, leaves behind
        git('init', '-q', str(self.home / 'src/local/repo'))
        result = self.run_role([self.local_repo()], git_repos_pull=False)
        out = ' '.join(result.stdout.split())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('FAILED to clone', out)
        self.assertIn('no commit checked out', out)

    def test_existing_destination_requires_the_expected_origin_for_owner_hooks(self):
        repos = []
        for dest, url in [('other', 'https://example.invalid/unrelated.git'),
                          ('wrong', 'https://github.com/me/unrelated.git'), ('right', 'git@github.com:me/right.git')]:
            directory = self.home / 'src' / dest
            git('init', '-q', str(directory))
            git('remote', 'add', 'origin', url, cwd=directory)
            repos.append({'url': f'https://github.com/me/{dest}.git', 'dest': dest, 'hooks': True})
        self.kept_by_probe(repos, only=("Opt the owner's repos into their own .githooks",),
                           git_repos_filtered=repos, git_repos_available_dests=['other', 'wrong', 'right'],
                           dotfiles_github_user='me')
        for repo in repos:
            dest = repo['dest']
            result = subprocess.run(['git', 'config', '--local', '--get', 'laptop.repoHooks'],
                                    cwd=self.home / 'src' / dest, capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), '.githooks' if dest == 'right' else '', dest)

    def test_origin_matches_forge_spellings_and_global_rewrites_only(self):
        url = 'https://gitlab.example/group/repo'
        plain = 'alice@build:src/project.git'
        cases = [('scp', url, 'git@gitlab.example:group/repo.git'),
                 ('ssh', url, 'ssh://git@gitlab.example/group/repo.git'),
                 ('global', url, 'git@mirror.example:group/repo'),
                 ('exact', plain, plain),
                 ('other-host', url, 'git@other.example:group/repo.git'),
                 ('other-user', url, 'alice@gitlab.example:group/repo.git'),
                 ('other-ssh-user', plain, 'bob@build:src/project.git'),
                 ('absolute', 'git@build:src/project.git', 'ssh://git@build/src/project.git'),
                 ('local-rewrite', url, 'https://elsewhere.example/group/repo')]
        repos = []
        for dest, configured, origin in cases:
            clone = self.home / 'src' / dest
            git('init', '-q', str(clone))
            git('remote', 'add', 'origin', origin, cwd=clone)
            if dest == 'local-rewrite':
                # A checkout's own config must not decide what the configured repository is.
                git('config', 'url.https://elsewhere.example/.insteadOf', 'https://gitlab.example/', cwd=clone)
            repos.append({'url': configured, 'dest': dest})
        with (self.home / '.gitconfig').open('a') as config:
            config.write('[url "git@mirror.example:"]\n\tinsteadOf = https://gitlab.example/\n')
        kept = self.kept_by_probe(
            repos, only=('Check existing repository origins', 'Set available repo destinations fact'),
            git_repos_clone_results={'results': [{'item': r, 'changed': False, 'failed': False} for r in repos]},
            git_repos_filtered="{{ git_repos_list | selectattr('dest', 'in', git_repos_available_dests) | list }}")
        self.assertEqual(kept, ['scp', 'ssh', 'global', 'exact'])

    def test_only_matching_checkouts_get_fork_remote_changes(self):
        repos = []
        for dest in ('different', 'missing', 'multiple', 'conflict', 'matching'):
            clone = self.home / 'src' / dest
            repo = dict(self.local_repo(), dest=dest, extra_remotes=[{'name': 'fork', 'url': 'new'}])
            repos.append(repo)
            git('clone', '-q', repo['url'], str(clone))
            if dest == 'different':
                # A local path without the .git suffix can be a separate repository.
                git('remote', 'set-url', 'origin', repo['url'].removesuffix('.git'), cwd=clone)
            elif dest == 'missing':
                git('remote', 'remove', 'origin', cwd=clone)
            elif dest == 'multiple':
                git('remote', 'set-url', '--add', 'origin', 'unrelated', cwd=clone)
            elif dest == 'conflict':
                repos.append(dict(repo, url=f'file://{self.home}/other'))
            git('remote', 'add', 'fork', 'original', cwd=clone)
            git('remote', 'set-url', '--push', 'fork', 'private', cwd=clone)
        result = self.run_role(repos, git_repos_pull=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for repo in repos:
            dest = repo['dest']
            with self.subTest(dest=dest):
                for flag, old in [([], 'original'), (['--push'], 'private')]:
                    url = subprocess.check_output(['git', 'remote', 'get-url', *flag, 'fork'],
                                                  cwd=self.home / 'src' / dest, text=True)
                    self.assertEqual(url.strip(), 'new' if dest == 'matching' else old)

    def test_match_user_applies_to_both_ssh_lookups(self):
        (self.home / '.ssh/config').write_text('Host fixture\n  HostName 127.0.0.1\n'
                                              'Match user git\n  Port 2222\n  HostKeyAlias work-key\n')
        repos = [{'url': 'git@fixture:a', 'dest': 'a'}, {'url': 'ssh://git@fixture/b', 'dest': 'b'},
                 {'url': 'other@fixture:c', 'dest': 'c'}]
        only = ('Parse SSH git URLs', 'Set git hosts to probe', 'Check for an ssh client config',
                'Resolve SSH git hosts through the ssh config', 'Set git host probes',
                'Check SSH git repo hosts are in known_hosts', 'Defer SSH repos whose host key is not seeded')
        self.assertEqual(self.kept_by_probe(repos, only=only, git_repos_filtered=repos), ['c'])
        self.assertIn('work-key', self.probe_output)
        self.assertIn('|127.0.0.1|2222', self.probe_output)

    def test_clones_abort_stalled_transfers(self):
        tasks = {t.get('name'): t for t in yaml.safe_load((ROOT / 'roles/git_repos/tasks/main.yml').read_text())}
        clone = tasks['Clone repositories']
        self.assertFalse(clone['ansible.builtin.git'].get('accept_newhostkey'))
        self.assertIn('StrictHostKeyChecking=yes', clone['ansible.builtin.git']['ssh_opts'])
        unshallow = tasks['Fetch full history and all branches for formerly shallow clones']
        for opts in (clone['ansible.builtin.git']['ssh_opts'], unshallow['environment']['GIT_SSH_COMMAND']):
            for option in ('ConnectTimeout=', 'ServerAliveInterval=', 'ServerAliveCountMax='):
                self.assertIn(option, opts)
        for task in (clone, unshallow):
            self.assertIn('GIT_HTTP_LOW_SPEED_LIMIT', task['environment'])
            self.assertIn('GIT_HTTP_LOW_SPEED_TIME', task['environment'])
            self.assertIn('git_repos_clone_timeout', task['timeout'])

    def test_internal_host_without_the_red_hat_key_is_skipped(self):
        listener = socket.create_server(('127.0.0.1', 0))  # answers the probe; nothing may get as far as ssh
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        repos = [{'url': f'ssh://127.0.0.1:{port}/repo.git', 'dest': 'internal/repo', 'category': 't'},
                 self.local_repo()]
        result = self.run_role(repos, dotfiles_ssh_work_hosts=[{'host': '127.0.0.1', 'user': 'git'}])
        self.assert_skipped_cleanly(
            result, 'no Red Hat git key (~/.ssh/id_rh): add vault_rh_git_key (make vault-edit), then make apply')
        self.assertNotIn('VPN down?', result.stdout)

    def kept_by_probe(self, repos, env=None, until='Skip repos on unreachable git hosts', only=None, **extra):
        """Run the role's tasks up to and including the task named until (or just the tasks named in only); return the
        dests it keeps."""
        tasks = yaml.safe_load((ROOT / 'roles/git_repos/tasks/main.yml').read_text())
        end = next(i for i, t in enumerate(tasks) if t.get('name') == until)
        tasks = [t for t in tasks if t.get('name') in only] if only else tasks[:end + 1]
        if only and 'Set git host probes' in only:
            tasks.append({'ansible.builtin.debug': {'var': '_git_repos_probe'}})
        tasks += [{'ansible.builtin.debug': {'msg': 'KEPT={{ git_repos_filtered | map(attribute="dest") | join(",") }}'}}]
        variables = {'ansible_facts': {'user_dir': str(self.home)}, 'profile': 'work', 'git_repos_list': repos,
                     'git_repos_base_dir': str(self.home / 'src'), 'git_repos_category_filter': '',
                     'git_repos_work_categories': ['t'], 'git_repos_personal_categories': ['t'],
                     'dotfiles_ssh_redhat_key_basename': 'id_rh', **extra}
        playbook = self.home / 'probe.yml'
        playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': variables,
                                             'tasks': tasks}]))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)], capture_output=True,
                                text=True, timeout=TIMEOUT, cwd=self.home,
                                env={**os.environ, 'HOME': str(self.home),
                                     'ANSIBLE_VAULT_PASSWORD_FILE': str(ROOT / 'scripts/vault-pass-ci.sh'), **(env or {})})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.probe_output = ' '.join(result.stdout.split())
        return re.search(r'KEPT=([a-z0-9,/]*)', result.stdout).group(1).split(',')

    def test_only_repos_on_the_port_that_failed_are_dropped(self):
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)
        open_port = listener.getsockname()[1]
        closed = socket.create_server(('127.0.0.1', 0))
        closed_port = closed.getsockname()[1]
        closed.close()  # nothing listens there now
        repos = [{'url': f'ssh://git@127.0.0.1:{closed_port}/a.git', 'dest': 'a', 'category': 't'},
                 {'url': f'https://127.0.0.1:{open_port}/b.git', 'dest': 'b', 'category': 't'},
                 {'url': f'git@{UNREACHABLE}:c.git', 'dest': 'c', 'category': 't'},
                 {'url': f'https://{UNREACHABLE}/d.git', 'dest': 'd', 'category': 't'},
                 {'url': 'https://github.com/me/e', 'dest': 'e', 'category': 't'},
                 # every URL form git reaches over ssh is probed, not only git@ and ssh://
                 {'url': f'me@{UNREACHABLE}:f.git', 'dest': 'f', 'category': 't'},
                 {'url': f'{UNREACHABLE}:g.git', 'dest': 'g', 'category': 't'},
                 {'url': f'git+ssh://git@127.0.0.1:{closed_port}/h.git', 'dest': 'h', 'category': 't'}]
        self.assertEqual(self.kept_by_probe(repos, {'https_proxy': '', 'HTTPS_PROXY': ''}), ['b', 'e'])
        # behind a proxy git reaches HTTPS hosts through it, so a direct probe says nothing about them
        self.assertEqual(self.kept_by_probe(repos, {'https_proxy': 'http://proxy.example.internal:3128'}),
                         ['b', 'd', 'e'])

    def test_the_ssh_config_decides_where_a_host_is_probed(self):
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)
        # an alias to a listening port, a host behind a jump host (never probed), and a plain unreachable host
        (self.home / '.ssh/config').write_text(
            f'Host gerrit-alias\n  HostName 127.0.0.1\n  Port {listener.getsockname()[1]}\n'
            f'Host jumped.example.internal\n  ProxyJump bastion.example.internal\n')
        repos = [{'url': 'git@gerrit-alias:a.git', 'dest': 'a', 'category': 't'},
                 {'url': 'ssh://jumped.example.internal/b.git', 'dest': 'b', 'category': 't'},
                 {'url': f'git@{UNREACHABLE}:c.git', 'dest': 'c', 'category': 't'}]
        self.assertEqual(self.kept_by_probe(repos), ['a', 'b'])

    def test_internal_repos_are_kept_when_the_red_hat_key_is_there(self):
        until = 'Skip repos on internal hosts without the Red Hat git key'
        work = {'dotfiles_ssh_work_hosts': [{'host': '127.0.0.1'}, {'host': 'internal-alias'}]}
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        (self.home / '.ssh/config').write_text(f'Host internal-alias\n  HostName 127.0.0.1\n  Port {port}\n')
        repos = [{'url': f'ssh://127.0.0.1:{port}/r.git', 'dest': 'r', 'category': 't'},
                 {'url': 'me@internal-alias:s.git', 'dest': 's', 'category': 't'}]  # scp-like, user other than git
        self.assertEqual(self.kept_by_probe(repos, until=until, **work), [''])  # no key: dropped
        (self.home / '.ssh/id_rh').write_text('placeholder')
        self.assertEqual(self.kept_by_probe(repos, until=until, **work), ['r', 's'])

    def test_known_hosts_check_looks_up_the_name_and_port_ssh_will(self):
        hostkey = ' '.join((self.home / 'hostkey.pub').read_text().split()[:2])
        with open(self.home / '.ssh/known_hosts', 'a') as known_hosts:
            for name in ('seeded.example.internal', '[seeded.example.internal]:2223', '[portonly.example.internal]:29418',
                         'cfgport.example.internal', 'keyed-alias', 'aliased.example.internal'):
                known_hosts.write(f'{name} {hostkey}\n')
        (self.home / '.ssh/config').write_text(
            'Host cfgport.example.internal\n  Port 2225\n'
            'Host keyed.example.internal\n  HostName other.example.internal\n  HostKeyAlias keyed-alias\n  Port 2226\n'
            'Host aliased.example.internal\n  HostKeyAlias unseeded-alias\n'
            'Host renamed.example.internal\n  HostName seeded.example.internal\n')
        urls = {
            'a': 'ssh://git@seeded.example.internal/a.git',
            'b': 'ssh://git@seeded.example.internal:22/b.git',
            'c': 'ssh://git@seeded.example.internal:2222/c.git',  # a port-22 key does not vouch for port 2222
            'd': 'ssh://git@seeded.example.internal:2223/d.git',
            's': 'ssh://git@portonly.example.internal:29418/s.git',  # non-default port with no port-22 entry
            'e': 'me@seeded.example.internal:e.git',
            'f': 'me@other.example.internal:f.git',  # scp-like with a user other than git
            'g': 'git+ssh://other.example.internal/g.git',
            'h': 'ssh+git://seeded.example.internal/h.git',
            'i': 'other.example.internal:i.git',  # scp-like with no user
            'j': 'git@cfgport.example.internal:j.git',  # the ssh config moves it to port 2225
            'k': 'ssh://git@cfgport.example.internal:22/k.git',  # the URL's port wins over the config's
            'l': 'git@keyed.example.internal:l.git',  # HostKeyAlias names the key (no bare host entry needed)
            'q': 'git@aliased.example.internal:q.git',  # ssh would look up the unseeded alias, not the URL's host
            'r': 'git@renamed.example.internal:r.git',  # HostName resolves to seeded.example.internal
            'm': 'ssh://git@seeded%2eexample.internal/m.git',  # hosts git would decode are not guessed at
            'n': '[seeded.example.internal:2223]:n.git',
            'o': 'https://github.com/me/o',
            'p': f'file://{self.bare}',
        }
        repos = [{'url': url, 'dest': dest, 'category': 't'} for dest, url in urls.items()]
        only = ('Determine active categories for profile', 'Filter repos by category and enabled status',
                'Parse SSH git URLs', 'Check SSH git repo hosts are in known_hosts',
                'Defer SSH repos whose host key is not seeded')
        self.assertEqual(self.kept_by_probe(repos, only=only), ['a', 'b', 'd', 's', 'e', 'h', 'k', 'l', 'r', 'o', 'p'])
        self.assertIn('Skipping SSH repos on [seeded.example.internal]:2222, other.example.internal, '
                      '[cfgport.example.internal]:2225, unseeded-alias: no known_hosts entry',
                      self.probe_output)
        self.assertIn(f"Skipping {urls['m']}, {urls['n']}: the host key of that SSH URL cannot be checked", self.probe_output)

    def test_unshallow_preserves_fetch_rules_on_failure_and_retry(self):
        local = self.home / 'src/shallow/repo'
        self.advance_upstream('second')
        for branch in ('feature', 'archive/old'):
            git('branch', branch, cwd=self.bare)
        git('clone', '-q', '--depth', '1', self.bare.as_uri(), str(local))
        for rule in ('+refs/pull/*/head:refs/remotes/origin/pr/*', '^refs/heads/archive/*'):
            git('config', '--add', 'remote.origin.fetch', rule, cwd=local)

        def rules():
            return subprocess.check_output(['git', 'config', '--get-all', 'remote.origin.fetch'], cwd=local, text=True).splitlines()

        original = rules()
        offline = self.home / 'offline'
        self.bare.rename(offline)
        result = self.run_update(local, '_git_repos_unshallow')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(rules(), original)
        offline.rename(self.bare)
        result = self.run_update(local, '_git_repos_unshallow')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(rules(), original + ['+refs/heads/*:refs/remotes/origin/*'])
        self.assertFalse((local / '.git/shallow').exists())
        branches = subprocess.check_output(['git', 'branch', '-r'], cwd=local, text=True)
        self.assertIn('origin/feature', branches)
        self.assertNotIn('origin/archive/old', branches)

    def test_unshallow_does_not_duplicate_all_branches(self):
        local = self.home / 'src/shallow/repo'
        git('clone', '-q', '--depth', '1', '--no-single-branch', self.bare.as_uri(), str(local))
        result = self.run_update(local, '_git_repos_unshallow')
        self.assertEqual(result.returncode, 0, result.stderr)
        rules = subprocess.check_output(['git', 'config', '--get-all', 'remote.origin.fetch'], cwd=local, text=True)
        self.assertEqual(rules.splitlines(), ['+refs/heads/*:refs/remotes/origin/*'])

    def test_a_failed_unshallow_is_reported(self):
        # a shallow clone whose entry dropped depth, and whose origin is gone, so its full-history fetch fails
        gone = self.home / 'gone.git'
        git('clone', '-q', '--bare', str(self.bare), str(gone))
        work = self.home / 'work'
        (work / 'f').write_text('y')
        git('commit', '-q', '-am', 'c2', cwd=work)
        git('push', '-q', str(gone), 'HEAD:refs/heads/main', cwd=work)
        git('clone', '-q', '--depth', '1', f'file://{gone}', str(self.home / 'src/shallow/repo'))
        shutil.rmtree(gone)
        result = self.run_role([{'url': f'file://{gone}', 'dest': 'shallow/repo', 'category': 't'}], git_repos_pull=False)
        out = ' '.join(result.stdout.split())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('FAILED to fetch the full history of shallow/repo', out)
        self.assertIn('does not appear to be a git repository', out)  # git's own reason


class ShellExecutableTests(unittest.TestCase):
    """Ansible runs shell tasks with /bin/sh, which is dash on Debian: dash has no `set -o pipefail`."""

    def tasks(self, node):
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from self.tasks(value)
        elif isinstance(node, list):
            for value in node:
                yield from self.tasks(value)

    def test_a_shell_task_that_sets_pipefail_runs_under_bash(self):
        bad = []
        for path in sorted((ROOT / 'roles').glob('**/*.yml')):
            if '/templates/' in str(path):
                continue
            try:
                docs = [d for d in yaml.safe_load_all(path.read_text()) if d]
            except yaml.YAMLError:
                continue
            for task in self.tasks(docs):
                shell = task.get('ansible.builtin.shell', task.get('shell'))
                if shell is None:
                    continue
                cmd = shell.get('cmd', '') if isinstance(shell, dict) else str(shell)
                args = shell if isinstance(shell, dict) else task.get('args') or {}
                if 'pipefail' in str(cmd) and 'bash' not in str(args.get('executable', '')):
                    bad.append(f'{path.relative_to(ROOT)}: {task.get("name", "?")}')
        self.assertEqual(bad, [], 'add `executable: /bin/bash` to these shell tasks')


if __name__ == '__main__':
    unittest.main()
