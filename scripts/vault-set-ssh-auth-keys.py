#!/usr/bin/env python3
"""Add this machine's YubiKey SSH public keys to the vault (make vault-ssh-auth-keys).

Reads ~/.ssh/id_ed25519_sk.pub and each ~/.ssh/id_ed25519_sk_backup*.pub (the files make ssh-keys writes, one per
YubiKey, comment yubikey-<serial>), and appends each key the vault's vault_ssh_auth_key_pub lacks as a new line, so
every machine's authorized_keys takes it at its next ssh_authorized_keys apply. Existing lines (and their order: the
first must stay the key of vault_ssh_auth_key) are kept; a key already listed, by its key blob, is skipped. Only
public keys of the types the hardened sshd accepts are handled; nothing is removed (a lost key: make vault-edit,
SECURITY.md § Replacing SSH keys). A vault with no SSH keys yet is left to make vault-init.

Usage: vault-set-ssh-auth-keys.py SSH_DIR VAULT_FILE
Exit 3: the vault already lists every key.
"""
import base64
import binascii
import importlib.util
import re
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location('vault_set_signing_key',
                                               Path(__file__).resolve().parent / 'vault-set-signing-key.py')
_helper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helper)
die, update_vault, PUB_RE = _helper.die, _helper.update_vault, _helper.PUB_RE
KEY = 'vault_ssh_auth_key_pub'
# The key types the hardened sshd accepts (ssh_pubkey_accepted_algorithms in group_vars/all/vars.yml; vault-merge.py)
AUTH_TYPES = ('ssh-ed25519', 'ssh-ed25519-cert-v01@openssh.com', 'sk-ssh-ed25519@openssh.com',
              'sk-ssh-ed25519-cert-v01@openssh.com')
ODD_BREAKS = set(map(chr, (0x0b, 0x0c, 0x1c, 0x1d, 0x1e, 0x85, 0x2028, 0x2029)))


# An authorized_keys line: an optional options field (quoted parts may hold spaces; the grammar of
# roles/ssh/tasks/main.yml), then the key type and its base64 blob
KEY_RE = re.compile(r'(?:(?:[^\s"]|"(?:[^"\\]|\\.)*")+\s+)?((?:ssh|sk|ecdsa)-[A-Za-z0-9@._+-]+)\s+([A-Za-z0-9+/]+={0,2})(?:\s|$)')


def blob(line):
    """The base64 key blob of an authorized_keys line; None for a comment (vars.yml drops those) or no key."""
    if line.lstrip().startswith('#'):
        return None
    m = KEY_RE.match(line.lstrip())
    return m.group(2) if m else None


def check_line(line, name):
    parts = line.split(' ')
    if not PUB_RE.fullmatch(line) or parts[0] not in AUTH_TYPES or not all(c.isprintable() for c in line):
        die(f'{name} is not a single ed25519 (or ed25519-sk) public key line')
    try:
        raw = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        die(f'{name} does not hold a valid key')
    # the blob starts with its own type, length-prefixed: it must be the declared one, with key material after it
    n = int.from_bytes(raw[:4], 'big') if len(raw) >= 4 else -1
    if n < 0 or len(raw) < 4 + n + 32 or raw[4:4 + n] != parts[0].encode():
        die(f'{name} does not hold a valid key')
    if any(m in line for m in ('{{', '{%', '{#')) or set(line) & ODD_BREAKS:
        die(f'{name} contains template markers or unusual line breaks')


def local_keys(ssh_dir):
    """The public key lines make ssh-keys wrote, primary first, then the backups in name order."""
    ssh_dir = Path(ssh_dir)
    files = [ssh_dir / 'id_ed25519_sk.pub'] + sorted(ssh_dir.glob('id_ed25519_sk_backup*.pub'))
    keys = []
    for f in files:
        if f.is_symlink() or (f.exists() and not f.is_file()):
            die(f'{f} is not a regular file')
        if not f.exists():
            continue
        line = f.read_text().strip()
        check_line(line, f)
        keys.append(line)
    if not keys:
        die(f'no {ssh_dir}/id_ed25519_sk*.pub: run make ssh-keys first')
    return keys


def main():
    _helper.ensure_vault_lock()
    if len(sys.argv) != 3:
        die('usage: vault-set-ssh-auth-keys.py SSH_DIR VAULT_FILE')
    keys = local_keys(sys.argv[1])
    added = []

    def prepare(before):
        current = before.get(KEY)
        if not isinstance(current, str) or not current.strip() or not str(before.get('vault_ssh_auth_key') or '').strip():
            die(f'the vault has no SSH keys yet ({KEY} or vault_ssh_auth_key is empty): make vault-init fills both')
        lines = [l.strip() for l in current.splitlines() if l.strip()]
        have = {blob(l) for l in lines} - {None}
        if not have:  # only comments: the first active line must stay vault_ssh_auth_key's
            die(f'{KEY} lists no active key: fix it with make vault-edit')
        new = []
        for k in keys:
            if blob(k) not in have:
                new.append(k)
                have.add(blob(k))  # two local files with the same key add it once
        added[:] = new
        if not new:  # the value as it is: update_vault sees no change and writes nothing
            return {KEY: current}, {}
        # a | block reads back with one trailing newline
        return ({KEY: ''.join(f'{l}\n' for l in lines + new)},
                {KEY: f'{KEY}: |\n' + ''.join(f'  {l}\n' for l in lines + new)})

    if not update_vault(sys.argv[2], {KEY: None}, {}, KEY, prepare=prepare):
        print(f'OK: the vault already lists all {len(keys)} SSH key(s) from this machine; nothing changed',
              file=sys.stderr)
        sys.exit(3)
    print(f'OK: added {len(added)} SSH public key(s) to {KEY} ({", ".join(k.split()[-1] for k in added)}); '
          'every machine takes them at its next make apply CHUNK=ssh_authorized_keys', file=sys.stderr)


if __name__ == '__main__':
    main()
