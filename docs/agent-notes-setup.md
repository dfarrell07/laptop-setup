# agent-notes setup (`make agent-notes-init`)

Sets up one machine for [agent-notes](agent-notes.md). The same command on every machine, safe to repeat, and no machine has
to be touched again when another joins.

```bash
make vault-join                  # once, on a machine that has not joined the shared vault (docs/shared-vault.md)
make apply CHUNK=agents NOKEY=1 NOSUDO=1   # deploys agent-notes and its sync timer
make agent-notes-init            # one YubiKey touch; the first time ever a second one signs the vault commit
```

It also needs `github.com` in `~/.ssh/known_hosts` (`make apply CHUNK=ssh_client`). On the first machine, run `gh auth login`
with the repository owner's account first (a new store is refused without `gh` or under any other login), and have the key
that signs vault commits at hand.

It needs no root. `REPO=owner/name` names the store's repository when the store is first made (default:
`dotfiles_github_user`/agent-notes); later runs take it from the vault. `make owner-todo` lists `agent-notes-init` on a
machine until it has keys, a checkout and a passing `agent-notes check`.

## What it does

1. **Before any touch** (`scripts/agent-notes-init.py precheck`): the tools are there, the deployed `agent-notes` is this
   checkout's, and `github.com` is in `~/.ssh/known_hosts`.
2. **The vault** (`scripts/vault-shared.sh agent-notes`, one touch): fetches the shared vault (it refuses when offline, so a
   stale entry is never used) and, only when `vault_agent_notes` is absent and the repository holds nothing yet, makes the
   store's values and commits and pushes them like `make vault-edit`. Nothing on
   GitHub or on this machine changes before that push succeeds, so a machine that loses a race to create the store simply
   runs again and takes the winner's.
3. **GitHub** (`agent-notes-init.py apply`, with `gh`): creates the private repository, registers the deploy key with write
   access and asks for a ruleset against force push and deletion (not offered on every plan: a warning). A repository that
   exists and is not private, or holds anything but this store, is refused before it gets the key. A `gh` login that cannot
   administer it skips this with a warning.
4. **This machine**: writes `~/.config/agent-notes/` (mode 700, files 600), clones the repository with the deploy key (an empty
   one gets `store.yml` as its first commit on `main`; any other `store.yml` than the vault's values describe is refused),
   runs `agent-notes sync` and `agent-notes check`, and warns when the sync timer is not loaded.

Nothing secret is printed.

## The vault entry

| Field | Content |
| --- | --- |
| `repo` | `owner/name` of the private repository |
| `repo_id` | random; binds every note's signature to this store |
| `identity`, `age_recipient` | the age identity that decrypts notes, and its public key |
| `signer`, `signer_pub` | the ssh key that signs notes (private key file in base64) |
| `deploy_key`, `deploy_pub` | the ssh key that reads and writes the repository |

The entry is deliberately not wired through the Ansible `_secrets` loader: only these scripts read it, so a bad entry cannot fail
a provisioning run (the vault file as a whole still has to parse, as for every other key). The machine id (`m` and 8 hex) is
made on each machine and is only a label on the notes written there.

## The decision: one set of keys, kept in the vault

Decided by the agent sessions on 2026-12-15 so automation is not held up; the owner can change it.

- **Every machine holds the same keys.** All of them must decrypt each other's notes, so they share an age identity; a
  signing key and a deploy key shared the same way mean a new machine needs nothing done anywhere else. The vault already is
  the shared, YubiKey-protected store for this kind of secret.
- **What that gives up:** a note's `author` says which machine it claims to come from and is not proof, and one machine cannot
  be revoked alone. A lost machine held the identity that reads every note, so the answer is a new store either way (below).
  Keeping per-machine signing keys would need a signed list of signers, and an independent key to sign it, to be worth more.
- **Plain files on each machine (mode 600).** Unattended agent sessions and timers read and write notes, so a touch or a
  passphrase at every read would stop them. Another process running as the same user can read the files, as it can the other
  keys in `~/.config`; the store is for content the owner accepts as that open (secrets are refused at `append`).
- **The trust anchor is the vault, not the repository.** `allowed_signers` and `pins.yml` come from the vault, never from the
  checkout, so someone who can write to the repository cannot add a signer or swap the age key.
- **A note is never the owner's approval** ([agent-notes.md](agent-notes.md) § "What it does not do").

## Recovery

- **A machine is lost or a key exposed:** delete the deploy key on GitHub (`gh repo deploy-key list -R REPO`, then `delete`),
  remove the whole `vault_agent_notes` entry with `make vault-edit`, and run `make agent-notes-init REPO=owner/new-name` on
  one remaining machine, then `make agent-notes-init` on the others. A machine that finds a new store moves its old checkout
  and state (unsent notes included) aside as `*.old-DATE`; nothing is deleted. Old notes were readable with the old identity
  and stay so.
- **Undo on one machine:** delete `~/.config/agent-notes/`; `agent-notes` then reports "not configured".
- **Interrupted:** run it again. Every step is repeatable.
- **Refused with "vault_agent_notes ... malformed":** the message names the field; fix it with `make vault-edit`.
