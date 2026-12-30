# macOS prompts: every permission decided ahead

<!-- markdownlint-disable MD013 -->

Every macOS question or notice the owner gets because of this setup is a configuration bug. This page lists each class of
prompt our setup can trigger, decides it once (grant, deny or avoid) and says where laptop-setup declares the decision. Agent-caused
prompts in general, including non-macOS ones, are in [prompt-free-agents.md](prompt-free-agents.md); this page is the macOS
side for apps, terminals and background jobs.

## What macOS lets us declare

The Mac is not MDM-enrolled. Apple's payload rules ([apple/device-management](https://github.com/apple/device-management),
`mdm/profiles/*.yaml`) decide what a configuration profile can do without MDM:

| Decision | Payload | Without MDM |
| --- | --- | --- |
| Privacy grants and denials (Files and Folders, Accessibility, App Management, Screen Recording, Automation, ...) | `com.apple.TCC.configuration-profile-policy` | no: needs user-approved MDM |
| Login items and launch agents allowed in advance | `com.apple.servicemanagement` | no: needs user-approved MDM |
| Per-app notification settings | `com.apple.notificationsettings` | yes: a profile the owner installs once |
| Application firewall | `com.apple.security.firewall` | yes: a profile the owner installs once |

So privacy, App Management and Background Items cannot be granted ahead without MDM. For those the design is: **remove the
cause at the source**, and where an owner app truly needs a grant, make it one intentional owner step listed in
`make owner-todo`, never an ask that turns up later. Self-hosted MDM would allow pre-grants but needs an APNs certificate and an
enrollment; that is the owner's decision and is not part of this design. A TCC decision for an unsigned or ad-hoc signed program
(Homebrew's Python, tmux) is keyed to its code hash, so a brew upgrade forgets it and the question comes back: for those, a
click is never a fix.

## Classes and decisions

| Class | Seen on the Mac (12-11 to 12-15) | Decision | How it is declared | State |
| --- | --- | --- | --- | --- |
| Notification permission ("Ghostty would like to send notifications", "may include alert sounds and icon badges") | Ghostty; the log does not say which trigger: an OSC 9/777 notification from a program in it (Claude Code sends them) or a bell, whose default `attention` feature badges the Dock icon | deny for terminals | `desktop-notifications = false` and `bell-features = no-attention` in `ghostty.config.j2` (rendered-config test); other apps through a `notificationsettings` profile when one appears | Ghostty: merged |
| App Management ("tmux was prevented from modifying apps") | 12-15 10:24: the browser-cli smoke check (`make verify CHUNK=agents` from an agent in tmux) started Google Chrome as a child; Chrome touched its own bundle and macOS blamed tmux. Before: the same check under `gtimeout` from auto-apply | never grant to terminals, tmux, interpreters or jobs; avoid at the source | a cask upgrade by `make` (Ghostty below its minimum version, while closed) or a new AeroSpace.app version also changes an app from whatever ran `make`, which macOS may report the same way (not seen yet): grant nothing; the smoke check does not start Chrome on macOS; agents start GUI apps only through `open` (LaunchServices, so the app is its own responsible process; `chrome-agents` already does); the `playwright-cli` wrapper on macOS starts Chrome through `open -na` and attaches to its loopback debugging port (#536) | smoke check: merged; agents' own `playwright-cli` use: fixed (#536) |
| Files and Folders ("tmux would like to access files in your Downloads folder", "Python would like to access files in your Documents folder", also Desktop, Photos, Media and Apple Music, Network Volumes) | 12-14 18:08 and 12-15 11:10: Claude Code in a lapse-burner or delegate run, started by a Homebrew Python launchd job; 12-15 18:14 and 18:26: agents in tmux sessions started by launchd (agent-start, getty) ran `find ~ -maxdepth 2` and similar. macOS asks on behalf of the responsible process: the tmux server or that Python, not the terminal (Terminal and Ghostty sessions inherit the terminal's own access) | grant: agents search freely (owner, 12-15). Full Disk Access, once, to the two responsible hosts: Homebrew tmux and Homebrew Python. Both are ad-hoc signed, so the grant is tied to one build and an upgrade drops it silently | the owner-todo step `agent-host-fda`: its probe starts each host through `launchctl submit` (no root) and lists a folder only Full Disk Access opens, which macOS denies without asking; `scripts/agent-host-fda.py --open` shows the files to add (tmux, the python3.X launcher macOS names and the Python.app it starts) and the pane. Photos and Media are separate services that Full Disk Access may not cover: answer those once with Allow | the owner's click; the step comes back after each tmux or Python upgrade |
| Dock tile plugin notice ("Ghostty added one Dock tile extension") | Ghostty 1.4.0's `DockTilePlugin.plugin`, after its cask install | accept: an informational notice per install of an app with a plugin, not a question | nothing to declare; cask installs and upgrades of GUI apps come only from `make` runs (the Homebrew job runs `brew update`, which upgrades nothing), never from agents | rule here |
| Background Items ("sh", "env" added) | launch agents installed by applies: one notice per new plist in `~/Library/LaunchAgents` | accept once, for `com.laptop-setup.launcher` | the launcher is our only job there; at login it loads the others from `~/.local/share/laptop-setup/launchd` (see [prompt-free-agents.md](prompt-free-agents.md)) | `roles/common/tasks/launchd-setup.yml` |
| Incoming connections ("Do you want python3.15 to accept incoming connections?") | none in four days; the firewall is on with stealth mode | avoid: listeners bind `127.0.0.1` only | code rule; a `security.firewall` profile only if a real listener needs it | rule here |
| Local Network ("allow X to find devices on your local network") | 2026-12-29, "Python": `socket.getfqdn()`, which Ansible fact gathering calls, looked up the Mac's own `.local` name over mDNS | Don't Allow for Python (nothing needs it). The desktop chunk sets a HostName without `.local` (`desktop_macos_hostname`, check `macos-hostname`). Grant Local Network only to the owner's apps that need the LAN; agents reach LAN hosts only through ssh to named hosts | `make all` or `make apply CHUNK=desktop` (sudo); a new agent need goes in this table first | rule here |
| Gatekeeper first launch ("X is an app downloaded from the Internet") | casks at their first start (Ghostty, Chrome) | accept once per new cask, opened by the owner; never `--no-quarantine` | the owner's first start after `make` installs a cask | rule here |
| Keychain access ("X wants to use the login keychain") | none seen | allow only the owner's credential helpers (git, gh, Chrome Safe Storage), never an agent's interpreter | the owner's own step at a helper's first use; agents get no keychain reads (prompt-free-agents.md lockdowns) | rule here |
| Removable and Network Volumes | 12-15 18:26 Network Volumes, an agent in tmux (the Files and Folders row: Full Disk Access covers it) | answered by the agent hosts' Full Disk Access; code in this repository does not walk `/Volumes` | code rule | rule here |
| Login items added by an app (AeroSpace start-at-login) | none seen | accept for apps the owner chose to start at login | the app's own setting, deployed by the desktop role | rule here |
| System extensions, camera, microphone, Bluetooth | none expected | not used by this setup; a new need goes in this table before it merges | none | none |
| Accessibility, Input Monitoring, Screen Recording | AeroSpace (Accessibility), granted by the owner at its first start | grant to AeroSpace only, once; never to terminals, interpreters or agents | the owner's own step at AeroSpace's first start; an owner-todo entry needs a live check that does not prompt, so none yet | granted here |
| Automation: AeroSpace to control System Events | none seen; asked at the first Alt-Ctrl-L, the lock key (`aerospace.toml.j2`) | allow, once | the owner's click at that first use | rule here |
| Any other Automation, `sfltool` admin dialog; Full Disk Access for anything but the two agent hosts above | agent diagnostics only | deny | hooks in [prompt-free-agents.md](prompt-free-agents.md) | merged |

## Rules for code in this repository

- Start a GUI app with `open -a` (or `open -na` for a new instance), never by running the binary inside the bundle: a child
  of tmux, a terminal, `timeout` or a launchd job makes macOS charge the app's actions to that parent.
- No test, smoke check or verify step on macOS starts a browser or any other app bundle that updates itself.
- Agent searches of the home need no guard and no deny rule: the agent hosts hold Full Disk Access for that (table
  above). The Claude harness denies on `~/Desktop`, `~/Documents`, `~/Downloads`, `~/Music`, `~/Pictures` and `~/Movies`
  were dropped at the owner's request (12-15) and are retired from existing settings (`claude_retired_deny`).
- Listeners bind to loopback.
- Terminals do not forward program notifications.
- A new prompt class goes in the table above with its decision before the fix merges.

## Owner steps

Only the steps the table gives the owner: Full Disk Access for tmux and Homebrew Python (`make owner-todo` lists it
again after an upgrade) and Allow, once per build, if either still asks for Photos or Media; the AeroSpace Accessibility
grant once; letting AeroSpace control System Events at the first Alt-Ctrl-L; opening each new cask at its first start; and allowing his own apps' Local Network and his own credential helpers' keychain use when they first ask. Any macOS question
not in the table: answer **Don't Allow** and tell the session that caused it; it is a bug in this table.
