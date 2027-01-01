# laptop-setup

Ansible workstation provisioning playbook for Fedora, RHEL CSB, and macOS (Debian secondary). Human front door: [README.md](README.md).

**Agents run no provisioning that needs a root password or a YubiKey touch** (`make all`, `check`, `update`, `system`, any sudo target);
the owner does, at the console. A chunk apply that needs neither is agent work, never an owner step, within design principles § 6
with `NOKEY=1 NOSUDO=1`.
Read [docs/design-principles.md](docs/design-principles.md) before changing roles, Make targets or hardening. Rollout design:
[docs/rollout-plan.md](docs/rollout-plan.md); undo steps: [docs/rollout-recovery.md](docs/rollout-recovery.md). The remote is public: host
facts go in the gitignored `CLAUDE.local.md`. Sessions on several machines at once: [docs/multi-machine.md](docs/multi-machine.md).

## Quick Reference

### SECURITY: config.yml template injection (SSTI)

Play 0 reads `config.yml` as data and `common/tasks/config_ssti_guard.yml` checks that dict before it becomes variables: `{{`, `{%` or
`#jinja2` anywhere in it fails the run, inside `!unsafe` values too (Jinja there would run with the play's privilege, root in Play 1).
Never load `config.yml` with `include_vars`. The guard also rejects `ansible_*`, underscore-prefixed, protected and vault-mapped keys and
control characters (SECURITY.md).

### SECURITY: never use `--start-at-task`

Nor `--step` (answering `n` skips tasks the same way; the wrapper rejects both). Either skips play-level `pre_tasks` (SSTI guard, URL
and version validation, identity assertions), so `-e` values such as `claude_install_url` could reach installers unchecked. Roles repeat
their critical assertions (tagged `always`, or deliberately untagged so `--skip-tags always` cannot bypass them) as defence in depth,
but do not rely on that: after an interruption restart the whole chunk (`make apply CHUNK=x`; `make all` is the owner's). Never call `ansible-playbook`
directly; make targets go through `scripts/verify-ansible-args.sh`. See SECURITY.md § "Ansible Playbook Safety".

### SECURITY: vault password and shell tracing

`scripts/vault-pass.sh` prints the vault password. Never run make or the playbook under `set -x` / `bash -x`: stderr would leak it into CI
logs and transcripts. The wrapper and the vault scripts disable xtrace, but do not depend on that.

### SECURITY: USBGuard first provision

`system_install_usbguard: true` (default) enforces from first start: devices present then are kept, later ones are blocked unless a rule
allows them. Before the first `sys_usbguard` run every device in use must be connected and added (`make usb-add`); blocked afterwards:
`make usb-add`, then `make apply CHUNK=sys_usbguard`. Internal devices on AMD laptops such as the ThinkPad P16v Gen 1 report `not used`,
not `hardwired`, so the base rule misses them and each needs a VID:PID rule in `system_usbguard_extra_rules` (`config.yml`; `make
usb-add` writes it). Never set `system_usbguard_whitelist` for this: it replaces the base rules. More: `references/troubleshooting.md`.

### Internal SSH git hosts

On the work profile set `ssh_work_keyscan_hosts` in `config.yml` (`{host: ..., fingerprint: "SHA256:..."}`, fingerprint verified out of
band). Omitting `fingerprint` is trust-on-first-use; a placeholder one defers seeding until the real pin is known (VPN up). Then
`make apply CHUNK=ssh_client` and `make apply CHUNK=repos`; until then those hosts and their repos are skipped. SECURITY.md § "Internal
SSH Git Host Setup".

### First time on a new machine

Steps 0-6 are in [docs/first-provision.md](docs/first-provision.md): the owner does those that need firmware, root or a touch, agents the
rest. When editing: the committed `secrets/vault.yml` stays the plaintext stub (CI rejects a real one). On Linux except RHEL CSB the system
role restarts sshd, moves it to port 722 (default) and rejects RSA/ECDSA keys: provision at the console or in tmux, never over SSH, and
without an ed25519 or `sk-ssh-ed25519` key in the vault or `authorized_keys` the owner is locked out.

### Make targets

`make check` and `make all` log to `~/.cache/laptop-setup/logs/` (`check-latest.log`, `all-latest.log`).

```bash
make state [QUICK=1] [JSON=1]  # no-root per-chunk applied/pending/dirty/unknown; saved to ~/.local/state/laptop-setup/state.json
make state-summary          # the last saved result and its age, no scan
make machines [HAS=commit] [CHUNK=x]  # applies on each machine; also publishes this one's to the notes store; docs/agent-machines.md
make owner-todo [JSON=1] [FAST=1] [COUNT=1]  # only what the owner must do (root, touch, SSO), checked live (about 1 min; FAST: cached); docs/owner-todo.md
make status                 # chunks on/off and needs: none, key, root or both; group_vars/all/rollout.yml
make plan CHUNK=x           # preview one chunk (--check --diff, NOKEY/NOSUDO); all: make check (owner)
make apply CHUNK=x [NOKEY=1] [NOSUDO=1]  # apply one enabled chunk (high-risk ones need a typed name and a terminal); NOKEY skips secret tasks with no vault password helper, NOSUDO skips root-only (become) tasks (a later sudo run applies them; NOSUDO is refused for sys_*, nosudo:false)
make verify CHUNK=x         # smoke checks for that chunk (all enabled if no CHUNK); fails on WARN/SKIP; sys_* need sudo; exits 1 for chunks with no check (repos redhat repos_dnf; desktop on Linux): use make plan
make all | offline | minimal  # owner's: full / no binary downloads (still needs network) / dotfiles+ssh+repos, no sudo
make pull                   # git pull --ff-only keeping the encrypted vault (skip-worktree) across stub changes
make collections            # verify and reinstall vendored collections, no sudo (after pulling a collections-dist bump)
make lint                   # ansible-lint, yamllint, shellcheck, markdownlint, check-vars-sync, script integrity
make syntax-check | shellcheck | markdownlint | commitlint | check-vars-sync
make test-scripts           # hook tests + scripts/test-*.py suites, in parallel (JOBS=1: serial)
make gate                   # lint + syntax-check + check-vars-sync + test-scripts side by side (once per batch of branches, see Testing and CI)
make test                   # shellcheck + test-scripts + test-poller + Podman molecule scenarios
make ci                     # lint + syntax-check + all non-VM tests (adds macOS); make test-vm needs bootstrap-test
make test-fedora | test-rocky | test-debian | test-macos | test-container | test-packages-binaries  # one molecule scenario each
make smoke-test | smoke-test-user | smoke-test-container   # host | no sudo | distrobox
```

Targets that need root, a YubiKey touch or a login are the owner's, including `check`, `update`, `system`, `usb-add`,
`aide-rebaseline`, `ssh-keys`, `github-ssh-keys`, `vault-*`, `yubikey-sync`, `fleet-sign`, `relogin`, `acli-token`,
`acli-login`, `agent-notes-init`, `calendar-access` (macOS permission prompt) and `owner-ack`
(only he answers; an answer expires after 90 days unless the entry sets
more). `make yubikey-check` and `make logins` are read-only. `make help` lists every target (preflight, bootstrap, hooks,
backup, container, test-poller, pip-lock, chrome-bookmarks, agents-report, schedule-review and the rest).

Role targets re-run one role (`make dotfiles packages ssh notes repos desktop system repos_dnf redhat containers claude codex`) and apply
all its enabled chunks without the high-risk prompt; prefer `make apply CHUNK=x` for `sys_*` and `ssh_authorized_keys`. `make repos-<group>`
runs `git_repos` for one `repo_category`. Scenario names are in `molecule/`.

## Project Structure

- **site.yml**: imports Play 0 (`pre-flight.yml`), then 3 plays (system with become, user without, container over podman). **16
  roles** in `roles/`; `common/` holds shared task files (CSB detection, failure handler, CSB report, pre-flight checks, config SSTI
  guard, become probe, git-lfs setup); `scripts/` holds preflight, smoke-test, backup, vault and test scripts; `molecule/shared/`
  holds task includes reused by scenarios, and `system-container-overrides.yml` there holds the CI-critical variable overrides for
  fedora/rocky/debian converge.
- **System role**: `roles/system/tasks/main.yml` mostly orchestrates (inline assertions for sysctl, kernel lockdown and SSH
  AllowUsers, the systemd drop-in and /etc/dbus-1/system.d scans, and login-banner deployment also live there and are edited in
  main.yml); subsystem logic goes in the per-subsystem sub-file (`sshd.yml`, `sysctl.yml`, `pam.yml`, `usbguard.yml`, ...).
  `hardening_core.yml` holds SELinux enforcement and dispatches mounts, module blacklist, sysctl, firewall, kernel lockdown and
  coredumps. Each import except `hardening_core.yml` carries its chunk tag (`sys_*`, see `group_vars/all/rollout.yml`); the six
  `hardening_core.yml` includes carry theirs. Power-stack (TLP) logic lives in `roles/system/tasks/power_management.yml`; native
  package and service behavior needs validation on the destination.
- **Packages role**: `main.yml` delegates to `install_*.yml` extractors by kind (dnf, binary downloads, tarballs, go tools, oc/opm,
  standalone binaries, brew, krew, pipx, virtualization). Add a new binary to the matching extractor; downloads are SHA256-pinned.

## Key Patterns

- **Debian** has no firewalld, USBGuard, grubby cmdline hardening, rpm-ownership pre-plant checks or unattended upgrades.
- **Profile**: `profile: work` (default) or `personal`, via `config.yml` or `-e profile=personal`.
- **become**: Play 1 has play-level `become: true`; Play 2 tasks needing root use `become: true` and `tags: [become]`.
- **is_dnf / is_apt**: booleans in `group_vars/all/vars.yml`, overridden at runtime by `common/tasks/csb_detect.yml`. Use them, not
  `ansible_pkg_mgr`, for package-manager branching.
- **CSB detection**: `csb_detect.yml` sets `csb_detected` (RHEL: fapolicyd and internal CA; Fedora: `.csb` FQDN or fapolicyd, and internal
  CA) and `needs_container_tier`: `host-only` (standard Fedora/macOS), `hybrid` (RHEL or CSB Fedora: basics on host, dev tools in
  container), `container` (CSB with fapolicyd enforcing). `csb_detected` with fapolicyd inactive is `hybrid`.
  While fapolicyd enforces (any tier) the distrobox role creates and replaces no container, `make container` included: it only uses
  one that already exists.
- **csb_rhel** (`vars.yml`): `csb_detected` and RHEL. `not csb_rhel` guards harden Fedora hybrid but skip RHEL CSB (IT owns it); `not
  csb_detected` guards skip every CSB tier (chrony and the NM `99-dns.conf` override use this; dnf-automatic uses `not csb_rhel`). Tasks
  that may fail on CSB use block/rescue to feed the CSB report.
- **Variable visibility**: role defaults are invisible to other plays; variables read outside their role live in `vars.yml` with mirrors
  checked by `make check-vars-sync`.
- **Local repo list**: repos on internal hosts go in gitignored `group_vars/all/local_repos.yml` (`git_repos_local` only; copy
  `local_repos.yml.example`); `repos.yml` holds public repos only and both concatenate into `git_repos_list`. The wrapper
  refuses untracked or ignored files anywhere in the checkout outside a short allowlist, and asks for a typed `yes` on a terminal
  when tracked files differ from HEAD (SECURITY.md § "Ansible Playbook Safety"); keep scratch files outside the checkout or in `tmp/`.
- **Config**: tracked `default.config.yml` plus gitignored `config.yml` overrides. Top-level keys: `profile`, `desktop_environment`,
  `rollout_enable`, `ssh_port` (722), feature toggles (`install_vpn`, `install_virtualization`), `repo_*` toggles and
  `container_*` settings. Its `Additional toggles` comment block documents 100+ role-default variables; read it, not this file, for
  defaults and rationale. Do not set `system_core_pattern` via `system_sysctl_extra` (toggle-managed). `containers_environment_d_enabled`
  (default false) is opt-in because it injects `DOCKER_HOST` into every graphical session; see troubleshooting.

## Commit Conventions

- `Scope: noun-phrase summary`: capitalized scope, no trailing period, at most 72 characters, body lines at most 200, always `--signoff` (`-s`).
- Scope is the primary role or file group (`Packages`, `System`, `Docs`, `Ci`, `Molecule`, `Smoke`, `Chore`, `Security`, ...); several
  roles join with `/` (`Notes/Smoke:`); `Multi:` for unrelated cross-cutting changes. The scope list is not enumerated by a hook.
- The commit-msg hook rejects past-tense and gerund first words after the colon (Added, Fixed, Adding...); use a noun phrase.
- GPG enforcement is temporarily off (`.gpg-enforcement`); hooks and CI still require signoff, hashes and secret scans (SECURITY.md).

## Vault

- One vault file, `secrets/vault.yml`; password from a YubiKey via `make setup-yubikeys`; `make vault-edit|vault-view`.
  `vault-pass.sh` is written by `scripts/write-vault-pass.sh`. Shared across machines (`make vault-share-init`,
  `vault-join`, `vault-add-key`): [docs/shared-vault.md](docs/shared-vault.md).
- **Never define `vault_*` variables in `config.yml`**: its values (`set_fact`, precedence 19) outrank `group_vars` and silently shadow the
  vault value. `common/tasks/pre_flight_checks.yml` asserts this.
- **The GRUB password hash must be vault-sourced** (`system_grub_password_enabled: true`): generate with `grub2-mkpasswd-pbkdf2`, store as
  `vault_grub_password_hash`. A PBKDF2 hash in plaintext config or CI artifacts allows offline brute force.

## Testing and CI

- Before committing run the focused `scripts/test-*.py` for the change (`.venv/bin/python3 scripts/test-X.py`) and `make lint` (`make
  syntax-check` too for Ansible changes). `scripts/push-checked.py --test scripts/test-X.py -- -u origin BRANCH` pushes only when they
  pass (a `| tail` after a test hides its exit code). Do not queue a `make gate` per branch (gates share one per-user lock): the PR's
  checks run the same suites and lint. Run it (lint, syntax-check, test-scripts and check-vars-sync in parallel) once for a batch of
  branches, cherry-picked onto current main in a throwaway branch, and split them again only if it fails. Never kill a gate that holds
  the lock.
  `make test-scripts` gives the Ansible test deadlines 300 s; `LAPTOP_SETUP_TEST_TIMEOUT=600` raises them on a busy host.
- Gates in a second worktree (one per session sharing a machine): keep it on disk, not tmpfs, since it gets its own `.venv`
  and `node_modules`. Run `make worktree-prep` there: it copies `scripts/vault-pass-ci.sh` to `scripts/vault-pass.sh` (a
  fixed dummy, mode 700, which pre-flight requires) and runs `make npm` and `make collections`, which also builds the
  worktree's own `.venv`; it refuses in the main checkout, whose `vault-pass.sh` is the real one. Never symlink `.venv` or
  `collections`: pip would install into the main checkout's venv, and verification rejects a symlinked `collections`. Run
  `make gate` in the background: a foreground command is killed after 10 minutes. Gates on one machine queue behind a per-user
  lock (`scripts/machine-lock.py`), shared by `make test-scripts` and molecule runs; `GATE_LOCK=0` skips the queue. The same
  script holds them back while memory is short, at most 30 minutes (`make` then shows `Error 75`: nothing was started); the
  wait for the lock itself has no limit. Each such job runs in a systemd user scope with memory caps (the script's docstring).
- To land a PR, run `scripts/pr-land.py N --reviewed-head SHA --base BRANCH [--repo OWNER/NAME]`. Use the full reviewed
  head SHA and the base branch seen at review. Both are optional with `--no-merge`. The helper checks both
  before and after merging. It reads classic protection and rulesets on the base and waits for every required check.
  Required checks and both aggregates must report `SUCCESS`. Use `--allow-no-checks` only for an empty rollup with no
  required checks. The helper merges only on `CLEAN`, `HAS_HOOKS` or `UNSTABLE`, polling again on `UNKNOWN`.
  It reruns failed jobs that flake (Repository Guards, Molecule, Galaxy hash fetches), merges with `--rebase` and prints
  `MERGED <repo>#N <sha>`, the sha to hand to whoever applies it on another machine. It prints what it waits for, and while a job
  is queued it cancels the PR's superseded runs. `--no-merge` neither merges nor cancels but still reruns failed jobs: to only watch,
  use `agent-wait pr N`.
- Molecule scenarios (Podman, no libvirt): fedora, rocky, debian, container, container-offline, container-offline-distrobox,
  distrobox-role, packages-binaries, ssti-guard; macos needs a macOS runner; vm needs `make bootstrap-test`. A PR runs a scenario only
  when a file it reads changes (`*_PATHS` in .github/workflows/molecule.yml, checked by `scripts/test-workflow-guards.py`):
  docs and scripts no scenario reads start none. A push to main runs all but macOS and cancels the run before it; the daily
  scheduled run runs them all.
- A new `scripts/test-*.py` suite runs in CI only once listed in the Makefile's `TEST_SCRIPTS`. A PR changing only `Makefile`,
  `site.yml` or `pre-flight.yml` runs no Molecule scenario: cover it with a focused test.
- A task file or asset added to or moved between chunks goes in the `paths` of every chunk that uses it (`group_vars/all/rollout.yml`), or
  drift is missed; in `user_paths` too only if no root task reads it. `scripts/test-machine-state.py` checks that each role file has some
  chunk, not the right one; `scripts/test-rollout.py` checks tags and `user_paths`.
- Third-party GitHub Actions are SHA-pinned; actionlint, zizmor and gitleaks are SHA256-verified binary downloads. Branch protection on
  main requires only the `All Checks Pass` / `All Molecule Checks Pass` aggregates and `Check Markdown Links` (jobs can be
  renamed or sharded if the aggregates still cover them), and not up-to-date branches: merge once a PR's own CI is green; rebase
  only on a conflict. Owner merges skip missing checks, so never merge before the aggregates report green. Force push is
  blocked; history is linear.
- Collections are vendored in `collections-dist/` with SHA256 and Python-manifest checks (`scripts/verify-collections.sh`); changing them
  follows SECURITY.md § "Ansible Collections Supply Chain".

## Machine moves and the Codex pin

Moving from the old laptop: [transfer checklist](docs/migration-checklist.md) (direct launchers: § 4). Never bump the Codex pin
(`roles/codex/files/package.json`) without the lock regeneration, review of every archive URL and integrity value, and migration tests in
[docs/auto-updates.md](docs/auto-updates.md) § "Codex install and pin".
