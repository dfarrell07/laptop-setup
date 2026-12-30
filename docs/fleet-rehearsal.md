# Fleet rehearsal: the steps after the touch

`make rehearse-fleet` runs the swarm side of the owner's steps after `make fleet-sign` in a throwaway home, with a fake `agent-start`, a
fake `make` for the one `agents_swarm` apply and a fake `systemctl`. It reads and writes nothing under the real home and starts no real
agent. `KEEP=1` leaves the sandbox in place. `scripts/test-rehearse-fleet.py` runs it as a test (it is in `make test-scripts`).

What it runs, unmodified: `agent-swarm` (validate, verify, apply, status, ensure), `scripts/fleet-agents.py` through the repository's own
Makefile targets (`fleet-agents`, `fleet-ensure-on`, `fleet-ensure-off`), and the `ExecStart` of the real service unit template, with only
the unit's own `Environment` and `WorkingDirectory`. What is replaced: the YubiKey touch (a software key signs the way a touch key does,
with the user-presence flag set; the same script refuses an unsigned spec, a signature without the flag, a software key type and a key
that is not pinned), the Ansible apply (the fake `make` sets `ensure_enabled` in the settings from `config.yml` and writes or removes the
units; the tasks themselves are in `scripts/test-agent-swarm.py`) and `systemctl`.

## The steps, in order

Owner at the machine, in the checkout that holds `config.yml` (the checkout is clean, has an upstream and is not ahead of it:
`make pull` first):

For a first installation, install the swarm tool and its machine settings with
`make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1` before choosing agents. Leave ensure off through verification.
When replacing a running roster, run `make fleet-ensure-off` **before signing** and save the old sessions' work
and handoffs as described in [agent fleet](agent-fleet.md). An unchanged roster can stay enabled.

1. `make fleet-agents CHOICE=monitor MACHINE=<agent_swarm_machine>` only to change which agents are staged. It needs
   `~/.local/state/fleet-staging/swarm-choices/CHOICE/`; without that folder skip the step (staging is signed as it is).
2. `make fleet-sign-preview`: prints the two values the next screen shows and the `fleet-post-sign` line. No touch.
3. `make fleet-sign`: pulls, checks the todo hashes, shows the values, a typed `yes`, then two YubiKey touches (catalog, swarm). The one step
   the owner must do.
4. `make fleet-post-sign CATALOG=<sha256> SWARM=<digest>` (the line `fleet-sign` printed). Read-only. Allow up to 4 minutes after the
   signature before judging scheduler status. Read the printed PASS, FAIL and SKIP summary. The Python checker exits 0
   on success, 1 on failure or 3 for skipped checks without failures. GNU Make returns 2 for a failed recipe.
   If the plan reports blocked, outdated or dropped sessions, complete their handovers, follow the printed stop
   instructions and repeat this check before enabling starts.
5. End the hand-started sessions that do a listed agent's work ([how](agent-swarm.md#owner-workflow)), then
   `make fleet-ensure-on` (after `CHOICE=none`: `make fleet-ensure-off`). It refuses unless `agent-swarm ensure --plan` is clean and a
   start is possible, edits one line in `config.yml`, applies `agents_swarm` (no sudo, no vault) and re-reads the plan pinned to the
   applied digest.
6. Then, with no human step: the user timer runs `agent-swarm ensure` 2 minutes after the user manager starts and 5 minutes after each
   run ends. The first enabled run can start missing agents immediately. `agent-swarm ensure --plan` and
   `~/.local/state/agent-swarm/ensure.json` show it.

`--staging DIR` rehearses a copy of a real staging (`DIR/swarm`). It must be one machine's spec whose agent folders are `~/` paths;
anything else exits 2. The copy is not checked against the real `agent-start`: the fake launcher applies only its own rules (pair,
content, mode, folder), so `make fleet-sign-preview` and the real `agent-swarm validate` stay the check for a real staging.

