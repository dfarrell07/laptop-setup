# agent-fleet: the owner's signed spec of each machine's agents

`~/.local/bin/agent-fleet` (script `roles/claude/files/agent-fleet.py`, wrapper `roles/claude/templates/agent-fleet.j2`,
chunk `agents_fleet`, off by default) holds the agents the owner wants on each machine in one spec: which account, which
folder, which prompts and when. **This phase is read-only:** it validates the spec, signs it with the owner's touch key and
copies it into a private snapshot. It starts, stops and schedules nothing; the schedule engine comes in a later phase and
will launch only from the snapshot, through [agent-start](agent-start.md) with `--via fleet`.

```text
agent-fleet validate [--spec DIR] [--syntax-only]   # the spec, its prompt files and this machine's facts
agent-fleet plan [--spec DIR]                       # what apply would change against the applied snapshot
agent-fleet sign --key ~/.ssh/id_ed25519_sk         # owner: one touch, writes fleet.sig
agent-fleet verify [--spec DIR]                     # fleet.sig against agent_fleet_allowed_signers
agent-fleet apply [--spec DIR]                      # verify, validate, snapshot, switch
agent-fleet status [--json]                         # applied digest, its signature, whether the spec folder changed
agent-fleet results NAME                            # paths of an agent's result files, never their text
```

Exit codes: 0 done, 1 refused or invalid (every error on its own line), 2 bad usage.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `agent_fleet_enabled` | `false` | install the tool (off: the chunk removes it; the spec and snapshots stay) |
| `agent_fleet_dir` | `~/.config/laptop-setup/fleet` | the spec folder: `fleet.yml`, the prompt files, `fleet.sig` |
| `agent_fleet_roots` | `[~/src]` | an agent's `dir` must lie strictly below one of these |
| `agent_fleet_machine` | `agent_getty_host` | this machine's key under `machines:` |
| `agent_fleet_allowed_signers` | `[]` | `sk-ssh-ed25519@openssh.com AAAA... comment` lines: the keys apply accepts |
| `agent_start_fleet_slots` | `0` | agent-start slots for fleet sessions; a spec that declares agents needs at least one per schedule |

The spec folder lives outside the checkout, so its project paths and prompts never reach the public repository. The
role checks the paths (absolute or `~/`, no `.` or `..`, never `/` or the home folder, no symbolic link) and that every
signer is a touch key.

## The spec

A copy of the shipped example is in `~/.local/libexec/agent-fleet/example/` (`fleet.yml` and a prompt). Version 1:

```yaml
version: 1
machines:
  example-laptop:                 # agent_fleet_machine
    partner_dirs: [~/src/partner] # optional: the second person's folders
    agents:
      - name: review              # 1-14 of a-z 0-9 -, unique on the machine
        pair: claude/personal     # a pair agent-start knows
        group: personal           # required: work or personal (never auto)
        dir: ~/src/example-project
        mode: auto                # default auto; claude auto|plan, codex auto|read-only, agy auto|plan; never bypass
        posture: draft-only       # default; draft-only needs a mode that can write the result (auto)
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
```

`pick` is `concat` and `overlap` is `skip`, the only values version 1 has. The validator rejects, with a reason:

- unknown keys, anchors, aliases, tags, directives, merge keys, duplicate keys and non-string keys; a file that is not UTF-8
  or over 100000 bytes;
- the version 1 cuts: `common:` (repo sync), `keepalive`, `restart`, `history`, `lifecycle`, `role`, `pick: rotate|random`,
  `overlap: queue`;
- `group: auto` or a missing group; a `*/work` pair with group personal; a `*/personal2` pair with group work or without
  `person: partner`, and a partner on any other pair;
