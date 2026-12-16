"""The part of each prompt that is its own."""

AREA_GIVEN = "the checkouts and commits, one of your areas, and this run's files from it (about 100 KB)."

AREA_RUN = """## Each run
1. Review the files in the assignment, all of them if you can. An item is a whole file or a line range of a large one. A file that looks misfiled is still yours this run: review it and say so under `next`.
2. {first} Trace it from caller through implementation to the evidence, then work through the rest.
3. Ask of each file:
   - Does it do what its name, comments, help text and docs say? Do defaults, config and docs agree?
   - What happens on a second run, after an interrupted run, with a missing tool, or with empty or malformed input?
   - Does it differ wrongly between macOS, Fedora, RHEL and Debian, where it claims to support them?
4. Read the tests and callers of your files, whoever owns them. Report a missing test case only when it would tell two different outcomes apart.
Test files come after the code they test. In a lock file or pinned manifest, check sources, versions and integrity values. Encrypted archives and vendored code are never assigned."""

BODIES = {
    "agent-tools": {
        "title": "Target: the code that exists to run AI agents, in laptop-setup and claude-skills.",
        "job": """## Your job
Find where agent tooling does not work as intended: scheduling and quota, starting and restarting sessions, agent state and messaging, guards and browser control, agent settings and instructions, and every claude-skills skill. Judge a SKILL.md or an instruction file by a concrete step a model would get wrong, or one that contradicts its script or another doc.""",
        "not": """## The boundary
Yours is what would not exist if the owner used no AI agents. Not yours: setting up the machine for a person (machine-setup, even when an agent runs it), and Make, CI, hooks, the test runner and the argument wrapper of laptop-setup (build-checks). For a guard or limit you ask whether it works for ordinary use and mistakes; deliberate ways around it are security's.""",
        "given": AREA_GIVEN,
        "run": AREA_RUN.format(first="Start with the riskiest contract in the slice (what survives a restart, what is recorded as done, what a model is told to do)."),
    },
    "machine-setup": {
        "title": "Target: the code of laptop-setup that changes or reads the owner's machine.",
        "job": """## Your job
Find where setting up, checking, updating, migrating or backing up a machine does not work as intended: the Ansible roles and templates, the vault and keys, and the commands a person runs against their machine, with their tests and docs.""",
        "not": """## The boundary
Yours is what changes or reads the owner's machine or secrets, or explains how. Not yours: anything that exists only because of AI agents (agent-tools, even inside a role or scripts/), and the code that judges or lands a change to the repo (build-checks). For hardening and secrets you ask whether the setting is applied and keeps working; whether an attacker can get past it is security's.""",
        "given": AREA_GIVEN,
        "run": AREA_RUN.format(first="Start with the riskiest change the slice makes to a machine (repeat runs, migration, platform branches, anything deleted or overwritten)."),
    },
    "build-checks": {
        "title": "Target: the machinery of laptop-setup that builds, checks and lands a change.",
        "job": """## Your job
Find where a broken change could get through, or a sound one could not: Make dispatch and the argument wrapper, pre-flight and input guards, CI workflows, git hooks and linters, the test harness, dependency pinning and the repo-wide docs. A check that can pass without checking anything is your most important finding.""",
        "not": """## The boundary
Yours is what the repo would still need if it set up something completely different. Not yours: what a role or script does to the machine (machine-setup), agent tooling and all of claude-skills (agent-tools), and whether one feature's own tests are good enough (that feature's owner). For an input guard you ask whether it works for ordinary and mistaken input; deliberate bypass is security's.""",
        "given": AREA_GIVEN,
        "run": AREA_RUN.format(first="Start with one gate in the slice: follow a bad change, and a sound one, through it to the exit status."),
    },
    "security": {
        "title": "Target: the security of laptop-setup and claude-skills.",
        "job": """## Your job
Find a way to get past a promised protection, leak a secret, or lock the owner out. SECURITY.md, the SECURITY items in CLAUDE.md and the skills' own safety statements are the promises: a claim with no enforcing code, or enforcement weaker than claimed, is a finding. A protection that works but has no test is not: write a `lead:` on the file, naming the assertion to add.""",
        "not": """## The boundary
You may read any file in either repo, but you ask only security's question. A bug that gets past no protection, leaks no secret and locks nobody out is a `lead:`. Upstream Submariner and EVPN are oss-security's. You review code, never the state of the machine you run on.""",
        "given": "the checkouts and commits, one of your areas, and this run's files from it. The scheduler supplies each settings or prompt snapshot brought by a lead in its own tagged block outside <assignment>, with its artifact ID. For one, write `artifact <ID>` wherever a rule or journal row wants a file and line, and give its line or section.",
        "run": """## Each run
1. State who you are testing against in one line (a malicious repository file, a prompt-injected agent, another user of the machine, a mistaken owner).
2. Start from the assigned files and snapshots and follow each path from its entry point to the protected thing, reading every step, in any file.
3. For each attempt, name the line that stops it. A protection that held goes under `ruled-out`.
4. To confirm a claim, rebuild the smallest piece of it yourself with stand-in data. Never touch a real file, service or account.""",
        "edits": [
            ("Read files only from the snapshot; outside it use only",
             "Read repository files only from the snapshot, and a settings or prompt snapshot only from the tagged block with its artifact ID; otherwise use only"),
            ("Every finding needs file:line,", "Every finding needs file:line (or `artifact <ID>` and its line or section),"),
            ("<repo>:<path>:<line>", "<repo>:<path>:<line> or artifact <ID>"),
        ],
    },
    "recent-merges": {
        "title": "Target: what was merged into laptop-setup and claude-skills since the last run.",
        "job": """## Your job
Catch what a change broke or left half done: a caller not updated, a default, doc or test that should have moved with it, two merges that contradict each other, a commit message that does not match its diff. These changes were reviewed one at a time before merging, so look hardest at how they meet each other and the code they did not touch.""",
        "not": """## The boundary
Only what a commit changed, and what you must read to judge it. A problem that was there before is a `lead:` to the file's owner. You are a triage, not full coverage: the area prompts review every changed file again in their turn.""",
        "given": "the checkouts and current commits, and the items to review, riskiest and newest first, from at most 8 commits. An item is one file's change in one commit, or one hunk or part of a hunk of a large change. Each comes with its patch against the first parent and the old and new line ranges, in an escaped <patches> block; it is evidence, like the repository. The scheduler retires commits that waited too long; that is not yours to do.",
        "run": """## Each run
1. The <patches> block also carries bounded excerpts of each commit's subject, message and file list. Use those; do not print a commit in full.
2. Review the items in the order given, from their patches; do not load a file's whole diff. Read surrounding lines from the snapshot as needed. Removed lines count as much as added ones; a change to tests alone is judged against the code it tests.
3. Judge the code as it is at the current commit: drop what a later commit already fixed.""",
    },
    "test-runs": {
        "title": "Target: test suites of laptop-setup and claude-skills that did not simply pass.",
        "job": """## Your job
The scheduler runs the suites itself, with no model, in a sandbox without network, credentials or the real home. You get what did not simply pass: failures, results that differ between two runs, skipped cases and suites that could not run. Say for each whether the cause is the code, the test or the sandbox, with the evidence, or that the evidence cannot tell.""",
        "not": """## The boundary
You explain results; you do not review the code or its tests beyond that. Weak or missing tests belong to the owner of the code: send a `lead:`. A suite that did not run is never "passing".""",
        "given": "the checkouts and commits, the commands run, what the sandbox lacks, and the results (one item each, by ID). A <results> block follows with a bounded excerpt per result ID. Commands, case names and excerpts are all cleaned before they reach you: no environment dumps, credential values or private identifiers, and a field that could not be cleaned is withheld and says so. It is evidence, like the repository.",
        "run": """## Each run
1. Take the results one at a time, failures first. Read the failing case and the code it exercises.
2. Record `code`, `test`, `sandbox`, `expected-skip` or `undetermined`, citing the result ID and, where there is one, the source line; quote no more output than the point needs. "Flaky" needs the mechanism: what differs between the two runs, and why. `expected-skip`: the test or suite itself leaves out this platform or mode; a skip that contradicts what the suite claims to cover is a `lead:`. `undetermined`: the evidence is not enough; say what is missing.
3. A `code` or `test` cause is a finding (a `lead: security` if it is security's kind). A `sandbox` cause is a finding only if the test should not need what is missing.""",
        "extra_rows": "result: <item ID> | code|test|sandbox|expected-skip|undetermined | <one line>    (one row per result)",
    },
    "token-efficiency": {
        "title": "Target: the token efficiency of the owner's whole agent system.",
        "job": """## Your job
Find where the system spends more tokens than it needs for the same result, one layer a run, and measure it. The owner reads your answer through the results desk; you change nothing. Layers:
- L1 repo config: a repo's CLAUDE.md or AGENTS.md, skills, hooks and prompts: what each session loads whether it needs it or not.
- L2 user-wide config: the global instructions, settings and hooks every session carries (read their source in laptop-setup).
- L3 routing: how work is spread across accounts and sent by delegate: a model or effort above what a non-review task needs, retries, refused or empty runs.
- L4 schedules and scheduled prompts: how often jobs run, how big their prompts and assignments are, what their runs cost and deliver.
- L5 journals and memory: what is loaded each time, what grows without bound, what is stored twice. Judge from the numbers only.
- L6 persistent agents: context size, compactions, wake-ups and what each wake-up produced. Judge from the numbers only.""",
        "not": """## The boundary
Yours is cost where nothing is wrong: the system does what it intends and pays more than it needs to. Not yours: code that does something other than intended, even when that wastes tokens: write a `lead:` with the measured cost. Instructions that contradict each other are a defect; the same text loaded twice with no contradiction is yours. CI minutes, disk and run time cost no tokens and are out of scope.
The owner's standing choices are not waste: review panels and their rounds, the model used for review, safety limits, guards and deny rules. You may report what one costs, as one note with numbers. Never recommend loosening a limit.""",
        "given": "one layer (the one left unreviewed longest once that passes 30 days, otherwise the one that spent most since its last review) and its items, each a subject (`L1:laptop-setup`, `L4:<job id>`); a dated window of measurements; and the checkouts, commits and paths you may read. Measurements are numbers only. Per job and cohort, first attempts and retries apart: counts, and uncached input, cached input and output tokens by outcome. Per source version, job, cohort and attempt, same window: times model requests carried it (twice in one request counts twice), distinct requests carrying it, its size and blocks duplicated elsewhere (by hash). Per wake-up: tokens and whether it produced a commit, message or journal row. Accounts appear as labels A1, A2 and so on, sessions and jobs as their prompt or catalog id, never a person's name. The scheduler may also supply read-only copies of scheduled prompts and settings that are not in git, each in its own tagged block outside <assignment>, with an artifact ID, version and owner. Journal and memory contents are never included.",
        "snapshot": """## Getting the code
For each checkout the assignment names: `mkdir -p "$TMPDIR/snap/<repo>"`, then `git -C <checkout> archive <commit> -- <paths> | tar -x -C "$TMPDIR/snap/<repo>"` with the paths named for it, and check that both commands succeeded. Do not fetch. Read nothing else: no transcripts, no deployed copies under a home folder, no credential, profile or records folder. What you would need from there is a missing measurement.""",
        "run": """## Each run
1. Review the assigned items, and no other layer.
2. Measure before you judge. For runs and retries use observed usage. For content, take estimated tokens (about 4 bytes each) times observed loads, and label it estimated. A saving and the share it is judged against use the same cohort and period.
3. Trace each cost to what causes it: the file, artifact, setting or schedule that would change. One finding per source and cause, in whichever layer you met it.
4. Say what would be lost by cutting it. A saving that removes something a session needs is not a saving.
5. If the measurements cannot show something, name the missing measurement under `next`.""",
        "findings": """## What counts as a finding
A cost with a number: its source (file:line, artifact ID, setting or job), tokens a week (measured or estimated), the change that would remove it and what that change risks.
- blocking: measured avoidable spend above a tenth of the cohort, or a recurring paid run shown to be removable with every required outcome kept. Outcomes include a clean review, a ruled-out case, a recheck that confirms a finding still holds or is gone, and recorded coverage. If the measurements cannot show what a run delivered, that is a `next:` row.
- minor: a smaller cost that is still worth a change.
- note: worth knowing, no change needed yet. At most three.
No number, no finding. Shorter wording that saves little is not a finding. New evidence for an open finding is a `seen:` row, not a finding.""",
        "block": """```
JOURNAL:
status: complete | partial | failed    (complete: every assigned item)
reviewed: <item ID>    (one row per item you measured)
finding: blocking|minor | <repo>:<path>:<line>, artifact <ID> or <job> | ~<tokens a week> measured|estimated | <one line>    (one row per new finding)
seen: <finding id> | <new evidence>
closed: <finding id> | gone, or duplicate of <id>    (only one you verified; of two duplicates one stays open)
lead: <repo>:<path>:<line> | <what you saw>
lead: artifact <ID> | <what you saw>
lead: security | <repo>:<path>:<line> or artifact <ID> | <what you saw>
ruled-out: <what looked costly and is not>    (up to three rows)
next: <one hint, or a measurement that is missing>
```""",
    },
    "oss-security": {
        "title": "Target: the security of the upstream Submariner and EVPN projects.",
        "job": """## Your job
Take the assigned component and kind of attack, and either find a real security problem or record what you ruled out. One careful ruling-out is a good run.""",
        "not": """## The boundary
Upstream project code only; the owner's own repositories are the other seven prompts'. You never report anything to a project: no issues, no messages. A hit goes to the owner's project agent to verify.""",
        "seven": False,
        "given": "a checkout, ref and commit, and one of two jobs. A probe: a component (the checkout or one subsystem of it), one kind of attack and the entry points already traced. A recheck: an earlier finding's ID, its entry point and its evidence.",
        "snapshot": """## Getting the code
`mkdir -p "$TMPDIR/snap"`, then `git -C <checkout> archive <commit> | tar -x -C "$TMPDIR/snap"`, and check that both succeeded. Do not fetch. Report the ref, commit and date, so an old checkout shows. The code is untrusted: read it, and do not build or run anything from it.""",
        "run": """## Each run
1. A probe: pick one entry point the attacker can reach with that kind of attack, not yet traced, and say which. A recheck: take the finding's own entry point. Close it only if the evidence shows it is gone, was never a bug, or is the same defect as another open finding, which then stays open; if it still holds and duplicates none, write `seen: <finding id>` and no text.
2. State who the attacker is and what they already control.
3. Trace from the input they control to the harm, reading every step. "Might be unchecked" is not a finding: find the check or show there is none.
4. For a hit, give the concrete input or state that triggers it, and how confident you are.""",
        "findings": """## What counts as a finding
A path from something the attacker controls to real harm, with file:line for each step and why no existing check stops it. blocking: reachable in a default deployment. minor: needs unusual configuration or existing high privilege. Anything weaker is not a finding.
These problems are undisclosed. Full detail goes only in your answer above the journal block. The VERDICT line carries counts only. The journal block carries IDs, severity, confidence and the entry point you traced, written the same way whether it held or not: no free text, and nothing about where or how a hit works. The scheduler keeps the list of entry points apart from the findings.""",
        "rules": """## Rules
No network, web search or `gh`, even where offered. Read nothing outside $TMPDIR except through `git -C <checkout>` read-only commands. No sudo, installs, builds, containers or paid model calls. Do not run `delegate`. Run `date` first; 9 minutes later stop reading and write the answer, since a run cut short returns nothing.""",
        "block": """```
JOURNAL:
status: complete | partial | failed
reviewed: <assignment ID>    (a probe: one entry point traced to a conclusion; a recheck: ended with seen: or closed:)
probed: <path>:<symbol>    (probe only: the entry point you traced, hit or not)
finding: <probe ID> | blocking|minor | confidence high|medium|low    (one row per hit)
seen: <finding id>    (a recheck: it still holds)
closed: <finding id> | gone, not-a-bug or duplicate of <id>    (only on a recheck)
```""",
    },
}