Everything from step 4 on needs no touch, no root and no prompt. A step needs a human only at step 3, at step 5 where hand-started
sessions must end (`agent-start stop` refuses inside an agent's session), and when the first-time setup is missing (below).

## What the rehearsal checks (and how it is covered)

| Claim | Where |
| --- | --- |
| Signature verifies; unsigned, untouched, software-key and unpinned signatures are refused | stage `sign` |
| Spec edited after signing no longer verifies; the running snapshot stays the signed one; an older serial is refused | stage `tamper` |
| Changed snapshot prompt, posture file, snapshot signature or applied pointer: nothing starts, exit 1 | stage `tamper` |
| Switch off: ensure only plans (`disabled`); no timer, no units | stage `off` |
| `fleet-ensure-on`: one config line, one apply, units and timer follow; first tick starts all agents once, second none | stage `on` |
| Exited agent restarts after the 10 minute grace (stop, then start); vanished session at once; foreign one `blocked` | stage `restart` |
| A failed start exits 1 and the next agent still starts; the third start in a day is `gave-up` | stage `restart` |
| A failing, failing-late or SIGTERM-stopped apply leaves the machine as before (PR 701) | stage `rollback` |
| When the second apply fails too, `config.yml` is back and the message says to run `make fleet-ensure-off` | stage `rollback` |
| Every owner step twice changes nothing the second time | stage `again` |

Not covered here: the scheduled-task path of delegate-cron (Scheduler QA), the real `make apply`, a real user manager, real
`agent-start` and tmux.

## The first apply on a Mac

launchd, Keychain and the BSD tools are not in the rehearsal. An agent on the Mac runs these once after the first apply (no root, no
touch) and reports what differs:

1. Every job is loaded and its last status (the second column) is 0: `launchctl list | grep -E 'laptop-setup|claude-'`
2. An agent's `claude` has the priority of one in a terminal: `ps -Axo pid,ppid,pri,nice,command | grep '[c]laude'`
3. The sessions survive the job that started them: once the ensure job is idle, `agent-start list`
4. No session that ensure started shows a login (Keychain): `agent-start status SESSION`
5. Both signatures verify with the system's ssh-keygen: `agent-swarm verify; delegate-cron verify`
6. The timed jobs find their Python: `launchctl kickstart gui/$(id -u)/com.laptop-setup.delegate-cron`, then `delegate-cron status` shows
   a tick of this minute
7. A changed job loads again: `make apply CHUNK=delegate_cron NOSUDO=1` after a change to one of its plists. `launchctl bootout` answers 36
   while the job is still ending; the apply then waits for it.
8. After a reboot nothing runs before the login (FileVault); after it, the kept sessions and the agents are back within ten minutes.

## Silent-failure and human-needed risks, ranked

1. Three starts in one boot within 24 hours is the cap per agent (12 across boots) and every restart counts, so an agent that dies
   three times is `gave-up`: ensure exits 1 (a failed unit, and the `agent-swarm-health` step of `make owner-todo`) and starts
   nothing for it until the ledger ages out or, for the cap of 3, the machine reboots. A live `agent-swarm ensure` shows
   `gave-up`; `ensure --plan --json` shows `starts_left: 0` and `start_possible: false`, and `make fleet-ensure-on` then refuses (or, after
   its apply, rolls back), which looks like a fault in the make target.
2. The apply enables the timer with `ignore_errors` and a debug warning: with no user manager (no linger, no session) the timer does
   not start, and `fleet-ensure-on` then fails and takes its change back. Check
   `systemctl --user is-active agent-swarm-ensure.timer` after step 5 (`loginctl show-user $USER -p Linger` must say `yes`; it does on the ThinkPad).
3. A start run from inside an agent session is refused (`AGENT_START_DEPTH` set): the timer never has it, but `agent-swarm ensure`
   typed in an agent's shell does and exits 1 when it has something to start. `fleet-agents.py` drops the variable for its own reads;
   the Scheduler handoff notes `agent-swarm validate` needing `env -u AGENT_START_DEPTH` too (the launcher check it runs).
4. `fleet-ensure-on` and `fleet-ensure-off` run in the checkout you are in: in a checkout with another `config.yml` (a clone with its
   own) they act on that one, not the one the machine is applied from (the ThinkPad's is `~/laptop-setup`, not the `~/src` clone). A
   dirty or ahead checkout prevents enabling starts. For emergency shutdown, `make fleet-ensure-off` still attempts
   the config edit, disables the deployed setting and stops the timer independently without applying that checkout.
   Check for failures and retry from a clean checkout so a later apply keeps ensure off.
5. The timer's `PATH` is `~/.local/bin:~/.npm-global/bin:/usr/local/bin:/usr/bin:/bin`: `agent-start`, `tmux`, `git` and `claude` are
   found there on the ThinkPad; a tool installed elsewhere is not found by a tick, only by a terminal.
6. One tick starts the missing agents one after the other (600 seconds each at most); a slow launcher delays the rest and the next
   tick starts only when the run has ended.
7. The standing prompts are signed, so a prompt change means a new serial, a new touch pair and `fleet-sign` again; ensure keeps
   running the old applied snapshot meanwhile (`agent-swarm status` shows `spec: changed`). After that signature, a running agent
   whose entry or prompt changed keeps the old definition and every timer run fails until it is stopped:
   `agentd stop NAME` for
   each agent reported as running an older definition.
