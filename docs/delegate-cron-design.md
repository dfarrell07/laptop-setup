# delegate-cron: design

Status: for the owner's review. It describes the scheduler as built on the branch `agents/delegate-cron` (nothing of it is merged
yet) and the decisions still open. The operator's manual is `docs/delegate-cron.md` on that branch; this file is the why. The
test-strategy section was written by Scheduler QA (Agent Config 5); the rest by the Scheduler session (Agent Config 4).

## 1. The problem and the goals

The agent sessions that do the owner's work run on one subscription account (`claude:personal`, "the anchor"). When it runs out of
quota the sessions stop. Recurring chores (review the day's merges, check release health, look at open PRs) used to run inside
those sessions, so they stopped too, and worse, they spent the anchor's quota before the owner's own work did.

delegate-cron runs those chores on a timer, on whichever other account has spare quota, so that **the anchor is the last account to
run out, not the first**. The goals, in priority order:

1. **Never spend the anchor on scheduled work, and never stall because the anchor is gone.** The scheduler has no account and no
   LLM of its own and names no account. It asks `delegate` for a run and delegate picks.
2. **Safe when nobody is watching.** The owner is sometimes away for a week with no network. A scheduled run is read-only, uses
   only prompts the owner approved with a touch key, and cannot be redirected by anything that is not already the owner's account.
3. **Honest about what it did.** A run that gave no answer is a failure, a missed day is logged as missed, and the state can be read
   without reading code (`status --json`, a watcher).
4. **Boring.** One process per minute, no daemon, no network of its own, state in one JSON file. When it is wrong it should be wrong
   in the direction of doing nothing.

Non-goals: it does not edit anything (every run is read-only); it is not a general job runner (it starts `delegate run` only); it
does not defend against a compromised owner account (see 8).

## 2. Architecture

```text
 systemd user timer / macOS LaunchAgent  (once a minute)
              |
              v
   delegate-cron tick  --- flock state/lock ---> exits 0 if another tick or command holds it
              |
   1. reconcile_launches   adopt runs delegate started that we did not confirm
   2. harvest              copy finished runs' answers to results/, decide ok / failed / no-result / stuck / lost
   3. trust check          signature + generation + prompt hashes; untrusted: log once, start nothing
   4. scan_clock           turn "minutes since the last tick" into one pending occurrence per task
   5. process_clock        start due tasks (overlap, max_runs, backoff, catch-up window)
   6. process_queues       start queued prefetch items, one run each
   7. process_elastic      spare-quota filler runs
   8. prune, save state
```

Components:

- **`delegate-cron.py`** (installed as `~/.local/bin/delegate-cron`): the tick and the operator commands (`validate`, `plan`,
  `sign`, `verify`, `status`, `results`, `run`, `pause`, `resume`, `check`, `token-set`, `token-check`).
- **The catalog** (`catalog.yml`, its signature, `prompts/`): what to run and when. Lives outside the checkout, in the owner's
  config folder. Signed with a touch key (sk-ssh-ed25519) by `delegate-cron sign`; ticks need no key.
- **`delegate`**: the existing tool that picks an account and starts a run. delegate-cron calls it as a subprocess and reads only
  its exit code and a run folder.
- **`delegate-cron-prefetch.py`**: an optional module, loaded only when a task has a `prefetch:` block. It reads public GitHub
  data into a snapshot folder before the run (section 5).
- **`delegate-cron-watch`** (Scheduler QA's patch, not in this branch's first commits): a second timer that reads
  `status --json` and raises findings to the owner's todo list (section 9).
- **The role** (`roles/claude`, chunk `delegate_cron`, off by default): installs the script, wrapper, units, settings and the
  allowed-signers file, and removes them when turned off.

**Why a script run by a timer, not a daemon.** A daemon needs supervision, its own crash story and a place to hold secrets. A tick
that starts, does its few seconds of work, saves state and exits has no memory except the state file, so a crash, a reboot or a
sleeping laptop all look the same: the next tick reads the state and carries on.

**Why it makes no network call itself.** A scheduler that can only run `delegate` and `ssh-keygen` has a small blast radius and a
source file that can be grepped for forbidden words (a test does). GitHub access lives in the prefetch module, which is loaded only
on demand and has its own source tests (hosts allowed, one `subprocess.run`, the token used in one place).

**Why the prompt is passed as a file, not on stdin.** The scheduler writes the checked prompt bytes to a new read-only file under
`state/staged/` and hands delegate its path. The hash check and the file delegate reads are then the same bytes, and the file's
content is also how a run is recognised later (adoption, section 6). The original plan said stdin; the staged file is a deliberate
deviation, reported to the lead.

## 3. Scheduling model

**Tasks.** Each task has a cron expression (five fields, or `@hourly` and friends), a prompt pinned by sha256, a `kind`
(`lookup`, `review`, `audit`: how demanding, which sets the model tier), a `content` class (`open` or `internal`; `personal` is
refused) and a timeout. Catalog limits: at most 60 tasks, `max_runs` 1 to 4 runs at once.

**Occurrences, not events.** A tick does not "fire" anything. It computes which cron minutes fell between the last scan and now and
records the newest as the task's one `pending` occurrence (older ones are logged as superseded). `process_clock` then tries to
start the pending occurrence. If it cannot yet (no free slot, no account with room, backoff), it stays pending and is retried each
tick until `catchup_hours` (default 2) have passed, then it is recorded `missed`.
*Why:* a laptop sleeps. Counting events would either replay a night's worth of runs on waking or lose all of them; one pending
occurrence with a window gives "run it once if it is not too stale".

**Overlap and caps.** A task with a run still going skips its next occurrence (`skipped-overlap`); two copies of one review help
nobody. `max_runs` is a cap on concurrent runs, not a skip: a due task waits for a slot.

**Account selection.** Delegate-cron never says which account. It calls `delegate run --kind K --content C --prompt-file F` and
delegate answers by exit code: 0 started, 3 no allowed account has room (wait, not a failure), 2 or 4 a scheduler or catalog bug
(stop that task), anything else a failure (back off). `content: internal` runs only on work accounts, enforced by delegate, and
a scenario test proves internal work with only personal accounts never starts anywhere.
*Why this shape:* the requirement "the anchor goes last" is delegate's pacing policy, which already knows every account's quota.
Duplicating it in the scheduler would make two policies to keep in step. The scheduler's job is to be a good client: ask once per
tick, treat "no room" as normal, and never pin a target. A test with the anchor blocked proves the scheduler still starts every
due task.

**Elastic mode.** Optional. A tick with no due work asks `delegate pick` whether any account has quota to spare, and if so runs the
next of a rotating set of useful prompts (never taking the last free slot, so a due clock task always finds one). It replaces the
macOS "lapse burner", which burned spare quota with no purpose. Elastic waits 5, 10, 20, then 30 minutes between empty answers.

**Prefetch items.** A task with `prefetch:` fetches its data at its cron fire and turns it into zero or more items; each item gets
its own snapshot and its own run (section 5).

## 4. State and locking

All mutable state is `state/state.json` in the catalog folder's sibling state directory, written atomically on every tick. It holds
per-task `pending`, `last_fired`, `last` (the last outcome), `fails`, `next_try`, `queue` and `stopped`; the list of running runs
and the reservations (`launching`); the accepted catalog `generation`; the scan position `seen`; `recent_walls` (section 7); and a
log-once table.

**Locking.** A tick takes a non-blocking `flock` on `state/lock`. If it is held, the tick exits 0 and the next minute's tick runs.
Operator commands that change state take the same lock and wait up to ten seconds for it.
*Why non-blocking:* a slow tick (a long fetch) must not pile up behind itself, and a skipped minute costs nothing because
occurrences are computed from the clock, not from tick counts.

**Everything read back is re-validated.** Every task id, run folder, staged file, snapshot path and queued item from `state.json`
is checked against what this script writes; an entry that fails is dropped with a count logged. State is the owner's own file, so
this is hygiene against corruption and bugs more than an attack defence. A corrupt file is moved aside as `state.json.bad-<time>`
and the scan restarts from now, so nothing is replayed.

**Reservations: never two runs for one occurrence.** The dangerous moment is between "tell delegate to start" and "know it
started". So the scheduler first saves a reservation (task, staged prompt, its hash and size, the occurrence it serves), then calls
delegate, then promotes the reservation to a running record *and consumes the occurrence or queue entry in that same save*. If the
tick dies anywhere in between, the next tick looks in delegate's runs folder for a run started after the reservation, from the same
working folder, whose `prompt.md` begins with the staged bytes, and adopts it. A reservation with no such run is dropped after five
minutes. The occurrence is consumed together with the promotion because the panel's round 2 found the gap otherwise: a crash after
the confirm save but before the occurrence was consumed made a run that finished quickly start again.

## 5. Prefetch: giving the agent its data

A reviewing agent should not need network or a token. The module fetches public GitHub data into a read-only snapshot folder before
the run; the run's prompt starts with `SNAP: <absolute path>` followed by the pinned prompt bytes.

- **Fetchers:** `git-main-since`, `github-open-prs`, `github-readiness` (one repository each) and four Submariner fetchers
  (`subm-open-prs`, `subm-release-health`, `subm-release-mgmt`, `subm-fbc-addon`) that build the folders the Submariner prompts read:
  per-PR meta, diff (cut at 200 KB), reviews, review threads, checks; branch health; and text-only checkouts.
- **Outcomes:** `nothing-to-do` (no run, no snapshot), `fetch-failed` (back off 5, 10, 20 minutes), `waiting` (rate limit, 15
  minutes). In a Submariner snapshot a failed step is recorded in `manifest.json` under `errors` and the snapshot goes on, so the
  agent can say what it could not see; a rate limit is not recorded, the whole fetch waits.
- **What counts as reviewed:** only a run that ends `ok` advances a review cursor (the head SHA of a PR, the last commit of main).
  A failed or empty run is fetched again, so a bad night does not lose a review.
- **Safety of the fetch:** the token (optional, read-only public-data) goes only to `api.github.com`, in a header, never in a child
  process's argument or environment. Tarballs come from the API's redirect to `codeload.github.com` and are downloaded with no
  token. Extraction takes regular text files only: no links, devices, `..`, `vendor/`, `.git/` or `node_modules/`, caps on file
  size, file count and total size. Git runs with no user config, hooks, prompts or submodules, over https only; the local mirror is
  the one place the file transport is allowed (round-2 finding: it was blocked for the scheduler's own mirror in production).
- **Queue:** fetched items wait for a run slot, at most 20 per task, and are let go after 24 hours with their snapshot. Snapshots are
  pruned after 7 days.

*Why snapshots instead of letting the agent call GitHub:* the run then needs no token and no network, a failure to fetch is a
scheduler outcome the owner can see (not a confused agent), and every run reviews exactly the data that is on disk afterwards.

## 6. Failure handling

| Situation | What happens | Why |
| --- | --- | --- |
| delegate exits 3 (no room) | pending; retried each tick until the window ends, then `missed` | normal when quota is short; not a fault |
| delegate exits 2 or 4 | task `stopped`, logged loudly; `resume` or a changed signed catalog releases it | a retry cannot fix a bug in us |
| other nonzero exit | back off 5, 10, 20 minutes; `fails` counts up | probably transient |
| run finishes with no answer | `no-result`, a failed run, same backoff; files kept | the answer may sit in a file |
| run outlives its timeout plus 10 min | `stuck`, let go, never killed | killing a run we did not start is not ours to do |
| run folder vanishes | `lost`, same backoff | |
| tick dies mid-start | reservation adopted next tick | section 4 |
| catalog untrusted | nothing starts; one log line per 10 minutes | fail closed |
| prefetch fails | `fetch-failed` with backoff; rate limit is `waiting` | |

**The answer check.** A run is `ok` only if its answer passes the task's `expect`: `verdict` (first line starts `VERDICT:`) or
`any` (not empty). Without it a run that said "see the file" would count as a review and advance the cursor. The check is
deliberately shallow: it proves there is an answer, not that it is true. A model that ignores the `SNAP:` line and answers
plausibly would still pass (open decision D2).

**The repeated-failure status gap (found by Scheduler QA).** When `delegate run` exited 1 on every try, `status --json` showed the
task as `last: null`, `pending: true`, `stopped: null`: identical to "waiting for an account with room", while the failure count
sat in `state.json`. Nothing could tell "nothing to do" from "broken" until the window ended as `missed` about two hours later. The
fix exposes per task `fails` (consecutive start failures) and `pending_since` (the due occurrence), and the watcher flags
`fails >= 3` as `failing:ID` within the hour. The general lesson, now a design rule: **every state the scheduler can be stuck in
must be distinguishable in `status --json`**, because the watcher and the owner can only act on what status shows.

## 7. Time and clock edge cases

All cron times are the machine's local time. The scheduler works in whole minutes since the epoch plus the local "wall" time of
each occurrence.

- **Spring forward.** A time that does not exist (02:30 on the change day) fires once, at the first minute after the gap. Tests
  cover the cron maths and a multi-tick run.
- **Fall back.** A fixed wall time that happens twice (01:30 twice) must run once. The scheduler remembers the wall minutes it has
  fired (`recent_walls`, for 6 hours) and skips a repeat. A **wildcard** schedule (`@hourly`, `*/10`) deliberately follows the
  clock instead: the repeated hour is a real hour, so it fires again. Round 2 found the memory was too small: a per-minute task
  fires 60 times in the repeated hour but only 50 were remembered, so the first ten repeated. It now keeps 130, with a test that
  steps through the hour.
- **Clock set back.** Two cases:
  - A **small step** (60 minutes or less, an NTP correction or a battery clock): the scan position is left where it was. Nothing
    is scanned again until the clock passes it, so an `@hourly` task does not run twice for one hour, and an occurrence that had
    not run yet still runs.
  - A **large step** (a wrong clock corrected, a restored image): everything from the future is untrustworthy, so the scan restarts
    from now and any pending occurrence from the future is dropped; it is due again when the real time reaches it.
  The threshold is a judgement (decision D6).
- **Sleep.** After sleeping through fires, the latest missed occurrence runs once if it is within `catchup_hours`; older are
  `MISSED` in the log. A scan covers at most a bounded span, so a month's sleep does not enumerate a month of minutes.
- **The first tick** after a catalog is trusted sets the starting point and replays nothing.
- **A crafted state** with a pending occurrence in the future is dropped on load, so a bad file cannot make every task run at once.

## 8. What the signature does and does not protect

The catalog's signature says which catalog and prompts the owner approved. It does not protect the account from itself: the script,
settings and state are the owner's files, so a fully compromised owner account bypasses it. It exists for the case where a catalog
or prompt is changed by something that cannot also rewrite the installed script (a synced folder, a stray edit, an agent given
only the catalog folder) and to refuse a stale catalog put back (the `generation` rule).

- The signature covers `catalog.yml`; prompts are protected by the sha256 pinned inside it.
- `ssh-keygen` is called by absolute path, only if root-owned and not group- or world-writable.
- Only `DELEGATE_SCHEDULED=1` is passed to delegate of the `DELEGATE_*` knobs, so a variable in the timer's environment cannot widen
  a scheduled run.
- What delegate prints is never logged or stored, only its exit code and a fixed category.
- Runs are read-only: no `--target`, no `--diverse`, nothing that asks for write access.
- The same-user limit is stated, not hidden: another process of the owner could replace the staged file between write and read, or
  reset the generation by deleting state. Closing that needs a different user or a different machine and is out of scope.

## 9. Observability

- `delegate-cron status [--json]`: trust, runs going, each task's last outcome, `fails`, `pending_since`, stopped, elastic.
- `delegate-cron results [ID]`: paths of result folders (per item for prefetch tasks), never their text. Results are kept: the
  newest 20 per task, 60 for elastic.
- `delegate-cron check`: PASS/WARN about this machine (last tick age, token, tools).
- The log, trimmed under 100 KB, holds events, never prompt text. Repeated conditions log once per period (`log_once`), a long sleep
  on a wildcard cron logs one summary line, not one per minute.
- **The watcher** (Scheduler QA, separate timer): reads `status --json` and raises `todo-here` entries for: `failing:ID`, `stopped`,
  `missed`, `starved`, `stale-clock` (no tick for 10 minutes), `untrusted`, `paused`, and clears each when the cause is gone. It
  exists because the scheduler only notices a missing tick when it ticks; something outside it has to notice silence.

## 10. Test strategy and QA findings

Written by Scheduler QA (Agent Config 5). State as of 2026-12-15, on `dffb0620` plus the open fixes the Scheduler lists.

### How it is tested

Three layers, each answering a different question:

1. `scripts/test-delegate-cron.py` and `scripts/test-delegate-cron-prefetch.py` (the builder's suites): does each rule of the
   scheduler hold, one rule at a time, against a fake `delegate` that logs every call.
2. `scripts/test-delegate-cron-scenarios.py` (21 tests, mine): does the real scheduler, driven tick by tick through days of
   simulated time with the first suite's fake `delegate`, behave sensibly as a whole, and does the real `delegate-cron-watch` read
   its real `status --json` correctly? It loads the first suite's `Env` (a temporary HOME, a software signing key, a fake
   `delegate` steered by `cfg.json`); `DC_TEST_FILE` overrides where that file is.
3. `scripts/test-delegate-cron-watch.py` (19 tests, mine): the watcher alone, with a fake `delegate-cron` and `todo-here`: every
   finding, its todo entry and its clearing, a dead scheduler, hostile status values.

Mutation spot-checks (below) check the tests themselves: undo one fix in a scratch copy, run the suite, and a mutant that survives
is a fix nothing guards. The script is `mutate.py` in the Scheduler QA scratchpad (it takes a `git archive` of the branch).

### The 21 scenario tests and why each exists

Week and accounts (2): a week of ticks with 3 tasks starts each fire exactly once and never passes `--target` (the account-safety
invariant, over time, not in one call); every account blocked for two days, then back: the blocked fires end as `missed`, the
later ones start, the watcher says `missed` and then says nothing.

Sleep and clock (7): the machine asleep over a fire starts it once if inside the catch-up window; asleep past the window is
`missed` and the watcher says so; asleep for days runs only the latest fire; a run finished while the machine slept is collected
on wake; a run past its timeout plus 10 minutes is `stuck` and reported; the clock stepped back an hour does not start the same
fire twice; two ticks in one minute start one run.

Watcher against the real status (9): a healthy day is silent before, during and after a run; a task the tool stops (delegate exit
2 or 4) is seen at once and added to `todo-here`; repeated start failures are flagged by the time the window has passed, and
within an hour once `fails` exists; a task waiting for an account is quiet until the window ends, then `missed`; the account
coming back clears the finding; an edited catalog is `untrusted` (a refusing tick still counts as a tick, so no false
`stale-clock`); a tick that never comes is `stale-clock` after 10 minutes; pause shows as `paused` and resume clears it.

Adversarial (3): internal work with only personal accounts never starts anywhere and ends as `missed` (it must never run on a
personal account); a run that never ends never gets a second copy of its task and is reported as `stuck` while other tasks keep
running; an empty catalog and empty state do not break the watcher.

### Findings and status

| # | Finding | Found by | Status |
| --- | --- | --- | --- |
| 1 | `status --json` hid repeated start failures (section 6) | scenario test | fixed: `fails`, `pending_since`, watcher `failing:ID` |
| 2 | `verify_signature` scratch-file `O_EXCL` could be undone, no test failed | mutation check | fixed: new guard test |
| 3 | Production prefetch cannot clone its own local mirror (file transport) | round-2 panel | fixed: `git(local=True)` |
| 4 | A crash after promotion, before the occurrence is consumed, can start a run twice | round-2 panel | fixed: same-save consume |
| 5 | DST fall-back repeats a per-minute task (50 walls kept, 60 repeated) | round-2 panel | fixed: 130 kept, test |
| 6 | A 1-minute backward step replays an `@hourly` run | round-2 panel | decided: steps of 60 min or less do not rescan |
| 7 | A model that ignores `SNAP:` gives a plausible answer that advances the cursor | round-2 panel | open (D2, D3) |
| 8 | No aggregate size bound on a snapshot or the mirror cache | round-2 panel | open (D7) |
| 9 | Burner cleanup ignores a failed `bootout` then removes the plist | round-2 panel | open (D8) |

The repeated-failure gap (finding 1). Symptom: when `delegate run` exits 1 on every try, `delegate-cron status --json` showed the
task as `last: null`, `pending: true`, `stopped: null`, the same as a task waiting for an account with room; the failure count was
in `state.json` only. An operator, or the watcher, could not tell "no account has room" (nothing to do) from "every start fails"
(broken) until the catch-up window ended (about 2 hours, as `missed`) or the watcher's own 3-hour `starved` rule fired. Repro: a
catalog with one task `30 6 * * *`, a fake `delegate` whose `run` exits 1, ticks at 06:30, 06:36 and 06:47 (the backoff steps),
then `delegate-cron status --json`. The scenario test `test_starts_that_keep_failing_are_flagged_within_an_hour` is that repro.
Fix: per task `fails` (consecutive start failures) and `pending_since` (epoch of the due occurrence); the watcher flags `fails >=
3` as `failing:ID` and uses `pending_since` for `starved`.

### Mutations that survived, and test gaps

One of five round-1 fixes survived in my run (the `verify_signature` `O_EXCL`, now guarded). Reading the tests, the panel found
four more that would stay green if the fix were undone:

- KillMode: the test accepts the literal `KillMode=process` anywhere in the rendered text, so a commented-out `#KillMode=process`
  passes. Assert the directive on a line of its own in the `[Service]` section.
- Hash and stage from the same bytes: the TOCTOU test swaps the prompt before `try_task` reads it, so nothing exercises the gap
  between the hash and the staging. A change that re-reads the file when staging stays green.
- Rollout chunk: the test checks tags and defaults only, so a never-true `when:` on the role include passes.
- Burner cleanup: the test runs the extracted cleanup task alone, not the enclosing macOS block, and its `launchctl` stub always succeeds.

Not tested anywhere yet: real systemd and launchd lifetime of the detached workers (KillMode was checked once by hand with a
transient `systemd-run --user` unit: `control-group` killed the worker when the tick exited, `process` did not; repeated starts
under one unit name could not be tried), real `delegate run` account routing, and the live `SNAP:` smoke. The fake `delegate`
cannot show actual account selection; the tests show only that the scheduler never asks for one.

## 11. Known limitations

- **Same-user trust** (section 8): a compromised owner account defeats the signature.
- **No real delegate in the tests.** The fake delegate shows the scheduler never names an account, not that delegate's pick is right.
- **Detached workers** depend on the unit file's `KillMode=process` (Linux) and `AbandonProcessGroup` (macOS); checked by hand once
  and by text tests, not by a real long-lived unit.
- **`SNAP:` compliance is unverified** on real claude, codex and agy (delegate's pacing refused the smoke runs; not worked around).
- **Answer check is shallow** (section 6).
- **No aggregate size bound** on the mirror cache and a snapshot's total beyond per-operation caps.
- **Prefetch depends on GitHub's API and tarball endpoints**; a changed redirect host makes the checkouts fail (recorded, the
  snapshot goes on).
- **A missed day is not replayed** beyond the catch-up window; a week-long absence yields at most the latest run per task.
- **macOS** paths are tested with stubs, not on a Mac in CI for the burner cleanup (`bootout` failure is not handled yet).

## 12. Open decisions

Each lists the options and what choosing changes. The recommendation is the Scheduler's.

**D1. How the run learns it should read the snapshot.** Options: (a) the `SNAP:` first line (current); (b) put the path in the
`--prompt-file` as a pinned prompt variable; (c) stdin as the original plan said. (a) works with any delegate and keeps the pinned
bytes intact after the line; (c) was dropped because the staged file is also the adoption key. Choosing (b) would make the prompt
bytes differ per run and break hash adoption. *Recommend (a).*

**D2. Stopping a model that ignores the snapshot (QA finding 7).** Options: (a) accept the shallow `VERDICT:` check and rely on the
live smoke; (b) require the snapshot's head SHA or a per-run nonce in the verdict line, so an answer that never read the snapshot
fails as `no-result`; (c) both. (b) costs a change to every prompt and to harvest, and makes a failed run refetch (more GitHub and
delegate spend); it buys that the review cursor only advances on evidence. *Recommend (c): smoke first, nonce for the prefetch
tasks only.*

**D3. Live `SNAP:` smoke on real delegate.** Blocked by delegate's pacing (`codex:work` behind pace) and by the rule against
built-in subagents for bulk work. Options: wait for a window and run through `delegate run` (no cost to the anchor); or accept the
risk until the first real run is read by the owner. *Recommend waiting: it is the one untested contract between the scheduler and an
agent.*

**D4. Catch-up window (`catchup_hours`, default 2).** Options: keep 2 (a missed day is dropped, never stacked); raise to 6 to 24 for
a week-long absence. A longer window means a run that was due at 06:30 still starts at noon (data older than the prompt assumes),
but fewer `missed` days when every non-anchor account is out of quota overnight. *Recommend 6 for the review tasks, 2 for the
weekly ones, set per catalog.*

**D5. Wildcard schedules through a fall-back.** Decided: they follow the clock (the repeated hour is a real hour). The alternative,
deduplicating them by wall time, would skip an hour of an `@hourly` task for no benefit. Recorded here so a reviewer who disagrees
can change it in one place (`scan_clock`).

**D6. The small-step threshold (60 minutes).** Options: 10, 60 or 180 minutes. Smaller risks replaying a run after a larger NTP
correction; larger risks sitting idle after a clock that was wrongly set hours ahead and then fixed (nothing scans until real time
catches up, so a task can be late by up to the threshold). *Recommend 60.*

**D7. Aggregate size caps for snapshots and the mirror cache (QA finding 8).** Options: a total cap per snapshot and a
least-recently-used prune of `state/mirrors`; or leave the per-operation caps. Without it, disk use is bounded only by 7-day snapshot
retention and the number of repositories. *Recommend the caps, as a follow-up PR.*

**D8. macOS burner removal when `bootout` fails (QA finding 9).** Options: fail the apply with a clear message (the owner decides);
or leave the plist in place and warn. Removing the plist after a failed `bootout` can leave both the burner and delegate-cron running.
*Recommend fail the apply.*

**D9. A GitHub token for the fetchers.** Options: none (60 requests an hour, the Submariner snapshots would hit it); a fine-grained
read-only public token in `delegate-cron token-set`. The token never leaves `api.github.com`. *Recommend a token.*

**D10. How this lands.** Options: one PR (script, prefetch, Submariner fetchers, watcher, role, docs); or four (core; prefetch;
Submariner; watcher). One PR is simpler to test as a whole; four are easier for the owner to review and revert. The panel has so far
reviewed the core and prefetch. *Recommend core first, then prefetch with Submariner, then the watcher.*

**D11. Turning it on.** The chunk is off by default and the first signed catalog needs the owner's touch. Options: sign a minimal
catalog (one low-cost task) first and watch a few days; or sign the full Submariner set at once. *Recommend minimal first.*
