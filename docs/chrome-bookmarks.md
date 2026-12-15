# Chrome bookmarks per profile

Each Chrome profile (work, personal) gets its own deliberate bookmark set, kept the same on every machine.

## Curated sets (the source of truth)

- **Three sets** in `chrome-bookmarks/curated.yml.age`, committed as age ciphertext to the YubiKeys in `recipients`:
  `shared` (on every profile: code, AI tools, public docs), `work` and `personal`. A work profile gets shared + work,
  a personal one shared + personal (by default; see below), on the bookmarks bar; same-named folders merge, so a shared `Code` and a work
  `Code` are one folder. The plaintext is YAML, `chrome_bookmarks:` mapping each set to items in the
  `local_bookmarks.yml` schema below. A link is in one set only (shared when both kinds need it); `make
  chrome-bookmarks-check FILE=<plaintext>` validates. `curated.counts.json` holds the SHA-256, the creation time and
  the number of links and recipients.
- **Edited** with `make chrome-bookmarks-edit` (one touch): it decrypts into a private temporary directory (tmpfs
  `/run/user/<uid>` on Linux; the per-user temporary directory on macOS), opens `$VISUAL` or `$EDITOR`, validates
  (reopening the editor on an error), re-encrypts if anything changed and deletes the plaintext (also when the terminal
  closes; vi, vim and nvim run without swap, undo, backup or viminfo files, and another editor's own backups are its
  settings' business; an editor that returns at once, such as `code` without `--wait`, is refused); then commit
  `chrome-bookmarks/curated.*`. A plaintext built elsewhere (an export, an agent's draft) is encrypted with `make
  chrome-bookmarks-seal FILE=<plaintext>` (no key). Keep plaintext only outside the repository or in a gitignored
  file: `curated.yml` is ignored everywhere, `decrypt --out` refuses a path git would pick up, and a test checks that
  `chrome-bookmarks/` holds only ciphertext, `recipients` and counts. Move it between machines only as ciphertext.
- **Installed** by `make chrome-bookmarks-install` (Chrome closed; one touch) once `curated.yml.age` exists: the same
  add-only merge as below, into the profiles chosen as described next. Links curated out never come back from it;
  the raw backups below stay the fallback (`MACHINE=`, or `--extract`). **Verified** by `make
  chrome-bookmarks-curated-verify` with every key plugged in.
- **Which profile gets which sets**: by default from the machine (`profile` in `config.yml`) and the profile's
  account: on a work machine the redhat.com profile gets shared + work and the gmail.com (or googlemail.com) profile
  shared + work + personal (work may happen there); on a personal machine the gmail.com profile gets shared + personal. Signed-out
  profiles get nothing. `chrome_bookmarks_profiles` in `config.yml` overrides it, keyed by a profile's Chrome name
  (as shown in the profile menu) or by `work` / `personal` (the account kind), each mapping to a list of sets; `[]`
  skips that profile. Needed when several profiles share an account kind:

  ```yaml
  chrome_bookmarks_profiles:
    Work: [shared, work]
    Daniel: [shared, personal]
    Old work: []
  ```

- **Made exact** with `make chrome-bookmarks-install REPLACE=1`: each matched profile becomes exactly shared + its
  set (every root emptied, then filled; titles and folders as curated), so links not curated are removed from it.
  The install does not check for a raw backup, so make one first (`make chrome-bookmarks-backup MACHINE=<name>`,
  `FORCE=1` to replace an older one, then `make chrome-bookmarks-verify MACHINE=<name>`;
  [Raw backups](#raw-backups-and-the-earlier-tools)): removed links are kept only there and in the previous file, left
  beside it as `Bookmarks.laptop-setup-bak-<time>`. A second run changes nothing. It refuses a profile with Chrome Sync
  on, which would merge the server's bookmarks back: turn Sync off or reset it first. It also refuses one whose
  `Preferences` it cannot read, since Sync may then be on: open that profile in Chrome once and quit Chrome. Without
  `REPLACE=1` the install only adds.
- **Bar order**: an optional top-level key next to `chrome_bookmarks:`, `chrome_bookmarks_bar_order: [Start, Code,
  AI, Money]`, lists top-level bar names (folders or links) in the order the bar shows them: unique, non-empty, never
  `Archive`. Merged sets follow it; unlisted items come after, in merge order; names a profile's sets lack are skipped.
  A plain install never moves existing items: each new top-level item goes before the first existing one listed after
  it, else before `Archive`. `REPLACE=1` lays out the whole bar by the list.
- **Archive**: a top-level bar folder named exactly `Archive` holds everything old and always ends the bar, also when
  several sets have one (they merge, shared contents first) and on a plain install into a profile that already has
  one (new items go before it). Folders named `Archive` deeper down are ordinary folders. To archive: in the curated
  plaintext move the folder to `Archive/<its bar path>` (a retired topic with no bar folder to `Archive/<Topic>`), save
  with `make chrome-bookmarks-edit` (or seal a plaintext), then `make chrome-bookmarks-install REPLACE=1` with Chrome
  closed. A plain install only adds, so archiving needs `REPLACE=1`, which makes the profile exactly its sets: links
  added by hand in Chrome since the last install are removed, so first back them up (`make chrome-bookmarks-backup`)
  or add them to the curated file.
- **Chrome's encrypted copy**: Chrome keeps `EncryptedBookmarks2` (and `.bak`), an encrypted copy of `Bookmarks`.
  Chrome 157 on Linux loads it in place of an edited `Bookmarks` and writes the old links back, so the install moves
  both aside as `EncryptedBookmarks2*.laptop-setup-bak-<time>`; Chrome then loads `Bookmarks` and makes a new copy.

## Raw backups and the earlier tools

- **Exported** by `make chrome-bookmarks-export` (no sudo, Linux and macOS): it reads each Chrome profile's
  `Bookmarks` and `AccountBookmarks` files and profile names from `Local State` (read-only; Chrome may run) and writes
  `local_bookmarks.yml`, one entry per profile named after it, keeping the newest 5 previous files as
  `local_bookmarks.yml.bak-<time>` (gitignored too). The bookmark bar becomes the top level, other and mobile bookmarks
  become folders. Left out, and only counted: links that are not http or https, links whose query or fragment names a
  credential (token, sig, key, code, auth, session, ...), and the `laptop-setup` folder an earlier import created.
  Folders deeper than 5 levels move their links up. To re-add a link wrongly taken for a secret, see its host with
  `.venv/bin/python3 scripts/chrome-bookmarks-export.py --show-left-out-hosts`.
- **Declared** in `local_bookmarks.yml` at the repo root: gitignored, since bookmarks are private and work ones can name
  internal hosts (copy `local_bookmarks.yml.example`), and outside `group_vars` so Ansible never loads it. Plain data
  an agent can curate; keep it out of shared places, and check a link before adding one that carries a token (the
  export leaves the obvious ones out, but a URL can still hold one under another name).
- **Rendered** by `make chrome-bookmarks` (no sudo, Linux and macOS): it validates the file (http and https only, no
  credentials in URLs, folders at most 5 deep, no repeated keys, no empty profile) and writes
  `~/.cache/laptop-setup/chrome-bookmarks-<profile>.html` (0600), each profile's bookmarks inside one `laptop-setup`
  folder. Files of a profile removed from the YAML stay in that directory until deleted.
- **Backed up** by `make chrome-bookmarks-backup MACHINE=<name>` (no sudo, no key; Chrome closed, or
  `ALLOW_RUNNING=1` and it refuses if a file changes meanwhile): every profile's `Bookmarks` and `AccountBookmarks`
  files verbatim, plus the sets `work` and `personal` built from them with every link (bookmarklets and links carrying
  a token included), keyed by Chrome root, go into `chrome-bookmarks/<name>.tar.age`, encrypted with age to the
  YubiKeys in `chrome-bookmarks/recipients` (at least two). `<name>` is public: use a neutral one such as `old-laptop`,
  not the hostname. Before encrypting it checks that every `url` field of the raw JSON was read as a link, that the
  sets hold exactly the profiles' links (each as often), and that the files read again from disk are unchanged and
  equal to the archive; afterwards, that the archive is encrypted to exactly the listed keys. `<name>.counts.json` holds
  totals only. It never replaces an archive without `FORCE=1`. Work is a profile signed in to redhat.com (or signed out
  and named like redhat) plus links on redhat.com and red.ht hosts from the others; the rest is personal. Commit both
  files: the repository is public, so GitHub sees only ciphertext, its size and the totals.
- **Two keys at least**: one lost YubiKey must not lose the backup. `make chrome-bookmarks-keys` lists every plugged-in
  YubiKey by serial and whether `recipients` has it; `SERIAL=<n>` appends that key (no PIN or touch; any number of keys
  may be plugged in, and only the named one is added, so a borrowed key never slips in). Then back up again (`FORCE=1`).
- **Verified** by `make chrome-bookmarks-verify` (`MACHINE=` when there are several archives): it checks the archive is
  encrypted to exactly the listed keys and matches the SHA-256 in its counts file, then decrypts it once with each
  plugged-in listed YubiKey in turn, naming it by serial before its touch (and its PIN, when its policy asks for one),
  and checks every file and link against the manifest, touching no Chrome file. Plug in every key at once; it says
  which listed keys it could not check. When every listed key opens it, the backup is safe to rely on (for example
  before resetting Chrome Sync).
- **Installed** by `make chrome-bookmarks-install MACHINE=<name>` (Chrome closed; one touch; without `MACHINE=` it
  installs the curated sets once they exist): `work` goes into the one profile signed
  in to a redhat.com account and `personal` into the one signed in to a gmail.com account, whatever the profiles are
  named. Each root's items are merged into that root: folders matched by name (and order among same-named ones) or
  created, a link added unless its folder already holds it as often; links of a signed-out profile go in a folder named
  after it. A second run adds nothing, nothing is removed or renamed, Sync's copy (account storage) is not counted, the
  previous file is kept as `Bookmarks.laptop-setup-bak-<time>`, and afterwards every link is checked in the file.
- **macOS**: Chrome's data folder is protected app data. Until the terminal app that runs these targets (Terminal,
  Ghostty) is allowed in System Settings > Privacy & Security > Full Disk Access, backup and install stop with a
  message saying so; verify needs no Chrome access.
- **Restored by hand**: `.venv/bin/python3 scripts/chrome-bookmarks-install.py --extract DIR` writes the raw files out;
  copy one over a closed profile's `Bookmarks` to get that profile back exactly as it was.
- **Applied by hand** (fallback): `make chrome-bookmarks` renders one HTML file per profile for Settings > Import
  bookmarks and settings > Bookmarks HTML file; delete the previous import first.

The installer writes only the `Bookmarks` file of the matched profiles, while Chrome is closed: tested against Chrome
157, which loads it, gives the new nodes GUIDs and rewrites it with a checksum. It only adds missing links. Nothing
here sets Chrome policy; extensions and settings are managed separately ([chrome.md](chrome.md)).
