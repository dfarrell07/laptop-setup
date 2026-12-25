# Claude-specific

- Bypass mode still asks before an `rm` Claude Code cannot verify and before a command it cannot parse
  the way the shell will; a background subagent's prompt can wait for hours. So:
  - Give `rm` literal absolute paths and run it as its own command, not inside `sh -c` (including
    `podman run ... sh -c`). Never target run-time paths (`$D/*`, a `$(...)` result, a relative glob
    after a `cd`), `./*`, subdirectory globs, or home, `/tmp`, the working directory or its parents.
  - Write files with the Write tool, never a `cat`/`tee` heredoc in Bash (a hook denies it). Keep make's
    `$$(` and `$${` out of Bash commands, quoted or not (a hook denies them): put such text in a file.
    Run a program longer than a few lines from a scratchpad file. Avoid zsh-only syntax such as `${${x#a}%b}`
    and the parameter flags `${(z)x}`, `${(k)m}`, `${(f)t}`, `${(s:,:)x}` (a hook denies them): use `set -- $(...)`,
    `while read -r`, or a python3 file. A hook also denies `rmdir .` and `rm`/`rmdir` of `/` or `/x`.
- Don't probe credential or other-profile paths, even with `ls` or `test`: deny rules refuse the whole
  command, including the harmless parts of a compound one. Instead: read the repository source (`roles/dotfiles`
  for ssh config), `make verify CHUNK=ssh_client`, `make yubikey-check`, `ListAgents` or `delegate where` for
  accounts, `todo-here` or your handoff for open steps, `NOSUDO=1 NOKEY=1` instead of a `sudo -n` probe.
- A hold or a question to the owner needs a named owner-only trigger: a YubiKey touch, a root password, a
  browser login, his own decision, money, or a message sent as him. With none, decide, act and say which you chose.
- Give every subagent a model: `haiku` for search and lookups, `sonnet` for tests and
  implementation chunks. `opus` for any review (panels from any session; the owner accepts the cost) and for
  judgment work in an opus session.
- While authorized work on your task remains, including work waiting on CI or a peer, keep a `Standing: <what>`
  line in your handoff; delete it when the task is done, the user stops it, or all that is left needs the user.
  Before a turn ends, take the next item or leave a watcher or timer that wakes you (a hook checks, for named
  sessions).
- Waiting (docs/agent-config.md § "Waiting"): run the job itself with `run_in_background` and never wrap it in `&`,
  `nohup` or `setsid` (you would get "completed" for the launcher, and a hook denies it). For what you did not start
  (a process, a marker in a log, a PR), make `agent-wait --timeout 45m pid P | file LOG REGEX --pid P | cmd TEST | pr N` (CI) the
  background job; a loop you write has a deadline, and a marker in a file another run may rewrite is no signal. Stop
  a job by pid, never `pkill -f` a pattern that matches your own watcher. A peer's message arrives by itself: no watcher.
- After a compaction or `/clear`, a hook puts your handoff (`agent-handoff`) back into the context, so
  keep it current; unrelated work starts after `/clear`.
