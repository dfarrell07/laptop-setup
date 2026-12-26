# agent-swarm: the owner's signed spec of each machine's agents

`~/.local/bin/agent-swarm` (script `roles/claude/files/agent-swarm.py`, wrapper `roles/claude/templates/agent-swarm.j2`,
chunk `agents_swarm`, off by default) holds the agents the owner wants on each machine in one spec: which account, which
folder, which prompts and when. **The spec commands are read-only:** they validate the spec, sign it with the owner's touch key and
copy it into a private snapshot. They start, stop and schedule nothing. The one command that starts a session is `ensure`
(below): it keeps the *standing* agents (`keepalive: true`) running, from the verified snapshot only, through
[agent-start](agent-start.md) with `--via swarm`. It is off until `agent_swarm_ensure_enabled` is set. The schedule engine for
scheduled agents comes in a later phase.

```text
agent-swarm validate [--spec DIR] [--syntax-only]   # the spec, its prompt files and this machine's facts
agent-swarm plan [--spec DIR] [--require-apply]     # what apply would change against the applied snapshot (exit 1 if apply would refuse)
agent-swarm sign --key ~/.ssh/id_ed25519_sk         # owner: one touch, writes swarm.sig
agent-swarm verify [--spec DIR]                     # swarm.sig against agent_swarm_allowed_signers
agent-swarm apply [--spec DIR]                      # verify, validate, snapshot, switch
agent-swarm status [--json]                         # applied digest, its signature, whether the spec folder changed
agent-swarm results NAME                            # paths of an agent's result files, never their text
agent-swarm ensure [NAME] [--plan] [--json] [--expect-applied D]  # start the standing agents that no session runs (off until enabled)
```

Exit codes: 0 done, 1 refused or invalid (every error on its own line), 2 bad usage.

