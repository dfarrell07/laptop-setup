# YubiKeys: keeping two keys equivalent

The owner's YubiKeys are meant to be interchangeable: any one of them can open every vault and do every job a key does here. They
drift apart when a key is enrolled for one thing and not another (a vault recipient but no SSH key on GitHub, a signer in one
list only). `make yubikey-check` shows the drift; the guided fix (planned, `make yubikey-sync`) closes it.

## Check

Plug in the two keys (or name them) and run:

```sh
make yubikey-check                  # exactly two keys plugged in
make yubikey-check SERIALS="A B"    # name the serials (digits only); more than two compare all of them
scripts/yubikey-check.py --otp      # also read OTP slot 2 on macOS (see below)
scripts/yubikey-check.py --force-piv  # run the age plugin even while scdaemon or yubikey-agent runs (see below)
```

It is read-only: no PIN, no touch, and it never opens a vault. The check itself never kills or signals a process, but
`age-plugin-yubikey` does signal `scdaemon` and `yubikey-agent` to free the card. So the check does not run the plugin while one of
them is running (found in `/proc`, or with `pgrep -x` on macOS), nor when that cannot be established (an unreadable or empty
`/proc`, a listed process whose name cannot be read, no `pgrep`); `--force-piv` overrides both. One row per thing a key is used for,
side by side, with a status per key: `yes`, `NO`, `?` (not checked), `n/a` (does not apply to that key) or `info`:

| Row | Meaning | Fix when it differs |
| --- | --- | --- |
| `piv-age` | an `age-plugin-yubikey` (PIV) recipient is on the key (one `--list` call) | `make vault-add-key` (only that key in) |
| `recipients:<repo>` | in that repo's `recipients` (laptop-secrets, health, house) | `make vault-add-key`; others: `make add-yubikey` |
| `recipients:chrome-bookmarks` | the same; shown only when this checkout's file exists | `make chrome-bookmarks-keys SERIAL=<serial>` |
| `fido-pin` | a usable FIDO2 PIN is set (attempts remaining) | `make ssh-keys` |
| `ssh-sk` | this machine has the key's SSH authentication key file | `make ssh-keys` |
| `github-auth` | that authentication key is on GitHub | `make github-ssh-keys` |
| `github-signing` | the vault's signing key is on GitHub as a signing key | `make github-ssh-keys` |
| `git-signers` | the signing key is in `~/.config/git/allowed_signers` | `make vault-signing-key`, then `make ssh dotfiles` |
| `fleet-signer` | optional: the authentication key is in `agent_swarm_allowed_signers` | `make fleet-sign KEY=...` (two touches) |
| `otp-slot2` | optional: OTP slot 2 is programmed (occupancy only; the secret is not verified) | `make setup-yubikeys` (new secret) |
| `hardware` | model and firmware, information only | none |

Details: a missing, unreadable, empty or ambiguous `recipients` file shows `?`, never a silent omission. `fido-pin` is read strictly:
`NO` when ykman says `PIN: Not set` or `PIN: 0 attempt(s) remaining`, or prints a whole-line warning that the PIN is blocked,
temporarily blocked or disabled and must be changed; `yes` only for `PIN: N attempt(s) remaining` with N above 0; any other wording is
`?`. `ssh-sk` looks for `~/.ssh/id_ed25519_sk.pub` or `id_ed25519_sk_backup*.pub` with the comment `yubikey-<serial>` (never
`id_ed25519_sk_signing.pub`). The GitHub rows call `gh api --hostname github.com`; the `allowed_signers` and `config.yml` scans ignore
commented-out entries. `agent_swarm_allowed_signers` may be a block or a flow list. `make setup-yubikeys` is a full re-enrolment, so
use it only if the older HMAC helper is still in use.

There is one signing key by design: only the YubiKey that holds it can sign (docs/shared-vault.md). The two signing rows are
`yes` or `NO` for the holder, the serial in the signing key's comment (`yubikey-<serial>`), else the one serial in
`~/.config/laptop-setup/signing-yubikeys`; for the other keys they are `n/a` (`held by <serial>`), shown but never a difference.
With no signing key here both rows are `n/a`; with a signing key but an unknown holder they are `?`.

