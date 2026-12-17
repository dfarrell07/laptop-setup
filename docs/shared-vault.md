# Shared vault

One Ansible vault for every machine (Linux laptops, the Mac), so a secret added once (`make vault-edit`) reaches all of
them. It lives in the owner's private `laptop-secrets` repository, next to the other clones
(`~/src/<dotfiles_github_user>/laptop-secrets`):

| File | What it is |
| --- | --- |
| `vault.yml` | The Ansible vault, encrypted with a random 48-byte password |
| `vault-pass.age` | That password, encrypted with [age](https://age-encryption.org) to every enrolled YubiKey |
| `recipients` | The enrolled YubiKeys' public age recipients (`age-plugin-yubikey`, PIV), one per line |

`secrets/vault.yml` is the working copy loaded only for selected secret tasks; `scripts/vault-shared.sh` keeps it in
step. `scripts/vault-pass.sh` becomes `age -d` of `vault-pass.age`: a plugged-in enrolled YubiKey, its PIV PIN and a
touch. `NOKEY=1` skips secret tasks; chunks without secrets run keyless automatically.
`make vault-edit` still opens the vault with the key. GitHub holds only ciphertext and sees file sizes, commit times and messages.

The design follows the Health repository's: each key is its own recipient, so a key is added or dropped without
reprogramming the others, and a spare can open by touch alone.

## Set up

Before anything else on each machine: `gh auth login` (the repository is private), `make packages` (age and
age-plugin-yubikey), and commit signing working (`make vault-signing-key`, then `make ssh dotfiles`; every commit to the
shared repository is signed, a touch of the signing YubiKey).

1. **First machine, once** (the one with the current vault and a YubiKey):
   `gh repo create <user>/laptop-secrets --private --clone` (run in `~/src/<user>`), then `make vault-share-init`. It
   enrols the plugged-in YubiKey if none is listed, seals a new random password to it, re-encrypts the vault with that
   password, switches `vault-pass.sh` and pushes. The old helper and vault stay beside the originals
   (`scripts/vault-pass.sh.pre-shared.*`, `secrets/vault.yml.pre-shared`) until every machine has joined.
2. **Every other YubiKey**: plug in only that key and run `make vault-add-key` (`NOPIN=1` for a spare kept somewhere safe: touch
   only). The first use on a key makes its age slot; a key with firmware 5.7 or later first gets a PIN-protected TDES
   management key, because the plugin cannot use the factory AES one. Re-encrypting the password needs a key that is
   already enrolled; the plugin asks for it.
3. **Every other machine**: `make packages` (age and the plugin), then `make vault-join` with an enrolled key plugged
   in. A machine that had its own encrypted vault keeps it as `secrets/vault.yml.pre-shared` (and its old helper
   as `scripts/vault-pass.sh.pre-shared`): read it with
   `.venv/bin/ansible-vault view --vault-password-file scripts/vault-pass.sh.pre-shared secrets/vault.yml.pre-shared`
   (the make wrapper refuses that option on purpose), move any values only it has with `make vault-edit`, then delete
   both files. A machine can open the vault only with keys it has seen: plug in each other enrolled key once and run
   `make vault-add-key`, which records it here and changes nothing in the repository.

## Day to day

- A machine's own YubiKey SSH keys (`make ssh-keys`) reach every machine's `authorized_keys` with
  `make vault-ssh-auth-keys` (one touch; it appends the missing `.pub` lines and pushes), then
  `make apply CHUNK=ssh_authorized_keys` on each machine after its `make vault-pull`.
- `make vault-edit` pulls, edits, commits and pushes; other machines pick it up with `make vault-pull` (or their next
  `make vault-edit`/`vault-view`). `make vault-status` shows the state without opening anything.
- Plays run as before: Ansible runs `vault-pass.sh`, so a run asks for the YubiKey PIN (once per key session) and a touch.

For a per-machine vault, `make vault-merge FILE=<path> [FORCE=1] [DRY_RUN=1] [ADD_AUTH_KEYS=1]` imports a plaintext YAML fragment on tmpfs,
owned by you with mode 0600. It accepts the work git private key, registry tokens, SSH auth public keys, notes password,
Drive OAuth client credentials and Codex API key. One touch opens the vault; only key names, registry hosts and new
public-key fingerprints/comments are printed. Existing values are kept unless forced; registries merge by host and
new SSH auth public keys (they reach authorized_keys) are only listed with fingerprints unless `ADD_AUTH_KEYS=1`.
`DRY_RUN=1` previews without writing. The fragment is left untouched:
remove it yourself afterwards.

With the shared vault active the same target pulls, merges and then commits and pushes like `make vault-edit`
(one more touch for the signed commit); `DRY_RUN=1` publishes nothing, and a merge that adds nothing publishes
nothing. A file ending in `.age` (sealed to your YubiKeys, so it can travel or sit on disk) is opened with the
same key choice as the vault password into a mode-0600 file in a fresh directory under `XDG_RUNTIME_DIR` (else
`/dev/shm`); the plaintext is never printed, never written elsewhere and removed when the command ends, also on
failure (not if the process is killed outright: then it stays in that private tmpfs directory until reboot). A wrong
key, or a touch that times out, stops the command before anything is merged or published (the local clone may first be
brought up to date). The file must be a regular file (no symlink) of at most 1 MiB. `FORCE=1` here only replaces
existing values: it never approves new recipients. `.age` fragments need Linux (`XDG_RUNTIME_DIR` or `/dev/shm`); on
macOS use a plain fragment. The same works with a per-machine vault:

```bash
make vault-merge FILE=rh-git-key-vault-fragment.yaml.age
```

Keeping two keys equivalent (same vault recipients, SSH keys and signer lists): `make yubikey-check` shows the drift and
`make yubikey-sync` guides the fix, see [yubikeys.md](yubikeys.md).

## Losing a key

`make vault-remove-key RECIPIENT=age1yubikey1...` drops it and rotates: a new random password sealed to the remaining
keys and the vault re-encrypted with it (plug in a key you keep, not the one you remove). The removed key still opens
old commits, so if a key was stolen, or a machine that had the vault was compromised, rotate the secrets themselves
too (new tokens and keys, then `make vault-edit`); the new password protects only what is written after it.

Run `make vault-pull` on every machine right after a removal: a machine records the newest commit it has seen and
refuses any history without it, but one that never saw the removal could still be shown the state before it (by
someone who can force-push) and would then write new secrets under a password the removed key opens.

## Trust

- **Signatures are the trust anchor.** age does not say who encrypted a file, so anyone who can push could seal a
  password of their choosing to your keys and plant their own vault. Every command that reads the repository fetches
  first, resolves GitHub's head once, and refuses, before merging anything, unless every commit in its history is
  signed by one of your SSH signing keys (a clone made by hand is checked the same way). The keys come from
  `~/.config/git/allowed_signers`, or, on a machine without them yet, from the signing keys GitHub lists for your
  account after you confirm their fingerprints (kept in `~/.config/laptop-setup/vault-allowed-signers`). Only SSH
  signatures count. Pinning removes the trust-on-first-use step: put your signing key's fingerprint in `config.yml`
  as `secrets_signing_fingerprints: "SHA256:..."` (several space-separated; `ssh-keygen -lf <key>.pub`), and only
  keys with those fingerprints are trusted, from any source. When you rotate the signing key, keep the old public
  key in `allowed_signers` (with `valid-before`) so older commits still verify; `valid-before` and `valid-after` carry
over, but they compare the commit's own date, which its author chooses, so they are a weak limit. Only one run at a
time: the commands take a lock (`flock`; Homebrew's on macOS). The repository may hold only regular
  files (no symlinks).
- **No rollback**: each machine records the last commit it accepted and refuses a history that no longer contains it
  (a force-push back to an older signed state could bring back a removed key). A brand-new machine has no record yet:
  `make vault-join` shows GitHub's newest vault commit (date and subject) and asks you to confirm it is your latest
  change before trusting it.
- **Recipients**: anyone who can push could add their own key, and the next re-encryption would include it. Each
  machine keeps the list it approved (`~/.config/laptop-setup/age-recipients-approved`); `make vault-pull` warns when
  the list changed, and `vault-add-key`/`vault-remove-key` refuse a list with keys this machine never approved until
  `FORCE=1` (after checking `git -C ~/src/<user>/laptop-secrets log -p recipients`).
- **Failures**: `vault-share-init`, `vault-add-key`, `vault-remove-key` and `vault-edit` change nothing unless they
  push: an error, a failed signature or push, or Ctrl-C at a PIN or touch prompt puts the previous files, commit and
  helper back, so the command can simply be run again. A failed `vault-edit` keeps the edit, still encrypted, in
  `~/.config/laptop-setup/vault.yml.unpushed`.
- **No plaintext on disk**: the password moves only through pipes; the vault's plaintext appears only inside
  `ansible-vault edit` and `view`, as before.
- **CI** keeps the plaintext stub and `vault-pass-ci.sh`; nothing here changes it.

## Platform notes

- Linux x86_64 gets `age-plugin-yubikey` 0.5.0, the newest release with a Linux binary on GitHub (SHA256-pinned; upstream
  publishes no digest, so the pin is from two downloads); macOS gets 0.5.1 from Homebrew. Both read the same keys and
  files.
- `make vault-view` works offline from the working copy; changes need the network.
- The plugin talks to the key through `pcscd` (installed and enabled with the YubiKey packages).
- gpg's `scdaemon` can hold the key's smart-card interface; the plugin then fails at once with "Failed to decrypt
  YubiKey stanza" and asks for no PIN or touch. The vault commands and the vault password helper stop it before each
  use of the key (`gpgconf --kill scdaemon`; gpg-agent starts it again when gpg needs it).
- Any enrolled key opens the vault, but only the YubiKey that holds the signing key can sign the commit (another one
  fails after the touch with "invalid format"). Each machine records the serial of the key that signed
  (`~/.config/laptop-setup/signing-yubikeys`, when one key was plugged in); with ykman installed, the next commit names
  that key and waits for it if a different one is plugged in (Enter signs with the plugged-in one anyway).
- Signing asks for two secrets: the key file's passphrase, then the FIDO2 PIN set by `make ssh-keys` (not the PIV PIN
  that opens the vault). ssh reports a wrong FIDO2 PIN as "incorrect passphrase", so the vault commands name both.
- One helper, `scripts/yubikey-lib.sh`, picks the key for every decrypt (the vault commands and the generated
  `scripts/vault-pass.sh`): age gets only the identity stubs of enrolled YubiKeys that are plugged in, so it never asks
  to insert a key (`Please insert YubiKey with serial ...`, 1 or 2). A plugged-in key counts as enrolled when its stub
  is in `~/.config/laptop-setup/age-identities` or its recipient is in the secrets repository's `recipients`, so a
  joined machine opens the vault with any enrolled key. The helper holds no secret and is gitignored, so `make pull`
  rewrites it to the current version (no key, no network); `make smoke-test` FAILs `vault-helper-current` for an old one
  that still asks to insert every enrolled key. The older HMAC helper (`make setup-yubikeys`) likewise skips a plugged-in
  key whose slot 2 was never programmed, with no touch cue. Both plugged in: the first one the plugin lists, one PIN and
  touch. None plugged in: one `>>> YubiKey: plug in YubiKey <serials>` line, then it waits for one (`YUBIKEY_WAIT`
  seconds, default 300, on a terminal; Ctrl-C stops). The signing step waits the same way for the signing key, and
  `make vault-add-key` with several keys plugged in enrols the first one not yet a recipient. The next vault command
  brings an older `scripts/vault-pass.sh` up to date.
- Each step that waits on the key prints a `>>> YubiKey:` line with a bell: the plugin asks for the PIN only on the
  first use after the key is plugged in and may wait for a touch in silence.
