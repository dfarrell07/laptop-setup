# What the prompts assume the scheduler does (to build; nothing here runs yet)

Catalog entries:
- `token-efficiency`: `content: personal` (its measurements describe accounts and sessions).

Assignment and journal, all prompts:
- Item IDs; `reviewed:` alone moves coverage; a failed or cut run moves none.
- One findings table, indexed by location and owner; nothing is merged by location; `closed:` counts from the owner only, and
  `duplicate of` only while the other finding stays open.
- A lead goes to one destination area, fixed on first resolution. Coverage is recorded per part and file version, and the
  lead is cleared only when every part holding its line, as the file is now, was reviewed there. Each dispatch adds to
  its retry delay; partial coverage, failures and timeouts keep it. A lead that matches nothing stays for the owner.
- Every data block given to a run is escaped and tagged. A copy of a prompt or setting is its own such block, never text
  inside `<assignment>`.

Per prompt:
- `recent-merges`: a `<patches>` block with first-parent patch excerpts (large hunks segmented) and bounded excerpts of each
  commit's subject, message and file list. All of it, escaped, counts against the assignment budget; metadata is cut so
  at least one patch segment fits; the rest waits.
- `test-runs`: the whole payload (IDs, commands, case names, sandbox description, excerpts) is built from fields
  cleaned before any model sees them; what cannot be verified safe is withheld and says so.
- `oss-security`: traced entry points stored as a list apart from findings; rechecks are their own assignment.
- `security`: `lead: security | artifact <ID>` brings the versioned snapshot, only what the review needs, into a security
  assignment on a runner and result destination allowed for it; with none, the lead waits for the owner. Such findings
  are indexed by artifact ID and owner, with the reviewed version.
- `token-efficiency`: the scheduler picks one layer and its items. An item left unfinished, also by a timeout, gets a
  retry time; until then it is not ranked, only layers with due items are, and with none due the run is skipped. A no-model collector supplies numbers only (accounts as A1, A2...; jobs and
  sessions by id). Copies of non-git prompts and settings carry artifact IDs; only approved, credential-free ones are
  exported. Journal and memory contents are never included. `lead: artifact <ID>` routes to the named owner.

`src/pick.py` is a prototype of the selection only.
