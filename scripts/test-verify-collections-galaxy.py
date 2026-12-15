#!/usr/bin/env python3
"""Behaviour of scripts/verify-collections-galaxy.sh: match, mismatch, empty and malformed answers, missing tarballs
and the retry budget. A curl shim answers from local fixtures and a sleep shim records the backoff, so no request
leaves the machine and no test waits."""
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts/verify-collections-galaxy.sh'
API = 'https://galaxy.ansible.com/api/v3/plugin/ansible/content/published/collections/index'


class VerifyCollectionsGalaxyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = self.home / 'checkout'
        (self.repo / 'scripts').mkdir(parents=True)
        shutil.copy(SCRIPT, self.repo / 'scripts' / SCRIPT.name)
        self.dist = self.repo / 'collections-dist'
        self.dist.mkdir()
        self.state = self.home / 'state'
        self.state.mkdir()
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        state = shlex.quote(str(self.state))
        # Answers by URL: <ns>-<name>-<ver>.fails makes the first N tries fail (curl's timeout status), then
        # <ns>-<name>-<ver>.json is the body; with no body the request fails as an HTTP error would under -f.
        self.tool('curl', f'''S={state}
for a; do url=$a; done
printf '%s\\n' "$*" >> "$S/curl-calls"
key=$(printf '%s' "$url" | sed 's|.*/collections/index/||; s|/versions/|/|; s|/$||; s|/|-|g')
n=$(cat "$S/$key.count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$S/$key.count"
[ "$n" -gt "$(cat "$S/$key.fails" 2>/dev/null || echo 0)" ] || exit 28
[ -f "$S/$key.json" ] || exit 22
cat "$S/$key.json"''')
        self.tool('sleep', f'printf "%s\\n" "$*" >> {state}/sleeps')
        self.env = dict(os.environ, HOME=str(self.home), PATH=f'{self.bin}:{os.environ["PATH"]}')
        self.sums = []

    def tool(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o700)

    def collection(self, file, answer='match', fails=0, tarball=True, star=False):
        """One SHA256SUMS entry; answer is what Galaxy reports: 'match', 'other', 'empty-hash', 'empty-body',
        'malformed' or None (no answer at all)."""
        content = f'fixture {file}\n'.encode()
        digest = hashlib.sha256(content).hexdigest()
        if tarball:
            (self.dist / file).write_bytes(content)
        self.sums.append(f'{digest} {"*" if star else " "}{file}\n')
        key = file.removesuffix('.tar.gz')
        bodies = {'match': json.dumps({'artifact': {'sha256': digest}}),
                  'other': json.dumps({'artifact': {'sha256': hashlib.sha256(b'tampered').hexdigest()}}),
                  'empty-hash': json.dumps({'artifact': {'sha256': ''}}),
                  'empty-body': '', 'malformed': '{"artifact": '}
        if answer is not None:
            (self.state / f'{key}.json').write_text(bodies[answer])
        if fails:
            (self.state / f'{key}.fails').write_text(f'{fails}\n')

    def run_script(self):
        (self.dist / 'SHA256SUMS').write_text(''.join(self.sums))
        return subprocess.run(['bash', str(self.repo / 'scripts' / SCRIPT.name)], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def calls(self, name):
        path = self.state / name
        return path.read_text().splitlines() if path.exists() else []

    def test_matching_hashes_pass_and_query_the_exact_version_url(self):
        self.collection('community-general-9.5.0.tar.gz')
        self.collection('ansible-posix-1.6.2.tar.gz', star=True)  # sha256sum -b writes "*name"
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('✓ community-general-9.5.0.tar.gz matches Galaxy API hash', result.stdout)
        self.assertIn('✓ ansible-posix-1.6.2.tar.gz matches Galaxy API hash', result.stdout)
        urls = [call.split()[-1] for call in self.calls('curl-calls')]
        self.assertEqual(urls, [f'{API}/community/general/versions/9.5.0/', f'{API}/ansible/posix/versions/1.6.2/'])
        self.assertTrue(all(call.startswith('-sf ') for call in self.calls('curl-calls')))
        self.assertEqual(self.calls('sleeps'), [])

    def test_a_mismatch_fails_even_when_other_collections_match(self):
        self.collection('community-general-9.5.0.tar.gz', answer='other')
        self.collection('ansible-posix-1.6.2.tar.gz')
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn('community-general-9.5.0.tar.gz — MISMATCH (possible supply chain tampering)', result.stderr)
        self.assertIn('✓ ansible-posix-1.6.2.tar.gz matches', result.stdout)
        self.assertIn('Collection Galaxy API verification failed', result.stderr)

    def test_an_empty_artifact_hash_fails_without_retrying(self):
        self.collection('community-general-9.5.0.tar.gz', answer='empty-hash')
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Galaxy API hash is empty', result.stderr)
        self.assertEqual(len(self.calls('curl-calls')), 1)
        self.assertNotIn('✓', result.stdout)

    def test_empty_malformed_and_failed_answers_exhaust_four_tries_with_backoff(self):
        for answer in ('empty-body', 'malformed', None):
            with self.subTest(answer=answer):
                for path in self.state.iterdir():
                    path.unlink()
                self.sums = []
                self.collection('community-general-9.5.0.tar.gz', answer=answer)
                result = self.run_script()
                self.assertEqual(result.returncode, 1)
                self.assertIn('community-general-9.5.0.tar.gz — failed to fetch/parse Galaxy API hash after 4 attempts',
                              result.stderr)
                self.assertEqual(len(self.calls('curl-calls')), 4)
                self.assertEqual(self.calls('sleeps'), ['1', '2', '4'])
                self.assertNotIn('✓', result.stdout)

    def test_transient_failures_recover_within_the_retry_budget(self):
        self.collection('community-general-9.5.0.tar.gz', fails=3)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('✓ community-general-9.5.0.tar.gz matches', result.stdout)
        self.assertEqual(len(self.calls('curl-calls')), 4)
        self.assertEqual(self.calls('sleeps'), ['1', '2', '4'])

    def test_a_listed_but_missing_tarball_fails_without_a_request(self):
        self.collection('community-general-9.5.0.tar.gz', tarball=False)
        self.collection('ansible-posix-1.6.2.tar.gz')
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn('community-general-9.5.0.tar.gz — listed in SHA256SUMS but tarball is missing', result.stderr)
        self.assertEqual([call.split()[-1] for call in self.calls('curl-calls')],
                         [f'{API}/ansible/posix/versions/1.6.2/'])

    def test_an_unrecognised_name_fails(self):
        self.collection('not-a-collection.zip')
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn('not-a-collection.zip — unrecognized name in SHA256SUMS', result.stderr)
        self.assertIn('no collections listed in SHA256SUMS', result.stderr)
        self.assertEqual(self.calls('curl-calls'), [])

    def test_trailing_newline_omitted_still_verified_and_traversal_names_rejected(self):
        self.collection('community-general-9.5.0.tar.gz')
        (self.dist / 'SHA256SUMS').write_text(''.join(self.sums).rstrip('\n'))
        result = subprocess.run(['bash', str(self.repo / 'scripts' / SCRIPT.name)], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('✓ community-general-9.5.0.tar.gz matches Galaxy API hash', result.stdout)
        # Path-traversal / slash characters in namespace or name are rejected
        (self.dist / 'SHA256SUMS').write_text('0' * 64 + '  ../evil-general-1.0.0.tar.gz\n')
        result = subprocess.run(['bash', str(self.repo / 'scripts' / SCRIPT.name)], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertIn('unrecognized name in SHA256SUMS', result.stderr)

    def test_an_empty_or_missing_sums_file_fails(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn('no collections listed in SHA256SUMS', result.stderr)
        (self.dist / 'SHA256SUMS').unlink()
        result = subprocess.run(['bash', str(self.repo / 'scripts' / SCRIPT.name)], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertIn('collections-dist/SHA256SUMS not found', result.stderr)
        self.assertEqual(self.calls('curl-calls'), [])


if __name__ == '__main__':
    unittest.main()
