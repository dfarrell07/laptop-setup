#!/usr/bin/env python3
"""make drive-connect: connect this machine's Drive sync in one go (docs/drive-sync.md, "One command").

1. Deploys the drive-sync command if it is missing (a keyless apply: no touch, no sudo).
2. Gives the remote drive-ACCOUNT its OAuth client: from CLIENT_JSON, else the one client_secret_*.json in ~/Downloads
   (the Desktop client downloaded from Google Cloud Console), written straight into the rclone config (mode 0600). A
   remote that already has a client (from an earlier apply with the vault) keeps it.
3. Runs the browser consent (drive-sync auth ACCOUNT) unless the remote already holds a token.
4. Saves the client and the token into the vault in one edit (make vault-drive-token WITH_CLIENT=1): one touch to open
   it, plus the signing touch when the vault is shared. The downloaded client file is then deleted (the vault and the
   rclone config hold it).
5. Applies drive_sync keyless, which turns the push job on for a remote set up locally, then pushes once.

Secrets (client secret, token) are never printed or passed in a command line: the client goes from the JSON file into
the rclone config here, and everything else reads it from there.
"""
import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parent.parent
ACCOUNT_RE = re.compile(r'^[a-z][a-z0-9-]{0,15}$')  # mirrors drive_sync_accounts in roles/drive_sync
CLIENT_ID_RE = re.compile(r'^[0-9A-Za-z][0-9A-Za-z._-]{0,200}\.apps\.googleusercontent\.com$')  # as vault-set-drive-token.py
CLIENT_SECRET_RE = re.compile(r'^[0-9A-Za-z_-]{8,128}$')
CONSOLE = 'https://console.cloud.google.com/auth/clients'


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor('!unsafe', lambda loader, node: loader.construct_scalar(node))


def die(message, status=1):
    print(f'ERROR: {message}', file=sys.stderr)
    sys.exit(status)


def step(message):
    print(f'\n>>> {message}', file=sys.stderr, flush=True)


def read_config(path):
    try:
        config = yaml.load(path.read_text(), Loader=_Loader) or {}  # noqa: S506 - SafeLoader subclass
    except FileNotFoundError:
        config = {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        die(f'{path} cannot be read')
    if not isinstance(config, dict):
        die(f'{path} is not a mapping')
    return config


def pick_account(config, wanted):
    if config.get('profile', 'work') != 'personal':
        die('Drive sync runs only on a personal-profile machine (profile: personal in config.yml); nothing changed')
    if config.get('drive_sync_oauth_enabled', True) is not True:
        die('drive_sync_oauth_enabled must be true to connect Drive')
    accounts = config.get('drive_sync_accounts') or []
    if not isinstance(accounts, list) or not accounts or not all(isinstance(a, str) and ACCOUNT_RE.match(a) for a in accounts):
        die('config.yml needs drive_sync_accounts (e.g. [owner]) and a unique drive_sync_host first; docs/drive-sync.md')
    if not config.get('drive_sync_host'):
        die('config.yml needs drive_sync_host, a name unique to this machine; docs/drive-sync.md')
    if wanted:
        if wanted not in accounts:
            die(f"ACCOUNT={wanted} is not in drive_sync_accounts ({', '.join(accounts)})")
        return wanted
    if len(accounts) != 1:
        die(f"several accounts ({', '.join(accounts)}): name one, make drive-connect ACCOUNT=<account>")
    return accounts[0]


def section_items(conf, account):
    if not conf.exists():
        return {}
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(conf.read_text())
    except (configparser.Error, OSError, UnicodeDecodeError):
        die(f'{conf} is not a readable rclone config (encrypted?); nothing changed')
    name = f'drive-{account}'
    return dict(parser.items(name)) if parser.has_section(name) else {}


def find_client_json(given, downloads):
    if given:
        path = Path(given).expanduser()
        if not path.is_file():
            die(f'CLIENT_JSON={given} is not a file')
        return path, False
    found = sorted(p for p in downloads.glob('client_secret_*.json') if p.is_file())
    if len(found) > 1:
        die(f'{len(found)} client_secret_*.json files in {downloads}: name one with CLIENT_JSON=<path>')
    if not found:
        die('this machine has no Drive OAuth client yet. Either\n'
            '  - the vault already holds one (another machine is set up): make apply CHUNK=drive_sync, then make '
            'drive-connect again; or\n'
            f'  - create one (once for all machines): {CONSOLE} with your personal Google account, Create client, '
            'Application type "Desktop app", then Download JSON into ~/Downloads and run make drive-connect again.\n'
            '    New project? First set the Drive API on (APIs & Services, Enable APIs, "Google Drive API"), the '
            'OAuth consent screen to External with yourself as a test user, then Audience: Publish app (In production), '
            'or the sign-in expires after 7 days. docs/drive-sync.md, "Creating the OAuth client (once)".')
    return found[0], True


def download(path):
    with path.open('rb') as f:
        st = os.fstat(f.fileno())
        raw = f.read()
    return raw, (path, st.st_dev, st.st_ino, hashlib.sha256(raw).digest())


def read_client(path):
    try:
        raw, identity = download(path)
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError):
        die(f'{path} is not a client JSON file downloaded from Google Cloud Console')
    if not isinstance(data, dict) or not isinstance(data.get('installed'), dict):
        die(f'{path} is not a Desktop app client (its JSON has no "installed" entry): create one of type "Desktop app"')
    client_id, secret = data['installed'].get('client_id'), data['installed'].get('client_secret')
    if not isinstance(client_id, str) or not CLIENT_ID_RE.match(client_id):
        die(f'{path} has no valid client_id')
    if not isinstance(secret, str) or not CLIENT_SECRET_RE.match(secret):
        die(f'{path} has no valid client_secret')
    return client_id, secret, identity


