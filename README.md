# laptop-setup

Ansible playbook that provisions a developer workstation: packages and pinned binaries, dotfiles, desktop,
Claude Code and Codex, git repositories, containers, and optional system hardening. It targets Fedora (tested
on 44), RHEL 9 and 10 and their Corporate Standard Build (CSB), and macOS, with Debian as a secondary target. On
RHEL 9, pipx is left out (it ships only in EPEL there): yamllint and ansible-lint then appear in the CSB report on CSB
machines and as a warning elsewhere.

It is built to be adopted **one chunk at a time**: low-risk, high-value pieces first (packages, dotfiles,
desktop, agents, repos), system hardening last and deliberately. `make all` applies every enabled chunk,
including the high-risk `sys_*` ones (sshd moves to port 722), so choose chunks before you run it.

## Quick start

```bash
git clone https://github.com/dfarrell07/laptop-setup ~/laptop-setup && cd ~/laptop-setup
sudo dnf install -y make        # Fedora/RHEL; Debian: apt install make python3-venv; macOS: xcode-select --install + Homebrew
make bootstrap                  # installs ansible and tools (sudo on Linux), verifies vendored collections, installs git hooks
cp default.config.yml config.yml   # then edit: replace every CHANGE_ME (desktop_environment, identity), set system_timezone
make setup-yubikeys             # optional: programs YubiKey slot 2 (overwrites it), writes vault-pass.sh
make ssh-keys && make vault-init  # FIDO2 PIN and SSH key per YubiKey, then put them in the vault and encrypt it
make preflight                  # prerequisite checks; fix each [FAIL] line, then re-run (re-run after editing config.yml too)
make backup-dry-run && make backup   # copy dotfiles, SSH and agent config to ~/laptop-setup-backup-<timestamp> (0700) first
make status                     # which chunks are on, their risk, key/root needs, and the next suggestion
```

`make status` lists each chunk’s needs: none, key, root or both. `make state` marks secret tasks pending after `NOKEY=1`.

For a first run without secrets, use `NOKEY=1` and skip `make setup-yubikeys`, `make ssh-keys` and `make vault-init`.
Selections without secret tasks run keyless automatically. Before selecting a secret chunk, populate its required fields
with `make vault-edit`; empty selected fields fail before provisioning writes. Optional secret uses have explicit toggles
in `default.config.yml`. Reusing an existing vault: see [docs/migration-checklist.md](docs/migration-checklist.md).

Then roll out one chunk at a time, in `make status` order:

```bash
make plan CHUNK=ssh_client      # preview: a --check --diff run of that chunk only
make apply CHUNK=ssh_client     # apply exactly that chunk
make verify CHUNK=ssh_client    # run only the smoke checks for that chunk
```

Undo steps for every chunk are in [docs/rollout-recovery.md](docs/rollout-recovery.md). When you trust it,
run `make check` (a full dry run, asks for sudo), then `make all` to apply everything enabled.

The first `make status` creates `.venv` (needs network). Do not run make as root; it asks for sudo when a chunk
needs it. Run `make all` and any `sys_*` chunk at the local console or inside tmux, not over SSH: the system
role restarts sshd.

## Choosing chunks

Set `rollout_enable` in `config.yml` to `all` (the default) or a list of chunk names:

```yaml
rollout_enable: [packages, ssh_client, dotfiles, desktop, agents, repos]
```

Disabled chunks are skipped by every make run, and a bare `ansible-playbook` run fails closed rather than apply
them. A chunk's prerequisites must be enabled too (the check names what is missing). The chunk list, in
recommended order, is `group_vars/all/rollout.yml`; the design is in [docs/rollout-plan.md](docs/rollout-plan.md).

[docs/first-provision.md](docs/first-provision.md) has the full first-time steps (Secure Boot, USB rules, reboot, `gh auth login`,
Tailscale); [CLAUDE.md](CLAUDE.md) has the command reference, and `make help` lists the main targets.

## Configuration

`default.config.yml` is the tracked set of defaults; `config.yml` (gitignored) holds your overrides, including
`profile` (`work` by default, or `personal`), `desktop_environment` (sway, i3, gnome or aerospace), the identity
variables and feature toggles. Secrets live in the Ansible vault (`secrets/vault.yml`), never in `config.yml`.

## Documentation

| Read | For |
| --- | --- |
| [docs/first-provision.md](docs/first-provision.md) | First time on a new machine, step by step |
| [CLAUDE.md](CLAUDE.md) | Commands, key variables, repository conventions |
| [docs/rollout-recovery.md](docs/rollout-recovery.md) | What each chunk changes and how to undo it |
| [docs/rollout-plan.md](docs/rollout-plan.md), [docs/design-principles.md](docs/design-principles.md) | How chunk selection works and why |
| [references/troubleshooting.md](references/troubleshooting.md) | Common failures by symptom (chunk errors, SSH, DNS, PAM, containers) |
| [docs/migration-checklist.md](docs/migration-checklist.md) | Moving from an old laptop |
| [docs/multi-machine.md](docs/multi-machine.md) | Agent sessions on several machines working on this repo together |
| [docs/password-migration.md](docs/password-migration.md) | LastPass to Bitwarden import (`make pw-migrate`) without the export touching disk |
| [docs/agent-vault.md](docs/agent-vault.md) | Credential vaults (personal, shared, agent): design and the `agent-cred` plan |
| [docs/agent-config.md](docs/agent-config.md) | Claude, Codex and Antigravity configuration: findings and proposals |
| [docs/agent-layout.md](docs/agent-layout.md) | Sway/i3 project workspaces and agent window layout; macOS agent sessions in tmux |
| [docs/drive-sync.md](docs/drive-sync.md) | Pushing `~/drive/` to Google Drive for large artifacts |
| [docs/chrome-bookmarks.md](docs/chrome-bookmarks.md) | Per-profile Chrome bookmarks from YAML (`make chrome-bookmarks`) |
| [docs/mullvad.md](docs/mullvad.md) | Mullvad VPN on personal machines: account, CLI, bar field |
| [docs/auto-updates.md](docs/auto-updates.md) | What updates itself, how, where it logs, and what stays manual |
| [SECURITY.md](SECURITY.md) | Threat model, vault, hooks, supply chain, hardening scope |
| [AGENTS.md](AGENTS.md) | Rules for AI agents working in this repo |

## Contributing

Use feature branches and signed-off commits (`git commit -s`) with `Scope: noun-phrase summary` subjects of at
most 72 characters. Run `make lint`, `make syntax-check` and `make test-scripts` first; `make test` runs the Linux-capable molecule
and script tests; `make ci` adds the gitleaks config test and the macOS scenario (needs a macOS runner).
The remote is public: keep host-specific details out of tracked files.

Licensed under the Apache License 2.0 ([LICENSE](LICENSE)).
