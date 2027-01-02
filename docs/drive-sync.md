# Drive sync for large artifacts

Status: slices 1 and 2 are implemented: the `drive_sync` role and chunk on Linux (systemd user timer) and macOS
(LaunchAgent), tokens seeded from the vault, metered-network skips (Linux), refusal of pushes on work machines, and a
read-only pull (`drive-pull`, owner decision 2026-12-16) that work machines may use. See "Slices" at the end.

## Goal

Every machine gets the same local directory per Google account, `~/drive/<account>/`, whose contents are kept on
Google Drive. Agents put there what must outlive the machine but does not belong in Git: large binary artifacts (a
voice-model training run writes ~15 GB checkpoints), datasets, exported results, backups. Ansible sets it up; the
manual step is one browser consent per account.

Not goals: two-way sync, editing one file on two machines, Google Docs, work (Red Hat) Drive, sharing between accounts,
and anything that writes to Drive from a work machine (those only pull, read-only: "Pull-only on a work machine").

## Decision: one-way push per machine, pull on request

Each machine **pushes** `~/drive/<account>/` to its own Drive folder every 30 minutes (`rclone sync`). Another
machine's files arrive only when asked: `drive-sync pull <account> <host>/<path>`. Every Drive path has one writer, so
there is nothing to reconcile. A machine does not see another machine's new files until it pulls them.

| Option | Why not |
| --- | --- |
| `rclone bisync` | An advanced command, long in beta; its listing state needs `--resync` after errors; reported silent misses. |
| `rclone mount` | Uploads after close only, 15 GB of cache per file, reads fail offline, a kernel extension on macOS. |
| Google Drive for desktop | No Linux client and interactive sign-in only, so the Mac would behave differently from Fedora. |
| GNOME Online Accounts | Drive file access was removed in GNOME 50. |

rclone runs on both (Fedora package, Homebrew). Drive takes up to 5 TB per file and 750 GB of uploads per user per
day; rclone uploads in resumable 64 MiB chunks. Drive has no partial update: a changed 15 GB file uploads in full, and an
upload interrupted by sleep starts over on the next run.

## Layout and push rules

| Local | Drive (`<remote>` is `drive-<account>`) |
| --- | --- |
| `~/drive/<account>/` | `<remote>:laptop-drive/<host>/`, pushed by this machine only |
| `~/drive/<account>/.pulled/<host>/<path>` | a pulled copy of another machine's files; never pushed (this host: restored into the root) |

- `<host>` is `drive_sync_host`, set once per machine in `config.yml` (required once an account is listed; generic
  names such as `fedora` or `localhost` are rejected), so two machines never share a folder and a DHCP name change
  does not start a new one. The folder holds `.drive-sync-machine`, a hash of the pushing machine's `/etc/machine-id`;
  a push refuses a folder another machine owns (the same `drive_sync_host` in a copied `config.yml`), since each
  machine's push would delete the other's files. After a reinstall (a new machine-id) run `drive-sync adopt <account>` in a terminal:
  it asks you to type the host name, claims the folder and restores it; pushes refuse until the restore finishes. An
  empty or garbled marker, or a non-empty folder with no marker, is refused (point to `drive-sync adopt`), never
  claimed automatically; only a folder that does not exist yet or is empty is claimed on push.
- Skipped: `/.pulled/**`, `*.partial` and `*.partial/**`, temp files (`*.tmp`, `*.incomplete`, `.~lock*`, `.DS_Store`),
  and secret-shaped files (`.env*`, `*.pem`, `*.key`, SSH key names `id_rsa*`, `id_ed25519*` and the like). Root-anchored
  exclusions (`/.pulled/**` and the other `/...` entries) apply only at a host's root, not to subpath pulls. Symlinks
  inside the tree are refused (outside the skipped paths on push, and outside `.pulled/` on restore): rclone skips them
  on push (deleting the target from Drive) and would write through them on restore. A symlinked account root stays
  allowed for scans, pushes and restores. Local names that differ only in Unicode normalization are refused before
  pushing, naming both, because rclone would silently ignore one. `drive-sync` unsets inherited `RCLONE_*` environment
  variables on startup so flags such as `RCLONE_DRY_RUN` or `RCLONE_MAX_DEPTH` cannot alter a push or pull.
