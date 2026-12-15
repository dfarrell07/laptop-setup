# delegate-cron: timer-driven delegate runs from the owner's signed catalog

`~/.local/bin/delegate-cron` (script `roles/claude/files/delegate-cron.py`, wrapper `roles/claude/templates/delegate-cron.j2`,
chunk `delegate_cron`, off by default) starts `delegate run` for the tasks in a catalog the owner signed with a touch key. A user
timer (systemd on Linux) or a LaunchAgent (macOS) runs `delegate-cron tick` once a minute. The tick starts the runs that are due,
collects the ones that finished and never waits for a run.

**It runs no LLM session and has no account of its own.** It starts no program but `delegate` and `ssh-keygen`, passes no
`--target`, and uses no network. `delegate run` picks the account, so an account that has run out (the one that runs the agent
sessions, say) stops nothing: every due task still goes to whichever allowed account has room. A test with a fake delegate in which
that account is blocked proves it, and greps the source for the names it must never contain.

```text
delegate-cron validate                # the catalog, its prompt files and their hashes
delegate-cron plan                    # each task's next fire; the elastic prompts
delegate-cron sign --key KEYFILE      # owner: one touch, writes catalog.yml.sig (refused when validate fails)
delegate-cron verify                  # signature, validation and prompt hashes: 0 trusted, 1 not
delegate-cron status [--json]         # trust, runs going, each task's last outcome, elastic
delegate-cron results [ID]            # paths of a task's result folders, never their text
delegate-cron run ID                  # start one task now (trusted catalog, overlap and cap rules apply)
delegate-cron pause | resume [--elastic]  # stop or allow new starts; results are still collected
delegate-cron check                   # PASS/WARN lines about this machine; always exits 0
delegate-cron hashes                  # the sha256 of every prompt, for editing the catalog
delegate-cron tick                    # one tick (the timer runs this)
```

Exit codes: 0 done, 1 refused or invalid, 2 bad usage. `tick` exits 0 even when it refuses to start anything, and logs why.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `delegate_cron_enabled` | `false` | install the command and the timer (off: the chunk removes them; the catalog folder stays) |
| `delegate_cron_dir` | `~/.config/laptop-setup/delegate-cron` | the catalog folder: `catalog.yml`, `catalog.yml.sig`, `prompts/` |
| `agent_swarm_allowed_signers` | `[]` | the touch keys whose signature a catalog needs (shared with agent-swarm) |

Turning it on also stops the macOS lapse burner: the burner's LaunchAgent is not installed and one from an earlier run is removed,
because delegate-cron's elastic mode is its filler (`claude_lapse_burner_workers` then has no effect). The catalog folder lives
outside the checkout. The role installs `settings.json` and an allowed-signers file next to the script (`--config` is refused while
`settings.json` is there; the option is for tests), the example catalog and its prompts under
`~/.local/libexec/delegate-cron/example/`.

## Setting it up

1. Put the touch key's public key line (`sk-ssh-ed25519@openssh.com AAAA...`) in `agent_swarm_allowed_signers`, set
   `delegate_cron_enabled: true` in `config.yml`, and apply: `make apply CHUNK=delegate_cron NOKEY=1 NOSUDO=1`. No root and no
   touch.
2. Copy the example into the catalog folder and edit it:

   ```bash
   cp ~/.local/libexec/delegate-cron/example/catalog.yml.example ~/.config/laptop-setup/delegate-cron/catalog.yml
   cp -r ~/.local/libexec/delegate-cron/example/prompts ~/.config/laptop-setup/delegate-cron/
   ```

3. `delegate-cron validate`, then `delegate-cron plan` to see each task's next fire.
4. Sign it, one touch: `delegate-cron sign --key ~/.ssh/id_ed25519_sk`. Check with `delegate-cron verify` and `delegate-cron check`.
5. The next tick starts what is due. Watch with `delegate-cron status` and read `~/.config/laptop-setup/delegate-cron/log`.

Any edit to `catalog.yml` or to a prompt means signing again; until then the catalog is not trusted and nothing starts (the log
says why, once every ten minutes). `delegate-cron hashes` prints the new sha256 of each prompt for the catalog.

