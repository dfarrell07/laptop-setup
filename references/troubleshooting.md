# Troubleshooting

Symptom first, grouped by area; chunk errors come first. Per-chunk undo steps and the rescue-boot recipe are in
[docs/rollout-recovery.md](../docs/rollout-recovery.md). First-run steps are in
[docs/first-provision.md](../docs/first-provision.md). Set overrides in `config.yml`, then re-run the named make target.

## Chunk selection

- a role target (`make dotfiles`...) does nothing: its chunk is not in `rollout_enable`; `make status` shows ON/off, add it to `config.yml`
- `chunk 'x' is not enabled; add it to rollout_enable` (`make apply CHUNK=x`, `plan`, `verify`): add the chunk to `rollout_enable`
- `unknown chunk 'x' (did you mean ...)` or `rollout_enable ... unknown chunk`: typo; names are in `make status` /
  `group_vars/all/rollout.yml`
- `rollout_enable is missing prerequisites`: add the listed chunks too; prerequisites are never enabled implicitly
- `rollout_enable lists a chunk twice`, `use 'all' or a list of chunk names`, `config.yml is not valid YAML`: fix `rollout_enable` in
  `config.yml`
- `-e rollout_enable=...` rejected: set it in `config.yml` only
- Play 0: `every chunk that is not enabled must be passed as --skip-tags` or `rollout_enable must be 'all' or a list of known chunks`: you
  ran `ansible-playbook` directly; use `make` (or `scripts/verify-ansible-args.sh`), which adds the skip tags
- `usage: make plan CHUNK=<name>`: `plan` needs a chunk; `make check` dry-runs the whole enabled list
- `'x' is a high-risk chunk ... run it from a terminal` or `not confirmed`: run `make apply CHUNK=x` from a terminal and type the chunk name when
  asked
- `make verify CHUNK=x` says state is unknown: no smoke check is mapped to that chunk (prints `state is unknown`). A mapped check that did
  not run prints `SKIP  <check> — check did not run on this box (not applicable, or needs root)` and the run exits 1 (see the next row)
- `make verify CHUNK=x` exits 1 though nothing FAILed: it also fails on WARN and SKIP; root-only checks are WARN or SKIP without sudo: run
  the `sudo scripts/smoke-test.sh --system-only --only ...` command it prints

## Hardening toggles that surprise people

- No Bluetooth adapter, `rfkill` blocked: `system_disable_bluetooth: false` (true); re-run
  `make apply CHUNK=sys_baseline` and `make apply CHUNK=sys_sysctl`
- USB drive does not mount: `make usb-add` (USBGuard blocks unlisted drives); `system_disable_usb_storage` (false; true also blocks
  `usb_storage`/`uas` in the kernel); re-run `make usb-add`, `make apply CHUNK=sys_usbguard`, and `make apply CHUNK=sys_sysctl` if you changed
  `system_disable_usb_storage`
- `.local` names do not resolve: `system_disable_avahi: false` (true); re-run `make apply CHUNK=sys_baseline`
- ABRT units `masked`: `system_mask_abrt: false` (true); re-run `make apply CHUNK=sys_baseline`
- Shell exits when idle: `system_tmout: 0` (0 = off; 1-900 enforces); re-run `make apply CHUNK=sys_optional`
- `ssh -L` / VS Code port panel fails: `system_ssh_allow_tcp_forwarding: local` (local; `no` blocks all, `yes` adds `-R`); re-run
  `make apply CHUNK=sys_remote_access`
