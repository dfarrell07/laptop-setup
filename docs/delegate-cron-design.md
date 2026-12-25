# delegate-cron: why it is built this way

What it does, its settings, catalog, outcomes and limits are in [delegate-cron.md](delegate-cron.md). This page keeps only the reasons
behind the choices, and what reversing one would cost, for someone about to change it.

## Goals, in order

1. **Scheduled work never competes with the owner's agent sessions.** Those run on one subscription account and stop when it runs out.
   Recurring reviews used to run inside them and spent that account first. The scheduler has no LLM session and names no account of its
   own: it asks `delegate`, whose pacing keeps that account for last.
2. **Safe when nobody is watching.** The owner can be away for a week with no network. A run is confined and read-only, and uses only
   prompts the owner approved with a touch key.
3. **Honest about what it did.** A run with no answer is a failure, and a skipped run still runs once when the machine is back.
4. **Boring.** One short process a minute, state in one JSON file. When it is wrong, it is wrong in the direction of doing nothing.

Not goals: editing anything, running any job other than `delegate run`, and defending against a compromised owner account.

## Choices

**A timer, not a daemon.** A daemon needs supervision and its own crash story. A tick that works for a few seconds, saves state and
exits has no memory but the state file, so a crash, a reboot and a sleeping laptop all look the same to the next tick.

**A tick never waits for the lock.** A slow tick (a long fetch) must not pile up behind itself, and a skipped minute costs nothing,
since occurrences are computed from the clock and not by counting ticks.

**One pending occurrence per task, with no time limit (the owner's decision).** The laptop sleeps or is offline for many hours at a
time. Replaying every missed fire would start a night's worth of runs on waking, and a catch-up window (2 hours was built first, 6 to 24
considered) dropped the very runs wanted after a long absence. The cost: a run may start days after its slot. It then reviews the data
of that moment, since the prefetch happens at start time.

**Account choice stays in delegate.** It already knows every account's quota, and a second policy in the scheduler would have to be kept
in step with it. The scheduler asks once per tick and treats "no room" as normal. The one `--target` it passes is the account
`delegate pick` just named for a filler run, so that the run cannot fall back to the account kept for last.

**The prompt is a staged file, not stdin.** The bytes that were hashed are the bytes delegate reads, and the same bytes at the start of
a run's `prompt.md` are how a run is recognised after a crash (next point).

**A reservation before every start.** The dangerous moment is between telling delegate to start and knowing that it did. So the
reservation is saved first, and the occurrence is consumed in the same save that turns the reservation into a running record. Consuming
it in a later save is a bug that was found in review: a crash in between started the run twice.

**GitHub data is a snapshot made before the run.** The run then needs no token and no network, a failed fetch is an outcome the owner can
see instead of a confused agent, and what was reviewed stays on disk. All fetching is in the prefetch module, loaded only for a task
that needs it, so the scheduler itself has no network code and a test can check that.

**`SNAP:` lines in front of the prompt, with a token the answer must repeat.** A path as a prompt variable would change the pinned bytes
for every run. The `VERDICT:` check alone would let a model that ignored the snapshot answer plausibly and advance the review cursor.
The token costs a refetch when a model skips it, and proves only that the header was read, not the files.

**The answer check is shallow on purpose.** It shows that there is an answer, not that it is true.

**A run past its limit is let go, never killed.** The scheduler did not start that process, delegate did.

**Every state it can be stuck in must show in `status --json`.** The watcher and the owner can act only on what status shows. Repeated
start failures once looked the same as waiting for an account with room; `fails` and `pending_since` exist for that. The watcher is a
separate timer because a scheduler cannot report its own missing ticks.

## Clock edge cases

Cron times are local time. Two rules are judgements, both in `scan_clock`:

- **When autumn repeats an hour**, a fixed time (`30 1 * * *`) runs once, but a wildcard schedule (`@hourly`, `*/10`) follows the clock
  and runs again, because the repeated hour is a real hour. The scheduler remembers the last 130 wall-clock minutes a task fired; fewer
  than 60 would repeat part of a task that fires every minute of one fixed hour.
- **When the clock is set back by 60 minutes or less** (an NTP correction) the scan stays where it was, so nothing runs twice. By more,
  the later times were wrong: the scan restarts from now and a pending occurrence from that future is dropped. A smaller threshold risks
  replaying runs after a larger correction, a larger one makes a task late by up to the threshold.

## What the tests cannot show

The suites use a fake `delegate`. They show that the scheduler never chooses an account by itself, not that delegate's choice is right.
That the detached workers outlive the tick is checked against the rendered unit files, and was checked by hand once on Linux. On
2026-12-15 a real run through a transient systemd unit read its snapshot and returned the token on codex, and the same staged prompt
passed on claude and agy (agy is no longer used, since it cannot be confined).
