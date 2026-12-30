# delegate-cron: design

Status: for the owner's review. It was written on 2026-12-15 about the scheduler on the branch `agents/delegate-cron`; that has
since been merged to main, and the "Changes since this was written" list below says where main now differs. The operator's manual
is `docs/delegate-cron.md`; this file is the why. The test-strategy section was written by Scheduler QA (Agent Config 5); the rest
by the Scheduler session (Agent Config 4).

**Changes since this was written** (checked against main on 2026-12-25; the sections below carry the matching corrections):

- Content classes: a task's `content` may be `open`, `internal` or `personal` (section 3); `personal` with `web: true` needs a `guard`.
  Delegate's data-group classes decide which account may take each (see `docs/agent-swarm.md`, content classes).
- Every run is confined (`--confine`, web off unless the task says so) and reads only what the catalog grants. A task that names a
  `CHECKOUT` gets a copy of that repository's `origin/main` made from a fresh GitHub fetch, bound to the folder's remote identity
  and classified by agent-start's folder classifier; a folder with a non-GitHub origin, or no fetch (offline), fails closed (the start
  is tried again). Because that classifier calls the owner's own checkouts personal, the stager renders a task that names a checkout
  as `content: personal` (the content-class fix, merged 2026-12-25; the elastic pool is staged personal too), not `open`. A catalog
  staged before that fix still says `open` for those tasks and is refused at start, so restage after pulling. See
  `docs/delegate-cron.md`, "What a run can read".
- Delegate reads `DELEGATE_SCHEDULED` now, and delegate-cron starts nothing from a delegate that lacks its usage line (section 8).
- New commands: `check` (health lines, including the checkout and classifier questions), `accepted` (read-only JSON of the accepted
  generation and digest), `hashes`, `runtimes`. New fetchers: `evpn-open-prs`, `jira-issues`.
- Signing goes through `make fleet-sign`, which compares the staged catalog and swarm spec with the repository's render and signs
  both with two touches (catalog, then spec); `make fleet-sign-preview` shows the hashes first without a key. Swarm content
  classes and `launch_title` belong to agent-swarm, not to this scheduler.
- The review prompts write `cursor.txt` and `findings.md`; the scheduler copies the findings into the results and records each run's
  seconds against its limit (`runtimes.tsv`).

## 1. The problem and the goals

