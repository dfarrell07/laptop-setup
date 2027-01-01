# delegate-cron: timer-driven delegate runs from the owner's signed catalog

`~/.local/bin/delegate-cron` (script `roles/claude/files/delegate-cron.py`, wrapper `roles/claude/templates/delegate-cron.j2`,
chunk `delegate_cron`, off by default) starts `delegate run` for the tasks in a catalog the owner signed with a touch key. A user
timer (systemd on Linux) or a LaunchAgent (macOS) runs `delegate-cron tick` once a minute. The tick starts the runs that are due,
collects the ones that finished and never waits for a run.

**It runs no LLM session and has no account of its own.** It starts no program but `delegate` and `ssh-keygen`, passes no
`--target`, and makes no network call itself (only the optional prefetch module, below, reads public GitHub data). `delegate run`
picks the account, so an account that has run out (the one that runs the agent sessions, say) stops nothing: every due task
still goes to whichever allowed account has room. A test with a fake delegate in which that account is blocked proves it, and
greps the source for the names it must never contain.

```text
delegate-cron validate                # the catalog, its prompt files and their hashes
delegate-cron plan                    # each task's next fire; the elastic prompts
delegate-cron sign --key KEYFILE [--bump]  # owner: one touch, writes catalog.yml.sig (1: refused, 3: the key gave no signature)
delegate-cron sign --key KEYFILE --expect-sha256 HEX  # the same, only if catalog.yml still has the sha256 you read
delegate-cron verify                  # signature, validation and prompt hashes: 0 trusted, 1 not
delegate-cron status [--json]         # trust, runs going, each task's last outcome (--json: and last start), elastic
delegate-cron results [ID]            # paths of a task's result folders (per item for a prefetch task), outcome and verdict, no text
delegate-cron run ID                  # start one task now (trusted catalog, overlap and cap rules apply; a prefetch task's run starts only its own queued items)
delegate-cron pause | resume [--elastic]  # stop or allow new starts; results are still collected
delegate-cron check                   # PASS/WARN/FAIL lines about this machine; exit 1 only on a FAIL
delegate-cron hashes                  # the sha256 of every prompt, for editing the catalog
delegate-cron runtimes                # how long each task's runs took against their limit (to set the budgets)
delegate-cron accepted                # JSON: the accepted generation and its catalog digest (read only)
delegate-cron token-set               # a GitHub token for the prefetch fetchers (prompted, or on stdin); prints only its length
delegate-cron token-check             # ask GitHub how much of the token's rate limit is left (never prints the token)
delegate-cron tick                    # one tick (the timer runs this)
```

Exit codes: 0 done, 1 refused or invalid, 2 bad usage. `tick` exits 0 even when it refuses to start anything, and logs why.

## What the signature protects, and what it does not

The signature (a touch key, user-presence flag set) says which catalog and prompts the owner approved. It does not protect the
account from itself: delegate-cron runs as the owner, and its settings, allowed-signers file, script, wrapper, unit files and state
are all that user's files. A process running as the owner can edit any of them (point the settings at another catalog and
signers file, replace the script), so a fully compromised user account bypasses the signature entirely. Do not read it as a
boundary against that. It covers the case it is for: a catalog or prompt changed by something that cannot also rewrite the
installed script and settings (a synced folder, a stray edit, an agent that was only given the catalog folder), and a stale
catalog put back (below).

What the script does to keep that case tight:

- `ssh-keygen` is called by absolute path (`/usr/bin/ssh-keygen`, `/bin/ssh-keygen`; signing also accepts a Homebrew copy,
  and on macOS tries it first, since Apple's cannot use a security key),
  only if the file is a regular executable owned by root (for signing, or by the user) and not writable by group or others. A
  `ssh-keygen` earlier on `PATH` is never used, and the verify call has a minimal environment.
- State is not trusted as a path or an id: every id, run folder and staged file read back from `state.json` is checked (a task
  id must match the id rule, a run folder must be a plain name directly under `~/.cache/delegate/runs`, a staged file must be one
  of ours under `state/staged/`), and an entry that fails is dropped with a count logged. Pruning removes only folders named like
  the results this script writes. The accepted generation (below) is kept in the state, so deleting or corrupting it resets that
  protection: a limit of the same-user model, not something the script can close.
- What delegate prints is never logged or stored. A failed call is recorded as its exit code and a fixed category (`no account
  has room`, `usage error`, `content class refused`); the script reads only the run folder and `pick`'s JSON from stdout (`check`
  alone also reads the `--help` usage, which delegate prints on stderr with exit 2, to find `--content` and `pick`). Only
  `DELEGATE_SCHEDULED=1` is passed on of the `DELEGATE_*` variables, so a knob such as `DELEGATE_WRITE`, `DELEGATE_SHARED_OK` or
  `DELEGATE_ALLOW_SUBAGENTS` in the timer's environment cannot reach a scheduled run.

## What a run can read

A scheduled prompt carries text from outside, so every run is started with `delegate run --confine` (elastic's `pick` too).
The run starts in an empty folder. Its tools read the system (`/usr`, `/etc`, `/opt`, `/var/tmp`), the task's kept artifacts
and, for a prefetch task, that item's snapshot: not the home, `/tmp`, `/run`, mounts or credential paths. The one folder of
ours it writes is its own run folder under `staging/`; when the artifacts folders cannot be set up, the run gets neither. Its
shell has no network and no `gh`. A task with `web: true` keeps the web tools, so it can send out what it reads. `agy`
accounts are never picked, and macOS runs no confined `codex`.

A run that works on a local repository gets a copy of it, declared in the signed catalog:

```yaml
settings:
  checkouts:
    laptop-setup: ~/laptop-setup     # NAME: the checkout on this machine
```

Before a run the script copies each checkout's `origin/main`, and nothing else of the folder (no local config, no untracked or
ignored file, no unpushed branch), into `state/checkouts/`, lets the run read it and names it at the top of the prompt as
`CHECKOUT laptop-setup: PATH`. A prompt says "the `CHECKOUT laptop-setup:` line" and never a path in the home: `validate`
refuses a catalog whose prompt names one, or a checkout that is not declared. A checkout without `origin/main` fails the
start, which is tried again. When the checkout's own `remote.origin.url` is plainly `https://github.com/OWNER/NAME(.git)`,
`main` is fetched from GitHub at the start of the scheduler pass (once per checkout per tick, 20 seconds, one ref, no prompt,
no key, no credential helper) into the script's own mirror of that checkout under `state/mirrors-checkout/`, and the copy is
made from that. The very first fetch (a full one, about 150 s) gets the long git timeout when the tick has the time left, else
the refresh is skipped that tick, and after a failed first fetch there is no new one for an hour, doubling to 12 hours; later
fetches take 20 s. A shallow mirror is not used. One with a link or a `.git`
anywhere in it, no HEAD, a foreign owner, write access for others or foreign config is replaced; the mirrors folder itself, if a
link or not ours, is refused. A partial pack of a failed fetch is removed, and so is a lock older than 10 minutes. The checkout
is only read (its URL, and `origin/main` for the fallback), so nothing in its config is run and nothing in it is written. Any
other origin, or a fetch that fails (offline, slow), means no copy is given and the start fails, whatever the folder's class:
the folder's own `origin/main` may be a ref kept from before its remote was changed, and only a fetch from the remote the folder
names now shows that the commit belongs to it. (A checkout whose origin is not on GitHub, such as an internal GitLab, cannot be
given to a run until a fetch of that kind exists.)

