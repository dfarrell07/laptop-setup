# Automatic updates

What updates itself on a provisioned Linux machine or Mac, how, and where to look when it fails. The rule on both:
automation installs updates, and restarting to apply one is the owner's only step. Every update job logs to the
journal (macOS: to log files, mostly in `~/.local/state/log/`).
The sway/i3 status bar shows **Update failed** in red while any of them is in the failed state. None of them
reboots: when a kernel or core library update lands, the bar shows **Restart to update** in yellow and you restart when it
suits you. On macOS the bar shows **Install macOS `<version>`** while Software Update has a macOS update waiting (click it
and use Software Update's button: a plain restart installs nothing), or **Update available** for anything else it has
waiting.

## Updates itself

The dnf update set is `system_dnf_automatic_upgrade_type` (`default`: all updates).

| Software | Mechanism | Schedule | Logs |
| --- | --- | --- | --- |
| dnf/rpm packages (Firefox, Chrome, podman, ...) | `dnf5-automatic.timer`, all updates | daily | `journalctl -u dnf5-automatic` |
| Flatpak apps and runtimes (system installation) | `flatpak-update.timer` | daily | `journalctl -u flatpak-update` |
| Firmware metadata (LVFS) | `fwupd-refresh.timer` (`sys_baseline` chunk) | daily | `journalctl -u fwupd-refresh` |
| Allowlisted npm globals (Codex) | `laptop-user-update.timer`, latest | daily | `journalctl --user -t laptop-user-update` |
| pipx apps you installed yourself | `laptop-user-update.timer` (`pipx upgrade-all`) | daily | same |
| Dev container packages (distrobox) | `laptop-user-update.timer` (`distrobox upgrade`) | daily | same |
| Agent instructions (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`) | `laptop-agent-config-sync.timer` | hourly | `journalctl --user -u` same |
| laptop-setup's low-risk chunks (opt-in) | `laptop-auto-apply.timer` | every 4 hours | `journalctl --user -u laptop-auto-apply` |
| `claude-skills` plugin | `autoUpdate` plus `claude-marketplace-refresh.timer` | session start; 30 min | `/plugin`; `make state` |
| Claude Code | its own updater (native install) | on use | `claude doctor` |
| Antigravity `agy` | its own updater | on use | `agy --version` |
| Browser extensions | the browser | browser's schedule | browser |

- RHEL CSB: IT applies OS updates (RHSM/Satellite), so dnf-automatic, the Flatpak timer and LVFS firmware are not set up.
  CSB Fedora gets them: IT's playbooks there update only their own package.
- On CSB Fedora, IT's compliance run also uses dnf. If it starts while dnf-automatic holds the dnf lock it can fail once; the
  bar then shows CSB FAIL until IT's next run (about four hours later). Two drop-ins make that rare: the timer keeps one
  random delay across daemon-reloads (IT's run reloads every pass, and a reload used to re-roll the delay and start
  dnf-automatic in the middle of IT's run), and dnf-automatic waits up to 15 minutes while `csb-cron.service` runs. The
  reverse (IT's run starting inside dnf-automatic's run) is not guarded. To clear a stale CSB FAIL at once:
  `sudo systemctl restart csb-cron.timer && sudo systemctl start csb-cron.service`.
- With AIDE on, a dnf-automatic run that installed packages queues `aide-rebaseline.service`, which accepts the package
  changes into the baseline in the background (`journalctl -u aide-rebaseline`); an interrupted run retries before
  the next AIDE check or dnf run.
- Agent instructions: the timer (macOS: launchd agent `com.laptop-setup.agent-config-sync`, log
  `~/.local/state/log/laptop-agent-config-sync.log`) fetches only laptop-setup `main` over HTTPS, with no user git
  config, hooks or replace refs, into a blobless clone in `~/.config/laptop-setup/agent-sync` (which Claude sessions
  cannot write), and renders the managed instruction files as the agents roles do. It never runs code from the fetch: a
  change to an agent role's code or settings waits for `make apply CHUNK=agents NOKEY=1 NOSUDO=1`, and until then every rendered
  file ends with a "Machine state" note naming the role (`make verify CHUNK=agents`: `agent-config-sync`). Instruction
  text merged to `main` reaches every agent within the hour, so it gets the same review as code. A file applied from a
  feature branch is replaced by `main`'s. `agent_config_sync_enabled: false` turns it off.
- `claude-skills` plugin: Claude's `autoUpdate` refreshes a Claude home only when a session starts in it, so
  `claude-marketplace-refresh` (every 30 minutes; each agents apply runs it too) updates the marketplace clone and the
  installed plugin in every home that has a clone. Log: `journalctl --user -u claude-marketplace-refresh` (macOS: launchd
  agent `com.<github user>.claude-marketplace-refresh`, `~/Library/Logs/claude-marketplace-refresh.log`). `make state`
  shows the clone's age. A second run while one is active skips. `claude_marketplace_refresh_enabled: false` removes the timer.
- laptop-setup itself (opt-in, off by default): with `auto_apply_enabled: true` in `config.yml` and
  `make apply CHUNK=dotfiles NOSUDO=1`, a user timer (macOS: launchd agent `com.laptop-setup.auto-apply`, log
  `~/.local/state/log/laptop-auto-apply.log`) runs `~/.local/bin/laptop-auto-apply` every 4 hours (systemd adds up to
  30 minutes of random delay; launchd counts from login). It does what an agent did by hand after each merge, in the
  main checkout and never with a terminal: `git fetch origin main`, `make pull`, `make state JSON=1`, then for each
  chunk in `auto_apply_chunks` (default `dotfiles`, `agents`, `desktop`; `packages` and, on Linux, `distrobox` may
  be added, nothing else) that is DIRTY or PENDING, `make apply CHUNK=x NOKEY=1 NOSUDO=1` and `make verify CHUNK=x`.
  It skips the run, saying why, when the checkout is a linked worktree, has no `.venv` yet, is not on `main` tracking
  `origin/main`, has an origin other than the URL the agent instruction sync follows (`agent_config_sync_url`, default
  `https://github.com/<dotfiles_github_user>/laptop-setup`; an SSH remote is refused), has tracked changes or files the
  Ansible wrapper would refuse, has local commits not on `origin/main` (checked after the fetch, before any code from
  the checkout runs), or when another pull, Ansible or vault run is active in that checkout; it checks the branch, commit, cleanliness
  and other runs again before each apply and verify. Each fetch, pull, `make state` and verify has a 15-minute limit
  and each apply an hour. A chunk is applied at most once per commit and `config.yml` and counts as done once its
  verify passes: a failed apply or verify (a timed-out verify too) keeps the status `failed` until either changes and
  is tried again after a day, a timed-out apply is tried again at the next run, and a chunk still due after a verified
  apply is reported as `failed`. A verify that fails only on checks saying `(needs sudo)`, for a chunk whose root
  tasks are still pending (`root_pending` in `make state`), is recorded as `root-pending`: the run stays `ok`, the
  status line says `waiting for the owner's root apply: <chunk>`, and the chunk is not tried again until `main` or
  `config.yml` changes. Any other failing check, or root checks failing with no root tasks pending, is a failure. No apply
  starts that the
  run's 4-hour budget would not cover (the systemd unit allows 4 h 15 min). A stop signal ends the running step with the job.
  While the job holds its lock
  (`~/.config/laptop-setup/auto-apply/lock`), the Ansible wrapper refuses other playbook runs in the account (dry runs
  and syntax checks aside) with a message saying so. The lock counts only while the pid in it runs the job: a dead
  holder's lock, or one whose pid now runs another program, is taken over by the next run and ignored by the wrapper.
  If the wrapper still refuses with no job running, `rm -r ~/.config/laptop-setup/auto-apply/lock`. A job killed
  outright (SIGKILL, no TERM first) can leave its apply running in its own process group for up to an hour; end it with
  `pkill -f 'make.*apply CHUNK='` before a console run. Root and
  secret tasks stay pending (`make state` says so) for the owner's console run. Last finished run:
  `~/.config/laptop-setup/auto-apply/status` (`ok`, `warned`, `failed`, `skipped` or `error`, with the time and HEAD; a run that
  finds another one holding the lock leaves it alone; a verify whose only non-passing checks are `WARN` leaves it
  `ok` and names them after `verify warnings:` when each ends in `(owner step)`, the smoke check's mark for a warning
  only the owner can clear; any other `WARN` leaves the chunk not applied, with `verify warned:` and the run status
  `warned`; a `FAIL` or a `SKIP` is `failed`) and `make smoke-test-user` (`auto-apply`, which also warns
  when no run ended `ok` in two days, as when every run skips; not in `make verify CHUNK=dotfiles`, since a dotfiles
  apply cannot clear the job's failures); each chunk's
  last apply and verify output: `~/.local/state/laptop-setup/auto-apply/<chunk>.log`. Every 4 hours, because a full
  `make state` plus applies costs minutes of CPU, merges land a few times a day, and agent instruction text already
  arrives hourly through the sync above. When the job applies a change to its own LaunchAgent, the new one loads at the
  next login or manual dotfiles apply.
- The tradeoff: the instruction sync never runs fetched code; this job does, as your user, unattended. What bounds it:
  it only fast-forwards to `origin/main`, which branch protection holds to the required CI checks (an owner merge can
  bypass them, and nothing requires a second reviewer), so a compromised GitHub account or a bad merge reaches the
  machine within hours instead of at your next apply (what runs is that commit's code plus the checkout's `.venv`,
  `config.yml` and `.git/config`, which no commit covers; the job's own git calls run with hooks and fsmonitor off,
  `make pull`'s do not); it never uses sudo or the vault key (`NOSUDO=1` skips become
  tasks, `NOKEY=1` gives Ansible no vault password, stdin is `/dev/null`); it applies only allowlisted low-risk chunks,
  never `sys_*`, `ssh_*`, `repos` or a high-risk one; and it is off unless you turn it on. A user-level process can
  already change everything those chunks manage, so the job adds no privilege, only timing. Leave it off on a machine
  where an apply you did not watch is unacceptable. `auto_apply_enabled: false` and `make apply CHUNK=dotfiles
  NOSUDO=1` remove it.
- Codex lives in `~/.npm-global` (codex role), so its own update prompt and this timer update the copy the launchers run.
- npm: only `packages_user_updates_npm` (default `@openai/codex`) is updated, so a package installed from git or an
  internal registry is never replaced by a same-named public one; a newer prerelease is left alone.
- pipx apps the packages role pins (`packages_user_updates_pipx_skip`: yamllint, ansible-lint) are skipped.
- macOS itself: the desktop role turns on Software Update's automatic check and download, the automatic install of
  Security Responses and system files, and App Store app updates, and turns off the automatic install of macOS
  updates (`desktop_macos_auto_updates`, `desktop_macos_update_settings`; needs sudo, so `make apply
  CHUNK=desktop`). A macOS update installs during a restart, and macOS would otherwise restart on its own overnight:
  on an always-on Mac that ends every session, and with FileVault it can stop at the unlock screen. So the update
  downloads, the bar shows **Install macOS `<version>`**, and you install it from Software Update (click the field, then
  Update Now or Restart Now) when it suits you; on Apple silicon that asks for your password, and it restarts the Mac
  itself. Restarting from the Apple menu or with `sudo reboot` does not install it. The field goes away once the listed
  build is the running one, even before Software Update checks again. A Security Response can still ask for a restart.
  `make verify CHUNK=desktop` reports any switch not as set (`macos-auto-updates`). For a restart that comes back
  with no one at the Mac, see `fdesetup authrestart` in [agent-getty](agent-getty.md).
- macOS: the launchd agent `com.laptop-setup.user-update` runs the same script daily at midnight (or on waking, if the
  Mac slept through it) for npm globals and pipx; there is no dev container. Log:
  `~/.local/state/log/laptop-user-update.log` (each run keeps its last 2000 lines); `make verify CHUNK=packages` reports
  a failed last run.
- The dev container step is bounded (`timeout`, 30 min, `LAPTOP_UPDATE_CONTAINER_TIMEOUT`) well below the unit's 1 h
  `TimeoutStartSec`, so a slow upgrade fails the unit with `== distrobox: FAILED (exit 124)` and a note, and the job
  ends by itself. On 2026-12-16 it had run into that limit under heavy host load, and systemd killed the
  conmon of the `podman exec` session (SIGTERM, then SIGABRT and a core dump). The step now runs in its own scope
  (`systemd-run --user --scope`), so stopping the unit never touches the
  container's processes (its output is filed under the scope: read it with
  `journalctl --user -t laptop-user-update`). After a timeout the script stops only the `distrobox` client:
  the dnf inside the container keeps running (it finished 25 minutes after the kill that day) and the
  container is not stopped, since cutting an rpm transaction in half is worse than waiting. The container then stays
  up until a reboot or `podman stop`. Check with `distrobox enter fedora-dev -- dnf history list`.
- Per-user Flatpak installations (`flatpak --user`) are not covered; the automation installs none.
- GNOME Software also downloads updates in a GNOME session (`org.gnome.software download-updates`); it is not needed
  alongside dnf-automatic and does not run in sway.

## Stays manual, and why

| Software | Why not automatic | How to update |
| --- | --- | --- |
| Firmware/BIOS | Flashing needs a reboot and can fail on battery or a dock; it must be attended | `sudo fwupdmgr update` |
| Binaries in `/usr/local/bin` (oc, kubectl, helm, kind, ...) | SHA256-pinned; a new hash needs review | bump the pin, `make packages` |
| The role's Go tools (`~/go/bin`, `subctl*`, golangci-lint) | Version-pinned, `@latest` is forbidden | bump the pin, `make packages` |
| Other Go tools in `~/go/bin` (code generators) | Installed by project builds at the project's version | the project's Make target |
| Other npm globals | May come from git or a private registry; trusted names go in `packages_user_updates_npm` | `npm i -g <name>@latest` |
| yamllint, ansible-lint (pipx) | Pinned to match CI's linters | bump the pin, `make packages` |
| gitleaks in `~/.local/bin` | SHA256-pinned by `make bootstrap-hooks` | bump the pin, `make bootstrap-hooks` |
| krew and its plugins | Pinned manifests; krew is kept from self-upgrading | bump the pin, `make packages` |
| oh-my-zsh, forgit | Pinned to commit SHAs; oh-my-zsh's updater is disabled | bump the SHA, `make dotfiles` |
| google-cloud-cli | Held by `dnf versionlock` | bump the lock, `make repos_dnf` |
| acli | SHA256-pinned rpm (Fedora), tarball (macOS) | bump `packages_acli_version` and its sha256 pins, `make packages` |
| Dev container base image | Pinned by digest; packages inside update daily | bump the digest, `make container-rebuild` |
| Other container images | Pulled by the projects that use them; no container opts into `podman auto-update` | `podman pull` |
| Ansible collections | Vendored with checksums | `make vendor-collections` |
| Homebrew (macOS) | The LaunchAgent refreshes metadata only | `brew upgrade` |
| Cloned git repos | Not software; pulling could disturb work in progress | `make update` |
| IT's agents (Fleet `orbit`, Falcon, Splunk forwarder, CSB playbooks) | IT-managed | IT's own update channels |

## Grok install and pin

The grok role installs the version in `roles/grok/files/package-lock.json` to `~/.local/lib/grok/<version>/`: `npm ci` checks
each archive against the lock, with package scripts off, and the role unpacks the binary. `~/.local/bin/grok` starts it with
the auto-updater, telemetry, trace upload, crash reports, feedback, remote session storage and the Claude Code, Codex and Cursor
compatibility scans off, so neither `config.toml` nor xAI's remote settings turn them on. The home is `~/.grok-personal`, for
personal content only; `grok_enabled: false` skips the role and `packages_install_binaries: false` skips the download.
Whether xAI may train on coding data is a setting of the account, not of this machine: after the first login, check
`/privacy` in `grok` shows the opt-out.
Dependabot opens the version bumps. Review the lock's URLs and the release notes, and check that the variables in
`roles/grok/templates/grok.sh.j2` still exist in that version.

## Codex install and pin

Codex has one install, the user's npm global prefix `~/.npm-global` (set in `~/.npmrc` by dotfiles, on `PATH`), so the `npm install -g
@openai/codex` that Codex suggests updates the binary the launchers run. The codex role installs the committed pin only when Codex is
missing or older. It stages `npm ci --ignore-scripts` with the committed lock, requires the native package for this OS
and architecture, and checks the staged CLI version before installing it in the global prefix. Upgrades save the previous
package under `~/.npm-global/codex-previous-*/codex`. Review those directories before reclaiming the space. A failed or skipped install
keeps the legacy launcher. After verification the role unlinks `~/.local/bin/codex` only if it points to the original
`~/.local/share/codex-cli/node_modules/.bin/codex`. The retired directory stays intact.

`packages_install_binaries: false` skips the download and `codex_enabled: false` skips the role. `config.toml` is
seed-only except `approval_policy` and `sandbox_mode`. To bump the pin, edit `roles/codex/files/package.json`,
run `npm install --package-lock-only --ignore-scripts --prefix roles/codex/files`,
review every archive URL and integrity value, and run the migration tests (optional download test: `CODEX_INSTALL_TEST=1
.venv/bin/python3 scripts/test-laptop-migration.py`).