The agent sessions that do the owner's work run on one subscription account (`claude:personal`, "the anchor"). When it runs out of
quota the sessions stop. Recurring chores (review the day's merges, check release health, look at open PRs) used to run inside
those sessions, so they stopped too, and worse, they spent the anchor's quota before the owner's own work did.

delegate-cron runs those chores on a timer, on whichever other account has spare quota, so that **the anchor is the last account to
run out, not the first**. The goals, in priority order:

1. **Never spend the anchor on scheduled work, and never stall because the anchor is gone.** The scheduler has no account and no
   LLM of its own and names no account. It asks `delegate` for a run and delegate picks.
2. **Safe when nobody is watching.** The machine may be offline for a week. A scheduled run is read-only, uses
   only prompts the owner approved with a touch key, and cannot be redirected by anything that is not already the owner's account.
3. **Honest about what it did.** A run that gave no answer is a failure, a skipped run still runs once when the machine is back,
   and the state can be read without reading code (`status --json`, a watcher).
4. **Boring.** One process per minute, no daemon, no network of its own, state in one JSON file. When it is wrong it should be wrong
   in the direction of doing nothing.

Non-goals: it does not edit anything (a run changes nothing of the owner's work: it writes only its own run folder and kept
artifacts); it is not a general job runner (it starts `delegate run` only); it does not defend against a compromised owner
account (see 8).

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
   5. process_clock        start due tasks (overlap, max_runs, backoff)
   6. process_queues       start queued prefetch items, one run each
   7. process_elastic      spare-quota filler runs
   8. prune, save state
```

Components:

- **`delegate-cron.py`** (installed as `~/.local/bin/delegate-cron`): the tick and the operator commands (`validate`, `plan`,
  `sign`, `verify`, `status`, `results`, `run`, `pause`, `resume`, `check`, `hashes`, `runtimes`, `accepted`, `token-set`,
  `token-check`).
- **The catalog** (`catalog.yml`, its signature, `prompts/`): what to run and when. Lives outside the checkout, in the owner's
  config folder. Signed with a touch key (sk-ssh-ed25519); ticks need no key. The owner signs through `make fleet-sign`
  (two touches: this catalog, then the swarm spec), not by calling `delegate-cron sign` alone.
- **`delegate`**: the existing tool that picks an account and starts a run. delegate-cron calls it as a subprocess and reads only
  its exit code and a run folder.
- **`delegate-cron-prefetch.py`**: an optional module, loaded only when a task has a `prefetch:` block. It reads public GitHub
  data into a snapshot folder before the run (section 5).
- **`delegate-cron-watch`** (Scheduler QA's patch, now on main): a second timer that reads
  `status --json` and raises findings to the owner's todo list (section 9).
- **The role** (`roles/claude`, chunk `delegate_cron`, off by default): installs the script, wrapper, units, settings and the
  allowed-signers file, and removes them when turned off.

**Why a script run by a timer, not a daemon.** A daemon needs supervision, its own crash story and a place to hold secrets. A tick
that starts, does its few seconds of work, saves state and exits has no memory except the state file, so a crash, a reboot or a
sleeping laptop all look the same: the next tick reads the state and carries on.

**Why it makes no network call itself.** A scheduler that can only run `delegate` and `ssh-keygen` (and, for a task that names a
checkout, agent-start's folder classifier) has a small blast radius and a source file that can be grepped for forbidden words (a
test does). GitHub access, the checkout fetch included, lives in the prefetch module, which is loaded only on demand and has its
own source tests (hosts allowed, one `subprocess.run`, the token used in one place).

**Why the prompt is passed as a file, not on stdin.** The scheduler writes the checked prompt bytes to a new read-only file under
`state/staged/` and hands delegate its path. The hash check and the file delegate reads are then the same bytes, and the file's
content is also how a run is recognised later (adoption, section 6). The original plan said stdin; the staged file is a deliberate
deviation, reported to the lead.

## 3. Scheduling model

**Tasks.** Each task has a cron expression (five fields, or `@hourly` and friends), a prompt pinned by sha256, a `kind`
(`lookup`, `review`, `audit`: how demanding, which sets the model tier), a `content` class (`open`, `internal` or `personal`;
`personal` with `web: true` needs a `guard`), a timeout, and optionally `web`, `guard` and `expect`. Catalog limits: at most 60
tasks, `max_runs` 1 to 4 runs at once.

**Occurrences, not events.** A tick does not "fire" anything. It computes which cron minutes fell between the last scan and now and
records the newest as the task's one `pending` occurrence (older ones are logged as superseded). `process_clock` then tries to
start the pending occurrence. If it cannot yet (no free slot, no account with room, backoff), it stays pending and is retried each
tick, with no time limit, until it starts or a newer occurrence of the same task replaces it.
*Why:* the laptop is usually asleep or offline for many hours at a time. Counting events would replay a night's worth of runs on
waking; a time limit would drop the very runs the owner wanted after a long absence. One pending occurrence per task gives "run it
once when the machine is back, however long it has been, never a backlog".

**Overlap and caps.** A task with a run still going skips its next occurrence (`skipped-overlap`); two copies of one review help
nobody. `max_runs` is a cap on concurrent runs, not a skip: a due task waits for a slot.

**Account selection.** Delegate-cron never says which account for a clock task. It calls `delegate run --kind K --content C
--prompt-file F --confine` (plus `--web off`, `--guard` and `--allow-read`/`--allow-write` folders as the task needs) and
delegate answers by exit code: 0 started, 3 no allowed account has room (wait, not a failure), 2 or 4 a scheduler or catalog bug
(stop that task), anything else a failure (back off). `content: internal` runs only on work accounts, enforced by delegate, and
a scenario test proves internal work with only personal accounts never starts anywhere.
*Why this shape:* the requirement "the anchor goes last" is delegate's pacing policy, which already knows every account's quota.
Duplicating it in the scheduler would make two policies to keep in step. The scheduler's job is to be a good client: ask once per
tick, treat "no room" as normal, and never pin a target for a clock task (a filler run names exactly the account `delegate
pick` chose, so it cannot fall back to the account kept for last). A test with the anchor blocked proves the scheduler still starts every
due task.

**Elastic mode.** Optional. A tick with no due work asks `delegate pick` whether any account has quota to spare, and if so runs the
next of a rotating set of useful prompts (never taking the last free slot, so a due clock task always finds one). It is meant to
replace the macOS "lapse burner", which burned spare quota with no purpose; the role stops the burner only once `delegate-cron
verify` exits 0 (a signed, current catalog), so a lapsing account is never left with neither.
Elastic waits 5, 10, 20, then 30 minutes between empty answers.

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

- **Fetchers:** four Submariner fetchers
  (`subm-open-prs`, `subm-release-health`, `subm-release-mgmt`, `subm-fbc-addon`) that build the folders the Submariner prompts read:
  per-PR meta, diff (cut at 200 KB), reviews, review threads, checks; branch health; and text-only checkouts, `evpn-open-prs` in
  the same layout, and `jira-issues` (Jira text through `acli`, `content: internal` only, not public GitHub data).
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
  A `CHECKOUT` copy for a task is made only from a fresh fetch of `main` from the GitHub repository the folder's origin names now
  (no token, no credential helper, 20 seconds); the folder's class comes from agent-start's classifier and must fit the task's
  `content` (docs/delegate-cron.md, "What a run can read").
- **Queue:** fetched items wait for a run slot, at most 20 per task, and are let go after 24 hours with their snapshot. Snapshots are
  pruned after 7 days.

*Why snapshots instead of letting the agent call GitHub:* the run then needs no token and no network, a failure to fetch is a
scheduler outcome the owner can see (not a confused agent), and every run reviews exactly the data that is on disk afterwards.

## 6. Failure handling

| Situation | What happens | Why |
| --- | --- | --- |
| delegate exits 3 (no room) | pending until it starts (a newer one replaces it) | normal when quota is short; not a fault |
| delegate exits 2 or 4 | task `stopped`, logged loudly; `resume` or a changed signed catalog releases it | a retry cannot fix a bug in us |
| other nonzero exit | back off 5, 10, 20 minutes; `fails` counts up | probably transient |
| run finishes with no answer | `no-result`, a failed run, same backoff; files kept | the answer may sit in a file |
| run outlives its timeout plus 10 min | `stuck`, let go, never killed | killing a run we did not start is not ours to do |
| run folder vanishes | `lost`, same backoff | |
| tick dies mid-start | reservation adopted next tick | section 4 |
| start never confirmed, no run folder after 5 min | `lost`, tried again | a start must not vanish without a trace |
| fetched item waits 24 h for a run | `expired`, snapshot dropped; the next fetch makes it again | status must show work that was let go |
| catalog untrusted | nothing starts; one log line per 10 minutes | fail closed |
| prefetch fails | `fetch-failed` with backoff; rate limit is `waiting` | |

**The answer check.** A run is `ok` only if its answer passes the task's `expect`: `verdict` (first line starts `VERDICT:`) or
`any` (not empty). Without it a run that said "see the file" would count as a review and advance the cursor. The check is
deliberately shallow: it proves there is an answer, not that it is true. A model that ignores the `SNAP:` line and answers
plausibly would still pass (open decision D2).

**The repeated-failure status gap (found by Scheduler QA).** When `delegate run` exited 1 on every try, `status --json` showed the
task as `last: null`, `pending: true`, `stopped: null`: identical to "waiting for an account with room", while the failure count
sat in `state.json`. Nothing could tell "nothing to do" from "broken" until the account came back, which can be days. The
fix exposes per task `fails` (consecutive start failures) and `pending_since` (the due occurrence), and the watcher flags
`fails >= 3` as `failing:ID` within the hour. The general lesson, now a design rule: **every state the scheduler can be stuck in
must be distinguishable in `status --json`**, because the watcher and the owner can only act on what status shows.

## 7. Time and clock edge cases

All cron times are the machine's local time. The scheduler works in whole minutes since the epoch plus the local "wall" time of
each occurrence.

- **Spring forward.** A time that does not exist (02:30 on the change day) fires once, at the first minute after the gap. Tests
  cover the cron maths and a multi-tick run.
- **Fall back.** A fixed wall time that happens twice (01:30 twice) must run once. The scheduler remembers the wall minutes it has
  fired (`recent_walls`, for 26 hours) and skips a repeat. A **wildcard** schedule (`@hourly`, `*/10`) deliberately follows the
  clock instead: the repeated hour is a real hour, so it fires again. Round 2 found the memory was too small: a per-minute task
  fires 60 times in the repeated hour but only 50 were remembered, so the first ten repeated. It now keeps 130, with a test that
  steps through the hour.
- **Another time zone.** The wall clock at the last scan is kept (`seen_wall`). When the machine is carried east, the wall minutes
  the change skipped are handled like a spring forward: a task due in them runs once, at once. Carried west, a fixed wall time
  that comes again is a repeat, as in a fall-back, and does not run a second time.
- **Clock set back.** Two cases:
  - A **small step** (60 minutes or less, an NTP correction or a battery clock): the scan position is left where it was. Nothing
    is scanned again until the clock passes it, so an `@hourly` task does not run twice for one hour, and an occurrence that had
    not run yet still runs.
  - A **large step** (a wrong clock corrected, a restored image): everything from the future is untrustworthy, so the scan restarts
    from now and any pending occurrence from the future is dropped; it is due again when the real time reaches it.
  The threshold is a judgement (decision D6).
- **Sleep and long absences.** After sleeping or being off through any number of fires, each task runs once for its latest missed
  occurrence, however long ago (a week-long absence still runs the weekly task once). Older ones are only counted in one log line.
  The scan walks the last 48 hours minute by minute and finds anything older with one calendar lookup per task, so a month's sleep
  does not enumerate a month of minutes (decision D4).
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
  a scheduled run. Delegate reads it and refuses another person's account for the call. An older delegate ignores it, so before
  every start and every elastic `pick` delegate-cron checks that `delegate run --help` (or `pick --help`) prints the
  `DELEGATE_SCHEDULED=1:` usage line, and starts nothing without it (the task counts a failure and backs off). `check` fails on the
  same condition.
- What delegate prints is never logged or stored, only its exit code and a fixed category.
- Runs are confined (`--confine`) and read-only for the owner's work: no `--diverse`, no `--target` on a clock task, and the only
  folders a run may write are its own run folder and its kept artifacts (`--allow-write`). A checkout is a copy of `origin/main`,
  never the owner's folder.
- The same-user limit is stated, not hidden: another process of the owner could replace the staged file between write and read, or
  reset the generation by deleting state. Closing that needs a different user or a different machine and is out of scope.

## 9. Observability

- `delegate-cron status [--json]`: trust, runs going, each task's last outcome, `fails`, `pending_since`, stopped, elastic.
- `delegate-cron results [ID]`: paths of result folders (per item for prefetch tasks), never their text. Results are kept: the
  newest 20 per task, 60 for elastic.
- `delegate-cron check`: PASS/WARN/FAIL lines about this machine (last tick age, token, tools, delegate's flags, the folder class
  of each named checkout); exit 1 only on a FAIL.
- The log, trimmed under 100 KB, holds events, never prompt text. Repeated conditions log once per period (`log_once`), a long sleep
  on a wildcard cron logs one summary line, not one per minute.
- **The watcher** (Scheduler QA, separate timer): reads `status --json` and raises `todo-here` entries for: `failing:ID`, `stopped:ID`,
  `failed:ID`, `starved:ID`, `stale-clock` (no tick for 10 minutes), `untrusted`, `unavailable`, `paused`, `elastic-off`, and
  clears each when the cause is gone (there is no `missed`: a late task runs once, D4). It
  exists because the scheduler only notices a missing tick when it ticks; something outside it has to notice silence.

## 10. Test strategy and QA findings

Written by Scheduler QA (Agent Config 5). State as of 2026-12-15, on `dffb0620` plus the open fixes the Scheduler lists.

### How it is tested

Three layers, each answering a different question:

1. `scripts/test-delegate-cron.py` and `scripts/test-delegate-cron-prefetch.py` (the builder's suites): does each rule of the scheduler
   hold, one rule at a time, against a fake `delegate` that logs every call.
2. `scripts/test-delegate-cron-scenarios.py` (24 tests, mine): does the real scheduler, driven tick by tick through days of simulated
   time with the first suite's fake `delegate`, behave sensibly as a whole, and does the real `delegate-cron-watch` read its real
   `status --json` correctly? It loads the first suite's `Env` (a temporary HOME, a software signing key, a fake `delegate` steered by
   `cfg.json`); `DC_TEST_FILE` overrides where that file is.
3. `scripts/test-delegate-cron-watch.py` (70 tests on 2026-12-25; 45 when this was written, mine): the watcher alone, with a fake
   `delegate-cron` and `todo-here`: every finding, its todo entry and its clearing, a dead scheduler, hostile status values.

Mutation spot-checks (below) check the tests themselves: undo one fix in a scratch copy, run the suite, and a mutant that survives is a
fix nothing guards.

### The scenario tests and why each exists (rule: a task that fell due while the machine was off runs once when it is back, however late)

Week and accounts (2): a week of ticks with 3 tasks starts each fire exactly once and never passes `--target` (the account-safety
invariant, over time, not in one call); every account blocked for two days, then back: the blocked fires stay pending, run once between
them when an account has room, then the next day's own fire runs, and the watcher never says `missed` and ends silent.

Sleep and clock (7): the machine asleep over a fire starts it once when it is back, whether 1 or 3.5 hours late; asleep for days runs
the task once, not once per fire; a run finished while the machine slept is collected on wake; a run past its timeout plus 10 minutes is
`stuck` and reported; the clock stepped back an hour does not start the same fire twice; two ticks in one minute start one run.

Watcher against the real status (9): a healthy day is silent before, during and after a run; a task the tool stops (delegate exit 2 or
4) is seen at once and added to `todo-here`; repeated start failures are flagged the same morning, and within an hour once `fails`
exists; a task waiting for an account is quiet for hours and starts the moment one has room; a weekly task that waits a day becomes
`starved` at 24 h and not before (`pending_since`); an edited catalog is `untrusted` (a refusing tick still counts as a tick, so no
false `stale-clock`); a tick that never comes is `stale-clock` after 10 minutes; pause shows as `paused` and resume clears it.

Adversarial (3): internal work with only personal accounts stays pending and never starts anywhere (it must never run on a personal
account), with no finding before 24 h; a run that never ends never gets a second copy of its task and is reported as `stuck` while other
tasks keep running; an empty catalog and empty state do not break the watcher.

### Findings and status

- **Finding 1**: `status --json` hid repeated start failures (below) (found by: scenario test, my probe). Status: fixed: `fails`
  and `pending_since` per task; the watcher adds `failing:ID`
- **Finding 2**: `verify_signature` scratch-file `O_EXCL` could be undone with no test failing (found by: mutation check). Status:
  fixed: `test_verify_writes_its_scratch_files_only_as_new_files_...`
- **Finding 3**: Production prefetch cannot clone its own local mirror (`transport 'file' not allowed`) (found by: round-2 panel,
  checked by me). Status: fixed: `git(local=True)` for the local mirror only
- **Finding 4**: A crash after promotion, before the occurrence is consumed, can start a run twice (found by: round-2 panel).
  Status: fixed: consumption in the same save, with a crash test
- **Finding 5**: DST fall-back repeats a per-minute task (50 remembered wall minutes, 60 repeated) (found by: round-2 panel).
  Status: fixed: 130 kept, per-minute fall-back test
- **Finding 6**: A 1-minute backward step replays an `@hourly` run (found by: round-2 panel (the other reviewer called it by
  design)). Status: decided: steps back of 60 minutes or less do not restart the scan
- **Finding 7**: A model that ignores the `SNAP:` line gives a plausible answer that advances the review cursor (found by: round-2
  panel). Status: fixed: a per-run `[snap TOKEN]` check (D2); the live smoke through `delegate run` passed (D3)
- **Finding 8**: No aggregate size bound on a snapshot or the mirror cache (found by: round-2 panel). Status: fixed: 4 GB total
  for snapshots and 6 GB for mirrors (D7)
- **Finding 9**: Burner cleanup ignores a failed `bootout` then removes the plist (found by: round-2 panel). Status: fixed: the
  apply stops when the agent is still loaded (D8)

The repeated-failure gap (finding 1). Symptom: when `delegate run` exits 1 on every try, `delegate-cron status --json` showed the task
as `last: null`, `pending: true`, `stopped: null`, the same as a task waiting for an account with room; the failure count was in
`state.json` only. An operator, or the watcher, could not tell "no account has room" (nothing to do) from "every start fails" (broken)
for hours, until the watcher's own `starved` rule fired (3 hours then, 24 hours now that a late task runs once whenever the machine is
back). Repro: a catalog with one task `30 6 * * *`, a fake `delegate` whose `run` exits 1, ticks at 06:30, 06:36 and 06:47 (the backoff
steps), then `delegate-cron status --json`. The scenario test `test_starts_that_keep_failing_are_flagged_within_an_hour` is that repro.
Fix: per task `fails` (consecutive start failures) and `pending_since` (epoch of the due occurrence); the watcher flags `fails >= 3` as
`failing:ID` and uses `pending_since` for `starved`.

### Mutations that survived, and test gaps

One of five round-1 fixes survived in my run (the `verify_signature` `O_EXCL`, now guarded). Reading the tests, the panel found four
more that would stay green if the fix were undone:

- KillMode: the test accepts the literal `KillMode=process` anywhere in the rendered text, so a commented-out `#KillMode=process`
  passes. Assert the directive on a line of its own in the `[Service]` section.
- Hash and stage from the same bytes: the TOCTOU test swaps the prompt before `try_task` reads it, so nothing exercises the gap between
  the hash and the staging. A change that re-reads the file when staging stays green.
- Rollout chunk: the test checks tags and defaults only, so a never-true `when:` on the role include passes.
- Burner cleanup: the test runs the extracted cleanup task alone, not the enclosing macOS block, and its `launchctl` stub always succeeds.

Not tested anywhere yet: real systemd and launchd lifetime of the detached workers (KillMode was checked once by hand with a transient
`systemd-run --user` unit: `control-group` killed the worker when the tick exited, `process` did not; repeated starts under one unit
name could not be tried) and real `delegate run` account routing. The fake `delegate` cannot show actual account selection; the
tests show only that the scheduler never asks for one. The live `SNAP:` smoke was run by hand (D3).

## 11. Known limitations

- **Same-user trust** (section 8): a compromised owner account defeats the signature.
- **No real delegate in the tests.** The fake delegate shows the scheduler never names an account, not that delegate's pick is right.
- **Detached workers** depend on the unit file's `KillMode=process` (Linux) and `AbandonProcessGroup` (macOS); checked by hand once
  and by text tests, not by a real long-lived unit.
- **`SNAP:` compliance was checked once each** on codex, claude and agy (D3; agy no longer runs confined tasks), not proven for
  every model; an answer that ignores the header ends `no-result` and the item is fetched again.
- **Answer check is shallow** (section 6).
- **Size bounds** are soft: snapshots 4 GB, mirrors 6 GB and checkout copies 2 GB, measured every 30 minutes (D7), not at every write.
- **Prefetch depends on GitHub's API and tarball endpoints**; a changed redirect host makes a snapshot's checkouts fail (recorded,
  the snapshot goes on). A task's own `CHECKOUT` copy depends on a fresh fetch of `main` from github.com over https: an origin that
  is not GitHub, or no network, gives no copy and the start fails closed and is tried again (it is never served from an old ref).
- **Missed occurrences are not replayed one by one**: a week-long absence yields one run per task (the latest due), by design (D4).
- **A late run reviews today's data, not the data of the day it was due**: prefetch fetches at start time.
- **macOS** paths are tested with stubs, not on a Mac in CI for the burner cleanup (a `bootout` failure now stops the apply, D8).

## 12. Decisions

Decided on 2026-12-15 (the Scheduler session, with the owner's change to D4). Each keeps the options and what they change, so a
reviewer who disagrees can see what reversing one costs. Two need the owner and are marked **OWNER**.

### Decided

**D1. How the run learns it should read the snapshot: the `SNAP:` first line.** Options: (a) that line; (b) the path as a pinned
prompt variable; (c) stdin. (a) works with any delegate and leaves the pinned bytes intact after the line; (c) was dropped because
the staged file is also the adoption key; (b) would make the prompt bytes differ per run and break hash adoption.

**D2. A model that ignores the snapshot (QA finding 7): smoke test plus a snapshot token, for prefetch tasks.** Options: (a) accept
the shallow `VERDICT:` check; (b) require a per-snapshot token in the answer's first line, so an answer that never saw the header
fails as `no-result` and the item is fetched again; (c) both. Chosen (c). The scheduler writes the token into the snapshot and the
`SNAP:` header and tells the model to put it on the first line; harvest checks for it. It costs a refetch when a model skips the
header, and buys that a review cursor only advances for an answer that at least read the header. It cannot prove the model read the
files; that stays the live smoke's job (D3).

**D3. Live `SNAP:` smoke on real delegate: done 2026-12-15, passed.** It is the one contract between the scheduler and a real
agent that no test covers. A scratch catalog, run from a transient systemd unit with `KillMode=process` and the service's `PATH`,
fetched this repository with `git-main-since` and started a real run on codex: the worker outlived the unit, and the answer
carried the `[snap TOKEN]` line with the right head commit, subject and counts. The same staged prompt run on claude and agy
passed too (agy is historical: a confined run no longer picks an agy account, so it is not rechecked). The first catalog is
still minimal (D11).

**D4. No catch-up window (owner's decision).** Options considered: keep 2 hours; widen to 6 to 24; none. The laptop is asleep or
offline for many hours at a time, so any limit drops runs the owner wanted. Chosen: no limit. A task whose cron fell due while the
machine was off runs once when it is back, however long that is; several missed times of one task are one run, never a backlog.
`catchup_hours` is removed from the catalog (a catalog that still has it is rejected as an unknown setting). What it changes: a run
may start many hours or days after its slot and then reviews the data of that moment (prefetch fetches at start time, so it is
current, not stale); the `missed` outcome no longer exists, and "waiting for an account" lasts until an account has room or a newer
occurrence replaces the old one; `status` shows `pending_since` so a long wait is visible.

**D5. Wildcard schedules through a fall-back follow the clock.** The alternative, deduplicating by wall time, would skip an hour of
an `@hourly` task for no benefit. One place to change: `scan_clock`.

**D6. Small clock steps back: 60 minutes or less leave the scan where it was.** Options: 10, 60 or 180 minutes. Smaller risks
replaying a run after a larger correction; larger risks a task being late by up to the threshold after a clock set too far ahead.

**D7. Aggregate size caps for snapshots and the mirror cache (QA finding 8): added.** A cap on a snapshot's total size and a
least-recently-used prune of the mirror cache, in the prefetch PR. Without them disk use is bounded only by retention and the number
of repositories.

**D8. macOS burner removal when `bootout` fails (QA finding 9): the apply fails with a clear message.** The alternative, removing
the plist anyway, can leave both the burner and delegate-cron running. Lands in the core PR.

**D10. How it lands: in pieces (all three are now on main).** (1) core: scheduler, role, rollout paths, docs; (2) prefetch with
the Submariner fetchers; (3) the watcher (Scheduler QA's patch). Each goes through the review panel and CI before merge. The core
shipped with the prefetch hook but no module, so a catalog with a `prefetch:` block was refused until piece 2 landed.

### Needs the owner

**D9 (OWNER). A GitHub token for the fetchers.** Options: none (60 requests an hour; the Submariner snapshots would hit that), or a
fine-grained token with read-only access to public repositories and no other permission. Recommended: the token. It is stored in
`github-token` (mode 0600) beside the catalog and sent only to `api.github.com`. The exact steps are in `docs/delegate-cron.md`
(the core PR is merged); the owner's part is to create the token and run `delegate-cron token-set`.
Status (2026-12-25): token not set, awaiting the owner. The first catalog needs none, so this does not block D11.

**D11 (OWNER). Turning it on.** The chunk is off by default and the first signed catalog needs the owner's touch key. Recommended: a
minimal catalog first (the first catalog is two weekday reviews of recent merges, with no prefetch and no token), watched for a few
days, then the full Submariner set with prefetch. The catalog and prompts are prepared and validated; the owner's part is
`make fleet-sign`, which shows the staged catalog and swarm spec with their sha256 and signs both with
two touches (catalog, then swarm spec); `make fleet-sign-preview` shows the hashes first, `make fleet-hashes-check` compares them with
main, and `make fleet-post-sign` checks the result afterwards (`docs/delegate-cron.md`, "Setting it up").
Status (2026-12-25): catalog not signed, awaiting the owner's signing touch.
