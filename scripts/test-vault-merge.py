#!/usr/bin/env python3
"""Merge fragments into throwaway encrypted vaults, with a counted fake password helper."""
import base64
import hashlib
import importlib.util
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
fixture_vault = runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault']
VAULT_BIN = ROOT / '.venv/bin/ansible-vault'
PRIVATE = '-----BEGIN OPENSSH PRIVATE KEY-----\nZmFrZS1wcml2YXRlLWtleQ==\n-----END OPENSSH PRIVATE KEY-----\n'
PUBLIC = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBCxoUP3b/pRDPvc1RSoV0DvF3gmYBbPjJQIuRwtQu2a primary-yubikey'
PUB_BLOB = PUBLIC.split()[1]
PUBLIC2 = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPtmA8LWKRZuqwEICXGN6sUvqBsRE1Lrru9ZIt5d9+aR backup-yubikey'
SCALARS = {
    'vault_notes_transcrypt_password': 'notes-private: # quote\' " \\ value',
    'vault_drive_oauth_client_id': 'oauth-client-private-id',
    'vault_drive_oauth_client_secret': 'oauth-client-private-secret',
    'vault_codex_api_key': 'codex-private-api-key',
}
REGISTRY = {'registry': 'registry.example.test:5000', 'username': 'private-user@work|account',
            'token': 'private-token_123~=+/-'}


