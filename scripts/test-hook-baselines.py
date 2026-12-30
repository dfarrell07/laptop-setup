#!/usr/bin/env python3
"""Exercise staged baseline validation with real isolated Git indexes."""
import hashlib
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
# A provisioned host sets a global core.hooksPath; keep fixture commits independent of it.
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')


class BaselineTests(unittest.TestCase):
    def test_pre_commit_propagates_scanner_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            (repo / 'scripts').mkdir()
            shutil.copy2(ROOT / 'scripts/gpg-policy.sh', repo / 'scripts')
            (repo / 'change.txt').write_text('fixture\n')
            subprocess.run(['git', 'add', 'change.txt'], cwd=repo, check=True)
            scanner = repo / 'gitleaks'
            scanner.write_text('#!/bin/sh\necho "$@" > scan\nexit "$RESULT"\n')
            scanner.chmod(0o755)
            for code in (0, 1, 2):
                with self.subTest(code=code):
                    log = repo / 'scan'
                    log.unlink(missing_ok=True)
                    env = dict(os.environ, PATH=directory + os.pathsep + os.environ['PATH'], RESULT=str(code))
                    result = subprocess.run(['bash', str(ROOT / '.githooks/pre-commit')], cwd=repo,
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, int(code != 0), result.stderr)
                    self.assertEqual(log.read_text().split()[:4], ['git', '--pre-commit', '--staged', '--redact'])

    def test_index_hashes_atomic_updates_and_mode_only_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            source = repo / 'Makefile'
            baseline = repo / 'Makefile.sha256'
            def write(content):
                source.write_bytes(content)
                baseline.write_text(hashlib.sha256(content).hexdigest() + '  Makefile\n')
            write(b'original\n')
            subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@ci.invalid',
                            '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Fixture'], check=True)
            hook = (ROOT / '.githooks/pre-commit').read_text()
            function = hook[hook.index('check_modified_and_hash_baseline()'):hook.index('# Guard scripts')]
            def check(accepted, path=None):
                result = subprocess.run(['/bin/bash', '-c', 'failed=0\n' + function +
                                         '\ncheck_modified_and_hash_baseline Makefile Makefile.sha256 Makefile critical\nexit "$failed"'],
                                        cwd=repo, env=dict(os.environ, PATH=path or os.environ['PATH']),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0 if accepted else 1, result.stderr)
                if accepted:
                    self.assertNotIn('WARN:', result.stderr)
            write(b'updated\n')
            subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
            source.write_bytes(b'unstaged unrelated content\n')
            check(True)  # The staged pair, not the worktree, is authoritative.
            if shutil.which('shasum'):  # perl-Digest-SHA is not in a default Fedora install
                portable = repo / 'tools'
                portable.mkdir()
                for tool in ['git', 'shasum']:
                    (portable / tool).symlink_to(shutil.which(tool))
                check(True, str(portable))  # Native macOS checksum tool, with no GNU sha256sum.
            baseline.write_text('0' * 64 + '  Makefile\n')
            subprocess.run(['git', '-C', str(repo), 'add', 'Makefile.sha256'], check=True)
            check(False)
            subprocess.run(['git', '-C', str(repo), 'reset', '--hard', '-q', 'HEAD'], check=True)
            source.write_bytes(b'mismatch\n')
            subprocess.run(['git', '-C', str(repo), 'add', 'Makefile'], check=True)
            check(False)
            subprocess.run(['git', '-C', str(repo), 'reset', '--hard', '-q', 'HEAD'], check=True)
            subprocess.run(['git', '-C', str(repo), 'update-index', '--chmod=+x', 'Makefile'], check=True)
            check(True)
            baseline.write_text('malformed baseline\n')
            subprocess.run(['git', '-C', str(repo), 'add', 'Makefile.sha256'], check=True)
            check(False)


class CanonicalVaultTests(unittest.TestCase):
    def check_blob(self, path, content, accepted):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            vault = repo / path
            vault.parent.mkdir(parents=True)
            vault.write_text(content)
            subprocess.run(['git', 'add', path], cwd=repo, check=True)
            # Check the staged blob, even with a harmless worktree stub over it.
            vault.write_text('vault_placeholder: encrypt-me\n')
            hook = (ROOT / '.githooks/pre-commit').read_text()
            begin = hook.index('# Block unencrypted vault files')
            end = hook.index('# Secret scanning', begin)
            result = subprocess.run(['bash', '-c', 'failed=0\n_repo_root=$1\n' + hook[begin:end] +
                                     '\nexit "$failed"', 'fixture', str(ROOT)], cwd=repo,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0 if accepted else 1, result.stderr)

    def test_old_canonical_path_refuses_ciphertext(self):
        self.check_blob('group_vars/all/vault.yml', '$ANSIBLE_VAULT;1.1;AES256\n616263\n', False)

    def test_new_canonical_path_refuses_ciphertext(self):
        self.check_blob('secrets/vault.yml', '$ANSIBLE_VAULT;1.1;AES256\n616263\n', False)

    def test_both_canonical_paths_accept_only_stubs(self):
        for path in ('group_vars/all/vault.yml', 'secrets/vault.yml'):
            with self.subTest(path=path):
                self.check_blob(path, 'vault_placeholder: encrypt-me\nvault_key: ""\n', True)
                self.check_blob(path, 'vault_placeholder: encrypt-me\nvault_key: secret\n', False)

    def test_other_vault_paths_still_accept_ciphertext(self):
        self.check_blob('other/vault.yml', '$ANSIBLE_VAULT;1.1;AES256\n616263\n', True)


if __name__ == '__main__':
    unittest.main()
