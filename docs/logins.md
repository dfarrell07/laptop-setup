# Logins on this machine

`logins` lists every required login with `ok`, `missing`, `expiring` or `unknown` and the remaining lifetime
when exposed, one line each. A login that needs you adds what its fix asks for (`needs:`, such as a YubiKey touch),
how long a fresh login lasts, what it blocks and its recovery command (a long command shows as `relogin NAME`). An absent config directory reports
`n/a` (not set up), is excluded from counts and repairs, and needs no attention. Exit 0 means every applicable entry is ok;
exit 1 means attention is needed; exit 2 means a configuration, invocation or status-write error.
`make logins` calls the installed `~/.local/bin/logins`; first install it with the dotfiles role.

Each entry has a `blocks` text: what stops working while that login is missing (Claude sessions, reviews and PR work,
delegate codex runs, ...). `logins` prints it under `fix:` for a row that needs action; `--json` and the status file carry
it on every row. Not everything an agent signs in to has a probe: your own Chrome profiles, Bitwarden's signed-in state
and the claude.ai sign-in of the Claude in Chrome extension are not rows. Work Claude (`cwork`, delegate's
`claude:work`) runs on Vertex, so the `gcloud-adc` row is its login; Gemini is the `agy` rows.

Run `relogin` at a terminal to repair missing and expiring logins, in catalog order (VPNs first).
It first says how many logins need you and lists only those, with what each asks for; the healthy ones appear once, in the
final list. Each command runs interactively, may open its normal SSO browser, and is checked again afterward.
The final summary and status file reflect the re-checks, including unsuccessful repairs; a last
`NOT logged in:` line names what to retry. Ctrl-C skips the step that is waiting and goes on.
On Linux a browser that a step starts runs apart from the terminal, and `relogin` closes it when the last
step is done (one SSO session serves all steps). A browser that was already open is left alone.
`relogin --all` also refreshes healthy entries marked `refreshable` (currently Konflux and CI).
`relogin NAME...` checks and forces just those entries, including healthy or unknown ones, in catalog order.
`make relogin` runs the same installed command. Use the command directly for arguments.

A normal run leaves `unknown` entries for inspection; an unavailable tool or network is not proof of a
logout. Fixes use noninteractive `zsh -c`, without loading `.zshrc` or sourcing any launcher functions.
They inherit the terminal; Claude and Codex backend/API-key environment overrides are cleared.
Answer **No** when `gh auth login --git-protocol https --web` asks to store git credentials
([first-provision.md](first-provision.md) step 6). GitHub SSH, Jira and vault-backed registry recovery use this checkout's existing Make targets.
Those owner-run targets retain their usual prerequisites, including a YubiKey touch for the vault.

The shared catalog is `group_vars/all/logins.yml`. Its `logins_list` expands the catalog's entries for
existing `claude_extra_config_dirs` and `drive_sync_accounts` configuration. The dotfiles role filters
OS, profile and boolean `when.var` conditions and writes `~/.config/laptop-setup/logins.json` as 0600.
NetBird is included only on Linux work machines with `/usr/bin/netbird`; Antigravity is included when
`antigravity_enabled`. Config directories are checked on every run, so newly created homes become
applicable without rendering the catalog again. Missing required tools report `unknown`.

<!-- markdownlint-disable MD013 -->

