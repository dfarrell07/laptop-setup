# Chunk selection

How chunked provisioning works and how to roll it out on a managed corporate laptop (CSB). Intent and
constraints: [design-principles.md](design-principles.md). Undo steps: [rollout-recovery.md](rollout-recovery.md).

## Mechanism

- **Chunk**: a named slice of the playbook. Its name is also its Ansible **tag**.
- **Registry**: `group_vars/all/rollout.yml`, one ordered list (low risk first, system hardening last) with
  `desc`, `risk`, `sudo`, `requires`, `verify` (smoke-check names), `verify_macos` (more checks, run only on macOS)
  and `nosudo` (default true; false when every task needs root, so `make apply CHUNK=x NOSUDO=1` refuses the chunk;
  `sys_*` chunks are refused regardless). Undo notes are one heading per chunk in the recovery sheet.
- **Enabled list**: `rollout_enable` in `config.yml`, `all` by default.
- **Tag-skip**: `scripts/rollout.py skip-tags` prints only the disabled chunk names. `scripts/verify-ansible-args.sh`
  appends them as `--skip-tags` (when any are disabled) to each `ansible-playbook` run that includes `site.yml`;
  every `make` Ansible target runs through it. Untagged prerequisites and top-level `always` guards still run. With
  the default no skip tags are generated, so behaviour is identical to a run without chunks.
- **Fail closed**: an `always` assert in Play 0 (`pre-flight.yml`) requires every disabled chunk to appear in
  `ansible_skip_tags`, so a bare `ansible-playbook` run cannot apply one. Before any sudo prompt, a pre-check
  rejects unknown names (with a "did you mean"), duplicates and unmet `requires`; the wrapper rejects `-e` overrides.
- **Box type** is the facts the repo already computes (`profile`, `csb_detected`, `is_apt`, `is_macos`, the
  container group); roles already no-op where they do not apply. Chunks whose roles only run on Linux carry
  `linux_only: true`: on macOS `make status` shows them `n/a`, `make verify` passes over them and `make plan`/`apply`
  refuse them, so the default `rollout_enable: all` works there unchanged. `sudo_macos: false` marks a sudo chunk whose
  root tasks are all Linux-only, so macOS applies it without a password prompt.
- **Commands**: `make status`, `make plan CHUNK=x`, `make apply CHUNK=x`, `make verify [CHUNK=x]`. Existing targets
  keep working; `make minimal` and `make container` are tag-based aliases and the enabled list applies on top.
- **Sshd lockout guard**: the Play 0 pre-flight check (`pre-flight.yml`) blocks, over SSH, unless an ed25519 or
  FIDO2 key is in `authorized_keys` or the vault key will be deployed by this run; at the console it only prints a
  notice.
  `make verify` reports a missing key (`authorized-keys-ed25519`).

## Reading machine state

`make state` runs the normal smoke checks once as the login user. The report shows evidence and the next command
for each enabled chunk. Without an apply stamp, real passing checks give `APPLIED (inferred from checks)`.
PASS details saying not applicable, n/a, not installed or skipped are retained but provide no evidence. A selected
check absent from the smoke JSON is `UNKNOWN` on Linux and `N/A` elsewhere. A success stamp alone never establishes
`APPLIED`: chunks without usable checks (including redhat, repos_dnf and desktop on Linux) report `UNKNOWN`,
`last applied <time> at <sha>; no no-root check`, and `make plan CHUNK=x`. Authorization-denied probes are unknown,
not failing checks. An apply that skipped root tasks is labeled when those tasks are still pending. State uses
`smoke-test.sh --json --only <union>` as the logged-in user, like `make verify`; login-status probes never print
secrets and remain valid evidence, including `git-token-guard` and `drive-sync-auth`/`drive-sync-push`/`drive-pull-readonly`.

A failed apply, a failing check or ordinary warning after an apply, or changed inputs since the last success
give `DIRTY`. A success recorded from a dirty tree also reports `DIRTY` with `applied from a dirty tree`.
Drift compares the stamp commit with the working tree, including staged edits and untracked inputs. Inputs include
`config.yml`, the chunk's catalog `paths`, and the shared inputs `common/**`,
`site.yml`, `ansible.cfg`, `collections-dist/**` and `group_vars/all/*.yml` (except `rollout.yml` and
`vault.yml`). Shared changes are marked `shared:` in the evidence. The agents chunk also reads the existing
agent-config-sync fingerprint result against main. The repos chunk checks local clone destinations for the
profile's enabled entries, including `local_repos.yml`. It accepts a `.git` file or directory and lists
missing destination basenames. Host rows cover the running kernel and Tailscale.

