# agent-review

`agent-review` is the owner's review list: one curated, ranked list of what waits for Daniel (a decision, an approval, a review, a
step only he can do), written by agents and read by him. It replaces scattered "needs your confirmation" lines in replies and
handoffs. The command is `roles/claude/files/agent-review.py` (on PATH as `agent-review`); tested in `scripts/test-agent-review.py`.

This is slice 1: add, list, show, resolve and the digest. A signed owner answer, the verifier that checks items against live state
and the hook that surfaces the digest come in later slices.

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
filter that also hides blank-lookalike characters, and only `context`, `evidence` and `action` may show a newline. What an event
holds is data: it never reaches the terminal as control text and is never run. When `agent-notes` reports notes that failed
verification or were skipped, `agent-review` repeats its message on stderr.

`resolve` is refused for a `decision` or `approval`: only a signed owner answer or a checked state change closes those (a later
slice), and a `resolve` or `drop` event for one is ignored on read. The kind an item was created with stays: an `update` that
changes it is refused by `add` and ignored on read. Anyone may resolve the other kinds as `done`, `declined` or `superseded`,
with a note.

## Ranking and trust

Open items are ranked by: not waiting on another open item (`depends_on`), then the most `blocks`, then the cheapest
`cost_to_decide`, then the oldest. The digest warns above 25 open items and says to resolve or merge before adding at 50 (the item
still lands).

Each line shows a trust flag: `ok` only if the last `verify` event says `ok`, is under 7 days old and `recheck_by` has not passed;
`stale`, `not-ready` or `needs-info` as the verifier said; otherwise `unverified`. Slice 1 has no verifier, so items show
`unverified` until one writes `verify` events.

## Limits

The notes store's key isolation is honest, not strong ([agent-notes.md](agent-notes.md) § "What it does not do"): any agent
running as the same user can append events directly, so the list is advice for the owner, not an approval. `answer` and `intent`
events are kept in the history and never act. Events are folded by time, author and counter, so on machines whose clocks differ
by more than the gap between an `item` and its `update`, the update can sort first and is ignored.
