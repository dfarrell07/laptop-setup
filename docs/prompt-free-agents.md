# Agents never wait on a prompt they caused

<!-- markdownlint-disable MD013 -->

A permission prompt that an agent causes is a bug: it freezes an unattended session (one sat nine hours on a question the
standing rules already answered) or trains the owner to click through. This page is the design for both machines
(Fedora ThinkPad, macOS): where a prompt may appear, how each class of prompt is removed at its source, and what stays
locked. The inventories behind it: on Linux the agent transcripts, delegate runs and git history; on the Mac the `tccd` and
`authd` logs and its sessions.

## Where a prompt may fire

A prompt is right only when the answer belongs to the owner and cannot be a default:

1. **A secret or a body part:** YubiKey touch or PIN, the root password, the login or keyring password, SSO and browser
   logins, anything that signs for the owner.
2. **Leaving the machine as the owner:** a push, PR or message to a repository or account the owner does not own, a
   purchase, a payment, terms. (His own repositories are covered by the standing rule, not asked.)
3. **Widening what software may do to the machine:** a macOS grant for Accessibility, Full Disk Access, Automation of
   other apps, Screen Recording, App Management, or Background Items. Agent tooling is never given these, with one exception the
   owner decided on 12-15 and grants himself: Full Disk Access for the two agent hosts, Homebrew tmux and Python, so agents
   can search freely ([macos-prompts.md](macos-prompts.md)). Any other prompt for one is answered by Don't Allow and by
   changing what triggered it.
4. **Destroying data outside agent scratch** that nothing can restore.

