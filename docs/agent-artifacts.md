# Artifacts folders for scheduled jobs and agents

Each scheduled job (the delegate-cron catalog, docs/delegate-cron.md: the one-off job config, since every run is one-off)
and each agent (the agent-swarm spec, docs/agent-swarm.md) has a folder for what its work produces and is worth keeping:
binary files, files shared between its runs, anything kept long term. The owner's personal work is pushed to their Google
Drive by drive-sync (docs/drive-sync.md). drive-sync itself does not change.

## Where the folder is

The class comes from what the job or agent **declares**, never from the account a run happened to get.

| Declared | Class |
| --- | --- |
| job `content: open`, `internal` or `personal` | the same |
| agent `content: open`, `internal` (old `group: work`) | `work`, local only; `open` has its own `agents-open` folder |
| agent `content: personal` (or the old `group: personal`), `person: owner` | `personal` |
| agent `content: personal`, `person: partner` | `partner` |

A personal agent gets the `personal` class only when `delegate group --strict` confirms that its folder is personal; a
guess from the profile alone is treated as local. Nothing inspects what is put in a folder: the declaration is the whole
guarantee.

| Folder | Path |
| --- | --- |
| kept files, on this machine only | `<base>/<name>/artifacts/<class>/` |
| kept files, backed up | `<drive_sync_root>/<account>/agent-artifacts/{jobs,elastic,agents}/<name>/` |
| a run's new files, until it is published | `<base>/<name>/staging/<class>/<run>/` |

`<base>` is `jobs/` or `elastic-jobs/` in the delegate-cron catalog folder, or `agents/` in the agent-swarm state folder;
the journal folder goes beside `artifacts/` when journals are built. For a backed-up folder,
`<base>/<name>/artifacts/personal` is a link to it, so it is still found beside the journal. A filler prompt's name is its
file name cut short plus a hash of the whole name, so two long names never share a folder.

The name and class are the identity, as for the journal. A change of class or person selects that class's own folder and
moves no file, so work output is never carried to the personal Drive. A job or agent recreated under an old name and
class gets the old folder: use a new name to start empty. A local folder that already holds files when the account is set
up stays where it is, and the log says to move the files.

## What is backed up

Only the `personal` class, and only on a personal-profile machine whose `drive_sync_accounts` lists
`agent_artifacts_drive_account` (default `owner`). The role renders that account, or nothing, and the drive root into each
scheduler's settings. `partner`, `open`, `internal` and `work` stay on the machine, and so does everything on a
work-profile machine: the role configures no personal Drive there (docs/drive-sync.md), which is stricter than pull-only.
Credentials left from an earlier personal setup are only warned about by the drive_sync role; remove them by hand. Work
Drive, if it is ever allowed, is a destination for the `work` class to be added here.

Before each use the folders are checked with symlinks followed: a local folder must be outside everything under the drive
root, and a backed-up one is made of plain folders inside an account root that overlaps no other entry of the drive root.
A folder that fails is not used, the run goes ahead without one, and the log says why.

## A scheduled run

1. Before the launch the scheduler publishes what earlier runs left finished, makes the run's staging folder and records
   it in the launch reservation. The prompt gets an `<artifacts>` block naming the kept folder, the staging folder and the
   file names drive-sync never pushes. delegate confines the run (`--confine`) to reading the first and writing the second.
2. The run reads what earlier runs kept and puts what is worth keeping in staging. A file it updates is a new copy there.
   It can neither change nor delete anything kept.
3. When delegate reports the run finished (ok or failed), the scheduler marks the staging folder `<run>.done` and publishes
   every marked folder: it removes and logs what is not a plain file or folder (one symlink stops drive-sync's whole push),
   deletes an empty folder, and otherwise moves it into the kept folder as `<run>/`. If that fails it stays marked, and the
   next launch or harvest tries again. Across file systems it is copied under a `.partial` name and then renamed.
4. A run that is stuck or lost may still be writing: its staging folder stays unmarked, which no push reads and no later
   run is given, and the log names it. Move it by hand once the writer has stopped, after removing any symlink.

Nothing is pruned: there is no size limit and no retention rule.

## A standing agent

`agent-swarm apply` makes the folder and `plan` shows it. `ensure` adds an `<artifacts>` block to the prompt of a
standing agent it starts. The session writes there directly for as long as it lives. It is told to add files, never to
overwrite or delete one, and to write under a `.partial` name and rename when done. **Nothing enforces this**: what it
overwrites or deletes is overwritten or deleted on Drive at the next push. A session that is already running keeps the
folder it was told: end it for a change of class or account to take effect. Scheduled agents get the block when the phase
that starts them is built.

A standing agent's `personal` files are backed up only when `delegate group --strict` confirms its folder is personal. A
delegate that no longer judges folders (it prints a notice, and `personal` for every folder) confirms nothing, so with it
they stay on the machine.

## What reaches Drive, and what stops it

- A file in a backed-up folder is on Drive only after a push of that account succeeded with it. `make verify
  CHUNK=drive_sync` checks the setup and a failed push, not a given file; look in Drive under
  `laptop-drive/<host>/agent-artifacts/` to be sure.
- Never pushed: `*.partial`, `*.tmp`, `*.incomplete`, `.~lock*`, `.DS_Store`, `.env*`, `*.pem`, `*.key` and SSH key
  names.
- A gitleaks finding stops the whole account's push. The scan reads files up to 10 MB, with exclusions of its own, and
  is no check of what class a file is. A file moved into place while a push runs can go up unscanned.
- A file deleted locally is deleted on Drive at the next push (Drive's trash keeps it 30 days).
- Any process running as the user can write under `~/drive`. This feature only decides where each scheduler points its
  own jobs and agents; confining what a run can reach is delegate's job.
