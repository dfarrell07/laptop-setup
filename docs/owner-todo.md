# owner-todo: what still needs the owner

`make owner-todo` lists only what an agent cannot do: a root password, a YubiKey touch, a browser or SSO login, a reboot, a
decision. The user story: run it, run the first command it shows, run it again, and get an accurate, shorter list each time.

Agents on any account on the machine can also add their own items (a health agent's "restore the YubiKey backup slot")
with `todo-here add`; `make owner-todo` (to be renamed `make todo-here`) shows them beside the chunk steps, after the logins (a
`login-NAME` item from this account for a login already listed shows once, and so does any item of the owner's own account whose
command (a leading `cd DIR &&` ignored) is that of a listed step, its text kept as a note; an item of the owner's own account
whose command is exactly a listed login's catalog fix (`ci-login`, `drive-pull auth owner`; not `echo ci-login`, not with more
arguments, not quoted or after `||`, not flagged unpasteable, not for another machine) replaces that generated login row, so the
login is asked for once, with the item's reasons; an unreadable queue is a "Can't tell" line). A queued command that cannot be
pasted as it stands gets a `WARNING, fix the step` note: empty, naming the stale
`~/src/dfarrell07/laptop-setup` clone, prose such as "(only if ...)" or "see ..." (not for a browser step, whose command may be a page
and an instruction), or a `make` target with no `cd` into a checkout.
Commands, safety model and limits: [todo-here.md](todo-here.md).

## How it worked before this design (steps 1 and 2 replace it)

- It reads `machine-state.py report --quick --json`: the per-chunk stamps in `~/.local/state/laptop-setup/applied/*.json` plus a
  cached smoke-check run, and `logins --json`.
- A chunk is listed when its state is PENDING or DIRTY, or when its last successful apply was a `NOSUDO=1` or `NOKEY=1` one and
  the catalog says the chunk needs root or the key. Chunks with no recorded state are only counted.
- Weak points: the stamp says that tasks were skipped, not which, nor whether they would change anything. The 4-hourly
  auto-apply and every agent apply use NOSUDO/NOKEY, so they re-mark a chunk pending after the owner's full apply. `--quick`
  trusts a cached smoke run, so most chunks are UNKNOWN. Logins are the only live probe. Reboots, `make usb-add` and "quit
  Chrome first" are not tracked at all.

## Design

### Model

An **owner step** is the smallest thing only the owner can do: `id`, `kind` (`chunk`, `login`, `action`), `needs` (root,
key, sso, console, reboot, decision), `command` (exactly what to type), `why`, `after` (ids that must be done first) and a
**live probe**. Every run recomputes each step as `done`, `todo` or `unknown` from the machine as it is now. Nothing is stored
as "the list".

### What a chunk step asks for

- The key counts only where the apply would read the vault: a chunk marked `secrets` whose one-chunk apply selects no vault
  field with this machine's settings (`rollout.needs_key`; `agents` on a `personal` profile has no API key or Jira token)
  asks for no touch, so an agent applies it. `make status` shows the same in its needs column. Every vault read needs a
  touch (the slot is programmed with touch required); there is no "key inserted only" step.
- Only the root part left (the key part current, no failing check, including checks a listed login covers) in a chunk other than `sys_*`
  (their GRUB tasks are both secret and root): the command carries `NOKEY=1` and asks for the password alone.
- Only the key part left (the root part current, no failing check, including checks a listed login covers) in a chunk that can run without
  sudo (not `sys_*`, not `nosudo: false`): the command carries `NOSUDO=1` and asks for the touch alone. Both rely on no task being both
  secret and root-only in a chunk that can run without sudo (the Play 2 roles), which `scripts/test-keyless.py` checks.
- A login's step says what its fix asks for (`needs` in `group_vars/all/logins.yml`; a browser sign-in unless it says
  otherwise): `make acli-login` reads the Jira token from the vault, and `make containers` asks for the password on Linux.
  Its command is `relogin <name>`, which runs that fix in the terminal and checks the login again, so a long fix (the
  podman machine's registry login) is one short step.
- Known gap: a changed vault (`make vault-merge`) does not make any chunk pending; apply the chunks that read the changed
  field by hand.

### Evidence for a chunk step, strongest first

1. **Failing live checks.** The chunk's smoke checks (`verify` in `rollout.yml`) are run fresh and without root. A FAIL or WARN
   makes the step `todo` and names the check ("sys_mounts: shm-hardening, home-nosuid").
2. **Capability stamps.** The apply stamp gains `last_root_success` and `last_key_success`: the last successful apply that did
   not skip the `become` and `secret` tags. A NOSUDO or NOKEY run never overwrites them. It also gains `last_root_failure` and
   `last_key_failure`: an owner apply (one that did not skip that part) that failed, kept until the next full success, so a
   later agent apply cannot hide it. A run of part of the chunk (`make claude`) never clears it. A failed `make all` marks every
   chunk it covered, which is conservative: rerun the chunks, or let their passing checks and a full apply settle them. A stamp
   rewritten by an older checkout drops these fields; until every checkout is current, such a rewrite can hide a failure.
   A chunk's root part is pending, with a reason, when:
   - `never`: no full apply is recorded, the commit is unknown, or a full apply failed after the last success;
   - `owned`: a file in the chunk's `paths` changed since (checked first, so a config change never hides it);
   - `config`: `config.yml` changed since the last full apply, and no file of the chunk did;
   - `shared`: only a file every chunk shares changed (`site.yml`, `ansible.cfg`, `common/`, `group_vars/all/*.yml`,
     `collections-dist/`), or a path that most chunks list in their catalog `paths` (at least three, and more than half: the
     pre-flight and `vars.yml` files each chunk depends on; `default.config.yml` stays the chunk's own, but a change
     there counts only when its parsed data changed: comment edits are no change).
     A path only a few chunks list is theirs: a change there is
     `owned`. Such a chunk is not
     listed while its own live checks pass, so one shared edit does not put every root chunk back on the list.
     A `config` reason is stricter: `make usb-add` or any `config.yml` setting can add work that partial checks do not see (a new
     USBGuard rule is not applied while the existing checks pass), so only full checks (`owner_checks_full`) that pass clear it.
     A chunk with no passing check cannot be cleared; for a shared-only change its line reads "only shared files changed
     (names)", which tells you it is low risk. `group_vars/all/rollout.yml` is never counted as a change.
   The same for the key. Stamps written before the change are read as: `last_success` with `nosudo` false counts as a root
   success; a missing flag counts as skipped, so the part is listed, never hidden. A full apply from a dirty tree counts as done
   (the stamp cannot say which files were dirty); the path diff still catches later edits.
3. **No evidence.** A chunk with a root or key part, no recorded apply and no failing check goes under "Can't tell", whatever
   passing partial checks say: they cannot cover tasks nobody checks. The line reads "no apply recorded here, and any checks that
   pass cannot prove its root or key tasks".

Decision: any FAIL/WARN, or a pending capability, makes a `todo`. Passing checks clear a step only when the catalog marks the
chunk `owner_checks_full: [linux, macos]` (the platforms where its checks cover every root and key task; there the chunk
needs no stamp at all); otherwise they cannot hide a task nobody checks.
A `ROOT-UNKNOWN` check (needs root to read) is not a pass: one of them keeps the whole chunk from counting as passing.

### Non-chunk steps (rollout step 3)

A small registry (`scripts/owner-actions.yml`) lists steps that are not chunk applies, each with a probe that needs no root and
no prompt: exit 0 = done, 1 = todo, anything else = unknown, 5 s timeout.

- `usb-add`: a connected USB device the USBGuard rules do not allow. Comes before `sys_usbguard`. The probe compares sysfs
  devices with the rules in `config.yml` and the defaults (what `scripts/usb-add.py` reports when USBGuard is not running); it
  never asks USBGuard, whose IPC needs root, so while USBGuard runs it says unknown, not done.
- `reboot`: the smoke check `reboot-pending`.
- `quit-chrome`: `chrome-profiles` warns while Chrome holds the profile; the step is `make apply CHUNK=chrome` after quitting.
- `drive-sync-setup`: Drive sync (`drive_sync`, docs/drive-sync.md) is enabled on a personal machine but not working: no
  `drive_sync_accounts` in `config.yml`, or `drive-sync status` says an account is not set up or not authorized. It names the
  order: OAuth client in the vault once, `drive_sync_accounts` and `drive_sync_host` in `config.yml`, `make apply
  CHUNK=drive_sync`, `drive-sync auth <account>` (browser consent), `make vault-drive-token ACCOUNT=<account>`. The probe is
  `scripts/drive-sync-setup.py`: it reads `profile` and `drive_sync_accounts` from `config.yml` and runs `drive-sync status
  --local`, which reads the rclone config's remote list and whether each remote has a token line (a token is never printed)
  and makes no Drive call. It is done only when that exits 0 and names every account as `token present`; a failing command or a
  line it does not know is "can't tell", never done. A machine whose deployed `drive-sync` is older ignores `--local` and asks
  Drive, so the probe ends "can't tell" (it stops waiting after 3 s) until `make apply CHUNK=drive_sync` is run again.
  A work profile never shows it (Drive sync is refused there by design). The
  step is a probe, not a question, so `make owner-ack` cannot clear it; a machine that does not want Drive sync sets
  `rollout_enable` in `config.yml` to a list of chunks without `drive_sync`.
- Logins keep their own catalog (`logins --json`); `unknown` stays a check, not a task.
- Probe commands run as an argument list, never through a shell, from the tracked registry or the per-machine one
  (`~/.local/state/laptop-setup/owner-actions.yml`, same format); a `python` probe is limited to `scripts/*.py` of the checkout.
  Command and reason text may not contain control characters (a command is one line), and what is printed is cleaned of them too.
  A todo-here step's reason is shown whole up to 1600 characters (todo-here's own cap), wrapped at 110 columns, so a held step can
  carry its options and recommendation.
