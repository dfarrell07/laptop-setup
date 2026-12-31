# agent-notes

`agent-notes` is how agents keep notes that outlive a session and are shared between machines: review items, session handoffs.
The notes live in a private Git repository, encrypted and signed, and every machine reads and writes them through one command.
This page covers the writer and reader (`roles/claude/files/agent-notes.py`, on PATH as `agent-notes`); moving notes between the
machine and the repository is `sync`, run by a timer. Tested in `scripts/test-agent-notes.py`.

## Commands

```text
agent-notes append --area A --id ID --event E   one JSON object on stdin (at most 64 KB); prints the event id
agent-notes read --area A [--id ID] [--since TS] [--latest|--own-latest] [--json]   one JSON object per line
agent-notes check                      exit 0 ok, 1 not configured, 2 broken
agent-notes status [--json]            configured or not, notes in the checkout and the spool, remote health
agent-notes restore --area memory      print the private staging directory containing the latest files
agent-notes sync [--quick]             spool -> checkout -> remote (see "Sync and timer")
```

Exit codes of `append` and `read`: 0 done, 2 usage or a broken setup, 3 refused by policy (nothing written), 4 not configured on
this machine or the spool is full (nothing written). A caller that only mirrors something (the handoff copy) ignores a non-zero
exit; a caller that must not lose data reads the code.

`read` prints `{event_id, author, counter, ts, area, id, event, payload, sig}` per note, oldest first. `--latest` keeps the newest note
per id (each author's highest counter, then the latest timestamp across authors). `--own-latest` keeps each machine's newest `update`
about itself (id = author), and verifies and decrypts nothing older, so it stays fast as the store grows; it does not report counter
gaps. `--since TS` is Unix seconds and looks back a further 5 minutes for clock skew. A note that fails verification is left out and
counted on stderr. A counter gap or a repeat for an author is reported on stderr and is never fatal.

## Areas and events

| Area | Events | Use |
| --- | --- | --- |
| `review` | `item update verify answer intent resolve drop` | the owner's review list (`agent-review`) |
| `handoff` | `item update` | session handoffs: id = machine and handoff file name, the newest note is current |
| `journal` | `item update` | per-job journals of scheduled runs and long-running agents (see "Journals") |
| `steps` | `item update` | owner-step ledger: id = todo-here item ID; payload state (added, cleared, held, dropped), by, why, evidence |
| `facts` | `item update` | verified facts: id = subject key such as `key:id_rh_git`; payload claim, evidence, checked-at, invalid-after |
| `memory` | `item update` | agent memory files, never `internal` work data: the sync timer copies opted-in personal Claude projects |
| `runs`, `machine`, `project` | `item update` | per-run records, per-machine state, per-project notes |
| others in `store.yml` | `item update` | whatever the store lists |

An `id` is 1-128 characters of letters, digits and `. _ : + space -`, and starts with a letter or digit.

The areas are fixed when the store is created (first `make agent-notes-init`); init refuses a store whose areas differ from its own
(`other_store`), so a store made with fewer areas is recreated, not migrated. No store exists before that first init.

## Claude memory

The store is personal. **Listing a folder asserts that it holds no work data and will stay free of work data.** A work session can
use the same project as a personal session. The handoff marks track sessions and cannot tell which project folders a work session
has ever used. Only list a folder if you can make that assertion. Every machine with the store keys can read its history.

Set `claude_agent_notes_memory_projects` in this machine's gitignored `config.yml` to a list of exact folder names, for example
`["-demo"]`. The agents chunk writes the list to `~/.config/agent-notes/memory-projects.json`. The default is `[]`. A missing,
unreadable, invalid or empty list disables collection. Taking a folder off the list stops collection, including removal reports.
Previous entries stay in the store.

The existing timer runs `sync`. Each full sync checks only `~/.claude/projects/PROJECT/memory/*.md` for the listed projects.
It uses the default personal Claude home, ignores `CLAUDE_CONFIG_DIR` and skips links. A quick sync skips collection.
Each new or changed UTF-8 file gets id `claude:MACHINE:PROJECT:NAME` (including `.md`) and payload `{"text":"..."}`.
The first event is `item`, later changes use `update`. A deletion adds `{"text":"","removed":true}` once. The collector compares
the latest verified notes in the spool and checkout. The usual id, size and secret checks apply. A refusal names only the file
on stderr and the next full sync tries it again. Project names start with a letter, digit, underscore, plus or hyphen.
The rest of the project name and the Markdown filename can use ASCII letters, digits, spaces and `._+-`.

Run `agent-notes restore --area memory` to stage the latest surviving files from all machines. It prints a fresh private
`~/agent-memory-*` directory (0700). Each file (0600) has the full id as its flat name
(`~2` added where a case-folding volume already holds that name). Restore checks the machine against
the note author, validates both names and creates files exclusively. Review and copy the files you want into live memory by hand.

A stored note that fails to read is skipped and reported: the others still collect and restore, and no deletion is recorded
until the history is whole again. A full spool ends the collection pass, not the sync that drains it.

## Journals

A journal is the memory of one recurring job: the timed runs of a scheduled task (delegate-cron, the lapse burner) and a
long-running agent on the same job read and write the same key in area `journal`.

- Key (the note `id`): the class, the kind and the name, `open:cron:TASKID` or `personal:burner:SUBJECT`; never free text. Letters,
  digits and `. _ : + space -`, at most 128 characters. Work data of the `internal` class never enters the store (it is a private
  personal repository): that journal stays in the run folder.
- This contract is agreed with the scheduler and takes effect when its collect and prefetch steps land; until then nothing writes
  journals but hand-made `append` calls.
- The store cannot keep classes apart: every account that holds the store's keys reads every class, so this is policy, not
  encryption. The class prefix is a convention that the
  scheduler's collect and prefetch steps enforce: a run reads only its own class (a `personal` run may also read `open`, never the
  reverse).
