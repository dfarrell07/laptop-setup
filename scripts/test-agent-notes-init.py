#!/usr/bin/env python3
"""scripts/agent-notes-init.py and scripts/vault-set-agent-notes.py (make agent-notes-init): real age, ssh-keygen, git and
`agent-notes`, a throwaway vault, one HOME per machine, and fakes for what leaves the machine: `ssh` serves bare repositories
from a directory and lets in only a registered deploy key, `gh` keeps repositories and their keys in a JSON file."""
import base64
import copy
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
fixture_vault = runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault']
VAULT_BIN = ROOT / '.venv/bin/ansible-vault'
NOTES = ROOT / 'roles/claude/files/agent-notes.py'
TOOLS = ('age', 'age-keygen', 'ssh-keygen', 'git')
REPO = 'someone/agent-notes'

FAKE_SSH = r'''
import json, os, shlex, subprocess, sys
base = BASE                 # agent-notes gives ssh a clean environment
args = sys.argv[1:]
key = args[args.index('-i') + 1]
assert args[args.index('-F') + 1] == '/dev/null', args
service, repo = shlex.split(args[-1])
repo = repo.lstrip('/').removesuffix('.git')
state = json.load(open(base + '/state.json'))
public = subprocess.run(['ssh-keygen', '-y', '-P', '', '-f', key], capture_output=True, text=True).stdout.split()[:2]
if repo not in state or public not in [k['key'].split()[:2] for k in state[repo]['keys']]:
    sys.exit('git@github.com: Permission denied (publickey).')
if service == 'git-receive-pack' and os.path.exists(base + '/push-fails'):
    sys.exit('ssh: connection reset')
os.execvp('git', ['git', service.removeprefix('git-'), f'{base}/repos/{repo}.git'])
'''

FAKE_GH = r'''
import json, os, subprocess, sys
base = os.environ['FAKE_GITHUB']
args = sys.argv[1:]
with open(base + '/gh.log', 'a') as log:
    log.write(json.dumps(args) + '\n')
if os.environ.get('FAKE_GH_DOWN'):
    sys.exit('error connecting to api.github.com')
state = json.load(open(base + '/state.json'))
def save():
    json.dump(state, open(base + '/state.json', 'w'))
def new(name, private=True):
    state[name] = {'private': private, 'keys': [], 'rulesets': []}
    subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', f'{base}/repos/{name}.git'], check=True)
    save()
if args[:2] == ['repo', 'create']:
    new(args[2], '--private' in args)
    sys.exit(0)
assert args[0] == 'api', args
if args[1:] == ['user']:
    print(json.dumps({'login': os.environ.get('FAKE_GH_LOGIN', 'someone')}))
    sys.exit(0)
post = args[1:3] == ['-X', 'POST']
path = args[3 if post else 1].split('?')[0].split('/')
name = '/'.join(path[1:3])
if name not in state:
    sys.exit('gh: Not Found (HTTP 404)')
repo = state[name]
if len(path) == 3:
    print(json.dumps({'private': repo['private'], 'fork': repo.get('fork', False), 'permissions': {'admin': True}}))
elif path[3] == 'branches':
    heads = subprocess.run(['git', f'--git-dir={base}/repos/{name}.git', 'for-each-ref', '--format=%(refname:short)',
                            'refs/heads'], capture_output=True, text=True).stdout.split()   # none without a bare repo
    print(json.dumps([{'name': h} for h in heads]))
elif path[3] == 'contents':
    got = subprocess.run(['git', f'--git-dir={base}/repos/{name}.git', 'show', 'main:store.yml'], capture_output=True, text=True)
    if got.returncode:
        sys.exit('gh: Not Found (HTTP 404)')
    sys.stdout.write(got.stdout)
elif path[3] == 'keys' and post:
    fields = dict(a.split('=', 1) for a in args if '=' in a and not a.startswith('repos/'))
    repo['keys'].append({'key': fields['key'], 'read_only': fields['read_only'] != 'false'})
    save()
elif path[3] == 'keys':
    print(json.dumps(repo['keys']))
elif post:
    repo['rulesets'].append(json.load(sys.stdin))
    save()
else:
    print(json.dumps(repo['rulesets']))
'''


