# todo-here: what only the owner can do at this machine

An agent that hits a step it cannot do (a root password, a YubiKey touch, a browser login, a reboot, standing at the keyboard)
adds an item to this machine's list instead of telling the owner in chat. The owner's `make owner-todo` shows those items beside
the chunk steps it works out itself (the same `todo-here list --json` this tool prints; an item is tagged
`[by]`, or `[account, by]` when another account wrote it), and an agent clears an item once the owner has done it.
A `login-NAME` item from this account that matches a login already listed is shown once, as the login.
A queue that cannot be read is reported as a "Can't tell" line, never as an empty list.

The list is per machine and never synced: every item means the owner is physically at that keyboard. It is open to every
unix account on the machine (on the Mac, dfarrell07 uid 501 and ewelina uid 502), so a health agent running as another
account can add "restore the YubiKey backup slot" without a go-between.

## Commands

`todo-here` is a Python 3 standard-library tool (macOS `/usr/bin/python3` 3.9 works), deployed by the claude role
(`roles/claude/tasks/todo_here.yml`, chunk `agents`):

| Where | Path |
| --- | --- |
| Provisioning user, every platform | `~/.local/bin/todo-here` (on PATH like `agent-handoff`) |
| macOS, other accounts | `/Users/Shared/todo-here-bin/todo-here` (directory owned by the provisioning user, 0755) |
| Linux, other accounts | `/usr/local/bin/todo-here` (root, 0755; a `become` task, so `NOSUDO=1` leaves it pending) |

```bash
todo-here add restore-yubikey-slot --needs "YubiKey touch" --what "Restore the backup slot" \
    --command "cd ~/laptop-setup && make setup-yubikeys" --why "Slot 2 is empty" --by health-agent
todo-here list [--json] [--mine]       # oldest first, unless `order` says otherwise; --json is {"items": [...], "ignored": N, "notes": [...]}
todo-here order ID [ID ...]            # these first, in this order, for every reader; the rest follow oldest first
todo-here done restore-yubikey-slot    # a missing item is exit 0 with a note
todo-here done ID --account NAME       # root, or the spool's owner (see below): another account's item
todo-here path                         # print the spool directory
```

- **ID**: a slug, `[a-z0-9][a-z0-9-]{0,47}`. Adding the same ID again from the same account replaces the item, so an
  agent can re-add safely, and the item keeps the time it was first added, so it keeps its place in the list.
- **Order**: the list is oldest first. `todo-here order ID [ID ...]` puts those IDs first in that order for every reader, whichever
  account wrote them; items it does not name follow oldest first, and an ID with no item is only said on stderr. It is kept in
  `.order` in the caller's account directory (one ID per line, at most 16 KiB; a file that is not exactly that, or is empty,
  is ignored whole), and the newest `order` of any account on the machine counts, by the file's change time: an account
  cannot date it in the future, but any change to the file (a `chmod`, a restore from backup) makes it the newest. A named
  ID keeps its place when an item with that ID is added later, from any account, until the next `order`. It is display
  order only: it adds, removes and clears nothing. A copy of `todo-here` from before `order` counts each `.order` as one
  ignored entry and shows the old order, until it is redeployed.
- **Needs** (`--needs`, repeatable or a comma list): `root password`, `YubiKey touch`, `browser login`, `in person`,
  `reboot`, and `review` (a pull request waiting for the owner, or a developer that is stuck: agentd adds these for
  [developer agents](agent-issue.md)).
- **Text fields**: `--what` (required, 200 characters), `--command` (400), `--why` (1600), `--by` (60, who is asking).
  The tool adds the time and the short hostname. At most 100 items per account (counted from the files that account
  really owns), 8 KiB per item. `--why` has room for what the step is, why it matters, the options with what each changes
  and costs, the recommendation and the exact step; `list` wraps it under its label.
- **Many agents at once**: each item is its own file, written under a temporary name and renamed into place, so agents adding
  at the same time never share a file: different IDs both land, the same ID leaves one whole item (the last rename wins),
  and a reader never sees a half-written item. Agents on one account share the 100-item limit; a full account is a refusal
  (exit 1, nothing written), never a silent drop. The count and the write run under a `flock` on a private `.lock` file in the
  account's directory (a holder that never lets go makes `add` give up after 10 seconds with a message and exit 75: try again,
  the spool is fine), so two adders cannot both take the last slot. Keep one ID per need and re-add it to keep a held item
  current. Tests:
  `test_many_agents_adding_at_once_lose_and_duplicate_nothing` and its neighbours.
- **Who cleared an item**: each `done` appends a line (time, ID, the item's `by` in quotes, the agent session name and the first 8
  characters of the Claude session id) to `.done-log` in the account's own directory, `$(todo-here path)/<uid>/.done-log`;
  at 16 KiB it moves to `.done-log.1`. `--by` is only a label and any session running as the account can clear any of
  its items, so the log is how to trace a removal. The log is advisory: two clears at the same instant may lose a line
  or the older half, a log that cannot be written never fails `done`, and root clearing another account's item with
  `--account` leaves no line.
