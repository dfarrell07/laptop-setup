# Rollout recovery sheet

<!-- markdownlint-disable MD013 -->

Companion to [rollout-plan.md](rollout-plan.md). Print it or keep it on another device: after the agent chunk Claude's deny rules
block its Read and Edit tools on `~/.ssh`, shell rc files and sudoers paths; `sudo` commands are denied and it cannot supply the sudo password, so recovery from system chunks is human-only.
One `##` section per chunk, named exactly like `group_vars/all/rollout.yml` (a test checks this), in registry order. Each lists why the
chunk exists, how it breaks, how to verify it and how to undo it. Replace `<...>` placeholders.

## Rules for every recovery

1. **Remove the chunk from `rollout_enable` in `config.yml` first.** That stops `make all`, `make update` and direct runs from
   re-applying it; it undoes nothing by itself. `all` cannot exclude a chunk: set `rollout_enable` to a list of the others
   (`make status` names them), keeping their prerequisites.
2. **Expect an idle root shell to exit when `system_tmout` is set.** `sudo -s` and `sudo -i` both read the readonly `TMOUT` from
   `/etc/profile.d/tmout.sh` (Fedora `/etc/bashrc` sources profile.d for non-login interactive shells; `/etc/profile` does so for login
   shells), so choosing one does not avoid it. The role deploys this file only off RHEL CSB, so on RHEL CSB check `/etc/profile.d` and
   `system_tmout` first. Keep a second terminal or console open until the check passes.
3. **Files created under `sudo`** inherit `umask 077` and the sudoers `umask=0027`. Use `install -m 0644 -o root -g root SRC DEST` or
   `cp -a`, then `restorecon -Rv <path>`. Never `sudo tee` into a managed directory.
4. **Restore single files, not whole directories.** IT automation rewrites some files on its own schedule.
5. After `sys_signin`, sudo sessions of non-root users may be I/O-logged (`log_input,log_output`): type no secrets into a root shell.
6. After any rollback or reboot, run IT's compliance job once and confirm it reports success, then `make verify CHUNK=<name>` (a chunk you
   removed from `rollout_enable` is refused as not enabled: run `scripts/smoke-test.sh --user-only --only <its checks from its Verify line>`
   instead, where WARN on the settings the undo reverted is expected). It exits
   non-zero on any mapped check that is FAIL, WARN or SKIP. Root-only checks are WARN or SKIP for a normal user: run
   `sudo scripts/smoke-test.sh --system-only --only <checks>` (`make verify` prints the exact command after a failure).

## Before any system chunk: snapshot and rehearse

```bash
sudo install -d -m 0700 /var/lib/laptop-setup-rollback
snap=/var/lib/laptop-setup-rollback/etc-$(date +%Y%m%d-%H%M).tar.gz
sudo sh -c "umask 077; tar --xattrs --acls --selinux --numeric-owner -czf $snap /etc"
sudo authselect current --raw | sudo tee /var/lib/laptop-setup-rollback/authselect-current.txt >/dev/null
sudo cp -a /etc/default/grub /etc/kernel/cmdline /var/lib/laptop-setup-rollback/
{ firewall-cmd --get-default-zone; firewall-cmd --get-active-zones; update-crypto-policies --show; } > ~/net-before.txt
dconf dump / > ~/dconf-before.ini
cp -a ~/.ssh/authorized_keys ~/authorized_keys.before   # point-in-time copy for undo
```

The tarball holds host keys and secrets: keep it root-only, on this disk, outside the repo, and copy it off-box only encrypted.
Before starting, confirm you know the disk unlock passphrase (or its escrow), have a local break-glass way to become root (a known root
password, which `sys_signin` invalidates by locking root on non-CSB hosts, or a rehearsed rescue boot), and have a live USB.

## Rescue boot

Rehearse once at the console. At the GRUB menu press `e`, go to the line starting `linux`, append `rd.break`, press Ctrl-x. At the
initramfs prompt: `mount -o remount,rw /sysroot`, `chroot /sysroot`, make the fix, `touch /.autorelabel`, exit twice. It needs no root
password. A GRUB password (`system_grub_password_enabled`) blocks the edit.

- **Kernel will not boot:** on the same `linux` line delete `lockdown=...` (or the other new argument) instead of adding `rd.break`
  (this boot only). Or pick an older kernel. Persistent fix once booted:
  `sudo grubby --remove-args="lockdown" --update-kernel=ALL`, then `sudo grubby --info=ALL | grep -E '^(index|title|args)'`.
  Also set `system_kernel_lockdown: ""` in `config.yml` (see `## sys_lockdown` Undo); otherwise `/etc/kernel/cmdline` re-adds it on the
  next kernel install and the next chunk run.
- **Account locked by faillock** ("Account locked", 5 failures): wait `system_faillock_unlock_time` (900 s) or, from another root shell,
  `faillock --user <name> --reset`.
- **Account inactive** (`chage -I 30`; not applied on RHEL CSB): in the chroot `chage -I -1 <name>` and `passwd <name>`.
- **No root and no working account:** in the chroot `passwd -u root; passwd root`, reboot, fix the account, then `passwd -l root`.
  `rescue.target` works only if root has a password.
- **Locked out of SSH or PAM:** from the console check `authselect current`, `systemctl status sssd` and
  `journalctl -b -u sssd -u sshd`. Restore PAM from the saved authselect profile (`sys_signin`) and the sshd drop-in or key file
  (`sys_remote_access`, `ssh_authorized_keys`), then reboot and re-test.

## packages

- **Why:** CLI tools, pinned binaries, Go tools, pipx, krew, Tailscale package, virtualization (libvirt, qemu), and the daily
  user-space updater (`laptop-user-update.timer`: npm globals, pipx, dev container; see [auto-updates](auto-updates.md)).
- **Breaks if wrong:** a pinned-binary download can fail (the run warns and goes on). System-level effects: starts and enables `tailscaled` and, with firewalld running, puts `tailscale0` in the
  `trusted` zone (the same rule `sys_remote_access` sets; default zone and `wt0` untouched);
  adds you to the `libvirt` and `kvm` groups (`libvirt` membership is root-equivalent; active after the next login); enables
  `virtqemud.socket` and `virtnetworkd.socket` and, with firewalld running and `ssh_port` not 22, removes the `ssh` service from the
  `libvirt` firewalld zone so VMs cannot reach host sshd (`sys_remote_access` does the same); overwrites same-named files in
  `/usr/local/bin` with no backup.
- **Verify:** `make verify CHUNK=packages` (`tailscale-trusted-zone`, PASS n/a without Tailscale or firewalld; macOS adds its own). With tailscaled running, `make smoke-test-user` reports
  `tailscale-operator` and, beside NetBird, `tailscale-netbird-netfilter` (not mapped: both need a running tailscaled). `make plan CHUNK=packages` shows changed=0 for the dnf, pipx and single-file downloads (kind) only:
  check mode silently skips the helm, kustomize and k9s archives, the standalone binaries, Go tools, krew plugins and the group add.
  Check those with `scripts/smoke-test.sh --user-only --only sops,transcrypt,krew,kind,helm,kustomize,k9s` and
  `/usr/local/bin/gitleaks version` (a bare `gitleaks` may be the `make bootstrap-hooks` copy in `~/.local/bin`).
