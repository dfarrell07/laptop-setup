#!/usr/bin/env python3
"""Require stubs at both canonical vault paths in every commit read from stdin.

Two batched Git reads and one check per unique blob keep pre-push fast. Commits
where either path is absent are allowed, so stub migration history is valid.
No vault password provider or decryption process is started.
"""
import importlib.util
from pathlib import Path
import subprocess
import sys

spec = importlib.util.spec_from_file_location('vault_stub', Path(__file__).with_name('verify-vault-stub.py'))
stub = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stub)


def git_batch(option, requests):
    return subprocess.run(['git', 'cat-file', option], input=b''.join(r + b'\n' for r in requests),
                          stdout=subprocess.PIPE, check=True).stdout


def main():
    commits = list(dict.fromkeys(line.strip() for line in sys.stdin if line.strip()))
    if not commits:
        return 0
    owners = [(commit, path) for commit in commits
              for path in ('group_vars/all/vault.yml', 'secrets/vault.yml')]
    requests = [(commit + ':' + path).encode('ascii') for commit, path in owners]
    metadata = git_batch('--batch-check', requests).splitlines()
    if len(metadata) != len(owners):
        raise ValueError('incomplete git metadata')
    blobs = {}
    failed = False
    for (commit, path), row in zip(owners, metadata):
        fields = row.split()
        if fields[-1:] == [b'missing']:
            continue
        oid, kind, size = fields
        if kind != b'blob' or int(size) > stub.MAX_BYTES:
            print(f'ERROR: {path}@{commit[:12]} must be the canonical empty stub', file=sys.stderr)
            failed = True
        else:
            blobs.setdefault(oid, []).append((commit, path))
    stream = git_batch('--batch', list(blobs)) if blobs else b''
    offset = 0
    for oid, owners in blobs.items():
        end = stream.index(b'\n', offset)
        actual_oid, kind, size = stream[offset:end].split()
        if actual_oid != oid or kind != b'blob':
            raise ValueError('unexpected git blob')
        size = int(size)
        content = stream[end + 1:end + 1 + size]
        offset = end + size + 2
        try:
            valid = stub.is_stub(content.decode('utf-8'))
        except UnicodeError:
            valid = False
        if not valid:
            for commit, path in owners:
                print(f'ERROR: {path}@{commit[:12]} must be the canonical empty stub; keep ciphertext local',
                      file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.CalledProcessError):
        print('ERROR: cannot verify canonical vault history', file=sys.stderr)
        sys.exit(1)
