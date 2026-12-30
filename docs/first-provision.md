# First time on a new machine

The owner's console walkthrough. Agents run none of the steps that need a root password or a YubiKey touch
([design principles](design-principles.md) § 6). File paths in backticks are relative to the repository root.

0. Linux only. Enable Secure Boot in firmware: `lockdown=integrity` is bypassable by a physical attacker booting a custom kernel without
   it (`make preflight` warns and `make smoke-test` FAILs `secure-boot` until enabled). Firmware-only, not automated; enable
   `Allow Microsoft 3rd Party UEFI CA` first or Fedora will not boot. Steps: SECURITY.md § "Secure Boot + GRUB bootloader password".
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
3a. Linux only. USB devices, early, with the YubiKeys still plugged in: connect every device you use (dock, Moonlander, drives), run
    `lsusb`, then `make usb-add`. It saves their rules to `config.yml` even while USBGuard is not running, so the first
    `sys_usbguard` run keeps them.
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
   - **Reboot** (Linux only): lockdown, IOMMU, vsyscall and init_on_free take effect only then; until lockdown=integrity is
     active, kexec is guarded only by the `kexec_load_disabled` sysctl. SSH is then on port 722.
   - `make smoke-test`, then `tailscale up` without sudo (browser step; `sudo tailscale up` on a new node clears the operator; with
     IT's NetBird installed: `tailscale up --netfilter-mode=off`).
   - `gh auth login`, answering No to its git-credentials question (yes replaces the token guard that keeps gh's token off
     upstream repos), then `make packages repos` (while gh is logged out, the first run reports failed private clones, then
     continues). The notes repo is opt-in: set `notes_enabled: true` in `config.yml` first, then `make notes`.
   - Work profile with `oc`: `podman login registry.redhat.io` unless vault `registry_tokens` automates it.
   - Log out and back in for libvirt/kvm group changes; on CSB/hybrid machines where fapolicyd does not
     enforce, run `make container` (none is created while it does); re-run `make smoke-test`.
   - macOS: grant AeroSpace Accessibility at its first start, do what `make owner-todo` lists (Full Disk Access for tmux and
     Homebrew Python, [macos-prompts.md](macos-prompts.md)), and set the screen lock: `screenlock on` (lock at once) on a
     laptop, `screenlock off` on a desktop Mac that stays unlocked (`desktop_macos_stay_unlocked`).
