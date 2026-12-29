# Credential vaults: personal, shared, agent

<!-- markdownlint-disable MD013 -->

Status: **proposal, awaiting the owner's OK**. Nothing is migrated off LastPass until the owner approves this design.
Builds on [password-migration.md](password-migration.md) (Bitwarden chosen; `make pw-migrate` does the import). An
audit review of the first draft changed this version (see "Threat model").

## Problem

An agent that must log in to a site (gym booking, say) has no safe way to be handed a credential. Pasting it into chat
puts it in transcripts; a file on disk leaks to logs and backups. The goal: one short human action adds a credential,
and agents can then use it at any time with no human step, without the value being printed.

## Three tiers

| Tier | Holds | Who unlocks | Store | Agents |
| --- | --- | --- | --- | --- |
| Personal | Everything of the owner's: banking, email, recovery codes | Owner, YubiKey/master password | Bitwarden personal vault | Never |
| Shared | Low-security logins two household members both book with (gym, haircut) | Each person, own account | Bitwarden free organization (2 users, 2 collections: enough for one `Household` collection plus a spare) | Never directly; the second member's side goes through the owner |
| Agent | Credentials agents may use unattended; starts with one and grows | Machine token in the OS keyring | Bitwarden Secrets Manager (free plan), project `agents` | Yes, through `agent-cred` only |

Rules for the agent tier:

- Low blast radius only: a login whose worst misuse is an annoying booking, or a narrowly scoped API token. Never a
  credential that moves money or recovers another account.
- The owner approves each addition. A login that belongs to the second household member is never copied in without
  that person's consent; where the site allows it, the owner creates a separate login for the agent.
- Treat everything in the agent tier as readable by any agent on the machine (see the threat model).

## Agent tier design (recommended)

- **Store**: Bitwarden Secrets Manager, project `agents`: synced across machines, revocable per token in the web UI.
  The free plan has no event logs, so there is **no audit trail**; revocation and rotation are the controls.
- **One machine account, read-only**: `agents-read` on project `agents`, with an expiry on the token (rotate at
  each expiry, a `todo-here` item). Two machine accounts and two projects stay free for later risk classes (a
  separate project and token for anything more sensitive, so one token never reads everything).
- **No stored write token.** Adding a secret is the one human step, through either:
  1. `make agent-cred-add NAME=gym`: prompts hidden for the owner's write token (kept in the personal vault) and the
     credential, uses a short-lived `bws` call, stores nothing, or
  2. the Bitwarden web vault (behind the owner's YubiKey): create the secret named `NAME` with the JSON below.
  The clipboard is not used: clipboard managers and Universal Clipboard would copy it.
- **Tool `agent-cred`** (Python standard library; deployed by the claude role to `~/.local/bin` in chunk `agents`,
  like `todo-here`), around the `bws` binary:
  - `agent-cred run --env VAR=NAME[.field] ... -- CMD...`: fetches secrets in memory and passes them in the child's
    environment. It replaces each secret in the child's stdout and stderr (raw, base64, URL-encoded and JSON-escaped
    forms) with `[REDACTED:NAME.field]`. A field under 6 characters is refused, except a short `username`; a `url` is passed
    on unredacted.
  - `agent-cred list` (names and URLs only), `agent-cred check` (token reachable, project readable, no values printed;
    exits "locked" without prompting).
  - No command prints a value. Secret JSON is `{url, username, password}`; parse errors never echo the value.
- **Token hygiene**: the token reaches `bws` only through `BWS_ACCESS_TOKEN` in a private environment, never argv
  (`ps` shows argv); it is removed from the child's environment; `bws` state and cache are pointed at a throwaway
  directory (or off) so nothing persists. Storing a token into the keyring uses stdin (`security -i`, or
  `secret-tool store` reading stdin), never `-w TOKEN`.
- **No prompt, ever**: before reading the keyring `agent-cred` checks the lock state (`security show-keychain-info`;
  Secret Service `Locked` property) and exits with a clear "vault locked" status (smoke check: SKIP) instead of
  triggering an unlock dialog. A dialog caused by an agent is a bug
  ([prompt-free-agents.md](prompt-free-agents.md)); report it, never click through. No `osascript`, no `sfltool`.

## Threat model (what this does and does not protect)

- **It is hygiene, not a sandbox.** The agents run as the owner's OS user. The read token sits in the keyring and any
  process of that user can fetch it by calling `security` or `secret-tool` directly, however the settings deny list is
  written (deny rules match command patterns; code can call the same binary). So treat the token, and every secret in
  the project, as readable by an agent that wants it. What the design buys: secrets stay out of transcripts, logs, git,
  argv and the model's normal output; the blast radius is small by the rules above; and revocation is one click.
- The child's environment is readable by same-user processes and inherited by its children, and can land in crash
  reports. Run only the one command that needs it under `agent-cred run`.
- Redaction does not stop a command that writes the secret to `/dev/tty`, a file or the network, or prints a form
  it does not match. It prevents accidents.
- **Stronger option, later**: a broker running as a different OS user (launchd or systemd service on a Unix socket)
  that performs fixed actions ("book the gym") and never hands the secret to the agent's process tree. Cost: a service
  per action. Worth it when the agent tier holds something more sensitive than a gym login.
- Agent settings deny direct `bws`, `security find-generic-password` and `secret-tool lookup` calls (`claude_deny_bash`),
  so the normal path is the wrapper. A prefix rule only: `bash -c`, a script or another harness gets past it, so it is
  hygiene, not a control.

## Options and costs

