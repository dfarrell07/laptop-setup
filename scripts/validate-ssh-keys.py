#!/usr/bin/env python3
"""Decode compatible authorized_keys entries without writing keys to disk.

--any accepts an existing file with at least one usable key. --all validates an
exclusive replacement: every non-comment entry must be a compatible public key.
Only plain Ed25519/FIDO2 keys without expiry-time/from restrictions count.
OpenSSH checks the complete blob; its decoded type must also match the text type.
"""
import base64
import binascii
import re
import shlex
import struct
import subprocess
import sys

TYPES = {'ssh-ed25519', 'sk-ssh-ed25519@openssh.com'}
# Conservatively reject even future expirations or matching source restrictions.
# A CA authorizes certificates, but is not itself a directly usable login key.
RESTRICTED = re.compile(r'(?:^|,)(?:(?:expiry-time|from)=|cert-authority(?:,|$))', re.I)


def usable(line, options):
    try:
        words = shlex.split(line, comments=False)
        # authorized_keys has at most one options field before the key type.
        index = 0 if words[0] in TYPES else 1
        if index and (not options or RESTRICTED.search(words[0])):
            return False
        kind, encoded = words[index:index + 2]
        if kind not in TYPES:
            return False
        blob = base64.b64decode(encoded, validate=True)
        size = struct.unpack('>I', blob[:4])[0]
        if blob[4:4 + size].decode('ascii') != kind:
            return False
        parsed = subprocess.run(['/usr/bin/ssh-keygen', '-lf', '-'],
                                input=kind + ' ' + encoded + '\n', text=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return parsed.returncode == 0
    except (ValueError, IndexError, binascii.Error, struct.error, UnicodeError, OSError):
        return False


def main():
    if sys.argv[1:] not in (['--any'], ['--all']):
        return 2
    existing = sys.argv[1] == '--any'
    entries = [line.strip() for line in sys.stdin if line.strip() and not line.lstrip().startswith('#')]
    results = [usable(line, options=existing) for line in entries]
    return 0 if results and (any(results) if existing else all(results)) else 1


if __name__ == '__main__':
    sys.exit(main())
