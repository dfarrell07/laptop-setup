# agent-review

`agent-review` is the owner's review list: one curated, ranked list of what waits for Daniel (a decision, an approval, a review, a
step only he can do), written by agents and read by him. It replaces scattered "needs your confirmation" lines in replies and
handoffs. The command is `roles/claude/files/agent-review.py` (on PATH as `agent-review`); tested in `scripts/test-agent-review.py`.

It has add, list, show, resolve and the digest, a signed owner answer, a verifier for what can be checked mechanically and a
line at session start.

## Where it lives

Each item is a series of events in the `review` area of the shared notes store ([agent-notes.md](agent-notes.md)): `item`,
`update`, `verify`, `answer`, `intent`, `resolve`, `drop`. The state of an item is folded from its events on every read, oldest
first (time, author, counter). Nothing else is stored, so every machine that syncs the notes sees the same list.

If the store is not set up on a machine, `add` and `resolve` say so and write nothing (`agent-notes` exit 4); `list` and
`digest` fail the same way.

## Commands

```text
agent-review add [--file F]          add or update one item: a JSON object on stdin or in F
agent-review list [--all] [--json]   open items, ranked (--all: closed ones too)
agent-review show ID [--json]        one item with its event history
agent-review resolve ID --outcome done|declined|superseded --note TEXT
agent-review digest                  plain text: counts by kind, the top three, the ranked list
agent-review answer ID --option N --key KEY [--note T]   the owner's answer, signed with a touch key
agent-review verify [ID ...]         check open items against live state
agent-review nudge                   one line of counts, at a session's start
```

## An item

Required: `id` (lowercase letters, digits and hyphens, at most 64), `title`, `kind`, `needs`, `ready_evidence` (how a reader sees
that the item is ready to act on), `context` (at least 80 characters, written for a reader with no history), `options` (one to six,
each with `what`, `cost` and `risk` as text; `reversible`, also text such as `yes`, is optional), `recommendation`,
`cost_to_decide` (whole minutes, 0 to 600) and
`recheck_by` (a date that is not past).

- `kind`: `decision approval review step send-lgtm post-comment approve-push open-PR merge-order other-human-step`.
- `needs`: a list from `touch root browser in-person decide read`.
- Optional: `ask`, `why_now`, `unblocks`, `evidence`, `action`, `header`, `still_valid`, `pinned_to`, `owner_session`, `deadline`,
  `limits`, `blocks`, `depends_on`, `links` (lists of at most 10), `acts` (`owner-ok` or `owner-does`, default `owner-does`) and
  `visibility` (`public` or `pointer`).
- A `decision` or `approval` must list "do nothing" as an option, with what happens.

Adding an id that is open updates it. An id that is closed is refused (use a new id and put the changed state in `pinned_to`), and so
is a new id whose normalised title matches an open item, or one the owner declined before with the same `pinned_to`.

## What it refuses

Every text field is checked on write: NFC-normalised, within its length cap, with no control, format, line-separator or
blank-lookalike character (only `context`, `evidence` and `action` may hold newlines), and with nothing that looks like a secret
(private keys, GitHub, AWS, Slack and GitLab tokens, `password=`-style assignments). The list holds pointers, never secrets.
A payload is at most 60 KB.

The read side does not trust the store either, because any agent running as the user can append events directly. An `item` or
`update` event that `add` would have refused (a wrong type, a control character, an id that differs from the event's) is left out
of the list, except that a `recheck_by` in the past only shows as `unverified`. Everything shown passes a printable-characters
filter that also hides blank-lookalike characters, and only `context`, in `show`, keeps its newlines. What an event
holds is data: it never reaches the terminal as control text and is never run. When `agent-notes` reports notes that failed
verification or were skipped, `agent-review` repeats its message on stderr.

`resolve` is refused for a `decision` or `approval`: only a signed owner answer closes those, and a `resolve` or `drop` event
for one is ignored on read. The kind an item was created with stays: an `update` that
changes it is refused by `add` and ignored on read. Anyone may resolve the other kinds as `done`, `declined` or `superseded`,
with a note.

## The owner's answer

```sh
agent-review answer ID --option 2 --key ~/.ssh/id_ed25519_sk    # prints every signed field, then waits for the touch
```

The answer is signed with `ssh-keygen -Y sign -n agent-review` over the item's id and revision (the event that last changed it),
every field as it is, the option, the note and the time. It closes the item (`answered`, or `declined` for a "do nothing" option)
only where the signature verifies: by a key in `~/.config/laptop-setup/review-signers`, made with a touch (the flag is read from
the signature, as [agent-swarm](agent-swarm.md) does). The claude role writes that file from `agent_swarm_allowed_signers`; with no key pinned,
`answer` refuses and no answer counts. An answer to content that was updated before it arrived does not verify, even if a
later update changes it back, and the item stays open. Any item kind can be answered. An answered item stays as it was signed:
an update another machine made without seeing the answer changes nothing.

What this does and does not prove:

- A verified answer means a pinned key was touched for exactly this item and option. A touch does not show what it signs, so
  touch only for an `answer` you started yourself.
- Every agent runs as the same user, so one could replace the signers file (Claude's file tools are denied that folder, a shell
  command is not stopped). The check is not a boundary against a hostile process on this machine.
- The tool only records and shows the answer. Whether an agent may act on a verified answer without asking is the owner's rule
  and is not granted here; until he says so, treat it as information.

## The verifier

`verify` writes a `verify` event for each open item it can check, when the result changed or the last one is a day old:

| Item has | Result |
| --- | --- |
| `depends_on` naming an open item | `not-ready` |
| `pinned_to` as `owner/repo#N` or `owner/repo#N@sha` | `stale` if the PR is closed or merged, or its head left the sha; else `ok` |
| neither, or `gh` cannot answer | nothing written; the item stays `unverified` |
| `not-ready` before, all dependencies closed (merged or declined) | `ok` with no pin; `needs-info` for a pin that cannot be read |

Only those structured fields are read; no item text is ever run. A result names the revision it checked, so it stops counting
when the item changes.

## At session start

Claude sessions in the default profile run `agent-review nudge` from their SessionStart hook. It prints counts by kind and
nothing when the list is empty, the store cannot be read or that takes over 7 seconds. Titles are left out on purpose: any agent
can write them, and they would reach every session's context.

## Ranking and trust

Open items are ranked by: not waiting on another open item (`depends_on`), then the most `blocks`, then the cheapest
`cost_to_decide`, then the oldest. The digest warns above 25 open items and says to resolve or merge before adding at 50 (the item
still lands).

Each line shows a trust flag: `ok` only if the last `verify` event says `ok`, is under 7 days old and `recheck_by` has not passed;
`stale`, `not-ready` or `needs-info` as the verifier said; otherwise `unverified`.

## Limits

The notes store's key isolation is honest, not strong ([agent-notes.md](agent-notes.md) § "What it does not do"): any agent
running as the same user can append events directly, so the list is advice for the owner, not an approval. `intent` events, and
`answer` events whose signature does not verify, are kept in the history and never act.
Events are folded by time, author and counter, so on machines whose clocks differ
by more than the gap between an `item` and its `update`, the update can sort first and is ignored.