## The catalog

```yaml
version: 1
settings:
  max_runs: 2        # at most this many runs going at once, 1 to 4
  catchup_hours: 2   # a run due while the machine slept still starts if at most this late, 1 to 24
  elastic:           # optional filler, see below
    enabled: true
    workers: 1       # 1 or 2
    prompts: elastic # folder name under prompts/
    content: open
tasks:               # at most 60
  - id: merges-laptop-setup       # a-z 0-9 -, unique, at most 40
    cron: "30 6 * * 1-5"          # five fields, or @hourly @daily @weekly
    prompt: prompts/01-laptop-setup-recent-merges.txt
    sha256: <hash of that file>   # the prompt is run only if its bytes match
    kind: review                  # lookup, review or audit
    content: open                 # open or internal; personal is refused
    timeout_min: 30               # optional, 5 to 60
    expect: verdict               # optional: verdict (default) or any, see "A run with no answer"
elastic_sha256:                   # one entry per prompts/<folder>/*.txt
  01-laptop-setup-recent-merges.txt: <hash>
```

- **The signature covers `catalog.yml` only** (the message is `delegate-cron-catalog-v1 sha256:<hash of the file>`, namespace
  `delegate-cron`, a touch key with the user-presence flag set). Each prompt's integrity comes from the hash pinned in the signed file.
- **Every run is read-only.** The command is `delegate run --kind K --content C --prompt-file F`: no `--target`, no `--diverse`,
  nothing that asks for write access. The verified bytes are copied to a private file under `state/staged/` and that copy is passed,
  so a prompt edited after the check is never run.
- **`content` is required.** `open` is public work; `internal` is non-public work data, which delegate sends only to work accounts.
  `personal` never goes into a scheduled run. Elastic runs carry `settings.elastic.content` (default `open`).
- **Cron.** Standard five-field syntax with ranges, lists and steps; names (`mon`, `jan`) and `a/n` without a range are refused.
  When both day-of-month and day-of-week are restricted, either matching fires (as in vixie cron). A cron that never fires within
  eight years (`0 0 30 2 *`) is refused. Times are the machine's local time; in a daylight-saving change a skipped time fires
  once at the first minute after the gap and a repeated time fires once.
- **Catch-up.** A tick registers the occurrences since the last one. If the machine slept through a fire, the latest missed
  occurrence still starts when it is at most `catchup_hours` late, once; older ones are logged `MISSED`. The first trusted tick
  only sets the starting point, so a freshly signed catalog does not replay history.
- **Overlap.** A task with a run still going skips its next occurrence (`skipped-overlap`). `max_runs` is a cap, not a skip: a due
  task waits and starts when a slot frees, as long as it is inside its window.

## A run with no answer

A run that exits cleanly can still return nothing: an agent may write its findings to a file and answer with a pointer, and the
real result is lost. So at harvest the answer files (`N.md`) of a finished run are read, and a run is recorded `ok` only if
they pass the task's `expect`:

- `verdict` (the default for a catalog task): the first non-blank line starts with `VERDICT:` (markdown emphasis such as `**`
  or `#` before it is fine). Put the instruction in the prompt: "Start the answer with one line, `VERDICT: clean`, `minor`
  or `blocking`, then the findings."
- `any` (always used for elastic runs, and set on the shipped example tasks, whose prompts answer with a numbered findings
  list or "no findings"): the answer is not empty.

An empty or missing answer fails both. The outcome is then `no-result`: a failed run. It shows in `status` and in the log,
the files are kept under `results/` (with `no-result` in `outcome`), and it backs the task off like a failed start (5, 10, then
20 minutes before the next try; elastic 5, 10, 20, 30). The next run that is `ok` clears the count.

## What delegate's answers mean

`delegate run` reports through its exit code, and delegate-cron acts on it each tick:

| Exit | Meaning | What delegate-cron does |
| --- | --- | --- |
| 0 | started; the run folder is on the `next:` line | records the run |
| 3 | no allowed account has room | waiting, not a failure: tries again every tick inside the catch-up window |
| 2 | usage error: a config or scheduler bug | stops that task, logs loudly, never retries |
| 4 | content class refused: a catalog bug | stops that task, logs loudly |
| other | a failure | backs off 5, 10, then 20 minutes |

