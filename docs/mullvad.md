# Mullvad VPN

Mullvad is a personal privacy VPN. It is provisioned on **personal** machines only and never on a work or CSB machine
(a privacy VPN that hides traffic from the network monitoring a corporate machine must keep would breach the policy,
and the CSB tooling would flag it).

| Machine | What provisioning does | Chunk |
| --- | --- | --- |
| Personal Fedora, not CSB | Adds the Mullvad repo, installs `mullvad-vpn`, enables `mullvad-daemon` | `repos_dnf`, services |
| Personal Mac | Warns until the owner installs the `mullvad-vpn` cask by hand (see below) | `packages` |
| Work profile, any CSB machine | Nothing | |

`install_vpn: false` (and, on Fedora, `repo_mullvad: false`) turns it off. The Linux install is in
`roles/repos_dnf/tasks/main.yml` and `roles/system/tasks/services.yml`.

## macOS cask: an owner step

`make apply` does **not** install it. The cask is a `.pkg`: Homebrew runs the installer through `sudo`, which needs the root
password typed at a terminal. Ansible's workers have no terminal for that prompt, and the become password of
`--ask-become-pass` is not visible to tasks (so the `homebrew_cask` module's `sudo_password` has nothing to read; storing
it for that would put the root password in a file on disk). So the `packages` role only checks for the app and prints a
warning with the command when it is missing (`roles/packages/tasks/install_brew.yml`; the cask name is
`packages_brew_cask_pkg_personal`). The owner runs, in a terminal on the Mac:

```bash
brew install --cask mullvad-vpn
```

Until then the bar shows `Mullvad missing` (yellow). `make verify` and the smoke test have no check for the cask, so
the `packages` chunk can read as applied with no Mullvad installed: check with `command -v mullvad` or look for the app.

Per the cask's metadata, the installer puts the command line tool at `/usr/local/bin/mullvad`, which the bar scripts have on
their `PATH`. This was read from Homebrew's cask data and has not been checked on a Mac.

## Account and connecting

Mullvad needs a paid account. The account number is a secret: it identifies and pays for the account, so it never goes into
this repository, `config.yml` or a vault fragment. The owner enters it once on each machine:

```bash
mullvad account login          # asks for the account number
mullvad connect                # connect; mullvad disconnect to stop
mullvad status                 # "Connected" or "Disconnected"
```

Options, not set by provisioning (decide per machine; read `mullvad --help` first):

- `mullvad lan set allow` lets the local network (printers, a NAS)
  stay reachable while connected.
- `mullvad lockdown-mode set on` blocks all traffic while disconnected. Safer for privacy, but the network is dead until
  the app connects, so leave it off on a laptop that must reach a captive portal or a work VPN first.

## The bar field

The sway/i3 bar and the macOS SketchyBar show one field per VPN, in this order: NetBird (CSB machines), Tailscale,
Mullvad (only where the setup installs or expects it: a personal, non-CSB Fedora host, not a container, with
`install_vpn` and `repo_mullvad` on, or a personal Mac with `install_vpn` on; the Mac cask is your step, so an eligible Mac
shows `Mullvad missing` until you install it), then ExpressVPN, entries from `desktop_i3status_vpns_extra`, then active
NetworkManager or macOS VPN services. ExpressVPN and extra entries appear only while connected, unless they have
`show: always` or `alert_down: true`; the Mac's ExpressVPN check (`pgrep`) prints nothing when the app has no tunnel, so
with `show: always` it reads `ExpressVPN ?`, not `down`. The bar gives each NetworkManager or macOS VPN service its own
field (macOS: four, further ones share the last); rename with `desktop_i3status_vpn_names`. A Mullvad field reads:

- `Mullvad up` (green): `mullvad status` prints a line starting with `Connected`.
- `Mullvad down` (plain): the tool is installed and not connected. Mullvad has no `alert_down`: being off is normal for a
  personal VPN. (NetBird's `down` is red because losing it cuts internal traffic; set `alert_down: true` on an extra entry
  for the same.)
- `Mullvad missing` (yellow): `mullvad` is not installed.
- `Mullvad ?`: the status call timed out; the field keeps its last state (or `?` before there was one).

The default entry is `{name: Mullvad, command: [mullvad, status], connected: '^Connected'}`. An entry in
`desktop_i3status_vpns_extra` named `mullvad` (any case) replaces it, for another pattern; the same holds for the NetBird
and Tailscale defaults. The bar runs the status command at
most every 15 seconds.

## Not verified

- The text `mullvad status` prints is assumed to start with `Connected` when up: no session here ran it (this repository's
  tests use a stub). If a future release changes the first word, change `connected` in the entry above.
- Running Mullvad beside Tailscale and NetBird has not been tried here. Both bring their own routing rules and
  firewall marks, and Mullvad's firewall rules block traffic that does not use its tunnel while connected, so expect
  Tailscale and NetBird to need `mullvad lan set allow` or split tunnelling. See the Tailscale and NetBird notes in
  `references/troubleshooting.md` and check by hand before relying on it.
