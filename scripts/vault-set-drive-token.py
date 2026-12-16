#!/usr/bin/env python3
"""Copy an authorized Drive token into the vault (make vault-drive-token ACCOUNT=<account>).

Reads the token rclone stored for the remote drive-ACCOUNT in CONF (~/.config/rclone/drive-sync.conf, written by
`drive-sync auth ACCOUNT`), checks it is one line of token JSON with a refresh token, then sets
vault_drive_tokens.ACCOUNT the way make vault-signing-key sets the signing key: the vault is decrypted in memory with
scripts/vault-pass.sh (a YubiKey touch), re-encrypted with the same password and replaced atomically. Other accounts'
tokens are kept. The token is never printed or written in plaintext. Exit 3: the vault already holds it.

--with-client (make drive-connect) also sets vault_drive_oauth_client_id and vault_drive_oauth_client_secret from the
same remote, in the same edit and touch. With the drive.file scope only that client sees the files it uploaded, so the
vault must not lose it: a vault that already holds a different client is refused, nothing changed.

make apply CHUNK=drive_sync then seeds it into every machine whose remote has no token (docs/drive-sync.md).

Usage: vault-set-drive-token.py [--with-client] ACCOUNT CONF VAULT_FILE
"""
import configparser
import importlib.util
import json
import re
import sys
from pathlib import Path

ACCOUNT_RE = re.compile(r'^[a-z][a-z0-9-]{0,15}$')  # mirrors drive_sync_accounts in roles/drive_sync
KEY = 'vault_drive_tokens'
CLIENT_KEYS = {'client_id': 'vault_drive_oauth_client_id', 'client_secret': 'vault_drive_oauth_client_secret'}
CLIENT_RE = {'client_id': re.compile(r'^[0-9A-Za-z][0-9A-Za-z._-]{0,200}\.apps\.googleusercontent\.com$'),
             'client_secret': re.compile(r'^[0-9A-Za-z_-]{8,128}$')}


def load_vault_helpers():
    path = Path(__file__).resolve().with_name('vault-set-signing-key.py')
    spec = importlib.util.spec_from_file_location('vault_set_signing_key', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_section(helpers, account, conf):
    path = Path(conf).expanduser()
    if not path.is_file():
        helpers.die(f'{path} does not exist: run drive-sync auth {account} first; nothing changed')
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(path.read_text())
    except (configparser.Error, UnicodeDecodeError):
        helpers.die(f'{path} is not a readable rclone config (encrypted?); nothing changed')
    section = f'drive-{account}'
    return path, (dict(parser.items(section)) if parser.has_section(section) else {})


def read_client(helpers, account, items):
    """The remote's OAuth client, checked so nothing but these two values reaches the vault."""
    client = {}
    for option, pattern in CLIENT_RE.items():
        value = items.get(option, '').strip()
        if not pattern.match(value):
            helpers.die(f'drive-{account} has no valid {option} (make drive-connect CLIENT_JSON=... writes it); nothing changed')
        client[CLIENT_KEYS[option]] = value
    return client


def read_token(helpers, account, path, items):
    token = items.get('token', '').strip()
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
    args = sys.argv[1:]
    with_client = args[:1] == ['--with-client']
    args = args[1:] if with_client else args
    if len(args) != 3:
        helpers.die('usage: vault-set-drive-token.py [--with-client] ACCOUNT CONF VAULT_FILE')
    account, conf, vault = args
    vault = helpers.vault_file(vault)
    if not ACCOUNT_RE.match(account):
        helpers.die(f"ACCOUNT '{account}' is not a drive_sync_accounts name (a-z, 0-9, '-', starting with a letter)")
    if not Path(vault).is_file() or not Path(vault).read_bytes().startswith(b'$ANSIBLE_VAULT'):
        helpers.die(f'{vault} is not an encrypted vault: make vault-init (or vault-import) first; nothing changed')
    path, items = read_section(helpers, account, conf)
    token = read_token(helpers, account, path, items)
    client = read_client(helpers, account, items) if with_client else {}

    def prepare(before):
        tokens = before.get(KEY) or {}
        if not isinstance(tokens, dict):
            helpers.die(f'{KEY} in the vault is not a mapping of account to token: fix it with make vault-edit')
        # every token as one line of JSON (one written by hand as a mapping is converted)
        tokens = {str(name): value if isinstance(value, str) else json.dumps(value, separators=(',', ':'))
                  for name, value in dict(tokens, **{account: token}).items()}
        lines = ''.join(f"  {name}: '" + value.replace("'", "''") + "'\n" for name, value in sorted(tokens.items()))
        values, entries = {KEY: tokens}, {KEY: f'{KEY}:\n{lines}'}
        if client:
            held = before.get(CLIENT_KEYS['client_id'])
            if held and held != client[CLIENT_KEYS['client_id']]:
                helpers.die(f'the vault holds a different Drive OAuth client than drive-{account}: only the client that '
                            'uploaded a file can read it (drive.file), so the vault keeps its own. Remove drive-'
                            f'{account} from {path} and run make apply CHUNK=drive_sync instead; nothing changed')
            values.update(client)
            entries.update({k: f"{k}: '{v}'\n" for k, v in client.items()})  # CLIENT_RE: no quote can occur
        return values, entries

    if not helpers.update_vault(vault, {}, {}, KEY, prepare=prepare):
        print(f'OK: the vault already holds this drive-{account} token; nothing changed', file=sys.stderr)
        sys.exit(3)
    saved = f'{KEY}.{account}' + (' and the OAuth client' if client else '')
    print(f'OK: {saved} set from {conf} (values not shown); make apply CHUNK=drive_sync seeds it on the other '
          'machines', file=sys.stderr)


if __name__ == '__main__':
    main()
