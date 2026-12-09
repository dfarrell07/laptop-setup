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

It skips play-level `pre_tasks` (SSTI guard, URL and version validation, identity assertions), so `-e` values such as `claude_install_url`
could reach installers unchecked. Roles repeat their critical assertions (tagged `always`, or deliberately untagged so
`--skip-tags always` cannot bypass them) as defence in depth, but do not rely on that: restart with `make all`, or run one role
(`make packages`) with full pre-flight. Never call `ansible-playbook` directly; make targets go through
`scripts/verify-ansible-args.sh`. See SECURITY.md § "Ansible Playbook Safety".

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

0. Enable Secure Boot in firmware: `lockdown=integrity` is bypassable by a physical attacker booting a custom kernel without it
   (`make preflight` warns and `make smoke-test` FAILs `secure-boot` until enabled). Firmware-only, not automated; enable `Allow Microsoft
   3rd Party UEFI CA` first or Fedora will not boot. Steps: SECURITY.md § "Secure Boot + GRUB bootloader password".
1. `make bootstrap` (fresh Fedora/RHEL: `sudo dnf install -y make` first; macOS: `xcode-select --install` and Homebrew first).
2. `cp default.config.yml config.yml`, then replace every `CHANGE_ME` in it (preflight fails while any remain).
   Also set `system_timezone` (default `UTC`; not a `CHANGE_ME` sentinel; preflight fails if the key is absent from `config.yml`).
3. Before applying secret tasks: `make setup-yubikeys` programs the keys and writes `vault-pass.sh` (it
   does not touch the vault); `make ssh-keys` sets each key's FIDO2 PIN and makes its SSH key; then `make vault-init` marks
   `secrets/vault.yml` skip-worktree (the committed vault must stay the plaintext stub; CI rejects a real one) and encrypts it
   with those keys filled in (later edits: `make vault-edit`).
   Only selected secret tasks need the key inserted and a touch. Use `NOKEY=1` to skip them; selections with no secret tasks run
   keyless automatically. A first provision without secrets uses `NOKEY=1` at the console with the plaintext stub:
   internal git hosts with placeholder fingerprints are skipped (`make apply CHUNK=ssh_client`, then `make apply CHUNK=repos`).
   Provisioning over SSH with no ed25519/FIDO2 key is blocked. **WARNING**: with an empty vault no `authorized_keys` is written;
   after reboot sshd is on port 722 and hardening rejects
   RSA/ECDSA keys (only ed25519 and `sk-ssh-ed25519`, plain or certificate variants), so an RSA-only `authorized_keys` locks you out.
   Put an ed25519 key in the vault or in `authorized_keys` before rebooting.
3a. USB devices, early, with the YubiKeys still plugged in: connect every device you use (dock, Moonlander, drives), run `lsusb`, then
   `make usb-add`. It saves their rules to `config.yml` even while USBGuard is not running, so the first `sys_usbguard` run keeps them.
3b. `make preflight` (re-run after any `config.yml` change). Then, before the first chunk, `make backup-dry-run` and `make backup`
    (copies dotfiles, SSH and agent config to `~/laptop-setup-backup-<timestamp>`, mode 0700): ssh_client, dotfiles and agents
    overwrite or remove files.
3c. `make check`: sudo `--check --diff` of every play. `make check` and `make all` log to `~/.cache/laptop-setup/logs/`
    (`check-latest.log`, `all-latest.log`; newest 20 kept).
3d. Recommended over `make all`: roll out in chunks. Optionally set `rollout_enable: [list]` in `config.yml`, then per chunk
    `make status`, `make plan CHUNK=x`, `make apply CHUNK=x`, `make verify CHUNK=x`. The first run creates `.venv` (needs network);
    until then only the chunk banner is skipped, and the wrapper validates `rollout_enable` with system python3 and stops if ansible is not
    importable.
4. `make all` applies every enabled chunk (asks for sudo). **Run at the local console or in tmux, NOT over SSH**: the system role restarts
   sshd and kills an SSH-hosted run (`tmux new-session -s provision 'make all'`).
5. Surprises afterwards (SSH on port 722, printing, TCP forwarding, IPv6 SLAAC, lockdown, ...): `references/troubleshooting.md` and the
   toggle comments in `default.config.yml`.
