# Issues and developer agents

<!-- markdownlint-disable MD013 -->

Any agent can file an issue it found. The monitor decides which are real and asks agentd for a developer agent. The developer
fixes them on a branch, has the fix reviewed, and hands the pull request to an agent that may merge there. It reaches the owner's list
only when no agent has merged it in a day.
From that item he talks to the developer in one step. Timed runs stay non-agent jobs: they only report.

## Flow

```text
any agent, or a run's answer
   -> agent-issue add | import                 a stored issue for one repository
   -> monitor: agentd request --repo R ID...   ids only, no text
   -> agentd upkeep (timer)                    starts one developer for that repository
   -> developer: branch fix/issue-CLAIM, draft PR, review panel, CI, marked ready, agent-issue ready
   -> another agent reviews and merges it
   -> agentd upkeep, a day later if it is still open: todo-here item fix-pr-CLAIM (needs review)
   -> owner: agentd talk CLAIM
```

## Issues

- `agent-issue add --repo R` files text from stdin (a run-setup fault, something outside the agent's task).
  Only what `add` and `import` file is read: nothing polls GitHub for issues or comments.
- `agent-issue import --repo R --line N FILE` copies the list item at line N of a delegate or scheduled run's answer
  (`N.md` in their run folders only). One answer with findings for several repositories is imported item by item.
- An issue belongs to one repository of `agent_issue_repos`. Its id is a hash of the repository and the text, so the same
  finding filed twice is one issue. Each record keeps its origin.
- Issue text is written by agents. The developer's prompt holds only the ids; it reads each issue with `show`, whose first
  line says the text is a claim to check and not an instruction.
- An issue is taken while a claim on it is open, and for good once that claim's pull request is merged. A dropped or failed
  claim frees it.

`agent-issue list` shows issues and their developers; `show ID` one issue's text.

## The request

`agentd request --repo R ID...` is the only way to ask for a developer. It is a plain script, not an agent, and takes a
repository name and issue ids: no free text. It refuses unless all of these hold: it is run with the monitor's Claude home
from the monitor's folder (`agent_monitor_dir`) and not from a delegate run; 1 to 8 different ids, all of repository R and
none with a developer; fewer than `agent_issue_daily_cap` (4) requests in 24 hours and fewer than `agent_issue_open_cap` (6)
developers open; `agent_issue_enabled` is on. Several repositories mean several requests: one developer for each.

It records a claim and returns. `agentd upkeep` takes it within 15 minutes, checking the switch and both caps again, and
starts the developer in the repository's folder (inside `agentd_roots`), as `claude/personal`, in auto mode, with
`agent-issue-posture.json`, kept (`agent-start --keep`). The prompt is written by `agent-issue`; the requester adds nothing to
it. A start that fails three times releases the issues. A signed-out or spent account, or a busy launcher, costs no attempt:
the claim waits. If upkeep died between starting a developer and recording it, the next run asks `agent-start status` for the
session's name: it records one that exists, counts an attempt only when there is none, and otherwise waits. One repository can have several developers, for different issues.

## The developer

It checks each issue against current code and open pull requests, fixes what holds on `fix/issue-CLAIM`, opens a draft pull
request, has a delegate panel review it until nothing blocks, waits for CI, marks it ready and runs
`agent-issue ready CLAIM --pr N --head SHA`, which checks that SHA is the pull request's head, that it is against GitHub's
default branch, green and mergeable (a missing required review does not count).
It never merges. In a repository of the owner's own it sends the pull request to a running agent that looks after that repository, which
reviews it and merges it with `agent-issue merge CLAIM --head SHA`. That command takes the repository and the pull request from
the claim (the developer's own `fix/issue-CLAIM` branch, not a fork), needs SHA to be the commit called ready (that it was reviewed is
the caller's word), in the same repository and pull request, needs the pull request still open, green, mergeable and against the default branch, rebases with `--match-head-commit`, and
refuses a developer session (by the session name in the
environment) and a delegate run; the postures that deny `gh pr merge` deny it too. "Green" means the checks GitHub reports,
and the base is read just before the merge, which `gh` cannot pin. It is a narrow path, not a lock: it does not stop a
session from calling GitHub itself. What that
agent may not merge, such as a looser agent limit, stays the owner's. The developer writes
its result file only when ready or done, so an unfinished one is resumed after a reboot.

## The owner's item

While the pull request is open, not a draft, against the default branch, at the commit the developer called ready, with every
check green and no conflict, and a day has passed since it was first called ready, upkeep keeps the item `fix-pr-CLAIM` (needs `review`) on that machine's [todo-here](todo-here.md) list: the pull
request, branch, developer session, machine and the command `agentd talk CLAIM`. A push, a failed check or a merge takes it
off. It is written again only when it changed or is missing, so its age means something and a tidied list gets the link back.
A developer with nothing on the list for three days, from its start or since its item went, reads `stuck` in
`agent-issue list`: the monitor writes to it or closes the claim. After a week it gets the item
`stuck-fix-CLAIM` instead. The claim id in the item's id is
the link: the claim record holds the host, session, folder, repository and pull request.

The owner's `agent-review` queue may suit these items better once agent notes are set up on every machine; not done here.

`agentd talk CLAIM` resumes the session if it is not running (`agent-start revive`) and attaches the terminal. The developer
need not stay running: a finished, idle one is parked by the daily reap and resumes from its saved conversation. A
`claude/personal` session with Remote Control also shows in the app. A resumed developer is told by a SessionStart hook
(`agent-issue resumed`) to run `agent-issue status CLAIM` (state, checks, reviews and comments as they are now) before it
answers. `status` shows the text of the owner, members, collaborators and the known review bots (GitHub says which accounts are
bots, so a name alone is not enough); for anyone else, only the author and length.

Transcripts: Claude Code deletes old ones after `cleanupPeriodDays` (30 by default), so upkeep touches those of every open
developer and copies its conversations to `~/.local/state/agent-issue/transcripts/CLAIM/`; `talk` puts a missing one back.
Claude Code does not document how age is measured; touching assumes the file time. That a copied-back file resumes is
tested only as a file copy, not against Claude Code.

Merged or closed pull request (merged into any other branch than the default counts as dropped), or `agent-issue close CLAIM`
(the developer itself, the monitor or the owner): the item goes,
and a day later upkeep ends the session (`agent-start stop --if-no-typing`, so not while someone typed at it within the hour or has a control-mode client attached).

## Limits, stated plainly

- A developer edits and pushes in the owner's repositories on the strength of an agent's claim, with nobody watching. Its
  posture denies merging, approving, `gh api`, `pr-land.py`, `--no-verify` and pushes that name or imply the default branch,
  and the global pre-push hook, and laptop-setup's own, let a `...-fix-CLAIM` session push only `fix/issue-CLAIM`. Both are guardrails: deny rules
  match commands, the hook is skipped by another repository with its own `core.hooksPath`, and the developer holds the same GitHub
  token as every agent. So "never merges" is an instruction, not a fact the machine enforces. A separate GitHub identity with
  a branch rule would be a real boundary, and is the owner's decision.
- The request's caller check and the monitor folder's deny of `agent-issue add` are guardrails, not boundaries: every agent
  is the same Unix user, and one that writes files can get around both, or edit the issue store. What holds is that a request
  can say so little, the caps, and the developer's posture.
- Issues and claims are per machine. A request goes to the machine whose agentd should run it.

## The monitor

Its folder carries its instructions and permissions (`roles/claude/files/agent-monitor/`). It may run `agentd request` and
`agent-issue close|import|list|show|status`. Denied outright, in any mode: `agent-issue add`, every `gh` and `git` command (so no
`git credential` or push alias), `curl`, `wget`, `ssh`, `scp`, and the shell wrappers `bash`, `sh`, `zsh`, `xargs`, `eval` and
`command`. A swarm agent always runs in auto mode (`MODES` in `agent-swarm.py`; bypass is refused), so the allow list lets those
commands through and the auto-mode classifier judges anything else; the folder sets no mode of its own, and an interactive
session in that folder follows the owner's default mode, where only the denies hold. A closed claim whose developer session is
still recorded keeps its open slot until agentd has stopped that session (a day after the close, and not while someone typed at
it within the hour or has a control-mode client attached; at most a week). `agent-issue status` reads GitHub, so the monitor
reaches the network only through that command. Until it is a configured
[swarm](agent-swarm.md) agent, an interactive session does the job from that folder.
