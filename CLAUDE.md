# laptop-setup

Ansible workstation provisioning playbook for Fedora, RHEL CSB, and macOS (Debian secondary). Human front door: [README.md](README.md).

**Agents run no provisioning that needs a root password or a YubiKey touch** (`make all`, `check`, `update`, `system`, any sudo target);
the owner does, at the console. A chunk apply that needs neither is agent work, never an owner step, within design principles § 6.
Read [docs/design-principles.md](docs/design-principles.md) before changing roles, Make targets or hardening. Rollout design:
[docs/rollout-plan.md](docs/rollout-plan.md); undo steps: [docs/rollout-recovery.md](docs/rollout-recovery.md). The remote is public: host
facts go in the gitignored `CLAUDE.local.md`. Sessions on several machines at once: [docs/multi-machine.md](docs/multi-machine.md).

## Quick Reference

### SECURITY: config.yml template injection (SSTI)

Loaded with `include_vars` (`trusted_as_template=True`), `{{ ... }}` / `{% ... %}` in a `config.yml` value would run with the privilege of
the play (root in Play 1). Pre-flight sets the values as data from the guard's parsed dict, and `common/tasks/config_ssti_guard.yml` still
rejects template markers before any task runs. Never put Jinja in `config.yml`; mark values containing braces literal with `!unsafe` (the
scan still rejects `{{` and `{%` inside tagged values):

```yaml
dotfiles_goprivate: !unsafe 'git.example.internal,pkgs.example.internal'
```

The same guard rejects `ansible_*`, underscore-prefixed, protected and vault-mapped keys and control characters (SECURITY.md).

### SECURITY: never use `--start-at-task`

Nor `--step` (answering `n` skips tasks the same way; the wrapper rejects both). Either skips play-level `pre_tasks` (SSTI guard, URL
and version validation, identity assertions), so `-e` values such as `claude_install_url` could reach installers unchecked. Roles repeat
their critical assertions (tagged `always`, or deliberately untagged so `--skip-tags always` cannot bypass them) as defence in depth,
but do not rely on that: restart with `make all`, or run one role (`make packages`) with full pre-flight. Never call `ansible-playbook`
directly; make targets go through `scripts/verify-ansible-args.sh`. See SECURITY.md § "Ansible Playbook Safety".

### SECURITY: vault password and shell tracing

`scripts/vault-pass.sh` prints the vault password. Never run make or the playbook under `set -x` / `bash -x`: stderr would leak it into CI
logs and transcripts. The wrapper and the vault scripts disable xtrace, but do not depend on that.

### SECURITY: USBGuard first provision

`system_install_usbguard: true` (default) enforces from first start: devices present then are kept, anything plugged in later is blocked
unless a rule allows it. Before the first `sys_usbguard` run, connect every device you use (drives, docks, keyboards), run `lsusb`, then
`make usb-add` (or add `"allow id VVVV:PPPP"` entries to `system_usbguard_extra_rules`). ThinkPad P16v Gen 1 AMD: ACPI reports internal USB
devices as `not used`, not `hardwired`, so the base rule fails and internal devices need explicit VID:PID rules. Blocked
afterwards: plug in, `make usb-add`, `make apply CHUNK=sys_usbguard`. Details: `references/troubleshooting.md`.

### Internal SSH git hosts

For internal hosts set `ssh_work_keyscan_hosts` in `config.yml` (`{host: ..., fingerprint: "SHA256:..."}`); get fingerprints out of band.
Without `fingerprint` it is trust-on-first-use. Pin the real fingerprints only after the VPN works, then run `make apply CHUNK=ssh_client`
and `make apply CHUNK=repos`; until then those hosts and their repos are skipped. See SECURITY.md § "Internal SSH Git Host Setup".

### First time on a new machine

Steps 0-6 are in [docs/first-provision.md](docs/first-provision.md): the owner does those that need firmware, root or a touch, agents the
rest. When editing: the committed `secrets/vault.yml` stays the plaintext stub (CI rejects a real one); the system role restarts sshd
(provision at the console or in tmux, never over SSH), moves it to port 722 and rejects RSA/ECDSA keys, so without an ed25519 or
`sk-ssh-ed25519` key in the vault or `authorized_keys` the owner is locked out.

### Make targets

`make check` and `make all` log to `~/.cache/laptop-setup/logs/` (`check-latest.log`, `all-latest.log`).