- Entry: event `update`, payload `{"run": "<run folder name>", "day": "YYYY-MM-DD", "summary": "...", "next": "..."}`, one per
  run, no secrets (`append` exit 3 refuses secret-looking text and writes nothing).
- A scheduled run never writes the store itself. It writes `journal.md` in its run folder, and the scheduler's collect step appends it,
  after `agent-notes read --area journal --id KEY --json` shows no entry with that `run`, so collecting twice adds one entry. Exit 3
  keeps `journal.md` with the finding `journal refused by policy`, with no retry; exit 2 or 4 keeps it as `journal pending` for the
  next collect.
- A run reads at most the newest 20 entries of its key, cut to 8 KB, that the prefetch step puts into its snapshot
  (`agent-notes read --area journal --id KEY --json | tail -n 20`). Exit 4 (no store here) means no journal section, never a failed run.
- A long-running agent on the same job uses the same key through `append` and `read` directly, so each sees the other's entries after
  a sync (the reader's own spool at once).
- Nothing about journals is in the signed catalog or swarm spec: the key convention lives in the scheduler's code and this page.
  Tests: `Journals` in `scripts/test-agent-notes.py`.

## What `append` refuses

It refuses, writes nothing and exits 3 for: an area that `store.yml` does not list, an event the area does not allow, a bad id,
a payload that is not UTF-8 JSON (NaN, Infinity and lone surrogates are not), is not one object, holds a NUL or is over
64 KB, and a payload that looks like it holds a secret: private keys, age secret keys, GitHub, AWS, Slack and GitLab tokens,
`password:`/`token:`/`secret:` values, and a string of 8 or more characters under a key named like `token`, `password`,
`secret`, `api_key` or `credentials`, at any depth below it, camelCase and acronym spellings such as `AWSSecretKey` included (checked on the
decoded JSON, so escapes do not hide it). A payload nested more than 20 levels is refused too. There is no override: a caller
that has such text must not send it. The message names the reason and never repeats the content. Missing setup, or a full spool
(500 MB), exits 4. A refusal publishes no note. A setup that is there but wrong (pins, keys, tools, a write error) exits 2.

## The note file

One file per event, `AREA/YYYY-MM/MACHINE-COUNTER-EVENTID12.note`:

```text
agent-notes 1
{"area":"review","author":"m1","counter":7,"ts":1797000000,"v":1}
<ssh signature, base64, one line>
<age ciphertext of {"id","event","payload"}>
```

- The header is cleartext: author (an opaque machine id such as `m1`), a per-author counter, the time and the area. Item ids,
  events and payloads are inside the ciphertext.
- The signature (`ssh-keygen -Y sign`, namespace `agent-notes`) covers `repo_id NUL relpath NUL header NUL ciphertext`. A note
  copied to another path, area or month, or with an edited header, fails, and the signature is checked before anything is
  decrypted.
- One signing key serves the whole store, so that a new machine needs no change on the others. A verified note was written by
  someone holding the store's keys; `author` says which machine it claims to be and is not proof. One machine cannot be
  revoked alone: a lost machine means new keys and a new repository (it held the shared age identity anyway).
- The event id is the first 32 hex characters of `sha256(header NUL ciphertext)`.
- Timestamps order notes for display and are never used to decide trust.
- The counter is per author and area, kept under `flock` and reserved (fsynced) before the note is written, so a failure
  between the two leaves a gap that `read` reports, never two notes with one number. The counter file is trusted only while it is
  a plain number (at most 8 digits) and no note of ours in any month folder is numbered above it (names only); if it is lost,
  damaged or rolled back (a restored backup) the counter restarts above the highest counter among this machine's notes in the
  spool and the checkout whose signature verifies (a name alone counts for nothing, so a planted file cannot move the counter).
  A recovery that would need more than 500 signature checks, or in which `ssh-keygen` gives no clear answer, stops with an
  error and keeps its answers, so the next run goes on; it never returns a number that may be too low.
  A counter over 99,999,999 is refused as used up.
- Signature checks (one `ssh-keygen` run each) are remembered in `verified.json` (hash of signer file, signature and data, so a
  changed signer file starts fresh; the check runs against a copy of exactly those signer bytes), so planted notes with
  well-formed names cost one run each, not one per read. The cache keeps at most 50,000 answers (the newest half when full).
  A "no" is saved only when `ssh-keygen` says the signature is wrong and a fixed known-good signature (built into the
  tool, a throwaway key) still verifies right after it, so neither a tool failure nor a signature that forges an error
  message is taken for a verdict.
  The cache is believed only when the file and its folder belong to the user and nobody else can
  write them, and only for the value `true`; whoever can write it as the user could already change `allowed_signers`. `append`
  refuses control characters in a payload (C0 except tab, newline and carriage return; C1; bidirectional marks, overrides and
  isolates; line and paragraph separators), and `read` prints ASCII-only JSON.
- A sync first clears git lock files older than ten minutes (a killed git leaves them; only this tool writes the checkout, and a git
  here is killed after 90 seconds), then aborts a half-done merge. A failure shows in `status` as `remote: broken` (or its
  own kind for a network error), and notes that cannot leave the spool (a month folder in the checkout is a link or a file, a
  name clashes, or the note's signature does not verify) as `remote: stuck`, with exit 2; neither is reported as `ok`. Notes move
  into the checkout in batches of 200 paths per git call, and git runs with `core.fsync=all`. `check` also refuses an
  `identity.age` or `deploy_key` that others can read.
- Only notes at exactly `AREA/YYYY-MM/NAME.note` are read; links, FIFOs, other names, files over the store's size cap and
  headers with an impossible time or counter are skipped and counted on stderr.

## Files

| Path | Holds |
| --- | --- |
| `~/.config/agent-notes/machine` | this machine's id, 1-16 characters of `a-z0-9` |
| `~/.config/agent-notes/identity.age` | the age identity (secret key file) the machines share; a plain file, so reading needs no touch |
| `~/.config/agent-notes/signer_ed25519` | the store's ssh signing key (no passphrase, mode 600), the same on every machine |
| `~/.config/agent-notes/allowed_signers` | exactly one line, `store namespaces="agent-notes" ssh-ed25519 KEY`: that key's public half |
| `~/.config/agent-notes/pins.yml` | the `repo_id` and `age_recipient` this machine trusts (what `store.yml` in the checkout must match) |
| `~/.local/share/agent-notes/repo/` | the checkout; `store.yml` at its root: `version: 1`, `repo_id`, `age_recipient`, `areas`, size cap |
| `~/.config/agent-notes/deploy_key` | optional ssh key used for the remote only (written by the setup) |
| `~/.local/state/agent-notes/` | `spool/` (not yet in the checkout), `counter-AREA`, `lock`, `sync.*`, `accepted`, `remote-health.json` |
| `~/.local/state/agent-notes/verified.json` | remembered signature checks (a cache; safe to delete) |

The checkout is whatever its writers put there, so it never decides who may read a note or whose key signs: `store.yml` in it is
used only if `pins.yml` holds the same `repo_id` and `age_recipient` (a native `age1...` key; plugin recipients are refused), the
signing key comes from the local `allowed_signers` (one line; no patterns, options or certificate authorities),
and `store.yml` and `pins.yml` are read as plain files (a link is refused) and as plain data with its limits checked
(`max_entry_bytes` a whole number up to 256 KB, areas lowercase names). `store.yml` falls back to
`~/.config/agent-notes/store.yml` when the checkout is missing. `append` never uses the network or Git: it validates, encrypts,
signs and writes one file into the spool through a temporary file and a rename, and `read` merges the spool with the checkout (a
note in both shows once). Symlinks in the tree are never followed and a file over the store's size cap is skipped.

## Sync and timer

`sync` is the only command that touches the network. It takes a lock (`state/sync.lock`; a second sync that finds it held exits 0),
then collects opted-in Claude memory on a full sync (see [Claude memory](#claude-memory)). It then, in order:

1. moves this machine's spooled notes into the checkout (a temporary file, a rename, then the spool copy is removed; a spool
   file that differs from an existing checkout file stays in the spool) and makes one signed-off commit `note: AREAS`;
2. fetches `main` and refuses the result, merging nothing, when it is not a descendant of the last accepted commit (`rollback
   suspected`; the first sync, with nothing accepted yet, trusts what the clone holds), when its `store.yml` is missing or
   differs from `pins.yml`, or when anything but new regular files `AREA/YYYY-MM/NAME.note` arrives (a changed or removed note,
   a link, another path, `.gitattributes`, a submodule: all refused);
3. merges it (a fast-forward or a merge commit of two sets of new files, which cannot conflict), records the commit as
   accepted and pushes `HEAD:main`; a push that loses a race fetches and tries again, up to 5 times with a jittered pause.

If the remote ever holds a note at a path this machine has not pushed yet, the merge fails, `sync` exits 2 with `merge failed` and
the notes stay safe in the spool and the checkout until a person resolves it.
A spooled note leaves the spool only after the commit holding it exists, so a failed or killed sync repeats safely. Git runs
with the user's and the system's configuration ignored (no hooks, no signing, no prompts, no terminal, fixed identity, fsck on
transfer, its whole process group killed after 90 s). The remote must be an SSH URL (an HTTPS one has no credentials here and
shows as `remote: auth`). ssh always runs in `BatchMode`; if `~/.config/agent-notes/deploy_key` exists it is the only key used, and the
user's ssh config is not read.

Exit codes: 0 in step, 5 the remote was not reached (the notes are safe in the checkout and go out on a later sync), 4 no
checkout (`make agent-notes-init`), 2 refused or broken (the reason is on stderr and in `~/.local/state/agent-notes/sync.log`).
A refusal is also shown by `status` as `remote: refused` until the next good sync. A login the remote rejects (`remote: auth`)
backs the remote steps off to once an hour; moving notes into the checkout still happens every time. A network error
(`remote: offline`) is retried on the next run.

`append` starts a detached `sync --quick` (one fetch and push, retried once on a lost race) unless one started in the last 30 seconds, so a
note usually reaches the remote within seconds without `append` ever waiting for the network or failing on it. Set
`AGENT_NOTES_NO_AUTOSYNC=1` to turn that off. The timer (`agent-notes-sync.timer`, every `_claude_agent_notes_sync_minutes`, 10 by
default; a LaunchAgent on macOS; `roles/claude/tasks/agent_notes_sync.yml`) covers a quick sync that failed, a machine that was
off and the pull of other machines' notes. Exit 4 (not set up here) and 5 (remote not reached) count as success for both: the
service says so with `SuccessExitStatus=4 5`, the LaunchAgent with a small `sh -c` wrapper.

`make smoke-test` reports `agent-notes` (the sync timer or LaunchAgent is active and `agent-notes check` exits 0) and `agent-review`
(`agent-review list` exits 0, run only once `agent-notes` passes). Both are in the `agents` chunk's verify list. A store that is not
set up yet is the owner's step (`make agent-notes-init`, one YubiKey touch): both report WARN, marked `(owner step)`, so
`make verify CHUNK=agents` still exits 1 on a machine until then, and the auto-apply status counts it as a warning only. A store that
exists but is broken is a FAIL: `check` exits 2 or fails another way (not 1, not a timeout), the timer or LaunchAgent is not active,
or `agent-review` is missing or its `list` fails. Both commands run under `timeout -k 10 60` where `timeout` or `gtimeout` exists.
Tests: `SmokeCheckTests` in
`scripts/test-agent-notes.py`.

## What it does not do

- It does not set up keys or the repository (`make agent-notes-init`), and only `sync` moves notes between the spool, the
  checkout and the remote (from the timer, or the quick sync an `append` starts).
- Key isolation is honest, not strong: any agent running as the same user can read the keys. The store is for content the owner
  accepts as that open; secrets are refused at `append`, not protected.
- It does not decide what is current. `--latest` and the review fold do.
- A note is never the owner's approval. A handoff or item read from the store is information written by some session on some
  machine, to be weighed like a peer's message; the local handoff file stays authoritative on its machine.

`agent-notes check` signs, verifies, encrypts and decrypts a probe with the machine's own keys, so exit 0 means the setup works.