Exit status: 0 nothing wrong and everything checked; 1 a problem: a required row (`piv-age`, `recipients:*`, `fido-pin`,
`ssh-sk`, `github-auth`, and the signing rows when a signing key exists here) is `NO` on any key, even on all of them ("missing
on all keys"), or an optional row (`fleet-signer`, `otp-slot2`) differs between keys; 2 something could not be checked (a missing
tool, a busy card, `gh` not signed in, an unreadable `~/.ssh`: `?`) and there is no problem; 3 usage (fewer than two keys, a key
not plugged in, `ykman` missing). A problem is reported even when other rows are unchecked. `scripts/yubikey-check.py --json`
prints the same as JSON.

GNU make turns any failing recipe into exit 2, so `make yubikey-check` prints a last line `yubikey-check: exit N (...)` with the
script's real status and returns 2 for any N of 1 or more. A script that needs the exact code calls `scripts/yubikey-check.py`
directly. When make rejects malformed `SERIALS` (anything that is not digits) it stops before the script runs, so that last line is
not printed.

If `scdaemon` or `yubikey-agent` is running, the age rows (`piv-age` and every `recipients:*` row) show `?` with "scdaemon/
yubikey-agent is running; the plugin would signal it": run `gpgconf --kill scdaemon` (or stop `yubikey-agent`) yourself and re-run, or
pass `--force-piv` to accept that the plugin signals them. If the rows show `?` with "card busy or plugin failed", another process
holds the card: the same fix. An empty plugin listing is not "busy": the card answered, so every key is `NO` on `piv-age`. Every
recipient the plugin lists, including one in a `# Recipient:` line of its own (an alias, used only when the whole line is that
comment), must be a valid bech32 `age1...` recipient (checksum, whole bytes). A key with one that is not, such as a bare
`age1garbage`, shows `?` on `piv-age` and on every `recipients:*` row with "listing recipient not valid".

Not verified, because it needs a touch, a PIN or the vault open (the guided fix covers them): live SSH authentication with the
key, the resident credential on the key, and whether the vault actually decrypts with each key. A `yes` on `ssh-sk` only means
the public key file is here.

## Which repositories are compared

The three required `recipients` files: laptop-secrets is the vault's own checkout, found the way `scripts/vault-shared.sh` does it
(`SECRETS_DIR`, else `~/src/<dotfiles_github_user>/laptop-secrets` with the user from `config.yml`). A lone clone of another owner is
never used: with neither set, or no such directory, the row is `?` ("vault checkout not found"). `health` and `house` are found by
directory name under `~/src/*/`; two matches are ambiguous (`?`). `YUBIKEY_SYNC_RECIPIENTS=path:path` replaces the list (files matched
by directory name). A `recipients` file is read more strictly than age reads it: anything not understood makes the file `?`. Lines end
at a newline only. A line must be empty, start with `#`, or be a valid bech32 `age1...` recipient: a plain one carries 32 bytes, a
tagged or `age1yubikey1...` plugin recipient has a name of `[a-z0-9+._-]` and whole bytes with zero padding. Every `ssh-*`, `sk-ssh-*`
and `ecdsa-*` line also gives `?` ("SSH recipient lines, which are not evaluated"). A line over 8192 bytes (a comment too) or a file
over 1 MiB ("far beyond any real recipients file") gives `?`. The detail names the line number ("a line that is not understood"). A
file that is not valid UTF-8, or one that lists no recipient ("recipients file lists no recipient"), is `?` as well. Agents cannot
read `~/.ssh`, so the SSH rows are `?` for them: run it yourself.

## macOS

The same calls work: `ykman`, `age-plugin-yubikey` and `gh` come from Homebrew (`/opt/homebrew/bin` is searched after `PATH`), and
there is no `pcscd`. The Mac keeps `agent_swarm_allowed_signers` in its own `config.yml`. `ykman otp info` can raise a macOS Input
Monitoring prompt, so on macOS `otp-slot2` is `?` ("skipped") unless you pass `--otp`; that keeps the exit status at 2 on a Mac
until you do.