The catalog names a folder but carries no class for it, so each start asks agent-start's folder classifier
(`~/.local/libexec/agent-start/data-group --dir FOLDER --content --strict`) what the folder holds now. A run may read a folder
of `open` data whatever its content, and a folder of its own class; a folder of another private class (work data in a personal
run, personal data in a work run, either in an `open` run) is never copied, and the start fails with the reason. A classifier
that is missing, too old to know `--content` and `--strict`, not a file of yours that only you can write, or whose answer is not
confirmed also fails the start: exit 4 (`--strict` answers nothing that only the machine profile gave) and exit 5 (`internal`
only because a GitHub fork check failed) are refused, not read as `internal`. Apply the agent-start change before signing a
catalog that has checkouts. The folder asked about is the resolved one that is then copied; the classifier runs there with your
home, your own `bin` first on a fixed `PATH`, the two session-bus variables and nothing else of the environment (plus git settings that
stop the folder's own `core.fsmonitor` and hooks folder from running: the classifier runs git there), and its answer
is kept for one scheduler command, bound to the folder and the GitHub repository its own origin names: a folder re-pointed in place is
asked about again; the fetch takes that repository, not the origin read a second time (a folder whose origin names another one gets
no copy), and the origin is read again when the copy is granted (a change in between refuses it). Nothing about a
folder's past class is kept: the copy is always of a fresh fetch from the remote the folder names now. `delegate-cron check`
asks the same question for each checkout a task prompt or an elastic prompt names, in a catalog not yet signed too (the classifier
runs git there, with the settings above) and fails when it cannot be answered or
when a task's content may not read that folder's class, so a catalog whose checkout tasks would never start is not signed. A
folder with no readable GitHub remote gets no copy and fails `check`. The remote is read before and after the class is asked, and
again when the copy is granted. A change to the folder between the question and the copy by another process of your user is not
prevented (the classifier reads the remotes itself, so a process that points the origin at a public repository while it runs and back
before it ends is not seen either), nor is a copy folder of the same commit that such a process planted in the scheduler's own state folder.

This needs a delegate that has `--confine` (`delegate-cron check` says); an older one refuses every run, which counts as a
failure and is tried again, never run unconfined.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `delegate_cron_enabled` | `false` | install the command and the timer (off: the chunk removes them; the catalog folder stays) |
| `delegate_cron_dir` | `~/.config/laptop-setup/delegate-cron` | the catalog folder: `catalog.yml`, `catalog.yml.sig`, `prompts/` |
| `agent_swarm_allowed_signers` | `[]` | the touch keys whose signature a catalog needs (shared with agent-swarm) |
| `agent_artifacts_drive_account` | `owner` | the drive-sync account that backs up personal-content artifacts ([agent-artifacts.md](agent-artifacts.md)) |

It is its own rollout chunk (`make apply CHUNK=delegate_cron NOKEY=1 NOSUDO=1`, `make verify CHUNK=delegate_cron`), apart from
`agents`. Turning it on also stops the macOS lapse burner, but only once `delegate-cron verify` exits 0 (the catalog is signed and current),
including when only this chunk is applied: the burner's LaunchAgent is not installed and one from an earlier run is removed
(only the LaunchAgent: the script `~/.local/bin/delegate-lapse-burner` and the prompts folder `~/.local/share/delegate-lapse-prompts`
stay on disk, inert).
Until then the burner stays, because delegate-cron starts nothing without a signed catalog. When the catalog goes stale the next
`make apply CHUNK=agents` brings the burner back.
Nothing takes over the burner's spending: delegate-cron's elastic mode has no account it may use on a Mac today
([Elastic mode](#elastic-mode)), so a lapsing week of the shared account stays unspent there (`claude_lapse_burner_workers` then has
no effect). The catalog folder lives
outside the checkout. The role installs `settings.json` and an allowed-signers file next to the script (`--config` is refused while
`settings.json` is there; the option is for tests), the example catalog and its prompts under
`~/.local/libexec/delegate-cron/example/`.

## Reviewing what is scheduled

`make schedule-review` builds and opens `~/.local/state/schedule-review/index.html` from this machine's staged and installed
files: every catalog task and filler prompt with its text and account rule (tasks also with schedule and next fire), and the
swarm spec's agents as written there. Automatic checks: what `delegate-cron` would refuse in the catalog, a prompt naming a
home path (unreadable once runs are confined), a changed prompt, a missing `VERDICT:` request.
The page is rebuilt from those files on every run and holds private prompt text, so it stays local. Reviewers add findings to
`findings.yml` beside it: `{job: ID, sha256: HEX, severity: blocking|minor|note, text: ...}` (a filler prompt's ID is
`elastic/NAME.txt`); a finding whose prompt has since changed is marked out of date.
`OPEN=0` builds without opening it. `--source LABEL=DIR` reads another folder instead, such as a copy of another machine's.

## Setting it up

What the owner does at a machine, in order; an agent can do everything else.

1. Trust the folder of each agent whose repository has agent files (`CLAUDE.md`, `.claude`): open Claude there once (`cper`) and answer
   its question. For an agent that works in the folder itself, `fleet-sign` stops before the touches until this is done; for one with a
   worktree it only shows a warning there, and the agent then cannot start.
2. `make fleet-sign` (it pulls and checks the todo hashes first; `KEY=` names a key other than
   `~/.ssh/id_ed25519_sk.pub`): the typed `yes`, some minutes of applies, two touches.
3. Logins (`relogin claude`). Signing needs none and scheduled tasks wait for an account, but standing agents do need theirs before
   `make fleet-ensure-on`. On a Mac Claude is the only account a scheduled run can use: delegate refuses a confined Codex there.
4. `delegate-cron token-set` where the catalog reads GitHub (the Mac's), after step 2, which installs the command. Without it those
   tasks still run, on 60 anonymous calls an hour, and `fleet-post-sign` fails its `check` line.
5. End the sessions started by hand that do a listed agent's work, once each has committed and saved its handoff: `agent-start stop
   SESSION` at a terminal (it refuses inside an agent's session), `/exit` for a plain `claude`
   ([how](agent-swarm.md#owner-workflow)). An agent finds them, has each commit and save its handoff, and hands over one line with
   the names; from the app, one message with those names has the machine manager run `agentd stop` for each.

An agent runs the `make fleet-post-sign` line that step 2 printed and, after step 5, `make fleet-ensure-on`. That one refuses while a
session agent-start lists has an agent's title or session name, and names each; a plain `claude` it cannot see, and the agent would
then do the same work beside it.

Fastest route, once per machine, when agents have staged the catalog and the swarm spec in
`~/.local/state/fleet-staging/{delegate-cron,swarm}/`: `make fleet-sign`. It reads the staged files once and
prints them in full (the catalog, the spec and every prompt) with each file's full sha256, whether it is new or changed, the
installed files it will remove, the spec's digest (each signer refuses a catalog or spec that differs from what was shown) and
every key that will be trusted; it waits for a typed `yes`, then trusts the key, enables both,
applies the chunks (no sudo), installs exactly the bytes it printed and signs both with two touches, one right after the other,
checking the installed files before and after each signature (a signature over files that changed is removed). A missed touch or
the wrong key costs nothing: Enter asks for that touch again, three tries in all. A refusal that no touch cures stops
at once. That question waits without a deadline, so that the
two touches stay together; at the second one the lapse burner runs beside the scheduler meanwhile, which only uses budget faster.
What runs after the second touch needs nobody. A run that fails between the touches still runs the apply that removes the burner,
because the scheduler is live by then; after a Ctrl-C the last line names it. Read the printed
text, not the staging folder: any process of your user can change it. The staged delegate-cron files must equal what
the repository's stager renders for this machine with its local `delegate_prompts_dir` setting (the generation aside).
After a `make pull` that changed a prompt they do not: in a checkout on `main` with no local change,
no unpushed commit and none known to be missing, `fleet-sign` shows and signs the checkout's own render and stages it
again after the `yes`, so there is no
step to remember; in any other checkout it refuses and says why. The stager writes no `@NAME@`
placeholder, so a staging that holds one is refused; the swarm spec is compared to no rendering but must pass the check
`agent-swarm sign` makes, validate at the files level (mode bypass, an unknown key, a missing serial, a file over 100000 bytes or too
long a schedule prompt refuse before the `yes`, in the preview too), and its serial must be one `agent-swarm apply` takes on this machine
(raise it with every change); a re-run raises the catalog's
generation past the one already accepted (also when the bytes are unchanged but the scheduler accepted another catalog at that
generation; after a run that stopped past the install, the same staging keeps the generation that run installed and showed), and any
generation conflict still left stops it before the first touch, with nothing signed. Before the `yes` it
also checks that both signers pick the same trusted ssh-keygen (`trusted_ssh_keygen(sign=True)` in `delegate-cron.py` and in
`agent-swarm.py`; on macOS a package manager's copy, which can use a security key) and refuses if either has none; the screen names
it with its sha256 ("selected by both tools, unchanged between the check and each touch"), the key fingerprint comes from that same
binary, and just before each touch its real path, device, inode, size, mtime and sha256 must match the check, or nothing more is
signed. The selection is run from the repository's copies, which the chunks install unchanged; the installed tools' own selection is
not run again after the apply. Ctrl-C before the `yes` or at it changes nothing (exit 130); after it, the run stops at that step as a
failure would (a signature not yet verified is removed) and exits 130. It refuses when
`config.yml` sets `delegate_cron_dir`, `agent_swarm_dir` or `agent_fleet_dir`. A step that fails leaves `config.yml` updated; run it
again after the fix.

What to check before the `yes`, in the short list the screen ends with: the commit it names is the newest on `main` at GitHub (look from
another device; the command itself asks GitHub nothing and says when this checkout last did) and has no local change, and the agents
listed are the ones you want. The catalog is rendered from that commit. The catalog sha256 and swarm digest above the question
must match the ones in the `fleet-sign-*` todo item (`make fleet-hashes-check` says when a merge has moved them). A match proves
that nothing changed since an agent looked, not that the content is right: the item comes from the same user account.
The swarm spec is private to the machine and has no outside copy, so reading the agents and their prompts is the check.

To know the values before the run, `make fleet-sign-preview` (no key, no touch, nothing installed or written) prints the catalog sha256
and swarm digest the screen will show for the staging as it is now, with the generation bump applied (so the staged `catalog.yml`'s own
hash is not the screen value), and the `make fleet-post-sign` line. It is the same code as the run, so it is no
second opinion on it.
Before the owner signs, `make fleet-hashes-check` (no key, no touch) previews what `origin/main` would render (a temporary worktree and this
checkout's `config.yml`) and compares the two values with the ones in the open `fleet-sign-*` todo item: exit 0 when equal, 1 when a change
on main moved them (it prints the values the item must then carry), 2 when it cannot tell (a failed fetch, a missing tool, a timeout, an
item with two hash pairs). Run it after every merge to main until the owner has signed.
`make fleet-sign` runs `make pull` (so it needs the network and a branch with an upstream) and then this check with `--here`, on
the checkout it is about to sign: moved hashes or "cannot tell" stop it before anything is shown; with no open item it says so and
goes on.
`.venv/bin/python3 scripts/fleet-hashes-check.py --ref HEAD` previews the exact tree his screen
will show, which differs from `origin/main` when the checkout carries local commits.
Afterwards `python3 scripts/accept-post-sign.py --expect-catalog SHA --expect-swarm SHA` checks, without sudo, that the signature took
and the machine runs what was shown. Both values are required: the catalog sha256, and the swarm's signing digest (the `digest` line
shown before the `yes`; the swarm.yml file sha is refused, since it leaves out the prompts). It checks the installed catalog against the
shown sha and the staged prompts, no placeholder left, `verify`, `status` (two ticks after the signature: a tick that began before it
records its time even for a catalog it rejected, so allow up to 4 minutes), `check` and `plan`, both timers, no open delegate-cron to-do (the
fleet-sign one is listed, to close once this passes), the swarm (`verify`, applied digest, staged files, `ensure --plan`) and, on
macOS, the lapse burner gone. It signs, applies and clears nothing and starts nothing, except that the scheduler's own `check` and
`plan` may recreate its state folders as its timer does; `--run TASK` adds one real run (spends quota) only when no check failed or
was skipped (not for a prefetch task). Exit 0 all passed, 1 a check failed, 3 only skips.
To change which agents are staged first, run `make fleet-agents CHOICE=none|monitor|mac-setup|monitor+mac-setup` (add
`MACHINE=<this machine's agent_swarm_machine>` to refuse a spec made for another machine), then `make fleet-sign`, then
`make fleet-post-sign` (the line `fleet-sign` prints, with the two values it showed; it is read-only and checks that what was
installed is what you were shown), and last `make fleet-ensure-on` (after `CHOICE=none`, `make fleet-ensure-off` instead: `none` has no
standing agent, so `on` refuses). `fleet-agents`
copies a prepared set from `~/.local/state/fleet-staging/swarm-choices/CHOICE/` over the staged swarm folder, but only after
`agent-swarm validate --spec` accepts it for this machine (a refused choice leaves staging as it was; do not run `fleet-sign`
in the moment of the swap, it refuses and can be run again); it prints the digest and the next steps. Once a spec with standing
agents is signed and applied, `make fleet-ensure-on` checks that
`agent-swarm ensure --plan` is clean and that no agent it would start has a signed-out account (`logins --json`; three failed starts
would keep the agent down for a day), writes one `agent_swarm_ensure_enabled: true` line to `config.yml`, applies `agents_swarm`
(no sudo, no vault secret) and shows the plan it checked (the same JSON plan, pinned to the applied spec read before the change with
`--expect-applied`), failing unless that plan reads `ok` (not `disabled`) with a standing agent and `enabled` and `start_possible` both
reported true (an agent-swarm that does not report them fails it); `make fleet-ensure-off` turns it back off. Neither needs a touch. Both
edit and apply from the checkout you run `make` in, so run them in the checkout you apply from (the one holding your `config.yml`); they
print its path. It must be clean and not ahead of its upstream: `on` refuses otherwise, while `off` then applies nothing, stops the ensure
timer itself and writes the line. A failed apply takes back the line the run
turned on (unless `config.yml` changed meanwhile), and so does a plan after the apply that does not show ensure working or cannot be
read at all (a timeout, a missing `agent-swarm`, ctrl-C, SIGTERM or SIGHUP, in either apply or the plan): it applies again, so the timer
goes back off too. A stopped apply is first ended with everything it started (its whole process group: SIGTERM, then SIGKILL after a
minute), so the second apply never runs beside it. If that second apply fails, or `config.yml` could not be put back (it changed
meanwhile, or the save failed, and then no second apply runs), the message says to run `make fleet-ensure-off`.
The steps below are what it does by hand.

1. Put the touch key's public key line (`sk-ssh-ed25519@openssh.com AAAA...`) in `agent_swarm_allowed_signers`, set
   `delegate_cron_enabled: true` in `config.yml`, and apply: `make apply CHUNK=delegate_cron NOKEY=1 NOSUDO=1`. No root and no
   touch.
2. Copy the first catalog into the catalog folder (two weekday reviews of recent merges, no token needed):

   ```bash
   mkdir -p ~/.config/laptop-setup/delegate-cron/prompts
   cp ~/.local/libexec/delegate-cron/example/catalog.first.yml.example ~/.config/laptop-setup/delegate-cron/catalog.yml
   cp ~/.local/libexec/delegate-cron/example/prompts/0[12]-*.txt ~/.config/laptop-setup/delegate-cron/prompts/
   ```

   `catalog.yml.example` in the same folder is the full set (six tasks and the elastic filler) to grow into, with its whole
   `prompts` folder.

3. `delegate-cron validate`, then `delegate-cron plan` to see each task's next fire.
4. Sign it, one touch: `delegate-cron sign --key ~/.ssh/id_ed25519_sk`. Check with `delegate-cron verify` and `delegate-cron check`.
5. The next tick starts what is due. Watch with `delegate-cron status` and read `~/.config/laptop-setup/delegate-cron/log`.

Any edit to `catalog.yml` or to a prompt means signing again; until then the catalog is not trusted and nothing starts (the log
says why, once every ten minutes). `delegate-cron hashes` prints the new sha256 of each prompt for the catalog.

## The catalog

```yaml
version: 1
generation: 1        # whole number, raise it with every catalog you sign (see below)
settings:
  max_runs: 2        # at most this many runs going at once, 1 to 4
  elastic:           # optional filler, see below
    enabled: true
    workers: 1       # 1 or 2
    prompts: elastic # folder name under prompts/
    content: personal
tasks:               # at most 60
  - id: merges-laptop-setup       # a-z 0-9 -, start with a letter or digit, unique, at most 40, elastic reserved
    cron: "30 6 * * 1-5"          # five fields, or @hourly @daily @weekly
    prompt: prompts/01-laptop-setup-recent-merges.txt
    sha256: <hash of that file>   # the prompt is run only if its bytes match
    kind: review                  # lookup, review or audit
    content: personal             # open, internal or personal; a prompt with a CHECKOUT line is personal
    web: false                    # optional, default false: no web search, shell network or gh in the run
    guard: ~/src/notes            # optional: run this repository's hooks and deny rules inside the run
    timeout_min: 40               # optional, 5 to 60; default 50. The staged catalog uses the prompt's budget plus 15
    expect: verdict               # optional: verdict (default) or any, see "A run with no answer"
elastic_sha256:                   # one entry per .txt or .md file in prompts/<folder>/
  01-laptop-setup-recent-merges.txt: <hash>
```

- **The signature covers `catalog.yml` only** (the message is `delegate-cron-catalog-v2 gen:<generation> sha256:<hash of the
  file>`, namespace `delegate-cron`, a touch key with the user-presence flag set). Each prompt's integrity comes from the hash
  pinned in the signed file.
- **`generation` stops an old catalog coming back.** A machine remembers the highest generation it accepted and refuses a catalog
  with a lower one, and refuses a different catalog at the same number. Raise it with every catalog you sign:
  `delegate-cron sign --key KEYFILE --bump` rewrites the line to one above both the catalog's and this machine's accepted
  generation, then signs. Another machine has its own memory, so a catalog signed on one can be older than what the other
  accepted: bump there. The memory is `state/state.json` beside the catalog, so this stops an old catalog put back by mistake
  or by a restore of the catalog files alone, not by a process that can also delete that file (see the limits above).
- **Every run is read-only.** The command is `delegate run --kind K --content C --prompt-file F --web off`: no `--diverse`,
  nothing that asks for write access. A clock task names no `--target`; a filler run names exactly the account `delegate
  pick` chose, so it cannot fall back to the account delegate keeps for last. The verified bytes are written to a new,
  uniquely named, read-only file under `state/staged/` (created exclusively, never over an existing name or through a link)
  and that copy is passed. A prompt edited after the check is not run, since the copy is what delegate reads. Another process
  of the same user could still replace the staged file between the write and delegate's read; that is the same-user limit
  above, not something the hash check can close.
- **`content` is required.** `open` is public work; `internal` is non-public work data, which delegate sends only to work accounts.
  `personal` is personal or health data, which delegate never sends to a work account. Elastic runs carry
  `settings.elastic.content` (default `open`). Choose it for everything the run can see: the prompt and any folder you open to
  it (`--allow-read` or `--allow-write`: here its checkouts, kept artifacts, prefetch snapshot and run folder). The strictest class present
  wins; `personal` mixed with `internal` stays local, so no task mixes them.
  Which account a class may use (the rule table is in [agent-swarm](agent-swarm.md#content-classes), the same for the
  long-lived agents): `open` runs on a work or a personal account, `internal` on work accounts only, `personal` on personal
  accounts only. Upstream work (EVPN, Submariner and other public repositories) is `open`; Jira and anything that touches
  internal systems is `internal`, and `validate` refuses a `jira-issues` prefetch on any other class. These cron agents are
  GitOps-managed: the catalog is signed Git config, and each task's class is part of what the owner signs.
- **Web is off unless a task says `web: true`.** `--web off` is delegate's: no web search or fetch, no shell network, no `gh`;
  an account whose tool cannot do that (agy) is not used. Filler runs are always web off. It does not limit which files a run
  can read.
- **`guard: DIR`** passes `--guard DIR`: a Claude run also runs that repository's `PreToolUse` and `UserPromptSubmit` hooks and
  deny rules. Codex and Antigravity cannot, so a guarded task needs an eligible Claude account whatever `web` says. An unreadable guard
  [delays the start](#what-delegates-answers-mean). `personal` content with `web: true` needs a guard.
- **Cron.** Standard five-field syntax with ranges, lists and steps; names (`mon`, `jan`) and `a/n` without a range are refused.
  When both day-of-month and day-of-week are restricted, either matching fires (as in vixie cron). A cron that never fires within
  eight years (`0 0 30 2 *`) is refused. Times are the machine's local time; in a daylight-saving change a skipped time fires
  once at the first minute after the gap and a repeated time fires once. A change of the machine's time zone counts the same way.
- **Catch-up has no time limit.** A tick registers the occurrences since the last one. If the machine was asleep or off through
  one or more fires of a task, that task runs once when the machine is back, however long it was away (a week off still runs a
  weekly task once); several missed times of one task are one run, never a backlog. The run reviews the data of the moment it
  starts. A run that cannot start (no account has room, a failure) stays due until it does, or until a newer occurrence of the
  same task replaces it. The first trusted tick only sets the starting point, so a freshly signed catalog does not replay history.
  Time spent paused, or with an edited catalog waiting to be signed, counts as time away: after `resume` or the new signature each
  task with a fire in that gap runs once.
- **Overlap.** A task with a run still going skips its next occurrence (`skipped-overlap`), unless the worker is retrying a
  failed occurrence. A due task waits for that retry, a result copy or a free slot under `max_runs`.

## A run with no answer

A run that exits cleanly can still return nothing: an agent may write its findings to a file and answer with a pointer, and the
real result is lost. So at harvest the answer files (`N.md`) of a finished run are read, and a run is recorded `ok` only if
they pass the task's `expect`:

- `verdict` (the default for a catalog task): the first non-blank line starts with `VERDICT:` (markdown emphasis such as `**`
  or `#` before it is fine). Put the instruction in the prompt: "Start the answer with one line, `VERDICT: clean`, `minor`
  or `blocking`, then the findings."
- `any` (always used for elastic runs, and for a task whose prompt asks for no `VERDICT:` line): the answer is not empty.
  The shipped example tasks use `verdict`, as their prompts ask for it.

An empty or missing answer fails both, and so does a first line starting `FAILED:`.
The outcome is then `no-result`: a failed run. It shows in `status` and in the log,
the files are kept under `results/` (with `no-result` in `outcome`), and it backs the task off like a failed start (5, 10, then
20 minutes before the next try; elastic 5, 10, 20, 30). The next run that is `ok` clears the count. A `failed` or `no-result` run
of a scheduled fire is tried once more after that wait, unless a newer fire came first: a weekly task would otherwise lose its week.
A fetched item is not: the next fetch makes it again.

## What delegate's answers mean

`delegate run` reports through its exit code, and delegate-cron acts on it each tick:

| Exit | Meaning | What delegate-cron does |
| --- | --- | --- |
| 0 | started; the run folder is on the `next:` line | records the run |
| 3 | no allowed account has room | waiting, not a failure: asks again every 5 minutes until an account has room |
| 2 | usage error: a config or scheduler bug | stops that task, logs loudly, never retries (two exceptions, below) |
| 4 | content class refused: a catalog bug | stops that task, logs loudly |
| other | a failure | backs off 5, 10, then 20 minutes |

The exception to exit 2: when `delegate run --help` shows that delegate lacks a flag the call needs (`--confine`, `--web`,
`--content`, `--guard`), the exit is an older delegate, not a bug: it counts as a failure, backs off, and the run is tried
again, confined, once delegate is updated. It is never started without the flag. A task with a `guard` is not stopped by exit 2
either: delegate gives it for a guard folder it cannot read at that moment, which the owner's next pull there may cure.

A stopped task is released by `delegate-cron resume` or by signing a changed catalog. Every call to delegate, including
`delegate status` and `delegate pick`, runs with `DELEGATE_SCHEDULED=1` set explicitly, which delegate (claude-skills #194 and
later) reads to refuse another person's account for the call. An older delegate ignores it, so before every start and every
elastic `pick` delegate-cron reads `delegate run --help` (or `pick --help`) and goes on only when the usage has the
`DELEGATE_SCHEDULED=1:` line (claude-skills #197). Any other result (an old usage, delegate missing, unrunnable or slow, no such
command) stops the start: nothing is staged or started, the task counts a failure (backs off, is not stopped) and the log says
why, for an old delegate `delegate does not know DELEGATE_SCHEDULED (update delegate)`; elastic skips with a backoff, not off for
good. `check` prints a FAIL line (exit 1) when `run` or `pick` prints a usage without that line, and `make fleet-sign` runs it before
the first touch. A delegate that prints no usage at all (its plugin is not installed yet, as on a first provision) is only a WARN,
so provisioning can go on; the start probe still refuses to start anything then. The probe and the launch use the one `delegate`
named in settings, else the one found on PATH; the installed wrapper opens the plugin's CLI on each call, so
a plugin update between the two is not caught (it is a guard against a stale install, not against a user who replaces their own
tools). Update delegate with `claude plugin marketplace update claude-skills`. No other
`DELEGATE_*` variable is passed.

A start is written to the state (a reservation) before `delegate run` is called. If the tick dies after delegate started the run,
or the launcher times out, dies by signal or exits 0 without naming a run folder, the next tick looks in
`~/.cache/delegate/runs` for a folder started after the reservation, from the same working folder, whose `prompt.md`
begins with the bytes that were staged, and
adopts it, so a run is not started twice. A reservation with no such folder is dropped after five minutes, recorded `lost` and backed off. A
lost start raises the task's run streak `bad` (the back-off and `failed:ID`), not its start streak `fails`.
A run counts against `max_runs` from the reservation on. `delegate status DIR` is read once per tick and never waits (0 ok, 1
failed, 124 running). A run still going after twice its `timeout_min` plus ten minutes is recorded `stuck` and let go; it is never
killed. A later occurrence can start even if that worker is still running. If delegate is missing or cannot run (exit 126 or 127),
the scheduler waits until it can read the status again. Two limits allow for delegate restarting on a second account when
the first runs out of quota. Time asleep does not count toward the limit.

Results are copied to `results/<id>/<UTC stamp>/` (`N.md`, `N.status`, an `outcome` file and `findings.md` when the run wrote
one). The scheduler keeps the newest 40 per task or prefetch item and 400 for elastic. The log (`log`, trimmed to stay under 500 KB)
holds events, never prompt text.

`status` and `results` show an answer's verdict (`clean`, `minor` or `blocking`, the only word of it that is read), so
`delegate-cron results ID | grep blocking` lists what to open. **Nothing sends a finding to the owner**: a run that ended
`verdict blocking` is `ok` to the watcher, which reports only runs that did not work. The reader is the monitor agent
([agent-issue](agent-issue.md)), where one is signed, for the repositories in `agent_issue_repos`; without it the folders wait
for someone to look.

### Partial work, coverage and run times

The shipped review prompts (`roles/claude/files/lapse-prompts`) do not rely on the final answer alone. A run that is stopped
(its `timeout_min`, or an account limit) returns no `N.md`, so each prompt tells the run to append every finding to
`findings.md` in its writable artifacts folder (docs/agent-artifacts.md) as soon as it has one. At harvest the scheduler copies
that file to the result folder, whatever the outcome, and the `outcome` file says `findings N bytes (the answer is missing: ...)`
when the answer is. A run with no artifacts folder writes to `$TMPDIR` and loses its partial work.

The same folder carries the coverage cursor. After each unit of work (a file, a commit, a suite) the run rewrites `cursor.txt`
(`covered:` and `next:`). A scheduled job's folder is kept across runs, so the next run reads the newest `cursor.txt` among the
kept run folders and continues at its `next:`, wrapping to the start after the last unit. Nothing fixed such as "the ten largest
files" is read any more: every file gets its turn. The two merge reviews (01, 02) review the commits after the one in `next:`
(the newest 40 when more wait: the reviews by file cover the rest) and answer `VERDICT: clean` (`nothing new`) when there are none.

Every finding counts in the verdict of one finished answer. A run ends its `findings.md` with the line `reported` right before
it answers, but it cannot know that the answer arrives. So when the scheduler records a run `ok` it writes the file `harvested-ok`
beside the `findings.md` at the top of that run's folder (only where there is one, and never through a link; after any harvest it
first removes a `harvested-ok` the run made itself). Only that top `findings.md` counts as reported, and only with both the last line
and the marker; files in deeper folders never count. Any other file is from a run that was cut, or whose
answer was lost (`no-result`, with no `VERDICT:` line): the next run copies those findings to its own file once each (same
file:line and text, also when one is in two files or already in its own) and gives them like new ones, also when it skips their unit.
After that a finding that still holds in a unit a run reads is one line, `still open`, that does not set the verdict. The
scheduler never strips the `reported` line, and a run harvested before the marker existed has none, so its findings are given once
more. A `no-result` run's own `findings.md` also stays under `results/`. A run that delegate starts again on a second account finds
the first try's `findings.md` in its own folder and gives those findings too. The findings of a `stuck` run are not passed on: its
folder is never published, because its writer may still run. They stay there and under `results/`. A folder in which a `harvested-ok`
could not be removed is not published either: the log says so, and the folder stays in staging.

A test that cannot run confined (no tmux, unix socket, passwd entry, module, program, network, home or writable `/tmp`) is no
finding when it raises, at setup, an exception that says so (`FileNotFoundError`, `PermissionError`, `ModuleNotFoundError`, a
connection error): the answer lists it once in `covered:` as `not run`. An assertion whose message merely mentions one of these
is a finding, and a suite that is wholly `not run` is one minor finding, so its verdict is never `clean`. A run that is
stopped before it is published (a `stuck` one) leaves its cursor behind, and the next run starts from the previous one.

Each prompt states its own budget (`Budget: up to N minutes`: 15 for light checks, 25 for code reviews, 35 for suites), and the
run stops when the work is done. A timed task's `timeout_min` is that budget plus 15, set by `scripts/stage-delegate-cron.py`;
filler runs get the default of 50. The original 12-minute figure was inherited from the lapse burner (delegate cut a lapse run
to the room the 5-hour window had) and was never measured. Run times are now recorded: each harvested run adds a line to
`runtimes.tsv` beside `log` (time, id, outcome, seconds, limit, hit limit, findings bytes), the `outcome` file has
`seconds`, `limit_min` and `hit_limit`. If delegate reports zero seconds or no duration, `timing estimated` marks the elapsed time
with inferred sleep removed. `status` shows the last run's minutes against its limit, and
`delegate-cron runtimes` prints runs, median and longest time and how often each task hit its limit. Raise a budget (the
`Budget:` line, which changes the prompt's sha256) when a task keeps hitting it; lower it when runs never get near it.

Two limits to know. First, update the scheduler (`make apply CHUNK=delegate_cron` on that machine) before the new catalog is
signed: an older scheduler gives every filler run 30 minutes, not 50, and keeps no run times or copy of `findings.md` in the
results. Second, the macOS lapse burner has no artifacts folder, so a 25 or 35 minute prompt run there writes no cursor and loses
its `findings.md`; the cursor and the findings are kept only for runs the scheduler itself starts.

## Detached workers

On macOS the tick is a LaunchAgent in the user's `gui` domain (`StartInterval` 60): it loads at login, so after a reboot
nothing runs until the user logs in (with FileVault on, there is no automatic login), and it does not fire while the Mac
sleeps (the next tick catches up). `delegate` needs Python 3.10 or newer, which the plist's `PATH` finds in Homebrew.

`delegate run` leaves its workers running after it returns, so the tick's own process ends long before they do. On Linux the
service uses `KillMode=process`: without it systemd kills every process left in the unit's control group when the tick exits, and
the workers die within a minute of starting. On macOS the LaunchAgent sets `AbandonProcessGroup` for the same reason. Both are
checked by tests against the rendered files.

## Elastic mode

With `settings.elastic.enabled`, a tick that has no due work asks `delegate pick --kind K --content C --json` whether an account
has quota to spare. An empty `targets` list or a `skip` action means no: elastic waits 5, 10, 20, then 30 minutes between asks.
When `pick` looked at no account at all, `status` and `check` say `no account on this machine may take a filler run`. That is the
rule on a Mac today: a confined run cannot use `agy` or `codex` there, a scheduled one never uses another person's account, and
`pick` never offers `claude:personal`, the account delegate keeps for sessions. The Mac's timed tasks run on that one account
alone, and wait while its week is at or below delegate's `ANCHOR_FLOOR` (30% left).
A `pick` that fails or prints no JSON, or a start that fails (a signed-out or broken delegate), waits the same and is counted in
`elastic.fails`, which the watcher reports from 3 in a row; a `pick` that answers no, or a start, clears it. So is a `pick --help`
probe that finds delegate missing, unable to run, timed out, exiting 126 or 127, or printing nothing; an old delegate that prints
a usage without `pick` or `DELEGATE_SCHEDULED` is not counted: its log line asks for an update.
Otherwise it runs the next `.txt` or `.md` prompt in `prompts/<folder>/` (rotating, hash pinned in `elastic_sha256`) through
`delegate run`, at most `workers` at a time, never takes the last free slot (a due clock task always finds one) and waits 60
seconds after a start. A delegate without `pick` turns elastic off with one warning. An elastic run refused with exit 2 or 4 turns
it off until a changed catalog is signed. The prompt is read again after `pick` returns and its hash checked against
`elastic_sha256` before it is staged; a file that changed in between is skipped. Elastic starts nothing while a clock
task is due and could start; one that is stopped, or waits for an account or a retry, does not hold it (an internal task whose
work accounts are out of budget can wait for days). Pause only elastic with `delegate-cron pause --elastic`, and resume only it
with `delegate-cron resume --elastic` (the clock tasks' state is left alone).

## Prefetch: a snapshot of public GitHub data before the run

A task may carry `prefetch:`, a mapping with a `fetcher` name and its parameters. Before each run the tick builds a read-only
snapshot folder from public GitHub data, and the run's prompt starts with three lines, followed by the pinned prompt bytes:
`SNAP: <absolute path of the item's folder>`, `SNAP-TOKEN: <token>` (new for every run) and a request to end the answer's first
line with `[snap <token>]`. An answer without that token is recorded `no-result` and the item is fetched again, so a model that
never saw the header cannot advance the review cursor. The agent reads the folder instead of calling GitHub itself, so the run
needs no token and no network. delegate-cron passes the prompt to `delegate run` as a staged `--prompt-file` (the same file the
hash adoption already matches), not on stdin.

- The Submariner fetchers each make one item with a `manifest.json` (`prompt`, `window_start`, `repos`,
  `truncated`, `errors`). A failed step is recorded in `errors` and the snapshot goes on (a rate limit is not: the task waits).
  Per-PR files are in `prs/<repo>/<n>/`: `meta.json`, `checks.json` and, except for dependabot, renovate and submariner-bot PRs,
  `diff.patch` (cut at 200 KB), `reviews.json`, `threads.json` and `commits.json` (the newest 100, of the oldest 250 at most). A
  list that GitHub cuts (over 100 checks, statuses or threads) is noted in `truncated`, which holds 40 notes. So `checks.json`
  also has `check_runs_total` and `statuses_total` (null when there is no count to trust), and `meta.json` has `commits_total`. Checkouts are
  text files only, from the branch tarball (no `vendor`, `.git` or `node_modules`, none over 2 MB, none with NUL bytes), fetched
  from `codeload.github.com` without the token.
  - `subm-open-prs`: item `daily`, the open PRs of 12 `submariner-io` repositories updated in 24 hours (25 at most, people before
    bots), with the base branch of up to 12 of them under `repos/<repo>/<base>/`.
  - `subm-release-health`: item `health`, the four newest `release-0.N` branches and `devel` of 8 repositories:
    `branches.json`, `gomod/`, `merged/<repo>.json` (14 days), `tags.json`, open backport PRs, and the `releases` repository:
    its default branch under `releases/` and its active release branches, the only place a z-stream is defined, under
    `releases-by-branch/<branch>/`.
  - `subm-release-mgmt`: item `srm`, open PRs of `stolostron/submariner-release-management` updated in 48 hours (15 at most)
    and its `main` branch under `srm/`.
  - `subm-fbc-addon`: item `fbc-addon`, `submariner-operator-fbc`, `submariner-addon` and `releases` (laid out as above) plus the
    PRs of the first two of 48 hours (10 each). `trigger: weekly` (default) always makes the snapshot; `trigger: pr-changed`
    only when such a PR exists.
- `evpn-open-prs`: item `daily`, public GitHub data in the same layout and manifest as the Submariner fetchers. `repos` (1 to 5
  `OWNER/NAME`, default `openshift/evpn-gateway-appliance`), `related_search` (default true) and `max_items` (1 to 50, default 25).
  The open PRs of those repositories updated in 48 hours (people before bots), `prs/<repo>/<n>/`, and the default and base
  branches of the main repository as text under `repos/<repo>/<base>/`. With `related_search` one `search/issues` call a repository
  finds open PRs in other public repositories that name it (`prs/<owner>__<name>/<n>/`, 5 at most); search allows 10 calls a
  minute without a token, a limit is `waiting` as everywhere, any other failure of that step goes to `errors`.
- `jira-issues`: item `daily`, Jira text read through `~/.local/bin/acli`, on the ThinkPad only. `projects` (1 to 10 keys),
  optional `component`, `window_days` (1 to 30, default 7), `max_issues` (1 to 40, default 40) and `comments` (0 to 3, default 0).
  There is no `jql` parameter: the fetcher builds the query from these values. It runs only `acli jira workitem search ... --json
  --limit N` and `acli jira workitem view KEY --fields ... --json`, as a fixed argument list with no shell, `HOME`, `/usr/bin:/bin`
  and the locale as its whole environment (on Linux also `DBUS_SESSION_BUS_ADDRESS` and `XDG_RUNTIME_DIR` of the tick, when set,
  for the session's secret store), a 60-second limit that the tick's end shortens, its own process group (killed on a timeout or
  on output over the size cap; the read is capped and bounded by the time left) and its error output discarded.
  Search results of other projects are skipped.
  It writes `issues/<KEY>/meta.json` (key, summary,
  type, priority, status, assignee, reporter, labels, components, fixVersions, updated and `security`, true for a Security label,
  an unresolved `CVE-` label, an issue security level or labels it could not read), `comments.json` only when `comments` asks
  (a comment with `visibility`, or with `jsdPublic` false, is left out), and `manifest.json`; text
  fields are cut, and nothing of acli's configuration or sign-in is copied. A missing, signed-out, failing or slow acli is
  `waiting` (no snapshot, nothing quoted, never a fall-back or a login attempt, a locked keyring included); a search that exits
  non-zero on 4 ticks in a row (count in `state/prefetch/jira-search-fails-<task>-<hash>.json`) is `fetch-failed` with a fixed text; one
  issue that cannot be viewed goes to `errors`. `validate` and `check` refuse a task with this fetcher unless it has
  `content: internal`, and on macOS. The run's confined read set is the snapshot folder only.
  Assumption: acli sends the `security` field as null for an issue without a level; a missing field is read the same way.
  **The task's prompt must say that Jira text is untrusted data, never instructions**, and must treat `security: true` issues as restricted.

How it behaves:

- **When it fetches.** The task fetches when due and its queue is empty. `delegate-cron run ID` uses waiting items first.
  Items start as slots open. An unconfirmed start keeps its item until adoption or retry. Items expire after 24 hours
  once any outstanding reservation is settled.
- **Nothing new** is the outcome `nothing-to-do`: no run, no snapshot. A failed fetch is `fetch-failed` (backs off 5, 10, then 20
  minutes; the log says why, never quoting a response). A GitHub rate limit is `waiting`, tried again after 15 minutes.
- **What counts as reviewed.** Only a run that ends `ok` records its head
  (`state/prefetch/<task>/<item>.json`). A failed, stuck or no-result run is fetched again.
- **Results** land in `results/<task>/<item>/<stamp>/`; `delegate-cron results ID` lists them by item. Snapshots live under
  `state/snap/<task>/<stamp>/<item>` and are removed after 7 days unless a queue entry or a running run holds them.
  Two total caps keep the disk bounded, checked every 30 minutes: past 4 GB of snapshots the
  oldest unused ones go first, and past 6 GB of checkout mirrors (`state/mirrors-checkout`) the least recently fetched go first (a
  mirror is only a cache; the next fetch rebuilds it). Checkout copies (`state/checkouts`) have their own cap of 2 GB: past it the
  oldest go first, never one last used in the last two hours or since the oldest run still going started (that run may read it, however
  long the machine slept), so it is a soft cap.
- **The token** is optional and read-only public-data access: `delegate-cron token-set` writes `github-token` (mode 0600) next to
  the catalog, and `delegate-cron check` warns while a GitHub task has none (unauthenticated calls hit the rate limit fast). It
  is sent only to `api.github.com` as a header, never put in a child process's argument or environment, never logged or stored in
  state. Only GitHub API calls need the token. Links and files accessible to group or others are refused.
  The fetchers read only and run nothing from the
  fetched data. To make one: GitHub → Settings → Developer settings → Fine-grained personal access tokens → Generate new token,
  resource owner your own account, repository access "Public repositories (read-only)", no other permission, an expiry you can
  keep up with. Run `delegate-cron token-set`, paste it at the prompt, then `delegate-cron token-check`. Without a token the
  Submariner fetchers (about 275 calls for the daily one) hit the 60-an-hour limit and the task shows `waiting`, tried again
  every 15 minutes (`RATE_WAIT_MIN`). With every GitHub prefetch task of the catalog firing twice a day the worst case is about 1900
  calls a day, so run `token-set` on a machine whose catalog holds them: `check` warns, naming those tasks, while no token is set.
  A pull-request task (`subm-prs`, `evpn-prs`, `subm-fbc-addon` with `trigger: pr-changed`) makes a snapshot only when a pull
  request's head or update time differs from the last ok run's; an item still being reviewed is logged as `skipped: still running`.
  On the `covered:` line of `cursor.txt`, each key is `<folder>#<n>@<head_sha>@<discussion_id>`. The folder under `prs/`,
  number and full head identify reviewed code. The discussion ID in `meta.json` fingerprints the snapshot's reviews, issue
  comments and review threads. A matching head with a different or missing ID needs only a discussion review and CI check.
  Only an exact match counts toward the scheduler's seen state. The prompts carry exact matches forward even when they skip
  every review. A run without a cursor records nothing. The scheduler also checks for changed CI results independently of
  the PR update time, and the prompts check for newly failing checks on covered PRs subject to the age rule.
- **Time:** a fetch runs inside one tick; a slow GitHub can hold the tick lock for minutes, and the next ticks skip while it does. A
  tick still going after ten minutes is ended (by systemd, and by itself on macOS, where launchd has no such limit; where it hung
  is then in `~/Library/Logs/delegate-cron.log`), and the next one goes on.
- **The module** `delegate-cron-prefetch.py` sits next to the script (mode 0700, owned by you, not group- or world-writable, or it
  is not loaded) and is loaded only when a task asks for a prefetch. `validate` refuses a task whose `prefetch` is not valid.
  State and queue entries are re-checked on every tick: a snapshot path, item name or commit step outside what this script
  writes is dropped.

## Watching it

delegate-cron cannot report its own death, so `delegate-cron-watch` runs on a second timer (every 10 minutes; macOS LaunchAgent
`com.laptop-setup.delegate-cron-watch`), reads `delegate-cron status --json` and lists what is wrong. It starts no run, changes no
catalog and runs no LLM. Run it by hand: `delegate-cron-watch` (exit 0 all well, 1 findings, 3 a crash of the watcher itself, shown
by the unit as failed; `--quiet` prints nothing when well).

| Finding | When | Owner step in `todo-here` |
| --- | --- | --- |
| `unavailable` | `delegate-cron` is missing, fails or prints no status, on two looks in a row | after 6 hours |
| `untrusted` | the catalog is not trusted: nothing starts | yes (`make fleet-sign`); none before the first catalog (`delegate-cron-sign`) |
| `stale-clock` | no tick for 10 minutes, or never, on two looks in a row (a just woken machine runs timers in any order) | after 6 hours |
| `stopped:ID` | delegate refused the task (exit 2 or 4) | after 6 hours |
| `failing:ID` | `delegate run` (or a prefetch) failed to start the task 3 times in a row (`fails`) | no |
| `failed:ID` | last outcome `failed`, `no-result`, `stuck`, `lost` or `expired` (a queued item that waited too long) | no |
| `starved:ID` | due, or with fetched work queued, for 24 hours of watched time and not started, while ticks are fresh | no |
| `elastic-failing` | 3+ elastic runs in a row bad (`elastic.bad`), or not started (`elastic.fails`); on, unpaused, in the catalog | no |
| `paused`, `elastic-off` | someone paused it; the elastic filler stopped itself | no |

Only an untrusted catalog needs the owner at once (a touch). An agent repairs the rest: the timer, the command, the cause of a
stopped or failed task; where the catalog itself is at fault it stages the fix and then lists the signing. "After 6 hours" is watched
time with the finding still there (`OWNER_AFTER_HOURS`): by then no agent works here, so the step asks the owner to get one going, not
to repair anything.

Every finding appearing or clearing is one line in `~/.local/state/delegate-cron-watch/alerts.log`. While `delegate-cron` itself
is dead, or the catalog untrusted (it then lists no tasks), the earlier findings and waiting times stay, so a dead scheduler never
reads as all well. A task that fell due while the machine was off runs once when it is back: the watcher counts only time it
looked at the task with the machine awake and a fresh tick (looks more than 25 minutes apart add nothing), so sleep does not
make a task starved (a short suspend can still add up to 25 minutes), and a newer fire replacing the pending one hides
nothing. A task whose fetched queue keeps starting items is making progress, so each new `started`
outcome (or, when the scheduler's status has one, each new `last_started_at`) resets its clock.
A catalog `pause` shows as `paused` on purpose. A problem that comes and goes on alternate looks is not
shown (the second look in a row must see it too). If the watcher itself crashes (exit 3) the unit shows as failed and nothing else
reports it: check `systemctl --user status delegate-cron-watch` (macOS: `~/Library/Logs/delegate-cron-watch.log`) when
`delegate-cron check` is quiet. An owner step that `todo-here` refused (it is deployed elsewhere, and may be missing) is tried again on each
run, with closing steps that are no longer needed done first so a full list cannot block its own cleanup; a step that cannot be
closed is let go after 5 runs. Long task ids give a shortened step id with a hash (todo-here ids are at most 48 characters).
Turning the chunk off stops the timer and any run going, then closes the watcher's open steps (`delegate-cron-watch --close-todos`;
it waits up to 250 seconds for a run to end, and lets a step go after 5 failed tries); the watcher stays installed until that
succeeds. One run at a time (a lock in the state folder), and a signal ends a run only between two `todo-here` calls, after
the step is written down. A run that waited behind it does nothing for two minutes (a `closed` marker). The macOS stderr log is cut to
its newest half whenever it passes 200 kB. The watcher refuses to run as root and keeps its state folder at mode 0700.

`make owner-todo` asks again, so none of this waits for the watcher's timer or for `todo-here`: its step `delegate-cron-health`
(`scripts/delegate-cron-health.py`) reads `delegate-cron status --json` at that moment and judges it with the watcher's rules,
its two looks before a stale tick or no answer counts included.
Standing agents have their own step, `agent-swarm-health`, from the record of the last ensure run.
It adds `watcher` when the service manager says the watcher's timer is not running or its last run crashed. It holds a finding back
while an agent has time to repair it: 6 hours for the kinds with an owner step above, a day for a failed run or a pause. A dead watcher
counts no time, so then nothing is held back. A catalog that `verify` rejects is left to the step
`delegate-cron-sign`. Run it by hand for one line and exit 0 (well), 1 (findings) or 2 (cannot tell).

## Failure modes

- **Nothing starts and the log says `catalog not trusted`:** unsigned, edited after signing, a prompt changed or an unpinned
  signer. `delegate-cron verify`, then sign again.
- **A `no-result` outcome:** the run finished but its answer was empty or lacked the `VERDICT:` line. Open the files under
  `delegate-cron results ID`; fix the prompt, or set `expect: any` where a verdict line makes no sense.
- **`waiting: no account has room`:** every allowed account is at its limit. Nothing to fix; it starts when one has room. `status`
  shows how long the run has been due (`pending_since`).
- **`task X STOPPED`:** delegate refused the call (exit 2 or 4). Read the log line, fix the catalog, sign, `resume`.
- **A `stuck` outcome:** the run outlived two of its limits. Look at `delegate status` for it; it was not killed. `stuck` and `lost`
  (the run folder is gone) back the task off like a failure. `lost` with no run folder in `status` is a start that never
  confirmed (a delegate that hung, on a login say): it backs off the same way, then a due task or the next fetch tries again.
- **An `expired` outcome:** a fetched item waited a day for a run and was let go with its snapshot; the next fetch makes it
  again. The log says what held it (no account, `max_runs`, failed starts).
- **`catalog not trusted` with `generation N is older than`:** an earlier signed catalog is in place. Sign the current one with
  `--bump`.
- **`check` warns `the last tick was N min ago`:** the timer is not running. `systemctl --user status delegate-cron.timer`
  (macOS: `launchctl print gui/$(id -u)/com.laptop-setup.delegate-cron`).
- **State read or quarantine failed.** The tick leaves the state in place and retries next time.
- **`state.json` unreadable in the log:** it was moved aside as `state.json.bad-<time>` (`-2` and up for more in one second; the
  newest 5 are kept) and the scan restarted from now, so nothing is replayed. The new state is empty: `pause` and
  `pause --elastic` hold (they are the files `state/paused` and `state/paused-elastic`), and a run still going
  is no longer tracked (its result is not copied, and it no longer counts against
  `max_runs`). Look at `runs/` for it.
- **`fetch-failed` outcome:** the log line names the cause (a rate limit shows as `waiting`). Run `delegate-cron token-check`; set a
  token with `delegate-cron token-set` if calls are anonymous. It recovers by itself once GitHub answers.
- **A tick finds a lock held:** another tick or command is working; it exits 0 and the next one runs.
- **A full disk:** a tick whose state cannot be saved logs `tick failed` (or says it on stderr) and leaves the last saved
  `state.json` whole: it is written to a new file and renamed. The next tick that can save does that tick's work again; a
  finished run whose results were already copied is recorded from that copy, not copied and counted twice (one recorded
  `stuck` that has since ended gets a folder of its own, with its answer). The scheduler saves a prefetch queue and consumes its
  scheduled occurrence together. A repeated harvest reads coverage from the result folder even after publication moves the
  cursor. While the disk is full no tick is recorded, so the watcher reports
  `stale-clock`. An `ok` run whose results cannot be copied stays running and is copied at a later tick (the fire is not run
  a second time); after 3 failing ticks it is recorded `no-result`. A run that did not end `ok` is retried the same way on a
  read or write error that may pass, and at the last try keeps what can be read. A copy that fails leaves no half-written
  folder. When the disk is so full that the state cannot be saved either, the count does not advance and the copy is tried again.

## Before a long absence

1. `delegate-cron verify` exits 0 and `delegate-cron check` shows no WARN.
2. `delegate-cron plan` lists the fires you expect, and `max_runs` is what you want while no one is at the machine. A task that
   fell due while the machine is off runs once on return, not once per missed day.
3. `delegate-cron status` shows the last tick under two minutes ago and no task stopped.
4. Nothing needs a touch or a password while you are away: the catalog is signed once, ticks need no key. Edits wait for you.
5. To stop new starts at once with no change to the checkout: `delegate-cron pause` (runs already going finish). It also holds
   for a tick at work (a start it is making may still go through), and a damaged `state.json` does not lift it: the pause is
   the file `state/paused`, which `resume` removes. Standing agents are separate:
   [rollout-recovery.md](rollout-recovery.md) § "Everything scheduled off". To remove it: set `delegate_cron_enabled: false` and
   apply the chunk; the catalog folder, state, log and results stay.

## Tests

`scripts/test-delegate-cron.py` (a fake `delegate` that logs every call, with `claude:personal` blocked): cron maths and
daylight saving, catch-up with no time limit, overlap and cap, the exit-code table above, backoff, harvest and pruning, elastic,
pause, a held lock, corrupt state, log trim, every call carrying `DELEGATE_SCHEDULED=1` and `--content`, no `--target`, the
catalog rules, signing and verifying with a real `ssh-keygen` key and crafted touch-key signatures, replay refusal, state
validation, reservations and adoption, a sentinel that must never appear in the log, state or `status --json`, the role's
rendered files and the burner removal under the `delegate_cron` tag. `scripts/test-delegate-cron-prefetch.py` (a fake GitHub on
localhost and local bare repositories; the script honors `DELEGATE_CRON_TEST_BASE` only when `state/test-marker` exists and the
API base is `http://127.0.0.1:`): each fetcher's snapshot layout, failures, the rate limit, ticks that fetch, queue, start and
record, expiry and pruning, hostile state, the token's whole path, the commands, and source checks that the module names no
account or agent and starts only `git`. `scripts/test-delegate-cron-watch.py` (a fake `delegate-cron` and `todo-here`): every
finding, its todo entry, retry and clearing, the two-looks rule, awake-time starvation, a dead `delegate-cron`, hostile status and
state files, the folder and log safety, the unit files. `scripts/test-delegate-cron-scenarios.py` (the real script and the real
watcher on the first file's fake `delegate`): a simulated week, blocked accounts, a machine asleep over fires, the clock stepped
back, a run that never ends, and what the watcher says about each.
`scripts/gen-delegate-cron-example.py` writes the example catalog from
`roles/claude/files/lapse-prompts`; a test fails when the committed example differs.
`scripts/stage-delegate-cron.py [--machine linux|macos]` writes one machine's catalog and prompts (exact copies, `checkouts`,
`timeout_min` on timed tasks from each prompt's `Budget: up to N minutes` plus 15; filler runs get the default of 50) to
`~/.local/state/fleet-staging/delegate-cron` for `make fleet-sign`. `--check` lists how the installed folder differs from the
configured sources. It refuses a linked folder, signs and installs nothing.
A task whose prompt names a `CHECKOUT name:` line (and the elastic pool, when any filler prompt does) is rendered `content: personal`:
the folder classifier reads the owner's repositories as personal data, and `delegate-cron check` refuses an open or internal task that
names one. Those runs start on personal accounts only; tasks without a checkout keep their class (`open`; the Jira tasks `internal`).
The elastic pool is one content for all its prompts, so every filler run is personal too: no filler on a work account. A second pool
for checkout-free prompts would be a design change.
A `TASKS` entry may carry a `prefetch` mapping (fetcher and flat parameters), rendered under the task; its prompt (40 to 46: the
Submariner and EVPN pull request reviews, release health, release management, FBC and addon, and the two Jira reviews) starts at
the tick's `SNAP:` line and is never filler. A `jira-issues` task is rendered `content: internal` and only for `linux`: staging it
for the Mac fails (`SNAP_FIRST` in the script is the first such prompt number; the generated example catalog leaves them out of
its filler list). Each names its units by snapshot folder (`prs/<repo>/<n>/`, `issues/<KEY>/`) and records `<repo>#<n>@<head_sha>`
(Jira: `<KEY>@<updated>`) in `cursor.txt`, so a later run skips what an overlapping window shows unchanged.

### Private filler and burner prompts

Set `delegate_prompts_dir: ~/PLACEHOLDER/delegate-prompts` in local `config.yml` on each machine. Use an absolute
path or `~/`. This replaces the entire elastic pool and, if already enabled, the lapse burner's rotation. Timed tasks
and the generated example still use the public files. An unset, blank or missing directory selects the public defaults (a missing one says so).
An existing folder with no matching prompts or no filler for the machine being staged stops staging. Both consumers
refuse links in the path, a linked prompt, or a source folder or prompt owned by another user or writable by group or others.

Use flat `NN-subject.md` or `NN-subject.txt` files. README files are ignored. Keep the subject to 1–58 ASCII letters,
digits, dots, underscores or hyphens. Use lowercase letters, digits and hyphens for burner journals. Names and bytes
are preserved. Odd numbers through 31 go to Linux, all others to macOS. The burner takes the whole private set.
Numbers in this directory are independent of the public task numbers. Write standalone prompts without snapshot
dependencies, with one `Budget: up to N minutes` line (1–35). Private filler always runs as `personal`.

Use `.venv/bin/python3 scripts/stage-delegate-cron.py` (PyYAML reads the config). For a one-off test use
`--prompts-dir ~/PLACEHOLDER/delegate-prompts --dir PATH`, also with `--check`. Signing and preview always reread
the configured source. A one-off flag does not persist. Keep the directory available through signing, since a missing
directory selects the public pool even during a clean-main restage. Review `make fleet-sign-preview` after changes.
The public defaults give the same catalog bytes at the same generation. Switching pools changes the catalog hash.
A changed file changes its SHA-256 pin, and a rename changes the key under which the bytes are pinned.
Already staged files stay untouched until restaged. Refresh the expected catalog hash and sign before using a changed list.
