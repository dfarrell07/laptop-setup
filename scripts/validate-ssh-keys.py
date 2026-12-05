#!/usr/bin/env python3
"""Decode compatible authorized_keys entries without writing keys to disk.

--any accepts an existing file with at least one usable key. --all validates an
exclusive replacement: every non-comment entry must be a compatible public key.
Only optionless plain Ed25519/FIDO2 keys count, in either mode.
OpenSSH checks the complete blob; its decoded type must also match the text type.
"""
import base64
import binascii
import struct
import subprocess
import sys

TYPES = {'ssh-ed25519', 'sk-ssh-ed25519@openssh.com'}


def usable(line):
    try:
        # Do not strip or interpret options: any prefix makes this path uncertain.
        # Everything after the blob is an arbitrary comment, not shell syntax.
        kind, encoded = line.split()[:2]
        if kind not in TYPES:
            return False
        blob = base64.b64decode(encoded, validate=True)
        size = struct.unpack('>I', blob[:4])[0]
        if blob[4:4 + size].decode('ascii') != kind:
            return False
        parsed = subprocess.run(['/usr/bin/ssh-keygen', '-lf', '-'],
                                input=line, text=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return parsed.returncode == 0
    except (ValueError, IndexError, binascii.Error, struct.error, UnicodeError, OSError):
        return False


def main():
    if sys.argv[1:] not in (['--any'], ['--all']):
        return 2
    existing = sys.argv[1] == '--any'
    entries = [line for line in sys.stdin if line.strip(' \t\r\n') and not line.lstrip(' \t').startswith('#')]
    results = [usable(line) for line in entries]
    return 0 if results and (any(results) if existing else all(results)) else 1


if __name__ == '__main__':
    sys.exit(main())
