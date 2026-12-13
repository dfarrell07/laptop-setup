# todo-here: what only the owner can do at this machine

An agent that hits a step it cannot do (a root password, a YubiKey touch, a browser login, a reboot, standing at the
keyboard) adds an item to this machine's list instead of telling the owner in chat. The owner's `make owner-todo` (to be
renamed `make todo-here`) will show those items beside the chunk steps it works out itself (it does not yet: until then
`todo-here list` is the way to see them), and an agent clears an item once the owner has done it.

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
    --command "make setup-yubikeys" --why "Slot 2 is empty" --by health-agent
todo-here list [--json] [--mine]       # oldest first; --json is {"items": [...], "ignored": N}
todo-here done restore-yubikey-slot    # alias: clear; a missing item is exit 0 with a note
todo-here done ID --account NAME       # the spool's owner only: clear another account's item
todo-here path                         # print the spool directory
```

- **ID**: a slug, `[a-z0-9][a-z0-9-]{0,47}`. Adding the same ID again from the same account replaces the item, so an
  agent can re-add safely.
- **Needs** (`--needs`, repeatable or a comma list): `root password`, `YubiKey touch`, `browser login`, `in person`,
  `reboot`.
- **Text fields**: `--what` (required, 200 characters), `--command` (400), `--why` (400), `--by` (60, who is asking).
  The tool adds the time and the short hostname. At most 20 items per account (counted from the files that account
  really owns), 4 KiB per item.
- **Exit codes**: 0 ok, 1 bad input (also usage errors), 2 the spool is unavailable or unsafe.

## Where it lives

One spool directory per machine, one JSON file per item named `<uid>-<ID>.json`:

- macOS: `/Users/Shared/todo-here`. `/Users/Shared` is root-owned 1777, so the provisioning user creates it without root.
- Linux: `/var/lib/todo-here`, created by a `become` task.
- Owned by the provisioning user, mode 1777 (sticky). Anyone can create files; only a file's creator or the directory's
  owner can delete or rename one, so the owner can clear any item. The path is `todo_here_dir` in the claude role's
  defaults and is baked into the deployed tool; `TODO_HERE_DIR` overrides it for tests only.
- The shared copy of the tool is not inside the spool, so nobody can replace it by creating files there.

The role refuses a spool path that is a symlink, not a directory, or owned by an account other than the provisioning user
and root, rather than adopt it.

## Safety model

Any account can write to the spool, so everything read from it is treated as untrusted input to the owner's terminal:

- The account shown for an item is the file's owner (`st_uid`, looked up with `pwd`), never a field in the JSON.
- Names are filtered first: only `<uid>-<ID>.json` (uid without leading zeros) is considered, and a file whose owner is not
  the uid in its name is dropped by `lstat` before it is opened, so it cannot use that account's quota. Reading then opens
  each entry with `O_NOFOLLOW` and checks it is a regular file of at most 4 KiB owned by the uid in its name, whose JSON
  validates and whose `id` matches the name. Anything else is skipped and counted: the reader prints one warning line with
  the count. Hardlinks are not refused, because a hardlink gives its creator no control over the content (refusing them would
  let any local account hide another's items, since macOS lets any user hardlink files it does not own): a link under
  another name has an `id` that does not match it and is ignored, and entries that share an inode are opened once. Per
  account the reader keeps looking until it has 20 valid items, opening at most 100 files (one per inode), so a junk or
  alias entry never counts against the 20 and never blocks `add`; the rest count as ignored.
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
- `scripts/owner-todo.py` can import `load_items(directory) -> (items, ignored_count)` from the tool by path; it returns
  each valid item as a dict with all fields plus `account` and `uid`.

## Honest limits

- **Social engineering.** A local account can add a plausible item with a harmful `command`. The listing names the real
  account and the tool never runs a command; the owner reads the account and the command before running either. Treat an
  item from an account you do not expect as suspect and clear it with `todo-here done ID --account NAME`.
- **Squatting.** On a machine where the spool does not exist yet, another account could create the path first. The role
  refuses to adopt it, `add` refuses it and `list` warns; the check uses the owner uid baked in at deploy time, so a copy
  of the tool made some other way relies on the owner of the file instead.
- **Denial of service.** The per-account limit of 20 items is enforced by the tool, not the filesystem: an account that
  bypasses the tool can fill the directory with files or plant a file named for another account's ID (that account's
  `add` then fails with a permission error; the owner removes the file). Readers filter by name and owner first and open
  at most 100 files per account, so such files are ignored and counted, and cannot use another account's quota or block its
  `add`; they still cost disk space and a longer directory listing, and only the owner can remove them (`rm` in the
  spool). The 100-open cap is also a bound: an account that owns 100 or more invalid files sorting before its real items
  (or an attacker hardlinking that many distinct files owned by it under such names) can push the later items out of
  view until the owner removes the junk. The directory listing and one `lstat` per entry are the cost of a large spool:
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
`/usr/local/bin/todo-here` on Linux when you run as another account). If the tool exits 2, the spool is missing or unsafe:
say so in your report instead of working around it. Tested in `scripts/test-todo-here.py`.