- a partner agent whose `dir` is not in or below that machine's `partner_dirs`, and an owner agent whose `dir` overlaps one;
- two agents sharing or nesting a folder where either has `worktree: false`;
- an agent name and schedule id longer than 31 characters together (agent-start's `--name` holds 40, with a 9-character stamp);
- a cron expression that is not 5-field syntax (only the syntax: the engine is the next phase);
- a prompt path that is absolute, has `.` or `..` parts, names `fleet.yml` or `fleet.sig`, or passes through a symbolic link;
  a prompt that is not a regular file of yours, is writable by group or others, or is over 100000 bytes; one schedule's
  prompts over 95904 bytes joined (room for the header the engine adds);
- on this machine (`validate` and `apply`): a machine missing from the spec; a `dir` that is missing, a symbolic link or not
  strictly below a root; a `dir` overlapping the spec or state folder; more schedules than `agent_start_fleet_slots` (each
  schedule can have one fire running); and whatever the real `agent-start check` refuses for the agent's pair, group,
  folder, mode, name, worktree and model. A `check` that resolves another pair, group or mode is an error; `guessed=1`
  (the group comes from the machine's profile, not a confirmed folder) is an error for a partner agent and a warning for
  the owner's; an untrusted folder is a warning.

`plan` and `sign` check everything but this machine, so the owner can sign one spec for several machines from any of them.

## Trust model

The spec decides what runs unattended under the owner's accounts, so it is approved by one thing only: a signature by a
touch key pinned in `agent_fleet_allowed_signers`. A prompt from a terminal is not a control (any agent can get a pty), and
neither is a file mode (every agent runs as the same user).

- **Digest.** sha256 over `agent-fleet-spec-v1`, then each file (`fleet.yml` and every prompt any machine names), sorted by
  name, as name, length and bytes. Renaming, adding or editing any of them changes it.
- **Signature.** `sign` runs `ssh-keygen -Y sign -n agent-fleet` over the line `agent-fleet-spec-v1 sha256:<digest>` and
  writes `fleet.sig`. `verify` and `apply` run `ssh-keygen -Y verify` with the pinned keys only. The role writes each key as
  `agent-fleet namespaces="agent-fleet" sk-ssh-ed25519@openssh.com ...`; agent-fleet refuses an allowed-signers file with any
  other key type or option (`no-touch-required` included), so a software key cannot be pinned.
- **Snapshot.** `apply` reads the spec once, checks the signature over those bytes, writes them to a staging folder in
  `~/.local/state/agent-fleet/applied/`, validates the staged copy against this machine (`agent-start check` reads the staged
  prompt), renames it to `applied/<digest>/` and then replaces `applied/current` (a file holding the digest) in one rename.
  Folders are 0700 and files 0600, created new; symbolic links are refused everywhere. A later edit of the spec folder
  changes nothing applied until it is signed and applied again. An existing snapshot is reused only if it still matches
  its digest; one that does not is moved aside, never trusted. Old snapshots are kept.
- **Status.** `status` re-reads the applied snapshot and checks its digest and signature again, so a same-user change to it
  shows as an error, and says whether the spec folder still matches it.

## Honest limits

- **Detection, not prevention.** Every agent runs as the owner's unix user. A rogue session can edit or delete the spec,
  the snapshots and (once the engine exists) stop its timer. It cannot make an unsigned spec verify, so tampering shows in
  `status`, but nothing here stops it.
- **Posture is advice under `auto`.** `draft-only` sessions will get deny rules (agent-start `--settings`) for pushes and posts, but
  Bash deny rules can be bypassed (`curl`, a script), and `delegate run` reaches other accounts. The strong control for a
  reviewer is a read-only token, an owner decision for a later phase.
- **The second person's data** is separated per account home and per folder, not by unix permissions: all of it belongs to
  one unix user.
- **`agent-start check` cannot predict everything:** refusals that depend on the worktree it would create happen at fire time.
- **A signature is per spec, not per machine:** a signed spec is valid on every machine listed in it.

## Owner workflow

1. Turn it on: `agent_fleet_enabled: true`, your touch key in `agent_fleet_allowed_signers` (`cat ~/.ssh/id_ed25519_sk.pub`),
   at least one `agent_start_fleet_slots`; then `make apply CHUNK=agents_fleet NOSUDO=1` (no sudo, no key).
2. Start from the example: copy `~/.local/libexec/agent-fleet/example/` to `agent_fleet_dir` and edit `fleet.yml` and the
   prompts there.
3. `agent-fleet validate` on each machine the spec names, then `agent-fleet plan` to read what changes.
4. `agent-fleet sign --key ~/.ssh/id_ed25519_sk` and touch the key. Any later edit needs a new signature.
5. `agent-fleet apply`, then `agent-fleet status`.

Agents may run `validate`, `plan`, `verify`, `status` and `results` and propose spec edits; only the owner signs.

## Verification

`make verify CHUNK=agents_fleet` runs the `agent-fleet` smoke check (the wrapper runs and the shipped example passes
`validate --syntax-only`; PASS when off). The tests are `scripts/test-agent-fleet.py`: validator refusals, signing and
verifying with a real `ssh-keygen` key, snapshot, symbolic link and size refusals, the atomic switch and a real
`agent-start check`.