def replace_text(conf, text):
    conf.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=conf.parent, prefix='.drive-connect.')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        os.replace(tmp, conf)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_remote(conf, account, client_id, secret, drop_token=False):
    """Set the remote's settings the way the role does (roles/drive_sync, "Configure the Drive remotes"), keeping every
    other line, then replace the file atomically with mode 0600. drop_token: a token issued to another client is not
    valid for this one, so its line goes and the consent runs again."""
    wanted = {'type': 'drive', 'client_id': client_id, 'client_secret': secret, 'scope': 'drive.file'}
    lines = conf.read_text().splitlines() if conf.exists() else []
    header = f'[drive-{account}]'
    out, inside, found, done = [], False, False, set()

    def flush():
        out.extend(f'{k} = {v}' for k, v in wanted.items() if k not in done)
        done.update(wanted)

    for line in lines:
        if line.startswith('['):
            if inside:
                flush()
            inside = line.strip() == header
            found = found or inside
            out.append(line)
            continue
        match = re.match(r'^\s*([A-Za-z_]+)\s*[:=]', line)
        key = match.group(1).lower() if match else None
        if inside and drop_token and key == 'token':
            continue
        if inside and key in wanted:
            if key not in done:
                out.append(f'{key} = {wanted[key]}')
                done.add(key)
            continue
        out.append(line)
    if inside:
        flush()
    if not found:
        if out and out[-1].strip():
            out.append('')
        out.append(header)
        flush()
    replace_text(conf, '\n'.join(out) + '\n')


def section_text(text, account):
    """The [drive-ACCOUNT] section of an rclone config (header and body), or '' when it has none."""
    header, out, inside = f'[drive-{account}]', [], False
    for line in text.splitlines():
        if line.startswith('['):
            inside = line.strip() == header
        if inside:
            out.append(line)
    return '\n'.join(out).rstrip('\n') + '\n' if out else ''


def restore_section(conf, account, old):
    """Put back only the [drive-ACCOUNT] section as it was (old: section_text before the change; '' = it had none),
    keeping every other line of the current file: other remotes and tokens rclone refreshed since then stay."""
    header, out, inside, placed = f'[drive-{account}]', [], False, False
    for line in (conf.read_text() if conf.exists() else '').splitlines():
        if line.startswith('['):
            inside = line.strip() == header
            if inside and not old:
                while out and not out[-1].strip():  # the blank line write_remote put before the section
                    out.pop()
            if inside and old and not placed:
                out.extend(old.rstrip('\n').splitlines())
                placed = True
        if not inside:
            out.append(line)
    if old and not placed:
        if out and out[-1].strip():
            out.append('')
        out.extend(old.rstrip('\n').splitlines())
    replace_text(conf, '\n'.join(out) + '\n' if out else '')


def undo_applies(conf, account, before):
    """The snapshot is put back only while the remote still has the client it was taken for: a client written since
    (a keyed apply from the vault, or by hand) is not this tool's to undo. An unreadable snapshot is not used. None: the
    config cannot be read, so the snapshot is kept (pushes stay off) for a later run."""
    try:
        data = json.loads(before.read_text())
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not (isinstance(data, dict) and isinstance(data.get('section'), str)):
        return False
    try:
        return section_items(conf, account).get('client_id', '').strip() == data.get('client_id')
    except SystemExit:  # section_items' die on a config it cannot parse
        return None