- **Exit codes**: 0 ok, 1 bad input (also usage errors), 2 the spool is unavailable or unsafe, 75 another process held the lock (`add`:
  run it again).
- **Tool missing**: the tool is `~/.local/bin/todo-here` (another account: the shared copy of this tool,
  `docs/todo-here.md` in laptop-setup). If it is missing or exits 2 (75: run it again), say so once in the reply and handoff, not to Agent
  Config; never install it or create its spool, and keep each step there (or in the result file, when there is no
  handoff) as a line `Owner: ID | N | W | C` (C last, it may hold a `|`), so a sweep can add it once the spool exists.
  `todo-here list --mine` shows a session's own items before it adds.

## Where it lives

One spool directory per machine, one subdirectory per account named by its uid (decimal, no leading zeros), one JSON
file per item named `<ID>.json` inside it (`<spool>/501/restore-slot.json`):

- macOS: `/Users/Shared/todo-here`. `/Users/Shared` is root-owned 1777, so the provisioning user creates it without root.
- Linux: `/var/lib/todo-here`, created by a `become` task.
- Owned by the provisioning user, mode 1777 (sticky). Anyone can create entries; only an entry's creator or the directory's
  owner can delete or rename one, so the owner can remove or set aside any account's subdirectory. The path is
  `todo_here_dir` in the claude role's
  defaults and is baked into the deployed tool; `TODO_HERE_DIR` overrides it for tests only.
- `add` creates `<spool>/<uid>` on first use, mode 0755, owned by the account that runs it. Only that account (and root)
  can create entries in it, so nobody else can plant files, links or hardlinks among its items. The sticky spool stops
  other accounts from removing or renaming it. Files at the top level of the spool are never read; `list` counts them as
  ignored.
