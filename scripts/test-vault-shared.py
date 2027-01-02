#!/usr/bin/env python3
"""scripts/vault-shared.sh end to end, with software age keys in place of YubiKeys.

Two fake checkouts ("machines") share a bare git remote. Machine A moves its vault into the shared repository
(init), machine B joins, an edit on A reaches B through pull, and removing A's key rotates the password so A's key
no longer opens it. ansible-vault comes from the dev venv; the tests skip when age is not installed.
"""
import fcntl
import os
import pty
import time
import select
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts/vault-shared.sh'
VENV_BIN = ROOT / '.venv/bin'
AGE = shutil.which('age')


def plugin_stub(payload):
    """A well-formed AGE-PLUGIN-YUBIKEY- identity (bech32), as age parses it before it would run the plugin."""
    charset, gen = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l', [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3]
    hrp = 'age-plugin-yubikey-'
    data, acc, bits = [], 0, 0
    for byte in payload:
        acc, bits = (acc << 8) | byte, bits + 8
        while bits >= 5:
            bits -= 5
            data.append((acc >> bits) & 31)
    if bits:
        data.append((acc << (5 - bits)) & 31)
    values, chk = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp] + data + [0] * 6, 1
    for v in values:
        top, chk = chk >> 25, (chk & 0x1ffffff) << 5 ^ v
        for i in range(5):
            chk ^= gen[i] if (top >> i) & 1 else 0
    checksum = [((chk ^ 1) >> 5 * (5 - i)) & 31 for i in range(6)]
    return (hrp + '1' + ''.join(charset[d] for d in data + checksum)).upper()


def run(cmd, cwd=None, env=None, input=None, check=True):
    result = subprocess.run(cmd, cwd=cwd, env=env, input=input, capture_output=True, text=True, timeout=120,
                            check=False)
    if check and result.returncode:
        raise AssertionError(f'{cmd} failed ({result.returncode}):\n{result.stdout}\n{result.stderr}')
    return result