- **Undo:** do not `dnf remove` the `roles/packages/defaults` lists: they include packages the machine already had (podman, gh, zsh).
  Right after the run use `sudo dnf history list`, then `sudo dnf history info <id>` for the run's transaction(s):
  `sudo dnf history undo <id>`
  also downgrades anything listed as Upgraded there, so if there are Upgraded lines, `sudo dnf remove` only the Installed ones
  instead. Undo this chunk after `login_shell`, `distrobox`, `containers` and `agents`, and keep zsh while it is the login shell.
  Then `sudo gpasswd -d "$USER" libvirt; sudo gpasswd -d "$USER" kvm`,
  `sudo systemctl disable --now tailscaled virtqemud.socket virtnetworkd.socket` (`sudo firewall-cmd --permanent --zone=libvirt
  --add-service=ssh && sudo firewall-cmd --reload` gives VMs host sshd back) and, unless `sys_remote_access` is applied,
  `sudo firewall-cmd --permanent --zone=trusted --remove-interface=tailscale0 && sudo firewall-cmd --reload` (before that, if wanted:
  `sudo tailscale set --operator= --netfilter-mode=on` clears the operator and restores Tailscale's netfilter rules), and delete what the role placed outside dnf:
  the pinned files in `/usr/local/bin` (oc, kubectl, opm, kind, helm, kustomize, k9s, transcrypt, sops, gitleaks, actionlint, zizmor,
  operator-sdk, cosign, tkn, ec, oras), the acli rpm (`sudo dnf remove acli`), `/var/lib/ansible-packages`, the Go tools it installed in `~/go/bin`, `~/.local/bin/subctl*`,
  and `~/.krew` (this also removes krew plugins you added yourself). Run `pipx uninstall yamllint` and
  `pipx uninstall ansible-lint`. Stop the updater with
  `systemctl --user disable --now laptop-user-update.timer`, then delete `~/.local/bin/laptop-user-update` and
  `~/.config/systemd/user/laptop-user-update.{service,timer}` (or set `packages_user_updates_enabled: false`). On macOS set
  `packages_user_updates_enabled: false` and `packages_brew_autoupdate_interval: 0`, then `make apply CHUNK=packages`, which
  removes the updater and the Homebrew metadata refresh (`com.laptop-setup.homebrew-update`, logs
  `~/.local/state/log/homebrew-update{,-error}.log`). A job loaded without a graphical login is in `user/$(id -u)`, not
  `gui/$(id -u)`. acli on macOS is `~/.local/bin/acli` (undo: `rm ~/.local/bin/acli`).

## ssh_client

- **Why:** pinned GitHub `known_hosts` and vault-backed SSH and signing keys (`~/.ssh/config` and the git signing settings come from
  `dotfiles`).
- **Breaks if wrong:** the role removes ALL `github.com` `known_hosts` entries and re-adds only the pinned ED25519 key
  (`roles/ssh/defaults/main.yml`) and leaves a `known_hosts.old` copy beside it. The plan shows no diff for the removal. Never repair with
  `ssh-keyscan` (it trusts whatever answers).
- **Verify:** `make verify CHUNK=ssh_client` (`known-hosts-github`: no RSA/ECDSA github.com key remains in `known_hosts`;
  `ssh-auth-key-file`: the vault's auth key handle is at `~/.ssh/id_ed25519_sk`, mode 600, with an ed25519/sk `.pub` when present).
- **Undo:** run `make backup` BEFORE the chunk (the role overwrites key files without a copy), then restore `~/.ssh` files from
  that directory (`~/laptop-setup-backup-<timestamp>`), or re-run `make apply CHUNK=ssh_client` to
  re-seed `known_hosts` (not `make ssh`: it also rewrites `~/.ssh/authorized_keys`). Stop commit signing (on when the vault holds a signing
  key) with `git config --global commit.gpgsign false`;
  `make dotfiles` re-enables it until `vault_ssh_signing_key_pub` is cleared in the vault.

## dotfiles

- **Why:** shell, git, tmux and tool config, plus `~/.ssh/config` (it needs the pinned GitHub `known_hosts` from `ssh_client`, hence the
  requirement).
- **Breaks if wrong:** a bad `~/.zshrc`/`~/.bashrc`/`~/.config/git/config` affects every new shell and commit; a bad `~/.ssh/config` affects
  every SSH connection.
- **Verify:** `make verify CHUNK=dotfiles` (`dotfile-gitconfig`, `git-token-guard`, `git-hooks-path`, `git-fsync`,
  `ssh-config-hash-known-hosts`, `ssh-config-github-strict`; on macOS also `macos-zshenv-path`, `macos-launchd-ssh-auth-sock`,
  `macos-launchd-path` and `macos-git-difftool`).
  `make plan` shows only the creation of the quarantine directories; the moves of unmanaged `environment.d` files (with a
  SECURITY WARNING) and git template hooks (task output only) happen only in the real run.
- **Unattended applies** (opt-in `auto_apply_enabled`, [auto-updates.md](auto-updates.md); its `auto-apply` check is in
  `make smoke-test-user`, not this chunk's verify: WARN `no ok run yet` or `no ok run in two days` when runs only skip): set it to false and run
  `make apply CHUNK=dotfiles NOSUDO=1`; by hand, `systemctl --user disable --now laptop-auto-apply.timer` (macOS:
  `launchctl bootout gui/$(id -u)/com.laptop-setup.auto-apply`), delete `~/.local/bin/laptop-auto-apply` with its
  unit files (macOS: `~/.local/share/laptop-setup/launchd/com.laptop-setup.auto-apply.plist`), then `systemctl --user daemon-reload`
  on Linux. Its `status`, `attempted` and `last-ok` files stay in `~/.config/laptop-setup/auto-apply` and its logs in
  `~/.local/state/laptop-setup/auto-apply` for a later look; delete them by hand if wanted. When the job itself applies that
  change on macOS it leaves its own registration loaded until the next login (a bootout would end the run).
- **macOS:** the chunk disables Apple's ssh-agent from the next login (SIP keeps the running copy until logout), so
  apps and tmux servers started before it keep using Apple's agent until you log out and back in; new shells use the
  Homebrew agent.
  It writes `~/.zshenv` (the PATH for every zsh, including ssh remote commands, plus `KIND_EXPERIMENTAL_PROVIDER=podman`
  and `DOCKER_HOST` at the podman machine's API socket while it exists) and
  `~/.local/share/laptop-setup/launchd/<ssh-agent label>.env.plist`, which at each login points launchd's `SSH_AUTH_SOCK` (GUI apps,
  launchd jobs) at the Homebrew agent and sets launchd's `PATH` from `~/.zshenv`.
  Before applying, record Apple's agent state with `launchctl print-disabled gui/$(id -u)` and
  `launchctl print-disabled user/$(id -u)`. To undo, replace `<ssh-agent label>` below with the base plist name
  without `.plist` (`dotfiles_ssh_agent_label`). Run `launchctl bootout gui/$(id -u)/<ssh-agent label>.env` and
  `launchctl bootout gui/$(id -u)/<ssh-agent label>` for the loaded jobs. Delete `<ssh-agent label>.env.plist` and
  `<ssh-agent label>.plist` from `~/.local/share/laptop-setup/launchd`. Restore the previous shell files, including
  `~/.zshenv` (delete it if newly created), then run `launchctl unsetenv SSH_AUTH_SOCK` and `launchctl unsetenv PATH`.
  Restore Apple's agent with `launchctl enable gui/$(id -u)/com.openssh.ssh-agent` and
  `launchctl enable user/$(id -u)/com.openssh.ssh-agent`, skipping any domain where it was already disabled.
  Log out and back in.
  Any chunk with a macOS job also writes `~/Library/LaunchAgents/com.laptop-setup.launcher.plist` and
  `~/.local/bin/laptop-launchd-load`, which load the plists in `~/.local/share/laptop-setup/launchd` at login. Undo: move
  those plists to `~/Library/LaunchAgents` (one notice each), then delete both files.
  An apply from an older checkout can leave a disabled job's plist in `~/.local/share/laptop-setup/launchd`, which then
  starts at login; an apply from current code fixes it.
- **Linux:** `~/.config/systemd/user/dbus-broker.service.d/50-nofile.conf` raises the user D-Bus broker's open-file limit
  from its next start, a reboot (at 1024 it exits on EMFILE and ends the session). Undo: delete it,
  `systemctl --user daemon-reload`, reboot.
- **Undo:** run `make backup` BEFORE the chunk (an older backup predates earlier deploys), then restore the file from that
  `~/laptop-setup-backup-<timestamp>` directory. Replaced `.zshrc`, `.bashrc`, `.ssh/config`, `.config/git/config` and
  `.config/tmux/tmux.conf` also keep a copy beside them named `<file>.<pid>.<date>@<time>~`. Unmanaged git template hooks and
  `environment.d` files the role moved aside are in `~/.local/state/laptop-setup/quarantine/` (move them back, dropping the
  timestamp suffix). Move `~/.gitconfig.pre-xdg-migration` or `~/.tmux.conf.pre-xdg-migration` back to restore the old
  file (repeat migrations add a unique suffix). The role leaves `~/.oh-my-zsh` intact. The chunk also adds the `cwork`/`cper` launchers (and, on `profile: personal` only, `cper2`/`oper2`/`gper2`) to
  `~/.zshrc` (the managed `~/.bashrc` does not source `~/.config/zsh/local.zsh`, so until `login_shell` makes zsh the shell,
  run `source ~/.config/zsh/local.zsh` in bash for functions defined there) and switches the SSH agent:
  `systemctl --user unmask gcr-ssh-agent.socket gcr-ssh-agent.service`, `systemctl --user disable --now ssh-agent`,
  delete `~/.config/autostart/gnome-keyring-ssh.desktop`, `~/.config/environment.d/ssh-agent.conf` and
  `~/.config/systemd/user/ssh-agent.service`, then log in again so `SSH_AUTH_SOCK` changes back. It seeds `~/.npmrc`
  (npm prefix `~/.npm-global`) only when absent: delete it to undo. On macOS also
  `launchctl bootout gui/$(id -u)/com.laptop-setup.logins` (and `.owner-count`) and delete their plists in
  `~/Library/LaunchAgents`.

## desktop

- **Why:** GNOME, sway, i3 or AeroSpace configuration. Apply it with `make apply CHUNK=desktop`: the role target `make desktop` also applies
  `login_shell` (zsh and, for an SSSD account, the sssd override) and `chrome` whenever those chunks are enabled.
- **Breaks if wrong:** a bad compositor config can leave the session unusable; keys that IT or `sys_baseline` lock are ignored.
- **Verify:** no check is mapped on Linux (macOS has one; Chrome's are under `chrome`), so `make verify CHUNK=desktop` exits 1 (state
  unknown) by design. Pass criterion: `make plan CHUNK=desktop` shows changed=0 and no dconf warning, then log in again from a TTY or
  second session.
- **Before:** `dconf dump / > ~/dconf-before.ini` (the system snapshot block also takes it; do it before the first desktop run).
- **Undo:** `dconf reset <key>` for each key the role wrote (`/org/gnome/desktop/interface/color-scheme` under sway; the
  `desktop_gnome_hardening_dconf` and `desktop_gnome_ui_dconf` keys in `roles/desktop/defaults/main.yml` under gnome, and the two
  `desktop_gnome_scroll_dconf` natural-scroll keys under either), then
  `dconf load -f / < ~/dconf-before.ini` (load merges and never unsets keys, so reset first; `-f` skips IT-locked keys, without it the first
  one cancels the load). Never
  `dconf reset /org/gnome/`: it wipes every GNOME setting. Restore or delete `~/.config/sway/config`, `~/.config/swaylock/config`,
  `~/.config/i3/config`, `~/.config/i3status/config`, `~/.config/xdg-desktop-portal/sway-portals.conf`,
  `~/.config/gtk-3.0/settings.ini`, `~/.config/gtk-4.0/settings.ini` and `~/.config/alacritty/alacritty.toml` from the
  `make backup` directory. Restore the `TERMINAL` line in `~/.config/environment.d/terminal.conf` from that backup or remove
  the line if new. A changed terminal, portal, Sway, swaylock or i3 file also has a sibling `<file>.<pid>.<date>@<time>~`.
  If the terminal or portal file is a symlink, the role leaves the link and its target alone.
  For i3, clear `desktop_i3_trackpoint_id` and reapply with root tasks enabled. A file at
  `/etc/X11/xorg.conf.d/90-trackpoint.conf` with the Ansible managed header moves to `90-trackpoint.conf.disabled`,
  keeping any earlier disabled copies as numbered backups. Files without the header stay active.
  To restore a saved copy, move it back to `90-trackpoint.conf`. Log in again for Xorg to pick up the change.
  Packages: `sudo dnf history list`, `sudo dnf history info <id>` for the one transaction the desktop run installed, then
  `sudo dnf history undo <id>`. Never `dnf remove` dconf or gnome-keyring by name: GDM and gnome-session depend on them.
- **macOS undo:** first any step here that runs `make apply CHUNK=desktop` (widgets and agent-layout, the bar, a desktop Mac kept unlocked), since an apply
  writes the defaults again. Widgets: set `desktop_macos_widgets: false`; agent-layout: set
  `desktop_agent_layout_enabled: false`; then `make apply CHUNK=desktop NOSUDO=1`, which removes each job (and the widgets'
  files). To show Apple's widgets again, select On Desktop under System Settings > Desktop & Dock > Show Widgets
  (`com.apple.WindowManager StandardHideWidgets`). To remove just the Calendar card, set `desktop_widgets_calendar: false`
  and apply. This clears cached events and the board containing them. Then run
  `tccutil reset Calendar local.laptop-setup.desktop-calendar`. Then `defaults delete <domain> <key>` for each entry in `desktop_macos_defaults` (macOS defaults return; for the
  `currentHost` one, `defaults -currentHost delete com.apple.screensaver idleTime`), then
  `killall Dock SystemUIServer Finder`; restore or delete `~/.config/ghostty/config` and `~/.config/aerospace/aerospace.toml`
  (both managed: a run replaces hand edits and keeps the old file beside it as `<file>.<pid>.<date>@<time>~`).
  AeroSpace retains the newest `desktop_aerospace_backups_kept` such copies (two by default). Other names are left alone.
  Terminal.app's "When the shell exits" (`desktop_macos_terminal_shell_exit_action`) is back in Terminal > Settings >
  Profiles > Shell; set the variable to `''` first or the next run sets it again.
  The solid desktop (`desktop_macos_wallpaper_color`): set the variable to `''`, pick a picture in System Settings >
  Wallpaper, then remove only the generated colour file (by default `~/.local/share/laptop-setup/wallpaper-<rrggbb>.png`).
  With `desktop_environment: aerospace` the chunk also starts AeroSpace when it is not running (`aerospace-running`); quit
  it from its menu bar icon.
- **macOS HostName:** `sudo scutil --set HostName ""` clears it, but the next desktop apply sets one again; to keep
  another name, set `desktop_macos_hostname`.
- **Desktop Mac on and unlocked** (`desktop_macos_stay_unlocked`): set it to `false` and `make apply CHUNK=desktop` to bring
  back the screen saver and display sleep; the run never restores AC system sleep, so also `sudo pmset -c sleep <minutes>`
  (the display sleep minutes or more, as the `macos-screen` WARN suggests), and `screenlock on` (`sysadminctl
  -screenLock immediate -password -`) for the password.
- **macOS bar and borders** (`desktop_macos_bar`, `desktop_macos_borders`, on with AeroSpace): SketchyBar and JankyBorders
  run from `~/.local/share/laptop-setup/launchd/com.laptop-setup.{sketchybar,borders}.plist` (logs in `~/.local/state/log/`), and the
  menu bar auto-hides (`_HIHideMenuBar`; it still slides in at the top edge). Undo: set both to `false` in `config.yml`
  and run `make apply CHUNK=desktop NOSUDO=1`: it unloads and removes both jobs and shows the menu bar again. Without the
  agent: `launchctl bootout gui/$(id -u)/com.laptop-setup.sketchybar` (and `.borders`), delete the plists, and choose
  Never in System Settings > Menu Bar > Automatically hide and show the menu bar (or
  `defaults write NSGlobalDomain _HIHideMenuBar -bool false` and log out). Left behind: `~/.local/bin/{sketchybar,borders}`,
  `~/.config/sketchybar`, `~/.cache/sketchybar`. Restore replaced SketchyBar files from the adjacent
  `<file>.<pid>.<date>@<time>~` backups. Unused plugins such as `owner.sh` and `tokens.py` stay in place.

### macOS remote access

With `desktop_macos_remote_login` (default: `desktop_macos_always_on`) the desktop chunk runs macOS's sshd from its own launchd job on
`ssh_port` with a key-only drop-in, and allows mosh-server through the application firewall. Keep a console or Screen Sharing session
open until you are done. To undo:

1. Set `desktop_macos_remote_login: false` in `config.yml`; later runs then leave these services as they are (never turned off).
2. Stop sshd: `sudo launchctl bootout system/com.laptop-setup.sshd`, then `sudo rm /Library/LaunchDaemons/com.laptop-setup.sshd.plist`.
3. Remove the drop-in: `sudo rm /etc/ssh/sshd_config.d/000-laptop-setup.conf`. Remote Login, if you turn it on in System Settings,
   then takes passwords again.
4. Remove the firewall entry:
   `sudo /usr/libexec/ApplicationFirewall/socketfilterfw --remove "$(realpath "$(brew --prefix)/bin/mosh-server")"`
   (`socketfilterfw --listapps` shows any older Cellar paths of mosh-server; remove those the same way).
5. Screen Sharing, if you set `desktop_macos_screen_sharing: true`: set it to `false` and turn it off in System Settings >
   General > Sharing.

## agents

- **Why:** Claude Code, Codex and Antigravity installs, settings and global instructions.
- **Breaks if wrong:** with `claude_sandbox_enabled: true` (default false) it installs `bubblewrap` and `socat` with dnf (Claude Code
  refuses to start without them, `failIfUnavailable: true`); it overwrites each instance `CLAUDE.md`, Codex `AGENTS.md` and Antigravity
  `GEMINI.md` (and sets `~/.gemini*` to 0700), and deletes a legacy-shaped `settings.local.json` with no backup of its own; settings
  merges can drop local edits. Run `make backup` right before `make apply CHUNK=agents` and check that
  `~/laptop-setup-backup-<timestamp>/` holds `.claude*/CLAUDE.md`, `.claude*/settings.local.json` and any hand-written `.codex*/AGENTS.md`
  or `.gemini*/GEMINI.md`.
- **Verify:** `make verify CHUNK=agents` (`claude-privacy-tmpfiles`: the tmpfiles file exists; `claude-cross-session-inbound`: every managed
  Claude config dir has `crossSessionInbound: accept`; `agent-config-sync`: the hourly instruction sync is set up and its last run
  succeeded, WARN when main changed agent roles since the last apply; `codex`: `codex --version` runs, so a failed Codex npm install, which the role only
  warns about, shows up here; `browser-cli`: the managed `~/.local/bin/playwright-cli` opens `about:blank` headless,
  "not applicable" without Google Chrome, FAIL while `~/.config/laptop-setup/playwright-cli/INSTALL-INCOMPLETE` exists;
  `claude-in-chrome-default`: no claude.ai home, `~/.claude.json` included, has `claudeInChromeDefaultEnabled: true`;
  `chrome-native-hosts`: no native messaging host new or changed since the last one you accepted; `chrome-debug-port`: no browser
  listens on a remote-debugging port; `playwright-extension`: no profile has the Playwright extension;
  `agents-chrome-profile`: one Chrome profile named `agents_chrome_profile_name` (or the directory `Agents`), signed in
  to an account in `agents_chrome_work_domains` on a work-context machine and to none on a personal one, and the only
  profile with Claude in Chrome; "not applicable" without Google Chrome; the last five only warn,
  [chrome.md](chrome.md#agents-and-the-browser)). Claude's sandbox settings are not mapped: check `jq .sandbox ~/.claude/settings.json` (`enabled` follows
  `claude_sandbox_enabled`). `make smoke-test` also reports `claude-remote-control` (every launcher passes `--remote-control`
  and `~/.claude` and `~/.claude-per2` have `remoteControlAtStartup` set, seeded where it was missing; it also depends on the dotfiles chunk). Antigravity has no mapped check: run `agy --version` and `ls -l ~/.gemini*/GEMINI.md`.
- **personal2 accounts, `profile: work`: DELETED, no undo.** On a work machine the chunk deletes `~/.claude-per2`,
  `~/.codex-personal2` and `~/.gemini-per2` (cper2, oper2 and gper2: another person's accounts) and their `.unused`
  copies, logins included, and prints what it removed. A home that is a symlink loses the link only, and a home this
  machine uses that resolves into one (a symlink, nesting or a case-only name difference) stops the run. A home
  holding conversations, sessions, memory, history, logs, checkpoints, or its own skills, commands or agents stops the
  run before anything is deleted, until `personal2_remove_with_data: true` is in `config.yml` (remove the key
  afterwards). There is no undo: the data is gone unless you copied the home elsewhere first (`cp -a`; `make backup`
  keeps only part of `~/.claude-per2` and none of the other two). The dotfiles chunk drops the `cper2`,
  `oper2` and `gper2` launchers there. Smoke check `personal2-homes` FAILs on a work machine while any home or
  launcher is left, and on a personal machine WARNs while an enabled account's home is missing.
- **Retired:** the chunk deletes `~/.config/claude-sessions/machine` (and the directory once empty), which only the dropped
  session launcher read; nothing to undo.
- **Undo:** per instance, restore the oldest `~/.claude*/settings.json.bak-<timestamp>` (written by the merge, which keeps every backup);
  if the instance had no `settings.json` before the chunk, delete `settings.json` instead (the backup then holds only the seeded file),
  and delete instance directories the chunk created (for example `~/.claude-per2`). The replaced `CLAUDE.md`, `AGENTS.md`, `GEMINI.md` and
  legacy `settings.local.json` are only in the `make backup` directory if you ran it before the chunk. Uninstall Codex with
  `npm uninstall -g @openai/codex` (from `~/.npm-global`), delete the seeded `config.toml` and managed `AGENTS.md` in `~/.codex`, `~/.codex-personal` and `~/.codex-personal2` (keep the directories: they
  also hold the Codex login and history), `~/.gemini*/GEMINI.md`, `~/.local/bin/agy` if the chunk installed it, `~/.gemini-per2` if the
  chunk created it (keep `~/.gemini`: it holds the login), `~/.config/claude/` and `~/.config/user-tmpfiles.d/claude-privacy.conf`.
  Agent temp (docs/agent-config.md § "Agent temp space"): the settings restore above drops its `env` entries;
  `systemctl --user disable --now agent-tmp-clean.timer`, delete `~/.config/systemd/user/agent-tmp-clean.{service,timer}`,
  `~/.local/bin/agent-tmp-clean` and `~/.config/user-tmpfiles.d/agent-tmp.conf` (macOS: `launchctl bootout
  gui/$(id -u)/com.laptop-setup.agent-tmp-clean` and delete `~/.local/share/laptop-setup/launchd/com.laptop-setup.agent-tmp-clean.plist`),
  then `~/tmp/t` once no agent session uses it. macOS notes sync and Chrome clone cleanup: `launchctl bootout
  gui/$(id -u)/com.laptop-setup.agent-notes-sync` (and `.chrome-clone-clean`), delete their plists in
  `~/.local/share/laptop-setup/launchd` and `~/.local/bin/chrome-clone-clean`. Delegate budget log (docs/agent-config.md § "Delegate budget log"):
  `systemctl --user disable --now delegate-budget-log.timer`, delete
  `~/.config/systemd/user/delegate-budget-log.{service,timer}`, `~/.local/bin/delegate-budget-log` and
  the whole `~/.local/state/delegate` directory, lock file included (macOS: `launchctl bootout gui/$(id -u)/com.laptop-setup.delegate-budget-log` and
  delete its plist in `~/.local/share/laptop-setup/launchd`). Delegate lapse burner (macOS, docs/agent-config.md § "Delegate lapse burner"):
  `launchctl bootout gui/$(id -u)/com.laptop-setup.delegate-lapse-burner`, delete its plist, `~/.local/bin/delegate-lapse-burner` and
  `~/.local/share/delegate-lapse-prompts`. claude-skills refresh (docs/auto-updates.md):
  `systemctl --user disable --now claude-marketplace-refresh.timer`, delete
  `~/.config/systemd/user/claude-marketplace-refresh.{service,timer}` (then `systemctl --user daemon-reload`) and
  `~/.local/bin/claude-marketplace-refresh` (macOS:
  `launchctl bootout gui/$(id -u)/com.<github user>.claude-marketplace-refresh` and delete its plist in `~/.local/share/laptop-setup/launchd`;
  or set `claude_marketplace_refresh_enabled: false` and apply). Jira:
  `acli jira auth logout` and delete `~/.config/laptop-setup/acli-token.sha256` and `acli-token-configured` there. If `claude_queue_enabled` was on:
  `systemctl --user disable --now claude-queue.timer`, delete
  `~/.config/systemd/user/claude-queue.{service,timer}` and `~/.local/bin/claude-queue-poller.sh`, `systemctl --user daemon-reload`, and
  `sudo rm /etc/logrotate.d/claude-queue-poller`. If `agent_getty_pairs` was set: `systemctl --user stop 'agent-getty@*'` and
  `systemctl --user disable agent-getty@<pair>` per pair (macOS: `launchctl bootout
  gui/$(id -u)/com.<user>.claude-getty-<pair>` per pair), delete
  `~/.config/systemd/user/agent-getty@.service` (macOS: `~/.local/share/laptop-setup/launchd/com.<user>.claude-getty-*.plist`) and
  `~/.local/bin/agent-getty`, then `systemctl --user daemon-reload`; `agy remote-control stop`
  if agy/personal was listed. Before removing agent-start or its state, stop the machine manager jobs for `claude/agentd`.
  On Linux run `systemctl --user disable --now agentd-upkeep.timer agent-start-reap.timer agentd-restart.timer agent-start-revive.service`.
  Then stop any runs still in progress with `systemctl --user stop agentd-upkeep.service agent-start-reap.service agentd-restart.service`.
  On macOS use `launchctl bootout gui/$(id -u)/<label>` for each of `com.<user>.claude-agentd-upkeep`,
  `com.<user>.claude-agent-reap`, `com.<user>.claude-agentd-restart` and `com.<user>.claude-agent-revive`, then delete
  their plists under `~/.local/share/laptop-setup/launchd`.
  The restart and revive jobs do not take a launch they started down with them (`KillMode=process`; the macOS plists
  abandon the process group, and `bootout` returns before teardown): on either system wait until
  `pgrep -u "$USER" -f '/(agent-start (restart|resume|revive)|agentd-restart)( |$)'` prints nothing before you go on
  (open session viewers do not match).
  Run `agent-start list`, then `agent-start stop <session>` for each (it keeps a worktree with changes and says so),
  and delete `~/.local/bin/agent-start`, `~/.local/libexec/agent-start` and, once you have read the results in it,
  `~/.local/state/agent-start`. Remove `~/.local/bin/agentd`, `~/.local/bin/agentd-restart`, `~/.local/bin/agentd-recover`,
  `~/.local/share/agentd`, `~/.local/state/agentd` and, to sign it out, `~/.claude-manager`. The old `claude-orchestrator.service` this replaced: `tmux kill-session -t
  personal-<claude_orchestrator_name>` if its session is still running. The `bubblewrap` and `socat` packages can stay (restoring `settings.json` removes the
  sandbox requirement); `sudo dnf remove socat` if wanted. The hourly instruction sync rewrites restored instruction files from
  `main`: first `systemctl --user disable --now laptop-agent-config-sync.timer` (macOS: `launchctl bootout
  gui/$(id -u)/com.laptop-setup.agent-config-sync`), delete `~/.config/systemd/user/laptop-agent-config-sync.{service,timer}` (macOS:
  `~/.local/share/laptop-setup/launchd/com.laptop-setup.agent-config-sync.plist`), `~/.local/bin/laptop-agent-config-sync` and
  `~/.config/laptop-setup/agent-sync`, or set `agent_config_sync_enabled: false` and re-apply. Browser tools: set
  `agents_browser_cli_enabled: false` and re-apply (removes `~/.local/bin/playwright-cli` and
  `~/.config/laptop-setup/playwright-cli`), or delete both by hand; first stop open sessions with the private copy
  (the wrapper refuses it): `node ~/.config/laptop-setup/playwright-cli/node_modules/@playwright/cli/playwright-cli.js
  kill-all`. Delete `~/.cache/playwright-cli` (agents' snapshots, test-account profiles and saved
  state) and `~/.config/laptop-setup/native-messaging-hosts.json`. Agents Chrome profile: delete
  `~/.local/bin/chrome-agents` (the next apply puts it back); the profile, its sign-ins and Claude in Chrome are yours,
  made by hand, so remove the extension in `chrome://extensions` or delete the profile in Chrome's profile menu. The seeded `claudeInChromeDefaultEnabled: false` in
  `~/.claude.json`, `~/.claude/.claude.json` and `~/.claude-per2/.claude.json` is an ordinary setting: change it in
  `/config`, or remove the key with Claude closed (`jq 'del(.claudeInChromeDefaultEnabled)'`); re-applying with the
  tool off still seeds it where absent.

## drive_sync

- **Why:** `~/drive/<account>/` pushed one way to Google Drive for large artifacts that must outlive the machine
  ([drive-sync.md](drive-sync.md)). Opt-in: nothing happens until `drive_sync_accounts` lists an account.
- **Breaks if wrong:** a push deletes Drive files that were deleted locally (they stay in Drive's trash for 30 days);
  two machines with the same `drive_sync_host` would delete each other's files, so the role rejects generic names and
  a push refuses to empty a non-empty Drive copy.
- **Verify:** `make verify CHUNK=drive_sync` (`drive-sync-auth`: each account has a token; `drive-sync-push`: the push
  unit, or on macOS the LaunchAgent's last exit code, has not failed; not applicable on a work machine);
  `drive-sync status`.
- **Undo:** `systemctl --user disable --now drive-sync-push.timer`, delete `~/.config/systemd/user/drive-sync-push.{service,timer}`,
  `~/.local/bin/drive-sync`, `~/.config/drive-sync/` and `~/.config/rclone/drive-sync.conf` (the tokens), then
  `systemctl --user daemon-reload`. macOS: `launchctl bootout gui/$(id -u)/com.laptop-setup.drive-sync-push` (`user/$(id -u)/...` if loaded without a
  graphical login), delete
  `~/.local/share/laptop-setup/launchd/com.laptop-setup.drive-sync-push.plist` and `~/.local/state/log/drive-sync-push.log`, plus the
  same command and config files. `~/drive/` and the Drive copies are data: keep or delete them by hand. Revoke the
  tokens at Google Account > Security > Third-party access; that cuts every machine seeded from the same token too.
  Tokens copied into the vault (`vault_drive_tokens`) stay there until removed with `make vault-edit`. Work machines
  (`profile: work`) refuse any `drive_sync_accounts` entry; applying the chunk there removes the timer or LaunchAgent and
  the `drive-sync` command. They may list `drive_sync_readonly_accounts` instead (pull-only, `drive.readonly`): undo that by
  emptying the list and applying (removes `~/.local/bin/drive-pull`), then delete the `[drive-<account>-ro]` section of
  `drive-sync.conf` (its token) by hand and revoke the client as above; `~/drive/<account>/.pulled` is data, kept.
  `make verify CHUNK=drive_sync` there also runs `drive-pull-readonly` (no push job loaded or left over, no `[drive-*]`
  section besides the configured `-ro` ones, every `-ro` is one `type = drive` with one `scope = drive.readonly` and no other setting, `drive-pull`
  present). A `-ro` section that predates the role and holds a token of another scope makes the apply fail: delete it, revoke
  the client, apply, then `drive-pull auth <account>`; a token under a read-only scope line that `drive-pull auth` did not enrol
  here is never used until that command runs and changes the token (`~/.local/state/drive-pull/<account>.enrolled` names its hash; docs/drive-sync.md, "A remote that
  existed before").
  Removing one account from `drive_sync_accounts` (or all of them, which also stops the timer) leaves its
  `[drive-<account>]` section and token in `drive-sync.conf` and its `~/drive/<account>/`: delete those by hand.

## repos

- **Why:** git clones under `~/src`, plus the opt-in notes clone. Requires `ssh_client` and `dotfiles` (SSH keys, pinned
  `known_hosts` and `~/.ssh/config` decide which hosts clone). Internal hosts also need a connected VPN: the `redhat` chunk installs the
  client but comes later in the order (it is medium risk), and connecting needs an interactive sign-in, so re-run
  `make apply CHUNK=repos` once the VPN is up.
- **Breaks if wrong:** nothing system-level, but only missing directories are cloned, so `~/src` (and `~/notes`, when `notes_enabled`) can
  hold clones that predate the chunk, and any clone can hold unpushed commits, stashes or untracked files.
- **Verify:** no check mapped, so `make verify CHUNK=repos` exits 1 ("state is unknown") by design; run `make plan CHUNK=repos` and
  confirm changed=0. Repos on an unreachable VPN host or an unseeded SSH host are filtered out before cloning, so changed=0 does not
  cover them. The role warns and skips existing checkouts without a single matching `origin`. Check the destination and
  `git -C <dir> remote get-url --all origin` before correcting the repo list or moving a checkout aside.
  Plan also skips "Configure fork remotes" (check mode clones nothing), so a later real run can still report `extra_remotes`
  as added.
- **Undo:** consider only clones this run created (check the "Clone repositories" items that changed). Keep the clone if
  any check fails, if `git -C <dir> worktree list` shows another worktree, or if either `git -C <dir> stash list` or
  `git -C <dir> log HEAD --branches --tags --not --remotes` shows work. Review `git -C <dir> status --porcelain --ignored --untracked-files=all`
  and delete only after saving all changes, untracked files and any ignored files worth keeping. Never delete `~/src` or `~/notes` (`notes_repo_path` in
  `roles/notes/defaults/main.yml`) wholesale. The lfs filter in `~/.config/git/config` belongs to `dotfiles`; undo it there.

## containers

- **Why:** rootless podman pull policy and fully-qualified image names.
- **Breaks if wrong:** pulls from registries outside `containers_policy_unsigned_registries` (and, on DNF hosts, the Red Hat registries,
  which need a valid signature) are rejected; short image names fail once the FQIN drop-in is deployed (only without a system
  `/etc/containers/registries.conf`, or with `containers_enforce_fqin_override: true`). The chunk also writes `containers.conf`
  (`k8s-file` log driver, so `journalctl --user` no longer shows container logs; pids and nofile limits) and enables `podman.socket`.
  On Linux it needs sudo (macOS has no root steps here and no prompt): it writes the rootless-podman prerequisites and
  `loginctl enable-linger` (`sys_signin` applies the same rules), except on RHEL CSB (`csb_rhel`), where IT owns them (ask IT). A user
  without a line in `/etc/subuid` or `/etc/subgid` gets `$USER:<start>:65536`, starting at the highest end of any existing range (at
  least 165536); an existing range is never changed. It also writes kind's kernel modules (iptables, `br_netfilter`, `nf_conntrack`,
  `overlay`) to `/etc/modules-load.d` (the same files as `sys_sysctl`) and loads them; a load refused by `sys_optional`'s module lock
  happens at the next boot. With `NOSUDO=1` those root steps are skipped.
- **Verify:** `make verify CHUNK=containers` (`fqin-enforcement`, `containers-policy`; on macOS also `podman-machine`,
  `docker-shim` and `podman-machine-registry-login`). With the stock Fedora
  `/etc/containers/registries.conf` (it lists unqualified search registries) and `containers_enforce_fqin_override: false` (the default),
  the drop-in is skipped and `fqin-enforcement` passes with a "not enforced" note. Set the override to `true` to enforce.
- **macOS:** the chunk creates the podman machine VM (`containers_macos_machine_*`), starts it and loads
  `~/.local/share/laptop-setup/launchd/com.laptop-setup.podman-machine.plist`. Every 5 minutes it runs
  `~/.local/libexec/podman-machine-ensure`, which starts a stopped machine unless `~/.local/state/podman-machine.hold`
  exists (touch it before `podman machine stop` to keep the machine stopped) and trims a running machine's disk hourly.
  Undo: `launchctl bootout gui/$(id -u)/com.laptop-setup.podman-machine`, delete the plist and the ensure script, then
  `podman machine rm`. A VM
  whose first boot was interrupted lands in emergency mode: `podman machine rm -f`, then re-run the chunk.
- **Undo:** if `distrobox` is enabled, remove it from `rollout_enable` as well (it requires `containers`; `make containers` refuses the
  config otherwise). Then set `containers_policy_enabled: false` and/or `containers_enforce_fqin: false` (and
  `containers_environment_d_enabled: false` to remove only an unchanged generated
  `~/.config/environment.d/containers.conf`, `containers_prune_enabled: false` to disable periodic pruning) in `config.yml`,
  then run `make containers`. Cleanup removes `~/.config/containers/policy.json` without a backup. It removes
  `registries.conf.d/50-fqin.conf` and the Linux prune units only when they match the generated files. Check any retained
  timer with `systemctl --user status podman-prune.timer`. The flags do not touch the rest of
  the chunk. Check any retained environment file for exports you still want to remove. If opting in replaced your file,
  restore its `containers.conf.<timestamp>~` backup in `~/.config/environment.d/`.
  Run `systemctl --user disable --now podman.socket`, and restore the pre-chunk `~/.config/containers/containers.conf` from its
  oldest `containers.conf.<timestamp>~` (or delete the file if there was none). Restore the oldest `policy.json.<timestamp>~` only if you
  had your own file before the chunk; newer backups are older generated files. The subuid/subgid lines, linger and kind modules stay
  (shared with `sys_signin` and `sys_sysctl`; undo there).

## distrobox

- **Why:** dev container for tools the host cannot run (CSB).
- **Breaks if wrong:** needs the rootless-podman prerequisites from `## containers`, and `distrobox` from the `packages` chunk applied
  first. Without the `distrobox` binary the role falls back to Toolbx when `toolbox` exists: no `distrobox.ini` network or cgroup
  settings. Apply `packages`, then rebuild with `make container-rebuild`. While fapolicyd enforces, neither it nor
  `make container` (below) creates or replaces a container. If `~/.config/distrobox/distrobox.ini` lacks the generated
  first-line header, provisioning stops before assembly. Keep your definitions by setting `distrobox_ini_path` to a separate file.
- **Verify:** `make verify CHUNK=distrobox` (`distrobox-container`). With the vault still the empty stub the role defers container
  creation, the check is WARN and the command exits 1; that is expected, not a failed chunk. Populate the vault
  (`make setup-yubikeys`, `make ssh-keys`, then `make vault-init`), then `make container` and re-verify.
- **Undo:** `podman rm -f fedora-dev` (or the configured `container_name`; works for Distrobox and Toolbx containers). Then remove the
  exported wrappers that would shadow host tools:
  `for f in oc kubectl golangci-lint; do grep -q '^# distrobox_binary' ~/.local/bin/$f 2>/dev/null && rm ~/.local/bin/$f; done`.
  Tools Go-installed into the shared `~/go/bin` stay; delete them by hand if unwanted.
  Remove only the generated `distrobox.ini` or restore the previous version from its adjacent `distrobox.ini.<timestamp>~` backup.

## chrome

- **Why:** personal Chrome profiles from git instead of Chrome Sync ([chrome.md](chrome.md)). Apply with `make apply CHUNK=chrome`
  (needs the desktop chunk enabled; Chrome quit). A `config.yml` that lists `rollout_enable` must add `chrome`, or the page zoom
  (`desktop_chrome_page_zoom`, set by this chunk since it left the desktop chunk) is no longer applied; until then the Chrome checks
  read "not applicable".
- **Breaks if wrong:** a bad site setting or policy in a personal profile; on a machine whose policy is not ours nothing is written
  under `/etc` or `/Library`.
- **Verify:** `make verify CHUNK=chrome` (`chrome-profiles`, `chrome-policy`); `make smoke-test` adds `chrome-extensions`.
- **What it writes:** each profile's page zoom and the personal profiles' color scheme, site settings and (where
  machine policy is not ours) privacy preferences in `Preferences`, written only while Chrome is closed; where machine policy is ours,
  `/etc/opt/chrome/policies/{recommended,managed}/laptop-setup.json` and extension files listed in
  `/var/lib/laptop-setup-chrome-extensions.json` (Linux), or `com.google.Chrome` user defaults and
  `/Library/Application Support/Google/Chrome/External Extensions` (macOS). Undo: `desktop_chrome_manage: false` and
  `desktop_chrome_page_zoom: ''`, then `make apply CHUNK=chrome` removes the policy and extension files: Chrome uninstalls those extensions,
  with their local data, at its next start. Preferences stay as set until changed in Chrome's Settings.
  Search engines (`desktop_chrome_search_engines`): rows in each personal profile's `Web Data` (`keywords`), the previous file
  kept as `Web Data.laptop-setup-bak`, and the record `~/.config/laptop-setup/chrome-search-engines.json`. Undo while
  management is still on: `desktop_chrome_search_engines: []` and `make apply CHUNK=chrome` (Chrome quit) removes the engines
  the role added; turning management off first leaves them (no profile counts as personal then). By hand: Settings > Search
  engine > Manage search engines. Last resort: `Web Data.laptop-setup-bak` holds the file as it was before the latest change
  only, and copying it over `Web Data` (Chrome closed) also reverts everything else in it (autofill entries, addresses).
  Profile names ([chrome.md](chrome.md#names-in-the-profile-picker)): `Local State` and the two profiles' `Preferences`
  (previous files kept as `.laptop-setup-bak`), and the record `~/.config/laptop-setup/chrome-profile-names.json`. Undo:
  rename, or change the avatar and theme, in Chrome: a name you choose stays.
- **Claude extension:** it is now allowed but not installed (`install: false`), so the first apply after that change
  removes its external-extension file and Chrome uninstalls Claude, with its local data, from every profile it had put
  it in (the apply warns once). Apply, restart Chrome, then install it by hand in the Agents profile
  ([chrome.md](chrome.md#agents-and-the-browser)). Undo: `desktop_chrome_extensions_extra: [{id:
  fcoeoabgfenejglbffodgkkbkcdhcgfn, name: Claude}]` in `config.yml` and `make apply CHUNK=chrome` installs it everywhere
  again (its data does not come back).
- **Undo:** see above; `Preferences.laptop-setup-bak` beside each profile's `Preferences` holds it as it was before the latest change.

## login_shell

- **Why:** zsh as the login shell. Before applying, record the current shell:
  `[ -e ~/login-shell-before.txt ] || getent passwd $USER | cut -d: -f7 | tee ~/login-shell-before.txt` (the guard keeps a second run from
  overwriting it with `/bin/zsh`).
- **Breaks if wrong:** sudo and login resolve the account through sssd, so a broken sssd change can lock out the only account. If sssd will
  not start, sudo stops working: use `## Rescue boot` and in the chroot delete `/etc/sssd/conf.d/90-laptop-setup-shell.conf`. Have a local
  root break-glass first, as for system chunks.
- **Verify:** `make verify CHUNK=login_shell` (`login-shell-zsh`) and a fresh TTY login.
- **Undo:** on a local account `sudo usermod -s "$(cat ~/login-shell-before.txt 2>/dev/null || echo /bin/bash)" $USER`. On an SSSD account,
  in order:
  1. Remove `login_shell` from `rollout_enable`.
  2. `sudo rm /etc/sssd/conf.d/90-laptop-setup-shell.conf`.
  3. `sudo sssctl config-check && sudo systemctl restart sssd`; `getent passwd $USER` must show the old shell.
  4. `sudo sss_cache -E`. Only now remove zsh if wanted.

## agents_swarm

- **Why:** `agent-swarm` ([agent-swarm.md](agent-swarm.md)): validates, signs and snapshots the owner's spec of each machine's
  agents. Off by default (`agent_swarm_enabled: false`); it starts nothing until `make fleet-ensure-on`, whose timer then keeps the
  signed standing agents running.
- **Breaks if wrong:** a bad list, once signed, is what the timer starts. A wrong `agent_swarm_allowed_signers` makes
  `agent-swarm apply` refuse every spec (empty or wrong key) or accept a spec signed by that key; the role accepts only
  `sk-ssh-ed25519` touch keys.
- **Verify:** `make verify CHUNK=agents_swarm` (`agent-swarm`: the wrapper runs and the shipped example passes
  `validate --syntax-only`; PASS when off), then `agent-swarm status`.
- **Undo a bad list:** `make fleet-ensure-off`, then an agent stages the earlier list with a `serial` above the bad one's (an older
  serial is refused; the last signed lists are in `~/.local/state/agent-swarm/applied/`), `make fleet-sign`, `agentd stop SESSION` for
  each session that `agent-swarm ensure --plan` says is left behind or runs an older definition, `make fleet-ensure-on`.
- **Undo:** set `agent_swarm_enabled: false` and apply the chunk again: it removes `~/.local/bin/agent-swarm` and
  `~/.local/libexec/agent-swarm` (script, settings, allowed signers, example). The owner's spec folder (`agent_swarm_dir`)
  and the applied snapshots in `~/.local/state/agent-swarm` stay; delete them by hand if wanted.

## delegate_cron

- **Why:** `delegate-cron` (`docs/delegate-cron.md`, written with the script): a user timer (systemd on Linux, a LaunchAgent on macOS)
  that runs `delegate run` for the tasks in the owner's signed catalog, with no LLM session of its own. Off by default
  (`delegate_cron_enabled: false`). Needs no sudo and no touch to apply; the one owner step is signing the catalog
  (`make fleet-sign`, listed by `make owner-todo`).
- **Breaks if wrong:** it spends other accounts' quota on schedule. Runs are read-only and capped by the signed catalog; an unsigned
  or changed catalog runs nothing. Never run it together with the macOS lapse burner (a verified
  catalog removes the burner; nothing takes over its spending on a Mac).
- **Verify:** `make verify CHUNK=delegate_cron` (`delegate-cron`: deployed and `--help` runs; PASS when off), then
  `delegate-cron verify` (exit 0: signed and current) and `delegate-cron status`.
- **Undo:** `delegate-cron pause` stops new starts at once with no change to the checkout (runs already going finish). To remove it, set
  `delegate_cron_enabled: false` and apply the chunk again: the timer and command go; the catalog folder (`delegate_cron_dir`) and the
  per-task logs stay, delete them by hand if wanted. On macOS turning the chunk off does not bring the lapse burner back: apply
  `make apply CHUNK=agents` for that.

## Everything scheduled off

No one switch covers both schedulers. In this order:

1. `make fleet-ensure-off`: no standing agent is started or restarted.
2. `delegate-cron pause`: no timed run starts. Runs already going finish.
3. `agentd fleet status`, then `agentd stop NAME` for each standing agent that should not go on: the steps above end none.

Undo with `delegate-cron resume` and `make fleet-ensure-on`.

## redhat

- **Why:** Red Hat IT tooling: VPN client (RHEL CSB also: certificates, splunk shell).
- **Breaks if wrong:** a bad VPN or certificate package fails the dnf transaction; failures are recorded in the CSB report, not
  fatal. On RHEL CSB the role sets the IT-owned `splunk` account shell to nologin (`roles/redhat/tasks/main.yml`).
- **Verify:** no check mapped.
- **Undo:** `sudo dnf remove` the VPN client and certificate packages the role installed; IT's own VPN client is untouched. For
  `splunk`: `sudo usermod -s <old shell> splunk` (old shell from the snapshot `/etc/passwd`); tell IT first, it is their account.

## repos_dnf

- **Why:** third-party dnf repositories (RPM Fusion, Tailscale and similar).
- **Breaks if wrong:** a bad repo or key breaks `dnf` until removed. IT's repo files are never edited.
- **Verify:** no check mapped; `dnf repolist`.
- **Undo:** delete the `.repo` files the role wrote under `/etc/yum.repos.d` (RPM Fusion ones belong to the `rpmfusion-free-release` /
  `rpmfusion-nonfree-release` packages: `sudo dnf remove` those instead), `sudo dnf versionlock delete google-cloud-cli acli` if the role
  pinned them (acli: the retired internal-mirror path), then `sudo dnf clean all`. Imported repo GPG keys stay in the rpmdb (harmless),
  as do the verified key files `/etc/pki/rpm-gpg/RPM-GPG-KEY-laptop-setup-<repo>` (one per repo the role wrote).
  With the Chrome repo on, `/etc/default/google-chrome` holds `repo_add_once="false"` so Chrome's package scripts leave the
  repo file alone; delete that line to give Chrome back its own repo setup.

## sys_baseline

- **Why:** baseline settings: SELinux enforcing, service masking, logind, journald, cron access, dconf/GDM locks, banners, firmware,
  timezone and locale.
- **Breaks if wrong:** masked units stop working (ABRT, cockpit, NFS/iSCSI by default (system_mask_nfs_server / system_mask_iscsi);
  openvswitch/OVN on the work profile; Bluetooth,
  ModemManager, avahi, cups-browsed depending on toggles); `cron.allow` blocks non-root crontabs.
- **Verify:** `make verify CHUNK=sys_baseline` (`selinux`, `login-banner`, `cron-allow-root`, `journald-persistent`, `ctrl-alt-del-masked`,
  `logind-idle-sec`, `fwupd-refresh-timer`).
- **Undo:** delete what the role created (restore from the snapshot where IT or the package owns the file), then
  `sudo systemctl daemon-reload`:
  - `/etc/systemd/logind.conf.d/99-hardening.conf`, `/etc/systemd/journald.conf.d/99-hardening.conf`;
  - `/etc/dconf/db/local.d/{50-hardening,51-screensaver}` and their `locks/` files, `/etc/dconf/db/gdm.d/03-hardening` and
    `locks/03-hardening`; then `sudo dconf update`; `/etc/gdm/custom.conf` (XDMCP line);
  - `/etc/cron.allow`, `/etc/at.allow`; restore `/etc/issue` and `/etc/issue.net`;
  - masks: list with `systemctl list-unit-files | grep masked`, then `sudo systemctl unmask <unit>` (including `passim`);
    `sudo systemctl disable --now fwupd-refresh.timer`; restore `/etc/fwupd/fwupd.conf` and `/etc/fwupd/remotes.d/lvfs.conf`;
  - `/etc/locale.conf`, `/etc/vconsole.conf`, timezone (`sudo timedatectl set-timezone <old>`), `/etc/bluetooth/main.conf`;
  - SELinux: the persistent mode is `/etc/selinux/config` (`sudo setenforce 0` is a temporary test only).
  - Power stack (only with `system_tlp_enabled: true`, default false): set it `false` and re-run the chunk (a guarded transition back to
    tuned), or by hand `sudo systemctl disable --now tlp`, unmask and enable the native service, `sudo dnf remove tlp`; delete
    `/etc/tlp.d/50-thinkpad.conf`.

## sys_sysctl

- **Why:** kernel hardening (ptrace scope, kptr restrictions, rp filter), core dumps, module blacklist, kernel modules for kind.
- **Breaks if wrong:** `ptrace_scope=1` blocks debugger attach to non-children; IPv6 router advertisements are off by default. The
  Bluetooth modules are blacklisted and unloaded live (`rfcomm bnep btusb bluetooth`), so a Bluetooth keyboard or mouse drops at this
  step: use a wired or dongle keyboard, or set `system_disable_bluetooth: false`.
- **Verify:** `make verify CHUNK=sys_sysctl` (`coredump-configured`, `modprobe-hardening`); `sysctl-ptrace-scope` and `sysctl-no-accept-ra`
  read the expected value from the deployed file; other sysctl values are not mapped.
- **Undo:** delete `/etc/sysctl.d/90-hardening.conf`, `/etc/modprobe.d/hardening.conf`,
  `/etc/systemd/coredump.conf.d/coredump.conf`, `/etc/security/limits.d/90-coredump.conf` and the kind modules in `/etc/modules-load.d`
  (iptables, bridge, overlay, `tun`, KVM, vhost; check `ls /etc/modules-load.d`). On RHEL CSB the role writes
  `/etc/sysctl.d/91-ansible-ipforward.conf` instead (delete it). Then `sudo sysctl --system` and reboot: re-reading files does not
  reset values already set in the running kernel.

## sys_time_dns

- **Why:** chrony NTS, DNS-over-TLS, dnf-automatic, the daily Flatpak update timer.
- **Breaks if wrong:** DoT fails on restricted networks (see `references/troubleshooting.md` § DNS). dnf-automatic applies all updates
  daily (`system_dnf_automatic_upgrade_type`), never reboots; a bad update lands without a prompt (`sudo dnf history undo last`).
  On a CSB host (`csb_detected`) chrony NTS and the DoT drop-in are not applied (an existing `99-dot.conf` is removed); dnf-automatic is
  skipped only on RHEL CSB (IT applies updates there) and runs on hybrid CSB Fedora, where IT's playbooks apply no OS updates. On hybrid
  CSB the chunk still enables systemd-resolved and writes `98-llmnr.conf`, which `llmnr-disabled` and `resolved-stale-cache` check. `make verify` passes
  `dnf-automatic` by design on RHEL CSB and FAILs `chronyd-service` unless IT already runs chronyd. IT-owned time and DNS config is never
  replaced.
- **Verify:** `make verify CHUNK=sys_time_dns` (`llmnr-disabled`, `resolved-stale-cache`, `chronyd-service`, `dnf-automatic`).
- **Undo:** on a CSB host (`csb_detected`) delete `/etc/systemd/resolved.conf.d/98-llmnr.conf` and run
  `sudo systemctl restart systemd-resolved`. On hybrid CSB Fedora also: `sudo systemctl disable --now dnf5-automatic.timer
  flatpak-update.timer`, delete `/etc/dnf/automatic.conf`, `/etc/systemd/system/dnf5-automatic.service.d/aide-update.conf`,
  `/etc/systemd/system/aide-rebaseline.service`, `/var/lib/aide/rebaseline-pending*` and
  `/etc/systemd/system/flatpak-update.{service,timer}`, and optionally `sudo dnf remove dnf5-plugin-automatic`. On other hosts:
  restore `/etc/chrony.conf` and `/etc/dnf/automatic.conf` from the snapshot (the role keeps no backup); delete
  `/usr/local/bin/laptop-setup-validate-chrony` and `/etc/systemd/resolved.conf.d/{98-llmnr,99-dot}.conf`, then
  `sudo systemctl restart systemd-resolved`; `sudo systemctl disable --now dnf5-automatic.timer` (`dnf-automatic.timer` on dnf4);
  with AIDE on, delete `/etc/systemd/system/aide-rebaseline.service`,
  `/etc/systemd/system/dnf5-automatic.service.d/aide-update.conf` and `/var/lib/aide/rebaseline-pending*`;
  `sudo systemctl disable --now flatpak-update.timer` and delete `/etc/systemd/system/flatpak-update.{service,timer}`.

## sys_optional

- **Why:** session timeout, AIDE, weekly setuid scan, GRUB password, kernel module-load lock; each is off or opt-in except the scan.
- **Breaks if wrong:** `system_tmout` ends idle shells; AIDE adds log volume; a GRUB password blocks the `e` edit in
  `## Rescue boot`; the module lock is one-way (below).
- **After later system chunks:** with AIDE on, each later system chunk edits monitored paths; run `make aide-rebaseline` after each, or the
  daily check alerts.
- **Verify:** `make verify CHUNK=sys_optional` (`setuid-scan-timer`, `aide-baseline`: with `system_aide_enabled: true`, aide installed and
  `/var/lib/aide/aide.db.gz` built, which needs the sudo re-run; passes when AIDE is off). The timeout and GRUB password have no mapped
  check.
- **Undo:**
  - To disable the timeout, set `system_tmout: 0` and re-run the role. It removes `/etc/profile.d/tmout.sh` and the timeout lines in
    `/etc/zshrc`, `/etc/zsh/zshrc` and `/etc/bash.bashrc` only while they keep the form it writes (any number of seconds); other edits are kept with a warning.
  - AIDE: set `system_aide_enabled: false` and re-run. Only an unmodified, role-shipped dnf or dnf5
    `aide-update.conf` hook is removed. The timer and services remain in place along with the package, configuration,
    databases and pending markers. To stop scheduled checks, run `sudo systemctl disable --now aide-check.timer`.
  - Setuid scan (`system_setuid_scan_enabled`, default on, independent of AIDE): set it `false` and re-run, or
    `sudo systemctl disable --now setuid-scan.timer` and delete `/usr/local/lib/setuid-scan.sh`, `setuid-scan.{service,timer}`
    in `/etc/systemd/system` and `/var/lib/setuid-scan/`; `sudo systemctl daemon-reload`.
  - GRUB password: set `system_grub_password_enabled: false` and re-run `make apply CHUNK=sys_optional` with the encrypted vault
    unlocked. The role removes `/etc/grub.d/40_laptop_setup_password` and `/etc/grub.d/41_protect_entries`, then regenerates GRUB.
    Both enable and disable remove the old CIS 1.4.2 comment and its adjacent root superuser and password lines from
    `/etc/grub.d/40_custom` only when the whole legacy stanza matches. Other accounts and menu entries remain.
    Review any edited legacy stanza manually. Restore entries overwritten by older runs from your backup.
  - Module lock (`system_modules_disabled`, default 0): once `kernel.modules_disabled=1` is active only a reboot clears it. Setting 0
    stops, disables and removes `kernel-modules-lockdown.service`; the role does not remove
    `/usr/local/libexec/laptop-setup-wait-firewalld.py`, so delete it by hand (`sudo rm /usr/local/libexec/laptop-setup-wait-firewalld.py`).

## sys_mounts

- **Why:** `nosuid`, `nodev`, `noexec` on world-writable mounts.
- **Breaks if wrong:** an invalid `fstab` stops boot; `/home` `nosuid` can break `sudo` inside the dev container (not verified).
- **Verify:** `make verify CHUNK=sys_mounts` (`tmp-hardening`, `shm-hardening`, `home-nosuid`, `boot-hardening`, `boot-efi-hardening`);
  `sudo findmnt --verify`.
- **Undo:** restore the backup with the oldest date in its name (`ls /etc/fstab.*~ | sort -t. -k3 | head -1`; names start with the
  PID, so do not sort by name alone; each edit made one), then `sudo findmnt --verify` before rebooting. Delete
  `/etc/systemd/system/tmp.mount.d/hardening.conf` and the remount units the role wrote under `/etc/systemd/system`
  (`dev-shm-harden.service`, and `boot-harden.service` or `boot-efi-harden.service` where present), then
  `sudo systemctl daemon-reload`.

## sys_lockdown

- **Why:** kernel lockdown (`lockdown=integrity`), `vsyscall=none`, `init_on_free`, IOMMU arguments.
- **Breaks if wrong:** boot failure; endpoint agents that load kernel code can stop working (behaviour under lockdown unverified).
  Needs a reboot to take effect.
- **Verify:** `make verify CHUNK=sys_lockdown` (`kernel-lockdown`, `kernel-cmdline`); agents' health. Secure Boot turns lockdown on by
  itself, so `kernel-lockdown` also wants `lockdown=` in `/proc/cmdline`: before the reboot it is WARN ("reboot pending") even after a
  correct apply. Smoke `luks-no-keyfile` WARNs while `rd.luks.key` names a keyfile on an unencrypted partition such as `/boot`.
- **Undo:** if it boots, set `system_kernel_lockdown: ''` and re-run: this removes only `lockdown=`; `vsyscall=none`, `init_on_free=1`
  and the IOMMU arguments stay until `grubby --remove-args`. If it does not boot, see `## Rescue boot`, then restore `/etc/default/grub`
  and `/etc/kernel/cmdline` from the snapshot (the role keeps no backup). `system_remove_luks_key: true` (default false) removes
  `rd.luks.key` from the kernel arguments and has no undo: restore the arguments from the snapshot.

## sys_auditd

- **Why:** audit trail for sensitive file access.
- **Breaks if wrong:** if the audit log is ingested by a SIEM, a noisy rule set becomes telemetry volume; a halting `disk_full_action`
  could stop the machine (unverified).
- **Verify:** `make verify CHUNK=sys_auditd` (`auditd-service`, `auditd-rules`).
- **Undo:** delete `/etc/audit/rules.d/claude-code.rules` and `/etc/audit/claude-code-policy.json`, then `sudo augenrules --load`.
  The chunk also disables `systemd-journald-audit.socket` (journald copied every audit record into the journal): to undo, run
  `sudo systemctl enable --now systemd-journald-audit.socket` and `sudo systemctl restart systemd-journald`.
  On non-CSB hosts (`-e 2`, immutable) that reload fails with EPERM and the removed rules stay active until the next reboot; boot then
  loads the rules without them. On CSB-detected hosts (`-e 1`) the reload applies immediately.
  Restore `/etc/audit/auditd.conf` from the snapshot (overwritten with no backup; skipped on CSB-detected hosts). Empty watch-parent
  directories the helper created (for example `/etc/usbguard`, `/var/lib/aide`, `~/.gnupg`, `~/.aws`, `~/.kube`) are harmless. The role
  also deletes `-a task,never` lines from the `/etc/audit/rules.d/*.rules` files (for example a copy of the packaged
  `10-no-audit.rules`, where present) with no backup: restore that file from the snapshot. With AIDE on, run `make aide-rebaseline`
  afterwards.

## sys_usbguard

- **Why:** block unknown USB devices.
- **Breaks if wrong:** devices connected when USBGuard starts are kept (`PresentDevicePolicy=keep`), but a keyboard, dock or security
  key plugged in later (or re-plugged) is blocked unless a rule allows it. Run `make usb-add` with every device you use attached first.
- **Verify:** `make verify CHUNK=sys_usbguard` (`usbguard`, `usbguard-implicit-policy`, `usbguard-yubikey-rule`; the last two read 0600
  files, so run as root).
- **Undo:** `sudo systemctl disable --now usbguard`, or `system_install_usbguard: false` and re-run (the role stops and disables it).
  Restore `/etc/usbguard/rules.conf` and `usbguard-daemon.conf` from the snapshot (overwritten/edited, no backup).

## sys_signin

- **Why:** sudo logging and `use_pty`, password quality, faillock, `pam_wheel`, account aging, rootless-podman prerequisites.
- **Breaks if wrong:** PAM changes can lock the account out. The sudoers drop-in scopes `log_input,log_output`, `umask=0027` and
  `use_pty` to non-root invokers (`Defaults:!root`), so IT's root-run automation is unaffected. On non-CSB hosts root is locked
  (`password_lock`), so a "known root password" break-glass no longer works: use `## Rescue boot`.
- **Verify:** `make verify CHUNK=sys_signin` (`authselect-check`, `authselect-faillock`, `authselect-pwhistory`, `sudoers-hardening`,
  `pam-wheel`).
- **Undo:**
  - PAM: `sudo authselect select <saved profile> <saved features> --force` from `authselect-current.txt` (the role's own PAM backup
    is deleted after the run).
  - Sudoers: delete `/etc/sudoers.d/99-hardening` (and a `go-env` drop-in if present); check with `sudo visudo -c`.
  - `pam_wheel` line in `/etc/pam.d/su`: remove it, or `system_pam_wheel_su: false` and re-run.
  - Restore `/etc/security/{faillock,pwquality,pwhistory}.conf` from the snapshot; delete `/etc/tmpfiles.d/sudo-io.conf` and
    `/etc/logrotate.d/sudo`; `sudo systemctl unmask fprintd.service` if `system_disable_fingerprint` is true.
  - Aging (every host except RHEL CSB): `sudo useradd -D -f -1`, plus `sudo chage -M 99999 -I -1 $USER` only for a local
    `/etc/shadow` account (SSSD/IPA users are skipped by the role), and the snapshot copy of `/etc/login.defs`. Root:
    `sudo passwd -u root` helps only if a root password was ever set.
  - Rootless podman: `loginctl disable-linger $USER`; remove the `<user>:` lines the role added (`<start>:65536`) from `/etc/subuid` and `/etc/subgid` only
    if nothing else uses the range (containers and distrobox depend on them).

## ssh_authorized_keys

- **Why:** key-only login needs exactly the vault keys (each line of `vault_ssh_auth_key_pub`) in `authorized_keys`.
- **Breaks if wrong:** the exclusive write removes every key not in the vault, so run `make ssh-keys` with the backup YubiKey
  before `make vault-init` (later: add its `.pub` line with `make vault-edit`); with sshd hardened an RSA key is rejected.
- **Verify:** `make verify CHUNK=ssh_authorized_keys`; log in from a second device with the new key before closing any session.
- **Undo:** restore `~/.ssh/authorized_keys` from `~/authorized_keys.before` (the `cp -a ~/.ssh/authorized_keys` line of the snapshot block:
  run it just before this chunk if no system chunk has been run yet; the role takes no copy. `make backup` also copies this file, but
  the copy taken just before the write is the reliable restore point), keeping a console or second session open until then.

## sys_remote_access

- **Why:** inbound SSH over Tailscale (the corporate VPN client does not carry inbound SSH); sshd on port 722, ed25519 or FIDO2 keys
  only. IT's sshd drop-in (`99-csb-remote-access.conf`) and the `redhat` zone file are not rewritten; the local `ssh` service they
  reference now points at the sshd port. The default zone (now `drop`), the `drop` zone and
  the `trusted` zone (tailscale0) are changed (see Undo); the IT-managed `FedoraWorkstation` zone is left alone on CSB hosts.
- **Breaks if wrong:** an unaccepted key or a firewall/sshd mismatch locks out remote access. On hybrid CSB Fedora with `ssh_port`
  other than 22, the firewalld `ssh` service is repointed to the sshd port; `tailscale0` is in the `trusted` zone, so no port rule is
  needed for the tailnet.
- **Verify:** `make verify CHUNK=sys_remote_access` (`sshd-hardening`, `sshd-port`, `sshd-port-bound`, `firewall-ssh-port`,
  `firewall-tailscale-permanent`); login from a second tailnet
  device, `sudo sshd -T`, and a local console login.
- **Interrupted by a reboot or power loss:** if sshd then fails `sudo sshd -t`, move the drop-in it names (yours, not
  `00-hardening.conf`) out of `sshd_config.d`, check again, `sudo systemctl start sshd`, then rerun the chunk. A `.pending-*`
  directory there holds drop-ins the run had set aside.
- **Undo:** keep a working session open until a fresh login succeeds. Most of these steps are skipped on RHEL CSB.
  1. sshd: delete `/etc/ssh/sshd_config.d/00-hardening.conf`, `sudo systemctl reload sshd`. The role also adds an `Include` line to
     `/etc/ssh/sshd_config` (backup `sshd_config.<pid>.<YYYY-MM-DD@HH:MM:SS>~`) and deletes every other
     `sshd_config.d/*.conf` except its own, the package-owned crypto-policy and `50-redhat.conf` files and, on `csb_detected` hosts, IT's
     `99-csb-remote-access.conf` (leave that one to IT): restore the others from the snapshot. Last, once sshd is back on port 22,
     `sudo systemctl unmask sshd.socket` (the role masks it; skipped on RHEL CSB).
  2. Firewall: delete `/etc/firewalld/services/ssh.xml`. The default zone becomes `drop`, physical interfaces move into it with a
     permanent `722/tcp` rule. Using `~/net-before.txt` from the snapshot:
     `sudo firewall-cmd --set-default-zone=<previous>`, `sudo firewall-cmd --permanent --zone=drop --remove-port=722/tcp`, for each
     interface that `--get-active-zones` in `~/net-before.txt`
     lists in another zone `sudo firewall-cmd --permanent --zone=<its zone> --change-interface=<if>`,
     on non-CSB hosts only, `sudo firewall-cmd --permanent --zone=FedoraWorkstation --add-service={ssh,dhcpv6-client,samba-client}` (the
     role also removed the
     1025-65535 tcp/udp ports there: re-add only if wanted), then `sudo firewall-cmd --reload`. Zone files are also in the snapshot
     `/etc/firewalld/`.
  3. SELinux: `sudo semanage port -d -t ssh_port_t -p tcp 722`, only after sshd is back on port 22.
  4. Crypto policy: only on hosts that are not `csb_detected` (a CSB host keeps IT's policy, nothing to undo), `crypto_policy.yml` runs
     `update-crypto-policies --set DEFAULT:NO-SHA1`, which also affects TLS, dnf and Kerberos, and restarts
     sshd and chronyd. Undo there: `sudo update-crypto-policies --set <previous>` (`DEFAULT` on stock Fedora; value in `~/net-before.txt`).
  5. NetworkManager: delete `tailscale.conf`, `99-wifi-powersave.conf`, `99-dhcp-privacy.conf` and `99-dns.conf` under
     `/etc/NetworkManager/conf.d`, `sudo systemctl restart NetworkManager`, and
     `sudo firewall-cmd --permanent --zone=trusted --remove-interface=tailscale0 && sudo firewall-cmd --reload`.
  6. Broad alternative: extract `/etc/firewalld/` and `/etc/NetworkManager/` from the snapshot to a scratch directory and copy single
     files back.
