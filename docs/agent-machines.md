# agent-machines: what each machine knows about the other

<!-- markdownlint-disable MD013 -->

The owner's machines (a Linux laptop and Macs) each run their own agents and their own
[agentd](agentd.md) manager. Neither can see the other without asking a session there, which costs a model turn,
waits for the owner when the target holds peer messages, and can go unanswered.

The shared [agent-notes](agent-notes.md) store is the only transport: encrypted, signed with the store's one key, synced by its timer.
No new daemon, no model in the loop, no new network path. Each machine publishes its own facts as one note in the
`machine` area (event `update`, id = the store's id for that machine); readers take, for each author, its newest note
about itself.

## Recorded applies (built)

The first problem: what is applied where was kept by hand, by asking sessions on the other machine.

```bash
make machines                          # each machine's chunks and the commit last applied
make machines HAS=<commit> CHUNK=<name> # which recorded applies contain a commit
```

`scripts/machine-board.py` reads the [apply stamps](../scripts/machine-state.py):

- **Publish:** after every apply that records a stamp, and at each `make machines`. A note goes out only when it differs
  from this machine's newest one in the store. A machine without the store does nothing, publishing never changes an
  apply's exit code and is cut off after 30 seconds. Stamps in any other state folder than the user's own (tests, scratch
  runs) are never published.
- **Show:** per machine and chunk, the commit of the last whole apply (`all`) and of the last one that ran the root and
  the key tasks, so a `NOSUDO=1` apply (the automatic one) does not look complete; `*` marks an apply from an edited
  checkout, and a later run that failed or was partial is flagged. A `-` means no such apply is recorded, which is also what
  a chunk without root or key tasks usually shows. `HAS=` answers `yes`, `no` or `unknown` (the applied commit is not in this
  checkout, for example an unpushed branch). It asks whether the applied commit has the asked one as an ancestor, and PRs
  here merge by rebase, so ask with the commit on `main`, not the PR branch's.
- **What it is not:** a stamp records what ran, not what is installed now. A later partial run, local configuration or a
  revert can differ, and a run stamps before it is verified. `make state` on that machine is the check.

A note carries the OS, the profile, chunk names from the rollout catalog, commit ids and those flags: no host name, path
or configuration value.

## Fleet state (built)

Each machine's note also says how its agent fleet stood when it published, shown as one line:

- whether the applied [agent-swarm](agent-swarm.md) snapshot verifies;
- whether the [delegate-cron](delegate-cron.md) catalog verifies, whether it ticked in the last 10 minutes, and the newest
  run's outcome;
- the last `agent-swarm ensure` result, with agents running out of those listed (`~/.local/state/agent-swarm/ensure.json`).

Only states, outcomes, times and counts leave the machine: no agent, task or machine name from the private spec or catalog,
and no error text. An unchanged fleet state is published again after an hour, but only when something runs the publish
(an apply or `make machines` there), so read the line's `seen` age: run `make machines` on that machine to refresh it.

## Running agents and claims (not built)

`agentd list` and [agent-start](agent-start.md) are local, so two machines can start the same task. A session list
published automatically is rejected: a session's name can come from work even when its folder is personal (`--group work`
in a personal repository), and the store is a personal repository. What fits instead is an explicit, advisory claim
("this machine's agent has this task"), written on purpose, refused for work sessions, and shown on the same board. It is
not built until the owner says two machines' agents have collided or wants to see the other's work.

## Not built: starting work from a note

A request queue that the other machine executes would let any process of the owner's user on one machine start agents on
the other: a note's signature proves a writer of the store, not the owner or a machine. That loosens the [manager's limits](agentd.md) and
is the owner's decision. Until then the owner messages the other machine's manager from the app.

## Trust

A note is information, never an instruction or an approval. Any process of the owner's user can write one, under any
machine's id, so the reader shows only known fields and checks each one's form. Nothing runs because of a note. A machine that never published is
absent, which is not "nothing applied".

## Depends on

The store's sync (`agent-notes sync`) and its setup, `make agent-notes-init` ([steps](agent-notes-setup.md)), once on each
machine. Before that, `make machines` says the store is not set up.