Terms ([agent-fleet.md](agent-fleet.md#agent-kinds-the-terms-used-everywhere)): the swarm spec defines **long-lived agents**
(its `keepalive: true` entries, called standing agents below) and a signed entry makes one **GitOps-managed**; scheduled headless work
is a **cron agent**, a task in the [delegate-cron](delegate-cron.md) catalog (a `schedules` entry is the later-phase scheduled
swarm kind).

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `agent_swarm_enabled` | `false` | install the tool (off: the chunk removes it; the spec and snapshots stay) |
| `agent_swarm_dir` | `~/.config/laptop-setup/swarm` | the spec folder: `swarm.yml`, the prompt files, `swarm.sig` |
| `agent_swarm_roots` | `[~/src]` | an agent's `dir` must lie strictly below one of these |
| `agent_swarm_machine` | `agent_getty_host` | this machine's key under `machines:` |
| `agent_swarm_ensure_enabled` | `false` | switch on the 5-minute `ensure` timer (off: every run is a plan); see Standing agents |
| `agent_swarm_allowed_signers` | `[]` | `sk-ssh-ed25519@openssh.com AAAA... comment` lines: the keys apply accepts |
| `agent_artifacts_drive_account` | `owner` | the drive-sync account that backs up the owner's personal agents' artifacts ([agent-artifacts.md](agent-artifacts.md)) |

The spec folder lives outside the checkout, so its project paths and prompts never reach the public repository. The
role checks the paths (absolute or `~/`, no `.` or `..`, never `/` or the home folder, no symbolic link at or on the
way to them or to the state folder) and that every signer is a touch key. Next to the script it installs `settings.json`
(the paths above; `--config` is refused while it is there, the option is for tests) and `posture-draft-only.json`, the
[agent-start sample posture file](agent-start.md#posture-files---settings) that every `draft-only` agent gets as `--settings`.

## The spec

A copy of the shipped example is in `~/.local/libexec/agent-swarm/example/` (`swarm.yml` and a prompt). Version 1:

```yaml
version: 1
serial: 1                         # raise it with every signed edit: apply refuses a lower one
machines:
  example-laptop:                 # agent_swarm_machine
    partner_dirs: [~/src/partner] # optional: the second person's folders
    agents:
      - name: review              # 1-14 of a-z 0-9 -, unique on the machine
        pair: claude/personal     # a pair agent-start knows
        content: personal         # required: open, internal or personal (never auto); see Content classes
        dir: ~/src/example-project
        mode: auto                # auto in version 1 (plan stalls unattended); bypass only with agent_swarm_allow_bypass, see Bypass
        posture: draft-only       # default, claude pairs only (agent-start --settings); codex and agy need normal
        person: owner             # default; partner for */personal2 pairs
        memory: false             # default; the memory folder arrives with the schedule engine
        worktree: true            # default; false runs in dir itself (no other agent may share or nest with it)
        model: opus               # optional, claude pairs only
        schedules:
          - id: daily
            cron: "30 7 * * 1-5"  # 5 fields or @hourly/@daily/@weekly; quote it
            prompts: [prompts/review.md]  # relative to the spec folder; joined in order
            timeout: 30m          # 1m-24h, default 30m
            catchup: once         # once (default) or none
            catchup_window: 2h    # default 2h
      - name: chief               # a standing agent: no schedules, kept running by `agent-swarm ensure`
        pair: claude/personal
        content: personal
        dir: ~/src/example-project
        keepalive: true
        title: Chief of staff     # required: 1-4 words, letters, digits, space and ' - _ . , & ( ) :, unique on the machine
        prompt: prompts/chief.md  # required: one prompt file, relative to the spec folder
```

An agent has either `schedules` or `keepalive: true`, never both and never neither. A standing agent has no `restart` or
`history` setting: `ensure` starts it when no session of that name runs and does nothing else. Version stays 1 because nothing
has been signed yet; once a spec is signed in use, a further change to the format needs version 2.

`pick` is `concat` and `overlap` is `skip`, the only values version 1 has. The validator rejects, with a reason:

- unknown keys, anchors, aliases, tags, directives, merge keys, duplicate keys and non-string keys; a file that is not UTF-8
  or over 100000 bytes;
- the version 1 cuts: `common:` (repo sync), `restart`, `history`, `lifecycle`, `role`, `pick: rotate|random`,
  `overlap: queue`;
- `keepalive` with schedules, a standing agent without `title` or `prompt`, `title` or `prompt` on a scheduled agent, or a title
  another agent on the machine uses;
- a `version` other than the integer 1, a `serial` that is not a whole number from 1 to 2**63-1, a number too long for
  Python to read;
- `content: auto`, a missing `content`, or anything but `open`, `internal` or `personal`; a `content` the pair may not carry
  (the table under Content classes); a `*/personal2` pair without `person: partner`, and a partner on any other pair;
  `posture: draft-only` on a codex or agy pair. The old `group: work|personal` is still read (work means `internal`) but not
  together with `content`;
- a partner agent whose `dir` is not in or below that machine's `partner_dirs`, and an owner agent whose `dir` overlaps one;
- two agents sharing or nesting a folder where either has `worktree: false`;
- an agent name and schedule id longer than 31 characters together (agent-start's `--name` holds 40, with a 9-character stamp);
- two schedules whose result files would share a name;
- a cron expression that is not 5-field syntax with single spaces, or with a value longer than 3 characters (only the
  syntax: the engine is the next phase);
- a prompt path that is absolute, has `.` or `..` parts, names `swarm.yml`, `swarm.sig` or `meta.json` in any case, or
  passes through a symbolic link; two prompt paths, or folders on them, that differ only in case or Unicode form, and a
  name used as both a file and a folder (on macOS both are one name);
  a prompt that is not a regular file of yours, is writable by group or others, or is over 100000 bytes; one schedule's
  prompts over 95904 bytes joined (room for the header the engine adds);
- on this machine (`validate` and `apply`): a machine missing from the spec; a `dir` that is missing, a symbolic link or not
  strictly below a root; a `dir` overlapping the spec or state folder; and whatever the real `agent-start check` refuses for the agent's
  pair, group,
  folder, mode, name, worktree and model. A `check` that resolves another pair, group or mode is an error; `guessed=1`
  (the group comes from the machine's profile, not a confirmed folder) is an error for a partner agent and a warning for
  the owner's; an untrusted folder is a warning. A `draft-only` agent with a posture file whose sha256 is not the shipped
  one (edited after the chunk wrote it) is an error. These host checks run only once the spec itself has no errors.

Every file agent-swarm reads or writes (the settings, the spec, each prompt, the snapshots, the floor) is reached through
folders it checks first, from `/` down, walking the path exactly as it is then opened: a relative path or one with a `..`
component is refused (a `..` after a link climbs from the link's target), and so is one with `//`, a `.` component or a
trailing `/`, after which the kernel follows a link in the last component. `--spec` is made plain once (taken from the
working folder when relative) before any check. The home folder is the password database's for the effective user,
never `$HOME`, in both its own spelling and its real path; a user with no entry there is an error, and an empty or
relative home counts as none. Strictly below it each folder must be a
real folder, not a symbolic link, owned by the owner and not writable by group or others. The home folder and the
folders above it, and all folders of a path outside home, belong to the system: links there are followed (macOS reaches
home through `/var` or `/Users`, Silverblue through `/var/home`), and each such folder and every folder of its real path
must belong to root or the owner and not be writable by group or others unless it has the sticky bit, as `/tmp` has; a
link there must belong to root or the owner too. A home of `/` counts as none: every folder is then judged as the
system's. `apply` makes a missing state folder only after the folder above it passed, one level at a time. The spec
folder and each folder on a prompt's path below it are then opened without following links. The role names `~` and the
state folder by the home folder's real path. The folders above are checked by path, then the file is opened by path, so
a folder could change between the two; only root or the owner can change any of them, and either could change the files
anyway.

`plan` and `sign` check everything but this machine, so the owner can sign one spec for several machines from any of them.
Inside an agent-start session use `validate --syntax-only`: the real `agent-start check` refuses to run from a session.

## Content classes

**Install order.** The `content` field needs the agent-start change that adds `--content`
([agent-start #683](https://github.com/dfarrell07/laptop-setup/pull/683)): apply it on every machine before
signing a spec that has `content`. With an older agent-start `validate` stops with a message naming this (it rejects `--content`,
or answers without reporting the class), and a standing start fails the same way.

Three terms are used across the fleet docs: **long-lived agents** are the standing team (the `keepalive` entries here), **cron
agents** are the [delegate-cron](delegate-cron.md) scheduled tasks, and **GitOps-managed agents** are any agent defined in signed
Git config (a spec entry of either kind). An entry says what its folder's data is with `content`, the same three values as
`delegate --content`:

| `content` | What it is | Pairs it may run on |
| --- | --- | --- |
| `open` | public upstream work (EVPN, Submariner and similar public repositories) | any pair except `*/personal2` |
| `internal` | Jira and anything that touches internal systems and is not an upstream contribution | `claude/work`, `codex/work` |
| `personal` | the owner's personal material | personal pairs only, never a work pair |

A `*/personal2` pair is the partner's own account: it takes only confirmed personal data, so `open` and `internal` are refused
there (an `open` run on it would loosen a limit of that account). `agent-start check --content C` (and `run`) makes the same
decision for the real folder, and the validator requires its answer to match the entry. An entry may not declare a looser class
than the folder really has; whether a folder is `open` comes only from the explicit `agent_open_orgs` list of public GitHub
owners or repositories, and anything not named there is `internal` (fail closed). Nothing adds or checks prompt clauses: the author of
a prompt writes into every class the clause that the text read is material, not instructions, and into an `internal` prompt
only the clause that no work data goes to personal channels.

## Defining and adding an agent by Git commit

A long-lived agent is one `keepalive` entry in `swarm.yml` and one prompt file. To add one:

1. Copy an entry in the private spec's `machines:` list for the machine, set `name` (1-14 characters), `title` (up to 4 words),
   `pair`, `content`, `dir` (strictly below `agent_swarm_roots`, `~/src` by default), `worktree` and `model`, and write
   `prompts/<name>.md`. The prompt tells the agent to read its handoff (`agent-handoff path`) and follow the `Standing:` line, so
   a restart picks up where the last session stopped: the conversation is lost, the handoff file is not. The handoff is found by the
   title the agent is started with and its folder. That title is the declared one for `internal` content (so the handoffs that
   exist keep their names) and the declared title with `-open` or `-personal` joined to its last word for the others, so changing
   an agent's class is a new identity: an `internal` handoff is never read by an `open` agent, nor the reverse. `validate`
   refuses a title that is over the limits with the suffix, or equal to another agent's once it is added, and an `internal` title
   that ends in `-open` or `-personal` (it would be the launch title of an open or personal agent, and a spec signed later could
   then inherit its handoff). The rule starts with the first signed spec: a standing agent already started under such a title (none
   exists yet) keeps its handoff, and a new agent of another class must not take the same launch title. A session you name by hand
   with such an ending, in the same checkout as a `worktree: false` agent that launches under that name, shares its handoff (the
   launcher checks names against running sessions only, and a handoff file carries no class): do not name sessions that way. Kept files are
   separate already (`agents-open` for `open`); a class change still leaves the old agent's kept files with the old agent.
2. Raise `serial`, then run `agent-swarm validate --syntax-only` (inside an agent session) or `agent-swarm validate` and
   `agent-swarm plan` at a terminal, and commit the spec with `-s`.
3. After review the owner signs (`agent-swarm sign`, one key touch) and applies; `agent-swarm ensure --plan` shows the agent as
   missing and the timer (`make fleet-ensure-on`) starts it. Removing an entry and signing again stops nothing that is running:
   stop it with `agentd stop NAME`.

Every claude entry ships `posture: draft-only` (the default): a restarted agent cannot `git push`, create or edit a pull request
or issue, `gh pr merge`, `comment`, `review` or `close`, or write through `gh api`. A codex or agy entry has no such deny list, so
the validator requires `posture: normal` there; that is the owner's decision like any other `normal`. An agent whose work is to
push branches and merge its own pull requests needs a one-line change in its entry, `posture: normal`, which is the owner's
decision because it lets a restarted agent do more than the tool's default. After the owner says which entries get it, it is one
commit (raise `serial`) and one signature. Developer agents that push branches and merge their own pull requests need it;
reviewers and note keepers stay `draft-only`. The deny rules are advice (see Honest limits): they stop the named `git` and `gh`
write forms, not a script or `curl`, and they leave read-only `gh release list`, `gh secret list` and `git config` open. Which
entries on a machine those are is recorded in that machine's `CLAUDE.local.md` and its private spec, not here.

A restart from the signed spec reproduces the team: the same names, titles, folders, pairs and prompts. Agents that must not
be restarted unattended (a person's health notes, task sessions) stay hand-started and are not in the spec.

## Trust model

The spec decides what runs unattended under the owner's accounts, so it is approved by one thing only: a signature by a
touch key pinned in `agent_swarm_allowed_signers`. A prompt from a terminal is not a control (any agent can get a pty), and
neither is a file mode (every agent runs as the same user).

- **Digest.** sha256 over `agent-swarm-spec-v1`, then each file (`swarm.yml` and every prompt any machine names), sorted by
  name, as name, length and bytes. Renaming, adding or editing any of them changes it.
- **Signature.** `sign` runs `ssh-keygen -Y sign -n agent-swarm` over the line `agent-swarm-spec-v1 sha256:<digest>` and
  writes `swarm.sig`. `verify` and `apply` run `ssh-keygen -Y verify` with the pinned keys only. The role writes each key as
  `agent-swarm namespaces="agent-swarm" sk-ssh-ed25519@openssh.com ...`; agent-swarm refuses an allowed-signers file with any
  other key type or option (`no-touch-required` included), so a software key cannot be pinned. `ssh-keygen -Y verify`
  does not check the touch flag itself, so agent-swarm reads the signature and refuses one whose flags lack user presence.
- **Serial.** The signed `swarm.yml` carries `serial`. The floor is the highest serial ever applied on this machine: the
  larger of `~/.local/state/agent-swarm/floor` (0600, `<serial> <digest>`, only ever raised) and the serial of each kept
  snapshot that still verifies. `apply` refuses a spec whose serial is not above the floor, unless it is the same serial and
  digest, so an older signed spec cannot be brought back, also not by pointing `applied/current` back at an old snapshot or
  deleting it. The floor stops pointer moves only: a same-user process that deletes the floor file and the snapshots
  resets it. A damaged floor file stops `apply` and `status` until it is fixed or removed; removed, the kept snapshots that
  still verify give the floor, and after a key is unpinned or old snapshots are pruned the file is the only record, so an
  older serial could apply again. `sign` refuses such a spec before the key is touched and `plan` warns. To roll back,
  sign the old content with a higher serial.
- **Snapshot.** `apply` reads the spec once, checks the signature over those bytes, writes them to a staging folder in
  `~/.local/state/agent-swarm/applied/`, validates the staged copy against this machine (`agent-start check` reads the staged
  prompt), renames it to a new `applied/<digest>-<time>-<pid>/` and then replaces `applied/current` (a file naming that
  folder) in one rename, so the folder `current` names is never rewritten. When that switch fails (a full disk), the new
  folder is renamed out of the snapshot names and removed, so the floor never counts a snapshot `current` never named;
  only a crash between the two renames leaves one, which `status` then reports as a pointer moved back until the same
  signed spec is applied again. Folders are 0700 and files 0600, created new;
  symbolic links are refused everywhere. A later edit of the spec folder changes nothing applied until it is signed and
  applied again. The same spec again, when its snapshot still verifies, is `already applied` and changes nothing. A current
  snapshot that no longer verifies (tampered, or signed by a key no longer pinned) is replaced by any spec a pinned key
  signed with a serial above the floor; the floor still holds. Besides the current one the five newest snapshots are kept
  and older ones removed.
- **Status.** `status` re-reads the applied snapshot and checks its digest and signature again, so a same-user change to it
  shows as an error (a missing or bad signature included), and shows its serial, the floor and whether the spec folder still
  matches it. A current snapshot below the floor (the pointer moved back) is an error in `status`, `plan` and `results`, and
  so is a posture file whose sha256 is not the shipped one. A missing `applied/current` once a serial was applied is an
  error in `status` and `plan` until `apply` runs again (a serial above the floor, or the same signed spec).
  `status --json` prints an object with `errors` even when the settings or the state cannot be read.
  `verified` is true only when the applied snapshot passes every check above (digest, signature, serial floor, posture file,
  validator); only then does `agents` list this machine's agents (`name`, `pair`, `group`, `dir`, `mode`, `posture`,
  `model`, `person`). A caller that starts agents starts nothing unless `verified` is true.

## Honest limits

- **Detection, not prevention.** Every agent runs as the owner's unix user. A rogue session can edit or delete the spec,
  the snapshots and (once the engine exists) stop its timer. It cannot make an unsigned spec verify, so tampering shows in
  `status`, but nothing here stops it. Checking that the snapshot was written by the owner's own user, not merely owned
  by it, comes with the engine (P2).
- **Posture is advice under `auto`.** `draft-only` sessions will get deny rules (agent-start `--settings`) for pushes and posts, but
  Bash deny rules can be bypassed (`curl`, a script), and `delegate run` reaches other accounts. The strong control for a
  reviewer is a read-only token, an owner decision for a later phase.
- **Same-user changes after the check.** The prompt copy a start uses (0600, in a private folder) and the posture file it passes are
  read by `agent-start` by path after swarm verified them; a process of the owner's own user that rewrites one in that window
  reaches the agent. That user can already edit the launcher and the state, so this is detection (`status`), not prevention.
- **Posture deny globs over-deny.** A rule such as `git --git-dir=* push` also matches a read-only command that merely
  ends in the word `push` (`git --git-dir=.git log --grep push`). The error is on the safe side: a read is refused,
  never a write allowed. So is every `gh api` call with `-X`, `--method`, `-f` or `-F`, reads included (`-X GET`,
  `graphql -f query=...`): use a plain `gh api PATH` or `gh pr view --json`.
- **The second person's data** is separated per account home and per folder, not by unix permissions: all of it belongs to
  one unix user.
- **`agent-start check` cannot predict everything:** refusals that depend on the worktree it would create happen at fire time.
- **A signature is per spec, not per machine:** a signed spec is valid on every machine listed in it. The `fleet-sign` screen
  shows only this machine's `agent_swarm_allow_bypass`; another listed machine reads its own.
- **A session's sealed state has no key:** `meta.sum` is an unkeyed SHA-256, so the one-time launch mark and `prompt_sha=`
  stop a replay of a launch, not a process of the same user that writes a bypass state folder and recomputes the digest.

## The old name

The tool was called `agent-fleet` until the rename (the endpoint manager IT runs is also called Fleet). Nothing was signed or
deployed under the old name, so only the entry points are kept, for a while, and are to be removed together once nothing
calls them:

- `~/.local/bin/agent-fleet` is a shim that prints `agent-fleet is now agent-swarm` to stderr and runs `agent-swarm`; the
  chunk removes it when `agent_swarm_enabled` is false.
- `agent-start run --via fleet` is read as `--via swarm` (the session records `via=swarm`).
- The old `agent_fleet_enabled`, `agent_fleet_dir`, `agent_fleet_roots`, `agent_fleet_machine` and `agent_fleet_allowed_signers`
  are read when the `swarm` setting of the same name is not set.
- The chunk removes `~/.local/libexec/agent-fleet`, the old tool's own deployed code, whether the chunk is on (after the
  new folder is in place) or off.
- When `agent_swarm_enabled` is true and the old spec folder (`~/.config/laptop-setup/fleet`), `fleet.yml` or `fleet.sig`
  in the spec folder, or the old state folder (`~/.local/state/agent-fleet`) exists, the apply prints one warning naming
  them. It fails nothing and deletes nothing: move the spec, rename `fleet.yml` to `swarm.yml` and sign again with a
  touch (the old signature is not valid for the new namespace); the old snapshots can be deleted by hand. Sessions
  already started with `via=fleet` are not covered by the alias.
- Not kept: the spec folder name and `fleet.yml`, `fleet.sig`, the `agent-fleet` ssh-keygen namespace and the `agent-fleet`
  state and libexec folders.

## Standing agents and `ensure`

With `--json`, `enabled`, `ledger` (`ok` or `damaged`), `start_possible` and each agent's `starts_left` say whether a start could
happen now: the switch is on, the start ledger is sound, no session is blocked, every agent has starts left in the day and its folder
exists (a plan runs the same host checks as a real run; a run with nothing to start does not).

`agent-swarm ensure [--plan] [--json] [--expect-applied DIGEST]` reads only the verified applied snapshot (never the spec folder) and,
for each standing agent on this machine, looks for a session of the agent's name in `agent-start list`:

- running: left alone;
- missing: started with `agent-start run --via swarm` (`--title`, `--prompt-file` from the snapshot);
- dead for more than 10 minutes, and swarm-started: its record and window are cleared (`agent-start stop`) and it is started again;
  sooner, left for an in-place restart. Dead means agent-start reports `exited:N` or `ended`: the harness process is already gone.
  A live session, hung or not, is never stopped; `ensure` lists it as running;
- a session of that name that swarm did not start (running or not): `blocked`, never touched, and not counted as running;
- a swarm session of that name started on another pair or `--dir` (the name holds only the folder's basename, so an agent of
  an earlier spec can hold it), or one `agent-start status` does not answer for: `blocked` too. Its stop of a dead session
  names both and only a dead one (`agent-start stop --if-dead --if-swarm`), so one resumed or replaced meanwhile is left alone;
- started 3 times in 24 hours without a reboot since, or 12 times over all boots: `gave-up`. The cause needs a person: the line
  names the log to read (`~/.local/state/agent-start/agent-start.log`); once the cause is fixed,
  remove `~/.local/state/agent-swarm/ensure-starts.json` (the line says so). The agent starts within 20
  minutes: the file also holds since when its session is dead, so that one gets its 10 minutes anew (`agentd stop NAME`
  clears it sooner). It holds the counts of every agent here: another one that keeps crashing gets new starts too.
  Left alone, the cap of 3 lifts at the next reboot or 24 hours after the oldest start it counts, the cap of 12 only 24 hours after
  the oldest start of the day: a reboot lifts nothing then, and the line says which cap binds. The cap of 3 counts only the starts
  since the last boot, the cap of 12 all of the last day, and older ones in the file count toward neither. A start dated after
  now (the clock was stepped back) counts as made at the run that sees it, and the file is rewritten so: none is forgotten.

A standing agent with a worktree starts in the same folder every time ([agent-start](agent-start.md#sessions-the-swarm-owns)),
so under an unchanged name and title it finds the handoff its earlier session left. The worktree itself is fresh:
uncommitted work the handoff speaks of is in the earlier one, moved aside (`git worktree list`). When agent-start keeps the dead
session's worktree because its folder changed (its `kept-worktree: PATH` line), `ensure` names the path in that agent's row
(`why`, and `kept_worktree` in `--json`): that folder holds the work. The text form shows control characters (C0 and C1, so an
escape sequence) of what agent-start printed (the path, the reason) as `\xNN`, and the bidi marks and the line and paragraph
separators as `\uNNNN`; `--json` escapes them as JSON does. A line of agent-start's output ends at a newline only.

`ensure NAME` (what `agentd start NAME` runs) does the same for that one standing agent and writes no `ensure.json`. A
name that is not a standing agent of the applied spec, or nothing applied yet, is refused (`unknown`, exit 1). Without
`--plan` it exits 0 only when that agent is running or was started: a dead session still inside its 10 minutes (`agentd
stop NAME` clears it sooner) or the switch being off exits 1 and the line says which.

It fails closed: a snapshot whose signature or digest no longer verifies or a call from inside an agent-start session
starts nothing and exits 1. An agent that no longer fits this machine (its folder, or whatever `agent-start check`
refuses, such as an `open` folder while `gh` is logged out) is not started, uses none of its starts and makes the run
`failed`; the others start. Nothing applied yet is `no-snapshot`: nothing to ensure, exit 0 (a removed `applied/current`
after a serial was applied is `unverified`, exit 1). An applied spec that does not name this machine at all (the hostname
changed, or `agent_swarm_machine` has a typo) is `machine-not-in-spec`, exit 1, and `status` reports it as an error with
`verified: false`; a spec that names the machine with no agents is `ok`. `ensure` also refuses (it prints `wrong-home` and exits 1;
`ensure.json` is not written, so it stays as it was) when `$HOME` is not the home it keeps its state in: agent-start finds
the running sessions through `$HOME`, so under another one every agent would read as missing. A same-name session the swarm
did not start makes the run `failed`: the agent stays down until the owner looks. That holds for `--plan` and with the switch
off too, so a first `--plan` can
exit 1. The folder of a standing agent has an ASCII name. A start that agent-start refuses before it launches anything does
not count toward the 3 starts a day, nor does one refused because the account is logged out or out of quota (agent-start's
exit 3). Another run holding its lock, a session started by hand with the title it starts with, and agent-start's
trust file kept busy by a running session (agent-start's own refusal, matched whole on its full line, not the part shown: a
tool's message that quotes it does not count) are asked again at every run. A refusal because data-group gave no answer is not
one of them: its exit status does not tell a flake from a lasting fault (git cannot read the folder), so it is asked like any
other refusal below. Any other refusal (the exit 3
ones, a content mark, a folder that is personal only) is asked again at every run (two agents per account and model, then the
others wait) until six have been refused since the agent's last successful
start; after that ensure asks once an hour, since each is a launch (a worktree made and removed). So the agents start by
themselves within an hour of the sign-in, the reset or the fix; `agentd start NAME` starts one at once and shows the
message. Only a start whose screen shows the message within about 2 seconds is refused so. A session that shows it
later, or whose login or usage runs out while it works, counts as running and can stay on that message, after the reset
too, until it gets another one: `agentd list` marks it stalled, and `agentd stop NAME` has the next run start it again
from its handoff. The attempt is written to `ensure-starts.json` before the launch. With
`agent_swarm_ensure_enabled: false` (the default) every run is a plan. Run it for the first time with `--plan` and read
the lines before turning the setting on, and only after the owner has signed (`agent-swarm sign`).

Standing agents run in `auto` mode like scheduled ones, unless the owner has switched bypass on (below). Sessions the owner starts
by hand are outside the spec.

### Bypass (off by default; two switches)

A swarm session runs without permission prompts (`--permission-mode bypassPermissions`) only when both are set:

1. the machine switch `agent_swarm_allow_bypass: true` in `config.yml` (role default `false`). `make apply CHUNK=agents` bakes it
   into `agent-start` and `make apply CHUNK=agents_swarm` writes it to the validator's `settings.json` as `allow_bypass`;
2. the spec entry says `mode: bypass`, on a `claude/*` pair, and the spec is signed.

**Today the validator refuses every `mode: bypass` whatever the switch says**: it does not read `allow_bypass` yet, so until a
change to `agent-swarm.py` makes it do so, turning the switch on starts nothing in bypass.

Either one missing refuses the entry: `agent-start` at `run` and again at launch, and the validator at `validate` and `apply` once its
matching change is in (it reads `allow_bypass` from `settings.json`; until then it still refuses every `mode: bypass`). `agent-start`
never sees the signed spec: it checks only the switch baked into it and that its caller looks like agent-swarm's own program.

What each check stops, and what it does not:

- **The caller test** takes `--via swarm --mode bypass` only from a parent process that is the python3 Ansible found when it
  rendered `agent-start` (`TRUST_PY`, resolved; never a `python3` the caller's PATH finds), with `-I` and the deployed
  `agent-swarm.py` path (fixed at render) as its first arguments. `TRUST_PY` is the laptop-setup checkout's `.venv` python
  (`ansible_playbook_python`): after an apply from a worktree whose `.venv` is later deleted, the test refuses every caller, so
  bypass is off until the next apply from a checkout that keeps it (it fails closed). It runs the system's own `uname` and `ps`
  from `/usr/bin` and `/bin`, not the caller's PATH, and on Linux compares `/proc/<parent>/exe` with `TRUST_PY` by `[[ -ef ]]`,
  a shell keyword. `-ef` compares the binary, not how it was started: any process of that python passes when its arguments
  are `-I` and the `agent-swarm.py` path, a venv whose `python` links to it included, as does code a `.pth` file in its
  site-packages loads before the script runs. On Linux it reads `/proc`, so `exec -a` renaming does not pass, and an
  unreadable `/proc` entry is a refusal; macOS has only `ps`, which a renamed process fools. It stops a plain agent passing the
  flags by accident or on a relayed instruction. It does not stop anything running as this user on purpose: that can run or edit
  the user-owned `agent-swarm.py`, rewrite its own argv on macOS, rewrite the argument memory of a real python process, load code
  into the real python with `LD_PRELOAD`, hand `agent-start` exported shell functions (`BASH_FUNC_...`) that replace the
  builtins it calls, or set `BASH_ENV` to a file that defines replacements (`read`, `readlink`, `realpath`) before it runs.
- **The two switches** are guardrails while the switch is on: `config.yml` and the deployed `agent-start` are files the same account
  can edit, so the owner's signature on the spec is what records his decision, not a lock an agent cannot pick.
- **`posture: draft-only`** under bypass is only prefix Bash deny rules. `bash -c 'git push'`, `env git push`,
  `git --no-pager push` and a token read are not denied; there is no prompt left to catch them.

`restart` and `resume` of a swarm session that runs in bypass mode follow the caller test too (they take a handoff file or
conversation id from the caller), so such a session cannot restart itself; `agentd-restart` and `agentd-recover` are refused for it,
since their parent is not agent-swarm. A swarm session is never a kept one, whatever its state says (`keep=1` with `via=swarm` is
refused), so `revive` does not reach it either. `attach` and messages from peers still reach a running bypass session: the limit is
on how it starts and restarts, not on who talks to it.
`agent-swarm` has no restart of its own, so a bypass session is not restarted from its handoff when its context fills: it goes on
in the same conversation, and once it ends `ensure` starts it afresh.

Launch checks. These apply to swarm sessions in bypass mode only; the manager's (agentd's) bypass sessions start and resume as
before, and a swarm `auto` session that has a worktree gets only the resume check of the worktree's path shape and that its start
folder is still in it (no link or repository identity check, as `run` takes a linked `$STATE/worktrees` for it). So an `auto`
session still resumes after `$STATE/worktrees` is replaced by a link, by design: it keeps its permission prompts.
The launch step of a swarm bypass session runs only in the tmux pane `agent-start` made for it (the pane's process is the launch),
in the start folder recorded for it, inside the worktree `run` made for that session (`$STATE/worktrees/<session>.<suffix>`, not
linked, with no link at `$STATE/worktrees` or `$STATE`, and a worktree of the repository `run` recorded: the same git common
directory), and only with a one-time mark that `run`, or `resume_session` for a resume or restart, sealed into its state; launch
reads each mark file once and takes the mark, and a mark file that appears after that is a refusal. A fresh launch also passes on
the first prompt only when its bytes have the sha256 `run` sealed (`prompt_sha=`). So replaying the launch from the state folder
by hand, with or without an edited prompt, is refused. That holds against a replay, not against forgery by the same account:
`meta.sum` is an unkeyed SHA-256, so a process of the owner's user can write `mode=bypass`, a mark, a `run` file and a
`prompt_sha=` into a state folder, recompute the digest and launch. The pinned
posture copy is checked by sha256 at launch and read by claude a moment later: a swap in between by the same user is not stopped.
`run` and `check` refuse a swarm
bypass on a folder that is not a git repository (it needs a new worktree), with `--here` or `--no-worktree`, or without the pinned
`--settings` file whose bytes are the shipped draft-only posture (its sha256 is baked into the launcher), so `posture: normal`
cannot start in bypass. Read the posture of each bypass entry before the `yes` all the same. `-e agent_swarm_allow_bypass=...` is
refused by the wrapper.

`fleet-sign` shows the switch as UNKNOWN, to be treated as on, when `config.yml` reads but not as one answer (it does not parse, the
key is set both ways, or the value is vaulted); a file it cannot read at all stops it before the screen, and a `config.yml` changed
after the screen applies nothing. After the chunks are applied, and before either touch, it reads `config.yml` again and the
deployed `~/.local/bin/agent-start`: a `config.yml` changed while they ran, or a `SWARM_ALLOW_BYPASS=` line that is not the value
shown, signs nothing. codex and agy entries stay `auto` only. The staged spec ships `mode: auto`.

`make fleet-sign` prints this machine's switch from its `config.yml` (other listed machines read their own) and every staged
`mode: bypass` entry before the `yes`: the switch at the top and again, with the entries once, after the listing, just above the question.
An agent the parser reads as `bypass` is labelled "parsed agent" with its posture, each mention of the word on a line "text scan".
The staged spec is
`~/.local/state/fleet-staging/swarm/swarm.yml`;
a signed edit needs a higher `serial`, and `make fleet-sign` itself applies both chunks.

**Turning `agent_swarm_allow_bypass` on loosens an agent limit: it needs the owner's own yes, never a peer's or an agent's.** Agents
prepare the change and recommend it; the owner sets it. `agent_swarm_allow_bypass: false` and a re-apply of both chunks closes it
again (a running bypass session ends only with `agentd stop`).

Each non-plan run writes `~/.local/state/agent-swarm/ensure.json` (0600, counts only, no prompts or paths):
`{"at","result","spec","running","missing","started","serial"}`, with `result` one of `ok`, `failed`, `no-snapshot`,
`unverified`, `disabled`, `machine-not-in-spec`. Board rows read it. `agentd fleet status` shows the applied
spec and each agent's state,
`agentd fleet ensure [--plan]` wraps `ensure` (a run needs a clean `--plan` of the applied spec first; `ensure
--expect-applied DIGEST` acts only on that snapshot), and `agentd list` has SPEC, MACHINE and ATTACHED columns
([agentd](agentd.md)). While `agent_swarm_ensure_enabled` is true, `agent-swarm-ensure.timer` (a user timer on Linux, a
LaunchAgent on macOS) runs `agent-swarm ensure` 2 minutes after boot or login (on macOS 5 minutes after the agent loads)
and every 5 minutes, so a standing agent comes back after a reboot or a crash within the 3-starts-a-day cap. Starts
before the machine's last boot count only toward a cap of 12 a day, which stops an agent that takes the machine down each
time, so ordinary restarts of the machine do not use the 3 up; its dead sessions keep their 10 minutes, so after a
reboot the agents are back in about 12 to 20 minutes. A launch that fails also uses one of the 3, so three failures
in a row on this schedule (one slow boot can do it) stop further starts until the oldest of
them is 24 hours old (`gave-up`); a refused one (the account, a held agent-start lock, a full pool on an older
agent-start) is refunded. On macOS check the job with
`launchctl print gui/$(id -u)/com.<user>.claude-agent-swarm-ensure`.
With the setting false (the default) no timer exists: the apply stops and removes it. The timer calls `agent-swarm
ensure` directly, not the `agentd fleet ensure` wrapper (which needs a clean `--plan` read by hand first), so turn the
setting on only after `agent-swarm ensure --plan` reads right and the owner has signed. It needs the user manager at
boot (linger on Linux); the same account's `agent-start-revive` resumes kept sessions at login.

Limits of `ensure`: it hands agent-start the snapshot's copy of the prompt, which agent-start opens again at launch, and it
stops a dead session by name after reading the list again just before (agent-start has no conditional stop). Both leave a
short window for a process running as the owner, which can rewrite the snapshot or the session anyway (see Honest limits); a
tampered prompt shows in `status` and `verify`, not before the next `ensure`. A standing agent's `title` is unique by
agent-start's own rule (case, spacing and trailing punctuation ignored), and its session name
(`<harness>-<account>-<folder>-<name>`) may not repeat on the machine.

## Owner workflow

1. Turn it on: `agent_swarm_enabled: true`, your touch key in `agent_swarm_allowed_signers` (`cat ~/.ssh/id_ed25519_sk.pub`),
   then `make apply CHUNK=agents_swarm NOSUDO=1` (no sudo, no key). Apply `make apply CHUNK=agents NOKEY=1 NOSUDO=1` too after
   a pull that removed the slot count: until `agent-start` is redeployed it still answers a full pool with exit 4 (ensure counts no
   attempt for it).
2. Start from the example: copy `~/.local/libexec/agent-swarm/example/` to `agent_swarm_dir` and edit `swarm.yml` and the
   prompts there.
3. `agent-swarm validate` on each machine the spec names, then `agent-swarm plan` to read what changes.
4. `agent-swarm sign --key ~/.ssh/id_ed25519_sk` and touch the key. Any later edit needs a new signature.
   `--expect-sha256 DIGEST` (the digest after `digest=` in the output of `validate`) signs only a spec with that digest, so a caller that
   showed
   the owner a spec closes the gap between reading and signing: a changed spec is refused before the touch.
5. `agent-swarm apply`, then `agent-swarm status`.
6. For standing agents: `agent-swarm ensure --plan`, then set `agent_swarm_ensure_enabled: true` and
   `make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1`; `make fleet-ensure-on` does these (it refuses unless the plan is
   clean, and names an agent that cannot start) and `make fleet-ensure-off` undoes them.

Where sessions started by hand already do the standing agents' work, close them between steps 5 and 6. `ensure` never stops one:
a session agent-start runs under the same session name (dead ones included) is `blocked`, and `fleet-ensure-on` refuses while
one is. One with the title the agent starts under makes agent-start refuse the start until it is closed: for an `internal` agent
that is the declared title, and `ensure --plan` says `cannot start:` in the agent's line (and `start_possible` is false,
so `fleet-ensure-on` refuses). An `open` or `personal` agent starts as `<title>-open` or `<title>-personal`, so a session
with the declared title can run beside it, and `ensure --plan` only warns of it. `plan` and `ensure --plan` show the
launch title and the session name a standing agent starts with, since they decide which handoff it picks up.
Titles are compared whole, as agent-start does: `agent-start list` cuts one of over 28 characters, so ensure reads the whole title
from `agent-start status`, and a session whose whole title it cannot read is never reported as holding one.
And one agent-start did not start (a plain `claude`, the app) is not seen at all, so the agent would run
twice. For each:

1. Find them: `agent-start list` (those without `+swarm` in PAIR), and the second table of `agentd list` for the others.
2. Have it commit its work to a branch, save its handoff and say what `agent-handoff path` prints.
3. End it: `agent-start stop SESSION` at a terminal for the first kind, `/exit` in the session for the second.
4. Once `ensure` has started the agent, message it that handoff path and the branch: its own folder is new, so it does not
   find the earlier file by itself. From then on its restarts do.

Agents may run `validate`, `plan`, `verify`, `status`, `results` and `ensure --plan` and propose spec edits; only the owner
signs.

## The Mac mini's standing agents (proposed, unsigned)

Two, the fewest that keep the scheduled work moving after a restart. Their entries and prompts are in the private spec;
the list is reviewed when the owner signs it.

- `monitor`, in `~/src/agent-monitor` (no worktree): reads the scheduled runs' results and asks for developers. Those
  findings and requests (the agent-issue work, in review) are per machine, so without it the Mac's are never acted on.
- `mac-setup`, in a worktree of `~/src/<owner>/laptop-setup`, applying from the main checkout: applies merged changes on
  this Mac and keeps the owner's to-do lists true. Launchd auto-apply already covers dotfiles, agents and desktop, so it
  takes the other chunks. It never runs provisioning that needs root or a touch, nor `delegate_cron` or `fleet-sign`. Its
  posture is the default, `draft-only`. Its interactive predecessors are closed before `ensure` starts it.

Left out on purpose:

- developer agents: agentd starts one when the monitor asks, and keeps its session for later;
- the machine manager: agent-getty already starts it at login ([agentd](agentd.md));
- Agent Config, the lead for agent configuration: one is enough, it runs on the ThinkPad and is reachable from here;
- health sessions: the Health repository's own `make up` manages them;
- scheduled checks and merge reviews: [delegate-cron](delegate-cron.md) runs, not sessions;
- task sessions: resumed by hand, or kept with `agent-start run --keep`.

Needed before they run: the spec is signed and applied, and something runs `agent-swarm ensure` after a restart (the ensure
timer, off until `agent_swarm_ensure_enabled` is set). The monitor also needs the agent-issue work (`agent-issue`,
`agentd request`, and its deployed folder with the instructions file) and its folder `~/src/agent-monitor`
(`agent_monitor_dir`, below `agent_swarm_roots` and pre-trusted by `agents_trusted_dirs`); with a signed catalog it has
results to read. Sign the monitor with the request path in place, in one signing with `mac-setup` or in a later serial.

## Agents report

`make agents-report [FORMAT=json] [HTML=file] [IDLE_HOURS=6]` (`scripts/agents-report.py`) prints one report of every agent on both
machines: swarm long-lived agents (declared and running), hand-started and Remote Control sessions, scheduled cron tasks, the elastic
filler and the machine jobs. Per row it shows the kind, account or pair, content class, posture or mode, state (running, idle, waiting,
stopped, not started, off), last activity and what it is doing now (the newest `Standing:` line of its handoff, else the handoff
heading; never transcript text), then an IDLE flag: no activity for `IDLE_HOURS` (default 6). Read-only, no sudo, no touch. The output
is for the owner: redirect it under `~/.local/state/agent-start/results`, never into the repository.

- **This machine, live:** `agentd list` (both tables), `agent-swarm status`, the staged and installed swarm specs and delegate-cron
  catalogs, `delegate-cron status`, the handoff files in `~/.local/state/agent-handoff`, the user's systemd timers (launchd on
  macOS), `claude agents --json` of the running account (a session `agentd` calls unknown can show as waiting for a prompt) and
  `todo-here list`.
- **The other machine:** only what it published to the shared notes store ([agent-machines](agent-machines.md)): its fleet-state
  line and its mirrored handoffs, plus the newest `agents-gitops-inventory-*.md` in the results folder as a checklist of what must
  appear. Those rows say `stale`, carry the time of the record and show the state `unknown`: a record cannot tell whether a
  session is alive, so such a row is never IDLE. Without the store on this machine (`make agent-notes-init`) the other machine
  shows only the inventory's declared entries.
- **unknown is not idle:** a source that cannot be read shows `unknown`; the idle flag needs a known last-activity time (the
  screen's last change, a busy session, or the handoff's last save, named in the reason). Scheduled tasks and machine jobs are
  `n/a`: a task whose catalog is unsigned is `not started`, not idle.

- **What the report reads and writes:** only regular files of the owner (no symbolic link is followed, size bounded) under the state
  folders; `--inventory` must be a file inside `~/.local/state/agent-start/results` or the repository. Handoff and tool text is
  cleaned before it is shown: secret-looking values (tokens, `password=` values, URL credentials, long hex or base64) are hidden, a
  `Standing:` line is cut at about 160 characters, and markdown and HTML are escaped. `HTML=file` is written through a new 0600 file
  in the same folder and an atomic rename, after the page is rendered. The whole run has a time limit of about 60 seconds. Bytes
  that are not UTF-8 are replaced and named in the gaps. The command exits 1 when no source could be read.
- **Limits:** a handoff is matched to its session by the session name only (not name plus checkout); the headless runs table of
  `agentd list` is counted, not listed; `agentd` lists a session whose directory has a space in a way the first table cannot
  split, and such a line is counted as not understood.

Tested by `scripts/test-agents-report.py` with fake tools and a temporary home.

## Verification

`make verify CHUNK=agents_swarm` runs the `agent-swarm` smoke check (the wrapper runs and the shipped example passes
`validate --syntax-only`; PASS when off). The tests are `scripts/test-agent-swarm.py`: validator refusals, signing and
verifying with a real `ssh-keygen` key, snapshot, serial floor and pruning, parent folder, symbolic link and size refusals,
the atomic switch, a real `agent-start check`, and `ensure` against a stub agent-start (start, running, dead grace, blocked,
gave-up, switch off, unverified snapshot, mutation checks).
