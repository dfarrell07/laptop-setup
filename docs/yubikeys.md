# YubiKeys: keeping two keys equivalent

The owner's YubiKeys are meant to be interchangeable: any one of them can open every vault and do every job a key does here. They
drift apart when a key is enrolled for one thing and not another (a vault recipient but no SSH key on GitHub, a signer in one
list only). `make yubikey-check` shows the drift; the guided fix, `make yubikey-sync` (see [Sync](#sync)), closes it.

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
| `piv-age` | an `age-plugin-yubikey` (PIV) recipient is on the key (one `--list` call) | `make vault-add-key` (all keys plugged in) |
| `recipients:<repo>` | in that repo's `recipients` (laptop-secrets, health, house) | `make vault-add-key`; others: `make add-yubikey` |
| `recipients:chrome-bookmarks` | the same; shown only when this checkout's file exists | `make chrome-bookmarks-keys SERIAL=<serial>` |
| `fido-pin` | a usable FIDO2 PIN is set (attempts remaining) | `make ssh-keys` |
| `ssh-sk` | this machine has the key's SSH authentication key file | `make ssh-keys` |
| `github-auth` | that authentication key is on GitHub | `make github-ssh-keys` |
| `github-signing` | the vault's signing key is on GitHub as a signing key | `make github-ssh-keys` |
| `git-signers` | the signing key is in `~/.config/git/allowed_signers` | `make vault-signing-key`, then `make ssh dotfiles` |
| `fleet-signer` | optional: the authentication key is in `agent_swarm_allowed_signers` | `make fleet-sign [KEY=...]` (two touches) |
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

## Sync

`make yubikey-sync` reads `scripts/yubikey-check.py --json` and turns the rows that differ into a plan: ordered steps, each
naming the rows and key it fixes, the one existing make target that fixes it, what it asks of you (PIN, touches, browser) and
which keys must be plugged in. The check's answer is validated first: a dict, digit serials, only known rows and statuses, every
row the check always emits, and `differ` and `unchecked` equal to what the check's own comparison rules give for the cells, with
an exit status that fits them (so exit 0 with a `NO` or `?` cell, or an answer holding only `hardware`, is refused). Anything
else is exit 2 and nothing runs.

```sh
make yubikey-sync                      # print the plan; nothing runs, no PIN, no touch
make yubikey-sync SERIALS="A B"        # name the keys (digits only; more than two compare all of them)
make yubikey-sync APPLY=1              # walk the plan in a terminal
```

With `APPLY=1` it shows a step and asks `run? [y/N/q]` (`N` skips it, `q` stops). The make target runs with your terminal
attached and asks for its own PIN and touches; the script never sees them, never prints or logs one, and passes nothing secret
on a command line or in the environment (`MAKEFLAGS`, `MAKEFILES`, `GNUMAKEFLAGS`, `MAKELEVEL` and `MFLAGS` are removed from the
child's environment). The first check fixes the set of keys: every later check is run for exactly those serials, and a changed
or missing key is exit 3. After a step the check runs again, and the step counts as fixed only when each of its rows reads `yes`
for each of its keys in a well-formed answer; a missing cell, a `?`, a check that could not run or a different set of keys
confirms nothing. When a re-check cannot read the step's own row (a `?`, such as GitHub not answering) the run stops with exit 2
and "could not be confirmed", not as a failed fix. When that re-check exits 2 (other rows could not be checked) the step is
reported as "partly confirmed", not "fixed". "Equivalent" is declared only when the last re-check exits 0. The walk stops at the
first failure or unconfirmed row and prints the exact command to retry. The plan is rebuilt after each step, so a row that an
earlier step fixed is dropped. Without a terminal `APPLY=1` is refused (exit 3). Running it again after a full sync prints
"nothing to do" and exits 0.

Plugging. Before each hardware step the script asks you to put the keys as the step needs them, then checks with `ykman` that
the plugged serials are exactly those, after the prompt and immediately before the run; otherwise it refuses and prints the
command to resume. `make ssh-keys` needs exactly the one target key plugged in (it asks to "leave only one"); the script asks
you to unplug the others, then to plug them back in. It runs `make ssh-keys` with `YUBIKEY_SYNC=1` (no GitHub upload offer: the
next step does that after the file is confirmed) and `YUBIKEY_SYNC_SERIAL=<serial>` (the script refuses any other card plugged
in after the check; once the approved key is made, a different card at the next prompt only ends the loop with a warning). A key
whose FIDO2 PIN is blocked or "must be changed" gets the manual PIN step first, and its `make ssh-keys` step stays blocked until
you have done it and re-run. Every other hardware step (`make vault-add-key`, `make vault-signing-key`, `make ssh dotfiles`,
`make chrome-bookmarks-keys SERIAL=<serial>`) wants all the named keys plugged in: `make vault-add-key` opens the vault with an
enrolled key and picks the key to enrol itself (the lowest serial whose recipient is unlisted, else the first with no age slot),
so the steps are ordered to match its pick and the one offered first is the one it enrols. It cannot be told which key to enrol,
so once a `make vault-add-key` step was declined or left, every later one is blocked (the target could pick the declined key);
the next is offered only after the first has run. A step is never offered while a step it depends on was declined or left for
you: `make ssh-keys`, then `make github-ssh-keys`, then `make vault-signing-key`, then `make ssh dotfiles` (the signer list);
the blocked ones are listed as left for you.

Order, by dependency: `make ssh-keys` (FIDO2 PIN and SSH key, one key at a time) before `make github-ssh-keys`, then the signer
list, then the recipients: `make vault-add-key` (also fixes `piv-age`) and `make chrome-bookmarks-keys`. A FIDO2 PIN that `make
ssh-keys` cannot set (the key already has an SSH key file, the PIN "must be changed", is blocked, or the check could not read
it: a `?` cell, or any reading that is not yes or no) is a manual step: `ykman --device S fido access change-pin` for a PIN that
must be set or changed. For a blocked PIN, remove and re-insert the key and read it again (`ykman --device S fido info`: a
temporary block clears); only a block that stays needs `ykman --device S fido reset`, which wipes the key's FIDO2 credentials.
`make github-ssh-keys` uploads every local key file GitHub lacks, not only the named key's, authentication and signing: the step
lists what it will add, and when any file it would upload (a key file, or the signing key) is not held by a named key it is
shown for you and not run. The step passes `YUBIKEY_SYNC_ALLOW`, built from the same per-file list as the lines it shows (one
`BLOB NAME` entry per line, whole-entry comparison), and the script refuses, before adding anything, any file that list does not
name, any whose key changed since, and any file name with a newline, so a key file that appears or changes after the plan was
shown is never uploaded; run `make yubikey-sync` again then. `make github-ssh-keys` itself copies the files it will add into a
private temporary directory before it asks for any token scope and uploads the copies, so a file swapped during the browser step
is not the one uploaded. A signing-key scope the script asked for is dropped again on every exit path: when a removal fails or
cannot be confirmed (a network error, an answer without the scopes header, a Ctrl-C) it reads the token again and tries up to
three times. Known residual: if every try fails (a network outage that outlasts the three tries, say), `admin:ssh_signing_key`
stays on the token saved in your `gh` keyring, `gh auth status` lists it, and the script exits 1. It prints the command and writes
it to the 0600 note `~/.local/state/laptop-setup/github-scope-recovery.txt` (a fresh file that replaces any older one; a symlink
is not followed and a directory there is refused, and the message says so when the note could not be written). Run
`gh auth refresh --hostname github.com --remove-scopes admin:ssh_signing_key` once the network is back; the next run that reads
the token without the scope deletes the note. The backup key files are found under the literal `~/.ssh` (a bracket in HOME is not
glob syntax). The `health` and `house` recipients belong to other repositories (`make add-yubikey` there), so the plan shows them
and never runs
them; they stay "left for you" and the exit status is 1. Each step states its touches (`make ssh-keys` 1; `make vault-add-key`
up to 2; `make vault-signing-key` and `make ssh dotfiles` PIV PIN and up to 2 touches each; the GitHub step 0, though `gh` may
open a browser for a wider token scope); the counts are read from the scripts, not measured, and the script never runs two steps
at once.

Never offered with `y`: `make fleet-sign KEY=<that key's .pub>` (two touches, signs files; it runs only after you type the row
name `fleet-signer`, and only when the path is made of `A-Za-z0-9._/~-`, else it is shown for you). `make setup-yubikeys` (a
full re-enrolment with a new secret that can print the derived vault password) is only ever shown, never run. The age-plugin
steps (`make vault-add-key`, `make vault-signing-key`, `make ssh dotfiles`, `make chrome-bookmarks-keys`) are refused while
`scdaemon` or `yubikey-agent` runs, the same busy-card rule as the check, tested after the plug prompt and just before the run
(`gpgconf --kill scdaemon` yourself, then re-run); the script never signals a process, never passes `--force-piv` and never uses
`sudo`. If the check cannot say (its exit 2: a tool missing, a busy card, `gh` not signed in) the script reports that and stops
without guessing.

Exit status: 0 nothing to do, or every step done and the last re-check exited 0; 1 the plan is pending (plan only), or a step
failed, is unconfirmed, was declined, blocked or is left for you, or was refused (the wrong keys plugged in, a busy card); 2 the
check could not say (its own exit 2, or an unreadable answer; also when every step is done but some rows are still unchecked); 3
usage (a bad serial, fewer than two keys, a key not plugged in, a changed key set) or `APPLY=1` without a terminal; 130 a step was
stopped with Ctrl-C (its own handler finished first; nothing further runs). Like `make
yubikey-check`, GNU make returns any failing recipe as 2 and the target prints a last line `yubikey-sync: exit N (...)` with the
script's real status; `scripts/yubikey-sync.py` called directly gives the exact code. Malformed `SERIALS` (anything but digits
and spaces), an `APPLY` other than empty, 0 or 1 (compared exactly: `APPLY=1 1` is refused) or a caller-set `MAKECMDGOALS` stops
in make at parse time, before the script runs (no last line). The same `SERIALS` check guards `make yubikey-check`. It reads a
plain `SERIALS=` value raw, so a `$(shell ...)` in it is rejected and never run. An immediate assignment on the command line
(`SERIALS:=...`, `SERIALS::=...`) is expanded by make before any makefile line is read: pass untrusted values to
`scripts/yubikey-sync.py` directly, not through make.

## macOS

The same calls work: `ykman`, `age-plugin-yubikey` and `gh` come from Homebrew (`/opt/homebrew/bin` is searched after `PATH`), and
there is no `pcscd`. The Mac keeps `agent_swarm_allowed_signers` in its own `config.yml`. `ykman otp info` can raise a macOS Input
Monitoring prompt, so on macOS `otp-slot2` is `?` ("skipped") unless you pass `--otp`; that keeps the exit status at 2 on a Mac
until you do.