@unittest.skipUnless(VAULT_BIN.exists() and all(shutil.which(t) for t in TOOLS), 'no dev venv or age/ssh-keygen/git')
class AgentNotesInit(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / 'scripts').mkdir()
        for name in ('vault-set-agent-notes.py', 'vault-set-signing-key.py', 'agent-notes-init.py'):
            shutil.copy(ROOT / 'scripts' / name, self.dir / 'scripts' / name)
        (self.dir / 'roles/claude/files').mkdir(parents=True)
        shutil.copy(NOTES, self.dir / 'roles/claude/files/agent-notes.py')
        (self.dir / 'scripts/vault-pass.sh').write_text('#!/bin/sh\necho test-password\n')
        (self.dir / 'scripts/vault-pass.sh').chmod(0o700)
        self.vault = fixture_vault(self.dir, 'secrets/vault.yml')
        self.vault.write_text("vault_ssh_auth_key: 'keep-me'\nvault_codex_api_key: ''\n")
        self.github = self.dir / 'github'
        (self.github / 'repos').mkdir(parents=True)
        (self.github / 'state.json').write_text('{}')
        (self.github / 'gh.log').write_text('')
        self.bin = self.dir / 'bin'
        self.bin.mkdir()
        for name, body in (('ssh', FAKE_SSH), ('gh', FAKE_GH), ('systemctl', ''), ('launchctl', '')):
            (self.bin / name).write_text(f'#!{sys.executable}\nBASE = {str(self.github)!r}\n{body}')
            (self.bin / name).chmod(0o755)
        self.env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(self.dir / 'scripts/vault-pass.sh'),
                        PATH=f'{self.bin}:{os.environ["PATH"]}', FAKE_GITHUB=str(self.github))
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(self.dir / 'hostkey')], check=True)
        self.hostkey = ' '.join((self.dir / 'hostkey.pub').read_text().split()[:2])

    # --- one machine -------------------------------------------------------------------------------------------------

    def home(self, name):
        path = self.dir / 'homes' / name
        if not path.exists():
            (path / '.ssh').mkdir(parents=True)
            (path / '.ssh/known_hosts').write_text(f'github.com {self.hostkey}\n')
            (path / '.local/bin').mkdir(parents=True)
            shutil.copy(NOTES, path / '.local/bin/agent-notes')
        return path

    def run_py(self, name, script, *args, stdin=None, env=None):
        env = dict(self.env, HOME=str(self.home(name)), **(env or {}))
        extra = {'input': stdin} if stdin is not None else {'stdin': subprocess.DEVNULL}
        return subprocess.run([sys.executable, '-I', str(script), *args], cwd=self.dir, env=env, capture_output=True,
                              text=True, timeout=240, **extra)

    def from_vault(self, name, repo=REPO):
        return self.run_py(name, self.dir / 'scripts/vault-set-agent-notes.py', str(self.vault), repo)

    def apply(self, name, entry, **env):
        return self.run_py(name, self.dir / 'scripts/agent-notes-init.py', 'apply', stdin=entry, env=env)

    def init(self, name, repo=REPO, **env):
        """What make agent-notes-init does: the entry from the vault, piped into apply."""
        got = self.from_vault(name, repo)
        self.assertEqual(got.returncode, 0, got.stderr)
        return self.apply(name, got.stdout, **env)

    def setup_machine(self, name, **env):
        done = self.init(name, **env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def notes(self, name, *args, stdin=None):
        return self.run_py(name, self.home(name) / '.local/bin/agent-notes', *args, stdin=stdin,
                           env={'AGENT_NOTES_NO_AUTOSYNC': '1'})

    def conf(self, name):
        return self.home(name) / '.config/agent-notes'

    def checkout(self, name):
        return self.home(name) / '.local/share/agent-notes/repo'

    def snapshot(self, name):
        return {f.name: (f.read_bytes(), f.stat().st_mtime_ns) for f in self.conf(name).iterdir()}

    # --- the vault and GitHub ----------------------------------------------------------------------------------------

    def decrypted(self):
        out = subprocess.run([str(VAULT_BIN), 'view', str(self.vault)], env=self.env, check=True, capture_output=True,
                             text=True)
        return yaml.safe_load(out.stdout)

    def edit_vault(self, data):
        self.vault.write_text(yaml.safe_dump(data))
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], env=self.env, check=True, capture_output=True)

    def state(self):
        return json.loads((self.github / 'state.json').read_text())

    def remote_git(self, *args, repo=REPO):
        return subprocess.run(['git', f'--git-dir={self.github}/repos/{repo}.git', *args], check=True, capture_output=True,
                              text=True).stdout

    # --- tests -------------------------------------------------------------------------------------------------------

    def test_the_first_machine_makes_the_entry_the_repository_and_its_own_files(self):
        done = self.setup_machine('a')
        entry = self.decrypted()['vault_agent_notes']
        self.assertEqual(entry['repo'], REPO)
        self.assertEqual(self.decrypted()['vault_ssh_auth_key'], 'keep-me')
        repo = self.state()[REPO]
        self.assertTrue(repo['private'])
        self.assertEqual(repo['keys'], [{'key': entry['deploy_pub'], 'read_only': False}])
        self.assertEqual([r['type'] for r in repo['rulesets'][0]['rules']], ['deletion', 'non_fast_forward'])
        self.assertIn('areas: [review, handoff, machine, runs, journal, project, steps, facts, memory]', self.remote_git('show', 'main:store.yml'))
        conf = self.conf('a')
        self.assertEqual(conf.stat().st_mode & 0o777, 0o700)
        self.assertEqual({f.name: f.stat().st_mode & 0o777 for f in conf.iterdir()}, dict.fromkeys(
            ('machine', 'identity.age', 'signer_ed25519', 'deploy_key', 'allowed_signers', 'pins.yml', 'store.yml'), 0o600))
        self.assertRegex((conf / 'machine').read_text(), r'^m[0-9a-f]{8}\n$')
        self.assertEqual(self.run_py('a', self.dir / 'scripts/agent-notes-init.py', 'check').returncode, 0)
        self.assertIn('agent-notes is set up here', done.stderr)

    def test_a_second_machine_changes_no_vault_and_both_read_each_others_notes(self):
        self.setup_machine('a')
        vault = self.vault.read_bytes()
        self.setup_machine('b')
        self.assertEqual(self.vault.read_bytes(), vault)
        self.assertNotEqual((self.conf('a') / 'machine').read_text(), (self.conf('b') / 'machine').read_text())
        for writer, reader in (('a', 'b'), ('b', 'a')):   # nothing is re-run on the machine that was there first
            done = self.notes(writer, 'append', '--area', 'review', '--id', f'from-{writer}', '--event', 'item',
                              stdin='{"title": "hello"}')
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(self.notes(writer, 'sync').returncode, 0)
            self.assertEqual(self.notes(reader, 'sync').returncode, 0)
            got = self.notes(reader, 'read', '--area', 'review', '--id', f'from-{writer}')
            (row,) = [json.loads(x) for x in got.stdout.splitlines()]
            self.assertEqual((row['sig'], row['payload']), ('ok', {'title': 'hello'}), got.stderr)

    def test_the_second_run_changes_nothing(self):
        self.setup_machine('a')
        before = self.snapshot('a'), self.vault.read_bytes(), self.remote_git('rev-parse', 'main'), self.state()
        done = self.setup_machine('a')
        self.assertIn('no files (all current)', done.stderr)
        self.assertEqual((self.snapshot('a'), self.vault.read_bytes(), self.remote_git('rev-parse', 'main'), self.state()),
                         before)

    def test_nothing_secret_is_printed(self):
        got = self.from_vault('a')
        done = self.apply('a', got.stdout)
        entry = json.loads(got.stdout)
        for text in (got.stderr, done.stdout, done.stderr, (self.github / 'gh.log').read_text()):
            for field in ('identity', 'signer', 'deploy_key'):
                self.assertNotIn(entry[field], text, field)
            self.assertNotIn('PRIVATE KEY', text)

    def test_a_machine_file_that_is_not_text_is_named_not_a_traceback(self):
        self.conf('a').mkdir(parents=True)
        (self.conf('a') / 'machine').write_bytes(b'\xff\xfe\n')
        done = self.init('a')
        self.assertEqual(done.returncode, 1)
        self.assertIn('does not hold a machine id', done.stderr)
        self.assertNotIn('Traceback', done.stderr)

    def test_a_repository_that_is_public_is_refused_and_no_file_is_written(self):
        entry = self.from_vault('a').stdout
        (self.github / 'state.json').write_text(json.dumps({REPO: {'private': False, 'keys': [], 'rulesets': []}}))
        done = self.apply('a', entry)
        self.assertEqual(done.returncode, 1)
        self.assertIn('is not a private repository', done.stderr)
        self.assertEqual(list(self.conf('a').iterdir()), [])
        self.assertEqual(self.state()[REPO]['keys'], [])

    def test_a_repository_holding_another_store_is_refused(self):
        self.setup_machine('a')
        work = self.dir / 'work'
        for args in (['clone', '-q', f'{self.github}/repos/{REPO}.git', str(work)],):
            subprocess.run(['git', *args], check=True, capture_output=True)
        (work / 'store.yml').write_text('version: 1\nrepo_id: other\n')
        subprocess.run(['git', '-C', str(work), '-c', 'user.name=x', '-c', 'user.email=x@invalid', 'commit', '-qam', 'x',
                        '--no-verify', '--no-gpg-sign'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(work), 'push', '-q', 'origin', 'HEAD:main'], check=True, capture_output=True)
        keys = self.state()[REPO]['keys']
        done = self.init('b')
        self.assertEqual(done.returncode, 1)
        self.assertIn('holds other data than this store', done.stderr)
        self.assertEqual((self.state()[REPO]['keys'], list(self.conf('b').iterdir())), (keys, []))
        done = self.apply('b', self.from_vault('a').stdout, FAKE_GH_DOWN='1')   # without gh the checkout still refuses
        self.assertIn('holds other data than this store', done.stderr)

    def test_initial_checkout_refuses_attributes_and_bad_modes(self):
        self.setup_machine('a')
        self.assertEqual(self.notes('a', 'append', '--area', 'review', '--id', 'signed', '--event', 'item',
                                    stdin='{"title": "x"}').returncode, 0)
        self.assertEqual(self.notes('a', 'sync').returncode, 0)
        work = self.checkout('a')

        def git(*args):
            return subprocess.run(['git', '-C', str(work), '-c', 'user.name=x', '-c', 'user.email=x@invalid',
                                   '-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null', *args],
                                  env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1'),
                                  check=True, capture_output=True, text=True).stdout

        seed = self.remote_git('rev-parse', 'main').strip()
        for i, (path, mode, content) in enumerate((
            ('.gitattributes', 0o644, '*.note text eol=crlf\n'),
            ('review/2026-12/a-00000001-000000000000.note', 0o755, 'invalid mode'),
            ('store.yml', 0o755, (work / 'store.yml').read_text()),
        )):
            with self.subTest(path=path):
                git('reset', '--hard', seed)
                target = work / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
                target.chmod(mode)
                git('add', '--chmod=' + ('+x' if mode & 0o111 else '-x'), '--', path)
                git('commit', '-qm', 'fixture tree')
                git('push', '-qf', f'{self.github}/repos/{REPO}.git', 'HEAD:main')
                machine = f'b{i}'
                done = self.init(machine)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(path, done.stderr)
                self.assertFalse((self.checkout(machine) / path).exists())

    def test_an_empty_public_repository_or_fork_leaves_the_vault_untouched(self):
        vault = self.vault.read_bytes()
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(self.github / f'repos/{REPO}.git')],
                       check=True, capture_output=True)
        for public, fork in ((True, False), (False, True)):
            with self.subTest(public=public, fork=fork):
                (self.github / 'state.json').write_text(json.dumps({
                    REPO: {'private': not public, 'fork': fork, 'keys': [], 'rulesets': []}}))
                got = self.from_vault('a')
                self.assertEqual(got.returncode, 1, got.stderr)
                self.assertEqual((got.stdout, self.vault.read_bytes()), ('', vault))

    def test_missing_machine_id_is_recovered_from_the_spool(self):
        self.setup_machine('a')
        path = self.conf('a') / 'machine'
        old = path.read_text()
        self.assertEqual(self.notes('a', 'append', '--area', 'review', '--id', 'unsent', '--event', 'item',
                                    stdin='{"title": "x"}').returncode, 0)
        path.unlink()
        self.setup_machine('a')
        self.assertEqual(path.read_text(), old)
        status = json.loads(self.notes('a', 'status', '--json').stdout)
        self.assertEqual((status['notes'], status['spooled']), (1, 0))

    def test_missing_machine_id_with_a_damaged_spool_requires_recovery(self):
        self.setup_machine('a')
        path = self.conf('a') / 'machine'
        self.assertEqual(self.notes('a', 'append', '--area', 'review', '--id', 'unsent', '--event', 'item',
                                    stdin='{"title": "x"}').returncode, 0)
        (note,) = (self.home('a') / '.local/state/agent-notes/spool').rglob('*.note')
        note.write_bytes(b'AGENT')
        path.unlink()
        done = self.init('a')
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn('machine id recovery', done.stderr)
        self.assertFalse(path.exists())
        self.assertEqual(note.read_bytes(), b'AGENT')

    def test_missing_machine_id_with_two_verified_authors_requires_recovery(self):
        self.setup_machine('a')
        path = self.conf('a') / 'machine'
        for author in (path.read_text().strip(), 'other'):
            path.write_text(author + '\n')
            self.assertEqual(self.notes('a', 'append', '--area', 'review', '--id', author, '--event', 'item',
                                        stdin='{"title": "x"}').returncode, 0)
        path.unlink()
        done = self.init('a')
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn('more than one verified author', done.stderr)
        self.assertFalse(path.exists())
        self.assertEqual(len(list((self.home('a') / '.local/state/agent-notes/spool').rglob('*.note'))), 2)

    def test_a_new_entry_needs_an_empty_repository(self):
        self.setup_machine('a')
        data = self.decrypted()
        del data['vault_agent_notes']
        self.edit_vault(data)
        vault = self.vault.read_bytes()
        got = self.from_vault('a')
        self.assertNotEqual(got.returncode, 0)
        self.assertIn('REPO=owner/new-name', got.stderr)
        self.assertEqual((got.stdout, self.vault.read_bytes()), ('', vault))
        got = self.run_py('a', self.dir / 'scripts/vault-set-agent-notes.py', str(self.vault), 'someone/other',
                          env={'FAKE_GH_DOWN': '1'})            # gh that cannot look is not an empty repository
        self.assertIn('gh is not logged in as someone', got.stderr)
        self.assertEqual((got.stdout, self.vault.read_bytes()), ('', vault))
        got = self.run_py('a', self.dir / 'scripts/vault-set-agent-notes.py', str(self.vault), 'someone/other',
                          env={'FAKE_GH_LOGIN': 'stranger'})    # a 404 from a stranger's login says nothing
        self.assertIn('gh is not logged in as someone', got.stderr)
        self.assertEqual((got.stdout, self.vault.read_bytes()), ('', vault))

    def test_a_new_entry_needs_gh(self):
        only = self.dir / 'nogh'
        only.mkdir()
        for tool in ('age', 'age-keygen', 'ssh-keygen', 'git', 'sh', 'bash', 'dirname', 'cat', 'realpath', 'readlink'):
            (only / tool).symlink_to(shutil.which(tool))
        vault = self.vault.read_bytes()
        got = self.run_py('a', self.dir / 'scripts/vault-set-agent-notes.py', str(self.vault), REPO, env={'PATH': str(only)})
        self.assertIn('needs gh', got.stderr)
        self.assertEqual((got.stdout, self.vault.read_bytes()), ('', vault))

    def test_a_rerun_after_a_refused_key_does_not_wait_out_the_backoff(self):
        entry = self.from_vault('a').stdout
        self.assertEqual(self.apply('a', entry, FAKE_GH_DOWN='1').returncode, 1)
        health = self.home('a') / '.local/state/agent-notes/remote-health.json'
        health.parent.mkdir(parents=True, exist_ok=True)
        health.write_text(json.dumps({'state': 'auth', 'next_try': 2 ** 40}))
        done = self.apply('a', entry)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_replaced_store_is_archived_even_after_the_configuration_was_removed(self):
        self.setup_machine('a')
        shutil.rmtree(self.conf('a'))
        data = self.decrypted()
        del data['vault_agent_notes']
        self.edit_vault(data)
        done = self.init('a', repo='someone/agent-notes-2')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('the store was replaced', done.stderr)

    def test_a_checkout_that_never_fetched_is_not_set_up(self):
        entry = self.from_vault('a').stdout
        self.assertEqual(self.apply('a', entry, FAKE_GH_DOWN='1').returncode, 1)
        done = self.run_py('a', self.dir / 'scripts/agent-notes-init.py', 'check')
        self.assertEqual(done.returncode, 1, done.stdout)

    def test_without_gh_a_registered_key_is_enough_and_an_unregistered_one_says_so(self):
        entry = self.from_vault('a').stdout
        failed = self.apply('a', entry, FAKE_GH_DOWN='1')
        self.assertEqual(failed.returncode, 1)
        self.assertIn('Is the key registered', failed.stderr)
        self.assertEqual(self.apply('a', entry).returncode, 0)
        done = self.apply('b', entry, FAKE_GH_DOWN='1')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('WARN', done.stderr)

    def test_a_first_commit_that_never_got_out_gives_way_to_another_machines(self):
        entry = self.from_vault('a').stdout
        (self.github / 'push-fails').touch()
        failed = self.apply('a', entry)
        self.assertEqual(failed.returncode, 1)
        self.assertIn('could not push the first commit', failed.stderr)
        (self.github / 'push-fails').unlink()
        self.assertEqual(self.apply('b', entry).returncode, 0)
        done = self.apply('a', entry)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.remote_git('rev-list', '--count', 'main').strip(), '1')

    def test_a_replaced_store_archives_the_old_checkout_and_unsent_notes(self):
        self.setup_machine('a')
        done = self.notes('a', 'append', '--area', 'review', '--id', 'unsent', '--event', 'item', stdin='{"title": "x"}')
        self.assertEqual(done.returncode, 0, done.stderr)
        old_id = self.decrypted()['vault_agent_notes']['repo_id']
        data = self.decrypted()
        del data['vault_agent_notes']
        self.edit_vault(data)
        done = self.init('a', repo='someone/agent-notes-2')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('the store was replaced', done.stderr)
        (old_state,) = (self.home('a') / '.local/state').glob('agent-notes.old-*')
        (old_repo,) = (self.home('a') / '.local/share/agent-notes').glob('repo.old-*')
        self.assertEqual(len(list(old_state.glob('spool/review/*/*.note'))), 1)
        self.assertIn(old_id, (old_repo / 'store.yml').read_text())
        self.assertNotIn(old_id, (self.checkout('a') / 'store.yml').read_text())
        self.assertEqual(self.notes('a', 'read', '--area', 'review').stdout, '')

    def test_a_damaged_vault_entry_is_named_and_left_alone(self):
        self.setup_machine('a')
        data = self.decrypted()
        data['vault_agent_notes']['age_recipient'] = 'age1' + 'q' * 58
        self.edit_vault(data)
        vault = self.vault.read_bytes()
        got = self.from_vault('a')
        self.assertNotEqual(got.returncode, 0)
        self.assertIn('vault_agent_notes.age_recipient', got.stderr)
        self.assertEqual((got.stdout, self.vault.read_bytes()), ('', vault))
        del data['vault_agent_notes']['signer']
        self.edit_vault(data)
        self.assertIn('vault_agent_notes.signer', self.from_vault('a').stderr)

    def test_a_key_that_is_not_base64_is_named_not_a_traceback(self):
        self.setup_machine('a')
        good = self.decrypted()
        for field in ('signer', 'deploy_key'):
            data = copy.deepcopy(good)
            data['vault_agent_notes'][field] = 'A' * 101   # fits the field's pattern, is not decodable base64
            self.edit_vault(data)
            got = self.from_vault('a')
            if got.returncode == 0:
                got = self.apply('a', got.stdout)
            self.assertNotEqual(got.returncode, 0)
            self.assertNotIn('Traceback', got.stderr)
            self.assertNotIn('A' * 101, got.stderr)   # the field is named, never its value
            self.assertIn(f'vault_agent_notes.{field}', got.stderr)

    def test_a_bad_private_key_is_refused_when_the_entry_is_read_before_github_is_touched(self):
        (self.github / 'state.json').write_text(json.dumps({REPO: {'private': True, 'keys': [], 'rulesets': []}}))
        self.assertEqual(self.from_vault('a').returncode, 0)
        data = self.decrypted()
        data['vault_agent_notes']['deploy_key'] = 'A' * 101
        self.edit_vault(data)
        got = self.from_vault('a')     # what make agent-notes-init reads, before it pipes the entry into apply
        self.assertEqual(got.returncode, 1)
        self.assertIn('vault_agent_notes.deploy_key', got.stderr)
        self.assertEqual(self.state()[REPO]['keys'], [])
        self.assertFalse(self.conf('a').exists())

    def test_both_key_pairs_are_checked_before_github_or_config(self):
        entry = json.loads(self.from_vault('a').stdout)
        log = self.github / 'gh.log'
        before = log.read_bytes()
        encrypted = self.dir / 'encrypted-key'
        subprocess.run(['ssh-keygen', '-qt', 'ed25519', '-N', 'fixture-passphrase', '-f', str(encrypted)], check=True)
        encrypted_pub = ' '.join(encrypted.with_suffix('.pub').read_text().split()[:2])
        malformed = b'-----BEGIN OPENSSH PRIVATE KEY-----\n' + b'A' * 80
        for private, public, other in (('signer', 'signer_pub', 'deploy_pub'), ('deploy_key', 'deploy_pub', 'signer_pub')):
            for changes in ({public: entry[other]}, {private: base64.b64encode(malformed).decode()},
                            {private: base64.b64encode(encrypted.read_bytes()).decode(), public: encrypted_pub}):
                with self.subTest(key=private, fields=list(changes)):
                    got = self.apply('a', json.dumps(dict(entry, **changes)))
                    self.assertEqual(got.returncode, 1, got.stderr)
                    self.assertIn(f'vault_agent_notes.{private}', got.stderr)
                    self.assertEqual(log.read_bytes(), before)
                    self.assertFalse(self.conf('a').exists())

    def test_precheck_refuses_before_any_touch(self):
        precheck = self.dir / 'scripts/agent-notes-init.py'
        home = self.home('a')
        (home / '.local/bin/agent-notes').write_text('older\n')
        done = self.run_py('a', precheck, 'precheck')
        self.assertEqual(done.returncode, 1)
        self.assertIn('make apply CHUNK=agents', done.stderr)
        shutil.copy(NOTES, home / '.local/bin/agent-notes')
        (home / '.ssh/known_hosts').write_text('')
        done = self.run_py('a', precheck, 'precheck')
        self.assertEqual(done.returncode, 1)
        self.assertIn('make apply CHUNK=ssh_client', done.stderr)
        self.assertFalse(self.conf('a').exists())

    def test_a_link_where_a_file_belongs_is_refused(self):
        self.setup_machine('a')
        entry = self.from_vault('a').stdout
        (self.conf('a') / 'deploy_key').unlink()
        (self.conf('a') / 'deploy_key').symlink_to(self.dir / 'elsewhere')
        done = self.apply('a', entry)
        self.assertEqual(done.returncode, 1)
        self.assertIn('is a link', done.stderr)
        self.assertFalse((self.dir / 'elsewhere').exists())

    def test_check_is_not_set_up_before_init(self):
        done = self.run_py('a', self.dir / 'scripts/agent-notes-init.py', 'check')
        self.assertEqual(done.returncode, 1, done.stdout)


if __name__ == '__main__':
    unittest.main()
