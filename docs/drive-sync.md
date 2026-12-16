# Drive sync for large artifacts

Status: slices 1 and 2 are implemented: the `drive_sync` role and chunk on Linux (systemd user timer) and macOS
(LaunchAgent), tokens seeded from the vault, metered-network skips (Linux), and refusal on work machines. See "Slices" at the end.

## Goal

Every machine gets the same local directory per Google account, `~/drive/<account>/`, whose contents are kept on
Google Drive. Agents put there what must outlive the machine but does not belong in Git: large binary artifacts (a
voice-model training run writes ~15 GB checkpoints), datasets, exported results, backups. Ansible sets it up; the
manual step is one browser consent per account.

Not goals: two-way sync, editing one file on two machines, Google Docs, work (Red Hat) Drive, sharing between accounts.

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
  empty or garbled marker is refused, never treated as unowned.
- Skipped: `/.pulled/**`, `*.partial` and `*.partial/**`, temp files (`*.tmp`, `*.incomplete`, `.~lock*`, `.DS_Store`),
  and secret-shaped files (`.env*`, `*.pem`, `*.key`, SSH key names `id_rsa*`, `id_ed25519*` and the like). Symlinks
  inside the tree are refused (outside the skipped paths): rclone skips them, so a file or directory replaced by a link,
  or a link to an unmounted disk, would be deleted from Drive. A symlinked account root is followed by both the scan
  and the push.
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
  pushes on any network; push by hand or unload the agent (`launchctl bootout gui/$(id -u)/com.laptop-setup.drive-sync-push`)
  while on a hotspot. A restore of this host's copy leaves `.drive-sync-restoring` until a full restore completes (a subpath
  pull never clears it), and pushes refuse while it is there, so a restore that failed halfway is never pushed over
  Drive (run the pull again). `--contimeout 60s --timeout 5m` end a hung connection;
  `--transfers 2` bounds memory to about 128 MB.
- Every refusal (empty source, quota, a gitleaks finding, gitleaks missing, a token Drive refuses, a symlink,
  a folder another machine owns) exits non-zero,
  so the push unit shows as failed (macOS: the LaunchAgent's last exit code); the smoke test reads that state, never a
  status file. A timer run skips an
  account that is not set up yet (no remote or no token), which `drive-sync-auth` reports instead.

## Accounts and credentials

- `config.yml`: `drive_sync_accounts: [<name>, ...]` (short names, e.g. `[owner, partner]`; no addresses in the repo)
  and `drive_sync_host`. Empty accounts (the default) means the chunk does nothing; rclone itself comes from the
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
then applies `drive_sync` keyless and pushes once. A keyless apply turns the push job on when a remote has a client and a
token in `drive-sync.conf` (it never turns it off; a keyed apply still decides from the vault). Run it again after a
failure: finished steps are skipped (a client this run wrote is taken out again when the vault save fails, so the
sign-in repeats). To stop pushes, set `drive_sync_oauth_enabled: false` or remove the account: removing the client
from the vault alone stops them only until the next keyless apply. On a machine whose vault already holds the client, `make apply CHUNK=drive_sync`
(one touch) writes the remote and seeds the token, and `make drive-connect` is not needed.

## macOS

Same command, same layout, same Drive folders as on Fedora, so a file pushed from one is pulled on the other
(`drive-sync pull owner <other-host>/<path>`). Differences:

- rclone, flock (discoteq's, compatible with util-linux's), gitleaks and bash come from Homebrew (`make packages`).
  The command runs under Homebrew's bash (macOS's own is 3.2).
- The push runs from the LaunchAgent `~/Library/LaunchAgents/com.laptop-setup.drive-sync-push.plist`
  (`StartInterval` 1800 s; an interval missed during sleep runs once on wake), logging to
  `~/.local/state/log/drive-sync-push.log` (last 2000 lines kept). The smoke check reads its `last exit code` from
  `launchctl print gui/$(id -u)/com.laptop-setup.drive-sync-push`.
- Machine identity: macOS has no `/etc/machine-id`; the marker hashes the hardware UUID (`ioreg -rd1 -c
  IOPlatformExpertDevice`, `IOPlatformUUID`, dashes removed and lowercased: the same 32 hex digits, so the same
  16-digit marker format). A reinstalled Mac keeps its UUID, so it needs no `drive-sync adopt`.
- Offline detection uses Python's resolver (no `getent`); metered networks are not detected (above).

## Work machines: never

Owner decision 2026-12-02: work machines never sync personal Drive, in either direction. Personal machines (the Mac,
the personal Fedora machines) push and pull; a work machine holds no Google credential for it at all. A file that a
work machine needs gets there some other way (e.g. Taildrop), never through a Google credential on it. A pull-only
mode was considered and dropped: the `drive.file` token it needs can write as well as read, so a command-level refusal
would only look like separation.

Enforced by machine type, like the other per-profile rules: with `profile: work` (the default when `config.yml` does
not set one) the role first stops and removes what an earlier personal setup deployed there (the push timer or
LaunchAgent and the `drive-sync` command), whatever `drive_sync_accounts` says, and then fails if it lists any account
("personal Drive sync is not allowed on work machines"); it runs under `make apply CHUNK=drive_sync`, and a failed run
never leaves a push running. It warns about `drive-*` sections in `drive-sync.conf` (a token there can still reach the
Drive: delete them and revoke the client) and about `~/drive`, which it never deletes. The `drive-sync-*` smoke checks
pass as "not applicable (work machine)"; `drive-sync-push` WARNs while a push timer, LaunchAgent or the command is
still there.

Red Hat's own Drive (a redhat.com account) is not configured either: whether a personal OAuth app may hold a token for
it is a question for Red Hat IT, and Workspace admins commonly block third-party apps for Drive scopes.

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
fails the push); with no accounts, or on a work machine, it passes as not applicable.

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
   laptop: nothing (no `drive_sync_accounts`).
3. First machine: `make packages` (macOS) or nothing (Fedora has rclone), `make apply CHUNK=drive_sync`,
   `drive-sync auth owner`, then `make vault-drive-token ACCOUNT=owner` (one touch).
4. Other machines: `make vault-pull` if the vault is shared, `make apply CHUNK=drive_sync` (seeds the token), then
   `make verify CHUNK=drive_sync`.
5. Try it: on the Mac `cp file ~/drive/owner/test/ && drive-sync push owner`; on the other machine
   `drive-sync pull owner mac/test`.