A stopped task is released by `delegate-cron resume` or by signing a changed catalog. Every call to delegate, including
`delegate status` and `delegate pick`, runs with `DELEGATE_SCHEDULED=1` set explicitly, so delegate treats it as scheduled work
whatever the shell had. `delegate status DIR` is read once per tick and never waits (0 ok, 1 failed, 124 running). A run that
outlives its `timeout_min` plus ten minutes is recorded `stuck` and let go; it is never killed.

Results are copied to `results/<id>/<UTC stamp>/` (`N.md`, `N.status` and an `outcome` file), the newest 20 per task, 60 for
elastic. The log (`log`, trimmed to stay under 100 KB) holds events, never prompt text.

## Elastic mode

With `settings.elastic.enabled`, a tick that has no due work asks `delegate pick --kind K --content C --json` whether an account
has quota to spare. An empty `targets` list or a `skip` action means no: elastic waits 5, 10, 20, then 30 minutes between asks.
Otherwise it runs the next prompt of `prompts/<folder>/*.txt` (rotating, hash pinned in `elastic_sha256`) through
`delegate run`, at most `workers` at a time, never takes the last free slot (a due clock task always finds one) and waits 60
seconds after a start. A delegate without `pick` turns elastic off with one warning. An elastic run refused with exit 2 or 4 turns
it off until a changed catalog is signed. Pause only elastic with `delegate-cron pause --elastic`.

## Failure modes

- **Nothing starts and the log says `catalog not trusted`:** unsigned, edited after signing, a prompt changed or an unpinned
  signer. `delegate-cron verify`, then sign again.
- **A `no-result` outcome:** the run finished but its answer was empty or lacked the `VERDICT:` line. Open the files under
  `delegate-cron results ID`; fix the prompt, or set `expect: any` where a verdict line makes no sense.
- **`waiting: no account has room`:** every allowed account is at its limit. Nothing to fix; it starts when one has room or the
  window ends (`MISSED`).
- **`task X STOPPED`:** delegate refused the call (exit 2 or 4). Read the log line, fix the catalog, sign, `resume`.
- **A `stuck` outcome:** the run outlived its timeout. Look at `delegate status` for it; it was not killed.
- **`check` warns `the last tick was N min ago`:** the timer is not running. `systemctl --user status delegate-cron.timer`
  (macOS: `launchctl print gui/$(id -u)/com.laptop-setup.delegate-cron`).
- **`state.json` unreadable in the log:** it was moved aside as `state.json.bad-<time>` and the scan restarted from now, so
  nothing is replayed.
- **A tick finds a lock held:** another tick or command is working; it exits 0 and the next one runs.

## Before a long absence

1. `delegate-cron verify` exits 0 and `delegate-cron check` shows no WARN.
2. `delegate-cron plan` lists the fires you expect; `max_runs` and `catchup_hours` are what you want while no one is at the
   machine (a short window means a missed day is dropped, not stacked).
3. `delegate-cron status` shows the last tick under two minutes ago and no task stopped.
4. Nothing needs a touch or a password while you are away: the catalog is signed once, ticks need no key. Edits wait for you.
5. To stop it at once with no change to the checkout: `delegate-cron pause`. To remove it: set `delegate_cron_enabled: false` and
   apply the chunk; the catalog folder, state, log and results stay.

## Tests

`scripts/test-delegate-cron.py` (a fake `delegate` that logs every call, with `claude:personal` blocked): cron maths and daylight
saving, catch-up, overlap and cap, the exit-code table above, backoff, harvest and pruning, elastic, pause, a held lock, corrupt
state, log trim, every call carrying `DELEGATE_SCHEDULED=1` and `--content`, no `--target`, the catalog rules, signing and verifying
with a real `ssh-keygen` key and crafted touch-key signatures, and the role's rendered files.
`scripts/gen-delegate-cron-example.py` writes the example catalog from `roles/claude/files/lapse-prompts`; a test fails when the
committed example differs.