| Option | Cost | For | Against |
| --- | --- | --- | --- |
| **A. Secrets Manager + keyring token (recommended)** | Free plan: 2 users, 3 projects, 3 machine accounts, unlimited secrets; extra machine accounts $1/month | Built for unattended use; scoped, expiring, revocable tokens; same vendor as the personal tier | New `bws` binary to pin; no audit logs on free (Teams, $6/user/month, adds them); token readable by same-user code |
| B. Broker as another OS user | Engineering time; no money | Real isolation from the agent process | A service and a protocol per action; more to maintain |
| C. Dedicated Bitwarden user account for agents (`bw` CLI) | $0 | One app | Whole-vault API, unlock sessions, master password must be stored; not made for unattended use |
| D. OS keyring only | $0 | Nothing to install | No cross-machine sync, no UI, no revocation |
| E. `age`-encrypted file | $0 | Fits the existing vault pattern | No revocation, rotation by hand; key still readable unattended |
| F. 1Password service accounts | Paid | Mature | Second password manager; undoes the Bitwarden decision |

Personal tier: Bitwarden free works; Premium ($19.80/year) adds TOTP storage and attachments. Shared tier: free
organization, $0 (2 users, 2 collections); if a third collection or a third user is ever wanted, Teams.

## Platform details

- **macOS**: the read token is a generic-password item in the login keychain, written through `security -i` (stdin)
  and read by `agent-cred` through `/usr/bin/security`, with the lock-state check above so no dialog appears.
- **Linux (ThinkPad)**: no macOS Keychain. The read token goes in gnome-keyring through `secret-tool`, locked until the
  console unlock; locked means "vault locked", never a prompt. Secret Service has no per-application access control,
  so once unlocked any D-Bus client of that user can read it. A session without a D-Bus session (SSH, tmux started
  before login) reports the same status and has no agent tier.
- **Both**: tokens are never in `config.yml`, git, argv, logs or `todo-here` fields.

## Automation in laptop-setup

Declared and applied by the playbook, idempotently; nothing is set up by hand on one machine.

1. **claude role, chunk `agents`**: `bws` as a SHA256-pinned user-level release binary in `~/.local/bin`
   (`roles/claude/tasks/agent_cred.yml`, pins in the role defaults; no root, so `make apply CHUNK=agents NOKEY=1
   NOSUDO=1` applies it). `bitwarden-cli` for `pw-migrate` stays in packages.
2. **claude role, chunk `agents`**: deploy `agent-cred` (files under `roles/claude/**`, already in the chunk's
   `paths` in `rollout.yml`). It writes no token; the owner enters tokens.
3. **Make targets**: `make agent-cred-setup` (owner: stores the read token from a hidden prompt), `make
   agent-cred-add NAME=gym`, `make agent-cred-check`. The smoke check in `scripts/smoke-test.sh` reports SKIP until
   the owner has stored the token.
4. **Tests**: `scripts/test-agent-cred.py` with a fake `bws` and fake keyring: redaction (secret split across chunks,
   stderr, base64, URL-encoded, JSON-escaped), no secret in argv at any step including setup, locked-keyring path,
   parse errors, short-secret refusal.
5. **todo-here**: the steps that need the owner at the machine (create the Bitwarden account, enable Secrets Manager,
   create `agents-read` and its token, `make agent-cred-setup`) are listed there.

## First consumer: slot-watch

`slot-watch NAME` (deployed with `agent-cred`) logs in to a booking site and prints only the slots that are new since
its last run. It never books: a booking stays a separate step that is asked about first. It reads the login from the
environment, so it runs under `agent-cred`:

```sh
agent-cred run --env SLOT_WATCH_USER=gym.username --env SLOT_WATCH_PASS=gym.password -- slot-watch gym
```

The site address and the page shape live in the private `~/.config/slot-watch/NAME.json` (fields in the script's
header), never in the repository. `slot-inspect URL` reads the public login page (one GET, no login) and prints each
form's method, action and field names (hidden fields by name only) plus links that look like a schedule, so the config
is written from the page, not guessed. Tests run it against a stub site and a stub vault. Once the owner has stored the token:
`agent-cred add gym` (a JSON value with `username` and `password`), write that config, and run the line above once.

Sites behind a bot check (Mindbody, for one) are not scripted: see [agent-shopping.md](agent-shopping.md) (a signed-in
browser, and `slot-watch NAME --text FILE`).

## Rollout order (small PRs)

1. This document (no behaviour).
2. `agent-cred` with tests, deployed by the claude role.
3. `bws` in packages, Make targets, smoke check.
4. Owner steps on `todo-here`; the gym login becomes the first credential, then the slot watch and booking (each
   booking is asked about first).
5. After the owner OKs the design: LastPass import with `make pw-migrate`, then rotation.

## Decisions for the owner

Taken as the working default, so the build does not wait (reversible until a credential moves):

1. Option A: Secrets Manager with a read-only token in the OS keyring.
2. The agent tier has no audit trail on the free plan; Teams is not bought.
3. The agent-tier rules above, with the gym login created for agents separately where the site allows it.

Still the owner's, together with creating the `agents` project and the `agents-read` machine account and running
`make agent-cred-setup` (one `todo-here` item, `agent-vault-owner`):

- Decision 4: Premium for the personal tier, yes or no. Yes costs $19.80/year and adds TOTP codes and file
  attachments in the personal vault. No costs $0 and keeps TOTP wherever it lives now. Nothing else depends on it.
  Default if unanswered: no.
- Decision 5: who recovers the shared organization if its owner loses access.
  A. A recovery code kept in the personal vault ($0; lost together with that vault). Default.
  B. A second holder keeps a recovery code ($0; one more place a secret can leak, and a person to coordinate with).
  C. Bitwarden Teams (paid; adds admin recovery and an agent-tier audit trail, which decision 2 declined).
- The gym's name or web address: not recorded in any note an agent can read; `slot-inspect` reads its public login page
  from that.