@unittest.skipUnless(AGE and shutil.which('age-keygen'), 'age is not installed')
@unittest.skipUnless((VENV_BIN / 'ansible-vault').exists(), 'no dev venv (make bootstrap)')
class SharedVault(unittest.TestCase):
    VAULT = 'group_vars/all/vault.yml'

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remote = self.tmp / 'remote.git'
        run(['git', 'init', '-q', '--bare', '-b', 'main', str(self.remote)],
            env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1'))
        # The owner's SSH signing key: every commit to the shared repository is signed with it, and only it is allowed.
        self.signing = self.tmp / 'signing'
        run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(self.signing)])
        self.signers = self.tmp / 'allowed-signers'
        self.signers.write_text(f'* namespaces="git" {(self.tmp / "signing.pub").read_text()}')
        self.keys = {}
        for name in ('a', 'b'):
            key = self.tmp / f'key-{name}'
            run(['age-keygen', '-o', str(key)])
            self.keys[name] = (key, run(['age-keygen', '-y', str(key)]).stdout.strip())

    def machine(self, name, vault_text):
        """A checkout with the script, a fake dispatch wrapper and a vault encrypted with this machine's password."""
        repo = self.tmp / f'machine-{name}'
        (repo / 'scripts').mkdir(parents=True)
        (repo / self.VAULT).parent.mkdir(parents=True)
        shutil.copy(SCRIPT, repo / 'scripts/vault-shared.sh')
        shutil.copy(ROOT / 'scripts/vault-path.sh', repo / 'scripts/vault-path.sh')
        shutil.copy(ROOT / 'scripts/vault-lock.py', repo / 'scripts/vault-lock.py')
        shutil.copy(ROOT / 'scripts/yubikey-check.py', repo / 'scripts/yubikey-check.py')
        shutil.copy(ROOT / 'scripts/yubikey-lib.sh', repo / 'scripts/yubikey-lib.sh')
        shutil.copy(ROOT / 'scripts/vault-set-signing-key.py', repo / 'scripts/vault-set-signing-key.py')
        shutil.copy(ROOT / 'scripts/vault-set-acli-token.py', repo / 'scripts/vault-set-acli-token.py')
        shutil.copy(ROOT / 'scripts/vault-set-agent-notes.py', repo / 'scripts/vault-set-agent-notes.py')
        shutil.copy(ROOT / 'scripts/agent-notes-init.py', repo / 'scripts/agent-notes-init.py')
        shutil.copy(ROOT / 'scripts/vault-set-gh-review-token.py', repo / 'scripts/vault-set-gh-review-token.py')
        # The real wrapper pins ANSIBLE_VAULT_PASSWORD_FILE to scripts/vault-pass.sh; so does this stand-in, and it
        # swaps in a scripted editor for ansible-vault edit (the script itself clears EDITOR).
        (repo / 'scripts/verify-ansible-args.sh').write_text(
            '#!/bin/sh\nexport ANSIBLE_VAULT_PASSWORD_FILE=scripts/vault-pass.sh\n'
            'if [ "$2" = edit ]; then export EDITOR="$TEST_EDITOR"; fi\n'
            'if [ "$2" = rekey ] && [ -n "$TEST_FAIL_REKEY" ]; then exit 1; fi\nexec "$@"\n')
        (repo / 'scripts/verify-ansible-args.sh').chmod(0o755)
        (repo / 'scripts/vault-pass.sh').write_text(f'#!/bin/sh\necho old-password-{name}\n')
        (repo / 'scripts/vault-pass.sh').chmod(0o700)
        (repo / 'config.yml').write_text("dotfiles_github_user: !unsafe 'tester'  # comment\n")
        vault = repo / self.VAULT
        vault.write_text('vault_placeholder: ""\n')
        env = self.env(name, repo)
        run(['git', 'init', '-q', str(repo)], env=env)
        run(['git', '-C', str(repo), 'add', '-A'], env=env)
        run(['git', '-C', str(repo), 'commit', '-q', '-m', 'x'], env=env)
        if vault_text is not None:
            vault.write_text(vault_text)
            run([str(VENV_BIN / 'ansible-vault'), 'encrypt', str(vault)], cwd=repo, env=self.env(name, repo))
        return repo

    def env(self, name, repo):
        editor = self.tmp / 'editor.sh'
        # Portable (BSD sed's -i needs a suffix argument): a python script rewrites the file ansible-vault hands over.
        editor.write_text(f'#!{sys.executable}\nimport re, sys\npath = sys.argv[1]\n'
                          'text = re.sub(r"(?m)^vault_codex_api_key: .*", "vault_codex_api_key: edited", open(path).read())\n'
                          'open(path, "w").write(text)\n')
        editor.chmod(0o755)
        home = self.tmp / f'home-{name}'
        home.mkdir(exist_ok=True)
        tools = self.tmp / 'software-bin'
        created = not tools.exists()
        tools.mkdir(exist_ok=True)
        for directory in ((str(VENV_BIN) + os.pathsep + os.environ['PATH']).split(os.pathsep) if created else []):
            if not os.path.isdir(directory):
                continue
            for command in os.listdir(directory):
                source = Path(directory) / command
                target = tools / command
                if command not in ('ykman', 'age-plugin-yubikey', 'gpgconf') and not target.exists() and os.path.isfile(source):
                    if os.access(source, os.X_OK) and command.startswith('python'):
                        # macOS loses the venv when its python is run through a symlink elsewhere: exec it instead.
                        target.write_text(f'#!/bin/sh\nexec {shlex.quote(str(source))} "$@"\n')
                        target.chmod(0o755)
                    elif os.access(source, os.X_OK):
                        target.symlink_to(source)
        env = {k: v for k, v in os.environ.items() if not k.startswith(('GIT_', 'ANSIBLE_'))}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'), NO_COLOR='1',
                   PATH=str(tools), SECRETS_DIR=str(self.tmp / f'secrets-{name}'),
                   SECRETS_REMOTE=str(self.remote), VAULT_AGE_IDENTITIES=str(self.keys[name][0]),
                   ANSIBLE_VAULT_PASSWORD_FILE='scripts/vault-pass.sh', TEST_EDITOR=str(editor),
                   GIT_CONFIG_GLOBAL=str(home / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1',
                   VAULT_ALLOWED_SIGNERS=str(self.signers), VAULT_JOIN_CONFIRMED='1')
        Path(env['GIT_CONFIG_GLOBAL']).write_text(
            f'[user]\n\tname = t\n\temail = t@t\n\tsigningkey = {self.signing}\n[gpg]\n\tformat = ssh\n'
            '[init]\n\tdefaultBranch = main\n[safe]\n\tbareRepository = all\n')
        return env

    def shared(self, name, repo, *args, check=True, **extra):
        return run(['bash', str(repo / 'scripts/vault-shared.sh'), *args], cwd=repo,
                   env=dict(self.env(name, repo), **extra), check=check)

    def view(self, name, repo, path=None):
        return run([str(VENV_BIN / 'ansible-vault'), 'view', path or self.VAULT], cwd=repo, env=self.env(name, repo)).stdout

    def init_a(self):
        a = self.machine('a', 'vault_codex_api_key: secret-a\n')
        run(['git', 'clone', '-q', str(self.remote), str(self.tmp / 'secrets-a')], env=self.env('a', a))
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['a'][1])
        extra = {'VAULT_CUE_TTY': str(self.cue_tty)} if getattr(self, 'cue_tty', None) else {}
        result = self.shared('a', a, 'init', **extra)
        self.assertIn('the shared vault is active', result.stdout)
        self.init_result = result
        return a

    def test_environment_skips_entries_unstatable_on_python39(self):
        directory = self.tmp / 'system-bin'
        directory.mkdir()
        unreadable = directory / 'weakpass_edit'
        unreadable.touch()
        original = Path.is_file
        original_stat = os.stat

        def python39_is_file(path):
            if path == unreadable:
                raise PermissionError('simulated Python 3.9 stat permission failure')
            return original(path)

        def denied_stat(path, *args, **kwargs):
            if path == unreadable:
                raise PermissionError('simulated unsearchable system directory')
            return original_stat(path, *args, **kwargs)

        with patch.dict(os.environ, PATH=str(directory)), patch.object(Path, 'is_file', python39_is_file), \
                patch('os.stat', denied_stat):
            env = self.env('a', self.tmp / 'machine-a')
        self.assertFalse((Path(env['PATH']) / unreadable.name).exists())

    def fallback_python_env(self, repo, name='a'):
        env = self.env(name, repo)
        python = Path(env['PATH']) / 'python3'
        python.unlink(missing_ok=True)
        # Model Homebrew Python without Ansible, but keep stdlib lock handling available.
        python.write_text('#!/bin/sh\nif [ "$1" = -I ] && [ "$2" = -c ] && '
                          '[ "$3" = "import ansible" ]; then exit 1; fi\nexec ' +
                          shlex.quote(sys.executable) + ' "$@"\n')
        python.chmod(0o700)
        venv = repo / '.venv/bin'
        venv.mkdir(parents=True)
        # Expose only the dev interpreter, never hardware tools from its bin directory.
        # A wrapper, not a symlink: macOS loses the venv when its python is run through a symlink elsewhere.
        (venv / 'python3').write_text(f'#!/bin/sh\nexec {shlex.quote(str(VENV_BIN / "python3"))} "$@"\n')
        (venv / 'python3').chmod(0o700)
        return env

    def test_base_environment_isolates_hardware_before_initialization(self):
        hostile = self.tmp / 'host-hardware'
        hostile.mkdir()
        marker = hostile / 'unexpected-hardware'
        for name in ('ykman', 'age-plugin-yubikey', 'gpgconf'):
            command = hostile / name
            command.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 97\n')
            command.chmod(0o700)
        with patch.dict(os.environ, PATH=str(hostile) + ':' + os.environ['PATH']):
            env = self.env('a', self.tmp / 'machine-a')
            for name in ('ykman', 'age-plugin-yubikey', 'gpgconf'):
                self.assertIsNone(shutil.which(name, path=env['PATH']), name)
            self.init_a()
        self.assertFalse(marker.exists())

    def test_join_refuses_a_different_existing_preservation_copy(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', 'vault_codex_api_key: only-on-b\n')
        before = (b / self.VAULT).read_bytes()
        kept = b / (self.VAULT + '.pre-shared')
        kept.write_text('different preserved vault\n')
        result = self.shared('b', b, 'join', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('pre-shared', result.stderr)
        self.assertIn('differs', result.stderr)
        self.assertEqual((b / self.VAULT).read_bytes(), before)
        self.assertEqual(kept.read_text(), 'different preserved vault\n')

    def test_join_refuses_a_different_preserved_helper(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', 'vault_codex_api_key: only-on-b\n')
        helper = b / 'scripts/vault-pass.sh'
        kept = b / 'scripts/vault-pass.sh.pre-shared'
        kept.write_text('different helper\n')
        before = [p.read_bytes() for p in (helper, kept, b / self.VAULT)]
        result = self.shared('b', b, 'join', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(kept.name, result.stderr)
        self.assertEqual([p.read_bytes() for p in (helper, kept, b / self.VAULT)], before)

    def test_a_second_machine_takes_the_published_entry_and_makes_nothing(self):
        a = self.init_a()
        fake = self.tmp / 'fake-gh'
        fake.mkdir()
        called = self.tmp / 'gh-called'
        (fake / 'gh').write_text(f'#!/bin/sh\necho "$@" >> {called}\n[ "$2" = user ] && echo \'{{"login": "someone"}}\' && exit 0\n'
                                 'echo "gh: Not Found (HTTP 404)" >&2\nexit 1\n')
        (fake / 'gh').chmod(0o755)
        env_a = self.fallback_python_env(a)
        env_a = dict(env_a, PATH=f'{fake}:{env_a["PATH"]}')
        seen = {name: self.tmp / f'seen-{name}' for name in 'ab'}
        digest = ('import hashlib\n'
                  'pathlib.Path("{}").write_text(json.dumps(\n'
                  '    {{k: hashlib.sha256(v.encode()).hexdigest() for k, v in entry.items()}}, sort_keys=True))\n')
        self.record_agent_notes_apply(a, digest.format(seen['a']))
        command = ['bash', str(a / 'scripts/vault-shared.sh'), 'agent-notes', 'someone/agent-notes']
        made = run(command, cwd=a, env=env_a, check=False)
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertTrue(called.exists())            # the first machine looked at GitHub before it made a new store
        called.unlink()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        head = run(['git', '--git-dir', str(self.remote), 'rev-parse', 'main']).stdout
        command_b = ['bash', str(self.tmp / 'machine-b/scripts/vault-shared.sh'), 'agent-notes', 'someone/agent-notes']
        b = self.machine('b', None)
        self.shared('b', b, 'join')
        self.record_agent_notes_apply(b, digest.format(seen['b']))
        env_b = self.fallback_python_env(b, 'b')
        env_b = dict(env_b, PATH=f'{fake}:{env_b["PATH"]}')
        result = run(command_b, cwd=b, env=env_b, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen['b'].read_text(), seen['a'].read_text())     # the same keys, the same repository, the same id
        self.assertFalse(called.exists())                                  # a later machine does without gh
        self.assertEqual(run(['git', '--git-dir', str(self.remote), 'rev-parse', 'main']).stdout, head)    # and publishes nothing

    def test_each_wait_for_the_yubikey_says_so_when_it_starts(self):
        # The plugin may wait for a touch in silence: every step that needs the key prints a ">>> YubiKey:" line on
        # stderr, in order (the steps listed first), and the signing one comes from git's signing program itself
        tty = self.tmp / 'tty'  # the signing cue goes to the terminal (git keeps the signer's stderr to itself)
        self.cue_tty = tty
        a = self.init_a()
        err = self.init_result.stderr + tty.read_text()
        cues = [line for line in err.splitlines() if line.startswith('>>> YubiKey:')]
        self.assertIn('The YubiKey is needed four times', self.init_result.stdout)
        self.assertEqual(len(cues), 4, err)
        self.assertIn('the current vault password', cues[0])
        self.assertIn('opening the vault password', cues[1])  # the new password, through the rekey's helper
        self.assertIn('opening the vault password', cues[2])  # the check, through the installed helper
        self.assertIn('signing the commit', cues[3])
        # the helper's stdout is the password alone: the cue goes to stderr
        helper = run([str(a / 'scripts/vault-pass.sh')], cwd=a, env=self.env('a', a))
        self.assertNotIn('YubiKey', helper.stdout)
        self.assertEqual(len(helper.stdout.strip().splitlines()), 1)
        self.assertIn('>>> YubiKey: enter its PIV PIN if asked', helper.stderr)
        self.assertIn('secret-a', self.view('a', a))
        self.assertEqual(list((self.tmp / 'home-a/.config/laptop-setup').glob('txn.*')), [])  # wrapper went with it

    def test_scdaemon_is_stopped_before_each_use_of_the_card(self):
        # gpg's scdaemon can hold the smart-card interface the age plugin needs: every age step stops it first
        fake = self.tmp / 'fakebin'
        fake.mkdir()
        calls = self.tmp / 'gpgconf.calls'
        (fake / 'gpgconf').write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
        (fake / 'gpgconf').chmod(0o755)
        a = self.machine('a', 'vault_codex_api_key: secret-a\n')
        env = self.env('a', a)
        run(['git', 'clone', '-q', str(self.remote), str(self.tmp / 'secrets-a')], env=env)
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['a'][1])
        path = f'{fake}:{env["PATH"]}'
        self.shared('a', a, 'init', PATH=path)
        # the current password, the new one (rekey helper) and the check (installed helper)
        self.assertGreaterEqual(calls.read_text().count('--kill scdaemon'), 3)
        calls.unlink()
        helper = run([str(a / 'scripts/vault-pass.sh')], cwd=a, env=dict(env, PATH=path))
        self.assertEqual(calls.read_text(), '--kill scdaemon\n')  # every play's decrypt too
        self.assertNotIn('scdaemon', helper.stdout)
        # a gpgconf that fails stops nothing: the command and the helper go on
        (fake / 'gpgconf').write_text('#!/bin/sh\necho noise; exit 3\n')
        helper = run([str(a / 'scripts/vault-pass.sh')], cwd=a, env=dict(env, PATH=path))
        self.assertEqual(len(helper.stdout.strip().splitlines()), 1)
        self.assertNotIn('noise', helper.stdout)
        probe = run(['bash', '-c', 'set -euo pipefail; . "$1"; yk_release; echo survived', 'x',
                     str(a / 'scripts/yubikey-lib.sh')], env=dict(env, PATH=path))
        self.assertEqual(probe.stdout.strip(), 'survived')

    def test_init_moves_the_vault_and_a_random_password_seals_it(self):
        a = self.init_a()
        secrets = self.tmp / 'secrets-a'
        self.assertIn('secret-a', self.view('a', a))
        self.assertEqual((a / self.VAULT).read_bytes(), (secrets / 'vault.yml').read_bytes())
        helper = (a / 'scripts/vault-pass.sh').read_text()
        self.assertIn('yk_wait_ids', helper)
        self.assertIn('age -d -i -', helper)
        self.assertNotIn('old-password', helper)
        self.assertEqual((a / self.VAULT).stat().st_mode & 0o777, 0o600)
        pushed = run(['git', f'--git-dir={self.remote}', 'ls-tree', '--name-only', 'main']).stdout.split()
        self.assertEqual(sorted(pushed), ['.gitattributes', 'README.md', 'recipients', 'vault-pass.age', 'vault.yml'])
        # Nothing but ciphertext is pushed: no password file, and the vault is still a vault.
        self.assertTrue((secrets / 'vault.yml').read_text().startswith('$ANSIBLE_VAULT'))
        self.assertTrue((a / (self.VAULT + '.pre-shared')).exists())

    def test_join_with_a_plaintext_stub_then_edit_reaches_the_other_machine(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)  # never ran vault-init: the plaintext stub
        self.shared('b', b, 'join')
        self.assertIn('secret-a', self.view('b', b))
        self.assertFalse((b / (self.VAULT + '.pre-shared')).exists())  # the stub is not kept as a vault
        self.shared('a', a, 'edit')
        self.shared('b', b, 'pull')
        self.assertIn('vault_codex_api_key: edited', self.view('b', b))

    def test_an_unapproved_recipient_is_refused_until_forced(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        self.shared('b', b, 'join')
        # Someone pushes a recipient B never approved; B's next re-encryption refuses it.
        _, rogue = self.keys['a'][0], run(['age-keygen'], check=True).stdout.split('public key: ')[1].split()[0]
        secrets_a = self.tmp / 'secrets-a'
        with open(secrets_a / 'recipients', 'a') as f:
            f.write(f'{rogue}\n')
        run(['git', '-C', str(secrets_a), 'commit', '-S', '-qam', 'rogue'], env=self.env('a', a))
        run(['git', '-C', str(secrets_a), 'push', '-q'], env=self.env('a', a))
        pulled = self.shared('b', b, 'pull')
        self.assertIn('recipients list changed', pulled.stderr)
        third = run(['age-keygen'], check=True).stdout.split('public key: ')[1].split()[0]
        refused = self.shared('b', b, 'add-key', check=False, RECIPIENT=third)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('never approved', refused.stderr)

    def test_remove_key_rotates_so_the_removed_key_no_longer_opens_it(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        self.shared('b', b, 'join')
        old_pass = run(['age', '-d', '-i', str(self.keys['a'][0]), str(self.tmp / 'secrets-a/vault-pass.age')]).stdout
        self.shared('b', b, 'remove-key', self.keys['a'][1])
        secrets_b = self.tmp / 'secrets-b'
        self.assertNotIn(self.keys['a'][1], (secrets_b / 'recipients').read_text())
        denied = run(['age', '-d', '-i', str(self.keys['a'][0]), str(secrets_b / 'vault-pass.age')], check=False)
        self.assertNotEqual(denied.returncode, 0)
        new_pass = run(['age', '-d', '-i', str(self.keys['b'][0]), str(secrets_b / 'vault-pass.age')]).stdout
        self.assertNotEqual(new_pass, old_pass)
        self.assertIn('secret-a', self.view('b', b))
        stale = self.tmp / 'old-pass.sh'
        stale.write_text(f'#!/bin/sh\nprintf %s {old_pass.strip()!r}\n')
        stale.chmod(0o700)
        only_stale = {k: v for k, v in self.env('b', b).items() if k != 'ANSIBLE_VAULT_PASSWORD_FILE'}
        self.assertNotEqual(run([str(VENV_BIN / 'ansible-vault'), 'view', '--vault-password-file', str(stale),
                                 str(secrets_b / 'vault.yml')], cwd=b, env=only_stale, check=False).returncode, 0)

    def rogue_push(self, a):
        rogue = run(['age-keygen']).stdout.split('public key: ')[1].split()[0]
        secrets_a = self.tmp / 'secrets-a'
        with open(secrets_a / 'recipients', 'a') as f:
            f.write(f'{rogue}\n')
        run(['git', '-C', str(secrets_a), 'commit', '-S', '-qam', 'rogue'], env=self.env('a', a))
        run(['git', '-C', str(secrets_a), 'push', '-q'], env=self.env('a', a))
        return rogue

    def test_rejoining_does_not_approve_a_pushed_recipient(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        self.shared('b', b, 'join')
        self.rogue_push(a)
        rejoin = self.shared('b', b, 'join', check=False)
        self.assertNotEqual(rejoin.returncode, 0)
        self.assertIn('never approved', rejoin.stderr)

    def assert_checkout_unlocked(self, repo):
        with (repo / '.git/vault-write.lock').open('r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_active_distinguishes_inactive_and_broken_shared_state(self):
        a = self.machine('a', None)
        self.assertEqual(self.shared('a', a, 'active', check=False).returncode, 3)
        helper = a / 'scripts/vault-pass.sh'
        helper.write_text('# laptop-setup shared vault helper (scripts/vault-shared.sh)\n')
        broken = self.shared('a', a, 'active', check=False)
        self.assertEqual(broken.returncode, 1)
        self.assertIn('restore the secrets repository', broken.stderr)
        secrets = self.tmp / 'secrets-a'
        secrets.mkdir()
        (secrets / 'vault-pass.age').write_text('fixture')
        self.assertEqual(self.shared('a', a, 'active').returncode, 0)
        (a / '.git/vault.yml.pull-backup').write_text('fixture')
        self.assertEqual(self.shared('a', a, 'active', check=False).returncode, 1)

    def test_a_failed_remove_key_changes_nothing(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        secrets = self.tmp / 'secrets-a'
        before = {f: (secrets / f).read_bytes() for f in ('recipients', 'vault-pass.age', 'vault.yml')}
        failed = self.shared('a', a, 'remove-key', self.keys['b'][1], check=False, TEST_FAIL_REKEY='1')
        self.assertNotEqual(failed.returncode, 0)
        self.assert_checkout_unlocked(a)
        self.assertEqual({f: (secrets / f).read_bytes() for f in before}, before)
        self.assertEqual(run(['git', '-C', str(secrets), 'status', '--porcelain'], env=self.env('a', a)).stdout, '')

    def test_a_failed_add_key_leaves_the_list_alone(self):
        a = self.init_a()
        recipients = (self.tmp / 'secrets-a/recipients').read_text()
        wrong = self.tmp / 'wrong-key'
        run(['age-keygen', '-o', str(wrong)])
        failed = self.shared('a', a, 'add-key', check=False, RECIPIENT=self.keys['b'][1], VAULT_AGE_IDENTITIES=str(wrong))
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual((self.tmp / 'secrets-a/recipients').read_text(), recipients)
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])  # a retry works
        self.assertIn(self.keys['b'][1], (self.tmp / 'secrets-a/recipients').read_text())

    def test_a_failed_init_rolls_back_and_can_run_again(self):
        a = self.machine('a', 'vault_codex_api_key: secret-a\n')
        run(['git', 'clone', '-q', str(self.remote), str(self.tmp / 'secrets-a')], env=self.env('a', a))
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['a'][1])
        helper = (a / 'scripts/vault-pass.sh').read_text()
        failed = self.shared('a', a, 'init', check=False, TEST_FAIL_REKEY='1')
        self.assertNotEqual(failed.returncode, 0)
        self.assert_checkout_unlocked(a)
        self.assertEqual((a / 'scripts/vault-pass.sh').read_text(), helper)
        self.assertFalse((self.tmp / 'secrets-a/vault-pass.age').exists())
        self.assertIn('active', self.shared('a', a, 'init').stdout)
        self.assertIn('secret-a', self.view('a', a))

    def test_the_github_user_is_read_through_an_unsafe_tag(self):
        a = self.machine('a', None)
        env = {k: v for k, v in self.env('a', a).items() if k not in ('SECRETS_DIR', 'SECRETS_REMOTE')}
        status = run(['bash', str(a / 'scripts/vault-shared.sh'), 'status'], cwd=a, env=env).stdout
        self.assertIn('/src/tester/laptop-secrets', status)

    def attacker_commit(self, a, sign_on_top=False, symlink=False):
        """An unsigned commit (someone with push access but not the signing key) replacing vault-pass.age."""
        secrets_a = self.tmp / 'secrets-a'
        env = self.env('a', a)
        (secrets_a / 'vault-pass.age').write_bytes(b'attacker')
        if symlink:
            (secrets_a / 'evil').symlink_to(Path(env['HOME']) / '.zshrc')
        run(['git', '-C', str(secrets_a), 'add', '-A'], env=env)
        run(['git', '-C', str(secrets_a), '-c', 'commit.gpgsign=false', 'commit', '-qm', 'evil'], env=env)
        if sign_on_top:
            (secrets_a / 'README.md').write_text('harmless\n')
            run(['git', '-C', str(secrets_a), 'commit', '-S', '-qam', 'looks fine'], env=env)
        run(['git', '-C', str(secrets_a), 'push', '-q'], env=env)

    def joined_pair(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        self.shared('b', b, 'join')
        return a, b

    def assert_refused_and_unchanged(self, b, result, text):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(text, result.stderr)
        self.assertNotEqual((self.tmp / 'secrets-b/vault-pass.age').read_bytes(), b'attacker')

    def test_an_unsigned_commit_is_never_merged(self):
        a, b = self.joined_pair()
        self.attacker_commit(a)
        self.assert_refused_and_unchanged(b, self.shared('b', b, 'pull', check=False), 'not signed')

    def test_a_signed_commit_on_top_does_not_hide_an_unsigned_one(self):
        a, b = self.joined_pair()
        self.attacker_commit(a, sign_on_top=True)
        self.assert_refused_and_unchanged(b, self.shared('b', b, 'pull', check=False), 'not signed')

    def test_a_fresh_join_refuses_an_unsigned_history(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        self.attacker_commit(a, sign_on_top=True)
        b = self.machine('b', None)
        result = self.shared('b', b, 'join', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not signed', result.stderr)
        self.assertIn('old-password', (b / 'scripts/vault-pass.sh').read_text())

    def test_a_committed_symlink_is_refused(self):
        a, b = self.joined_pair()
        secrets_a = self.tmp / 'secrets-a'
        (secrets_a / 'evil').symlink_to('/etc/hostname')
        run(['git', '-C', str(secrets_a), 'add', 'evil'], env=self.env('a', a))
        run(['git', '-C', str(secrets_a), 'commit', '-S', '-qm', 'link'], env=self.env('a', a))
        run(['git', '-C', str(secrets_a), 'push', '-q'], env=self.env('a', a))
        result = self.shared('b', b, 'pull', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('non-regular', result.stderr)
        self.remote.rename(self.tmp / 'offline')
        result = self.shared('a', a, 'pull', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('non-regular', result.stderr)

    def test_rejoining_keeps_the_machines_own_vault(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', 'vault_only_on_b: x\n')
        own = (b / self.VAULT).read_bytes()
        self.shared('b', b, 'join')
        self.shared('a', a, 'edit')
        self.shared('b', b, 'join')
        self.assertEqual((b / (self.VAULT + '.pre-shared')).read_bytes(), own)

    def snapshot(self, name):
        secrets = self.tmp / f'secrets-{name}'
        files = {f: (secrets / f).read_bytes() for f in ('recipients', 'vault-pass.age', 'vault.yml') if (secrets / f).exists()}
        head = run(['git', '-C', str(secrets), 'rev-parse', 'HEAD'], check=False).stdout.strip()
        return files, head

    # GIT_CONFIG_COUNT injects config for one run: a signing key that does not exist, or an unreachable push URL.
    NO_SIGNING = dict(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='user.signingkey', GIT_CONFIG_VALUE_0='/nonexistent')
    NO_PUSH = dict(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='remote.origin.pushurl', GIT_CONFIG_VALUE_0='/nonexistent')

    def test_a_hand_made_clone_with_unsigned_history_is_refused(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        self.attacker_commit(a)
        b = self.machine('b', None)
        run(['git', 'clone', '-q', str(self.remote), str(self.tmp / 'secrets-b')], env=self.env('b', b))
        result = self.shared('b', b, 'join', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not signed', result.stderr)
        self.assertIn('old-password', (b / 'scripts/vault-pass.sh').read_text())

    def test_local_fallback_refuses_rollback(self):
        a = self.init_a()
        self.shared('a', a, 'edit')
        clone = self.tmp / 'secrets-a'
        run(['git', 'reset', '--hard', 'HEAD~'], cwd=clone, env=self.env('a', a))
        run(['git', 'branch', '--unset-upstream'], cwd=clone, env=self.env('a', a))
        for offline in (False, True):
            if offline:
                self.remote.rename(self.tmp / 'offline')
            with self.subTest(offline=offline):
                result = self.shared('a', a, 'pull', check=False)
                self.assertIn('history was rewritten', result.stderr)

    def test_history_read_error(self):
        a = self.init_a()
        git = self.tmp / 'software-bin/git'
        real = git.resolve()
        git.unlink()
        git.write_text(f'#!/bin/sh\nif [ "$3" = rev-list ]; then exit 128; fi\nexec "{real}" "$@"\n')
        git.chmod(0o755)
        result = self.shared('a', a, 'pull', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot read history', result.stderr)

    def test_join_preserves_plaintext(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        helper = b / 'scripts/vault-pass.sh'
        before = helper.read_bytes()
        (b / self.VAULT).write_text('local: private')
        self.assertNotEqual(self.shared('b', b, 'join', check=False).returncode, 0)
        self.assertEqual((b / self.VAULT).read_text(), 'local: private')
        self.assertEqual(helper.read_bytes(), before)

    def test_a_rollback_to_an_older_signed_commit_is_refused(self):
        a, b = self.joined_pair()
        before = run(['git', '-C', str(self.tmp / 'secrets-a'), 'rev-parse', 'HEAD']).stdout.strip()
        self.shared('a', a, 'edit')
        self.shared('b', b, 'pull')
        run(['git', '-C', str(self.tmp / 'secrets-a'), 'push', '-qf', 'origin', f'{before}:main'], env=self.env('a', a))
        result = self.shared('b', b, 'pull', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('history was rewritten', result.stderr)

    def test_a_remove_key_whose_commit_fails_restores_everything(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        before = self.snapshot('a')
        failed = self.shared('a', a, 'remove-key', self.keys['b'][1], check=False, **self.NO_SIGNING)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.snapshot('a'), before)
        self.assertIn('secret-a', self.view('a', a))
        self.shared('a', a, 'remove-key', self.keys['b'][1])  # a retry works
        self.assertNotIn(self.keys['b'][1], (self.tmp / 'secrets-a/recipients').read_text())

    def test_an_add_key_whose_push_fails_restores_everything(self):
        a = self.init_a()
        before = self.snapshot('a')
        failed = self.shared('a', a, 'add-key', check=False, RECIPIENT=self.keys['b'][1], **self.NO_PUSH)
        self.assertNotEqual(failed.returncode, 0)
        self.assert_checkout_unlocked(a)
        self.assertEqual(self.snapshot('a'), before)
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        pushed = run(['git', f'--git-dir={self.remote}', 'show', 'main:recipients']).stdout
        self.assertIn(self.keys['b'][1], pushed)

    def test_an_init_whose_push_fails_rolls_back_including_the_commit(self):
        a = self.machine('a', 'vault_codex_api_key: secret-a\n')
        run(['git', 'clone', '-q', str(self.remote), str(self.tmp / 'secrets-a')], env=self.env('a', a))
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['a'][1])
        helper = (a / 'scripts/vault-pass.sh').read_text()
        failed = self.shared('a', a, 'init', check=False, **self.NO_PUSH)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual((a / 'scripts/vault-pass.sh').read_text(), helper)
        self.assertFalse((self.tmp / 'secrets-a/vault-pass.age').exists())
        self.assertEqual(self.snapshot('a')[1], 'HEAD')  # no commit left behind (rev-parse echoes the unborn name)
        self.shared('a', a, 'init')
        self.assertIn('secret-a', self.view('a', a))

    def check_edit_copy_failure(self, pattern):
        a = self.init_a()
        before = self.remote_commits()
        cp = self.tmp / 'cp'
        cp.write_text(f'#!/bin/sh\ncase "$3" in {pattern}) echo partial >"$3"; exit 1;; esac\nexec /bin/cp "$@"\n')
        cp.chmod(0o700)
        result = self.shared('a', a, 'edit', check=False, PATH=f'{self.tmp}:{self.env("a", a)["PATH"]}')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.remote_commits(), before)
        self.assertIn('vault_codex_api_key: edited', self.view('a', a, str(self.tmp / 'secrets-a/vault.yml')))

    def test_edit_stops_on_partial_recovery_copy(self):
        self.check_edit_copy_failure('*vault.yml.unpushed.*[0-9]')

    def test_edit_stops_on_partial_staging_copy(self):
        self.check_edit_copy_failure('*vault.yml.unpushed.*.tmp')

    def test_an_edit_whose_push_fails_is_kept_aside(self):
        a = self.init_a()
        before = self.snapshot('a')
        failed = self.shared('a', a, 'edit', check=False, **self.NO_PUSH)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.snapshot('a'), before)
        kept = next((Path(self.env('a', a)['XDG_CONFIG_HOME']) / 'laptop-setup').glob('vault.yml.unpushed.*'))
        self.assertIn('vault_codex_api_key: edited', self.view('a', a, str(kept)))

    def test_signers_come_from_allowed_signers_and_must_match_a_pin(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        env_b = self.env('b', b)
        (Path(env_b['HOME']) / '.config/git').mkdir(parents=True)
        (Path(env_b['HOME']) / '.config/git/allowed_signers').write_text(self.signers.read_text())
        fresh = str(self.tmp / 'signers-b')  # no cache: built from allowed_signers
        wrong = self.shared('b', b, 'join', check=False, VAULT_ALLOWED_SIGNERS=fresh,
                            VAULT_SIGNING_FINGERPRINTS='SHA256:notyours')
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn('match secrets_signing_fingerprints', wrong.stderr)
        fingerprint = run(['ssh-keygen', '-lf', str(self.tmp / 'signing.pub')]).stdout.split()[1]
        # The pin as config.yml holds it (the colon inside SHA256: must survive parsing).
        with open(b / 'config.yml', 'a') as f:
            f.write(f'secrets_signing_fingerprints: !unsafe "SHA256:other {fingerprint}"  # mine\n')
        self.shared('b', b, 'join', VAULT_ALLOWED_SIGNERS=fresh)
        self.assertIn('secret-a', self.view('b', b))

    def test_a_fresh_join_must_confirm_the_head_it_trusts(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        result = self.shared('b', b, 'join', check=False, VAULT_JOIN_CONFIRMED='')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('confirm the newest vault change', result.stderr)
        self.assertIn('Recipients: add a key', result.stderr)  # what it would trust is shown

    def fake_ykman(self, serials):
        # A ykman that reports these YubiKey serials as plugged in.
        bin_dir = self.tmp / 'fake-ykman'
        bin_dir.mkdir(exist_ok=True)
        lines = ''.join(f'echo {s}\n' for s in serials)
        (bin_dir / 'ykman').write_text(f'#!/bin/sh\n[ "$1 $2" = "list --serials" ] || exit 1\n{lines}')
        (bin_dir / 'ykman').chmod(0o755)
        return f'{bin_dir}:{self.env("a", self.tmp / "machine-a")["PATH"]}'

    def test_an_absent_yubikey_is_never_named_to_age(self):
        # age asks to insert each YubiKey identity it cannot reach ("press 1 / 2"): the helper passes it only the plain
        # keys and the stubs of plugged-in enrolled keys. An absent stub in the identities file would fail the decrypt.
        a = self.init_a()
        ids = self.keys['a'][0]
        password = run(['age', '-d', '-i', str(ids), str(self.tmp / 'secrets-a/vault-pass.age')]).stdout
        absent = 'AGE-PLUGIN-YUBIKEY-1ABSENTKEYSTANDSINHERE'
        ids.write_text(f'{absent}\n{ids.read_text()}')
        env = self.env('a', a)
        empty = self.tmp / 'no-plugin'
        empty.mkdir()
        (empty / 'age-plugin-yubikey').write_text('#!/bin/sh\nexit 0\n')
        (empty / 'age-plugin-yubikey').chmod(0o755)
        helper = run([str(a / 'scripts/vault-pass.sh')], cwd=a, env=dict(env, PATH=f'{empty}:{env["PATH"]}'))
        self.assertEqual(helper.stdout, password)
        self.assertNotIn('insert', helper.stderr.lower())
        # with only the absent stub enrolled, it says which keys it accepts and stops (no terminal: no wait)
        ids.write_text(f'{absent}\n')
        failed = run([str(a / 'scripts/vault-pass.sh')], cwd=a, env=dict(env, PATH=f'{empty}:{env["PATH"]}'),
                     check=False)
        self.assertEqual(failed.returncode, 1)
        self.assertIn('>>> YubiKey: plug in', failed.stderr)
        self.assertIn('no enrolled YubiKey', failed.stderr)
        self.assertEqual(failed.stdout, '')
        # a helper an older version wrote (a plain exec of age on the whole file) is brought up to date by the next sync
        current = (a / 'scripts/vault-pass.sh').read_text()
        ids.write_text(self.keys['a'][0].read_text().replace(f'{absent}\n', ''))
        old_style = current.split('# shellcheck shell=sh')[0] + f"exec age -d -i '{ids}' '{self.tmp}/secrets-a/vault-pass.age'\n"
        (a / 'scripts/vault-pass.sh').write_text(old_style)
        self.assertIn('vault-pass.sh updated', self.shared('a', a, 'pull').stdout)
        self.assertEqual((a / 'scripts/vault-pass.sh').read_text(), current)
        self.assertNotIn('vault-pass.sh updated', self.shared('a', a, 'pull').stdout)
        # smoke-test.sh reads the clone and the identities file from these two lines
        self.assertRegex(current, r"(?m)^_ids=\$\(yk_wait_ids '[^']*' '[^']*'\) \|\| exit 1$")
        self.assertRegex(current, r"(?m)^printf '%s\\n' \"\$_ids\" \| age -d -i - '.*/vault-pass\.age'$")

    def test_refresh_helper_replaces_an_old_helper_without_the_key_the_network_or_the_config(self):
        # make pull runs this: an old helper (a plain age -d of the whole identities file, which asks to insert each
        # enrolled YubiKey that is not plugged in) must not survive a pull, and a machine with no shared vault is left alone
        a = self.init_a()
        current = (a / 'scripts/vault-pass.sh').read_text()
        ids = self.keys['a'][0]
        old_style = current.split('# shellcheck shell=sh')[0] + f"exec age -d -i '{ids}' '{self.tmp}/secrets-a/vault-pass.age'\n"
        (a / 'scripts/vault-pass.sh').write_text(old_style)
        no_net = dict(GIT_ASKPASS='/bin/false', GIT_TERMINAL_PROMPT='0')
        # no age-plugin-yubikey or ykman on the path (the software-bin has neither) and no config.yml: nothing it needs
        (a / 'config.yml').unlink()
        env = self.env('a', a)
        env.update(no_net, SECRETS_DIR=str(self.tmp / 'secrets-a'))
        run(['/bin/bash', str(a / 'scripts/vault-shared.sh'), 'refresh-helper'], cwd=a, env=env)
        self.assertEqual((a / 'scripts/vault-pass.sh').read_text(), current)
        self.assertEqual((a / 'scripts/vault-pass.sh').stat().st_mode & 0o777, 0o700)
        # the Makefile's integrity check reads this: a stale sum would break every make target after the pull
        run(['sha256sum', '-c', 'vault-pass.sh.sha256'], cwd=a / 'scripts')
        again = run(['/bin/bash', str(a / 'scripts/vault-shared.sh'), 'refresh-helper'], cwd=a, env=env)
        self.assertNotIn('updated', again.stdout)
        # --check only reports: 1 for a helper that differs from this version's (even one with the new yk_wait_ids line),
        # 0 for the current one, and nothing is written either way
        stale = current.replace("yk_wait_ids", "yk_wait_ids_old", 1)
        (a / 'scripts/vault-pass.sh').write_text(stale)
        chk = subprocess.run(['/bin/bash', str(a / 'scripts/vault-shared.sh'), 'refresh-helper', '--check'], cwd=a, env=env,
                             capture_output=True, text=True)
        self.assertEqual(chk.returncode, 1, chk.stderr)
        self.assertEqual((a / 'scripts/vault-pass.sh').read_text(), stale)
        (a / 'scripts/vault-pass.sh').write_text(current)
        run(['/bin/bash', str(a / 'scripts/vault-shared.sh'), 'refresh-helper', '--check'], cwd=a, env=env)
        # a helper that is not the shared one (the HMAC helper) is never touched, and the command succeeds without a config
        hmac = '#!/bin/bash\n# scripts/vault-pass.sh - YubiKey HMAC-SHA1\necho pw\n'
        (a / 'scripts/vault-pass.sh').write_text(hmac)
        env.pop('SECRETS_DIR')
        run(['/bin/bash', str(a / 'scripts/vault-shared.sh'), 'refresh-helper'], cwd=a, env=env)
        self.assertEqual((a / 'scripts/vault-pass.sh').read_text(), hmac)

    def test_add_key_enrols_the_plugged_in_key_that_is_not_yet_a_recipient(self):
        # The first key is already enrolled under the alias printed by plugin 0.6.
        a = self.init_a()
        tagged = run(['age-keygen']).stdout.split('public key: ')[1].split()[0]
        plugin = self.tmp / 'fake-plugin'
        plugin.mkdir()
        (plugin / 'age-plugin-yubikey').write_text(
            '#!/bin/sh\ncase "$1" in\n'
            f'--list) printf "#       Serial: 36202556, Slot: 1\\n#   Recipient: %s\\n%s\\n#       Serial: 36202585, Slot: 1\\n%s\\n" '
            f'"{self.keys["a"][1]}" "{tagged}" "{self.keys["b"][1]}";;\n'
            f'--identity) echo {plugin_stub(b"36202585")};;\n*) exit 1;;\nesac\n')
        (plugin / 'age-plugin-yubikey').chmod(0o755)
        path = f'{plugin}:{self.fake_ykman(["36202585", "36202556"])}'
        # add-key wants a terminal on stdin (the PIN prompt): a pseudo-terminal stands in
        primary, secondary = pty.openpty()
        self.addCleanup(os.close, primary)
        with os.fdopen(secondary, 'rb') as stdin:
            refused = subprocess.run(['bash', str(a / 'scripts/vault-shared.sh'), 'add-key'], cwd=a, stdin=stdin,
                                     env=dict(self.env('a', a), PATH=path, YUBIKEY_SYNC_SERIAL='36202556'),
                                     capture_output=True, text=True, timeout=120)
            self.assertIn('approved', refused.stderr)
            result = subprocess.run(['bash', str(a / 'scripts/vault-shared.sh'), 'add-key'], cwd=a, stdin=stdin,
                                    env=dict(self.env('a', a), PATH=path), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('enrolling 36202585', result.stdout)
        recipients = (self.tmp / 'secrets-a/recipients').read_text()
        self.assertIn(self.keys['b'][1], recipients)
        self.assertIn('# YubiKey 36202585, added', recipients)

    def test_add_key_makes_an_age_slot_on_a_new_plugged_in_key(self):
        # A new YubiKey with no age slot yet: add-key generates one on that serial and enrols its recipient
        a = self.init_a()
        plugin = self.tmp / 'fake-plugin'
        plugin.mkdir()
        made, args = self.tmp / 'made', self.tmp / 'generate-args'
        (plugin / 'age-plugin-yubikey').write_text(
            '#!/bin/sh\ncase "$1" in\n'
            f'--list) printf "#       Serial: 36202556, Slot: 1\\n%s\\n" "{self.keys["a"][1]}"\n'
            f'  [ ! -e {made} ] || printf "#       Serial: 36202585, Slot: 2\\n%s\\n" "{self.keys["b"][1]}";;\n'
            f'--generate) echo "$*" > {args}; touch {made};;\n'
            f'--identity) echo {plugin_stub(b"36202585")};;\n*) exit 1;;\nesac\n')
        (plugin / 'age-plugin-yubikey').chmod(0o755)
        path = f'{plugin}:{self.fake_ykman(["36202585"])}'
        primary, secondary = pty.openpty()
        self.addCleanup(os.close, primary)
        with os.fdopen(secondary, 'rb') as stdin:
            result = subprocess.run(['bash', str(a / 'scripts/vault-shared.sh'), 'add-key'], cwd=a, stdin=stdin,
                                    env=dict(self.env('a', a), PATH=path), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(args.read_text().split(), ['--generate', '--serial', '36202585'])
        recipients = (self.tmp / 'secrets-a/recipients').read_text()
        self.assertIn(self.keys['b'][1], recipients)
        self.assertIn('# YubiKey 36202585, added', recipients)

    def test_add_key_without_ykman_makes_an_age_slot_on_the_plugged_in_key(self):
        # No ykman (Linux), a new key with no age slot: the plugin generates on the plugged-in key, under macOS'
        # bash 3.2 too (set -u and empty arrays)
        a = self.init_a()
        plugin = self.tmp / 'fake-plugin'
        plugin.mkdir()
        made, args = self.tmp / 'made', self.tmp / 'generate-args'
        (plugin / 'age-plugin-yubikey').write_text(
            '#!/bin/sh\ncase "$1" in\n'
            f'--list) [ ! -e {made} ] || printf "#       Serial: 36202585, Slot: 1\\n%s\\n" "{self.keys["b"][1]}";;\n'
            f'--generate) echo "$*" > {args}; touch {made};;\n'
            f'--identity) echo {plugin_stub(b"36202585")};;\n*) exit 1;;\nesac\n')
        (plugin / 'age-plugin-yubikey').chmod(0o755)
        # every tool on PATH except ykman
        shim = self.tmp / 'no-ykman'
        shim.mkdir()
        for d in self.env('a', a)['PATH'].split(os.pathsep):
            if not os.path.isdir(d):
                continue
            for name in os.listdir(d):
                if name not in ('ykman', 'age-plugin-yubikey') and not (shim / name).exists() and os.access(os.path.join(d, name), os.X_OK):
                    (shim / name).symlink_to(os.path.join(d, name))
        path = f'{plugin}:{shim}'
        bash = '/bin/bash' if os.path.exists('/bin/bash') else 'bash'
        primary, secondary = pty.openpty()
        self.addCleanup(os.close, primary)
        with os.fdopen(secondary, 'rb') as stdin:
            result = subprocess.run([bash, str(a / 'scripts/vault-shared.sh'), 'add-key'], cwd=a, stdin=stdin,
                                    env=dict(self.env('a', a), PATH=path), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(args.read_text().split(), ['--generate'])
        self.assertIn('# YubiKey 36202585, added', (self.tmp / 'secrets-a/recipients').read_text())

    def test_signing_waits_on_a_terminal_until_its_yubikey_is_plugged_in(self):
        self.signing_wait(shutil.which('bash'))

    @unittest.skipUnless(os.path.exists('/bin/bash'), 'no /bin/bash')
    def test_signing_waits_under_the_system_bash_too(self):
        # bash 3.2 (macOS /bin/bash) reports read's timeout as end of input: it must keep waiting there too
        self.signing_wait('/bin/bash')

    def signing_wait(self, bash):
        a = self.init_a()
        record = self.tmp / 'home-a' / '.config' / 'laptop-setup' / 'signing-yubikeys'
        record.write_text('36202556\n')
        fake = self.tmp / 'ykman-later'
        fake.mkdir()
        count = fake / 'count'
        count.write_text('')
        (fake / 'ykman').write_text(
            f'#!/bin/sh\n[ "$1 $2" = "list --serials" ] || exit 1\necho x >> {count}\n'
            f'if [ "$(wc -l < {count})" -ge 4 ]; then echo 36202556; else echo 36202585; fi\n')
        (fake / 'ykman').chmod(0o755)
        primary, secondary = pty.openpty()
        proc = subprocess.Popen([bash, str(a / 'scripts/vault-shared.sh'), 'add-key'], cwd=a, stdin=secondary,
                                stdout=subprocess.PIPE, stderr=secondary,
                                env=dict(self.env('a', a), PATH=f'{fake}:{self.env("a", a)["PATH"]}',
                                         RECIPIENT=self.keys['b'][1], YUBIKEY_WAIT='30',
                                         VAULT_CUE_TTY='/dev/null'))
        os.close(secondary)
        err, deadline = b'', time.monotonic() + 120
        while time.monotonic() < deadline:
            if select.select([primary], [], [], 0.2)[0]:
                try:
                    chunk = os.read(primary, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                err += chunk
            elif proc.poll() is not None:
                break
        proc.communicate(timeout=60)
        os.close(primary)
        text = err.decode(errors='replace')
        self.assertEqual(proc.returncode, 0, text)
        self.assertIn('the signing key is on YubiKey 36202556', text)
        self.assertIn('found it', text)
        self.assertGreaterEqual(len(count.read_text().splitlines()), 4)

    def test_a_signed_commit_records_the_yubikey_that_signed(self):
        a = self.machine('a', 'vault_codex_api_key: secret-a\n')
        run(['git', 'clone', '-q', str(self.remote), str(self.tmp / 'secrets-a')], env=self.env('a', a))
        path = self.fake_ykman(['36202556'])
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['a'][1], PATH=path)
        self.shared('a', a, 'init', PATH=path)
        record = self.tmp / 'home-a' / '.config' / 'laptop-setup' / 'signing-yubikeys'
        self.assertEqual(record.read_text().split(), ['36202556'])

    def test_signing_names_the_yubikey_it_needs_when_another_is_plugged_in(self):
        a = self.init_a()
        record = self.tmp / 'home-a' / '.config' / 'laptop-setup' / 'signing-yubikeys'
        record.write_text('36202556\n')
        result = self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1], PATH=self.fake_ykman(['36202585']))
        self.assertIn('the signing key is on YubiKey 36202556', result.stderr)
        self.assertIn('plugged in now: 36202585', result.stderr)

    def test_signing_says_nothing_when_its_yubikey_is_plugged_in(self):
        a = self.init_a()
        record = self.tmp / 'home-a' / '.config' / 'laptop-setup' / 'signing-yubikeys'
        record.write_text('36202556\n')
        result = self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1],
                             PATH=self.fake_ykman(['36202585', '36202556']))
        self.assertNotIn('the signing key is on YubiKey', result.stderr)
        self.assertEqual(record.read_text().split(), ['36202556'])  # two keys plugged in: nothing recorded

    def failing_signer(self, message):
        # Environment for an SSH signing program that fails the way ssh-keygen does.
        signer = self.tmp / 'failing-signer'
        signer.write_text('#!/bin/sh\ncase " $* " in *" -Y sign "*)\n'
                          f'  echo "Couldn\'t sign message: {message}?" >&2; exit 255;;\nesac\nexec ssh-keygen "$@"\n')
        signer.chmod(0o755)
        return dict(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='gpg.ssh.program', GIT_CONFIG_VALUE_0=str(signer))

    def test_a_wrong_fido_pin_is_named_as_such(self):
        # ssh-keygen reports a wrong FIDO2 PIN as "incorrect passphrase", which reads like the key file's.
        a = self.init_a()
        result = self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1], check=False,
                             **self.failing_signer('incorrect passphrase supplied to decrypt private key'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('FIDO2 PIN', result.stderr)
        self.assertIn('not the PIV PIN', result.stderr)

    def test_the_wrong_yubikey_is_named_as_such(self):
        a = self.init_a()
        result = self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1], check=False,
                             PATH=self.fake_ykman(['36202585']), **self.failing_signer('invalid format'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('YubiKey 36202585 does not hold the signing key', result.stderr)

    def test_a_record_without_serials_is_ignored(self):
        a = self.init_a()
        record = self.tmp / 'home-a' / '.config' / 'laptop-setup' / 'signing-yubikeys'
        record.write_text('\n# hand edit\n')
        result = self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1], PATH=self.fake_ykman(['36202585']))
        self.assertIn('committed and pushed', result.stdout)

    @staticmethod
    def _drain(fd):
        try:
            while os.read(fd, 4096):
                pass
        except OSError:
            pass

    def test_a_fresh_join_shows_the_head_without_a_pager(self):
        # On a terminal git would page the commit it shows, hiding the confirmation prompt behind less.
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        marker = self.tmp / 'paged'
        pager = self.tmp / 'pager'
        pager.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n')
        pager.chmod(0o755)
        env = dict(self.env('b', b), PAGER=str(pager), TERM='dumb')
        with open(env['GIT_CONFIG_GLOBAL'], 'a') as f:
            f.write(f'[core]\n\tpager = {pager}\n')
        primary, secondary = pty.openpty()
        # Drain the terminal so a full buffer cannot block the script.
        drain = threading.Thread(target=lambda: self._drain(primary), daemon=True)
        drain.start()
        try:
            result = subprocess.run(['bash', str(b / 'scripts/vault-shared.sh'), 'join'], cwd=b, env=env,
                                    stdout=subprocess.PIPE, stderr=secondary, stdin=subprocess.DEVNULL, timeout=120,
                                    check=False)
        finally:
            os.close(secondary)
            drain.join(5)
            os.close(primary)
        self.assertEqual(result.returncode, 0)
        self.assertFalse(marker.exists(), 'vault-join ran git through a pager')

    def test_an_interrupt_after_the_push_landed_keeps_the_change(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        # A git that completes the push, then dies as if Ctrl-C arrived while it was finishing.
        wrapper = self.tmp / 'gitwrap'
        wrapper.mkdir()
        real = shutil.which('git')
        (wrapper / 'git').write_text(f'#!/bin/sh\nfor a in "$@"; do [ "$a" = push ] && {{ "{real}" "$@"; exit 130; }}; done\n'
                                     f'exec "{real}" "$@"\n')
        (wrapper / 'git').chmod(0o755)
        path = f'{wrapper}:{self.env("a", a)["PATH"]}'
        result = self.shared('a', a, 'remove-key', self.keys['b'][1], check=False, PATH=path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('reached GitHub', result.stderr)
        pushed = run(['git', f'--git-dir={self.remote}', 'show', 'main:recipients']).stdout
        self.assertNotIn(self.keys['b'][1], pushed)
        self.assertNotIn(self.keys['b'][1], (self.tmp / 'secrets-a/recipients').read_text())  # not rolled back
        self.shared('a', a, 'pull')
        self.assertIn('secret-a', self.view('a', a))

    def test_offline_after_the_fetch_still_rolls_back(self):
        """The push and the follow-up ls-remote both fail (the network dropped): init is undone completely."""
        a = self.machine('a', 'vault_codex_api_key: secret-a\n')
        run(['git', 'clone', '-q', str(self.remote), str(self.tmp / 'secrets-a')], env=self.env('a', a))
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['a'][1])
        helper = (a / 'scripts/vault-pass.sh').read_text()
        wrapper = self.tmp / 'offline'
        wrapper.mkdir()
        real = shutil.which('git')
        (wrapper / 'git').write_text(f'#!/bin/sh\nfor a in "$@"; do case "$a" in push|ls-remote) exit 128;; esac; done\n'
                                     f'exec "{real}" "$@"\n')
        (wrapper / 'git').chmod(0o755)
        failed = self.shared('a', a, 'init', check=False, PATH=f'{wrapper}:{self.env("a", a)["PATH"]}')
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('stopped before the change was pushed', failed.stderr)
        self.assertEqual((a / 'scripts/vault-pass.sh').read_text(), helper)
        self.assertEqual(self.snapshot('a')[1], 'HEAD')
        self.shared('a', a, 'init')
        self.assertIn('secret-a', self.view('a', a))

    def forged_push(self, a, header):
        """A signed commit on GitHub whose raw object gets an extra signature header (a PGP block posing as SSH)."""
        secrets_a, env = self.tmp / 'secrets-a', self.env('a', a)
        (secrets_a / 'README.md').write_text('changed\n')
        run(['git', '-C', str(secrets_a), 'commit', '-S', '-qam', 'readme'], env=env)
        raw = run(['git', '-C', str(secrets_a), 'cat-file', 'commit', 'HEAD'], env=env).stdout
        head, _, body = raw.partition('\ngpgsig ')
        forged = f'{head}\n{header}\ngpgsig {body}'
        sha = run(['git', '-C', str(secrets_a), 'hash-object', '-t', 'commit', '-w', '--stdin'], env=env,
                  input=forged).stdout.strip()
        run(['git', '-C', str(secrets_a), 'push', '-qf', 'origin', f'{sha}:main'], env=env)

    def test_local_ssh_verifier_cannot_accept_a_tampered_signature(self):
        a, b = self.joined_pair()
        secrets_a, secrets_b = self.tmp / 'secrets-a', self.tmp / 'secrets-b'
        env = self.env('a', a)
        (secrets_a / 'README.md').write_text('changed\n')
        run(['git', '-C', str(secrets_a), 'commit', '-S', '-qam', 'signed-message'], env=env)
        raw = run(['git', '-C', str(secrets_a), 'cat-file', 'commit', 'HEAD'], env=env).stdout
        tampered = raw.replace('signed-message', 'tampered-message')
        self.assertNotEqual(raw, tampered)
        sha = run(['git', '-C', str(secrets_a), 'hash-object', '-t', 'commit', '-w', '--stdin'], env=env,
                  input=tampered).stdout.strip()
        run(['git', '-C', str(secrets_a), 'push', '-qf', 'origin', f'{sha}:main'], env=env)
        verifier = self.tmp / 'accept-signature'
        called = self.tmp / 'untrusted-verifier-called'
        verifier.write_text('#!/bin/sh\ntouch "' + str(called) + '"\n'
                            "echo 'Good \"git\" signature for t@t with ED25519 key SHA256:fixture'\n")
        verifier.chmod(0o755)
        run(['git', '-C', str(secrets_b), 'config', 'gpg.ssh.program', str(verifier)], env=self.env('b', b))
        self.assert_refused_and_unchanged(b, self.shared('b', b, 'pull', check=False), 'not signed')
        self.assertFalse(called.exists())

    def test_a_second_signature_header_is_refused(self):
        a, b = self.joined_pair()
        self.forged_push(a, 'gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----')
        self.assert_refused_and_unchanged(b, self.shared('b', b, 'pull', check=False), 'not signed')

    def test_a_pgp_style_commit_with_the_ssh_marker_in_its_message_is_refused(self):
        a, b = self.joined_pair()
        secrets_a, env = self.tmp / 'secrets-a', self.env('a', a)
        (secrets_a / 'vault-pass.age').write_bytes(b'attacker')
        run(['git', '-C', str(secrets_a), '-c', 'commit.gpgsign=false', 'commit', '-qam',
             'x\n\ngpgsig -----BEGIN SSH SIGNATURE-----'], env=env)
        run(['git', '-C', str(secrets_a), 'push', '-q'], env=env)
        self.assert_refused_and_unchanged(b, self.shared('b', b, 'pull', check=False), 'not signed')

    def test_the_pin_also_filters_a_cached_signer_list(self):
        a, b = self.joined_pair()
        self.shared('a', a, 'edit')
        result = self.shared('b', b, 'pull', check=False, VAULT_SIGNING_FINGERPRINTS='SHA256:notyours')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('match secrets_signing_fingerprints', result.stderr)

    def test_an_expired_signer_in_allowed_signers_is_not_trusted(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        env_b = self.env('b', b)
        (Path(env_b['HOME']) / '.config/git').mkdir(parents=True)
        pub = (self.tmp / 'signing.pub').read_text().strip()
        (Path(env_b['HOME']) / '.config/git/allowed_signers').write_text(f't@t namespaces="git",valid-before="20000101" {pub}\n')
        result = self.shared('b', b, 'join', check=False, VAULT_ALLOWED_SIGNERS=str(self.tmp / 'signers-b'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not signed', result.stderr)

    def test_a_key_limited_to_another_namespace_is_not_a_vault_signer(self):
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        env_b = self.env('b', b)
        (Path(env_b['HOME']) / '.config/git').mkdir(parents=True)
        pub = (self.tmp / 'signing.pub').read_text().strip()
        (Path(env_b['HOME']) / '.config/git/allowed_signers').write_text(f't@t namespaces="file,github" {pub}\n')
        result = self.shared('b', b, 'join', check=False, VAULT_ALLOWED_SIGNERS=str(self.tmp / 'signers-b'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not signed', result.stderr)  # ssh-keygen refuses the key for the git namespace

    def trusted_gpg_home(self):
        """A gpg home holding a key gpg trusts (it made it): what an attacker with a key in your keyring would use."""
        home = self.tmp / 'gnupg'
        home.mkdir(mode=0o700)
        env = dict(os.environ, GNUPGHOME=str(home))
        run(['gpg', '--batch', '--passphrase', '', '--quick-gen-key', 'Evil <e@e.test>', 'ed25519', 'sign', 'never'],
            env=env)
        fpr = run(['gpg', '--batch', '--with-colons', '--list-secret-keys'], env=env).stdout
        fpr = next(line.split(':')[9] for line in fpr.splitlines() if line.startswith('fpr:'))
        return str(home), fpr

    @unittest.skipUnless(shutil.which('gpg'), 'gpg is not installed')
    def test_a_commit_signed_by_a_gpg_trusted_key_is_refused(self):
        a, b = self.joined_pair()
        gnupg, fpr = self.trusted_gpg_home()
        secrets_a, env = self.tmp / 'secrets-a', dict(self.env('a', a), GNUPGHOME=gnupg)
        (secrets_a / 'vault-pass.age').write_bytes(b'attacker')
        run(['git', '-C', str(secrets_a), '-c', 'gpg.format=openpgp', '-c', f'user.signingkey={fpr}', 'commit', '-S',
             '-qam', 'pgp'], env=env)
        # The second variant: the same PGP signature with an SSH marker header added after it.
        raw = run(['git', '-C', str(secrets_a), 'cat-file', 'commit', 'HEAD'], env=env).stdout
        head, _, body = raw.partition('\n\n')
        doubled = f'{head}\ngpgsig -----BEGIN SSH SIGNATURE-----\n\n{body}'
        for variant in ('plain', 'doubled'):
            if variant == 'doubled':
                sha = run(['git', '-C', str(secrets_a), 'hash-object', '-t', 'commit', '-w', '--stdin'], env=env,
                          input=doubled).stdout.strip()
                run(['git', '-C', str(secrets_a), 'push', '-qf', 'origin', f'{sha}:main'], env=env)
            else:
                run(['git', '-C', str(secrets_a), 'push', '-q'], env=env)
            result = self.shared('b', b, 'pull', check=False, GNUPGHOME=gnupg)
            self.assert_refused_and_unchanged(b, result, 'not signed')

    def test_a_different_signer_set_verifies_the_history_again(self):
        a, b = self.joined_pair()
        self.shared('a', a, 'edit')
        self.shared('b', b, 'pull')  # verified and cached under the owner's key
        other = self.tmp / 'other'
        run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(other)])
        env_b = self.env('b', b)
        (Path(env_b['HOME']) / '.config/git').mkdir(parents=True, exist_ok=True)
        (Path(env_b['HOME']) / '.config/git/allowed_signers').write_text(
            f't@t namespaces="git" {(self.tmp / "other.pub").read_text()}')
        result = self.shared('b', b, 'pull', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not signed', result.stderr)

    def test_add_key_refuses_a_deleted_recipients_file(self):
        a, b = self.joined_pair()
        (self.tmp / 'secrets-b/recipients').unlink()
        third = run(['age-keygen']).stdout.split('public key: ')[1].split()[0]
        result = self.shared('b', b, 'add-key', check=False, RECIPIENT=third)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('uncommitted changes', result.stderr)
        pushed = run(['git', f'--git-dir={self.remote}', 'show', 'main:recipients']).stdout
        self.assertIn(self.keys['a'][1], pushed)

    def test_signer_options_reach_ssh_keygen_unchanged(self):
        """Options ssh-keygen accepts, such as a namespace pattern, keep a key usable (they pass through unchanged)."""
        a = self.init_a()
        self.shared('a', a, 'add-key', RECIPIENT=self.keys['b'][1])
        b = self.machine('b', None)
        env_b = self.env('b', b)
        (Path(env_b['HOME']) / '.config/git').mkdir(parents=True)
        pub = (self.tmp / 'signing.pub').read_text().strip()
        (Path(env_b['HOME']) / '.config/git/allowed_signers').write_text(f't@t namespaces="file,g*" {pub}\n')
        self.shared('b', b, 'join', VAULT_ALLOWED_SIGNERS=str(self.tmp / 'signers-b'))
        self.assertIn('secret-a', self.view('b', b))

    def test_add_key_refuses_a_clone_whose_files_are_all_gone(self):
        a, b = self.joined_pair()
        for f in ('vault.yml', 'vault-pass.age', 'recipients', 'README.md', '.gitattributes'):
            (self.tmp / 'secrets-b' / f).unlink()
        third = run(['age-keygen']).stdout.split('public key: ')[1].split()[0]
        result = self.shared('b', b, 'add-key', check=False, RECIPIENT=third)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('missing its files', result.stderr)

    def test_a_list_form_pin_is_refused(self):
        a = self.init_a()
        b = self.machine('b', None)
        with open(b / 'config.yml', 'a') as f:
            f.write('secrets_signing_fingerprints:\n  - "SHA256:x"\n')
        result = self.shared('b', b, 'join', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('one quoted string', result.stderr)

    def test_signing_key_lands_in_the_shared_vault_and_is_pushed(self):
        a = self.init_a()
        key = self.tmp / 'id_signing'
        key.write_text('-----BEGIN OPENSSH PRIVATE KEY-----\nZmFrZQ==\n-----END OPENSSH PRIVATE KEY-----\n')
        Path(f'{key}.pub').write_text('sk-ssh-ed25519@openssh.com AAAAGnNr signing\n')
        env = self.fallback_python_env(a)
        self.assertIsNone(shutil.which('ykman', path=env['PATH']))
        self.assertIsNone(shutil.which('age-plugin-yubikey', path=env['PATH']))
        result = run(['bash', str(a / 'scripts/vault-shared.sh'), 'signing-key', str(key)], cwd=a, env=env)
        self.assertNotIn('ZmFrZQ', result.stdout + result.stderr)
        self.assertIn('vault_ssh_signing_key_pub', self.view('a', a))
        log = run(['git', f'--git-dir={self.remote}', 'log', '-1', '--format=%s', 'main']).stdout.strip()
        self.assertEqual(log, 'Vault: signing key')

    def test_acli_token_lands_in_the_shared_vault_and_is_pushed(self):
        a = self.init_a()
        env = self.fallback_python_env(a)
        self.assertIsNone(shutil.which('ykman', path=env['PATH']))
        self.assertIsNone(shutil.which('age-plugin-yubikey', path=env['PATH']))
        token = 'ATATT3xFfGF0sharedTestToken_value=XY'
        result = run(['bash', str(a / 'scripts/vault-shared.sh'), 'acli-token'], cwd=a, env=env, input=token + '\n')
        self.assertNotIn(token, result.stdout + result.stderr)
        self.assertIn(f"vault_acli_api_token: '{token}'", self.view('a', a))
        log = run(['git', f'--git-dir={self.remote}', 'log', '-1', '--format=%s', 'main']).stdout.strip()
        self.assertEqual(log, 'Vault: Atlassian token')
        again = run(['bash', str(a / 'scripts/vault-shared.sh'), 'acli-token'], cwd=a, env=env, input=token + '\n')
        self.assertIn('nothing changed', again.stderr)  # the same token: no new commit
        self.assertEqual(run(['git', f'--git-dir={self.remote}', 'log', '-1', '--format=%s', 'main']).stdout.strip(),
                         'Vault: Atlassian token')

    # make vault-merge with the shared vault: plain and age-sealed fragments (software age keys stand in for YubiKeys).
    FRAGMENT_ID = 'merged-private-id-123'

    def merge_setup(self):
        """A shared machine whose python3 records the mode of every fragment path it is handed, and a fresh tmpfs stand-in."""
        a = self.init_a()
        shutil.copy(ROOT / 'scripts/validate-ssh-keys.py', a / 'scripts/validate-ssh-keys.py')
        shutil.copy(ROOT / 'scripts/vault-merge.py', a / 'scripts/vault-merge.py')
        runtime = self.tmp / 'xdg-run'
        runtime.mkdir(mode=0o700)
        log = self.tmp / 'fragment-log'
        real = VENV_BIN / 'python3'
        wrapper = self.tmp / 'software-bin/python3'
        wrapper.unlink()
        wrapper.write_text(
            f'#!{real}\nimport os, sys\nfor a in sys.argv[1:]:\n    if a.endswith("/fragment.yml"):\n'
            f'        with open({str(log)!r}, "a") as f:\n'
            '            f.write("%s %o %o\\n" % (a, os.stat(a).st_mode & 0o777, os.stat(os.path.dirname(a)).st_mode & 0o777))\n'
            f'os.execv({str(real)!r}, [{str(real)!r}] + sys.argv[1:])\n')
        wrapper.chmod(0o755)
        return a, dict(self.env('a', a), XDG_RUNTIME_DIR=str(runtime), LAPTOP_SETUP_FRAGMENT_ANY_FS='1'), runtime, log

    def sealed(self, text, to='a', name='fragment.yml.age'):
        plain = self.tmp / 'fragment-plain.yml'
        plain.write_text(text)
        out = self.tmp / name
        run([AGE, '-r', self.keys[to][1], '-o', str(out), str(plain)])
        return out

    def remote_commits(self):
        return int(run(['git', f'--git-dir={self.remote}', 'rev-list', '--count', 'main']).stdout)

    def merge(self, a, env, *args):
        return run(['bash', str(a / 'scripts/vault-shared.sh'), 'merge', *args], cwd=a, env=env, check=False)

    def test_merge_of_an_age_fragment_publishes_it_and_leaves_no_plaintext(self):
        a, env, runtime, log = self.merge_setup()
        fragment = self.sealed(f'vault_drive_oauth_client_id: {self.FRAGMENT_ID}\n')
        before = self.remote_commits()
        result = self.merge(a, env, str(fragment))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(self.FRAGMENT_ID, result.stdout + result.stderr)
        self.assertIn(f'vault_drive_oauth_client_id: {self.FRAGMENT_ID}', self.view('a', a))
        self.assertEqual(self.remote_commits(), before + 1)
        self.assertEqual(run(['git', f'--git-dir={self.remote}', 'log', '-1', '--format=%s', 'main']).stdout.strip(),
                         'Vault: merge fragment')
        path, mode, dirmode = log.read_text().split()
        self.assertTrue(path.startswith(str(runtime) + '/'), path)
        self.assertEqual((mode, dirmode), ('600', '700'))
        self.assertEqual(list(runtime.iterdir()), [])
        self.assertTrue(fragment.exists())
        # the same fragment again adds nothing: no new commit, and still no plaintext left behind
        again = self.merge(a, env, str(fragment))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.remote_commits(), before + 1)
        self.assertEqual(list(runtime.iterdir()), [])

    def test_merge_of_a_plain_fragment_publishes_it(self):
        a, env, runtime, log = self.merge_setup()
        fragment = self.tmp / 'plain.yml'
        fragment.write_text(f'vault_drive_oauth_client_id: {self.FRAGMENT_ID}\n')
        fragment.chmod(0o600)
        result = self.merge(a, env, str(fragment))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'vault_drive_oauth_client_id: {self.FRAGMENT_ID}', self.view('a', a))
        self.assertEqual(run(['git', f'--git-dir={self.remote}', 'log', '-1', '--format=%s', 'main']).stdout.strip(),
                         'Vault: merge fragment')
        self.assertFalse(log.exists())  # no decrypted copy was made
        self.assertEqual(list(runtime.iterdir()), [])

    def test_merge_never_puts_plaintext_in_a_disk_backed_or_open_directory(self):
        """Such a $XDG_RUNTIME_DIR is skipped (the real /dev/shm may still serve, which this test cannot disable)."""
        a, env, runtime, log = self.merge_setup()
        sealed = self.sealed(f'vault_note: {self.FRAGMENT_ID}\n')
        no_switch = {k: v for k, v in env.items() if k != 'LAPTOP_SETUP_FRAGMENT_ANY_FS'}
        no_switch['XDG_RUNTIME_DIR'] = str(self.tmp)
        fs = run(['stat', '-f', '-c', '%T', str(self.tmp)]).stdout.strip()
        if fs not in ('tmpfs', 'ramfs'):
            result = self.merge(a, no_switch, str(sealed))
            self.assertEqual(list(self.tmp.glob('laptop-setup-fragment.*')), [])
            self.assertNotIn(self.FRAGMENT_ID, result.stdout + result.stderr)
        runtime.chmod(0o777)  # owned, but others may write: not a place to put plaintext
        result = self.merge(a, env, str(sealed))
        self.assertEqual(list(runtime.iterdir()), [])
        self.assertNotIn(self.FRAGMENT_ID, result.stdout + result.stderr)

    def test_merge_dry_run_and_bad_options_publish_nothing(self):
        a, env, runtime, log = self.merge_setup()
        fragment = self.sealed(f'vault_drive_oauth_client_id: {self.FRAGMENT_ID}\n')
        before = self.remote_commits()
        result = self.merge(a, env, str(fragment), '--dry-run')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(self.FRAGMENT_ID, self.view('a', a))
        self.assertEqual(self.remote_commits(), before)
        self.assertEqual(list(runtime.iterdir()), [])
        bad = self.merge(a, env, str(fragment), '--nope')
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('unknown option', bad.stderr)
        self.assertEqual(len(log.read_text().splitlines()), 1)  # only the dry run reached the merge script

    def test_merge_stops_before_the_vault_when_the_fragment_cannot_be_opened(self):
        a, env, runtime, log = self.merge_setup()
        other = self.sealed(f'vault_drive_oauth_client_id: {self.FRAGMENT_ID}\n', to='b')  # sealed to a key not here
        before = self.remote_commits()
        result = self.merge(a, env, str(other))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot open', result.stderr)
        self.assertIn('nothing changed', result.stderr)
        self.assertFalse(log.exists())
        self.assertNotIn(self.FRAGMENT_ID, self.view('a', a))
        self.assertEqual(self.remote_commits(), before)
        self.assertEqual(list(runtime.iterdir()), [])

    def test_merge_failure_in_the_merge_script_still_removes_the_plaintext(self):
        a, env, runtime, log = self.merge_setup()
        fragment = self.sealed('vault_not_allowed: x\n')
        before = self.remote_commits()
        result = self.merge(a, env, str(fragment))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(log.read_text().splitlines()), 1)  # it was opened, then refused
        self.assertEqual(self.remote_commits(), before)
        self.assertEqual(list(runtime.iterdir()), [])

    def test_merge_refuses_symlinks_oversize_and_non_age_files_before_any_touch(self):
        a, env, runtime, log = self.merge_setup()
        fragment = self.sealed(f'vault_drive_oauth_client_id: {self.FRAGMENT_ID}\n')
        link = self.tmp / 'link.yml.age'
        link.symlink_to(fragment)
        big = self.tmp / 'big.yml.age'
        big.write_bytes(b'age-encryption.org/v1\n' + b'x' * (1024 * 1024))
        notage = self.tmp / 'notage.yml.age'
        notage.write_text('vault_rh_git_key: plaintext-secret-value\n')
        for path, text in ((link, 'symlink'), (big, 'larger than 1 MiB'), (notage, 'not an age-encrypted file'),
                           (self.tmp / 'missing.yml.age', 'not a readable regular file')):
            with self.subTest(path=path.name):
                result = self.merge(a, env, str(path))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(text, result.stderr)
                self.assertNotIn('plaintext-secret-value', result.stdout + result.stderr)
        self.assertFalse(log.exists())
        self.assertEqual(list(runtime.iterdir()), [])

    def test_with_fragment_opens_an_age_file_for_a_per_machine_vault_and_passes_the_status_on(self):
        a = self.machine('a', 'vault_codex_api_key: secret-a\n')  # never joined: no shared vault, no clone
        runtime = self.tmp / 'xdg-run'
        runtime.mkdir(mode=0o700)
        env = dict(self.env('a', a), XDG_RUNTIME_DIR=str(runtime), LAPTOP_SETUP_FRAGMENT_ANY_FS='1')  # no tmpfs on macOS
        fragment = self.sealed('vault_drive_oauth_client_id: per-machine-id\n')
        probe = self.tmp / 'probe.sh'
        copy = self.tmp / 'copy'
        probe.write_text('#!/bin/sh\nstat -c "%a" "$1" "$(dirname "$1")" > "$2" 2>/dev/null || '
                         'stat -f "%Lp" "$1" "$(dirname "$1")" > "$2"\ncat "$1" >> "$2"\nexit "$3"\n')
        probe.chmod(0o755)
        for code in ('0', '3'):
            result = run(['bash', str(a / 'scripts/vault-shared.sh'), 'with-fragment', str(fragment), str(probe),
                          '@FRAGMENT@', str(copy), code], cwd=a, env=env, check=False)
            self.assertEqual(str(result.returncode), code, result.stderr)
            self.assertEqual(copy.read_text().splitlines(), ['600', '700', 'vault_drive_oauth_client_id: per-machine-id'])
            self.assertNotIn('per-machine-id', result.stdout + result.stderr)
            self.assertEqual(list(runtime.iterdir()), [])
        wrong = self.sealed('vault_drive_oauth_client_id: per-machine-id\n', to='b')
        copy.unlink()
        result = run(['bash', str(a / 'scripts/vault-shared.sh'), 'with-fragment', str(wrong), str(probe),
                      '@FRAGMENT@', str(copy), '0'], cwd=a, env=env, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn('cannot open', result.stderr)
        self.assertFalse(copy.exists())
        self.assertEqual(list(runtime.iterdir()), [])

    def record_agent_notes_apply(self, repo, record):
        """Swap the machine half (`agent-notes-init.py apply`) for a recorder: `record` is Python source that runs with `entry`,
        the decoded entry. Every other use of the module (vault-set-agent-notes loads it) still reaches the real one."""
        (repo / 'scripts/agent-notes-init.py').write_text(
            'import importlib.util, json, os, pathlib, re, shutil, subprocess, sys\n'
            'if sys.argv[1:] == ["apply"]:\n'
            '    entry = json.load(sys.stdin)\n'
            '    assert not any(entry["identity"] in v for v in os.environ.values()), "the entry reached the environment"\n'
            + ''.join('    ' + line + '\n' for line in record.splitlines())
            + '    sys.exit(0)\n'
            'path = pathlib.Path(__file__).with_name("real-agent-notes-init.py")\n'
            'spec = importlib.util.spec_from_file_location("real", path)\n'
            'module = importlib.util.module_from_spec(spec)\n'
            'spec.loader.exec_module(module)\n'
            'globals().update({k: v for k, v in vars(module).items() if not k.startswith("__")})\n')
        shutil.copy(ROOT / 'scripts/agent-notes-init.py', repo / 'scripts/real-agent-notes-init.py')

    def test_agent_notes_entry_is_published_before_this_machine_is_touched(self):
        a = self.init_a()
        env = self.fallback_python_env(a)
        fake = self.tmp / 'fake-gh'                 # the new store's repository does not exist yet; never the real gh
        fake.mkdir()
        (fake / 'gh').write_text('#!/bin/sh\n[ "$2" = user ] && echo \'{"login": "someone"}\' && exit 0\n'
                                 'echo "gh: Not Found (HTTP 404)" >&2\nexit 1\n')
        (fake / 'gh').chmod(0o755)
        env = dict(env, PATH=f'{fake}:{env["PATH"]}')
        seen = self.tmp / 'notes-seen'
        # the machine half is tested in test-agent-notes-init.py: here it records what was on GitHub when it got the entry
        self.record_agent_notes_apply(a, 'log = subprocess.check_output(["git", "--git-dir=' + str(self.remote)
                                      + '", "log", "-1", "--format=%s", "main"])\n'
                                      f'pathlib.Path("{seen}").write_text(log.decode() + entry["repo"])\n')
        hook = self.remote / 'hooks/pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        command = ['bash', str(a / 'scripts/vault-shared.sh'), 'agent-notes', 'someone/agent-notes']
        lost = run(command, cwd=a, env=env, check=False)          # another machine got there first, or no network
        self.assertNotEqual(lost.returncode, 0)
        self.assertFalse(seen.exists())
        self.assertNotIn('vault_agent_notes:', self.view('a', a))
        hook.unlink()
        self.assertIn('run make agent-notes-init again', lost.stderr)
        result = run(command, cwd=a, env=dict(env, entry='exported'), check=False)    # bash locals inherit the export
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('AGE-SECRET-KEY', result.stdout + result.stderr)
        self.assertEqual(seen.read_text(), 'Vault: agent-notes store\nsomeone/agent-notes')
        self.assertIn('vault_agent_notes:', self.view('a', a))
        seen.unlink()
        again = run(command, cwd=a, env=env, check=False)
        self.assertEqual(again.returncode, 0, again.stderr)       # already there: no new commit, the machine half still runs
        self.assertTrue(seen.exists())
        seen.unlink()
        clone = self.tmp / 'secrets-a'
        run(['git', '-C', str(clone), 'branch', '--unset-upstream'], env=env)
        loose = run(command, cwd=a, env=env, check=False)         # nothing says what is newest
        self.assertIn('follows no upstream branch', loose.stderr)
        self.assertFalse(seen.exists())
        run(['git', '-C', str(clone), 'branch', '-u', 'origin/main'], env=env)
        run(['git', f'--git-dir={self.remote}', 'branch', '-m', 'main', 'moved'], env=env)
        renamed = run(command, cwd=a, env=env, check=False)       # the cached origin/main is not the newest
        self.assertNotEqual(renamed.returncode, 0)
        self.assertFalse(seen.exists())
        run(['git', f'--git-dir={self.remote}', 'branch', '-m', 'moved', 'main'], env=env)
        self.remote.rename(self.remote.with_name('gone.git'))     # offline: a stale entry must not be used
        offline = run(command, cwd=a, env=env, check=False)
        self.assertNotEqual(offline.returncode, 0)
        self.assertIn('needs the newest shared vault', offline.stderr)
        self.assertFalse(seen.exists())

    def test_gh_review_token_lands_in_the_shared_vault_and_is_pushed(self):
        a = self.init_a()
        env = self.fallback_python_env(a)
        # a stand-in for a terminal in this test's copy only: the shipped script has no switch that reads a pipe
        shutil.copy(ROOT / 'scripts/vault-set-gh-review-token.py', a / 'scripts/real-vault-set-gh-review-token.py')
        (a / 'scripts/vault-set-gh-review-token.py').write_text(
            'import getpass, importlib.util, pathlib, sys' '\n'
            'class Tty:' '\n'
            '    def __init__(self, real):' '\n'
            '        self.real = real' '\n'
            '    def isatty(self):' '\n'
            '        return True' '\n'
            '    def __getattr__(self, name):' '\n'
            '        return getattr(self.real, name)' '\n'
            'sys.stdin = Tty(sys.stdin)' '\n'
            "getpass.getpass = lambda prompt='': sys.stdin.real.readline()" '\n'
            "spec = importlib.util.spec_from_file_location('real', pathlib.Path(__file__).with_name('real-vault-set-gh-review-token.py'))" '\n'
            'module = importlib.util.module_from_spec(spec)' '\n'
            'spec.loader.exec_module(module)' '\n'
            'module.main()' '\n')
        token = 'github_pat_EXAMPLE0123456789abcdefghij_KLMNOP'
        classic = run(['bash', str(a / 'scripts/vault-shared.sh'), 'gh-review-token'], cwd=a, env=env,
                     input='ghp_' + 'a' * 36 + '\n', check=False)
        self.assertNotEqual(classic.returncode, 0)  # a classic token is refused before anything is published
        result = run(['bash', str(a / 'scripts/vault-shared.sh'), 'gh-review-token'], cwd=a, env=env, input=token + '\n')
        self.assertNotIn(token, result.stdout + result.stderr)
        self.assertIn(f"vault_gh_review_token: '{token}'", self.view('a', a))
        log = run(['git', f'--git-dir={self.remote}', 'log', '-1', '--format=%s', 'main']).stdout.strip()
        self.assertEqual(log, 'Vault: GitHub review token')
        head = run(['git', f'--git-dir={self.remote}', 'rev-parse', 'main']).stdout.strip()
        count = run(['git', f'--git-dir={self.remote}', 'rev-list', '--count', 'main']).stdout.strip()
        again = run(['bash', str(a / 'scripts/vault-shared.sh'), 'gh-review-token'], cwd=a, env=env, input=token + '\n')
        self.assertIn('nothing changed', again.stderr)  # the same token: no new commit
        self.assertEqual(run(['git', f'--git-dir={self.remote}', 'rev-parse', 'main']).stdout.strip(), head)
        self.assertEqual(run(['git', f'--git-dir={self.remote}', 'rev-list', '--count', 'main']).stdout.strip(), count)

    def test_init_refuses_a_plaintext_vault_and_changes_nothing(self):
        a = self.machine('a', None)
        run(['git', 'clone', '-q', str(self.remote), str(self.tmp / 'secrets-a')], env=self.env('a', a))
        before = (a / 'scripts/vault-pass.sh').read_text()
        result = self.shared('a', a, 'init', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('is not encrypted here', result.stderr)
        self.assertEqual((a / 'scripts/vault-pass.sh').read_text(), before)


class VaultMergeMakeTarget(unittest.TestCase):
    def test_force_never_reaches_the_shared_merge(self):
        """FORCE=1 means "replace values" for vault-merge; make exports it, and check_approved would read it as
        "approve unreviewed recipients": the shared path must run with FORCE removed from its environment."""
        text = (ROOT / 'Makefile').read_text()
        self.assertIn('exec env -u FORCE scripts/vault-shared.sh merge', text)


class SharedVaultSecrets(SharedVault):
    VAULT = 'secrets/vault.yml'


class SharedPythonSelection(unittest.TestCase):
    """Exercise all four production setters after a caller has changed directory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'checkout with spaces'
        self.bin = Path(self.tmp.name) / 'bin'
        self.bin.mkdir()
        self.venv = self.root / '.venv/bin'
        self.venv.mkdir(parents=True)
        self.other = Path(self.tmp.name) / 'other-cwd'
        self.other.mkdir()
        python = self.bin / 'python3'
        python.write_text('#!/bin/sh\nexit 1\n')  # PATH's Python cannot import Ansible
        python.chmod(0o700)
        self.marker = self.root / 'python-args'
        fallback = self.venv / 'python3'
        fallback.write_text('#!/bin/sh\nif [ "$2" = -c ]; then exit 0; fi\n'
                            'printf "%s\\n" "$0" "$@" > ' + shlex.quote(str(self.marker)) + '\nexit 3\n')
        fallback.chmod(0o700)
        source = SCRIPT.read_text()
        # Keep the actual setters and their interpreter selector; stub only vault/hardware work.
        self.functions = source[source.index('# Commit and push a change'):source.index('\nedit_undo()')]

    def setter(self, command):
        shell = ('set -eu\nCHECKOUT_ROOT=$1\nS=$1\n'
                 'die() { echo "ERROR: $*" >&2; exit 1; }\n'
                 'cmd_pull() { cd ' + shlex.quote(str(self.other)) + '; }\n'
                 'check_approved() { :; }\nsha256sum() { echo unchanged; }\n')
        return run(['bash', '-c', shell + self.functions + '\n' + command + ' key conf\n',
                    'test', str(self.root)], cwd=self.root,
                   env=dict(os.environ, PATH=str(self.bin) + ':' + os.environ['PATH']), check=False)

    def test_all_setters_use_the_checkout_interpreter_after_chdir(self):
        for command in ('cmd_signing_key', 'cmd_ssh_auth_keys', 'cmd_acli_token', 'cmd_gh_review_token', 'cmd_drive_token'):
            with self.subTest(command=command):
                result = self.setter(command)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.marker.read_text().splitlines()[0], str(self.venv / 'python3'))
                self.marker.unlink()

    def test_all_setters_explain_missing_or_unusable_ansible_interpreters(self):
        fallback = self.venv / 'python3'
        for state in ('missing', 'cannot import ansible'):
            if state == 'missing':
                fallback.unlink()
            else:
                fallback.write_text('#!/bin/sh\nexit 1\n')
                fallback.chmod(0o700)
            for command in ('cmd_signing_key', 'cmd_ssh_auth_keys', 'cmd_acli_token', 'cmd_gh_review_token', 'cmd_drive_token'):
                with self.subTest(command=command, state=state):
                    result = self.setter(command)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn('no Python interpreter can import ansible', result.stderr)
                    self.assertIn(str(fallback), result.stderr)
                    self.assertIn('make bootstrap', result.stderr)
                    self.assertFalse(self.marker.exists())


if __name__ == '__main__':
    unittest.main()
