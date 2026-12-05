#!/usr/bin/env python3
"""Copy an authorized Drive token into the vault (make vault-drive-token ACCOUNT=<account>).

Reads the token rclone stored for the remote drive-ACCOUNT in CONF (~/.config/rclone/drive-sync.conf, written by
`drive-sync auth ACCOUNT`), checks it is one line of token JSON with a refresh token, then sets
vault_drive_tokens.ACCOUNT the way make vault-signing-key sets the signing key: the vault is decrypted in memory with
scripts/vault-pass.sh (a YubiKey touch), re-encrypted with the same password and replaced atomically. Other accounts'
tokens are kept. The token is never printed or written in plaintext. Exit 3: the vault already holds it.

make apply CHUNK=drive_sync then seeds it into every machine whose remote has no token (docs/drive-sync.md).

Usage: vault-set-drive-token.py ACCOUNT CONF VAULT_FILE
"""
import configparser
import importlib.util
import json
import re
import sys
from pathlib import Path

ACCOUNT_RE = re.compile(r'^[a-z][a-z0-9-]{0,15}$')  # mirrors drive_sync_accounts in roles/drive_sync
KEY = 'vault_drive_tokens'


def load_vault_helpers():
    path = Path(__file__).resolve().with_name('vault-set-signing-key.py')
    spec = importlib.util.spec_from_file_location('vault_set_signing_key', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_token(helpers, account, conf):
    path = Path(conf).expanduser()
    if not path.is_file():
        helpers.die(f'{path} does not exist: run drive-sync auth {account} first; nothing changed')
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(path.read_text())
    except (configparser.Error, UnicodeDecodeError):
        helpers.die(f'{path} is not a readable rclone config (encrypted?); nothing changed')
    section = f'drive-{account}'
    token = parser.get(section, 'token', fallback='').strip() if parser.has_section(section) else ''
    if not token:
        helpers.die(f'{path} has no token for drive-{account}: run drive-sync auth {account} first; nothing changed')
    # Vault values are templated through group_vars: refuse template markers and anything but one line of JSON.
    if any(m in token for m in ('{{', '{%', '{#')) or not token.isprintable() or len(token) > 8192:
        helpers.die(f'the drive-{account} token is not one line of token JSON; nothing changed')
    try:
        value = json.loads(token)
    except ValueError:
        value = None
    if not isinstance(value, dict) or not isinstance(value.get('refresh_token'), str) or not value['refresh_token']:
        helpers.die(f'the drive-{account} token holds no refresh token (authorize again: drive-sync auth {account}); '
                    'nothing changed')
    return token


def main():
    helpers = load_vault_helpers()
    helpers.ensure_vault_lock()
    if len(sys.argv) != 4:
        helpers.die('usage: vault-set-drive-token.py ACCOUNT CONF VAULT_FILE')
    account, conf, vault = sys.argv[1:]
    vault = helpers.vault_file(vault)
    if not ACCOUNT_RE.match(account):
        helpers.die(f"ACCOUNT '{account}' is not a drive_sync_accounts name (a-z, 0-9, '-', starting with a letter)")
    if not Path(vault).is_file() or not Path(vault).read_bytes().startswith(b'$ANSIBLE_VAULT'):
        helpers.die(f'{vault} is not an encrypted vault: make vault-init (or vault-import) first; nothing changed')
    token = read_token(helpers, account, conf)

    def prepare(before):
        tokens = before.get(KEY) or {}
        if not isinstance(tokens, dict):
            helpers.die(f'{KEY} in the vault is not a mapping of account to token: fix it with make vault-edit')
        # every token as one line of JSON (one written by hand as a mapping is converted)
        tokens = {str(name): value if isinstance(value, str) else json.dumps(value, separators=(',', ':'))
                  for name, value in dict(tokens, **{account: token}).items()}
        lines = ''.join(f"  {name}: '" + value.replace("'", "''") + "'\n" for name, value in sorted(tokens.items()))
        return {KEY: tokens}, {KEY: f'{KEY}:\n{lines}'}

    if not helpers.update_vault(vault, {}, {}, KEY, prepare=prepare):
        print(f'OK: the vault already holds this drive-{account} token; nothing changed', file=sys.stderr)
        sys.exit(3)
    print(f'OK: {KEY}.{account} set from {conf} (value not shown); make apply CHUNK=drive_sync seeds it on the other '
          'machines', file=sys.stderr)


if __name__ == '__main__':
    main()
