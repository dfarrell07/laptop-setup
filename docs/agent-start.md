# agent-start: start an agent session with a task

`~/.local/bin/agent-start` (template `roles/claude/templates/agent-start.j2`, bash 3.2, deployed by the claude role with
the agents chunk) lets an agent or a person start another agent session on this machine with a task, unattended, and
get back a result file. It is not an LLM and runs nothing while idle. [agent-getty](agent-getty.md) covers sessions the
owner starts from the phone; `delegate` covers short side runs that return a file.

```text
agent-start run --pair claude/personal --group work --dir ~/src/x --name fix-ci --prompt-file /path/task.md
agent-start list | status S | attach S | stop S | reap [--older-than 12h]
```

## What a session gets

- **tmux:** a detached session in its own server, `tmux -L agent-start`, named `<pair>-<dir>-<name>` (other
  characters become `_`). It is not a getty pair's server, since stopping a pair kills its server. On Linux the server
  runs in its own systemd scope, so it outlives the unit of whoever started it.
- **Account:** the pair's home, as the launchers set it: `claude/personal` (`cper`), `claude/work` (`cwork`'s
  `work-env`, Vertex), `codex/work` and `codex/personal` (`owork`, `oper`), `agy/personal` (`gper`).
- **Environment:** built from an allowlist (`HOME`, `PATH`, locale, display, `SSH_AUTH_SOCK` and the like), plus
  `AGENT_DATA_GROUP` (`--group`), `AGENT_START_DEPTH=1`, `AGENT_START_SESSION`, `AGENT_RESULT_FILE` and, when known,
  `AGENT_REPORT_TO`. Nothing else from the caller or the tmux server: no other account's variables, no
  `DELEGATE_DEPTH` (a started session is a root, so it may delegate) and no caller session or messaging variables.
- **Mode:** an explicit flag, default `auto` (Claude `--permission-mode auto`; Codex `--sandbox workspace-write
  --ask-for-approval on-request`; agy `--mode=auto`). Bypass (`bypassPermissions`, `danger-full-access`,
  `dangerously-skip-permissions`) needs `--allow-bypass`: it is for sessions the owner asked for.
- **Directory:** in a git repository, a new worktree under `~/.local/state/agent-start/worktrees/<session>`, detached
  at `origin/HEAD` (fetch first if it may be stale), or at the current `HEAD` with `--here`; `--no-worktree` works in
  `--dir` itself. A worktree of a repository the harness already trusts is trusted too (the role's copy of
  `agent-trust.py`); any other folder makes the harness ask first, which `run` says, and `agent-start attach` answers.
- **Prompt:** the file's text, under a fixed first line and with a closing request to write `$AGENT_RESULT_FILE` and
  message `$AGENT_REPORT_TO`, is the harness's initial-prompt argument (`claude "<prompt>"`, `codex "<prompt>"`, `agy -i
  "<prompt>"`). The session reads the file as it starts, and `run` returns only after that, so the caller may delete it
  then. The text is in the harness's own arguments, but never in agent-start's command line, tmux's or the log
  (`~/.local/state/agent-start/agent-start.log`), which names the file only. The limit is 100 kB: pass paths, not
  content.
- **Remote Control:** Claude sessions register when the home's `remoteControlAtStartup` is on, as `run` reports.
  `claude/work` runs on Vertex without it: reach it with `agent-start attach` or a cross-session message.

`--report-to` defaults to the caller's `CLAUDE_CODE_SESSION_ID`. `stop` ends the session, removes its worktree when it
has no changes and its `HEAD` is on a branch (otherwise keeps it and says so), and moves `result.md` to
`~/.local/state/agent-start/results/`. `reap` stops sessions that ended, wrote a result, or were idle longer than
`--older-than` (default 12 h); nothing runs it on a timer.

## Refusals

- **Nesting:** `run`, `stop` and `reap` refuse when `DELEGATE_DEPTH` or `AGENT_START_DEPTH` is set, or when the
  working directory or `--dir` is in delegate's runs (`~/.cache/delegate/runs`). delegate's `nodelegate/` shim also
  hides the command from its children.
- **Accounts:** a personal2 pair (another person's account), an unknown pair, and a pair whose home or harness is
  missing are refused. So are `claude/work` and `codex/work` on a machine whose `machine.json` says `profile:
  personal` (missing means work), `claude/work` without its `work-env`, and `claude/work` with `--group personal`.
- **Requests:** a missing `--dir`, a name in use (running, or not yet stopped), more than `agent_start_max_sessions`
  (default 4) running, and an unknown or unallowed mode.

## Starting on another machine

v1 is local only. To start a session elsewhere, either the owner starts one from the phone on that machine's getty pair
and gives it the task, or a session there gets a cross-session message asking it to run `agent-start`. With Claude's
`isolatePeerMachines` on, such a message waits for the owner's approval; this repository does not turn it on.

## Verification

`scripts/test-agent-start.py` runs the rendered script against stub harnesses on a private tmux socket: every refusal,
the environment, the prompt's path through argv and the log, names, worktrees and trust, list, status, stop and reap,
and the Linux and macOS start paths. `make smoke-test` reports `agent-start` (WARN while it is missing or broken).