- A push refuses when the local tree holds no pushable files (excluded paths and `.gitleaksignore` do not count) but
  the Drive copy does (a wiped or re-created directory, or a new machine reusing a host name), so it cannot empty
  Drive. The way out: `drive-sync pull <account> <this-host>` restores this machine's Drive copy into the account
  root, or pick a new host name.
  Deleted and overwritten files go to Drive's trash (30 days) and file revisions, which is the undo.
- A push refuses when the Drive's free space (`rclone about`) is less than the bytes it would upload (local files missing
  on Drive or of another size, from `rclone lsjson` on both sides; deletions free nothing for 30 days), so a full Drive does not re-upload
  gigabytes every run; `--drive-stop-on-upload-limit` stops at the
  750 GB daily upload limit.
- Before uploading, a gitleaks scan (files up to 10 MB, same exclusions as the push, plus a `.gitleaksignore` at the
  account root for false positives) stops the push if it finds a secret. gitleaks comes from the packages role. Larger
  files (the artifacts themselves), the inside of archives, and what gitleaks' default allowlist skips (such as
  `node_modules/`, lock files and binary formats like `.pdf`) are not scanned, and the scan covers the files present
  when it starts (write with `.partial` names so nothing half-written lands in between).
- One push or pull at a time (`flock`; Homebrew's on macOS): the timer's run exits 0 when one is already running; a
  manual push or pull waits.
- Metered networks: a timer run is skipped (exit 0) when NetworkManager marks the default route's device metered
  (`nmcli -t -g GENERAL.METERED dev show <dev>` says `yes` or `yes (guessed)`, as for a phone hotspot); a manual
  `drive-sync push` uploads anyway. macOS: not detected. Its Low Data Mode and "expensive" interface flags are visible
  only to apps through the Network framework, with no command-line equivalent a script can rely on, so the Mac's agent
  pushes on any network; push by hand, or keep the agent off while on a hotspot: `launchctl disable
  gui/$(id -u)/com.laptop-setup.drive-sync-push`, then `launchctl bootout` of the same name (a bootout alone lasts until
  the next login; an apply leaves a disabled job off). `launchctl enable` of that name and an apply bring it back.
  An interrupted or failed restore, or a partial restore into an empty account, leaves
  `.drive-sync-restoring`.
  Pushes refuse until a full restore of this host's copy succeeds, so the next push cannot delete files still waiting to be restored.
  `--contimeout 60s --timeout 5m` end a hung connection;
  `--transfers 2` bounds memory to about 128 MB.
- Every refusal (empty source, quota, a gitleaks finding, gitleaks missing, a token Drive refuses, a symlink,
  a folder another machine owns) exits non-zero,
  so the push unit shows as failed (macOS: the LaunchAgent's last exit code); the smoke test reads that state, never a
  status file. A timer run skips an
  account that is not set up yet (no remote or no token), which `drive-sync-auth` reports instead.

## Accounts and credentials

- `config.yml`: `drive_sync_accounts: [<name>, ...]` (short names, e.g. `[owner, partner]`; no addresses in the repo)
  and `drive_sync_host`; `drive_sync_readonly_accounts: [<name>]` for pull-only access (below). Both empty (the default)
  means the chunk does nothing; rclone itself comes from the
  packages role on Fedora, Debian and macOS (Homebrew; IT's CSB backup client also relies on it on Fedora); elsewhere
  install it by hand, and until then the chunk leaves the push job off and warns.
- One OAuth client (Desktop app) in a Google Cloud project the owner keeps, publishing status **In production**:
  Testing-status clients get refresh tokens that expire after 7 days, and rclone's shared client is retired during 2026
  (checked 2026-12-02: rclone's announcement of 2026-07-06 says Google will charge for requests on the built-in client
  ID "later in 2026, following 90 days of notice", after which rclone disables it; as of the forum's last word in
  September Google had not started the notice, so it still works, but it is not something to build on).
  Scope `drive.file` (rclone sees only files it created) is non-sensitive, so the client needs no verification. All
  machines must use this one client: files are visible per account and client, and deleting the client or project
  cuts rclone off from everything already uploaded. Client ID and secret live in the vault
  (`vault_drive_oauth_client_id`, `vault_drive_oauth_client_secret`); Google treats a Desktop client's secret as not
  confidential, so the vault only keeps it out of the public repo.
- Tokens: `drive-sync auth <account>` runs the browser consent and rclone stores the token in
  `~/.config/rclone/drive-sync.conf` (0600, refreshed in place by rclone; separate from IT's backup configuration).
- Token seeding: `make vault-drive-token ACCOUNT=<account>` on the machine that consented copies that token from
  `drive-sync.conf` into the vault as `vault_drive_tokens.<account>` (one YubiKey touch; the value is never printed;
  with the shared vault active it is committed and pushed like `make vault-edit`). `make apply CHUNK=drive_sync` on
  any other machine writes it into a remote that has no token yet, so only one machine per account ever sees the
  consent screen. A token already on a machine is never replaced (rclone's refreshed copy is newer than the vault's);
  to re-seed one, delete its `token =` line and apply again. Google refresh tokens are not single-use: every machine
  refreshes its own access token from the same refresh token, so the copies keep working side by side. The flip
  side: they are one grant, so revoking the client for the account (below) cuts every machine at once, and a fresh
  `drive-sync auth` after that must be copied into the vault again.
- What protects the token: not the agent deny lists. Any agent running as the user can run `rclone` and read the
  config. The limits are the `drive.file` scope and revocation: Google Account > Security > Third-party access
  revokes the client for that account on every machine (rclone's Drive backend cannot revoke one token); deleting the
  remote from one machine's config only forgets it there. Encrypting the config would not help: the timer must
  decrypt it unattended, so an agent could too.
- A partner account: she consents on her own device, not in the owner's browser, and knows that the owner's machines
  and agents can create and read files in `laptop-drive/` of her Drive. The owner runs `drive-sync auth partner` and
  answers `n` to "Use web browser"; rclone prints an `rclone authorize "drive" "…"` command. She runs it on her device
  (rclone installed), signs in, and sends back the token it prints, which the owner pastes at the `config_token>`
  prompt. A free account has 15 GB in total, about one checkpoint, and trash and revisions count against it for 30 days.

### Creating the OAuth client (once)

1. In the Google Cloud console (owner's account), create a project, then enable the **Google Drive API** in it.
2. OAuth consent screen: user type **External**; add the `.../auth/drive.file` scope; set the publishing status to
   **In production** (Testing makes tokens expire after 7 days).
3. Clients (Google Auth Platform): create an **OAuth client ID** of type **Desktop app** and **Download JSON** into
   `~/Downloads` (Google offers no command line for this client type).
4. In `config.yml` set `drive_sync_accounts` and `drive_sync_host`, then run `make drive-connect` (below), which puts
   the client in the vault. By hand instead: `make vault-edit` to set `vault_drive_oauth_client_id` and
   `vault_drive_oauth_client_secret`, `make apply CHUNK=drive_sync`, `drive-sync auth <account>` for each account,
   then `make vault-drive-token ACCOUNT=<account>`.

### One command: `make drive-connect`

`make drive-connect [ACCOUNT=<account>] [CLIENT_JSON=<path>]` (`scripts/drive-connect.py`; the account may be left out
when `drive_sync_accounts` has one) connects a machine with the fewest owner steps: one browser sign-in and the vault
touches (one to open it, a second to sign the commit when the vault is shared). It deploys `drive-sync` if missing
(keyless apply), writes the client from `CLIENT_JSON` or the single `~/Downloads/client_secret_*.json` into the remote
(the role's keys, mode 0600; a remote that already has a client keeps it, and a different one is refused), runs
`drive-sync auth <account>` unless the remote has a token, saves client and token in one vault edit
(`make vault-drive-token WITH_CLIENT=1`, which refuses a vault holding a different client), deletes the downloaded JSON,
then applies `drive_sync` keyless and pushes once. With OAuth enabled, a keyless apply turns the push job on when a remote
has a client and a token in `drive-sync.conf`. A keyed apply uses the vault client. Run it again after a
failure: finished steps are skipped (a client this run wrote is taken out again when the vault save fails, so the
sign-in repeats). To stop pushes, set `drive_sync_oauth_enabled: false` or remove the account: removing the client
from the vault alone stops them only until the next keyless apply. On a machine whose vault already holds the client, `make apply CHUNK=drive_sync`
(one touch) writes the remote and seeds the token, and `make drive-connect` is not needed.

## macOS

Same command, same layout, same Drive folders as on Fedora, so a file pushed from one is pulled on the other
(`drive-sync pull owner <other-host>/<path>`). Differences:

- rclone, flock (discoteq's, compatible with util-linux's), gitleaks and bash come from Homebrew (`make packages`).
  The command runs under Homebrew's bash (macOS's own is 3.2).
- The push runs from the LaunchAgent `~/.local/share/laptop-setup/launchd/com.laptop-setup.drive-sync-push.plist`
  (`StartInterval` 1800 s; an interval missed during sleep runs once on wake), logging to
  `~/.local/state/log/drive-sync-push.log` (last 2000 lines kept). The smoke check reads its `last exit code` from
  `launchctl print gui/$(id -u)/com.laptop-setup.drive-sync-push`.
- Machine identity: macOS has no `/etc/machine-id`; the marker hashes the hardware UUID (`ioreg -rd1 -c
  IOPlatformExpertDevice`, `IOPlatformUUID`, dashes removed and lowercased: the same 32 hex digits, so the same
  16-digit marker format). A reinstalled Mac keeps its UUID, so it needs no `drive-sync adopt`.
- Offline detection uses Python's resolver (no `getent`); metered networks are not detected (above).

## Work machines: read-only pull, never push

Owner decision 2026-12-02: work machines never sync personal Drive. Narrowed by the owner on 2026-12-16: a work machine
may **pull** a personal Drive read-only (next section), and still never pushes to it. Personal machines (the Mac, the
personal Fedora machines) push and pull as before. Red Hat's own Drive is never configured on any machine. Writing
stays impossible by construction, not by a command-level refusal: the work machine holds only a `drive.readonly` token,
which Google itself refuses to write with (the `drive.file` token of the push side can write as well as read, which is why
a pull-only mode on it was dropped on 2026-12-02).

Enforced by machine type, like the other per-profile rules: with `profile: work` (the default when `config.yml` does
not set one) the role first stops and removes what an earlier personal setup deployed there (the push timer or
LaunchAgent and the `drive-sync` command), whatever the account lists say, and then fails if `drive_sync_accounts` lists any
account ("personal Drive sync is not allowed on work machines", which now points at `drive_sync_readonly_accounts`); it runs
under `make apply CHUNK=drive_sync`, and a failed run never leaves a push running. The cleanup never removes `drive-pull`.
It warns about every `drive-*` section in `drive-sync.conf` except `drive-<account>-ro` for an account in
`drive_sync_readonly_accounts` (a write remote, or a read-only remote that is no longer listed, can still reach the Drive:
delete the section and revoke the client) and about `~/drive` entries other than the read-only accounts' folders, which it
never deletes. A config file that is there but cannot be inspected (unreadable, or a link to nowhere) fails the run: a write
credential in it cannot be ruled out, and only a missing file counts as nothing to find. Smoke checks: `drive-sync-auth` and
`drive-sync-push` pass as "not applicable (work machine)" without read-only
accounts; `drive-sync-push` WARNs while an enabled push timer, LaunchAgent or the command is still there and FAILs while a push unit
file (timer or service under `~/.config/systemd/user`) is deployed or a push job is loaded or running, or its state cannot be read
(`systemctl --user is-active` must answer `inactive` or `failed`, so `activating` (a oneshot service starting), `active`,
`reloading`, an empty answer or an error fails; `launchctl print` must report "Could not find ..." for a missing domain (112) or service (113),
since a job can outlive its deleted files). The role's own check after
stopping the job asks the same and fails the run on anything else (with no systemd user manager there is nothing to ask).
`drive-pull-readonly` FAILs for the same leftovers, a `-ro` section that is not exactly one `type = drive` with exactly one
`scope = drive.readonly` (at most one token, no setting beyond `type`, `client_id`, `client_secret`, `scope`, `token` and
`team_drive`), a missing `drive-pull`, and an account in both lists. A config that exists but cannot be read FAILs (it never
reads as "nothing there"). On a work machine
`drive-sync-auth` and `drive-pull-readonly` also FAIL on any `[drive-*]` section that is not a configured `-ro` one (a write
remote, with or without a token), and `drive-pull-readonly` on a `drive-pull` left behind with no read-only account. The config is the one
`drive_sync_config` names. The role itself stops and disables the push timer and service by unit name (and boots the
LaunchAgent out) whether or not their files exist, and fails the run if the job is still active afterwards.

Red Hat's own Drive (a redhat.com account) is not configured either: whether a personal OAuth app may hold a token for
it is a question for Red Hat IT, and Workspace admins commonly block third-party apps for Drive scopes.

## Pull-only on a work machine

For files a work machine needs from the personal Drive (a model checkpoint, a dataset), without ever pushing. Valid on any
profile; a personal machine can use it for an account it must not write (the same name rules, and the name must not also be in
`drive_sync_accounts`).

Setup:

1. `config.yml`: `drive_sync_readonly_accounts: [owner]` (short names, as `drive_sync_accounts`; none may be in
   `drive_sync_accounts`, and `<name>-ro` may not be a `drive_sync_accounts` name). `drive_sync_host` is not needed.
2. `make apply CHUNK=drive_sync NOKEY=1` (no vault access; without the vault a keyless run leaves the rclone config alone).
   With the vault, `make apply CHUNK=drive_sync` writes the remote `drive-<account>-ro` into `drive-sync.conf`: `type = drive`,
   the vault's OAuth client and `scope = drive.readonly`. It never writes or seeds a token, and never reads
   `vault_drive_tokens` for it. If the section already exists with a token, see "A remote that existed before" below. It also
   creates `~/drive/<account>/.pulled` (0700) and deploys `~/.local/bin/drive-pull`. No
   timer, LaunchAgent or `drive-sync` command is deployed for it.
3. `drive-pull auth owner`: the browser consent, done by the owner on this machine; rclone stores the token in
   `drive-sync.conf` (0600). `drive-pull` hashes the section's refresh token before the consent and again after it; only a token
   that changed (an old one that rclone kept after "replace it?" answered `n`, or `env_auth` skipping the consent, does not
   count, and the command exits non-zero) is enrolled: it writes `~/.local/state/drive-pull/<account>.enrolled` with that hash
   (never the token). Only a token whose refresh-token hash the marker names is ever used, so a token pasted later under an old
   marker is refused too (rclone's hourly rewrite of the access token and expiry changes nothing: the refresh token is hashed,
   not the whole line). A token line that names `refresh_token` twice, or whose refresh token has a backslash, has no hash and is
   never enrolled or used (rclone's JSON reader could take another value than the check does). If you answered `y` and the
   consent still gave back the same refresh token, the command refuses with "still holds the token it had before": take out the
   `token =` line of `[drive-<account>-ro]` in `drive-sync.conf` (or the whole section), `make apply CHUNK=drive_sync`, then
   `drive-pull auth <account>` again. The consent screen needs `.../auth/drive.readonly` among the OAuth client's
   scopes (Google Cloud console > Google Auth Platform > Data Access).
4. `drive-pull pull owner <host>/<path>`: copies another machine's `laptop-drive/<host>/<path>` into
   `~/drive/<account>/.pulled/<host>/<path>`. `drive-pull status [--local]` shows each remote's state and Drive free space.
   A repeat pull of a folder adds and updates, never removes, and it **overwrites a local file of the same name without a
   backup** (rclone `copy` replaces it with the Drive copy). `.pulled` is therefore a read-only mirror: do not edit files
   there, copy them out first.

`drive-pull` has no other command (no push, sync, delete or restore) and runs rclone through one function that allows only
`lsjson`, `copy`, `copyto`, `about`, `listremotes` and `config reconnect` (for `auth`; `config show` and `dump` print tokens and
are refused), on a `drive-<account>-ro` remote, with its own `--config`, `--drive-scope drive.readonly`, `--drive-env-auth=false`, `--drive-service-account-file=`,
`--drive-service-account-credentials=` (those three options would otherwise take precedence over the token) and
`--drive-skip-shortcuts`, under `env -i` with a short list of variables (`HOME`, `PATH`, `XDG_RUNTIME_DIR`, `TMPDIR`, `LANG`,
`LC_ALL`, the proxy and certificate variables, and the display, session bus, `XDG_DATA_DIRS`, `XDG_CONFIG_HOME` and browser
variables the consent needs), so no `RCLONE_*` variable reaches it, whatever its name (`RCLONE_CONFIG_<REMOTE>_SCOPE` would
otherwise override the section). Every local check runs before Drive is contacted or
anything is authorized: an absolute path, `..`, empty or `.` parts, backslashes and control characters, a pull of a whole host
(the restore form) or of this machine's own `drive_sync_host`, a name the folder pull would leave out (see below), a symlink
at `~/drive`, `~/drive/<account>`, `.pulled` or any ancestor of them under the home, a symlink at or inside the destination.
`drive-pull auth` and every pull then require the remote to be exactly one section with one `type = drive`, exactly one
`scope = drive.readonly` line and no key beyond `type`, `client_id`, `client_secret`, `scope`, `token` and `team_drive`
(`env_auth`, `service_account_*`, `token_url`, `auth_url`, `root_folder_id` and the like can change which credentials rclone
uses), else they stop with no rclone consent or download: a section that is missing, duplicated or
scoped otherwise is repaired by the apply, never by this command. The config is read the way rclone reads it: a key and its
value are split at the first `=` or `:` (`scope: drive` is a scope line, `token: {...}` a token), blanks and comments do not
matter and keys are compared in lower case, so a second scope or type line in any spelling fails the check. Goconfig's quoting
and multi-line values are not parsed (a line that does not read as `key = value` or `key: value` is ignored). A pull
checks the destination's folders again right before it creates them, after the download.

Where a pull lands: it downloads into a private `0700` staging folder (`.stage.XXXXXX`) inside `.pulled`, checks that the
download holds no symlink and that the destination folder resolves to exactly `~/drive/<account>/.pulled/<host>/...`, and then
moves it into place (adding to an existing folder, never removing anything). The staging folder is removed on exit. A pull waits
for another (`flock`). Not covered: a short race between the final destination check and the move (someone with the user's own
write access replacing a folder by a link in between): an agent with that access could write the files itself anyway.

Single files and the filters: a folder pull leaves out the secret-shaped and temporary files the push skips (`.env*`, `*.pem`,
`*.key`, `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `*.tmp`, `*.partial`, `*.incomplete`, `.~lock*`, `.DS_Store`). A
single-file pull has no such filter run over it, so a pull whose path has any of those names after the host (the file, or a
folder on the way) is refused with a message instead, and nothing is asked of Drive.

What it can read: **the whole Drive of that account**, not only what the push side created. `drive.file` shows rclone only
its own files, `drive.readonly` shows everything. The token sits in `drive-sync.conf` (0600), so any agent running as the
user can read it and use it to read the whole Drive, not only `laptop-drive/` and not only through `drive-pull`: the read-only
scope is the limit, and revocation (below) the undo. Because the whole Drive is visible, `laptop-drive/` is found by name: a
second folder of that name anywhere in the Drive, or a folder shared with the account under it, could mix content into what is
pulled. Shortcuts are skipped (`--drive-skip-shortcuts`). Pinning the remote to the folder's id (`root_folder_id`) is a later
option, not done. Enable it deliberately, on the
machines and accounts that need it. Nothing is stored in the vault for it: no token, and only the OAuth client that the
push side already keeps there. A second machine consents on its own (`drive-pull auth`), a token is never copied between machines.

`drive.readonly` is a restricted scope, so Google is expected to show the "unverified app" screen on the consent (and an
unverified app has a 100-user cap, ample here): continue through it on the owner's own account. This is expected from how
Google treats restricted scopes, not something checked here: it has not been seen with this client yet.

The remote uses the **same OAuth client** as the personal machines (the one in the vault), so revoking the work machine's
access at Google also cuts the personal machines' tokens. **Open owner decision:** a separate read-only OAuth client (its own
client id and secret in the vault, used only by the `-ro` remotes) would let the work machine be revoked alone. It is not
built; the role and `drive-pull` would need a second pair of vault variables.

A remote that existed before: a `[drive-<account>-ro]` section that already holds a token when the role first manages it
(written by hand, an earlier try, a renamed write remote) cannot be vouched for, because the scope its token was granted is not
in the file. With a `token` under a section that is not exactly one `type = drive` and one `scope = drive.readonly` (a scope that
is missing, repeated, written with a colon or different, another type, a second token), or a section present more than once, the
role **fails** and edits nothing: delete the section by hand, revoke the client at Google Account > Security > Third-party
access, run `make apply CHUNK=drive_sync`, then `drive-pull auth <account>` (re-consent). A token under a visible
`drive.readonly` line is protected only by the enrolment marker: a scope line proves nothing about what Google granted, so
`drive-pull` refuses a token that `drive-pull auth` did not enrol on this machine (the marker
`~/.local/state/drive-pull/<account>.enrolled` is missing, or names the hash of another token), `drive-pull status` says so,
`make verify` reports the account as not authorized, and the apply warns until the owner runs
`drive-pull auth <account>`; the new consent replaces that token. The marker proves only that the token in the file is the
one that came out of a consent that ran here: it is not Google's word on its scope, and the apply warns only about a missing
marker (`drive-pull` and `make verify` also compare the hash). After the role sets the remotes up, a
second `scope` or `type` line left over (for example written with a colon, which the apply does not replace) fails the run.

Revoke: Google Account > Security > Third-party access, remove the client. The read-only remote shares the push side's OAuth
client, so this also cuts the `drive.file` remotes of the personal machines, which must `drive-sync auth` again. Then delete
the `[drive-<account>-ro]` section of `drive-sync.conf` on the work machine.
Removing an account from `drive_sync_readonly_accounts` does neither: with the list empty the role removes `drive-pull` and
warns that the section may hold a token; it never edits the section or deletes `~/drive/<account>/.pulled`.

## Sharing between accounts

Out of scope. With `drive.file`, rclone cannot see a folder the other account shares; it would need the full `drive`
scope on every token.

## Agent convention

`~/drive/README.md`, written by the role where an account is configured, carries the rules: where artifacts go, the
`.partial` then rename convention, new names over rewriting 15 GB files, push and pull, no secrets, no sharing,
cleanup. Its source is `roles/drive_sync/templates/README.md.j2`. The managed agent baseline says, in one line, to
follow it when it exists.

## Rollout

Chunk `drive_sync` (low risk, no sudo, Linux and macOS, after `agents`, requires `packages`).
`make verify CHUNK=drive_sync` checks each account has a token and the last push did not fail (a token Drive refuses
fails the push); with no accounts, or on a work machine, it passes as not applicable. With `drive_sync_readonly_accounts`,
`drive-sync-auth` also reports a `-ro` remote without a token (presence only, the value is never read) and
`drive-pull-readonly` fails on a work machine that still has a push timer, LaunchAgent or `drive-sync` command, on a `-ro`
section that is not exactly one `type = drive` with one `scope = drive.readonly` (at most one token, no other setting), and on
a missing `drive-pull`. A token that `drive-pull auth` did not enrol on this machine (no marker, or a marker for another token),
or a second token line, counts as not authorized there.

## Slices

1. This branch, Linux: rclone in the packages lists; role `drive_sync` (directories, `drive-sync.conf` remotes from the
   vault client, the `drive-sync` command, a systemd user timer); smoke checks; the README and baseline line; the
   recovery sheet. Molecule: Fedora converge (the role itself never runs rclone); the command's guards in unit
   tests, with the real rclone filters and gitleaks rules.
2. Done: macOS (LaunchAgent, Homebrew rclone and flock, the hardware UUID as machine identity); `make vault-drive-token
   ACCOUNT=<a>` copies an authorized token into the vault (as `make vault-signing-key` does) and the role seeds
   machines without one, so the partner consents once; timer pushes skip metered networks on Linux; work machines refuse
   accounts and lose an earlier setup. Verified by unit tests with stubbed macOS tools; the LaunchAgent itself needs a run on
   the Mac.

### Setting up both machines (once)

1. Create the OAuth client (above) and put its ID and secret in the vault (`make vault-edit`; shared vault: once).
2. Each personal machine's `config.yml`: `profile: personal` (the default is `work`, which refuses accounts),
   `drive_sync_accounts: [owner]` (and `partner` if wanted) and a unique `drive_sync_host` (e.g. `mac`). The work
   laptop: nothing (no `drive_sync_accounts`), or `drive_sync_readonly_accounts: [owner]` to pull (above).
3. First machine: `make packages` (macOS) or nothing (Fedora has rclone), `make apply CHUNK=drive_sync`,
   `drive-sync auth owner`, then `make vault-drive-token ACCOUNT=owner` (one touch).
4. Other machines: `make vault-pull` if the vault is shared, `make apply CHUNK=drive_sync` (seeds the token), then
   `make verify CHUNK=drive_sync`.
5. Try it: on the Mac `cp file ~/drive/owner/test/ && drive-sync push owner`; on the other machine
   `drive-sync pull owner mac/test`.
