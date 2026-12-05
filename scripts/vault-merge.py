#!/usr/bin/env python3
"""Merge a private YAML fragment into an encrypted vault in memory, using one password-helper call.

Usage: vault-merge.py FRAGMENT VAULT_FILE [--force] [--dry-run] [--add-auth-keys]
Exit 0: written (or would write); 3: no change; 1: error. The fragment is never changed or removed.
"""
import argparse
import base64
import binascii
import hashlib
import importlib.util
import os
import re
import stat
import sys
import unicodedata
from pathlib import Path

import yaml


def load_vault_helpers():
    path = Path(__file__).resolve().with_name('vault-set-signing-key.py')
    spec = importlib.util.spec_from_file_location('vault_set_signing_key', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helpers = load_vault_helpers()
die = helpers.die
SCALAR_KEYS = {'vault_notes_transcrypt_password', 'vault_drive_oauth_client_id',
               'vault_drive_oauth_client_secret', 'vault_codex_api_key'}
ALLOWED_KEYS = SCALAR_KEYS | {'vault_rh_git_key', 'vault_registry_tokens', 'vault_ssh_auth_key_pub'}
REGISTRY_RE = re.compile(r'[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?')
USERNAME_RE = re.compile(r'[A-Za-z0-9._@|+-]{1,256}')
TOKEN_RE = re.compile(r'[A-Za-z0-9._~=+/-]{8,16384}')
# Exactly one key block and nothing else: text around it could carry a `#jinja2:` header (see check_string).
PRIVATE_RE = re.compile(r'-----BEGIN (?P<label>(?:[A-Z]+ )*PRIVATE KEY)-----\n'
                        r'(?:[A-Za-z0-9+/=]+\n|[A-Za-z-]+: [^\n]*\n|\n)+'
                        r'-----END (?P=label)-----')
# Only the key types the hardened sshd accepts (ssh_pubkey_accepted_algorithms in group_vars/all/vars.yml).
AUTH_TYPES = ('ssh-ed25519', 'ssh-ed25519-cert-v01@openssh.com', 'sk-ssh-ed25519@openssh.com',
              'sk-ssh-ed25519-cert-v01@openssh.com')
KEPT = 'kept existing (use FORCE=1 to replace)'


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes invalid arguments, which might contain a value pasted by mistake.
        die('usage: vault-merge.py FRAGMENT VAULT_FILE [--force] [--dry-run] [--add-auth-keys]')


def check_file(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        die('fragment must be a regular file, not a symlink, owned by the current uid, with no group or other permissions')


def read_fragment(path):
    info = os.lstat(path)
    check_file(info)
    # Check both before opening and on the opened descriptor, without following a swapped-in symlink or blocking
    # on a swapped-in FIFO. All metadata checks finish before any content is read.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding='utf-8') as source:
        opened = os.fstat(source.fileno())
        check_file(opened)
        if (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
            die('fragment changed while opening it; nothing changed')
        try:
            text = source.read()
            if has_repeated_or_merge_keys(yaml.compose(text)):
                die('fragment repeats a key or uses a YAML merge key (<<); values not shown')
            values = yaml.safe_load(text)
        except (yaml.YAMLError, UnicodeError, ValueError):
            die('fragment is not valid YAML; values not shown')
    if not isinstance(values, dict):
        die('fragment must be a mapping of allowed vault keys')
    for position, (key, value) in enumerate(values.items(), 1):
        if not isinstance(key, str) or key not in ALLOWED_KEYS:
            # Not even the key name: a value pasted in key position would be printed.
            die(f'fragment key number {position} is not an allowed vault key (allowed: {", ".join(sorted(ALLOWED_KEYS))})')
        if key == 'vault_rh_git_key' and isinstance(value, str):
            value = values[key] = value.replace('\r\n', '\n').strip('\n') + '\n'
        validate(key, value)
    return values


def has_repeated_or_merge_keys(node):
    """safe_load keeps the last of a repeated key and expands `<<` merges silently, at any depth."""
    if isinstance(node, yaml.MappingNode):
        names = [k.value for k, _ in node.value]
        if len(names) != len(set(names)) or any(k.tag == 'tag:yaml.org,2002:merge' for k, _ in node.value):
            return True
        return any(has_repeated_or_merge_keys(v) for _, v in node.value)
    if isinstance(node, yaml.SequenceNode):
        return any(has_repeated_or_merge_keys(v) for v in node.value)
    return False


# Line breaks other than \n: Python's splitlines (used on vault values in group_vars/all/vars.yml) splits on them, so a
# second authorized key could hide in a comment, and a key file with them is corrupt anyway.
OTHER_BREAKS = set('\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029')


def check_string(key, value):
    if not isinstance(value, str):
        die(f'{key}: expected a string')
    if OTHER_BREAKS & set(value):
        die(f'{key}: only \\n line breaks are allowed')
    if any(marker in value for marker in ('{{', '{%', '{#')):
        die(f'{key}: template markers are forbidden')
    # Ansible templates a string that starts with a `#jinja2:` header, with whatever delimiters it names
    # (config_ssti_guard.yml refuses it in config.yml too). Refuse it at the start of any line.
    if any(line.lstrip().startswith('#jinja2') for line in value.split('\n')):
        die(f'{key}: a #jinja2 header is forbidden')


def public_lines(key, value, existing=False):
    check_string(key, value)
    result = []
    for line in value.split('\n'):
        line = line.strip() if existing else line
        if not line.strip() or (existing and line.startswith('#')):
            continue  # vars.yml drops blank and # lines from the vault value too
        if not helpers.PUB_RE.fullmatch(line):
            die(f'{key}: invalid public key line')
        if not existing and line.split(' ', 1)[0] not in AUTH_TYPES:
            die(f'{key}: only {", ".join(AUTH_TYPES)} keys are accepted (the hardened sshd refuses others)')
        kind, blob, *comment = line.split(' ', 2)
        try:
            material = base64.b64decode(blob, validate=True)
        except (binascii.Error, ValueError):
            die(f'{key}: invalid public key base64')
        result.append((line, (kind, material), comment[0] if comment else ''))
    if not result:
        die(f'{key}: expected one or more public key lines')
    return result


def validate(key, value):
    if key == 'vault_registry_tokens':
        if not isinstance(value, list) or not value:
            die(f'{key}: expected a non-empty list of registry entries')
        seen = set()
        for entry in value:
            if not isinstance(entry, dict) or set(entry) != {'registry', 'username', 'token'}:
                die(f'{key}: each entry must have exactly registry, username and token')
            for field, pattern in (('registry', REGISTRY_RE), ('username', USERNAME_RE), ('token', TOKEN_RE)):
                check_string(key, entry[field])
                if not pattern.fullmatch(entry[field]):
                    die(f'{key}: invalid {field}')
            if entry['registry'] in seen:
                die(f'{key}: duplicate registry')
            seen.add(entry['registry'])
        return
    check_string(key, value)
    if key == 'vault_rh_git_key':
        if not PRIVATE_RE.fullmatch(value.strip('\n')):
            die(f'{key}: expected exactly one OpenSSH or PEM private-key block and nothing else')
    elif key == 'vault_ssh_auth_key_pub':
        public_lines(key, value)
    elif not 1 <= len(value) <= 4096 or any(unicodedata.category(c) == 'Cc' for c in value):
        die(f'{key}: expected 1..4096 characters without control characters')


class LiteralString(str):
    """Request literal block style for multiline values while still using yaml.safe_dump."""


yaml.SafeDumper.add_representer(LiteralString,
                               lambda dumper, value: dumper.represent_scalar('tag:yaml.org,2002:str', value, style='|'))


def yaml_entry(key, value):
    if isinstance(value, str) and '\n' in value:
        value = LiteralString(value)
    return yaml.safe_dump({key: value}, sort_keys=False, default_flow_style=False)


def merge_registries(key, old, incoming, force):
    if not isinstance(old, list):
        die(f'{key}: existing value is not a list; fix it with make vault-edit')
    if old:
        validate(key, old)
    merged = list(old)
    positions = {entry['registry']: index for index, entry in enumerate(old)}
    details, actions = [], []
    for entry in incoming:
        host = entry['registry']
        if host not in positions:
            merged.append(entry)
            action = 'added'
        elif merged[positions[host]] == entry:
            action = 'unchanged'
        elif force:
            merged[positions[host]] = entry
            action = 'replaced'
        else:
            action = KEPT
        details.append(f'  {host}: {action}')
        actions.append(action)
    # A key with several registries can have mixed outcomes; the per-host lines explain each one.
    action = next((a for a in ('replaced', 'added', KEPT) if a in actions), 'unchanged')
    return merged, action, details


def merge_public_keys(key, old, incoming, add_auth_keys):
    existing = public_lines(key, old, existing=True) if old else []
    seen = {material for _, material, _ in existing}
    added, details = [], []
    for line, material, comment in public_lines(key, incoming):
        if material in seen:
            continue
        seen.add(material)
        added.append(line)
        kind, blob = material
        fingerprint = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')
        # Public comments are requested output; escape control characters so they cannot forge terminal messages.
        comment = ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in comment)
        details.append(f'  {kind} SHA256:{fingerprint} {comment}'.rstrip())
    if not added:
        return old, 'unchanged', details
    if not add_auth_keys:
        # These become authorized_keys lines (roles/ssh): a fragment alone must never grant SSH access.
        return old, 'not added: check the fingerprints below, then re-run with ADD_AUTH_KEYS=1', details
    # For an empty key keep the fragment's formatting if it has no duplicate key material.
    if not old and len(added) == len(public_lines(key, incoming)):
        return incoming, 'added', details
    merged = old + ('' if not old or old.endswith('\n') else '\n') + '\n'.join(added)
    return merged, 'added', details


def prepare_merge(before, fragment, force, plan, add_auth_keys=False):
    values, entries = {}, {}
    for key, incoming in fragment.items():
        old = before.get(key)
        details = []
        if key == 'vault_registry_tokens':
            merged, action, details = merge_registries(key, old or [], incoming, force)
        elif key == 'vault_ssh_auth_key_pub':
            merged, action, details = merge_public_keys(key, old or '', incoming, add_auth_keys)
        elif not old:
            merged, action = incoming, 'added'
        elif old == incoming:
            merged, action = old, 'unchanged'
        elif force:
            merged, action = incoming, 'replaced'
        else:
            merged, action = old, KEPT
        plan.extend([f'{key}: {action}', *details])
        if merged != old:
            values[key] = merged
            entries[key] = yaml_entry(key, merged)
    return values, entries


def main():
    helpers.ensure_vault_lock()
    parser = Parser(description=__doc__, add_help=False)
    parser.add_argument('fragment')
    parser.add_argument('vault')
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--add-auth-keys', action='store_true')
    args = parser.parse_args()
    plan = []
    try:
        fragment = read_fragment(args.fragment)
        changed = helpers.update_vault(args.vault, {}, {}, 'these keys',
                                       prepare=lambda before: prepare_merge(before, fragment, args.force, plan, args.add_auth_keys),
                                       dry_run=args.dry_run)
    except Exception:
        # Exception text (including YAML excerpts and paths) can contain private values.
        die('could not merge the fragment safely; nothing changed (values not shown)')
    except KeyboardInterrupt:
        die('cancelled; nothing changed')
    for line in plan:
        print(line, file=sys.stderr)
    return 0 if changed else 3


if __name__ == '__main__':
    sys.exit(main())