def recorded_client(before):
    """The client_id an undo file was written for, or None when there is none or it cannot be read."""
    try:
        data = json.loads(before.read_text())
        return data.get('client_id') if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def run(argv, what):
    print('$ ' + ' '.join(argv), file=sys.stderr, flush=True)
    result = subprocess.run(argv, cwd=ROOT, check=False)
    if result.returncode:
        die(f'{what} failed (exit {result.returncode}); fix that and run make drive-connect again: the steps already done '
            'are skipped', result.returncode)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--account')
    ap.add_argument('--client-json')
    ap.add_argument('--config', default=str(ROOT / 'config.yml'))
    ap.add_argument('--make', default='make')  # tests substitute stubs for these two
    ap.add_argument('--drive-sync', default=str(Path.home() / '.local/bin/drive-sync'))
    args = ap.parse_args()
    if os.geteuid() == 0:
        die('run as yourself, not root')

    config = read_config(Path(args.config))
    account = pick_account(config, args.account)
    conf = Path(str(config.get('drive_sync_config') or '~/.config/rclone/drive-sync.conf')).expanduser()
    make = [args.make, '--no-print-directory']
    keyless_apply = make + ['apply', 'CHUNK=drive_sync', 'NOKEY=1', 'NOSUDO=1']

    if not Path(args.drive_sync).exists():
        step('Deploying the drive-sync command (no touch, no sudo)')
        run(keyless_apply, 'make apply CHUNK=drive_sync NOKEY=1 NOSUDO=1')

    # This account's section as it was before a client this command wrote, kept next to the config (0600) until the vault
    # holds the client: any failure before that puts the section back (other remotes are left alone), and a run killed
    # outright (closed terminal) is undone by the next run that does not finish its save.
    before = conf.with_name(f'{conf.name}.drive-connect-before-{account}')
    for sig in (signal.SIGHUP, signal.SIGTERM):  # a closed terminal or a kill undoes at once, like Ctrl-C
        signal.signal(sig, lambda number, _frame: sys.exit(128 + number))
    saved = False
    try:
        downloaded = connect(args, account, conf, before, make)
        saved = True
    finally:
        for sig in (signal.SIGHUP, signal.SIGTERM):  # a second signal does not cut the undo short
            signal.signal(sig, signal.SIG_IGN)
        if before.exists():
            applies = False if saved else undo_applies(conf, account, before)
            if applies:
                restore_section(conf, account, json.loads(before.read_text())['section'])
                try:  # the terminal may be gone (closed): the undo above is what matters
                    print(f'Put drive-{account} in {conf} back as it was (the vault does not hold this client); the next '
                          'run asks for the sign-in again', file=sys.stderr)
                except OSError:
                    pass
            if applies is not None:
                before.unlink()
    if downloaded:
        path = downloaded[0]
        try:
            if not path.is_symlink() and path.is_file() and download(path)[1] == downloaded:
                path.unlink()
                print(f'Deleted {path}: the vault and {conf} hold the client now', file=sys.stderr)
            else:
                print(f'Skipped deletion of {path}: download changed', file=sys.stderr)
        except OSError:
            print(f'Could not check or remove {path}', file=sys.stderr)

    step('Turning the push job on (keyless apply: no touch, no sudo)')
    run(keyless_apply, 'make apply CHUNK=drive_sync NOKEY=1 NOSUDO=1')
    step('First push and status')
    run([args.drive_sync, 'push', account], f'drive-sync push {account}')
    run([args.drive_sync, 'status'], 'drive-sync status')
    print(f'\nDONE: Drive sync for {account} is connected; ~/drive/{account} is pushed every 30 minutes.', file=sys.stderr)


def connect(args, account, conf, before, make):
    """Client into the remote, sign-in, vault save: everything a failure must undo."""
    downloaded = None
    items = section_items(conf, account)
    if args.client_json or not items.get('client_id', '').strip():
        path, from_downloads = find_client_json(args.client_json, Path.home() / 'Downloads')
        client_id, secret, identity = read_client(path)
        held = items.get('client_id', '').strip()
        if held and held != client_id:
            die(f'drive-{account} already has a different OAuth client: only the client that uploaded a file can read it '
                '(drive.file), so it is kept. Leave CLIENT_JSON out; nothing new was written')
        step(f'Writing the OAuth client into {conf} (values not shown)')
        if recorded_client(before) != client_id:
            replace_text(before, json.dumps({'client_id': client_id,
                                             'section': section_text(conf.read_text() if conf.exists() else '', account)}))
        write_remote(conf, account, client_id, secret, drop_token=held != client_id)
        downloaded = identity if from_downloads else None
        items = section_items(conf, account)
    else:  # a re-run after a failure: the copy in ~/Downloads still goes once the vault holds it
        found = sorted((Path.home() / 'Downloads').glob('client_secret_*.json'))
        if len(found) == 1 and found[0].is_file():
            try:
                raw, identity = download(found[0])
                installed = json.loads(raw).get('installed', {})
                if (installed.get('client_id') == items['client_id'].strip()
                        and installed.get('client_secret') == items.get('client_secret', '').strip()):
                    downloaded = identity  # a different (rotated) secret is kept: Google shows it only once
            except (OSError, UnicodeDecodeError, ValueError, AttributeError):
                pass

    if not items.get('token', '').strip():
        step('Browser sign-in: choose your PERSONAL Google account and allow access. Press Enter at each question.')
        run([args.drive_sync, 'auth', account], f'drive-sync auth {account}')
        if not section_items(conf, account).get('token', '').strip():
            die(f'drive-{account} still has no token: the sign-in did not finish; run make drive-connect again')

    step('Saving the OAuth client and token in the vault (touch the YubiKey when it blinks; '
         'a shared vault asks for a second touch to sign)')
    # A client written by this run stays only once the vault holds it: a keyless apply turns pushes on for any remote with
    # a client and a token, and one the vault refused (it holds another client) would upload files that client cannot see.
    run(make + ['vault-drive-token', f'ACCOUNT={account}', 'WITH_CLIENT=1', f'CONF={conf}'], 'make vault-drive-token')
    return downloaded


if __name__ == '__main__':
    main()