- Decisions with no machine probe (for example the LUKS slot question) are `ask` steps the owner clears with
  `make owner-ack ID=x`, which records the answer under `~/.local/state/laptop-setup/` with an expiry (default 90 days),
  so an old answer comes back as a question.
- A login that a smoke check also reports (`podman-machine-registry-login` and the `registry-redhat-machine` login) is listed
  once, as the login.

### Where the steps are written

`scripts/owner-actions.yml` (tracked; the header documents every field) holds the steps that apply to every machine. A step
about one machine only, such as a question to IT, goes in `~/.local/state/laptop-setup/owner-actions.yml` (same format, ids
must not repeat), because the repository is public. A bad entry stops owner-todo with the file and id named. `make owner-todo
COUNT=1` prints just the number of steps left.

A step tied to a chunk that is disabled, OFF or N/A on this machine is left out, but only through `until` (the step is done once
that chunk is applied) or `for` (the step exists only for that chunk, such as `quit-chrome` for `chrome`). `before` only orders:
it never hides a step, so `reboot` is still listed on a host without `sys_remote_access`. A `for` step with `keep_na: true` stays
listed while the chunk reads N/A and is left out only when the chunk is disabled or OFF: `drive-sync-setup` needs this, because
`drive_sync` reads N/A exactly while no account is configured.

