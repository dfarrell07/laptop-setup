#!/usr/bin/env python3
"""Exercise pre-push enforcement without network access or private signing keys."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HOOK = Path(__file__).resolve().parent.parent / ".githooks/pre-push"
GIT = shutil.which("git")
ZERO = "0" * 40


class PrePushTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.env = dict(os.environ)
        self.env.pop("AGENT_START_SESSION", None)
        self.env.update({
            "PATH": str(self.tools) + os.pathsep + os.environ["PATH"],
            "TEST_GITLEAKS_LOG": str(self.root / "scans.log"),
            "TEST_VERIFY_RESULT": "0",
            "TEST_SCAN_RESULT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        })
        # Stub only the signature result; routing and commit inspection use real Git.
        (self.tools / "git").write_text(
            '#!/bin/bash\nif [ "$1" = verify-commit ]; then exit "$TEST_VERIFY_RESULT"; fi\n'
            'exec "' + GIT + '" "$@"\n'
        )
        (self.tools / "gitleaks").write_text(
            '#!/bin/bash\nprintf "%s\\n" "$*" >> "$TEST_GITLEAKS_LOG"\nexit "$TEST_SCAN_RESULT"\n'
        )
        for path in self.tools.iterdir():
            path.chmod(0o755)
        self.git("init", "-q")
        self.git("config", "user.name", "Test Author")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.hooksPath", ".githooks")
        (self.repo / "base.txt").write_text("baseline\n")
        self.git("add", "base.txt")
        self.git("-c", "commit.gpgsign=false", "commit", "-qm", "Baseline")
        helper = self.repo / "scripts/gpg-policy.sh"
        helper.parent.mkdir()
        shutil.copy2(HOOK.parent.parent / "scripts/gpg-policy.sh", helper)
        shutil.copy2(HOOK.parent.parent / "scripts/verify-vault-stub.py", helper.with_name("verify-vault-stub.py"))
        shutil.copy2(HOOK.parent.parent / "scripts/verify-vault-history.py", helper.with_name("verify-vault-history.py"))
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("update-ref", "refs/remotes/origin/main", self.base)

    def git(self, *args):
        return subprocess.check_output([GIT, *args], cwd=self.repo, env=self.env, text=True)

    def commit(self, signoff=True, critical=False, filename=None):
        path = self.repo / (filename or ("scripts/change.sh" if critical else "change.txt"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("a change\n")
        self.git("add", str(path.relative_to(self.repo)))
        args = ["-c", "commit.gpgsign=false", "commit", "-qm", "Test change"]
        if signoff:
            args.append("--signoff")
        self.git(*args)
        return self.git("rev-parse", "HEAD").strip()

    def run_hook(self, updates):
        return subprocess.run(["bash", str(HOOK)], input="\n".join(updates) + "\n",
                              cwd=self.repo, env=self.env, capture_output=True, text=True)

    def update(self, tip, name="topic", remote=ZERO):
        return f"refs/heads/{name} {tip} refs/heads/{name} {remote}"

    def test_a_developer_agent_pushes_only_its_claims_branch(self):
        tip = self.commit()
        self.env["AGENT_START_SESSION"] = "claude-personal-proj-fix-0123456789"
        for name in ("main", "topic", "fix/issue-ffffffffff"):
            result = self.run_hook([self.update(tip, name)])
            self.assertEqual(result.returncode, 1, name)
            self.assertIn("pushes only fix/issue-0123456789", result.stderr)
        for name in ("fix/issue-0123456789", "fix/issue-0123456789-2"):
            result = self.run_hook([self.update(tip, name)])
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_new_branch_requires_signoff(self):
        result = self.run_hook([self.update(self.commit(signoff=False))])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Signed-off-by", result.stderr)

    def test_new_branch_checks_critical_commit_signature(self):
        self.env["TEST_VERIFY_RESULT"] = "1"
        result = self.run_hook([self.update(self.commit(critical=True))])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("valid signature", result.stderr)

    def test_signature_covers_requirements_and_ci_configuration(self):
        self.env["TEST_VERIFY_RESULT"] = "1"
        for filename in (
            ".github/actions/ci-setup/action.yml",
            "roles/repos_dnf/defaults/main.yml",
            ".gitleaks.toml",
            "package-lock.json",
        ):
            with self.subTest(filename=filename):
                self.git("reset", "--hard", self.base)
                result = self.run_hook([self.update(self.commit(filename=filename))])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("valid signature", result.stderr)

    def test_disabled_policy_allows_unsigned_but_preserves_signoff_and_scans(self):
        (self.repo / ".gpg-enforcement").write_text("disabled\n")
        self.env["TEST_VERIFY_RESULT"] = "1"
        tip = self.commit(critical=True)
        result = self.run_hook([self.update(tip)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.env["TEST_SCAN_RESULT"] = "1"
        result = self.run_hook([self.update(tip)])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Secret scanning failed", result.stderr)
        self.env["TEST_SCAN_RESULT"] = "0"
        tip = self.commit(signoff=False)
        result = self.run_hook([self.update(tip)])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Signed-off-by", result.stderr)

    def test_invalid_policy_fails(self):
        (self.repo / ".gpg-enforcement").write_text("not-a-policy\n")
        result = self.run_hook([self.update(self.commit())])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("enabled or disabled", result.stderr)

    def test_vault_template_is_allowed_but_plaintext_values_are_blocked(self):
        # Inline stub: the tracked vault.yml may be encrypted once real secrets are added.
        template = "---\n# placeholder template\nvault_placeholder: encrypt-me\nvault_ssh_auth_key: ''\nvault_registry_tokens: []\n"
        vault = self.repo / "vault.yml"
        for content, accepted in [(template, True),
                                  (template + "other_key: plaintext-value\n", False),
                                  (template.replace("vault_ssh_auth_key: ''", "vault_ssh_auth_key: plaintext-value"), False)]:
            with self.subTest(accepted=accepted):
                vault.write_text(content)
                self.git("add", "vault.yml")
                tip = self.commit()
                result = self.run_hook([self.update(tip)])
                self.assertEqual(result.returncode, 0 if accepted else 1, result.stderr)
                if not accepted:
                    self.assertIn("not encrypted", result.stderr)

    def test_all_vault_suffixes_are_checked_even_when_git_would_quote_the_path(self):
        for path in ('backup-vault.yml', 'café/vault.yml', 'line\nbreak/vault.yml'):
            with self.subTest(path=path):
                self.git('reset', '--hard', self.base)
                result = self.run_hook([self.update(self.commit(filename=path))])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(path + '@', result.stderr)
                self.assertIn('not encrypted', result.stderr)

    def test_vault_check_reads_pushed_commit_not_working_tree(self):
        template = "---\nvault_placeholder: encrypt-me\nvault_key: []\n"
        vault = self.repo / "vault.yml"
        vault.write_text(template + "vault_key2: plaintext-value\n")
        self.git("add", "vault.yml")
        tip = self.commit()
        # The working tree is clean (stub) but the pushed commit holds plaintext.
        vault.write_text(template)
        result = self.run_hook([self.update(tip)])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("not encrypted", result.stderr)
        # An earlier pushed commit with plaintext is also caught.
        self.git("add", "vault.yml")
        tip2 = self.commit(filename="more.txt")
        result = self.run_hook([self.update(tip2)])
        self.assertEqual(result.returncode, 1, result.stderr)
        # Deleting the file is fine.
        self.git("reset", "--hard", self.base)
        vault.write_text(template)
        self.git("add", "vault.yml")
        self.commit()
        self.git("rm", "-q", "vault.yml")
        self.git("-c", "commit.gpgsign=false", "commit", "-qsm", "Remove vault")
        result = self.run_hook([self.update(self.git("rev-parse", "HEAD").strip())])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_large_plaintext_vault_file_is_reported_not_aborted_by_sigpipe(self):
        # head -1 closes the pipe on a blob bigger than the pipe buffer; under pipefail that must not abort the hook silently.
        (self.repo / "vault.yml").write_text("plaintext: value\n" + "x: " + "y" * 80 + "\n" * 1 + ("z: " + "w" * 80 + "\n") * 50000)
        self.git("add", "vault.yml")
        tip = self.commit()
        result = self.run_hook([self.update(tip)])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("not encrypted", result.stderr)

    def test_vault_check_removes_its_temporary_blob_when_interrupted(self):
        # The temporary copy of the committed vault blob must not outlive a hook killed mid-check.
        scratch = self.root / "tmpdir"
        scratch.mkdir()
        self.env["TMPDIR"] = str(scratch)
        killer = self.tools / "ansible-vault"
        killer.write_text('#!/bin/sh\nkill -TERM "$PPID"\nsleep 5\n')
        killer.chmod(0o755)
        (self.repo / "scripts/vault-pass-ci.sh").write_text("#!/bin/sh\nexit 91\n")
        (self.repo / "vault.yml").write_text("$ANSIBLE_VAULT;1.1;AES256\n6162\n")
        self.git("add", "vault.yml")
        tip = self.commit()
        result = self.run_hook([self.update(tip)])
        self.assertEqual(result.returncode, 143, result.stderr)  # killed by TERM: the trap exits 143, never 0
        self.assertEqual(list(scratch.iterdir()), [])

    def test_canonical_vault_ciphertext_in_earlier_commit_is_rejected_without_helper(self):
        from ansible.parsing.vault import VaultLib, VaultSecret
        marker = self.root / 'decrypt-called'
        decrypt = self.tools / 'ansible-vault'
        decrypt.write_text('#!/bin/sh\ntouch ' + str(marker) + '\nexit 0\n')
        decrypt.chmod(0o755)
        (self.repo / 'scripts/vault-pass-ci.sh').write_text('#!/bin/sh\nexit 91\n')
        for path, final in [('secrets/vault.yml', 'restore'),
                            ('group_vars/all/vault.yml', 'delete'),
                            ('group_vars/all/vault.yml', 'migrate')]:
            with self.subTest(path=path, final=final):
                self.git('reset', '--hard', self.base)
                vault = self.repo / path
                vault.parent.mkdir(parents=True, exist_ok=True)
                vault.write_bytes(VaultLib([('default', VaultSecret(b'fixture-password'))]).encrypt(
                    b'vault_test_token: fixture-value\n'))
                self.git('add', path)
                bad = self.commit()
                if final == 'restore':
                    vault.write_text('vault_placeholder: encrypt-me\n')
                    self.git('add', path)
                else:
                    self.git('rm', '-q', path)
                    if final == 'migrate':
                        replacement = self.repo / 'secrets/vault.yml'
                        replacement.parent.mkdir(parents=True, exist_ok=True)
                        replacement.write_text('vault_placeholder: encrypt-me\n')
                        self.git('add', 'secrets/vault.yml')
                tip = self.commit(filename='restored.txt')
                result = self.run_hook([self.update(tip)])
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn(path + '@' + bad[:12], result.stderr)
                self.assertIn('stub', result.stderr)
                self.assertFalse(marker.exists())

    def test_ci_checks_each_pr_commit_with_shared_history_verifier(self):
        import yaml
        workflow = yaml.safe_load((HOOK.parent.parent / '.github/workflows/linting.yml').read_text())
        steps = [step for job in workflow['jobs'].values() for step in job.get('steps', [])]
        step = next(step for step in steps if step.get('name') == 'Vault Encryption Check — Ensure vault files are encrypted')
        self.assertIn('pull_request.base.sha', step['env']['VAULT_HISTORY_BASE'])
        self.assertIn('pull_request.head.sha', step['env']['VAULT_HISTORY_HEAD'])
        # Execute CI's exact range selection and shared verifier; later worktree
        # checks are separate from this history regression.
        run = step['run'].split('          if [ -L secrets ]')[0]
        run = run.split('if [ -L secrets ]')[0] + '\nexit "$failed"\n'
        for path, final in [('secrets/vault.yml', 'restore'),
                            ('group_vars/all/vault.yml', 'delete'),
                            ('group_vars/all/vault.yml', 'migrate')]:
            with self.subTest(path=path, final=final):
                self.git('reset', '--hard', self.base)
                vault = self.repo / path
                vault.parent.mkdir(parents=True, exist_ok=True)
                vault.write_text('$ANSIBLE_VAULT;1.1;AES256\n616263\n')
                self.git('add', path)
                bad = self.commit()
                # A commit that inherits the bad blob must also fail.
                inherited = self.commit(filename='inherits.txt')
                if final == 'restore':
                    vault.write_text('vault_placeholder: encrypt-me\n')
                    self.git('add', path)
                else:
                    self.git('rm', '-q', path)
                    if final == 'migrate':
                        replacement = self.repo / 'secrets/vault.yml'
                        replacement.parent.mkdir(parents=True, exist_ok=True)
                        replacement.write_text('vault_placeholder: encrypt-me\n')
                        self.git('add', 'secrets/vault.yml')
                tip = self.commit(filename='restores.txt')
                env = dict(self.env, VAULT_HISTORY_BASE=self.base, VAULT_HISTORY_HEAD=tip, RUNNER_TEMP=str(self.root))
                result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', run], cwd=self.repo, env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(path + '@' + bad[:12], result.stderr)
                self.assertIn(path + '@' + inherited[:12], result.stderr)
                good = subprocess.run(['python3', '-I', str(self.repo / 'scripts/verify-vault-history.py')],
                                      input=tip + '\n', cwd=self.repo, env=env, capture_output=True, text=True)
                self.assertEqual(good.returncode, 0, good.stderr)

    def test_history_accepts_stub_or_absence_at_both_canonical_paths(self):
        tips = [self.base]
        for path in ('group_vars/all/vault.yml', 'secrets/vault.yml'):
            vault = self.repo / path
            vault.parent.mkdir(parents=True, exist_ok=True)
            vault.write_text('vault_placeholder: encrypt-me\n')
            self.git('add', path)
            tips.append(self.commit(filename=path + '.txt'))
        result = subprocess.run(['python3', '-I', str(self.repo / 'scripts/verify-vault-history.py')],
                                input='\n'.join(tips) + '\n', cwd=self.repo, env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_secret_scanner_failure_blocks_push(self):
        self.env["TEST_SCAN_RESULT"] = "1"
        result = self.run_hook([self.update(self.commit())])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Secret scanning failed", result.stderr)

    def test_checks_every_ref_and_uses_correct_base(self):
        pushed = self.commit(filename="already-pushed.txt")
        tip = self.commit(critical=True)
        result = self.run_hook([self.update(tip), self.update(tip, name="second", remote=pushed)])
        self.assertEqual(result.returncode, 0, result.stderr)
        scans = Path(self.env["TEST_GITLEAKS_LOG"]).read_text().splitlines()
        self.assertEqual(len(scans), 2)
        # A new branch scans from the merge-base; an existing one from its remote tip.
        self.assertIn(self.base + ".." + tip, scans[0])
        self.assertIn(pushed + ".." + tip, scans[1])

    def test_branch_deletion_does_not_inspect_commits(self):
        result = self.run_hook([self.update(ZERO, remote=self.base)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(Path(self.env["TEST_GITLEAKS_LOG"]).exists())


if __name__ == "__main__":
    unittest.main()