```bash
make state [QUICK=1] [JSON=1]  # no-root per-chunk applied/pending/dirty/unknown; saved to ~/.local/state/laptop-setup/state.json
make machines [HAS=commit] [CHUNK=x]  # recorded applies on each machine, over the shared notes store; docs/agent-machines.md
make owner-todo [JSON=1] [FAST=1] [COUNT=1]  # only what the owner must do (root, touch, SSO), checked live (about 1 min; FAST: cached); docs/owner-todo.md
make owner-ack ID=x         # record your answer to an owner-todo question (expires after 90 days unless the entry sets expires_days)
make status                 # chunks on/off and needs: none, key, root or both; group_vars/all/rollout.yml
make plan CHUNK=x           # preview one chunk (--check --diff); whole enabled list: make check
make apply CHUNK=x          # apply one enabled chunk (high-risk ones need a typed name and a terminal)
make apply CHUNK=x NOKEY=1  # skip secret tasks, with no vault password helper
make apply CHUNK=x NOSUDO=1 # no sudo prompt: skips root-only (become) tasks; a later sudo run applies them
make verify CHUNK=x         # smoke checks for that chunk (all enabled if no CHUNK); fails on WARN/SKIP; sys_* need sudo; exits 1 for chunks with no check (repos redhat repos_dnf; desktop on Linux): use make plan
make all | offline | minimal  # full / no binary downloads / dotfiles+ssh+repos only, no sudo
make update                 # reinstall vendored collections + full run with git_repos_pull=true
make check                  # full sudo dry run; runs preflight first
make preflight              # prerequisites and CSB detection; run after bootstrap
make backup | backup-dry-run  # back up dotfiles before re-provisioning
make bootstrap | hooks | bootstrap-hooks  # deps and collections | git hooks | checksum-pinned gitleaks
make pull                   # git pull --ff-only keeping the encrypted vault (skip-worktree) across stub changes
make collections            # verify and reinstall vendored collections, no sudo (after pulling a collections-dist bump)
make vendor-collections     # re-vendor into collections-dist/ (SECURITY.md Collections Supply Chain)
make container | container-rebuild  # distrobox/toolbox dev container
make usb-add                # allow blocked USB devices, save rules to config.yml (then make apply CHUNK=sys_usbguard)
make aide-rebaseline        # accept current files as the AIDE baseline
make smoke-test | smoke-test-user | smoke-test-container   # host | no sudo | distrobox
make logins | relogin       # login health | interactive repairs; shared catalog and expiry: docs/logins.md
make ssh-keys | github-ssh-keys | vault-init | vault-edit | vault-view  # github-ssh-keys: add missing YubiKey keys to GitHub
make agent-notes-init       # this machine's shared agent-notes setup: one YubiKey touch (docs/agent-notes-setup.md)
make vault-merge FILE=path [FORCE=1] [DRY_RUN=1] [ADD_AUTH_KEYS=1]  # merge a private YAML fragment into the local vault with one touch
make acli-token | acli-login  # Atlassian token into the vault (asked for, never shown), then the acli login; no sudo
make fleet-sign KEY=~/.ssh/id_..._sk.pub  # once per machine: shows the staged scheduler catalog and agent-swarm spec (sha256), then installs and signs both (two touches); docs/delegate-cron.md
make agents-report [FORMAT=json] [HTML=file] [IDLE_HOURS=6]  # every agent on both machines: state, what it does, which are IDLE; read-only; docs/agent-swarm.md
make yubikey-check [SERIALS="A B"]  # are two plugged-in YubiKeys equivalent (vault recipients, SSH, signers)? read-only, no touch; docs/yubikeys.md
make yubikey-sync [SERIALS="A B"] [APPLY=1]  # the guided fix for yubikey-check: print the plan, or APPLY=1 walks it step by step in a terminal (PIN/touch prompts are the targets' own); docs/yubikeys.md
make vault-import FROM=host:path  # new machine, existing vault: writes vault-pass.sh, fetches the encrypted vault, tests a key
make migration-inventory | workstation-audit  # private reports for a laptop move
make schedule-review        # local page of scheduled jobs: prompts, schedules, account rule, findings; docs/delegate-cron.md
make chrome-bookmarks       # local_bookmarks.yml -> one bookmarks file per Chrome profile to import (docs/chrome-bookmarks.md)
make chrome-bookmarks-export  # fill local_bookmarks.yml from this machine's Chrome profiles (read-only on Chrome)
make chrome-bookmarks-backup | chrome-bookmarks-verify  # per-machine encrypted complete backup (MACHINE=) | check it
make chrome-bookmarks-install [REPLACE=1]  # curated sets per profile (chrome_bookmarks_profiles; REPLACE: exact); MACHINE=: raw backup
make chrome-bookmarks-edit | chrome-bookmarks-check | chrome-bookmarks-seal | chrome-bookmarks-curated-verify  # curated.yml.age
make lint                   # ansible-lint, yamllint, shellcheck, markdownlint, check-vars-sync, script integrity
make syntax-check | shellcheck | markdownlint | commitlint | check-vars-sync
make test-scripts           # hook tests + scripts/test-*.py suites, in parallel (JOBS=1: serial)
make gate                   # lint + syntax-check + check-vars-sync + test-scripts side by side (pre-commit gate)
make test-poller            # claude-queue-poller.sh helper tests
make test                   # shellcheck + test-scripts + test-poller + Podman molecule scenarios
make ci                     # lint + syntax-check + all non-VM tests (adds macOS); make test-vm needs bootstrap-test
make test-fedora | test-rocky | test-debian | test-macos | test-container | test-packages-binaries  # one molecule scenario each
make pip-lock | pip-sync    # regenerate / install requirements-test.lock
```

