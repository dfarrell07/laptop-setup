# The agent fleet: who does what

One page on how the pieces built for agents fit together. Decided 2026-12-16 (Agent Config lead, for the owner's overnight goal);
each tool's own doc has the detail.

| Piece | Owns | Never does |
| --- | --- | --- |
| delegate (claude-skills) | which account and model every non-interactive model run uses, from live quota | start anything on a timer |
| [delegate-cron](delegate-cron.md) (scheduler) | timer-driven headless work: tasks in the owner-signed `catalog.yml`, each one a `delegate run` | pick an account, run a long-lived session |
| [agent-swarm](agent-swarm.md) | the owner-signed spec of each machine's standing agents (`swarm.yml`, own `swarm.sig`) | start or stop anything (read-only: validate, plan, sign, verify, apply to a snapshot) |
| [agentd](agentd.md) (the manager, renamed from agent-manager) | making the machine match the verified swarm snapshot: start an agent that is missing, restart one before compaction ([marker](agent-config.md)), report drift | stop a running session, or start one the snapshot does not list |
| [agent-start](agent-start.md) | the one launcher: pair, folder, posture, name | decide what should run |
| [agent-notes](agent-notes.md) | the shared encrypted store: handoffs (area `handoff`), review lists, the per-machine apply board (`make machines`) | hold secrets other than its own keys |
| todo-here / `make owner-todo` | the owner's list of steps that need his sudo or a YubiKey touch | do the step |

## The calls

1. **Scheduled work is a catalog task; a standing agent is a swarm entry.** The default set of agents (roughly what runs now) is
   the swarm spec per machine: name, pair, folder, prompt file, no schedule. Periodic duties of those agents (usage figure
   refresh, QA sweeps, peer checks) are delegate-cron tasks, so the scheduler drives agent activity and delegate picks the account.
2. **The spec is private.** It names real projects, so it lives in `~/.config/laptop-setup/swarm/` (and its history in the notes
   store), never in this public repository; the repository carries the tools and the example.
3. **agentd is the only reconciler.** It reads `agent-swarm status --json` and the applied snapshot, and starts only what is
   listed and missing. A missing or unverified snapshot means it starts nothing and says so; it does not fall back to a file
   the owner has not signed. The reconciler is `agent-swarm ensure`, called from `agentd upkeep` and `agentd fleet`; it acts only
   on entries marked `keepalive: true` (spec version stays 1), clears the record of a swarm-started session whose process is already gone but never stops a live
   one, and is off until
   `agent_swarm_ensure_enabled` is set; its first run is `--plan` only.
4. **Restart, not compaction.** A long-lived agent restarts clean from its handoff (local file authoritative, mirrored to the notes
   store); agentd is the executor, using the restart marker contract.
5. **One signing command per machine.** Catalog and swarm spec are two files with two signatures; the owner signs both in one
   script (two touches). Nothing runs from an unsigned file.
6. **Until a catalog verifies, the old spender stays.** The macOS lapse burner is removed only when `delegate-cron verify` exits 0.
7. **Standing agents never run bypass.** The swarm accepts mode `auto` only. Letting a standing agent skip permission checks would
   loosen agent limits, which is the owner's decision, not a spec option.

## Validation (what "working" means)

- `delegate-cron status`: a task fired and its run finished, on each machine.
- `agent-swarm status`: the applied snapshot's signature verifies; `agentd` lists every spec agent running (or says why not).
- A handoff written by an agent is read by its restarted successor (the read check in
  [agent-config.md](agent-config.md)); `make machines` shows the same commit applied on every machine.