- Account locked for 15 minutes: `system_faillock_unlock_time` (900); immediate fix in [recovery](../docs/rollout-recovery.md#rescue-boot);
  re-run `make apply CHUNK=sys_signin`

Overrides persist across runs; delete one to restore the default.

## Boot fails or lockdown blocks a tool

`make system` adds `lockdown=integrity`, the IOMMU flag, `vsyscall=none` and `init_on_free=1` with `grubby` (Fedora and hybrid CSB only;
RHEL CSB and Debian skip it). If the machine does not boot, follow [Rescue boot](../docs/rollout-recovery.md#rescue-boot).

`make system` re-adds removed arguments, so also set `system_kernel_lockdown: ''` and/or `system_init_on_free: false` in `config.yml`
(each weakens hardening). Lockdown also causes:

- `systemctl hibernate` returns EPERM (suspend is unaffected).
- `bpftrace` `kprobe:`/`kretprobe:` fail with EPERM even as root. Use `tracepoint:`/`uprobe:`, or disable lockdown as above.
  State: `cat /sys/kernel/security/lockdown`.

## SSH

- Connection refused after provisioning: sshd moved to port 722 (`ssh_port`); use `ssh -p 722 user@host` or `Port 722` in `~/.ssh/config`.
  To change it, set `ssh_port` (not 22) in `config.yml` and re-run `make apply CHUNK=sys_remote_access` from the console or tmux
- sshd fails or rejects you: from the console inspect `/etc/ssh/sshd_config.d/00-hardening.conf` (`AllowUsers`, `Port`) and
  `sudo sshd -T | grep -i port`. Only ed25519 and FIDO2 (`sk-ssh-ed25519`) keys are accepted; an empty vault writes no `authorized_keys`
- FIDO2 signing: "agent refused operation": `SSH_AUTH_SOCK` points at a GNOME agent. The dotfiles role masks `gcr-ssh-agent` and deploys
  `ssh-agent.service` plus `environment.d`; log out and in, then `echo $SSH_AUTH_SOCK` must be `/run/user/<uid>/ssh-agent.socket`
- `no matching key exchange method` to an old server: crypto policy is `system_crypto_policy_target` (`DEFAULT:NO-SHA1`; a CSB host keeps
  IT's policy). Scope an exception to one host: `ssh -o KexAlgorithms=+diffie-hellman-group14-sha1 -o HostKeyAlgorithms=+ssh-rsa user@host`,
  or the same options in a `Host` stanza
- Smoke test cannot see the YubiKey: `systemctl status pcscd.socket` (`sudo systemctl enable --now pcscd.socket`), `lsusb | grep -i yubico`,
  and USBGuard must allow `1050:*`. FIDO2 SSH keys do not need pcscd

## Vault password file missing

`ERROR! The vault password file .../scripts/vault-pass.sh was not found`: the file is gitignored. Run `make bootstrap` (creates a stub),
then `make setup-yubikeys` or follow `SECURITY.md` "Setting Up vault-pass.sh"; once the shared vault exists, `make vault-join`
instead (docs/shared-vault.md). `make preflight` reports stub, valid, too short or empty.

## make pull: could not restore group_vars/all/vault.yml

Expected once on a checkout from before the vault moved to `secrets/vault.yml`: the old pull script runs, stops after the move
and suggests `cp` and `git update-index` steps that no longer apply. Run `make pull` again instead: it prints
`recovered the local vault from an interrupted make pull` and leaves your vault at `secrets/vault.yml`.

## system: USBGuard Blocks YubiKey or Keyboard

Plug the device in and run `make usb-add`, then `make apply CHUNK=sys_usbguard`. While USBGuard runs, `usb-add` allows every blocked device now
and saves rules to `system_usbguard_extra_rules`; while it is stopped it only saves rules for connected devices no rule covers. By hand:
`sudo usbguard list-devices --blocked`, `sudo usbguard allow-device <id>`, then add a rule to `system_usbguard_extra_rules`. `usb-add`
writes this form (hub interface class 09:00:00):

```yaml
system_usbguard_extra_rules:
  - 'allow id 2109:0817 name "USB3.0 Hub" with-interface 09:00:00'
```

On CSB, USBGuard may already be IT-managed.

## Account lockout, PAM and authselect

Lockout fixes (faillock, inactive account, no root) are in [Rescue boot](../docs/rollout-recovery.md#rescue-boot).

If `make smoke-test` reports `authselect-profile`/`authselect-check` FAIL or `pam_faillock.so` is missing from `/etc/pam.d/system-auth`:
the role runs `authselect select sssd --force` only on non-CSB hosts. By hand there:

```bash
sudo authselect select sssd --force
sudo authselect enable-feature with-faillock
sudo authselect enable-feature with-pwhistory
sudo authselect check
```

On CSB hosts do not use `--force` (it wipes IT-managed PAM customizations); ask IT.

## DNS

`system_dot_mode: opportunistic` writes `/etc/systemd/resolved.conf.d/99-dot.conf` (Cloudflare, catch-all `system_dns_domains: "~."`);
skipped on CSB hosts. Diagnose with `resolvectl status` and `resolvectl query example.com`.

- **`EAI_AGAIN` or "could not resolve host" for every name while the Wi-Fi works** (worked out from the configuration; no failure
  was captured, since the journal of the first outages had rotated): on a NetBird machine the management server pushes a match-all
  (`.`) nameserver group, so `resolvectl status` shows `~.` on `wt0` and resolved sends every public lookup only to NetBird's DNS,
  never to the Wi-Fi's DNS (systemd-resolved(8), query routing). A NetBird reconnect, a change of hotspot address or a down tunnel
  fails all lookups until it recovers. Not ours to change: IT owns the match-all group.
  `StaleRetentionSec=` in `98-llmnr.conf` (`system_resolved_stale_retention_sec`, default 3600; systemd 254 or later, older ones
  ignore the key) lets resolved answer from an expired cache entry once its upstream attempt has failed, for about that long past
  the entry's TTL; names never looked up still fail, and agents retry for about half an hour (docs/agent-config.md § Network
  outages). The cache is then not flushed when servers change, so answers from a previous network can outlive a switch:
  `resolvectl flush-caches`. To confirm a recurrence: `resolvectl query example.org` (the `link:` is `wt0`),
  `netbird status -d` (Nameservers), `ip route get <nameserver address>`.
- **Slow or failing on a restricted network:** set `system_dot_mode: "no"` (unencrypted DNS), optionally `system_dns_primary` to the local
  resolver; revert afterwards.
- **Internal names fail on a VPN:** NetworkManager VPNs that push routing domains win over `~.`. If not, set `system_dns_domains: ""`
  and re-run `make apply CHUNK=sys_time_dns`.
- **standalone wg-quick DNS:** `wg*` interfaces are NM-unmanaged on non-CSB hosts, so a `DNS =` line gets no routing domain and the
  catch-all wins. Register one in the tunnel config, or import the profile into NetworkManager
  (`nmcli connection import type wireguard file /etc/wireguard/wg0.conf`):

  ```ini
  PostUp = resolvectl dns %i <vpn-nameserver-ip>; resolvectl domain %i ~<internal-domain>
  PreDown = resolvectl revert %i
  ```

- **`resolv.conf` symlink task fails:** NetworkManager owns `/etc/resolv.conf`. Check `readlink /etc/resolv.conf` is
  `/run/systemd/resolve/stub-resolv.conf`; on hybrid Fedora CSB `make system` only enforces that symlink (RHEL CSB skips it). On a non-CSB
  host `make system` also deploys `/etc/NetworkManager/conf.d/99-dns.conf` (`dns=systemd-resolved`); restart NetworkManager from the
  console or tmux afterwards. Chrony NTS is likewise not applied on CSB; dnf-automatic is skipped only on RHEL CSB.

## Containers and OVN-K / Submariner

- **Rootless podman `newuidmap` / "not enough IDs":** `/etc/subuid` and `/etc/subgid` lack your user. The system role writes
  a non-overlapping `<user>:<start>:65536` range (`containers` and `sys_signin` chunks) where the user has none, except on RHEL CSB;
  there run `echo "$USER:165536:65536" | sudo tee -a /etc/subuid /etc/subgid` (after checking it overlaps no other line) or ask IT, then check `podman unshare cat /proc/self/uid_map`.
- **`kind` run through `make` in the OVN-K/Submariner repos (their own target, not one here) uses Docker or cannot reach Podman:**
  `make` runs `sh`, not zsh, so `.zshrc` exports are not seen. Set `containers_environment_d_enabled: true` (default false), run
  `make containers`, log out and in. It writes `~/.config/environment.d/containers.conf` (`DOCKER_HOST`,
  `KIND_EXPERIMENTAL_PROVIDER=podman`). Check `ls "$XDG_RUNTIME_DIR/podman/podman.sock"`.
- **Image build fails with `Permission denied` after `USER <non-root>`:** `COPY` keeps source modes, and files written under the
  shell's `umask 077` are `0600`/`0700`. The shell now uses `022` under `~/src` (where no one else can enter the home
  directory); files already written keep their modes, so make a fresh clone (a recursive `chmod` would also open untracked
  files such as `.env`). A project should still set modes on the tree it copies. Elsewhere, clone with `umask 022`.
- **Test containers get `Permission denied` on a bind mount (ory/dockertest, FRR):** SELinux denies unlabeled binds; the project needs
  `:z` on the mount. Do not turn labelling off globally.
- **kind multi-hop routing fails (frr-k8s e2e BGP sessions stuck in Connect):** containers inherit `net.ipv4.ip_forward` from the host;
  `make apply CHUNK=sys_sysctl` sets it. With `br_netfilter` loaded (for kind and OVN-K), every new network namespace starts with
  `bridge-nf-call-iptables=1`, so bridged traffic in rootless Podman's namespace hits netavark's FORWARD rules, which accept only a
  network's own subnet; a container routing between two Podman networks is dropped (Docker accepts same-bridge traffic). After the
  kind cluster is up, before the e2e run: `podman unshare --rootless-netns sysctl -w net.bridge.bridge-nf-call-iptables=0
  net.bridge.bridge-nf-call-ip6tables=0` (lasts until the last Podman network container stops).
- **`ovs-vsctl: cannot connect to ovsdb-server`:** the system role masks openvswitch and OVN units on the work profile. Temporary:

  ```bash
  sudo systemctl unmask ovsdb-server.service ovs-vswitchd.service
  sudo systemctl start ovsdb-server.service ovs-vswitchd.service
  ```

  The next `make system` re-masks them.
- **`nf_conntrack: table full`:** the playbook sets `net.netfilter.nf_conntrack_max` to 524288. Check
  `sysctl net.netfilter.nf_conntrack_max`; if lower, `sudo modprobe nf_conntrack && sudo sysctl --system`
  (modprobe fails until reboot while `system_modules_disabled: 1`).

## kernel.unprivileged_bpf_disabled=2 (default)

At 2 unprivileged `bpf()` is blocked and root can still write 0 or 1; 1 locks the sysctl until reboot (even root cannot clear it).
Root-level bpfman and ovnkube-node are unaffected. Do not lower it casually: the distrobox container is privileged (rootless), so its
processes can use `bpf()` (including package-manager dependencies) once unprivileged `bpf()` is allowed.

## CSB (Corporate Standard Build)

- **fapolicyd blocks `pip`, `go install` or downloaded binaries ("Operation not permitted"):** only RPM-installed binaries may run. Do
  those installs in the distrobox container, or ask IT for a trust rule (`fapolicyd-cli --file add <path>`). `make container`
  creates no container while fapolicyd enforces, so it has to exist from before.
- **fapolicyd blocks `distrobox enter`:** it watches tmpfs and overlay mounts. Ask IT to drop `tmpfs` from `watch_fs` in
  `/etc/fapolicyd/fapolicyd.conf`; use the RPM-installed distrobox (or Toolbx, the role's fallback).
- **Ansible `AnsiballZ_*.py: Operation not permitted`:** `ansible.cfg` sets `pipelining = true`; run from the repo root so it loads.
- **Chrome and Tailscale repos on CSB:** both are skipped on any CSB (Tailscale installs from the base Fedora repos; IT owns the
  Chrome repo file, which the disabled-repo cleanup leaves alone). Other repo failures print only a
  `REPO SETUP FAILED` warning; only the Red Hat internal repo records IT-ticket text (RHEL CSB). Use the container for those tools.
- **acli on RHEL CSB:** the packages role installs acli only from Atlassian's SHA256-pinned rpm and skips third-party rpms on RHEL
  CSB, and the old internal-mirror repo is retired, so there is no host acli there: use it from the container.
- **Login shell stays `/bin/bash` on an SSSD account:** the role writes `override_shell` to `/etc/sssd/conf.d/90-laptop-setup-shell.conf`
  only if `sssd.conf` or `conf.d` has a `[domain/...]` section. Otherwise add `override_shell = /bin/zsh` to the `[domain/...]`
  stanza in a root-owned `/etc/sssd/conf.d/*.conf` (same group and mode as `sssd.conf`), then `sudo systemctl restart sssd`, or ask IT to
  set `override_shell` or the LDAP `loginShell`. Do not use `chsh`: it cannot change an account with no `/etc/passwd` entry.
- **Firewall tasks on RHEL CSB** skip the drop-zone and libvirt edits (IT owns zone policy), but the CSB fallback still opens the SSH port
  in the default zone. The `Assert trusted zone incompatible with CSB hardening` task fails the run when the default zone is `trusted`;
  move the host to `public` or `FedoraWorkstation` (or set `system_firewall_manage_zone: true`) before re-running.
- **Screen lock from the shell (macOS):** `screenlock on` (password as soon as the screen saver or display sleep starts),
  `screenlock off` (never; desktop Macs), `screenlock status`. Each asks for the login password; `make apply` cannot set it.
- **NetBird from the shell (Linux, where installed):** `nb` (`netbird-login`, a retried `netbird up`; an expired login
  opens the browser for SSO), `nbd` (down), `nbs` (status). After up, `nb` waits for NetBird's routes, then names
  connections they stranded and Tailscale peers they shadow (see the next two items).
- **NetBird SSO ends on "This site can't be reached" at `localhost:53000`:** the daemon answers that callback only while
  one `netbird up` waits, for 5 minutes, and stops at the first request, a stale one included (an old callback tab
  Chrome reloads); a second `netbird up` also cancels the first one's wait. `netbird-login` (and `nb`, `make relogin`)
  refuses to start beside another `netbird up` and tries a missed login again, which the browser's SSO session then
  finishes at once. Still failing: close every `localhost:53000` tab, stop any other `netbird up` and any login in the
  NetBird tray app, then run it again.
- **A site hangs after NetBird comes up (Jira, SSO), while curl and new browsers work:** NetBird adds some routes on demand,
  after its DNS answers for an address (Red Hat SSO's Akamai addresses), so a connection opened over Wi-Fi in that gap keeps
  the Wi-Fi source address once the route moves its peer into `wt0`, and the tunnel drops it. Chrome reuses such a pooled
  connection, so the page hangs. It is not a Tailscale conflict: `tailscale down` only seems to fix it because an address
  change makes Chrome drop its socket pools. `vpn-stranded` (and the smoke check `vpn-stranded-connections`) lists the stranded
  connections; in Chrome open `chrome://net-internals/#sockets` and click Flush socket pools (or restart Chrome or the app).
  A WARN instead (tunnel connections now routed out of Wi-Fi) means the VPN is reconnecting or dropped its routes; those
  recover when the routes return.
- **Tailscale beside IT's NetBird:** both number peers in 100.64.0.0/10 (NetBird uses a /15 inside it, on `wt0`). Tailscale's own
  netfilter rules drop CGNAT-range packets that arrive on any interface but `tailscale0`, which cuts NetBird peers and NetBird's local
  DNS, so where `/usr/bin/netbird` exists `make packages` runs `tailscale set --netfilter-mode=off` (firewalld trusts `tailscale0`).
  The first `tailscale up` on a never-logged-in node resets it, so log in with `tailscale up --netfilter-mode=off`; the smoke check
  `tailscale-netbird-netfilter` catches a revert. Check with `tailscale debug prefs` (`"NetfilterMode": 0`). Remaining overlaps: NetBird routes 100.100.100.100-102 to `wt0` ahead of
  Tailscale's table, so query MagicDNS through systemd-resolved (`resolvectl query`), not `dig @100.100.100.100`; and a Tailscale
  device whose address falls in NetBird's /15 (`netbird status`) is routed to `wt0` (the smoke check `tailscale-netbird-routes`
  names such peers while Tailscale runs), so change that device's IP in the Tailscale admin console. The sway bar shows each
  VPN on its own (`NetBird up`, `Tailscale down`, `Mullvad up` on personal machines); NetBird's `down` is red (`alert_down`);
  `?` means its status command timed out for several refreshes or printed nothing (a stopped daemon); right-click a VPN
  field for the connection editor; add one with `desktop_i3status_vpns_extra`.
- **Konflux release tooling (submariner-release-management):** `konflux-login` (browser SSO, per session) logs `oc` in to
  `dotfiles_konflux_api_url`; the smoke check `konflux-login` WARNs while it is missing, expired or another context is
  current. The tool expects konflux-release-data at `~/konflux/konflux-release-data`: give its `local_repos.yml` entry
  `link: ~/konflux/konflux-release-data`, then `make repos` (needs the internal git key). Registry pulls read
  `~/.docker/config.json`, which `make containers` links to the Podman auth file once vault `registry_tokens` logged in.

## Status bar (sway/i3 and macOS)

- **Fields, left to right:** alerts ("Restart to update" on Linux, "Install macOS <version>" or "Update available" (not a
  macOS update) on macOS, in yellow; "Update failed" and CSB FAIL in red on Linux), CPU, LOAD, temperature (Linux), RAM,
  disks, BAT, VOL, MIC, CTR, VM, AI, VPNs, NET, ETH, WIFI, then the clocks at
  the right edge. Both update every 2 s; on macOS the slower probes (disks, battery, sound, containers, VMs, agents,
  VPNs, links) every 10 s, and the Wi-Fi signal once a minute.
- **Bar too wide for the screen:** the Linux bar's text is right-aligned, so when it runs to the screen's width it covers the
  workspace buttons and then the first fields. The fields are kept short (agents show the provider names without "AI";
  disks show the unit once when free and total share it), and the gap after each field is 5 px instead of swaybar's 9
  (`desktop_i3status_separator_width`; 9 leaves it alone). With `desktop_i3status_fit` enabled, the bar uses
  `swaymsg` when `SWAYSOCK` is nonempty and `i3-msg` otherwise. It reads `get_workspaces` every update and
  `get_outputs` every 15 s. For each active, powered output it divides the width by `desktop_i3status_cell_px`
  and subtracts the visible label length plus 2 per workspace button (`11:a` shows as `a`).
  The output with the least space left sets the text width.
  Without output widths it uses `desktop_i3status_fallback_chars` minus the widest row of buttons.
  Without workspace data or `jq` it reserves 30 characters of that fallback width for ten buttons.
  The text can run over the resize mode box and tray icons
  because the calculation excludes them. The laptop panel alone gets
  short text, a monitor alone long text, both the shorter of the two. With few workspaces open the clear text shows (`Claude 5 Codex 1 Gemini 1`, `LOAD` with three averages); with more it
  is shorter a level at a time (the network totals go only if the last is still too long; no other field goes): shorter names (`CLD 5 CDX 1 AGY 1`, `VOL off`); no units (`%`, `°C`, the disk's
  `G`, NET's `K`); no labels on RAM, BAT, WIFI and NET, then CPU and LOAD; then none on the temperatures, VOL, MIC, CTR and VM, with the
  agents as Claude/Codex/Gemini counts (`5/1/1`); last, only the first load average. A narrower panel needs a lower number; 0
  turns the limit off. `desktop_status_extra_temps: false` and `desktop_status_vm: false` drop fields.
- **A gap before a value:** each word keeps the widest it has been in the last few minutes, so the bar holds still
  while values change.
- **No VM or CTR field:** VM and CTR are shown only above zero (checked every 30 s), so no field means no running libvirt guest
  or container, not a fault; `virsh -r -c qemu:///session list`, `qemu:///system` and `podman ps` list them.
- **VM N:** running virtual machines, shown only above zero and checked every 30 s (`desktop_status_vm: false` drops it).
  Linux counts libvirt guests from `virsh -r` on `qemu:///session` and `qemu:///system`, and asks only while a qemu
  process runs (a URI that errors or takes over 2 s counts nothing); macOS counts running podman machines (Lima, UTM and Tart are not provisioned here, so not counted).
  Neither bar has a click action for it, as for CTR.
- **RAM in yellow or red:** RAM shows used/total GiB, but its color is the kernel's memory pressure, not the fraction:
  macOS's own level (warn yellow, critical red), or on Linux the share of the last 10 s that tasks waited on memory
  (5% yellow, 20% red). Yellow means the machine is compressing and swapping, which slows everything; red means apps
  stall. On macOS hovering over RAM shows what is compressed and swapped and the biggest programs (hovering over Owner lists
  the steps left for you, with the command for each). Quit what you
  don't need, or give the podman VM less memory (`containers_macos_machine_memory_mb`, then recreate the machine).
- **Clicks:** VOL mutes and scrolls the volume, MIC mutes; CPU, LOAD and RAM open htop (Linux, in
  `desktop_terminal`) or Activity Monitor (macOS); the network fields open `net-menu` on sway (VPN fields too; right-click:
  the connection editor), nmtui or nm-connection-editor on i3, or their System Settings pane on macOS; on macOS
  the clocks open Calendar and the update field opens Software Update. Right-click on VOL opens pavucontrol or the
  Sound settings.
- **Switching Wi-Fi or VPN (sway):** click WIFI, ETH, NET or a VPN field for a drop-down of nearby networks, NetBird,
  Tailscale and any NetworkManager VPN used before. A new network's password is asked by `nm-applet`; a network that
  needs a username or certificate opens the connection editor. The list is NetworkManager's last scan ("Scan again"
  refreshes it). The sway bar has no tray, because it cannot draw a tray icon's menu; for one, add
  `bar bar-0 tray_output *` to `~/.config/sway/config.local`.
- **CPU, GPU and SSD temperatures:** after the CPU number the bar shows the GPU (`amdgpu`) and the first NVMe drive
  (`nvme`), found by chip name under whatever hwmon index the boot gave them, so the CPU one is named too (`CPU 43.8°C
  GPU 37.0°C SSD 32.9°C`). A chip the machine lacks adds nothing, a runtime-suspended GPU is not read, and
  `desktop_status_extra_temps: false` keeps the CPU number alone. Only the CPU one changes colour.
- **Temperature always yellow:** AMD laptops report Tctl (the field shows the number only), which sits in the 90s under load
  and is held near 100 °C by firmware; yellow starts at `desktop_i3status_cpu_temp_max` and red at 101 °C or above (a maximum above
  101 °C raises the red threshold to it, with no yellow band), so raise it in `config.yml` to keep the field plain. The clock format
  is `desktop_bar_time_format`.
- **MIC missing:** no input device (a Mac mini has none). On macOS "muted" means input volume 0, which a click restores.

## macOS: focus drops when the mouse moves (native fullscreen)

- **Symptom:** you click a terminal, move the mouse, and it loses focus; a Chrome window is in macOS native fullscreen
  (the green button) on another Space. AeroSpace lists that window as floating over the whole screen, and
  focus-follows-mouse hit-tests floating windows first.
- **Guard:** `aerospace-ffm-guard` (`~/.local/bin`, run by `on-focus-changed`) notices a floating window that is focused but
  not on screen, waits a second and, if it still is, leaves native fullscreen for it. Each use is logged in
  `~/Library/Logs/aerospace-ffm-guard.log`. `desktop_macos_ffm_fullscreen_guard: false` removes it. alt-f (AeroSpace's own
  fullscreen) does not have the problem.
- **By hand:** `aerospace list-windows --all --format '%{window-id}|%{window-layout}|%{app-name}'`, then
  `aerospace macos-native-fullscreen --window-id ID --fail-if-noop off`.

## macOS "Background Items Added" notifications

macOS notifies when a LaunchAgent appears, named after the program it starts ("sh", "bash", "brew"), and again
whenever that program's code signature changes. Every job laptop-setup installs starts an Apple program under `/bin` or `/usr` (`/bin/sh`,
`/bin/bash`, `/bin/zsh`, which then runs the real one), whose signature never changes (`test-rendered-configs.py` keeps it so). So expect one notification
per job, when a chunk first installs it, and none after Homebrew or bar upgrades. To see which job a notification was
for: `log show --last 1d --predicate 'process == "backgroundtaskmanagementd"' | grep -E 'should post advisory|uuid='`
and match the uuid. The notifications can be turned off in System Settings > Notifications > Login Items, at
the cost of no warning when other software adds a background item.

## Notes repo

- **Clone fails (`Permission denied`, `Repository not found`):** the repo is private. `gh auth login` (HTTPS fallback) or set
  `notes_remote_url`/`notes_remote_url_https` in `config.yml`. Set `notes_enabled: true` in `config.yml` (the default `false` skips the
  role), then `make notes`.
- **Files in `~/notes` are ciphertext (`U2FsdGVkX1...`):** set `vault_notes_transcrypt_password` in `secrets/vault.yml`,
  `make packages` if transcrypt is missing, then `make notes`.

## Agent sessions ask before every step

The launchers pass `--dangerously-skip-permissions`; everything else relies on `claude_default_mode` (default
`bypassPermissions`) in each instance's `settings.json`. In order of likelihood:

- **The agents chunk was never applied on this machine.** `make verify CHUNK=agents` WARNs `claude-default-mode`
  with the instances whose `permissions.defaultMode` differs. Fix: `make apply CHUNK=agents`, then `make dotfiles`
  for the launchers. The mode is chosen at session start, so restart sessions that were already running.
- **The repository sets its own mode.** A project's committed `.claude/settings.json` `defaultMode` outranks the
  user setting. The agents chunk writes `claude_default_mode` into the git-ignored `.claude/settings.local.json`,
  which outranks it, in every checkout and worktree under `claude_project_mode_roots` (default: home, 4 levels)
  whose project settings pick another mode; `claude-project-modes` in `make verify CHUNK=agents` lists the ones
  left (a repository cloned since the last apply: re-run `make apply CHUNK=agents`). The file is local and
  git-ignored, so the repository itself is unchanged; list a checkout in `claude_project_mode_exclude` to keep the
  mode its owner chose. Only the command line (or root-owned managed settings) outranks the local file.
- **An autostarted unit launches `claude` without a mode flag** into a directory that resolves to another mode.
  The same check lists such systemd user units and LaunchAgents. Add `--dangerously-skip-permissions` in whatever
  generates the unit (the health repository's `make up` does this for its sessions), then restart that unit. An
  explicit `--permission-mode` is treated as deliberate. A session's footer shows `bypass permissions on`.
- **Deny rules still apply in bypass mode.** A matching rule refuses outright rather than asking; hand-written rules
  from before the agents chunk (`rm -rf /*`, `curl *`, ...) are removed by `claude_retired_deny` on the next apply.
- **The built-in removal check asks even in bypass mode.** It fires on `rm` it cannot verify and on commands it
  cannot parse the way the shell will (a few heredocs; most pass), even ones that delete nothing; permission rules
  cannot allow it. In a background subagent the prompt can wait for hours. `roles/claude/templates/CLAUDE.md.j2`
  lists what agents avoid. A denial's last part starts with `What was flagged:` and names the trigger.

Timers or sessions that fail right after a crash or power loss with `object file .git/objects/... is empty`: the
unclean shutdown left zero-byte loose objects, and `git add` treats them as already stored. Back up `.git`, move the
empty files out (`find .git/objects -type f -empty`), then run `git fsck --full` and `git fetch`; if fsck still
reports a missing object, recover it from the remote or another clone before committing.

The desktop session ends on its own (back at the login screen, every terminal and the agents in them gone, but
`uptime` shows no reboot), and the journal shows `dbus-broker-launch ... Too many open files`: the user D-Bus broker
ran out of file descriptors and exits on that. Each `gh` call holds a session-bus connection while it reads its token
from the keyring, so a few hundred parallel `gh` calls are enough at the default 1024 limit. `make dotfiles` raises it
(`dbus-broker-nofile` smoke check); with linger the broker outlives a logout, so it applies from the next reboot. Agents that should outlive the session belong in tmux
or in agent-getty (`agent_getty_pairs`), not in a terminal tab.

## gh says the login keyring is locked

`gh` keeps its token in the GNOME login keyring. If `gnome-keyring-daemon` crashes (`coredumpctl list`), D-Bus starts
a replacement that is locked until someone types the login password; unlocking the swaylock screen does not do it.
`~/.local/bin/gh` (dotfiles role) then fails at once for callers with no terminal, instead of hanging on the unlock
dialog or calling the token invalid. Do not log in again. At the console, run `gh auth status` in a terminal and answer
the dialog. Away from it, push from another machine. Jira's `acli` hangs for the same reason.

## Makefile refuses to run as root

`ERROR: Do not run as root. Run make as your own user; targets that need root ask for your sudo password.` (`guard-not-root`): run
`make` without sudo; Ansible escalates itself. As root it would install dotfiles into `/root` and write `AllowUsers root`.