Role targets re-run one role (`make dotfiles packages ssh notes repos desktop system repos_dnf redhat containers claude codex`) and apply
all its enabled chunks without the high-risk prompt; prefer `make apply CHUNK=x` for `sys_*` and `ssh_authorized_keys`. `make repos-<group>`
runs `git_repos` for one `repo_category`. `make help` lists everything; scenario names are in `molecule/`.

## Project Structure

- **site.yml**: 3 plays (system with become, user without, container over podman). **16 roles** in `roles/`; `common/` holds shared task
  files (CSB detection, failure handler, CSB report, pre-flight checks, config SSTI guard, become probe, git-lfs setup);
  `scripts/` holds preflight, smoke-test, backup, vault and test scripts; `molecule/shared/` holds task includes reused by scenarios, and
  `system-container-overrides.yml` there holds the CI-critical variable overrides for fedora/rocky/debian converge.
- **System role**: `roles/system/tasks/main.yml` mostly orchestrates (inline assertions for sysctl, SELinux, kernel
  lockdown and SSH AllowUsers, the systemd drop-in and /etc/dbus-1/system.d scans, and login-banner deployment also live there and are
  edited in main.yml); subsystem logic goes in the per-subsystem sub-file (`sshd.yml`, `sysctl.yml`, `pam.yml`,
  `usbguard.yml`, ...). `hardening_core.yml` is a sub-orchestrator for mounts, module blacklist, sysctl, firewall, kernel lockdown and
  coredumps. Each import except `hardening_core.yml` carries its chunk tag (`sys_*`, see `group_vars/all/rollout.yml`);
  the six `hardening_core.yml` includes carry theirs.
  Power-stack (TLP) logic lives in `roles/system/tasks/power_management.yml`; native package and service behavior needs
  validation on the destination.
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

- `Scope: noun-phrase summary`: capitalized scope, no trailing period, at most 72 characters, always `--signoff` (`-s`).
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
  `vault_grub_password_hash`, which the playbook maps to `system_grub_password_hash`. A PBKDF2 hash in plaintext config or CI artifacts
  allows offline brute force.

## Testing and CI

- Before committing run the focused `scripts/test-*.py` for the change (`.venv/bin/python3 scripts/test-X.py`) and
  `make lint` (`make syntax-check` too for Ansible changes). Do not queue a `make gate` per branch: the PR's checks (Script Tests 1-3,
  Ansible Checks, Repository Guards, Node Lint) run the same suites and lint, and gates behind one per-user lock took hours when
  several sessions shared a machine (2026-12-25).
  Run `make gate` (`make lint`, `make syntax-check`, `make test-scripts` and `make check-vars-sync` in parallel) once for a batch of
  branches: cherry-pick their commits onto current main in a throwaway branch, and split them again only if it fails. Never kill a gate that
  holds the lock. A merge still waits for the required checks of its own PR.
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
- Landing a PR: `scripts/pr-land.py N [--repo OWNER/NAME]` waits for the checks, reruns failed jobs that flake (Repository
  Guards, Molecule, Galaxy hash fetches; a failed lint or test is never rerun), merges with `--rebase` and prints
  `MERGED <repo>#N <sha>`, the sha to hand to whoever applies it on another machine. It prints what it waits for, and while a job
  is queued it cancels the PR's superseded runs. `--no-merge` only waits.
- Molecule scenarios (Podman, no libvirt): fedora, rocky, debian, container, container-offline, container-offline-distrobox,
  distrobox-role, packages-binaries, ssti-guard; macos needs a macOS runner; vm needs `make bootstrap-test`. A PR runs a scenario only
  when a file it reads changes (`*_PATHS` in molecule.yml, checked by `scripts/test-workflow-guards.py`): docs and scripts no scenario
  reads start none. A push to main always runs them all, and cancels the run before it.
- Third-party GitHub Actions are SHA-pinned; actionlint, zizmor and gitleaks are SHA256-verified binary downloads. Branch protection on
  main requires only the `All Checks Pass` / `All Molecule Checks Pass` aggregates and `Check Markdown Links` (jobs can be
  renamed or sharded if the aggregates still cover them), and not up-to-date branches: merge once a PR's own CI is green; rebase
  only on a conflict. Owner merges skip missing checks, so never merge before the aggregates report green. Force push is
  blocked; history is linear.
- Collections are vendored in `collections-dist/` with SHA256 and Python-manifest checks (`scripts/verify-collections.sh`); changing them
  follows SECURITY.md § "Ansible Collections Supply Chain".

## Moving from the old laptop

See the [transfer checklist](docs/migration-checklist.md) (direct launchers: § 4). Never bump the Codex pin
(`roles/codex/files/package.json`) without the lock regeneration, review of every archive URL and integrity value, and migration tests
in [docs/auto-updates.md](docs/auto-updates.md) § "Codex install and pin".
