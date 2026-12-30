#!/usr/bin/env python3
"""Make sure the shared vault holds the agent-notes store entry, and print it (make agent-notes-init, inside
scripts/vault-shared.sh agent-notes, which publishes a new entry before anything else happens).

Opens the vault in memory with scripts/vault-pass.sh (one YubiKey touch). When vault_agent_notes is absent, the store's
values are made: the age identity, the signing key and the GitHub deploy key every machine shares, a random repo_id that binds
notes to this store, and the repository's name. An entry that is there is only validated, never changed.

stdout: the entry as JSON, for scripts/agent-notes-init.py apply through a pipe. It holds secret keys: never run this by hand
or into a file. The decision and how to change it: docs/agent-notes-setup.md.

Usage: vault-set-agent-notes.py VAULT_FILE DEFAULT_REPO        (DEFAULT_REPO, owner/name, is used only for a new entry)
"""
import base64
import importlib.util
import json
import secrets
import shutil
import sys
from pathlib import Path

KEY = 'vault_agent_notes'


def load(name):
    path = Path(__file__).resolve().with_name(name)
    spec = importlib.util.spec_from_file_location(name.replace('-', '_').removesuffix('.py'), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def quote(value):
    return "'" + value.replace("'", "''") + "'"


def new_identity(init):
    """A fresh age identity from age-keygen: (secret key, recipient). Neither is printed."""
    init.need('age-keygen')
    result = init.run(['age-keygen'])
    secret = next((x for x in result.stdout.split() if init.FIELDS['identity'].fullmatch(x)), '')
    recipient = init.recipient_of(secret) if secret else ''
    if result.returncode or not recipient:
        init.die('age-keygen gave no key; nothing changed')
    return secret, recipient


def new_ssh_key(init):
    """A fresh ed25519 key without a passphrase: (the private key file in base64, `ssh-ed25519 KEY`). Made in memory, so
    an interrupted run leaves no key on disk."""
    from cryptography.hazmat.primitives import serialization  # ansible-core's own dependency
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    return base64.b64encode(private).decode(), public.decode()


def require_unused(init, repo):
    """A new store needs a repository that is absent or holds nothing yet: asked before anything is published, since a
    published entry is not undone by running again. GitHub answers 404 for a private repository a login cannot see, so
    only the owner's own login is believed. Later machines take the entry as it is, and can do without gh."""
    if not shutil.which('gh'):
        init.die('making a new store needs gh, logged in as the repository owner: make packages, then gh auth login; '
                 'nothing changed')
    owner = repo.split('/')[0]
    who = init.gh_json('api', 'user')
    if not isinstance(who, dict) or str(who.get('login', '')).lower() != owner.lower():
        init.die(f'gh is not logged in as {owner} (gh auth status, gh auth switch): a new store is only made with the '
                 'repository owner\'s login; nothing changed')
    result = init.gh('api', f'repos/{repo}')
    if result.returncode:
        if 'HTTP 404' in result.stderr:
            return
        init.die(f'gh could not look at {repo} (gh auth status): a new store needs a repository seen to be absent or empty; nothing changed')
    try:
        info = json.loads(result.stdout)
    except ValueError:
        init.die(f'gh could not read the visibility of {repo}; nothing changed')
    init.require_private_repo(repo, info)
    result = init.gh('api', f'repos/{repo}/branches?per_page=1')
    if result.returncode:
        init.die(f'gh could not list the branches of {repo} (gh auth status); nothing changed')
    if result.stdout.strip() != '[]':
        init.die(f'{repo} already holds data, and the vault has no store entry for it: a new store needs a new or empty '
                 'repository (make agent-notes-init REPO=owner/new-name); nothing changed')


def new_entry(init, repo):
    if not init.FIELDS['repo'].fullmatch(repo):
        init.die('the repository must be owner/name (make agent-notes-init REPO=owner/name); nothing changed')
    require_unused(init, repo)
    identity, recipient = new_identity(init)
    signer, signer_pub = new_ssh_key(init)
    deploy_key, deploy_pub = new_ssh_key(init)
    return {'repo': repo, 'repo_id': secrets.token_hex(16), 'age_recipient': recipient, 'identity': identity,
            'signer': signer, 'signer_pub': signer_pub, 'deploy_key': deploy_key, 'deploy_pub': deploy_pub}


def main():
    helpers = load('vault-set-signing-key.py')
    init = load('agent-notes-init.py')
    helpers.ensure_vault_lock()
    if len(sys.argv) != 3:
        helpers.die('usage: vault-set-agent-notes.py VAULT_FILE DEFAULT_REPO')
    vault = helpers.vault_file(sys.argv[1])
    if not Path(vault).is_file() or not Path(vault).read_bytes().startswith(b'$ANSIBLE_VAULT'):
        helpers.die(f'{vault} is not an encrypted vault; nothing changed')
    held = {}

    def prepare(before):
        entry = before.get(KEY)
        if entry not in (None, ''):
            held.update(init.check_entry(entry))
            return {}, {}
        entry = new_entry(init, sys.argv[2])
        held.update(entry)
        return {KEY: entry}, {KEY: f'{KEY}:\n' + ''.join(f'  {k}: {quote(v)}\n' for k, v in entry.items())}

    helpers.update_vault(vault, {}, {}, KEY, prepare=prepare)
    if not held:
        helpers.die('the vault gave no agent-notes entry; nothing changed')
    json.dump(held, sys.stdout)


if __name__ == '__main__':
    main()