6. Manual actions after `make all`:
   - **Reboot**: lockdown, IOMMU, vsyscall and init_on_free take effect only then; until lockdown=integrity is active, kexec is guarded
     only by the `kexec_load_disabled` sysctl. SSH is then on port 722.
   - `make smoke-test`, then `tailscale up` without sudo (browser step; `sudo tailscale up` on a new node clears the operator; with
     IT's NetBird installed: `tailscale up --netfilter-mode=off`).
   - `gh auth login`, answering No to its git-credentials question (yes replaces the token guard that keeps gh's token off
     upstream repos), then `make packages repos` (while gh is logged out, the first run reports failed private clones, then
     continues). The notes repo is opt-in: set `notes_enabled: true` in `config.yml` first, then `make notes`.
   - Work profile with `oc`: `podman login registry.redhat.io` unless vault `registry_tokens` automates it.
   - Log out and back in for libvirt/kvm group changes; on CSB/hybrid machines run `make container`; re-run `make smoke-test`.

```bash
make state [QUICK=1] [JSON=1]  # no-root per-chunk applied/pending/dirty/unknown; saved to ~/.local/state/laptop-setup/state.json
make owner-todo [JSON=1]   # only what needs the owner (root, YubiKey touch, SSO) with exact commands; agents do the rest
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
make vault-merge FILE=path [FORCE=1] [DRY_RUN=1] [ADD_AUTH_KEYS=1]  # merge a private YAML fragment into the local vault with one touch
make acli-token | acli-login  # Atlassian token into the vault (asked for, never shown), then the acli login; no sudo
make vault-import FROM=host:path  # new machine, existing vault: writes vault-pass.sh, fetches the encrypted vault, tests a key
make migration-inventory | workstation-audit  # private reports for a laptop move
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

- Before committing run the focused `scripts/test-*.py` for the change (`.venv/bin/python3 scripts/test-X.py`), then `make gate`
  (`make lint`, `make syntax-check`, `make test-scripts` and `make check-vars-sync` in parallel).
  `make test-scripts` gives the Ansible test deadlines 300 s; `LAPTOP_SETUP_TEST_TIMEOUT=600` raises them on a busy host.
- Gates in a second worktree (one per session sharing a machine): keep it on disk, not tmpfs, since it gets its own `.venv`
  and `node_modules`. Run `make worktree-prep` there: it copies `scripts/vault-pass-ci.sh` to `scripts/vault-pass.sh` (a
  fixed dummy, mode 700, which pre-flight requires) and runs `make npm` and `make collections`, which also builds the
  worktree's own `.venv`; it refuses in the main checkout, whose `vault-pass.sh` is the real one. Never symlink `.venv` or
  `collections`: pip would install into the main checkout's venv, and verification rejects a symlinked `collections`. Run
  `make gate` in the background: a foreground command is killed after 10 minutes.
- Landing a PR: `scripts/pr-land.py N [--repo OWNER/NAME]` waits for the checks, reruns failed jobs that flake (Repository
  Guards, Molecule, Galaxy hash fetches; a failed lint or test is never rerun), merges with `--rebase` and prints
  `MERGED <repo>#N <sha>`, the sha to hand to whoever applies it on another machine. `--no-merge` only waits.
- Molecule scenarios (Podman, no libvirt): fedora, rocky, debian, container, container-offline, container-offline-distrobox,
  distrobox-role, packages-binaries, ssti-guard; macos needs a macOS runner; vm needs `make bootstrap-test`. CI runs lint plus these on
  every PR and skips molecule for doc-only PRs; the macOS scenario also skips when only other scenarios, the redhat role or the
  unit test suites change.
- Third-party GitHub Actions are SHA-pinned; actionlint, zizmor and gitleaks are SHA256-verified binary downloads. Branch protection on
  main requires only the `All Checks Pass` / `All Molecule Checks Pass` aggregates and `Check Markdown Links` (jobs can be
  renamed or sharded if the aggregates still cover them), and not up-to-date branches: merge once a PR's own CI is green; rebase
  only on a conflict. Owner merges skip missing checks, so never merge before the aggregates report green. Force push is
  blocked; history is linear.
- Collections are vendored in `collections-dist/` with SHA256 and Python-manifest checks (`scripts/verify-collections.sh`); changing them
  follows SECURITY.md § "Ansible Collections Supply Chain".

## Moving from the old laptop

See the [transfer checklist](docs/migration-checklist.md). Direct launchers `cwork`, `cper`, `cper2`, `owork`, `oper`, `gper` and
`gper2` (opt-in: `antigravity_personal2_enabled`) keep the old workflow (`gper*` need the separate Antigravity CLI);
`~/.config/zsh/local.zsh` is preserved.

Codex has one install, the user's npm global prefix `~/.npm-global` (set in `~/.npmrc` by dotfiles, on `PATH`), so the `npm install -g
@openai/codex` that Codex suggests updates the binary the launchers run. The role installs the committed pin only when Codex is missing or
older, after matching the registry integrity to the committed lock, with lifecycle scripts disabled; `packages_install_binaries: false`
skips the download and `codex_enabled: false` skips the role. `config.toml` is seed-only except `approval_policy` and `sandbox_mode`. To
bump the pin, edit `roles/codex/files/package.json`, run `npm install --package-lock-only --ignore-scripts --prefix roles/codex/files`,
review every archive URL and integrity value, and run the migration tests (optional download test: `CODEX_INSTALL_TEST=1
.venv/bin/python3 scripts/test-laptop-migration.py`). Power-stack (TLP) logic lives in `roles/system/tasks/power_management.yml`; native
package and service behavior needs validation on the destination.