@unittest.skipUnless(VAULT_BIN.exists(), 'no dev venv (make bootstrap)')
class VaultMerge(unittest.TestCase):
    VAULT = 'group_vars/all/vault.yml'

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / 'scripts').mkdir()
        for name in ('vault-merge.py', 'vault-set-signing-key.py', 'validate-ssh-keys.py'):
            shutil.copy(ROOT / 'scripts' / name, self.dir / 'scripts' / name)
        self.password_helper = self.dir / 'scripts/vault-pass.sh'
        self.password_helper.write_text('#!/bin/sh\necho touch >> touches\necho test-password\n')
        self.password_helper.chmod(0o700)
        self.env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(self.password_helper),
                        PYTHONDONTWRITEBYTECODE='1')
        self.vault = fixture_vault(self.dir, self.VAULT)
        self.fragment = self.dir / 'fragment.yml'
        self.secret_values = [PRIVATE, 'ZmFrZS1wcml2YXRlLWtleQ==', REGISTRY['username'], REGISTRY['token'],
                              *SCALARS.values(), 'untouched-private-value']
        self.set_vault({'vault_untouched': 'untouched-private-value',
                        **{key: '' for key in SCALARS}, 'vault_rh_git_key': '',
                        'vault_ssh_auth_key_pub': '', 'vault_registry_tokens': []})

    def set_vault(self, values=None, text=None):
        self.vault.write_text(text if text is not None else yaml.safe_dump(values, sort_keys=False))
        subprocess.run([str(VAULT_BIN), 'encrypt', str(self.vault)], cwd=self.dir, env=self.env,
                       check=True, capture_output=True, timeout=60)

    def run_script(self, values=None, *flags, raw=None, path=None):
        if values is not None or raw is not None:
            self.fragment.write_text(raw if raw is not None else yaml.safe_dump(values, sort_keys=False))
            self.fragment.chmod(0o600)
        before_fragment = self.fragment.read_bytes()
        fragment_mode = self.fragment.stat().st_mode
        (self.dir / 'touches').write_text('')
        result = subprocess.run([sys.executable, '-I', str(self.dir / 'scripts/vault-merge.py'),
                                 str(path or self.fragment), str(self.vault), *flags],
                                cwd=self.dir, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stdout, '')
        self.assertNotIn('Traceback', result.stderr)
        for secret in self.secret_values:
            self.assertNotIn(secret, result.stdout + result.stderr, 'a private value leaked')
        self.assertEqual(self.fragment.read_bytes(), before_fragment)
        self.assertEqual(self.fragment.stat().st_mode, fragment_mode)
        return result

    def assert_touches(self, count):
        self.assertEqual((self.dir / 'touches').read_text().splitlines(), ['touch'] * count)

    def decrypted_text(self):
        return subprocess.run([str(VAULT_BIN), 'view', str(self.vault)], cwd=self.dir, env=self.env,
                              check=True, capture_output=True, text=True, timeout=60).stdout

    def decrypted(self):
        return yaml.safe_load(self.decrypted_text())

    def test_adds_empty_and_missing_keys_with_safe_yaml_and_one_touch(self):
        # Both empty entries and an absent entry must be filled; unrelated text survives.
        self.set_vault(text='''# keep this comment
vault_untouched: untouched-private-value
vault_notes_transcrypt_password: ''
vault_registry_tokens: []
vault_ssh_auth_key_pub: ''
vault_rh_git_key: ''
''')
        values = {**SCALARS, 'vault_rh_git_key': PRIVATE + '\n\n',
                  'vault_registry_tokens': [REGISTRY], 'vault_ssh_auth_key_pub': PUBLIC + '\n' + PUBLIC2}
        result = self.run_script(values, '--add-auth-keys')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_touches(1)
        expected = dict(values, vault_rh_git_key=PRIVATE)
        actual = self.decrypted()
        for key, value in expected.items():
            self.assertEqual(actual[key], value)
            self.assertIn(f'{key}: added', result.stderr)
        self.assertEqual(actual['vault_untouched'], 'untouched-private-value')
        text = self.decrypted_text()
        self.assertIn('# keep this comment', text)
        self.assertIn('vault_rh_git_key: |\n', text)
        self.assertIn('vault_ssh_auth_key_pub: |', text)
        self.assertEqual(self.vault.stat().st_mode & 0o777, 0o600)

    def test_unchanged_is_exit_three_and_byte_identical(self):
        values = {**SCALARS, 'vault_rh_git_key': PRIVATE, 'vault_registry_tokens': [REGISTRY],
                  'vault_ssh_auth_key_pub': PUBLIC}
        self.set_vault(values)
        before = self.vault.read_bytes()
        result = self.run_script(values)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assert_touches(1)
        self.assertEqual(self.vault.read_bytes(), before)
        for key in values:
            self.assertIn(f'{key}: unchanged', result.stderr)

    def test_private_key_newlines_and_pem_blocks(self):
        for private in (PRIVATE, PRIVATE.replace('OPENSSH', 'RSA'), PRIVATE.replace('OPENSSH ', '')):
            with self.subTest(format=private.splitlines()[0]):
                incoming = private.replace('\n', '\r\n') + '\r\n\r\n'
                expected = private  # CRLF normalised: ssh-keygen refuses an OpenSSH key with CR
                self.secret_values.extend([incoming, expected])
                self.set_vault({'vault_rh_git_key': ''})
                result = self.run_script({'vault_rh_git_key': incoming})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.decrypted()['vault_rh_git_key'], expected)

    def test_keeps_conflicts_until_forced(self):
        for key, value in {**SCALARS, 'vault_rh_git_key': PRIVATE}.items():
            with self.subTest(key=key):
                self.set_vault({key: 'existing-private-value'})
                self.secret_values.append('existing-private-value')
                before = self.vault.read_bytes()
                result = self.run_script({key: value})
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn(f'{key}: kept existing (use FORCE=1 to replace)', result.stderr)
                self.assertEqual(self.vault.read_bytes(), before)
                result = self.run_script({key: value}, '--force')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'{key}: replaced', result.stderr)
                self.assertEqual(self.decrypted()[key], value)

    def test_registry_merge_append_keep_replace_and_repeat(self):
        old = dict(REGISTRY, token='existing-private-registry-token')
        extra = dict(REGISTRY, registry='other.example.test', token='another-private-registry-token')
        self.secret_values.extend([old['token'], extra['token']])
        self.set_vault({'vault_registry_tokens': [old]})  # safe_dump's indentless sequence, too
        values = {'vault_registry_tokens': [REGISTRY, extra]}
        result = self.run_script(values)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{REGISTRY['registry']}: kept existing", result.stderr)
        self.assertIn(f"{extra['registry']}: added", result.stderr)
        self.assertEqual(self.decrypted()['vault_registry_tokens'], [old, extra])
        result = self.run_script(values, '--force')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{REGISTRY['registry']}: replaced", result.stderr)
        self.assertIn(f"{extra['registry']}: unchanged", result.stderr)
        self.assertEqual(self.decrypted()['vault_registry_tokens'], [REGISTRY, extra])
        before = self.vault.read_bytes()
        self.assertEqual(self.run_script(values).returncode, 3)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_public_union_ignores_comments_even_with_force_and_prints_fingerprints(self):
        self.set_vault({'vault_ssh_auth_key_pub': PUBLIC})
        values = {'vault_ssh_auth_key_pub': PUBLIC.replace('primary-yubikey', 'renamed') + '\n' + PUBLIC2 + '\n' + PUBLIC2}
        result = self.run_script(values, '--force', '--add-auth-keys')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.decrypted()['vault_ssh_auth_key_pub'].splitlines(), [PUBLIC, PUBLIC2])
        fingerprint = base64.b64encode(hashlib.sha256(base64.b64decode(PUBLIC2.split()[1])).digest()).decode().rstrip('=')
        self.assertIn(f'ssh-ed25519 SHA256:{fingerprint} backup-yubikey', result.stderr)
        self.assertNotIn('primary-yubikey', result.stderr)
        self.assertNotIn('renamed', result.stderr)
        self.assertNotIn(PUB_BLOB, result.stderr)
        self.assertNotIn(PUBLIC2.split()[1], result.stderr)
        before = self.vault.read_bytes()
        self.assertEqual(self.run_script(values).returncode, 3)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_new_authorized_keys_need_an_explicit_opt_in(self):
        # They become authorized_keys lines: a fragment alone must never grant SSH access.
        self.set_vault({'vault_ssh_auth_key_pub': PUBLIC})
        before = self.vault.read_bytes()
        result = self.run_script({'vault_ssh_auth_key_pub': PUBLIC2})
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)
        self.assertIn('ADD_AUTH_KEYS=1', result.stderr)
        fingerprint = base64.b64encode(hashlib.sha256(base64.b64decode(PUBLIC2.split()[1])).digest()).decode().rstrip('=')
        self.assertIn(f'ssh-ed25519 SHA256:{fingerprint} backup-yubikey', result.stderr)

    def test_rejects_nested_repeats_and_merge_keys(self):
        before = self.vault.read_bytes()
        self.secret_values.extend(['first-private-token', 'second-private-token'])
        for raw in ('vault_registry_tokens:\n- registry: registry.example.test\n  username: u\n'
                    '  token: first-private-token\n  token: second-private-token\n',
                    'base: &b {vault_codex_api_key: first-private-token}\n<<: *b\n'):
            with self.subTest(raw=raw[:20]):
                result = self.run_script(raw=raw)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.vault.read_bytes(), before)

    def test_rejects_a_repeated_key(self):
        before = self.vault.read_bytes()
        raw = "vault_codex_api_key: first-private-value\nvault_codex_api_key: second-private-value\n"
        self.secret_values.extend(['first-private-value', 'second-private-value'])
        result = self.run_script(raw=raw)
        self.assertEqual(result.returncode, 1)
        self.assertIn('repeats a key', result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_existing_comment_lines_in_auth_pubs_do_not_block_a_merge(self):
        self.set_vault({'vault_ssh_auth_key_pub': '# primary\n  ' + PUBLIC + '\n'})
        result = self.run_script({'vault_ssh_auth_key_pub': PUBLIC2}, '--add-auth-keys')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(PUBLIC2, self.decrypted()['vault_ssh_auth_key_pub'])

    def test_dry_run_checks_plan_without_writing(self):
        before = self.vault.read_bytes()
        result = self.run_script(SCALARS, '--dry-run')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_touches(1)
        self.assertEqual(self.vault.read_bytes(), before)
        self.assertIn('vault_codex_api_key: added', result.stderr)
        self.set_vault(SCALARS)
        before = self.vault.read_bytes()
        self.assertEqual(self.run_script(SCALARS, '--dry-run').returncode, 3)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_short_blob_is_rejected(self):
        result = self.run_script({'vault_ssh_auth_key_pub': 'ssh-ed25519 YWJj sample'}, '--add-auth-keys')
        self.assertEqual(result.returncode, 1)
        self.assert_touches(0)

    def test_rejects_invalid_fragments_before_touching_vault(self):
        cases = [
            {'unknown_key': 'unknown-private-value'},
            {'vault_rh_git_key': 'invalid-private-key'},
            {'vault_rh_git_key': PRIVATE.replace('END OPENSSH', 'END RSA')},
            {'vault_registry_tokens': [dict(REGISTRY, registry='https://bad.example.test')]},
            {'vault_registry_tokens': [REGISTRY, REGISTRY]},
            {'vault_registry_tokens': []},
            {'vault_registry_tokens': [dict(REGISTRY, extra='unexpected-private-value')]},
            {'vault_registry_tokens': [dict(REGISTRY, username='bad private username')]},
            {'vault_registry_tokens': [dict(REGISTRY, token='short')]},
            {'vault_ssh_auth_key_pub': 'not-a-public-key'},
            {'vault_ssh_auth_key_pub': 'ssh-ed25519 A invalid-base64-length'},
            {'vault_ssh_auth_key_pub': ''},
            {'vault_codex_api_key': ''},
            {'vault_codex_api_key': True},
            {'vault_codex_api_key': 'x' * 4097},
            {'vault_codex_api_key': 'private\x00value'},
            {'vault_codex_api_key': 'private\x85value'},
            ['non-mapping-private-value'],
            None,
            # Ansible templates a string starting with a #jinja2: header with its own delimiters: code execution
            {'vault_rh_git_key': "#jinja2:variable_start_string:'<<', variable_end_string:'>>'\n<< 42 >>\n" + PRIVATE},
            {'vault_rh_git_key': PRIVATE + 'trailing private text\n'},
            {'vault_rh_git_key': PRIVATE + PRIVATE},
            {'vault_codex_api_key': '#jinja2:x:y'},
            {'vault_notes_transcrypt_password': ' #jinja2:x:y'},
            {'vault_ssh_auth_key_pub': 'ssh-rsa ' + base64.b64encode(b'rsa-key-material').decode() + ' old-rsa'},
            # a second authorized key hidden behind a line break that splitlines (vars.yml) honours
            {'vault_ssh_auth_key_pub': PUBLIC + '\u2028' + PUBLIC2},
            {'vault_ssh_auth_key_pub': PUBLIC + '\x85' + PUBLIC2},
            {'vault_rh_git_key': PRIVATE.replace('\n', '\r', 1)},
            {'vault_rh_git_key': PRIVATE.replace('-----\n', '-----\nProc-Type: 4\u2028x\n', 1)},
        ]
        # Test each marker in every scalar and in each nested registry string and public-key comment.
        for marker in ('{{', '{%', '{#'):
            cases.extend({key: value + marker} for key, value in SCALARS.items())
            cases.extend({'vault_registry_tokens': [dict(REGISTRY, **{field: REGISTRY[field] + marker})]}
                         for field in REGISTRY)
            cases.extend([{'vault_ssh_auth_key_pub': PUBLIC + marker},
                          {'vault_rh_git_key': PRIVATE + marker}])
        before = self.vault.read_bytes()
        for values in cases:
            with self.subTest(case=cases.index(values)):
                # Registry hostnames/public comments are intentionally shown only for valid fragments.
                def remember(value):
                    if isinstance(value, str) and value:
                        self.secret_values.append(value)
                    elif isinstance(value, dict):
                        for item in value.values():
                            remember(item)
                    elif isinstance(value, list):
                        for item in value:
                            remember(item)
                saved = self.secret_values[:]
                remember(values)
                result = self.run_script(raw=yaml.safe_dump(values))
                self.secret_values = saved
                self.assertEqual(result.returncode, 1)
                self.assert_touches(0)
                self.assertEqual(self.vault.read_bytes(), before)
                if isinstance(values, dict) and next(iter(values)) == 'unknown_key':
                    # never echo an unknown key: a value pasted in key position would be printed
                    self.assertNotIn('unknown_key', result.stderr)
                    self.assertIn('not an allowed vault key', result.stderr)
                elif isinstance(values, dict):
                    self.assertIn(next(iter(values)), result.stderr)

    def test_rejects_yaml_parse_errors_without_echoing_source(self):
        before = self.vault.read_bytes()
        result = self.run_script(raw='vault_codex_api_key: [codex-private-api-key')
        self.assertEqual(result.returncode, 1)
        self.assert_touches(0)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_rejects_unsafe_files(self):
        self.fragment.write_text(yaml.safe_dump(SCALARS))
        self.fragment.chmod(0o640)
        before = self.vault.read_bytes()
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assert_touches(0)
        self.fragment.chmod(0o600)
        link = self.dir / 'fragment-link.yml'
        link.symlink_to(self.fragment)
        for path in (link, self.dir, self.dir / 'missing'):
            result = self.run_script(path=path)
            self.assertEqual(result.returncode, 1)
            self.assert_touches(0)
        fifo = self.dir / 'fifo'
        os.mkfifo(fifo, 0o600)
        self.assertEqual(self.run_script(path=fifo).returncode, 1)
        self.assertEqual(self.vault.read_bytes(), before)

    def test_rejects_wrong_owner_before_opening_fragment(self):
        spec = importlib.util.spec_from_file_location('vault_merge', ROOT / 'scripts/vault-merge.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.fragment.write_text(yaml.safe_dump(SCALARS))
        self.fragment.chmod(0o600)
        with mock.patch.object(module.os, 'getuid', return_value=os.getuid() + 1), \
                mock.patch.object(module.os, 'open') as opened, \
                mock.patch.object(module, 'die', side_effect=RuntimeError('rejected')):
            with self.assertRaisesRegex(RuntimeError, 'rejected'):
                module.read_fragment(self.fragment)
            opened.assert_not_called()

    def test_encrypt_or_replace_failure_never_changes_vault(self):
        # Inject errors only in the throwaway helper, after validation has succeeded.
        helper = self.dir / 'scripts/vault-set-signing-key.py'
        original = helper.read_text()
        for expression in ('vault_lib.encrypt(updated.encode())', 'os.replace(tmp, vault)'):
            with self.subTest(stage=expression):
                helper.write_text(original.replace(expression, '(_ for _ in ()).throw(RuntimeError("private-error"))'))
                before = self.vault.read_bytes()
                result = self.run_script(SCALARS)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn('private-error', result.stderr)
                self.assert_touches(1)
                self.assertEqual(self.vault.read_bytes(), before)
                self.assertEqual(list(self.vault.parent.glob('.vault-set.*')), [])

    @unittest.skipIf(os.getuid() == 0, 'make target deliberately refuses root')
    def test_make_guards_arguments_and_no_change_exit(self):
        shutil.copy(ROOT / 'Makefile', self.dir / 'Makefile')
        shared = self.dir / 'scripts/vault-shared.sh'
        # Stand-in for the helper: `active` answers from TEST_SHARED_ACTIVE, `merge` records its arguments and FORCE,
        # `with-fragment FILE cmd...` runs cmd with @FRAGMENT@ replaced by FILE (as the real one does for a plain file)
        shared.write_text('''#!/bin/sh
case "$1" in
active) [ "$TEST_SHARED_ACTIVE" = 1 ] && exit 0; exit 3 ;;
merge) { echo "FORCE=${FORCE-unset}"; shift; for a in "$@"; do echo "$a"; done; } > "$TEST_MERGE_LOG"; exit 0 ;;
with-fragment)
  frag=$2; shift 2; n=$#
  while [ "$n" -gt 0 ]; do a=$1; shift; [ "$a" = @FRAGMENT@ ] && a=$frag; set -- "$@" "$a"; n=$((n - 1)); done
  exec "$@" ;;
esac
exit 3
''')
        shared.chmod(0o700)
        # Pick the same dev interpreter as the direct tests; do not invoke any host password helper.
        (self.dir / 'bin').mkdir()
        python = self.dir / 'bin/python3'
        python.write_text('#!/bin/sh\nexec "$TEST_PYTHON" "$@"\n')
        python.chmod(0o700)
        # The Makefile puts Homebrew first on PATH on macOS, where its python3 has no ansible: the recipe then falls
        # back to .venv/bin/python3 in this copy, so that is the same shim
        (self.dir / '.venv/bin').mkdir(parents=True)
        shutil.copy2(python, self.dir / '.venv/bin/python3')
        self.merge_log = self.dir / 'merge.log'
        env = dict(self.env, PATH=str(self.dir / 'bin') + os.pathsep + os.environ['PATH'],
                   TEST_PYTHON=sys.executable, TEST_MERGE_LOG=str(self.merge_log))
        self.fragment = self.dir / 'fragment with spaces.yml'
        self.fragment.write_text(yaml.safe_dump(SCALARS))
        self.fragment.chmod(0o600)

        def make(*args, shared_active='0'):
            result = subprocess.run(['make', '--no-print-directory', 'vault-merge', *args], cwd=self.dir,
                                    env=dict(env, TEST_SHARED_ACTIVE=shared_active),
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.stdout, '')
            for secret in self.secret_values:
                self.assertNotIn(secret, result.stdout + result.stderr)
            return result

        result = make()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('FILE=<path', result.stderr)
        before = self.vault.read_bytes()
        # shared vault active: the helper's `merge` gets the file and the flags, and FORCE does not leak into its environment
        result = make(f'FILE={self.fragment}', 'FORCE=1', 'DRY_RUN=1', shared_active='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.merge_log.read_text().split('\n')[:-1],
                         ['FORCE=unset', str(self.fragment), '--force', '--dry-run'])
        self.assertEqual(self.vault.read_bytes(), before)
        result = make(f'FILE={self.fragment}', 'DRY_RUN=1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.vault.read_bytes(), before)
        self.assertEqual(make(f'FILE={self.fragment}').returncode, 0)
        self.assertEqual(make(f'FILE={self.fragment}').returncode, 0)  # helper's exit 3 is success for make
        self.set_vault({key: 'existing-private-value' for key in SCALARS})
        result = make(f'FILE={self.fragment}', 'FORCE=1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.decrypted(), SCALARS)

    def test_bad_vault_or_password_leaves_ciphertext_untouched(self):
        for text in ('vault_codex_api_key: &shared old\nvault_other: *shared\n',
                     '"vault_codex_api_key": old\n', 'vault_other: old\n...\n', '[a, b]\n',
                     'vault_other: [invalid\n'):
            self.set_vault(text=text)
            before = self.vault.read_bytes()
            for flags in (('--force',), ('--force', '--dry-run')):
                result = self.run_script(SCALARS, *flags)
                self.assertEqual(result.returncode, 1)
                self.assert_touches(1)
                self.assertEqual(self.vault.read_bytes(), before)
        self.set_vault(SCALARS)
        before = self.vault.read_bytes()
        self.password_helper.write_text('#!/bin/sh\necho wrong-password\n')
        result = self.run_script(SCALARS)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.vault.read_bytes(), before)


class VaultMergeSecrets(VaultMerge):
    VAULT = 'secrets/vault.yml'


if __name__ == '__main__':
    unittest.main()