### Order and output

- Steps are sorted by the catalog order (`sys_remote_access` last, a step just before the chunk it names in `before`); a step
  whose prerequisite is not done is shown as "after: x" and never as the next command. A prerequisite that could not be
  checked still blocks: the dependent shows "after: usb-add (can't tell)" and `Next:` is the prerequisite's own command.
  A prerequisite (a step's `after`, or a step whose `before` names it) always prints above its dependents: a stable
  topological order with the catalog order breaking ties; steps that wait on each other in a cycle keep the catalog order.
- The first line is `Next: <command>`: the first step that waits on nothing. When the list is empty but something could not
  be checked (a chunk, a step, the logins tool, or the whole smoke run) it says so; "Nothing needs you" means everything was checked.
- Right under `Next:` come the `WARNING` (when the live checks did not run or are stale) and a one-line "N could not be checked"
  (when N > 0), so a long list cannot bury them; `Next:` stays line 1.
- Each line says why: the failing check names, or "changed since the apply with root on DATE (SHA)".
- A last section "can't tell" holds `unknown` steps with the command that would settle them, after the list. Nothing is hidden.

### Freshness and cost

A full `make state` takes minutes, and a smoke run costs about 30 s to start whatever it checks, so owner-todo makes one
smoke run with the checks of the chunks that have an owner part (about a minute). The result is cached for 60 s and the cache is
dropped when any of those chunks' stamps change, so a run after an apply is always fresh. `--fast` skips live checks and uses
stamps and cached results; `--json` has the same fields.

The fast forms (`--fast`, `--count`, `--brief`, `--watch`) reuse the last live results for at most 30 minutes
(`MACHINE_STATE_SMOKE_MAX_AGE`, in minutes, default 30, in `scripts/machine-state.py`), and only while the commit and
`config.yml` are unchanged. An apply drops only that chunk's results; the others stay in use. When no valid result is left, the
render prints a `WARNING` ("no recent live check result (older than 30 min, or an apply since)", with the limit in force) on the
line under the first one (`Next:`, or "Nothing is confirmed left for you ..." when the list is empty), and the count file's U
figure includes it. A plain `make owner-todo` runs the checks, but reuses its own previous run for at most 60 s
(`OWNER_SMOKE_MAX_AGE`) while no stamp has changed.

### After every command (rollout step 4)

- `make apply` and the role targets end with `owner-todo --brief` (one line: how many steps are left and the next command) when
  they ran on a terminal and the stamp step succeeded (a refused or failed stamp prints nothing); agents, CI and the
  auto-apply have no terminal and stay quiet (`LAPTOP_SETUP_QUIET=1` silences it for a pty-backed run).
  It reads cached results and stamps, prints nothing when it cannot read the state, and never changes the apply's exit code.
  It waits at most 4 s for the logins tool (a locked keyring must not stall the end of an apply); a timeout is reported as
  "Can't tell", never as clean. Each registry probe has its own 5 s limit.
- `owner-todo --count` prints the number of `todo` steps for status bars (sketchybar on macOS, the sway bar on Linux). It and
  the apply epilogue read the cached smoke results and the stamps (the `--fast` path); neither starts a smoke run, but `--count`
  still runs the step probes and, without a fresh logins status file, the logins tool (a few seconds).
- Every run that reads the live state (`make owner-todo` in any form, `--brief`, `--watch`, so the apply epilogue too) leaves
  `~/.cache/laptop-setup/owner-count` holding `N <epoch> U`: the number of steps left, when it was counted, and how many
  things could not be checked (U).
  The first two fields are the ones to rely on; more may be added after them. A status bar
  reads that file and never runs a probe itself; treat a file older than a few hours as stale. Any run of `owner-todo`
  refreshes it, an agent's included, and the dotfiles chunk schedules one: the owner-count job (a LaunchAgent on macOS, a
  systemd user timer on Linux; `roles/dotfiles/tasks/logins_scheduler.yml`) runs the main checkout's `owner-todo.py --count`
  every 15 minutes and at login, so the count never waits for someone to run it. In `--count` and `--fast` the logins come
  from the hourly logins job's status file (`~/.cache/laptop-setup/logins-status.json`) while it is under 2 hours old, so the
  scheduled count checks no login over the network; it passes `--cached-logins-only`, so with no fresh file the logins count
  as could not check instead of being checked live.
  Both bars show it as the first field: `Owner N` in yellow (`Owner ?` when nothing is listed but U checks could not tell),
  dimmed once the time written in the file is 6 hours old, absent at 0 or with no file. The sway bar gets it from `i3status-bar.sh.j2` in the
  desktop role; GNOME has no item for it (no extension is built), so there use `make owner-todo COUNT=1`.
  The same runs leave `~/.cache/laptop-setup/owner-steps` beside it, one line per step (`name`, `needs`, `command`, what it
  is; tab-separated, cleaned of control characters). On macOS, hovering on `Owner` opens a popup that lists the first six
  of those steps, each with what it is and the command to run (`sketchybar-owner.sh.j2`); i3bar has no hover, so on sway
  `make owner-todo` lists them.
  The fast forms (`--fast`, `--count`, `--brief`, `--watch`) never replace the saved `state.json`, and
  they use the newest live results of the last `make owner-todo` while no apply has changed a stamp since.
  A saved check result counts per chunk: once a chunk is applied after the run that produced it, that chunk's checks read as not
  checked. When no valid result is left, the fast forms say so and count it in U; `COUNT=1` also prints the U figure on stderr.
- `make owner-todo WATCH=1` (`--watch`) shows the list again whenever a stamp, a smoke run or an answer changes, checking every 5 s, for a
  second terminal.

### One tool on both machines

The same script runs on macOS and Linux. Probes come from the catalog (`verify`, `verify_macos`) and the registry (a step
may set `platform: linux` or `macos`). macOS-specific probes (pmset, SoftwareUpdate, firewall, sshd daemon, screensharing, mosh
firewall entries, tailscaled, podman machine registry login, acli token) are smoke checks added to the `verify_macos` lists, so
the same rules apply: no root, no touch, no prompt.

### Rollout

1. Capability stamps and the root/key pending rule (fixes the NOSUDO re-marking). Tests: stamp migration, auto-apply cannot
   re-add a step, drift re-adds it.
2. Live checks inside owner-todo, the decision table, `unknown` section, timing and cache.
3. Action registry, `after` ordering, `Next:`, `owner-ack`, `--count`.
4. `make apply` epilogue and `--watch`; macOS probes and the bar item (Mac Setup).

Each step is tested with fixtures (`scripts/test-owner-todo.py`, `scripts/test-machine-state.py`) and reviewed by a panel before
merge.