Everything else (reading, building, testing, committing on a branch, applying a no-root chunk, deleting agent scratch,
starting and stopping the owner's own agents) never prompts. When something does, the cause is classed below and fixed at its
root, in this order of preference:

- **Source:** make the work not need the thing that prompts (a signed launcher instead of an interpreter, `launchctl print`
  instead of `sfltool`, no browser started under `timeout`).
- **Sanctioned path:** a laptop-setup wrapper or make target that does the same job inside limits it enforces itself
  (`make apply ... NOSUDO=1 NOKEY=1`, reading a file's source in the repository).
- **Pre-grant:** access set up ahead through laptop-setup (a permission rule, a labeled launch agent, a trusted folder).
- **Deny with the way out:** a `PreToolUse` hook that refuses the command that would prompt and says what to run instead, so
  the agent retries in the same turn (the heredoc guard, the ask guard). A denial costs one retry; a prompt can cost hours.
- **Guidance** in `agent-baseline.md`, last: text is what agents forget, so it only repeats what the first four enforce.

## Classes and their roots

macOS prompts from apps, terminals and background jobs, with the decision for each class: [macos-prompts.md](macos-prompts.md).

| Class (where) | Cause | Root fix | State |
| --- | --- | --- | --- |
| `AskUserQuestion` dialog (both) | tool opens a dialog bypass cannot answer | hook denies with the standing-rules answer; tool removed from three homes | merged (3976d1e9, b8c78173) |
| Removal-check ask on heredoc `$$(`, glob before `..` (both) | Claude Code's parser cannot read the command | bash-guard (earlier file-heredoc-guard) denies, says use Write | merged (ee5d81ba, 9aa4994c) |
| Removal-check ask on `rm` with a run-time target, directly or in an `sh -c` string (both) | same parser | the same guard denies it and names the literal-path way; scratch under `~/tmp/t` is cleaned automatically after 7 days, so leaving it is fine | merged |
| Commit signing needing PIN and touch (both) | FIDO signing key | agents commit and tag unsigned | merged (91439a5d) |
| YubiKey "insert serial" prompts | wrong key chosen | key chosen by plugged-in serial | merged (022bbba8) |
| Locked login keyring after a crash (ThinkPad) | gnome-keyring abort; gh and acli hung | fail at once with the reason; `keyring-ctl` re-unlocks only if the owner arms it, at a cost to him (docs/logins.md) | merged; arming stays his choice (below) |
| Read denied on non-secret files inside credential folders (`~/.codex/AGENTS.md`, `~/.gemini/GEMINI.md`, `~/.ssh/config`) (ThinkPad) | the deny covers the whole folder, and the files are deployed copies of repository sources | read the source (`roles/common/files/agent-baseline.md`, the dotfiles templates) and check the copy with `make verify CHUNK=x`; the folder denies stay | merged (text) |
| `sudo -n` probes, `make plan` without `NOSUDO=1` (ThinkPad) | agent tests for root | baseline names `NOSUDO=1 NOKEY=1`; the denial stays | merged (text) |
| macOS "Background Items: sh" (Mac) | macOS posts one notice per new or changed launch agent in `~/Library/LaunchAgents`, named after its program | expected once, for `com.laptop-setup.launcher`: our jobs' plists live in `~/.local/share/laptop-setup/launchd` (mode 0700), which macOS does not watch, and the launcher loads them at login. The cost: Login Items lists only the launcher, not each job (turning it off there stops them all from the next login), and a file dropped in that directory starts at login with no notice, which a process running as you could already arrange through shell startup files or crontab. New jobs include `launchd-setup.yml`; never change the launcher's plist, since that posts the notice again | `roles/common/tasks/launchd-setup.yml` |
| macOS "gtimeout would like to modify apps" (Mac) | auto-apply's browser-cli smoke check starts Chrome under `timeout` | no smoke check starts Chrome on macOS; agents start GUI apps with `open` ([macos-prompts.md](macos-prompts.md)) | merged |
| macOS `sfltool` admin dialog (Mac) | an agent diagnostic: `sfltool dumpbtm` | hook denies it; use `launchctl print` and `plutil -p` | merged |
| macOS "Terminal would like to control this Mac" (Mac) | an agent diagnostic: `osascript` telling System Events | hook denies `osascript` that names System Events or `tell application`; use `aerospace list-windows` or `launchctl print` | merged |
| Auto-mode classifier denials in browser sessions | oversight on real accounts | none: a deliberate boundary | kept |
| Lab VM ssh "agent refused operation" (ThinkPad) | the YubiKey ssh agent offered for lab hosts | `IdentityAgent none` for those hosts | proposed |

## Lockdowns that stay

The denial or prompt in each of these is the control, and nothing in this design routes around it: reads of keys, tokens,
`auth.json` and credential stores (the folder denies stay, with no reader that takes a path), pushes
to repositories the owner does not own, root-password and YubiKey steps (`make apply` of a root chunk, `sys_*`), macOS
Accessibility, Full Disk Access (except the owner's grant to the two agent hosts), Automation and App Management grants,
`crossSessionInbound: hold` on the manager, and the auto-mode classifier. `rm` stays limited to literal absolute paths in agent scratch; the sanctioned cleaner does not take
arguments outside it.

## Owner steps (one click each, only these)

- **Keyring after a crash (ThinkPad):** type the login password at the console once (`docs/logins.md`). `keyring-ctl arm` would
  let a crashed keyring re-unlock without him, but it leaves the password readable by every process running as him,
  agents included, and it may also be his sudo password: it stays his choice, never recommended or run by an agent.
- **Never grant:** if "Terminal would like to control this Mac" or a Background Items notice for an agent job appears, click
  Don't Allow, then tell the session that caused it; it is a bug.
- Nothing else in the inventories needs a click.

## Agents: what to do

See `agent-baseline.md` (one bullet): no `sfltool`, no `osascript` against other apps, no `rm` on a `$` target, launch agents
are written only when their content changes (the stable program paths are the rule in the table above), read deployed rule
files at their repository source, apply with `NOSUDO=1 NOKEY=1`. A prompt that appears anyway is a bug in shared config:
report the class to the session that owns agent config with the exact text and the process that caused it; do not click
through and do not work around it.

The guard is a pattern check, not a shell parser. It can miss an odd spelling of a removal or an osascript call and can deny a
harmless line that merely looks like one; both are the safe side: the prompt appears, or the hint names the rewrite. Its tests list what it refuses. Widen it when a real prompt shows a new spelling.