Reports live in `${XDG_STATE_HOME:-~/.local/state}/laptop-setup`. A full run saves the smoke JSON with its
selection, time, repo SHA, config hash and checkout path in `smoke.json`. `make state QUICK=1` reuses smoke results
younger than 30 minutes only when HEAD, config hash and checkout path still match, and shows their age.
Set `MACHINE_STATE_SMOKE_MAX_AGE` in minutes to change the limit (zero or a negative value disables reuse).
Without fresh results, quick mode reports stamps and drift only. Both modes update `state.json` and `state.md`.
`JSON=1` prints the JSON report. `make state-summary` reads its saved summary, age and commit without needing PyYAML.

### Apply stamp interface (schema 1)

Each selected chunk has a private `applied/<chunk>.json` file under the report directory. Once the wrapper starts
Ansible, its exit updates `last_attempt`. A wrapper refusal before exec (untracked files, declined confirmation,
rejected arguments or another pre-exec failure) returns reserved exit code 125, retains the refusal messages,
and leaves both records untouched. Other command exits keep their own status even if stamping fails.

Exit zero updates `last_success` only for whole-chunk coverage; it remains null until the first complete success.
Partial role selections (`claude` or `codex` for agents, `notes` or `git_repos` for repos), `make minimal`, and the
packages portion of `make offline` update only `last_attempt`, preserving any prior success. Whole-chunk role
selectors such as desktop, ssh and system can record successes for their selected chunks.
Both records have exactly the fields shown below. `covered` lists enabled chunks touched by the run on this OS
after skip tags; it does not promise whole-chunk coverage. `target` identifies which target ran.

```text
{"schema":1,"chunk":str,"last_success":STAMP|null,"last_attempt":STAMP}
STAMP = {"time":"YYYY-MM-DDTHH:MM:SSZ","sha":str,"dirty_tree":bool,"host":str,"os":str,
         "config_sha256":str|null,"ansible_core":str|null,"target":str,"exit_code":int,
         "nosudo":bool,"nokey":bool,"covered":[str]}
```

`time` is UTC. `config_sha256` is null without `config.yml`, and `ansible_core` is null when the version
is unavailable. Stamp and report files use mode 0600 and their directories use 0700.

## Rolling out on a CSB laptop

1. Prerequisites: `make setup-yubikeys`, `make ssh-keys`, then `make vault-init` to put the ed25519-sk SSH keys in the vault
   and encrypt it with the YubiKey-backed vault password from `make setup-yubikeys`, then `make usb-add` with every USB device
   connected, hooks and scanner (`make hooks && make bootstrap-hooks`), IT's compliance job green, `make backup` plus
   `dconf dump / > ~/dconf-before.ini`, a rehearsed break-glass (recovery sheet), and the `config.yml` defaults below.
2. Per chunk: `make plan CHUNK=x`, read it, `make apply CHUNK=x`, `make verify CHUNK=x`, soak, next.
3. System chunks only after a snapshot, a second session and the recovery sheet. Reboot checkpoints after
   `sys_baseline`, `sys_mounts`, `sys_lockdown`, `sys_usbguard`, `sys_remote_access`.
4. `ssh_authorized_keys` and `sys_remote_access` last, with a tested ed25519 or `ed25519-sk` key and a second
   session open. Tailscale needs no port rule (`tailscale0` joins the firewalld `trusted` zone in
   `roles/system/tasks/nm.yml`).

Suggested `config.yml` for such a machine (not the `default.config.yml` defaults): `desktop_environment: gnome`;
`repo_rpmfusion_free: false`;
`install_virtualization: false`; `install_vpn: false`; `system_tmout: 0`; `system_aide_enabled: false`;
`system_enable_ip_forward: false`; launcher args without the bypass flags (the defaults in
`roles/dotfiles/defaults/main.yml` include them, and the `.zshrc` template adds none; each list replaces the whole
default); `claude_work_plugin_settings: {}` (no work-home marketplace declarations; existing entries in `settings.json` are kept).
