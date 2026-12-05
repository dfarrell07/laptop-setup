#!/usr/bin/env python3
"""Copy an SSH signing key into the vault (make vault-signing-key [KEY=~/.ssh/id_ed25519_sk_signing]).

Reads KEY (the private key file) and KEY.pub, checks they are a private key block and one public key line, decrypts
the vault in memory with scripts/vault-pass.sh (a YubiKey touch), replaces vault_ssh_signing_key and
vault_ssh_signing_key_pub, and re-encrypts with the same password. Nothing secret is printed or written in plaintext;
the vault file is replaced atomically, mode 0600.

Usage: vault-set-signing-key.py KEY VAULT_FILE
"""
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from ansible.parsing.vault import VaultLib, VaultSecret

PUB_RE = re.compile(r'^(ssh-|ecdsa-|sk-)[a-zA-Z0-9@._+-]+ [A-Za-z0-9+/]+={0,2}( [^\x00-\x1f\x7f]*)?$')
KEYS = ('vault_ssh_signing_key', 'vault_ssh_signing_key_pub')


def die(message):
    print(f'ERROR: {message}', file=sys.stderr)
    sys.exit(1)


def vault_file(path):
    """Resolve local vault arguments through the shared Bash helper; shared-repo files stay explicit.

    Calling Bash also works under Python -I without a second copy of the path/symlink policy.
    """
    root = Path(__file__).resolve().parent.parent
    vault = Path(os.path.abspath(path))
    result = subprocess.run(['bash', str(root / 'scripts/vault-path.sh'), str(root)],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        die(result.stderr.strip() or 'could not resolve the local vault path')
    if vault.parent.resolve() / vault.name in (root / 'group_vars/all/vault.yml', root / 'secrets/vault.yml'):
        vault = root / result.stdout.strip()
    return vault


def read_key(path):
    if not path.strip():
        die('KEY is empty: give the private key file, e.g. KEY=~/.ssh/id_ed25519_sk_signing')
    private = Path(os.path.expanduser(path))
    public = private.with_name(private.name + '.pub')
    for f in (private, public):
        if not f.is_file() or f.is_symlink():
            die(f'{f} is not a regular file (make the key first: ssh-keygen -t ed25519-sk -O resident '
                f'-O verify-required -C signing -f {private})')
    key = private.read_text()
    # Exactly one key block: anything around it (a `#jinja2:` header above all) would be templated by Ansible.
    if not re.fullmatch(r'-----BEGIN ([A-Z ]*PRIVATE KEY)-----\n(?:[A-Za-z0-9+/=]+\n|[A-Za-z-]+: [^\n]*\n|\n)+'
                        r'-----END \1-----', key.replace('\r\n', '\n').strip('\n')):
        die(f'{private} is not a private key file')
    pub = public.read_text().strip()
    if '\n' in pub or not PUB_RE.match(pub):
        die(f'{public} is not a single public key line')
    # Vault values reach trusted templates through the protected namespace: refuse template markers anywhere (a header line's
    # value, the public key's comment) and line breaks that splitlines would honour.
    for text, name in ((key, private), (pub, public)):
        if any(m in text for m in ('{{', '{%', '{#')) or set(text) & set('\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029'):
            die(f'{name} contains template markers or unusual line breaks')
    return key, pub


def replace_entries(text, entries, sequence_keys=()):
    """Replace (or append) top-level keys, keeping every other line. sequence_keys permits unindented YAML lists."""
    lines = text.splitlines(keepends=True)
    out, skipping, sequence = [], False, False
    seen = set()
    for line in lines:
        top = re.match(r'^([A-Za-z_][A-Za-z0-9_]*):', line)
        if top:
            skipping = top.group(1) in entries
            sequence = top.group(1) in sequence_keys
            if skipping:
                seen.add(top.group(1))
                out.append(entries[top.group(1)])
                continue
        elif skipping and (line.startswith((' ', '\t')) or not line.strip()
                           or (sequence and re.match(r'^-(?:\s|$)', line))):
            continue  # the replaced value's continuation lines (a | block) and blank lines inside it
        else:
            skipping = False
        out.append(line)
    if out and not out[-1].endswith('\n'):
        out[-1] += '\n'
    out.extend(entries[k] for k in entries if k not in seen)
    return ''.join(out)


def lock_helpers():
    spec = importlib.util.spec_from_file_location('vault_lock', Path(__file__).with_name('vault-lock.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ensure_vault_lock():
    lock_helpers().ensure_locked(Path(__file__).resolve().parent.parent)


def update_vault(vault, values, entries, label, prepare=None, dry_run=False):
    """Hold the checkout lock through resolution, reading and atomic installation."""
    root = Path(__file__).resolve().parent.parent
    lock = lock_helpers()
    try:
        with lock.checkout_lock(root):
            vault = vault_file(vault)
            for abandoned in vault.parent.iterdir():
                if re.fullmatch(r'\.vault-set\.[a-z0-9_]{8}', abandoned.name) and not abandoned.is_symlink():
                    if abandoned.is_file():
                        abandoned.unlink()
            return _update_vault(vault, values, entries, label, prepare, dry_run)
    except lock.LockError as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        sys.exit(error.status)


def _update_vault(vault, values, entries, label, prepare=None, dry_run=False):
    """Set top-level keys in an encrypted vault: values maps each key to its new value, entries to the YAML lines
    written for it. Returns False when the vault already holds those values (nothing is written). Dies, leaving the
    vault untouched, on anything unexpected. Also used by vault-set-acli-token.py and vault-merge.py. Optional
    prepare(before) computes (values, entries) after the single decrypt; dry_run verifies the edit without writing."""
    vault = vault_file(vault)
    raw = vault.read_bytes()
    if not raw.startswith(b'$ANSIBLE_VAULT'):
        die(f'{vault} is not encrypted: make vault-init first')
    print('Opening the vault (touch the YubiKey when it blinks)...', file=sys.stderr)
    password = subprocess.run(['scripts/vault-pass.sh'], stdout=subprocess.PIPE, check=False,
                              pass_fds=(int(os.environ['VAULT_LOCK_FD']),))  # its prompts stay visible
    if password.returncode or not password.stdout.strip():
        die('scripts/vault-pass.sh gave no password (YubiKey plugged in and touched?)')
    vault_lib = VaultLib([('default', VaultSecret(password.stdout.strip()))])
    try:
        text = vault_lib.decrypt(raw).decode()
    except Exception:  # AnsibleVaultError and friends: a wrong key's password; the message holds nothing useful
        die(f'{vault} could not be decrypted with that password (the YubiKey this vault was made with?); nothing changed')
    try:
        before = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        die(f'{vault} does not hold valid YAML once decrypted: fix it with make vault-edit first')
    if not isinstance(before, dict):
        die(f'{vault} is not a mapping of vault_* values')
    if prepare is not None:
        values, entries = prepare(before)
    if all(before.get(k) == v for k, v in values.items()):
        return False
    updated = replace_entries(text, entries, sequence_keys={k for k, v in values.items() if isinstance(v, list)})
    # The edit is line-based, so check the result the way Ansible will read it: the new values, every other key
    # exactly as before, nothing else. Any surprise leaves the vault untouched.
    try:
        after = yaml.safe_load(updated) or {}
        node = yaml.compose(updated)
        names = [k.value for k, _ in node.value] if isinstance(node, yaml.MappingNode) else []
        if len(names) != len(set(names)):  # safe_load silently keeps the last of a duplicated key
            after = None
    except yaml.YAMLError:
        after = None
    if after != dict(before, **values):
        die(f'{vault} has a layout this helper cannot edit safely (nothing was changed): set {label} with '
            'make vault-edit instead')
    if dry_run:
        return True
    encrypted = vault_lib.encrypt(updated.encode())
    fd, tmp = tempfile.mkstemp(dir=vault.parent, prefix='.vault-set.')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(encrypted)
            f.flush()
            os.fsync(f.fileno())  # a crash right after the rename must not leave an empty vault
        os.replace(tmp, vault)
        try:  # best effort: the vault is already replaced, so a failure here must not report "nothing changed"
            dir_fd = os.open(vault.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True


def main():
    ensure_vault_lock()
    if len(sys.argv) != 3:
        die('usage: vault-set-signing-key.py KEY VAULT_FILE')
    key, pub = read_key(sys.argv[1])
    entries = {
        'vault_ssh_signing_key': 'vault_ssh_signing_key: |\n' + ''.join(f'  {l}\n' for l in key.rstrip('\n').split('\n')),
        'vault_ssh_signing_key_pub': "vault_ssh_signing_key_pub: '" + pub.replace("'", "''") + "'\n",
    }
    values = {'vault_ssh_signing_key': key, 'vault_ssh_signing_key_pub': pub}
    if not update_vault(sys.argv[2], values, entries, 'the two values'):
        print('OK: the vault already holds this signing key; nothing changed', file=sys.stderr)
        sys.exit(3)
    print(f'OK: vault_ssh_signing_key and vault_ssh_signing_key_pub set from {sys.argv[1]} (values not shown)',
          file=sys.stderr)


if __name__ == '__main__':
    main()