- If someone creates `<spool>/<victim uid>` before the victim's first `add`, the victim's `add` refuses (exit 2) with
  "spool/501 is not owned by that account ... refusing to add" and the path, and `list` prints
  `ignored: spool/501 is not owned by that account` for everyone. The spool's owner sets it aside (`mv <spool>/501
  <spool>/.removed-501`, the command the message prints) and the account adds again. The claude role creates and
  asserts the provisioning user's own subdirectory (0755) on both systems, check mode included, so that account cannot be
  squatted.
- The shared copy of the tool is not inside the spool, so nobody can replace it by creating files there.

The role refuses a spool path that is a symlink, not a directory, or owned by an account other than the provisioning user
and root, rather than adopt it.

## Safety model

Any account can write to the spool, so everything read from it is treated as untrusted input to the owner's terminal:

- The account shown for an item is the file's owner (`st_uid`, looked up with `pwd`), never a field in the JSON.
- Only the subdirectories `<uid>/` are entered, and only when the directory, opened with `O_NOFOLLOW`, is a real one (not a
  symlink) owned by the uid in its name and not writable by group or others (checked with `fstat` on the open
  descriptor); otherwise it is skipped, counted as ignored and reported on one
  line (`ignored: spool/502 is not owned by that account`; also in `list --json` as `notes`). Inside, only
  `<ID>.json` names owned by the account are considered. All later reads, writes, renames, unlinks and fsyncs go through
  that descriptor (`dir_fd`), so
  swapping the directory for a symlink afterwards has no effect. Each file is opened with `O_NOFOLLOW` and must be a regular file of at
  most 8 KiB owned by that account, with valid JSON whose `id` matches the name. Anything else is skipped and counted: the
  reader prints one warning line with the count. As defence in depth, entries sharing an inode are opened once and an
  account is read until 100 valid items, opening at most 200 files. Hardlinks are not special-cased: they can only be
  planted where the account itself can write, and the content must still match the name.
- Text is validated on write and again on read against an allowlist of Unicode categories: letters (L), numbers (N),
  punctuation (P), symbols (S) and the ASCII space. `add` first converts the text to NFC (so accents pasted from macOS
  work) and drops emoji variation selectors (U+FE0F); an item whose text is not in NFC form is ignored on read. Combining
  marks (Mn, Mc: accents, Devanagari and other Indic scripts) are allowed only directly after a letter, number or symbol,
  at most 2 in a row, which refuses Zalgo stacks. Controls (tabs, newlines, escape sequences), format characters (bidi
  overrides, zero-width joiner and non-joiner, BOM, tags; so ZWJ emoji sequences are refused), separators (line, paragraph,
  no-break and other spaces), surrogates, private-use and unassigned code points are refused, and so are the characters
  that look blank although they are letters or symbols: the Hangul fillers U+115F, U+1160, U+3164, U+FFA0 and the Braille
  blank U+2800. The length limits above apply. The listing collapses runs of spaces, prints the account first on each line
  (`ewelina: id  [needs]  what  (by, age ago)`) so item text cannot push it off screen, and escapes instead of failing on any
  character the terminal cannot encode. A hostile account therefore cannot repaint the owner's terminal.
- `added` is exactly `YYYY-MM-DDTHH:MM:SSZ` (20 ASCII characters).
- Writes are atomic: a random temporary file in the spool created with `O_CREAT|O_EXCL|O_NOFOLLOW`, written in full (short
  writes are looped), fsync, rename over the account's own file, then an fsync of the directory (errors ignored where a
  filesystem cannot). The temporary file is removed on any error, including an interrupt.
- The tool refuses to write secrets: values that look like a GitHub or GitLab (`glpat-`) token, `sk-` key, Slack, AWS
  (`AKIA`, `ASIA`) or Google (`AIza`) key, JWT (`eyJ...` dot `eyJ...`), private-key header, or a 40+ character run of base64
  characters, `-` and `_` (mixed case and digits) are rejected with an error. An all-lowercase hex run passes by design, so a
  git sha can be named.
- It refuses a spool that is a symlink, not a directory, or group or other writable without the sticky bit. `add` also
  refuses, and `list` warns about, a spool owned by anyone but root or the provisioning user (the uid is baked into the
  deployed tool).

## Honest limits

- **Social engineering.** A local account can add a plausible item with a harmful `command`. The listing names the real
  account and the tool never runs a command; the owner reads the account and the command before running either. Treat an
  item from an account you do not expect as suspect. Root clears it with `todo-here done ID --account NAME`; the
  provisioning user cannot unlink inside another account's 0755 subdirectory, so `done` says so and prints the `mv` that
  sets that account's whole subdirectory aside (`<spool>/<uid>` to `<spool>/.removed-<uid>`).
- **Squatting.** On a machine where the spool does not exist yet, another account could create the path first. The role
  refuses to adopt it, `add` refuses it and `list` warns; the check uses the owner uid baked in at deploy time, so a copy
  of the tool made some other way relies on the owner of the file instead.
- **Denial of service.** The per-account limit of 100 items is enforced by the tool, not the filesystem: an account that
  bypasses the tool can fill the spool with top-level files or directories, or create `<victim uid>` first (that account's
  `add` then refuses; see Where it lives). Top-level files are never read and cannot reach another account's items or
  quota, and a per-account subdirectory only its owner can write to, so nobody else can plant files or hardlinks among
  an account's items. Such entries cost disk space and a longer directory listing, and only the owner can remove them
  (`rm` in the spool). The directory listing and one `lstat` per entry are the cost of a large spool:
  about 6 microseconds per entry measured (10,000 empty entries: 0.057 s for a whole `list`), so roughly 6 seconds and
  some memory for a spool of a million entries.
- **No confidentiality.** Item files are world-readable (0644): every account can read every item. Never put secrets in
  one; the tool's secret check is a safety net, not a guarantee.
- **No sync, no expiry.** An item stays until someone clears it. A reinstalled machine starts with an empty list.
- **Linux without root.** On Linux the spool and the shared copy need a `become` task; a `NOSUDO=1` apply leaves them
  pending, and other accounts have no tool until a run with sudo. Containers get only the user's copy.

## For agents

Add an item instead of asking the owner in chat when a step needs one of the things above and you cannot do it yourself:
a root password or sudo, a YubiKey touch, a browser or SSO login, a reboot, or someone physically at the machine.

1. `todo-here add ID --needs ... --what "..." --command "..." --why "..." --by YOURNAME`: the `what` says the outcome in
   one line, the `command` is the exact command to run (never a secret), the `why` says what is blocked on it.
2. Carry on with the rest of your task and mention the item in your report; do not wait on it.
3. Once the owner has done it, check the effect (`make verify CHUNK=x`, or whatever proved the step needed) and run
   `todo-here done ID`. Clear items you added that turned out not to be needed any more.

Use your own account's copy (`~/.local/bin/todo-here`, or `/Users/Shared/todo-here-bin/todo-here` on macOS and
`/usr/local/bin/todo-here` on Linux when you run as another account). If the tool exits 75, another process held the spool's
lock: run it again. If it exits 2, the spool is missing or unsafe: say so in your report instead of working around it, and keep the
step as a line `Owner: ID | N | W | C` in your handoff or result file so a later sweep can add it. Tested in `scripts/test-todo-here.py`.

## The steward

An agent that keeps the list in shape: it closes items only after checking the effect itself with a read-only check it
picked, reports duplicates together, and flags items that are not owner-only (an agent could do them) or look suspect. It
treats every item field as data, never closes on age, never runs a step an item names, and never needs root or a touch.
Its prompt is [prompts/todo-here-steward.md](prompts/todo-here-steward.md). It makes one pass and ends with a short
report, so run it when the list has grown, not as a standing session:

```bash
CHECKOUT=/path/to/laptop-setup
agent-start run --pair claude/personal --content auto --dir "$CHECKOUT" --name todo-steward \
    --title "Todo Steward" --model sonnet --prompt-file "$CHECKOUT/docs/prompts/todo-here-steward.md"
```

It needs the spool: on Linux that is the `become` task of `make apply CHUNK=agents`; without it the steward reports that
the list is unavailable and stops. It clears only its own account's items; another account's item is named as ready
to clear, so that account (or root) runs `todo-here done` (see Honest limits).