| Name | Machines | Recovery command | Fresh login lasts | Storage |
| --- | --- | --- | --- | --- |
| `keyring` | Linux with `keyring-ctl` installed | `keyring-ctl arm --hours 1`, then `keyring-ctl disarm` however that ended (asks twice for the login password, leaves nothing armed) | Until the keyring daemon restarts or you lock it | Nothing stored |
| `netbird` | Linux work, NetBird installed | `netbird-login` | IT's SSO session, about a week | Per machine |
| `tailscale` | Linux and macOS | `tailscale up` (Linux beside NetBird: `tailscale up --netfilter-mode=off`) | Node key 180 days; disable key expiry in the admin console to never expire | Per machine |
| `gh` | All | `gh auth login --git-protocol https --web` (answer No to git credentials) | Until revoked | Per machine |
| `github-ssh` | All | `make github-ssh-keys` in this checkout | Until key removed; signing needs PIN and touch | Public registration per machine; hardware private key stays on device |
| `jira` | `acli_site` set (work by default) | `make acli-login` in this checkout | Atlassian API token: up to 1 year from creation (expiry shown on id.atlassian.com); rotate with `make acli-token`, then `make acli-login` | Recovered from `vault_acli_api_token` into the GNOME login keyring on Linux or Keychain on macOS |
| `claude` | All | `CLAUDE_CONFIG_DIR=~/.claude claude auth login` | Until its sign-in end date | Per machine |
| `claude-default-keychain` | macOS | `env -u CLAUDE_CONFIG_DIR claude auth login` | Until its sign-in end date | Per-machine default Keychain item, separate from `cper` |
| `claude-personal2` | All, when enabled | `CLAUDE_CONFIG_DIR=~/.claude-per2 claude auth login` | Until its sign-in end date | Per machine |
| `claude-dir-<basename>` | All, extra managed personal homes (basename normalized to kebab-case) | `CLAUDE_CONFIG_DIR=<home> claude auth login` | Until its sign-in end date | Per machine |
| `codex-work` | Work, when Codex enabled | `make codex` in this checkout (vault API key, YubiKey touch); `CODEX_HOME=~/.codex codex login` with `codex_work_login_enabled: false` | Until the key or sign-in is revoked | Vault-backed API key, otherwise per machine |
| `codex-personal` | All, when Codex enabled | `CODEX_HOME=~/.codex-personal codex login` | Provider-managed OAuth refresh; exact lifetime not exposed | Per machine |
| `codex-personal2` | Personal, when Codex enabled; `n/a` until `oper2` creates its home | `CODEX_HOME=~/.codex-personal2 codex login` | Provider-managed OAuth refresh; exact lifetime not exposed | Per machine |
| `grok-personal` | All, when Grok enabled; personal content only | `GROK_HOME=~/.grok-personal grok login` (`--device-auth` where no browser opens). The check only sees that `auth.json` is there | Provider-managed OAuth refresh; exact lifetime not exposed | Per machine |
| `konflux` | Work, API URL configured | `env -u KUBECONFIG oc login --web --kubeconfig ~/.kube/config <url>` | About 24 hours (cluster OAuth policy); relogin each working day | Per machine |
| `ci-registry` | All, `dotfiles_ci_registry_enabled` | `ci-login` | About 30 days (app.ci OAuth token) | Per machine; dedicated kubeconfig, configured Podman authfile |
| `registry-redhat` | Work | `make containers` in this checkout on Linux when vault registry tokens cover it; otherwise `podman login registry.redhat.io` | Registry service-account token, until revoked | Vault-backed when configured, otherwise per machine |
| `registry-redhat-machine` | macOS, `registry.redhat.io` in `containers_macos_machine_registries` (work by default; a personal Mac opts in from `config.yml`) | `make containers` in this checkout (vault registry tokens, YubiKey touch), then only if root in the machine is still not logged in: prompts for the username and token and passes the token over stdin to `sudo podman login --authfile /root/.config/containers/auth.json --password-stdin` in the machine ([Red Hat registry token](#red-hat-registry-token)) | Registry service-account token, until revoked | Vault-backed when configured; root inside the podman machine |
| `gcloud-adc` | Work, Vertex for `cwork` | `gcloud auth application-default login` | Until revoked or Google asks to reauthenticate | Per machine |
| `chrome-agents` | All; `n/a` without Chrome or before the `agents` chunk wrote the agents profile settings | `chrome-agents https://accounts.google.com/`, sign in, press Enter. On macOS the app that runs the terminal (Ghostty, Terminal, iTerm; not only Terminal.app) needs Full Disk Access to read Chrome's folder, or the row stays `unknown` and relogin skips the sign-in ([chrome.md](chrome.md)) | Until Google or your SSO signs the profile out | Chrome profile |
| `agy` | Antigravity enabled; `n/a` until `~/.gemini` exists | `agy` with `gper`'s configured launcher arguments; finish browser sign-in | Until revoked | Per-machine keyring |
| `agy-personal2` | Personal, Antigravity enabled; `n/a` until `gper2` creates `~/.gemini-per2` | `agy --gemini_dir=~/.gemini-per2` with `gper`'s launcher arguments, as `gper2` runs it: a null session bus on Linux, `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` on macOS | Until revoked | Per machine, in a file in `~/.gemini-per2`, outside the desktop keyring and the Keychain |
| `drive-sync-<account>` | Linux, configured Drive accounts | `drive-sync auth <account>` | Until revoked (refreshes itself) | Per-machine OAuth grant; shared OAuth client configuration is vault-backed |

<!-- markdownlint-enable MD013 -->

Paths in the rendered list follow the configured Claude/Codex homes. Work Codex (`owork`) is signed
in with `vault_codex_api_key` by `make codex`, so `codex-work` is repaired that way. Jira (`acli`) is a required machine login when
`acli_site` is set, recovered from `vault_acli_api_token` with `make acli-login` (YubiKey touch).
Their existing smoke checks remain part of chunk verification. Host registry vault authentication runs
only on Linux; macOS uses the manual Podman command for the host client. On macOS, rootful pulls and
builds run as root inside the podman machine, which the host login does not reach: the containers role
logs root there in to each vault registry listed in `containers_macos_machine_registries` (work by
default; a personal Mac opts in from `config.yml`), writing `/root/.config/containers/auth.json`, which
survives VM restarts. `registry-redhat-machine` checks it with `podman machine ssh` and never starts the
machine: a stopped or unresponsive machine is `unknown`. The personal2 entries (`claude-personal2`,
`codex-personal2`, `agy-personal2`) render only where their homes are enabled, which is personal machines.

Enable CI with `dotfiles_ci_registry_enabled: true` in `config.yml`. The dotfiles role installs the
standalone `ci-login` executable when enabled and removes it when disabled. macOS installs Homebrew's
[openshift-cli formula](https://formulae.brew.sh/formula/openshift-cli) for work or CI-enabled machines.
If `oc` is absent, CI reports `oc not installed: make packages`.
The role writes CI connection settings separately to `~/.config/laptop-setup/ci-login.json` (0600),
so `logins_disabled: [ci-registry]` leaves interactive CI login configured. Disabling CI itself removes
both the executable and these settings. `ci-login` reuses a working session only when its current-context
cluster server matches the configured server; `ci-login --refresh` forces browser SSO. `relogin` requests
fresh SSO automatically for CI fixes, including early refresh with `--all`. It pipes the token through
stdin to every configured registry, never through argv or a log. The default kubeconfig is
`~/.kube/ci-config` (`CI_KUBECONFIG` overrides it); Konflux uses `~/.kube/config`.
Override `dotfiles_ci_api_url` and `dotfiles_ci_registries` to change the server and registry list.
CI checks and `ci-login` both use `containers_auth_file` when configured, including with the Docker link disabled.
CI checks every configured registry's local Podman login; they do not verify image-pull authorization.
Registry checks read local JSON only and never execute Podman or credential helpers. Helper coverage in
`credHelpers` or `credsStore` reports `unknown` with `credential helper`, taking precedence over `auths`
placeholders in the same file. Otherwise an `auths` entry reports `ok`, including URL-form Docker keys.
An explicit `authfile` takes precedence over `REGISTRY_AUTH_FILE`; either selects only that file.
Otherwise checks search `${XDG_RUNTIME_DIR}/containers/auth.json` (when set),
`${XDG_CONFIG_HOME:-~/.config}/containers/auth.json`, then `${DOCKER_CONFIG:-~/.docker}/config.json`,
stopping at the first matching entry or helper. Missing entries report `missing`; unreadable or malformed
files report `unknown`.

On Linux, GitHub CLI, GitHub SSH registration and Jira (`acli`) probes first read the default Secret Service
collection's `Locked` property over D-Bus (`busctl`, or `gdbus` as a fallback). A locked keyring reports
`unknown` with `keyring locked`; an unavailable lock check reports `unknown` with `keyring status unavailable`.
Neither case invokes `gh` or `acli`, which could otherwise open an unlock dialog even with stdin closed.
The GNOME login keyring is unlocked by PAM at password login; a fingerprint or autologin session may
leave it locked. Jira status must report authenticated for the exact configured site; account details
and raw status output are never printed or written to the status file.
This applies to plain `logins`, status files and smoke checks; macOS Keychain checks are unchanged.

## Locked keyring after a crash

Cause (found 2026-12-09): gnome-keyring 50.0 aborts (`SIGABRT`, `coredumpctl list gnome-keyring-daemon`; journal:
`gkd_secret_service_get_pkcs11_session: assertion 'client' failed`, then a GLib-GIO `error != NULL` assertion). A new
D-Bus connection whose first message is `Properties.Get` races the daemon's registration of that client; when the
property read wins, the getter returns NULL without an error and GLib aborts (upstream gnome-keyring issues 190, 194,
195, 203 and 206; fixes unmerged, no newer Fedora package). Our own probes were the trigger: every `gh` call, `acli`
guard, `keyring-ctl`, `make logins` and smoke check ran `busctl get-property ... Locked`, and several agent sessions
polled `gh` every ~20 s. Reproduced on the ThinkPad: 400 `get-property` calls (8 in parallel) killed the daemon with
the same signature; 1600 `Properties.GetAll` calls (parallelism 8 and 16) did not, because `GetAll` skips a NULL getter.
So every probe now uses `Properties.GetAll` and matches `"Locked" b true|false` (never `get-property`; a test keeps
it so). `gh`'s own Secret Service calls are not ours to change. D-Bus starts a replacement at once, but only PAM can
hand it the login password, so the login keyring stays locked until someone types that password at the console.
Meanwhile `gh`, `acli` and the checks above fail.

`gh` now says so and fails fast (agents stop instead of retrying). To get unlocked without the console:

```bash
ssh -t <host>
keyring-ctl arm          # asks twice for the login password; --hours N (at most 720) sets how long it is kept (default 168)
```

Without a terminal (`ssh host keyring-ctl arm` lacks `-t`, so a typed password would echo) it refuses unless given
`--stdin`. `arm` cannot check the password while the keyring is unlocked: a typo is found at the next crash, when the
stored password is rejected by freshly started daemons and is dropped (with a notification), and the keyring stays locked
as before. A restart that did not go cleanly (the old daemon would not stop, a stock daemon took the name first) is not
taken for a wrong password: the key stays armed. Recoveries are serialised by a lock in `$XDG_RUNTIME_DIR`.

`arm` keeps the password in the kernel user keyring (memory only: gone at reboot, at the deadline, and on
`keyring-ctl disarm`) and unlocks a locked keyring at once. While armed, the `keyring-watch` user service restarts any
later locked replacement the way PAM does (`gnome-keyring-daemon --login`, password on stdin; the service uses
`KillMode=process` so the unlocked daemon survives a watcher restart). A password that fails disarms itself, so a changed
password does not loop. `keyring-ctl status` shows both states. A login keyring you locked on purpose while armed is
unlocked again by stopping the running daemon (SIGTERM) and starting a new one with the password, at the next watcher start
or change of the Secret Service owner; that restart drops sessions other clients held on the old daemon.

Risk, so arming is the owner's choice and never automatic: any process running as you can read the key, including
coding agents and anything they run, and the login password may also be the sudo password. The unlocked keyring is
already open to those processes through Secret Service, which is why the key is left readable by them. The Claude
policy denies `Bash(keyctl *)` as a speed bump only: it does not stop `bash -c`, a script, or another harness.
`keyring-ctl disarm` as soon as you are back at the console. Unarmed, `keyring-watch` does nothing and nothing here
weakens the stock keyring.
GitHub status uses token-free JSON so TLS, certificate and rate-limit errors report `unknown`,
while definite authentication failures report `missing`, even though `gh` exits zero for JSON account errors.

A claude.ai sign-in ends on a fixed date, however much it is used: the Claude rows take `loginExpiresAt` from
`claude auth status --json`, warn before it and report `missing` after it. Where Claude gives no such date they report
what the command's exit code says.

The `keyring` row asks only for the default collection's lock state. While it is `missing`, the `gh`, `github-ssh` and
`jira` rows report `unknown` without calling their tools; it is first in the catalog so `relogin` unlocks before them.

The `chrome-agents` row asks whether the agents' Chrome profile ([chrome.md](chrome.md)) holds a signed-in Google
account: on a work machine one of `agents_chrome_work_domains` when it lists any, on a personal one an
account outside them. It reads Chrome's `Local State` and that
profile's `Preferences`; no address is printed or stored. It cannot tell an expired web session from a live one.

Expiry warnings default to five days (`warn_days` per entry, including fractions); the Claude rows warn seven days ahead.
Konflux warns below six hours (`0.25` days); remaining lifetimes under two days are displayed in hours. OpenShift expiry uses the current token's
OAuthAccessToken creation time plus `expiresIn`; access denied or unsupported token formats leave the
login ok with `expiry unknown`. The token is hashed in process to form the API resource name; neither
value is printed, passed in argv, or included in the status file. The resource name is sent only in
the JSON request on `oc get -f -` stdin. A zero `expiresIn` means no absolute expiry.
Tailscale uses `Self.KeyExpiry`; an absent/zero expiry means never expires. Its 180-day default and
[disabling key expiry](https://tailscale.com/docs/features/access-control/key-expiry) are documented by
Tailscale. Plain `tailscale up` can preserve an existing, expiring key: re-checks will still show it.
From a local console use `tailscale up --force-reauth` (plus `--netfilter-mode=off` beside NetBird) to
renew early; this can interrupt the VPN. Tailscale is therefore not marked refreshable by `--all`.
The CI documentation describes [monthly token expiry](https://docs.ci.openshift.org/how-tos/use-registries-in-build-farm/).
Other lifetime text describes expected policy, not a guarantee: IT controls NetBird's session duration,
and refresh tokens can be revoked or require fresh authentication. No tool here proves those lifetimes.

Checks run concurrently with at most six workers and display in catalog order; recovery commands
remain strictly sequential. Probes have closed stdin (except the OpenShift resource request),
captured/discarded output and a timeout (20 seconds by default, 60 for Antigravity).
Antigravity's guarded `/usage` probe clears DISPLAY, empties WAYLAND_DISPLAY, sets BROWSER to a failing
stub and prepends failing browser launchers to PATH. Private stub directories remain for delayed
browser children. It kills the probe's process group as soon as usage with `%` or `Authentication required`
arrives on either output stream. Drive sync checks local grant presence, as its smoke check does,
without validating with Google. GitHub SSH compares SHA256 fingerprints of `id_ed25519_sk.pub` and
`id_ed25519_sk_backup*.pub`, the authentication keys uploaded by `make github-ssh-keys`, with
the public `users/<login>/keys` endpoint after resolving the login via `gh api user`.
One matching key is enough. It makes no SSH connection and never signs; unavailable
GitHub access reports `unknown`. Probes never run a recovery command. Network failures report `unknown`;
only definite authentication failures report `missing` for OpenShift, gcloud ADC and GitHub CLI.

## Jira (`acli`) for agents

Read with the `jira` skill, or `acli jira workitem view KEY` / `... comment list --key KEY`. The login is the owner's
Atlassian API token for `acli_site` (`redhat.atlassian.net`) and `acli_email`, auth mode `api_token`, stored by `acli` in the
OS keyring (Linux Secret Service, macOS login Keychain). The playbook logs `acli` in from `vault_acli_api_token` (`make acli-token`
stores it, `make acli-login` repeats the login); agents never read or print the token and never run `acli ... auth login`.

`unauthorized: use 'acli jira auth login'` does not mean the token expired. Check in this order:

1. **Linux, no session bus.** `acli` reaches the keyring over `DBUS_SESSION_BUS_ADDRESS`. Shells outside the desktop login
   (tmux, systemd units, ssh, agent harnesses) lack it, and `acli` then gives that error although the login is fine.
   `~/.local/bin/acli` (the `acli-session-guard` wrapper from the dotfiles role) sets the address from
   `$XDG_RUNTIME_DIR/bus` and calls the real `acli`; use it, not `/usr/bin/acli`.
2. **Linux, keyring locked** (after a gnome-keyring crash, or a fingerprint login). The wrapper then exits 1 with
   "login keyring is locked" instead of the misleading hint; the owner unlocks it at the console. Nothing an agent runs
   fixes it.
3. **macOS, never logged in.** The Keychain is usually unlocked in a Terminal session; `unauthorized` there means no login was
   ever made (`make acli-login` has not run, or its token is not in this machine's vault). The owner runs `make acli-token`
   (only if the vault has none) and `make acli-login` at the console; the second needs a key touch. Agents report it and
   carry on without Jira.
4. **A real expiry or revocation** only after 1 to 3 are ruled out: id.atlassian.com shows the token's expiry (up to one year).

A read-only check after any fix: `acli jira workitem view KEY --fields summary`. Never test with a comment or an edit.

## Background status contract

Linux has `logins.service` and `logins.timer` in the systemd user manager: at login/startup and hourly,
with persistent catch-up after sleep. macOS has `com.laptop-setup.logins`, a LaunchAgent that runs at
login and every 3600 seconds. Both run `logins --status-file --todo`, with an explicit tool PATH. Containers
do not get a scheduler; the smoke `logins` check skips them. Neither scheduler opens a login browser.

`logins --json` prints the same document that `logins --status-file` atomically writes, mode 0600, to
`${XDG_CACHE_HOME:-~/.cache}/laptop-setup/logins-status.json`. `--status-file` alone is quiet. Combining
both options writes and prints. An unqualified terminal `relogin` (including `--all`) also updates the file after its final checks.
A named run reports only its selection and leaves the complete machine status file for the hourly check;
run `logins --status-file` to update it immediately.

```json
{
  "checked_at": "2026-12-02T16:00:00+00:00",
  "logins": [
    {
      "name": "ci-registry",
      "title": "OpenShift CI and registries",
      "state": "expiring",
      "left_seconds": 97200,
      "fix": "ci-login",
      "blocks": "OpenShift CI (app.ci) queries and image pulls from the CI registries",
      "lasts": "about 30 days (app.ci OAuth token)",
      "detail": ""
    }
  ],
  "summary": {"ok": 0, "missing": 0, "expiring": 1, "unknown": 0}
}
```

`checked_at` is an ISO 8601 UTC timestamp. Each entry always has `name`, `title`, `state`,
`left_seconds` (integer or null) and `fix`; `lasts`, `detail`, `needs` and `blocks` provide display text. Negative seconds
mean expired. Null means no known absolute expiry, including a never-expiring session. `detail`
distinguishes known no-expiry from unknown expiry where available. Summary counts include every
applicable entry; `n/a` rows remain in `logins` but contribute no count. Consumers should tolerate
additional fields and use `checked_at` to detect stale data (for example after two missed hourly checks).
`logins --brief` reads that file and nothing else: the names that are
`missing` or `expiring`, and a note when the check is over 6 hours old. The machine manager ([agentd.md](agentd.md)) runs it
from its SessionStart hook. Elsewhere, inspect `logins` or the status file.
`logins --lines` reads the same file and prints one line per login that needs the owner, with the time left. It is a stable
interface for other tools (such as `tk`). Each line is `NAME (expires in N days|expires in N hour(s)|has expired|needs a login):
run relogin NAME`, with N rounded down (`1 hour` is singular). Exit codes: 0 when the check was read (empty output means
nothing is expiring), 1 when there is no readable check (file missing, corrupt, not a regular file or a bad `checked_at`;
stderr says `logins: no readable check` and stdout is empty), 2 for a missing or invalid configuration.

## Keeping todo-here in step (`logins --todo`)

`logins --todo` (the hourly scheduler runs it, no LLM) mirrors the checks into this machine's `todo-here` list
([todo-here.md](todo-here.md)), so a login that needs the owner is never a one-off message:

- A `missing` or `expiring` login gets the item `login-<name>` (`--by logins`): `--what` names the login and its state,
  `--command` is `relogin NAME` (the command `make owner-todo` shows for the login, so the two lists show it once),
  `--why` is `blocks`, and `--needs` comes from the entry's `needs` text (`browser login` by default; `root password`
  and `YubiKey touch` when the text names them; anything else is `in person`). Names that would make an ID over 48
  characters are cut and tagged with a hash.
- A login that is `ok` (or `n/a`, or gone from the catalog) has its `login-*` item cleared first, so a full list has room
  for the new ones; only items `logins` added (`by` is `logins`) are ever cleared or replaced. An `unknown` login adds
  nothing and keeps an item already there: not knowing is not a reason to ask.
- Running it again changes nothing: an item that already says the same is left alone, so its age stays true. If todo-here
  refuses a field's text, the item is added again with the generic reason and the login's name in place of its title.
  Fields come from the catalog, never from a probe's output, and todo-here is run with an argument list, never a
  shell. No secret goes in a field.
- Where `todo-here` or its spool is missing (the `agents` chunk creates the spool) it prints one line on stderr, writes
  nothing, and the exit code still reflects the logins.

The same run feeds the owner's review list ([agent-review.md](agent-review.md)), which all machines share, so a login
needed on any of them shows in one place. A `missing` or `expiring` login gets a `step` item whose ID names the machine
and the login; the run that finds it working, or gone from the catalog, resolves it. An open item is left alone until
its recheck date passes, and an item the owner declined is not added again. This is best effort: where the list is not
set up ([agent-notes.md](agent-notes.md)), nothing is written and only `todo-here` has the step.

## Expiry notifications (`notify`)

The todo-here and review lists only help when the owner looks at them: in December 2026 a Claude sign-in ended unnoticed and
stopped every agent session for about a week. A catalog entry with `notify: true` (the Claude rows, with `warn_days: 7`) therefore
also raises a desktop notification from the same hourly `logins --todo` run, naming the time left and `relogin NAME`
(`notify-send` on Linux; macOS `osascript` `display notification`, unverified there). It is sent once when the warning window opens,
every 12 hours (urgent) under two days, and daily once the sign-in has ended, until a check finds it working. Only a login
this check saw working, or already warned about, gets the "ended" notice; one that was never working stays the todo list's business.
Notified times are kept in `${XDG_CACHE_HOME:-~/.cache}/laptop-setup/logins-notified.json`; a notice that could not be shown
(no notifier, no session) is tried again at the next check. Texts come from the catalog and the time left, never from a probe.
The `todo-here` item (`login-claude`) and the `make owner-todo` row appear at the same moment and show the same command.

## Red Hat registry token

`registry.redhat.io` takes a registry service account, not your Red Hat login. Create or look one up at
<https://access.redhat.com/terms-based-registry/> (Registry Service Accounts): the username looks like `1234567|name` and the
token is shown on the account's page. Podman pulls on Linux and `registry-redhat-machine` on a Mac use it.

To be asked for it never again, put it in the vault once (`make vault-edit`, a YubiKey touch). The vault is shared by every
machine, so one entry serves the Linux laptop and the Mac:

```yaml
vault_registry_tokens:
  - registry: registry.redhat.io
    username: "1234567|name"
    token: "the service account token"
```

Then `relogin registry-redhat-machine` (or `make containers`) on the Mac reads it and needs only the touch and PIN; `relogin`
asks for a username and token only when `make containers` leaves root in the podman machine logged out: the vault has no
`registry.redhat.io` entry, the entry's token is wrong or revoked, or the touch or PIN was not given (the lines above the
prompt say which; `make containers` prints a warning for a bad token).
A personal Mac lists `registry.redhat.io` in `containers_macos_machine_registries` in
`config.yml`; its `containers_registry_login_hosts` stays empty and is not consulted for the machine login.

## Add or customize a login

Add one entry to the catalog in `group_vars/all/logins.yml` (the `_logins_catalog` entries feed
`logins_list`), then apply dotfiles. Keep order as recovery order. An entry uses these fields:

```yaml
- name: example
  title: Example CLI
  kind: command
  args:
    argv: [example, auth, status]
  fix: example auth login
  blocks: What stops working without it (shown with the fix and put in the todo-here item)
  lasts: until revoked
  refreshable: false
  warn_days: 5
  notify: false  # also raise a desktop notification while it is expiring (default false)
  when:
    os: [Linux, Darwin]
    profile: [work, personal]
    var: example_enabled
```

All `when` fields are optional and combined with AND; `var` names a boolean config variable that
must be true. Available kinds are `command`, `claude`, `codex`, `oc`, `podman-registry`,
`podman-machine-registry`, `tailscale`, `netbird`, `gh`, `github-ssh`, `gcloud-adc`, `agy`, `rclone`, `keyring`
(no args) and `chrome-profile` (`data_dir` and the claude role's `settings` file).
`command` takes an argv array and expects exit 0; exit 75 denotes an inconclusive check.
`args.timeout` overrides the probe timeout. Claude/Codex use
`config_dir` (omitted for the default environment); oc uses `kubeconfig`, `server` and optional
`registries`; registry checks use `registry`; both accept an optional `authfile`. The registry catalog
uses `containers_auth_file` when defined, and its repair command writes the same file.
`podman-machine-registry` uses `registry` and `machine`. `agy` accepts `config_dir` and
`isolated_keyring` (a null session bus, as `gper2` uses).
Rclone uses `config` and `remote`.

For a single machine, use `logins_list_extra: []` in `config.yml` with the same entry form. Names must
be unique kebab-case IDs; provisioning rejects duplicates with a clear error. The tool tolerates an
older duplicate catalog by warning and skipping later copies. `logins_disabled: [example]` removes names, including extra/generated
entries. Args are serialized as JSON data and home-relative paths are expanded during rendering;
quote paths in the shell `fix` string yourself. Fixes must be executables, not interactive aliases or
functions. Keep credentials out of entries, commands and args; login tools own their credential stores.
